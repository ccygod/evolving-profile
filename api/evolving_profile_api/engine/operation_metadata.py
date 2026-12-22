"""
Typed metadata models for async operations.

These dataclasses define the structure of result_metadata for different operation types.
The metadata is exposed in the API for debugging purposes and may change without notice.
"""

import contextvars
import hashlib
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    # Type-only: importing it for real is a cycle. This module is pulled in very
    # early by memory_engine, while mental_model_refresh reaches the search
    # package, which imports back from memory_engine.
    from .mental_model_refresh import RefreshFailureReason, RefreshOperationOutcome

MAX_EXTRACTION_ERROR_SAMPLES = 5
MAX_EXTRACTION_ERROR_RECORDS = 5
MAX_EXTRACTION_ERROR_RAW_CHARS = 4000


@dataclass
class BatchRetainParentMetadata:
    """Metadata for parent batch_retain operations (when split into sub-batches)."""

    items_count: int
    total_tokens: int
    num_sub_batches: int
    is_parent: bool = True
    # Set only when the whole batch targets a single document, so the operations
    # list surfaces which document an in-flight retain is (re)writing. The
    # documents UI cross-checks this to badge rows as "updating". Multi-document
    # batches leave it None and are matched per single-document child instead.
    document_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization, omitting document_id when unset."""
        data = asdict(self)
        if data.get("document_id") is None:
            data.pop("document_id", None)
        return data


@dataclass
class BatchRetainChildMetadata:
    """Metadata for child batch_retain operations (individual sub-batches)."""

    items_count: int
    parent_operation_id: str
    sub_batch_index: int
    total_sub_batches: int
    # Set only when this child processes a single document (see the parent's note).
    document_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization, omitting document_id when unset."""
        data = asdict(self)
        if data.get("document_id") is None:
            data.pop("document_id", None)
        return data


