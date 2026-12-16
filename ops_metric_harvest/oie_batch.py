"""Headless batch fetch: the plan, and the fetch of one unit.

A unit is one UTC day for one chunk of objects of one kind. One POST per
unit; each finished unit is one file. The desktop runner (``oie_run.ScaleRun``)
is a separate thing and stays out of this module.
"""

from __future__ import annotations

import csv
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from .client import SessionExpiredError
from .engine import decode_stat_keys, request_interval, split_key, stat_interval_seconds
from .oie_csv import TableWriter

#: The milliseconds one UTC day holds; every unit is exactly this long.
DAY_MS = 86400000
#: The real API's hard cap on resourceIds per stats query.
ID_CAP = 1000
#: Five-minute buckets in a UTC day: the sample estimate's own unit.
SAMPLES_PER_DAY = 288
#: The one cadence the batch fetches: five-minute AVG.
INTERVAL_SECONDS = 300


def load_metric_fields(path: str) -> Dict[str, List[str]]:
    """``{kind: [stat keys]}`` from a CSV headed ``ResourceKind,statKeys``.

    The first cell of a line is the kind; every cell after it is one stat key,
    kept exactly - keys hold ``|``, ``:`` and spaces. Blank lines and blank
    cells are skipped and a repeated key for a kind is kept once, in order. A
    missing header, or a file where no kind carries keys, is a one-line error.
    """
    with open(path, newline='', encoding='utf-8-sig') as handle:
        rows = list(csv.reader(handle))
    if not rows or [cell.strip() for cell in rows[0]] != ['ResourceKind', 'statKeys']:
        raise ValueError('The metrics file must start with the header ResourceKind,statKeys')
    fields: Dict[str, List[str]] = {}
    for number, row in enumerate(rows[1:], start=2):
        cells = [cell.strip() for cell in row]
        kept = [cell for cell in cells if cell]
        if not kept:
            continue
        if not cells[0]:
            # A blank kind cell with keys after it is a mistake, never a
            # kindless row to skip and never a key promoted to a kind.
            raise ValueError(f'Line {number}: the kind cell is blank but stat keys are present')
        keys = fields.setdefault(cells[0], [])
        for key in cells[1:]:
            if key and key not in keys:
                keys.append(key)
    fields = {kind: keys for kind, keys in fields.items() if keys}
    if not fields:
        raise ValueError('The metrics file names no kind with stat keys')
    return fields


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


