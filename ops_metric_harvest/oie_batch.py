"""Headless batch fetch: the plan, and the fetch of one unit.

A unit is one UTC day for one chunk of objects of one kind. One POST per
unit; each finished unit is one file. The desktop runner (``oie_run.ScaleRun``)
is a separate thing and stays out of this module.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List

#: The milliseconds one UTC day holds; every unit is exactly this long.
DAY_MS = 86400000
#: The real API's hard cap on resourceIds per stats query.
ID_CAP = 1000
#: Five-minute buckets in a UTC day: the sample estimate's own unit.
SAMPLES_PER_DAY = 288


def build_plan(objects: List[Dict[str, Any]], fields: Dict[str, List[str]], now_ms: int,
               days: int = 30, sample_budget: int = 200000) -> Dict[str, Any]:
    """The whole fetch as plain data: no network, no clock, no files.

    ``objects`` are ``{"id", "adapter_kind", "kind"}`` records and ``fields`` maps
    a kind to its stat keys. The window is ``days`` UTC days ending at ``now_ms``
    rounded down to midnight. Objects of one kind sort by id and cut into chunks
    small enough for the sample budget; each kind-day-chunk is one unit.
    """
    end = now_ms - now_ms % DAY_MS
    begin = end - days * DAY_MS
    by_kind: Dict[str, List[str]] = {}
    for obj in objects:
        by_kind.setdefault(obj["kind"], []).append(obj["id"])
    kinds: Dict[str, Dict[str, Any]] = {}
    units: List[Dict[str, Any]] = []
    for kind in sorted(by_kind):
        keys = list(fields.get(kind) or [])
        ids = sorted(set(by_kind[kind]))
        if not keys or not ids:
            # A kind with no keys to ask or no objects to ask for plans nothing.
            continue
        chunk_size = min(ID_CAP, max(1, sample_budget // (len(keys) * SAMPLES_PER_DAY)))
        chunks = [ids[index:index + chunk_size] for index in range(0, len(ids), chunk_size)]
        kinds[kind] = {"keys": keys, "chunks": chunks}
        for day in range(days):
            day_begin = begin + day * DAY_MS
            day_end = day_begin + DAY_MS
            stamp = datetime.fromtimestamp(day_begin / 1000, tz=timezone.utc).date().isoformat()
            for number, chunk in enumerate(chunks, start=1):
                units.append({
                    "id": f"metrics-{stamp}-{kind}-{number:03d}",
                    "begin": day_begin,
                    "end": day_end,
                    "kind": kind,
                    "keys": list(keys),
                    "objects": list(chunk),
                })
    return {"begin": begin, "end": end, "days": days, "sample_budget": sample_budget,
            "kinds": kinds, "units": units}