@dataclass
class RefreshParentMetadata:
    """Metadata for a source-sliced refresh parent operation."""

    mental_model_id: str
    total_source_count: int
    total_token_estimate: int
    num_sub_batches: int
    is_parent: bool = True
    schema: str = "ep.refresh-parent-metadata.v1"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RefreshChildMetadata:
    """Metadata for one source-sliced refresh child operation."""

    parent_operation_id: str
    sub_batch_index: int
    total_sub_batches: int
    source_ids: list[str]
    token_estimate: int
    schema: str = "ep.refresh-child-metadata.v1"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RetainMetadata:
    """Metadata for regular retain operations (non-batched, deprecated async path)."""

    items_count: int

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization."""
        return asdict(self)


@dataclass
class RetainExtractionErrors:
    """Non-fatal fact extraction failures observed inside one retain operation."""

    count: int = 0
    sample: list[str] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)

    def add(
        self,
        message: str,
        *,
        code: str | None = None,
        raw_text: str | None = None,
        candidate: str | None = None,
    ) -> None:
        """Record one extraction error while keeping the stored sample bounded."""
        self.count += 1
        if len(self.sample) < MAX_EXTRACTION_ERROR_SAMPLES:
            self.sample.append(message[:500])
        if code or raw_text is not None or candidate is not None:
            record: dict[str, Any] = {"message": message[:500]}
            if code:
                record["code"] = code
            if raw_text is not None:
                raw_value = raw_text if isinstance(raw_text, str) else str(raw_text)
                record["raw_text"] = raw_value[:MAX_EXTRACTION_ERROR_RAW_CHARS]
                record["raw_text_length"] = len(raw_value)
                record["raw_text_sha256"] = hashlib.sha256(raw_value.encode()).hexdigest()
            if candidate is not None:
                candidate_value = candidate if isinstance(candidate, str) else str(candidate)
                record["candidate"] = candidate_value[:MAX_EXTRACTION_ERROR_RAW_CHARS]
                record["candidate_length"] = len(candidate_value)
                record["candidate_sha256"] = hashlib.sha256(candidate_value.encode()).hexdigest()
            if len(self.records) < MAX_EXTRACTION_ERROR_RECORDS:
                self.records.append(record)

    def merge_metadata(self, metadata: Mapping[str, Any]) -> None:
        """Merge errors already present on an operation result_metadata object."""
        self.count += int(metadata.get("extraction_errors_count") or 0)

        sample = metadata.get("extraction_errors_sample") or []
        if isinstance(sample, str):
            sample = [sample]
        if isinstance(sample, list):
            for entry in sample:
                if isinstance(entry, str) and len(self.sample) < MAX_EXTRACTION_ERROR_SAMPLES:
                    self.sample.append(entry[:500])

        records = metadata.get("extraction_error_records") or []
        if isinstance(records, list):
            for record in records:
                if isinstance(record, dict) and len(self.records) < MAX_EXTRACTION_ERROR_RECORDS:
                    self.records.append(dict(record))

    def to_dict(self) -> dict[str, Any]:
        """Convert to the public result_metadata field shape."""
        data: dict[str, Any] = {"extraction_errors_count": self.count}
        if self.sample:
            data["extraction_errors_sample"] = self.sample
        if self.records:
            data["extraction_error_records"] = self.records[:MAX_EXTRACTION_ERROR_RECORDS]
        return data


@dataclass
class SourceAttributionCounts:
    """What source validation did to the extracted facts of one retain operation.

    ``rejected`` facts were dropped, ``unverified`` ones were kept with the lowest-authority label.
    Until now both were visible in the worker log only.
    """

    checked: bool = False
    rejected: int = 0
    unverified: int = 0

    def add(self, *, rejected: int, unverified: int) -> None:
        self.checked = True
        self.rejected += rejected
        self.unverified += unverified

    def merge_metadata(self, metadata: Mapping[str, Any]) -> None:
        if "facts_rejected_count" in metadata or "facts_unverified_count" in metadata:
            self.add(
                rejected=int(metadata.get("facts_rejected_count") or 0),
                unverified=int(metadata.get("facts_unverified_count") or 0),
            )

    def to_dict(self) -> dict[str, Any]:
        """Empty when no fact went through source validation: absent means not checked, 0 means none."""
        if not self.checked:
            return {}
        return {"facts_rejected_count": self.rejected, "facts_unverified_count": self.unverified}


# Extraction runs in child tasks far below the code that owns the operation row. Child tasks copy the
# context, so they all add to the one object set at the start of the retain.
_source_attribution_counts: contextvars.ContextVar[SourceAttributionCounts | None] = contextvars.ContextVar(
    "source_attribution_counts", default=None
)


def start_source_attribution_counts() -> SourceAttributionCounts:
    """Begin counting for one retain operation in the current context."""
    counts = SourceAttributionCounts()
    _source_attribution_counts.set(counts)
    return counts


def note_source_attribution(*, rejected: int, unverified: int) -> None:
    """Add one chunk's final extraction result (a no-op outside a retain operation)."""
    counts = _source_attribution_counts.get()
    if counts is not None:
        counts.add(rejected=rejected, unverified=unverified)


