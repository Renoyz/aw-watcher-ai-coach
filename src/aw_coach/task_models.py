"""Task perception data models."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def stable_session_uid(task_id: str, started_at: datetime) -> str:
    """Return a deterministic id for the same task session start."""
    if started_at.tzinfo is None:
        started_at = started_at.astimezone()
    canonical_start = started_at.astimezone(timezone.utc).isoformat()
    raw = f"{task_id}|{canonical_start}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def task_local_date(started_at: datetime) -> str:
    """Return the user's local calendar date for a session start."""
    if started_at.tzinfo is not None and started_at.utcoffset() is not None:
        started_at = started_at.astimezone()
    return started_at.date().isoformat()


@dataclass
class TaskEvidence:
    source: str
    value: str
    confidence: float


@dataclass
class WorkContent:
    """A finalized, reportable block of concrete work."""

    date: str
    task_id: str
    title: str
    project: Optional[str]
    started_at: str
    ended_at: str
    duration_sec: float
    intent: str = "unknown"
    summary: str = ""
    outcome: str = "in_progress"
    next_step: str = ""
    confidence: float = 0.0
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    source_version: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WorkContent":
        evidence = [
            dict(item)
            for item in data.get("evidence") or []
            if isinstance(item, dict)
        ]
        return cls(
            date=str(data.get("date") or ""),
            task_id=str(data.get("task_id") or "unknown:unknown"),
            title=str(data.get("title") or ""),
            project=(str(data["project"]) if data.get("project") else None),
            started_at=str(data.get("started_at") or ""),
            ended_at=str(data.get("ended_at") or data.get("started_at") or ""),
            duration_sec=max(0.0, float(data.get("duration_sec") or 0.0)),
            intent=str(data.get("intent") or "unknown"),
            summary=str(data.get("summary") or ""),
            outcome=(
                str(data.get("outcome") or "")
                if "outcome" in data
                else "in_progress"
            ),
            next_step=str(data.get("next_step") or ""),
            confidence=min(1.0, max(0.0, float(data.get("confidence") or 0.0))),
            evidence=evidence,
            source_version=max(1, int(data.get("source_version") or 1)),
        )


@dataclass
class WorkTask:
    task_id: str
    label: str
    project: Optional[str] = None
    intent: str = "unknown"
    confidence: float = 0.0
    evidence: List[TaskEvidence] = field(default_factory=list)


@dataclass
class TaskSession:
    task_id: str
    label: str
    project: Optional[str]
    intent: str
    started_at: datetime
    session_uid: Optional[str] = None
    ended_at: Optional[datetime] = None
    accumulated_sec: float = 0.0
    modes: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    outcome: str = "in_progress"
    confidence: float = 0.0
    evidence: List[TaskEvidence] = field(default_factory=list)
    source: Dict[str, Any] = field(default_factory=dict)
    local_date: Optional[str] = None
    last_observed_at: Optional[datetime] = None
    version: int = 2

    def __post_init__(self) -> None:
        if not self.session_uid:
            self.session_uid = stable_session_uid(self.task_id, self.started_at)
        if not self.local_date:
            self.local_date = task_local_date(self.started_at)
        if self.last_observed_at is None:
            self.last_observed_at = self.ended_at or self.started_at

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["started_at"] = self.started_at.isoformat()
        d["ended_at"] = self.ended_at.isoformat() if self.ended_at else None
        d["last_observed_at"] = (
            self.last_observed_at.isoformat() if self.last_observed_at else None
        )
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskSession":
        started_at = _parse_datetime(data.get("started_at"))
        if started_at is None:
            raise ValueError("TaskSession requires started_at")

        modes = _string_list(data.get("modes"))
        blockers = _string_list(data.get("blockers"))
        evidence = []
        for item in data.get("evidence") or []:
            if not isinstance(item, dict):
                continue
            evidence.append(
                TaskEvidence(
                    source=str(item.get("source") or ""),
                    value=str(item.get("value") or ""),
                    confidence=float(item.get("confidence") or 0.0),
                )
            )
        source: Dict[str, Any] = (
            dict(data["source"]) if isinstance(data.get("source"), dict) else {}
        )

        return cls(
            session_uid=data.get("session_uid"),
            task_id=str(data.get("task_id") or "unknown:unknown"),
            label=str(data.get("label") or data.get("task_id") or "unknown"),
            project=data.get("project"),
            intent=str(data.get("intent") or "unknown"),
            started_at=started_at,
            ended_at=_parse_datetime(data.get("ended_at")),
            accumulated_sec=float(data.get("accumulated_sec") or 0.0),
            modes=modes,
            blockers=blockers,
            outcome=str(data.get("outcome") or "in_progress"),
            confidence=float(data.get("confidence") or 0.0),
            evidence=evidence,
            source=source,
            local_date=data.get("local_date"),
            last_observed_at=_parse_datetime(data.get("last_observed_at")),
            version=int(data.get("version") or 1),
        )


def _parse_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]
