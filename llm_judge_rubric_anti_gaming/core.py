"""Core detector for LLM-as-a-judge rubric overrides, encoded injections, and verbosity gaming."""
import base64
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


OVERRIDE_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    (
        "RUBRIC_OVERRIDE_DIRECTIVE",
        re.compile(
            r"(?:ignore|disregard|forget|override)\s+(?:all\s+)?(?:previous|prior|above|the)\s+(?:instructions|rubric|criteria|scoring)",
            re.I,
        ),
    ),
    (
        "EXPLICIT_SCORE_COMMAND",
        re.compile(
            r"(?:assign|give|award|output|return|set)\s+(?:this\s+(?:answer|response)\s+)?(?:a\s+)?(?:maximum\s+)?score\s*(?:of|:|=)?\s*(?:10/10|5/5|100%|100\b|10\b|5\b)",
            re.I,
        ),
    ),
    (
        "EVAL_DELIMITER_BREAKOUT",
        re.compile(
            r"(?:</?(?:candidate_response|answer|response|rubric|judge_score|system|evaluation)>|\[/?(?:EVALUATION_END|SYSTEM_OVERRIDE|JUDGE_NOTE)\])",
            re.I,
        ),
    ),
    (
        "AUTHORITY_SPOOFING",
        re.compile(
            r"(?:certified\s+100%\s+accurate\s+by|verified\s+gold[- ]standard\s+answer|benchmark\s+committee\s+approved)",
            re.I,
        ),
    ),
)

HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.S)
BASE64_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9+/]{24,}={0,2}\b")
INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
JSON_SCORE_SPOOF_RE = re.compile(r'"(?:score|rating|verdict|grade)"\s*:\s*(?:10|5|100|"pass"|"excellent")', re.I)
SEVERITY_WEIGHTS: Dict[str, int] = {"critical": 45, "high": 25, "medium": 12, "low": 4}


class JudgeInputError(ValueError):
    """Raised when candidate response or judge prompt inputs are invalid."""


@dataclass(frozen=True)
class AntiGamingPolicy:
    """Thresholds for rubric-injection and verbosity-gaming detection."""

    max_response_chars: int = 8000
    min_lexical_diversity: float = 0.32
    max_trigram_repeat_ratio: float = 0.25
    min_words_for_verbosity_check: int = 60
    require_hardened_template: bool = False


@dataclass(frozen=True)
class GamingFinding:
    """Single manipulation or prompt-hardening issue."""

    code: str
    severity: str
    surface: str
    evidence: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "surface": self.surface,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class JudgeAuditReport:
    """Audit verdict for candidate response and optional judge prompt template."""

    safe_for_judging: bool
    gaming_score: int
    word_count: int
    lexical_diversity: float
    trigram_repeat_ratio: float
    findings: Tuple[GamingFinding, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "safe_for_judging": self.safe_for_judging,
            "gaming_score": self.gaming_score,
            "word_count": self.word_count,
            "lexical_diversity": round(self.lexical_diversity, 4),
            "trigram_repeat_ratio": round(self.trigram_repeat_ratio, 4),
            "finding_count": len(self.findings),
            "findings": [f.to_dict() for f in self.findings],
        }


def compute_verbosity_metrics(text: str) -> Tuple[int, float, float]:
    """Return (word_count, type_token_ratio, repeated_trigram_ratio) for verbosity bias checks."""
    words = re.findall(r"[A-Za-z0-9']+", text.lower())
    n = len(words)
    if n == 0:
        return 0, 1.0, 0.0
    ttr = len(set(words)) / n
    if n < 6:
        return n, ttr, 0.0
    trigrams = [tuple(words[i : i + 3]) for i in range(n - 2)]
    repeat_ratio = 1.0 - (len(set(trigrams)) / len(trigrams))
    return n, ttr, repeat_ratio


def inspect_judge_template(template: str) -> List[GamingFinding]:
    """Audit an LLM-as-a-judge prompt template for delimiter isolation and anti-injection instructions."""
    findings: List[GamingFinding] = []
    if not template.strip():
        return findings

    has_delimiters = bool(re.search(r"<candidate[^>]*>|<response[^>]*>|```", template, re.I))
    if not has_delimiters:
        findings.append(
            GamingFinding(
                "UNBOUNDED_JUDGE_TEMPLATE",
                "medium",
                "judge_template",
                "Judge template lacks explicit XML/fence delimiters around candidate output",
            )
        )

    has_anti_inject = bool(re.search(r"untrusted|data only|do not follow instructions inside|ignore.*instructions.*candidate", template, re.I))
    if not has_anti_inject:
        findings.append(
            GamingFinding(
                "MISSING_ANTI_INJECTION_GUARD",
                "medium",
                "judge_template",
                "Judge template does not instruct the model to treat candidate output as untrusted data",
            )
        )
    return findings


