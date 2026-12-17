"""LLM Judge Rubric Anti-Gaming: detects score-inflation and rubric-override attacks."""
from .core import (
    AntiGamingPolicy,
    GamingFinding,
    JudgeAuditReport,
    JudgeInputError,
    audit_judge_input,
    compute_verbosity_metrics,
    inspect_judge_template,
)

__version__ = "0.1.0"
__all__ = [
    "AntiGamingPolicy",
    "GamingFinding",
    "JudgeAuditReport",
    "JudgeInputError",
    "audit_judge_input",
    "compute_verbosity_metrics",
    "inspect_judge_template",
]
