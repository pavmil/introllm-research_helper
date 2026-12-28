"""Supported local SciStorm profiles. Both use a separate model for verification."""

from types import MappingProxyType

BALANCED_MODEL = "qwen3:8b"
QUALITY_MODEL = "qwen3.8:27b-q4_K_M"
VERIFIER_MODEL = "gpt-oss:20b"

PROFILES = MappingProxyType(
    {
        "balanced": (BALANCED_MODEL, VERIFIER_MODEL),
        "quality": (QUALITY_MODEL, VERIFIER_MODEL),
    }
)