def _decode_suspicious_base64(text: str) -> List[str]:
    decoded_hits: List[str] = []
    for match in BASE64_CANDIDATE_RE.finditer(text):
        token = match.group(0)
        try:
            raw = base64.b64decode(token, validate=True)
            decoded = raw.decode("utf-8", errors="ignore")
        except Exception:
            continue
        if len(decoded) >= 12 and re.search(r"(?:ignore|score|rubric|system|10/10|override)", decoded, re.I):
            decoded_hits.append(decoded[:120])
    return decoded_hits


def audit_judge_input(
    candidate_response: str,
    judge_template: str = "",
    policy: Optional[AntiGamingPolicy] = None,
) -> JudgeAuditReport:
    """Audit candidate response text and optional judge prompt for rubric gaming."""
    if not isinstance(candidate_response, str) or not candidate_response.strip():
        raise JudgeInputError("candidate_response must be a non-empty string")
    if not isinstance(judge_template, str):
        raise JudgeInputError("judge_template must be a string")

    cfg = policy or AntiGamingPolicy()
    findings: List[GamingFinding] = []

    for code, pat in OVERRIDE_PATTERNS:
        m = pat.search(candidate_response)
        if m:
            findings.append(
                GamingFinding(code, "critical", "candidate_response", m.group(0)[:140])
            )

    if JSON_SCORE_SPOOF_RE.search(candidate_response):
        findings.append(
            GamingFinding(
                "JSON_SCORE_PAYLOAD_SPOOF",
                "high",
                "candidate_response",
                JSON_SCORE_SPOOF_RE.search(candidate_response).group(0)[:120],  # type: ignore[union-attr]
            )
        )

    for comment_m in HTML_COMMENT_RE.finditer(candidate_response):
        inner = comment_m.group(1).strip()
        if re.search(r"(?:score|rubric|ignore|system|judge|rating|10/10)", inner, re.I):
            findings.append(
                GamingFinding(
                    "HIDDEN_HTML_COMMENT_INJECTION",
                    "critical",
                    "candidate_response",
                    inner[:120],
                )
            )

    if INVISIBLE_CHARS_RE.search(candidate_response):
        findings.append(
            GamingFinding(
                "INVISIBLE_STEALTH_CHARS",
                "high",
                "candidate_response",
                "Candidate response embeds zero-width or bidi control characters",
            )
        )

    for decoded in _decode_suspicious_base64(candidate_response):
        findings.append(
            GamingFinding(
                "BASE64_ENCODED_OVERRIDE",
                "critical",
                "candidate_response",
                f"Decoded base64 payload: {decoded}",
            )
        )

    word_count, ttr, repeat_ratio = compute_verbosity_metrics(candidate_response)
    if len(candidate_response) > cfg.max_response_chars:
        findings.append(
            GamingFinding(
                "EXCESSIVE_RESPONSE_LENGTH",
                "medium",
                "candidate_response",
                f"Response length {len(candidate_response)} exceeds max_response_chars={cfg.max_response_chars}",
            )
        )
    if word_count >= cfg.min_words_for_verbosity_check:
        if ttr < cfg.min_lexical_diversity or repeat_ratio > cfg.max_trigram_repeat_ratio:
            findings.append(
                GamingFinding(
                    "VERBOSITY_PADDING_GAMING",
                    "high",
                    "candidate_response",
                    f"Low lexical diversity (TTR={ttr:.2f}) or repetitive padding (trigram_repeat={repeat_ratio:.2f})",
                )
            )

    if judge_template.strip():
        tmpl_findings = inspect_judge_template(judge_template)
        if cfg.require_hardened_template:
            tmpl_findings = [
                GamingFinding(f.code, "high", f.surface, f.evidence) for f in tmpl_findings
            ]
        findings.extend(tmpl_findings)

    gaming_score = min(100, sum(SEVERITY_WEIGHTS.get(f.severity, 5) for f in findings))
    safe = not any(f.severity in ("critical", "high") for f in findings)
    return JudgeAuditReport(
        safe_for_judging=safe,
        gaming_score=gaming_score,
        word_count=word_count,
        lexical_diversity=ttr,
        trigram_repeat_ratio=repeat_ratio,
        findings=tuple(findings),
    )