@dataclass
class RetainOutcomeMetadata:
    """Machine-readable outcome metadata for a completed retain operation."""

    unit_ids_count: int
    extraction_errors_count: int = 0
    extraction_errors_sample: list[str] = field(default_factory=list)
    extraction_error_records: list[dict[str, Any]] = field(default_factory=list)
    source_attribution: SourceAttributionCounts = field(default_factory=SourceAttributionCounts)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization, omitting empty optional samples."""
        data: dict[str, Any] = {
            "unit_ids_count": self.unit_ids_count,
            "extraction_errors_count": self.extraction_errors_count,
        }
        if self.extraction_errors_sample:
            data["extraction_errors_sample"] = self.extraction_errors_sample[:MAX_EXTRACTION_ERROR_SAMPLES]
        if self.extraction_error_records:
            data["extraction_error_records"] = self.extraction_error_records[:MAX_EXTRACTION_ERROR_RECORDS]
        data.update(self.source_attribution.to_dict())
        return data


@dataclass
class RetainOutcomeAggregate:
    """Aggregate retain outcome metadata from child retain operations."""

    unit_ids_count: int = 0
    extraction_errors: RetainExtractionErrors = field(default_factory=RetainExtractionErrors)
    source_attribution: SourceAttributionCounts = field(default_factory=SourceAttributionCounts)

    def add_metadata(self, metadata: Mapping[str, Any]) -> None:
        """Fold one child operation's result_metadata into the aggregate."""
        self.unit_ids_count += int(metadata.get("unit_ids_count") or 0)
        self.extraction_errors.merge_metadata(metadata)
        self.source_attribution.merge_metadata(metadata)

    def to_outcome_metadata(self) -> RetainOutcomeMetadata:
        """Return the aggregate in the public result_metadata field shape."""
        return RetainOutcomeMetadata(
            unit_ids_count=self.unit_ids_count,
            extraction_errors_count=self.extraction_errors.count,
            extraction_errors_sample=self.extraction_errors.sample,
            extraction_error_records=self.extraction_errors.records,
            source_attribution=self.source_attribution,
        )


@dataclass
class ConsolidationMetadata:
    """Metadata for consolidation operations."""

    # Currently empty, but structure for future fields
    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization."""
        return asdict(self)


@dataclass
class RefreshMentalModelMetadata:
    """Metadata for mental model refresh operations."""

    mental_model_id: str

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization."""
        return asdict(self)


@dataclass
class RefreshMentalModelOutcomeMetadata:
    """Machine-readable outcome metadata for a completed refresh_mental_model operation.

    Refresh parity with RetainOutcomeMetadata (#2605): lets a monitoring layer
    distinguish "refreshed with real content" from "refreshed empty" by reading
    result_metadata alone, without a follow-up content fetch.
    """

    content_len: int
    populated_content: bool
    based_on_counts: dict[str, int] = field(default_factory=dict)
    # Delta operations the model emitted, as applied vs rejected. A refresh whose
    # ops are routinely rejected still completes successfully with a plausible
    # document, so the count is the only signal that some of this run's new facts
    # never reached it. Both are 0 for a full-mode refresh, which emits no ops.
    delta_ops_applied: int = 0
    delta_ops_skipped: int = 0
    # What the refresh did with the document (#3274). Without it the operation
    # record — the only per-refresh row kept indefinitely — cannot tell a full
    # rewrite from a delta edit from a run that changed nothing: all three write
    # zero delta ops, and a preserved document reports the length of the content
    # it preserved, so ``content_len``/``populated_content`` read identically.
    # Absent (rather than null) on rows written by a build predating the field,
    # so "not recorded" stays distinguishable from any recorded value.
    outcome: "RefreshOperationOutcome | None" = None
    # Why the refresh refused to write, on the failing outcomes only. Finer than
    # ``outcome``: it is the same value persisted as ``reflect_response.refresh_skipped``.
    failure_reason: "RefreshFailureReason | None" = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization, omitting unrecorded fields.

        ``outcome``/``failure_reason`` are dropped when unset rather than written
        as null: the metadata is merged into whatever the operation already
        carries, and a null would overwrite a recorded value with "unknown".
        """
        data = asdict(self)
        if data.get("outcome") is None:
            data.pop("outcome", None)
        if data.get("failure_reason") is None:
            data.pop("failure_reason", None)
        return data


@dataclass
class RefreshMentalModelFailureMetadata:
    """Outcome metadata for a refresh that failed without writing content.

    The success-path writer derives its fields from the stored document, which a
    failed refresh never updates — so failures get their own, narrower record.
    Before this existed the reason a refresh failed survived only as prose inside
    ``error_message`` and in the model's ``reflect_response``, which the next
    refresh overwrites (#3274).
    """

    outcome: "RefreshOperationOutcome"
    failure_reason: "RefreshFailureReason"

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization."""
        return asdict(self)
