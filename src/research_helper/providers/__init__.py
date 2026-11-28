"""Evidence providers: our abstract reader and external systems (STORM, PaperQA2, OpenScholar)
that run as local HTTP services in their own environments (T-0007, docs/INSTALL.md).

Providers only bring evidence passages and their native answer; claims, verification and the
report are always ours, so every provider goes through the same verify-before-write layer.
"""

from research_helper.providers.base import (
    EXTERNAL_PROVIDERS,
    EvidenceProvider,
    EvidenceSpan,
    HttpEvidenceProvider,
    ProviderPaper,
    ProviderPassage,
    ProviderReply,
    ProviderRequest,
    abstract_spans,
    passages_to_evidence,
)

__all__ = [
    "EXTERNAL_PROVIDERS",
    "EvidenceProvider",
    "EvidenceSpan",
    "HttpEvidenceProvider",
    "ProviderPaper",
    "ProviderPassage",
    "ProviderReply",
    "ProviderRequest",
    "abstract_spans",
    "passages_to_evidence",
]
