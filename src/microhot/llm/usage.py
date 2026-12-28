"""Usage log: one JSON line per model call, used for daily caps and the About page."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..store import append_jsonl, read_jsonl

ERROR_KINDS = ("timeout", "rate", "server", "bad_request", "not_found", "auth", "payment", "invalid", "other")


def error_kind(error: str | None) -> str:
    """The kind at the front of a logged error ("timeout: ..."); safe to print in public run logs."""
    kind = str(error or "").split(":", 1)[0].strip()
    return kind if kind in ERROR_KINDS else "other"


def same_model(asked: str, served: str) -> bool:
    """Whether the provider answered with the model asked for, ignoring path prefixes, ":free" and dates."""
    a, b = (m.lower().rsplit("/", 1)[-1].split(":", 1)[0] for m in (asked, served))
    return a == b or re.fullmatch(re.escape(a) + r"-(\d{8}|\d{4}-\d{2}-\d{2})", b) is not None


class UsageLog:
    def __init__(self, folder: Path, tz: ZoneInfo) -> None:
        self.folder = Path(folder)
        self.tz = tz

    def _path_for(self, local: datetime) -> Path:
        return self.folder / f"{local:%Y-%m}.jsonl"

    def append(self, entry: dict) -> None:
        # Filed by the run's local day, which is what the readers look up. A call's own timestamp can
        # fall in the next month when a run crosses midnight, and the daily caps would miss it.
        append_jsonl(self.folder / f"{entry['day'][:7]}.jsonl", entry)

    def rows_for_month(self, now: datetime) -> list[dict]:
        return read_jsonl(self._path_for(now.astimezone(self.tz)))

    def rows_for_day(self, now: datetime) -> list[dict]:
        day = now.astimezone(self.tz).date().isoformat()
        return [r for r in self.rows_for_month(now) if r.get("day") == day]

    def today_totals(self, now: datetime) -> tuple[int, dict[str, float]]:
        calls = 0
        usd: dict[str, float] = defaultdict(float)
        for row in self.rows_for_day(now):
            if row.get("ok") or int(row.get("in") or 0) + int(row.get("out") or 0) > 0:
                calls += 1  # requests rejected before any tokens were used don't count
            usd[row.get("provider", "?")] += float(row.get("usd") or 0.0)
        return calls, dict(usd)

    @staticmethod
    def summarize(rows: list[dict]) -> list[dict]:
        """One line per provider and model, with failed calls counted by kind."""
        out: dict[tuple[str, str], dict] = {}
        for row in rows:
            key = (str(row.get("provider") or "?"), str(row.get("model") or ""))
            agg = out.setdefault(
                key,
                {"provider": key[0], "model": key[1], "served": [], "calls": 0, "failed": 0, "errors": {},
                 "in": 0, "cached": 0, "out": 0, "usd": 0.0},
            )
            agg["calls"] += 1
            if not row.get("ok"):
                kind = error_kind(row.get("error"))
                agg["failed"] += 1
                agg["errors"][kind] = agg["errors"].get(kind, 0) + 1
            served = row.get("served")
            if served and not same_model(key[1], served) and served not in agg["served"]:
                agg["served"].append(served)
            agg["in"] += int(row.get("in") or 0) + int(row.get("cache_write") or 0)
            agg["cached"] += int(row.get("cached") or 0)
            agg["out"] += int(row.get("out") or 0)
            agg["usd"] = round(agg["usd"] + float(row.get("usd") or 0.0), 6)
        return [out[key] for key in sorted(out)]

    @staticmethod
    def recent_errors(rows: list[dict], limit: int = 10) -> list[dict]:
        """The latest failed calls, newest first."""
        failed = [{**r, "kind": error_kind(r.get("error"))} for r in rows if not r.get("ok")]
        return sorted(failed, key=lambda r: str(r.get("ts") or ""), reverse=True)[:limit]
