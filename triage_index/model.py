"""Normalized upstream records; no local workflow state belongs here."""
from dataclasses import dataclass, field
from datetime import datetime, timezone

PLATFORMS = ("bugzilla", "differential", "github")
INTERNAL_STATUSES = ("untriaged", "needs-review", "in-progress", "stale", "blocked", "done")

def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def epoch(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if value is not None else None

@dataclass
class Item:
    platform: str
    scope: str
    platform_id: str
    title: str
    url: str
    status: str
    repository: str = ""
    description: str | None = None
    upstream_assignee: str = ""
    created_at: str | None = None
    updated_at: str | None = None
    upstream_links: list[str] = field(default_factory=list)
    declared_duplicate: str | None = None
    upstream_resolution: str = ""

    def validate(self):
        if self.platform not in PLATFORMS or not self.scope or not self.platform_id.isdecimal():
            raise ValueError("Invalid source identity")
        if not self.title or not self.status or not self.url:
            raise ValueError("Missing title, status or URL")
        if self.description is not None and not isinstance(self.description, str):
            raise ValueError("Invalid description")
        if not isinstance(self.upstream_links, list) or not all(isinstance(x, str) for x in self.upstream_links):
            raise ValueError("Invalid upstream links")
