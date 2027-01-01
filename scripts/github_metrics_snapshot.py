"""One canonical public GitHub metric snapshot for both SVG themes and publication eligibility."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

SNAPSHOT_PATH = "assets/github-metrics.json"
MAX_BYTES = 128 * 1024
DAYS = 365


def exact_date(value: Any) -> date:
    """Require a canonical UTC calendar date, not a loose ISO coercion."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise RuntimeError("Invalid GitHub snapshot date")
    try:
        result = date.fromisoformat(value)
    except ValueError as exc:
        raise RuntimeError("Invalid GitHub snapshot date") from exc
    if result.isoformat() != value:
        raise RuntimeError("Noncanonical GitHub snapshot date")
    return result


def count(value: Any) -> int:
    """No missing/coerced/negative/bool provider metric can qualify a refresh."""
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise RuntimeError("Invalid GitHub snapshot count")
    return value


@dataclass(frozen=True)
class MetricsSnapshot:
    repos: int
    stars: int
    public_prs: int
    public_issues: int
    contributions: int
    start: str
    end: str
    days: tuple[tuple[str, int], ...]
    managed_refreshes: int | None  # Historical bootstrap only may be unknown.
    managed_days: tuple[str, ...]
    outside_profile_prs: int | None
    manual_profile_prs: int | None

    @classmethod
    def from_provider(cls, repos, stars, prs, issues, calendar, managed, outside_profile_prs):
        """Normalize the one complete read of source metrics without losing day identity."""
        total, raw_days, start, end = calendar
        managed_count, managed_days, manual_profile_prs = managed
        if not isinstance(raw_days, list):
            raise TypeError("Invalid GitHub contribution calendar")
        seen: dict[str, int] = {}
        for row in raw_days:
            if not isinstance(row, dict):
                raise TypeError("Invalid GitHub contribution day")
            day = exact_date(row.get("date")).isoformat()
            if day in seen:
                raise RuntimeError("Duplicate GitHub contribution day")
            seen[day] = count(row.get("contributionCount"))
        return cls(repos, stars, prs, issues, total, start, end,
                   tuple(sorted(seen.items())), managed_count, tuple(sorted(managed_days)),
                   outside_profile_prs, manual_profile_prs).validated()

    def _validate_calendar(self) -> None:
        """Require the complete rolling window and consistent total."""
        start, end = exact_date(self.start), exact_date(self.end)
        if (end - start).days != DAYS - 1:
            raise RuntimeError("GitHub contribution calendar must span exactly 365 UTC dates")
        expected = tuple((start + timedelta(days=i)).isoformat() for i in range(DAYS))
        if tuple(day for day, _ in self.days) != expected:
            raise RuntimeError("Incomplete or noncanonical GitHub contribution calendar")
        if sum(count(n) for _, n in self.days) != self.contributions:
            raise RuntimeError("GitHub contribution total contradicts the calendar")

    def _validate_refresh_evidence(self) -> None:
        """Require coherent automation history and independent PR evidence."""
        end = exact_date(self.end)
        if tuple(sorted(set(self.managed_days))) != self.managed_days:
            raise RuntimeError("Ambiguous managed refresh activity dates")
        if any(exact_date(day) > end for day in self.managed_days):
            raise RuntimeError("Managed refresh activity is newer than the snapshot")
        if self.managed_refreshes is None:
            if self.managed_days or self.outside_profile_prs is not None or self.manual_profile_prs is not None:
                raise RuntimeError("Unknown historical refresh evidence cannot assert independent counts or dates")
            return
        if count(self.managed_refreshes) > self.public_prs or len(self.managed_days) > 2 * self.managed_refreshes:
            raise RuntimeError("Managed refresh evidence contradicts the public PR count")
        count(self.outside_profile_prs)
        count(self.manual_profile_prs)

    def validated(self) -> MetricsSnapshot:
        """Validate displayed counts, calendar, and separate publication evidence."""
        for value in (self.repos, self.stars, self.public_prs, self.public_issues, self.contributions):
            count(value)
        self._validate_calendar()
        self._validate_refresh_evidence()
        return self

    def labels(self) -> list[tuple[str, str]]:
        return [("Owned public repos", str(self.repos)), ("Stars earned", str(self.stars)),
                ("Public PRs authored", str(self.public_prs)), ("Public issues authored", str(self.public_issues)),
                ("365d contributions", f"{self.contributions:,}")]

    def render_days(self) -> list[dict[str, Any]]:
        return [{"date": day, "contributionCount": n} for day, n in self.days]

    def canonical_bytes(self) -> bytes:
        self.validated()
        data = {"schema": 1, "repos": self.repos, "stars": self.stars,
                "public_prs": self.public_prs, "public_issues": self.public_issues,
                "contributions": self.contributions, "start": self.start, "end": self.end,
                "days": dict(self.days), "managed_refreshes": self.managed_refreshes,
                "managed_days": list(self.managed_days), "outside_profile_prs": self.outside_profile_prs,
                "manual_profile_prs": self.manual_profile_prs}
        return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode("utf-8")


def load_snapshot(data: bytes) -> MetricsSnapshot:
    """Verify exact schema, canonical bytes and all cross-field invariants."""
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise RuntimeError("GitHub metrics snapshot exceeds size limit")

    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError("Duplicate snapshot field")
            result[k] = v
        return result

    def reject_constant(_value):
        raise ValueError("Invalid numeric constant")

    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)
        keys = {"schema", "repos", "stars", "public_prs", "public_issues", "contributions",
                "start", "end", "days", "managed_refreshes", "managed_days", "outside_profile_prs", "manual_profile_prs"}
        if (not isinstance(raw, dict) or set(raw) != keys or type(raw["schema"]) is not int or raw["schema"] != 1
                or not isinstance(raw["days"], dict) or not isinstance(raw["managed_days"], list)
                or any(not isinstance(day, str) for day in raw["managed_days"])):
            raise RuntimeError("Invalid GitHub metrics snapshot schema")
        snapshot = MetricsSnapshot(raw["repos"], raw["stars"], raw["public_prs"], raw["public_issues"],
                                   raw["contributions"], raw["start"], raw["end"], tuple(raw["days"].items()),
                                   raw["managed_refreshes"], tuple(raw["managed_days"]), raw["outside_profile_prs"],
                                   raw["manual_profile_prs"]).validated()
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Invalid GitHub metrics snapshot") from exc
    if snapshot.canonical_bytes() != data:
        raise RuntimeError("Noncanonical GitHub metrics snapshot bytes")
    return snapshot
