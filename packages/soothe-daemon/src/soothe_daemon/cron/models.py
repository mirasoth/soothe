"""Cron service models: dataclasses and enums for scheduled jobs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

# Single-owner id for basic mode (no per-user isolation). Used by HTTP REST and RPC.
DEFAULT_CRON_USER_ID = "http_api"


def normalize_cron_description(description: str) -> str:
    """Normalize task text for duplicate detection (case/whitespace insensitive)."""
    return re.sub(r"\s+", " ", description.strip().casefold())


def cron_descriptions_equivalent(left: str, right: str) -> bool:
    """Return True when two task descriptions are identical after normalization.

    Comparison is an exact whitespace/case-normalized equality match per
    `.agents/rules/code-style.md` rule 9 (no substring or word-overlap
    heuristics). Users can still submit a reworded variant by rescheduling.
    """
    a = normalize_cron_description(left)
    b = normalize_cron_description(right)
    return bool(a) and bool(b) and a == b


class ScheduleKind(StrEnum):
    """Schedule kind extracted from natural language."""

    ONCE = "once"
    DELAY = "delay"
    AT = "at"
    EVERY = "every"
    CRON = "cron"


class JobStatus(StrEnum):
    """Status of a scheduled job."""

    PENDING = "pending"
    RUNNING = "running"
    # Dispatched loop has an active turn and a cancel was requested; the
    # boundary callback finalizes the row to `cancelled` once the turn ends.
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Statuses a cancel request may act on.
CANCELLABLE_STATUSES = (JobStatus.PENDING, JobStatus.RUNNING, JobStatus.CANCELLING)


class DuplicateCronJobError(Exception):
    """Raised when an equivalent active cron job already exists."""

    def __init__(self, existing_job: CronJob, message: str | None = None) -> None:
        """Initialize with the existing scheduled job."""
        self.existing_job = existing_job
        self.message = message or (
            f"An identical job is already scheduled (id={existing_job.id}, "
            f"status={existing_job.status.value})"
        )
        super().__init__(self.message)


@dataclass
class ExtractionResult:
    """Result of LLM-based schedule extraction."""

    description: str
    schedule_kind: ScheduleKind
    schedule_value: str
    end_condition: str | None = None
    confidence: float = 0.0
    raw_input: str = ""

    def is_valid(self, threshold: float = 0.5) -> bool:
        """Check if extraction confidence meets threshold.

        Args:
            threshold: Minimum confidence required (default 0.5).

        Returns:
            True if confidence >= threshold.
        """
        return self.confidence >= threshold

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization.

        Returns:
            Dictionary representation.
        """
        return {
            "description": self.description,
            "schedule_kind": self.schedule_kind.value,
            "schedule_value": self.schedule_value,
            "end_condition": self.end_condition,
            "confidence": self.confidence,
            "raw_input": self.raw_input,
        }


@dataclass
class CronJob:
    """A scheduled job for the cron service.

    Attributes:
        id: Unique job identifier (UUID hex).
        user_id: Owner user identifier.
        description: Task description in imperative form.
        schedule_kind: Kind of schedule.
        schedule_value: Parsed schedule value.
        end_condition: Optional end condition for recurring jobs.
        priority: Goal priority (1-100, default 50).
        status: Current job status.
        next_run: Computed next execution time.
        last_loop_id: Loop created by the most recent dispatch (cancel
            propagation and task-view linkage).
        last_run: Last execution time (null if never run).
        run_count: Number of times this job has been executed.
        created_at: Creation timestamp.
        updated_at: Last modification timestamp.
    """

    id: str
    user_id: str
    description: str
    schedule_kind: ScheduleKind
    schedule_value: str
    end_condition: str | None = None
    priority: int = 50
    status: JobStatus = JobStatus.PENDING
    next_run: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    last_loop_id: str | None = None
    last_run: datetime | None = None
    run_count: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    def is_recurring(self) -> bool:
        """Check if this job is recurring.

        Returns:
            True if schedule kind is EVERY or CRON.
        """
        return self.schedule_kind in (ScheduleKind.EVERY, ScheduleKind.CRON)

    def is_one_shot(self) -> bool:
        """Check if this job is one-shot (non-recurring).

        Returns:
            True if schedule kind is ONCE, DELAY, or AT.
        """
        return self.schedule_kind in (ScheduleKind.ONCE, ScheduleKind.DELAY, ScheduleKind.AT)

    def is_due(self, now: datetime | None = None) -> bool:
        """Check if this job is due for execution.

        Args:
            now: Reference time. Defaults to current time.

        Returns:
            True if status is PENDING and next_run <= now.
        """
        now = now or datetime.now(tz=UTC)
        return self.status == JobStatus.PENDING and self.next_run <= now

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization.

        Returns:
            Dictionary representation suitable for DB storage.
        """
        return {
            "id": self.id,
            "user_id": self.user_id,
            "description": self.description,
            "schedule_kind": self.schedule_kind.value,
            "schedule_value": self.schedule_value,
            "end_condition": self.end_condition,
            "priority": self.priority,
            "status": self.status.value,
            "next_run": self.next_run.isoformat() if self.next_run else None,
            "last_loop_id": self.last_loop_id,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "run_count": self.run_count,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CronJob:
        """Create CronJob from dictionary.

        Args:
            data: Dictionary with job fields.

        Returns:
            CronJob instance.
        """
        return cls(
            id=data["id"],
            user_id=data["user_id"],
            description=data["description"],
            schedule_kind=ScheduleKind(data["schedule_kind"]),
            schedule_value=data["schedule_value"],
            end_condition=data.get("end_condition"),
            priority=data.get("priority", 50),
            status=JobStatus(data.get("status", "pending")),
            next_run=datetime.fromisoformat(data["next_run"])
            if data.get("next_run")
            else datetime.now(tz=UTC),
            last_loop_id=data.get("last_loop_id") or None,
            last_run=datetime.fromisoformat(data["last_run"]) if data.get("last_run") else None,
            run_count=data.get("run_count", 0),
            created_at=datetime.fromisoformat(data["created_at"])
            if data.get("created_at")
            else datetime.now(tz=UTC),
            updated_at=datetime.fromisoformat(data["updated_at"])
            if data.get("updated_at")
            else datetime.now(tz=UTC),
        )
