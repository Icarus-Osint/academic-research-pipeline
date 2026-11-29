"""Academic API provider adapters (offline-tested, rate-limited, zero unapproved network calls)."""

from academic_pipeline.providers.base import (
    AcademicProviderAdapter,
    ProviderPageResult,
    ProviderQueryResult,
    ProviderRecord,
    ProviderRetractionStatus,
)
from academic_pipeline.providers.crossref import CrossrefAdapter
from academic_pipeline.providers.doaj import DOAJAdapter
from academic_pipeline.providers.openaire import OpenAIREAdapter
from academic_pipeline.providers.openalex import OpenAlexAdapter, reconstruct_abstract_from_inverted_index

__all__ = [
    "AcademicProviderAdapter",
    "CrossrefAdapter",
    "DOAJAdapter",
    "OpenAIREAdapter",
    "OpenAlexAdapter",
    "ProviderPageResult",
    "ProviderQueryResult",
    "ProviderRecord",
    "ProviderRetractionStatus",
    "reconstruct_abstract_from_inverted_index",
]