def fetch_metric_unit(client: Any, unit: Dict[str, Any], directory: str) -> Dict[str, Any]:
    """Fetch one unit and write it: ``<unit>.csv``, then ``<unit>.json`` last.

    Exactly one POST /resources/stats/query. Only rows whose object and key the
    unit asked for, and whose timestamp falls in ``[begin, end)``, are written.
    The sidecar JSON is the done marker; on any exception no file for the unit
    remains. Returns the sidecar.
    """
    body = {"resourceId": list(unit["objects"]), "statKey": list(unit["keys"]),
            "begin": unit["begin"], "end": unit["end"], "rollUpType": "AVG"}
    interval_type, quantifier = request_interval(INTERVAL_SECONDS)
    body["intervalType"], body["intervalQuantifier"] = interval_type, quantifier
    stem = os.path.join(directory, unit["id"])
    csv_tmp, json_tmp, csv_path, json_path = stem + ".csv.tmp", stem + ".json.tmp", stem + ".csv", stem + ".json"
    try:
        started = time.perf_counter()
        answer = client._request("POST", "/resources/stats/query", body=body)
        seconds = time.perf_counter() - started
        # Only {"values": [...]} is a stats answer: a missing or wrong-shaped
        # envelope is a failed unit, never an empty one. {"values": []} is the
        # captured valid empty.
        if not isinstance(answer, dict) or not isinstance(answer.get("values"), list):
            raise ValueError('The stats answer is not an object with a "values" list')
        wanted_ids, wanted_keys = set(unit["objects"]), set(unit["keys"])
        # (object, key) -> timestamp -> the values seen at it; and the cadence the answer reports.
        series: Dict[Tuple[str, str], Dict[int, List[float]]] = {}
        cadence: Dict[Tuple[str, str], Tuple[str, Any]] = {}
        for row in answer["values"]:
            identifier = row.get("resourceId")
            if identifier not in wanted_ids:
                continue
            for stat in (row.get("stat-list") or {}).get("stat") or []:
                key = (stat.get("statKey") or {}).get("key")
                if key not in wanted_keys:
                    continue
                if "rollUpType" not in stat:
                    raise ValueError("A stats entry carries no rollUpType")
                times, values = stat.get("timestamps") or [], stat.get("data") or []
                if len(times) != len(values):
                    raise ValueError("History response has unequal timestamp and value counts")
                cadence.setdefault((identifier, key), (stat["rollUpType"], stat_interval_seconds(stat)))
                points = series.setdefault((identifier, key), {})
                for stamp, value in zip(times, values):
                    if value is not None and unit["begin"] <= stamp < unit["end"]:
                        points.setdefault(stamp, []).append(value)
        writer = TableWriter("metrics.csv", csv_tmp)
        pairs: List[Dict[str, Any]] = []
        for (identifier, key) in sorted(series):
            points = series[(identifier, key)]
            if not points:
                continue
            rollup, interval = cadence[(identifier, key)]
            base_key, instance = split_key(key)
            stamps = sorted(points)
            histogram: Dict[str, int] = {}
            for index in range(len(stamps) - 1):
                gap = str((stamps[index + 1] - stamps[index]) // 1000)
                histogram[gap] = histogram.get(gap, 0) + 1
            rows = conflicts = 0
            for stamp in stamps:
                values = points[stamp]
                conflict = int(len(set(values)) > 1)
                for value in sorted(set(values)):
                    writer.write(**{"pass": 1, "object_id": identifier, "stat_key": key,
                                    "base_key": base_key, "instance": instance, "timestamp": stamp,
                                    "value": value, "unit": "", "rollup": rollup,
                                    "interval_seconds": interval, "conflict": conflict})
                    rows += 1
                    conflicts += conflict
            pairs.append({"object_id": identifier, "key": key, "rows": rows,
                          "first_timestamp": stamps[0], "last_timestamp": stamps[-1],
                          "conflicts": conflicts, "gap_histogram": histogram})
        digest = writer.close()
        # Item 9: the answer's size and the request's time ride in the sidecar,
        # outside the CSV, so neither changes its sha256. The client hands back
        # the parsed answer, so the size is its JSON encoding.
        sidecar = {"rows": writer.rows, "sha256": digest, "pairs": pairs,
                   "response_bytes": len(json.dumps(answer).encode("utf-8")),
                   "seconds": seconds}
        with open(json_tmp, "w", encoding="utf-8") as handle:
            json.dump(sidecar, handle, sort_keys=True)
            handle.write("\n")
        os.replace(csv_tmp, csv_path)
        os.replace(json_tmp, json_path)
        return sidecar
    except BaseException:
        # No half-unit: nothing for this unit remains, whatever went wrong.
        for path in (csv_path, json_path, csv_tmp, json_tmp):
            try:
                os.remove(path)
            except OSError:
                pass
        raise


def run_metric_units(client: Any, plan: Dict[str, Any], directory: str,
                     progress: Optional[Callable[[int, int], None]] = None) -> Dict[str, int]:
    """Fetch every unit of the plan, one at a time, in plan order.

    A unit that raises is counted failed and the run goes on; a session
    expiry stops it and the remaining units are not attempted. ``progress``
    is called with (number, total) after each unit that got its turn, the
    expired one included. Returns the run's tally.
    """
    units = plan["units"]
    done = failed = not_attempted = samples = 0
    stopped = False
    for number, unit in enumerate(units, start=1):
        try:
            sidecar = fetch_metric_unit(client, unit, directory)
        except SessionExpiredError:
            # The token is gone: this unit failed and the rest are not attempted.
            failed += 1
            not_attempted = len(units) - number
            stopped = True
        except Exception:
            failed += 1
        else:
            done += 1
            samples += sidecar["rows"]
        if progress is not None:
            progress(number, len(units))
        if stopped:
            break
    return {"done": done, "failed": failed, "not_attempted": not_attempted,
            "samples": samples}


def discover_stat_keys(client: Any, object_id: str, directory: str) -> Optional[List[str]]:
    """The stat keys one object lists, saved to ``directory/statkeys/<id>.json``.

    One GET /resources/{id}/statkeys per object, decoded with ``decode_stat_keys``
    and saved atomically. An existing file is read and no request is made. A
    malformed answer or any HTTP error is None with no file left; a session
    expiry is raised, never swallowed.
    """
    target = os.path.join(directory, 'statkeys', object_id + '.json')
    if os.path.exists(target):
        try:
            with open(target, encoding='utf-8') as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return None
    tmp = target + '.tmp'
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        answer = client._request('GET', '/resources/' + quote(object_id, safe='') + '/statkeys')
        keys = decode_stat_keys(answer)
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(keys, handle)
        os.replace(tmp, target)
        return keys
    except SessionExpiredError:
        raise
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None
