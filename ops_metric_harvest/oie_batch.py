"""Headless batch fetch: the plan, and the fetch of one unit.

A unit is one UTC day for one chunk of objects of one kind. One POST per
unit; each finished unit is one file. The desktop runner (``oie_run.ScaleRun``)
is a separate thing and stays out of this module.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from .client import SessionExpiredError
from .engine import decode_latest_property, decode_stat_keys, request_interval, split_key, stat_interval_seconds
from .oie_csv import TableWriter, classify_property_value, format_timestamp

#: The milliseconds one UTC day holds; every unit is exactly this long.
DAY_MS = 86400000
#: The real API's hard cap on resourceIds per stats query.
ID_CAP = 1000
#: Five-minute buckets in a UTC day: the sample estimate's own unit.
SAMPLES_PER_DAY = 288
#: The one cadence the batch fetches: five-minute AVG.
INTERVAL_SECONDS = 300

#: The chunk size of a property unit: one latest-property POST per chunk.
PROP_CAP = 100

#: The marker a property key carries to stand for any instance: "group:*|leaf".
WILDCARD_MARK = ":*|"


def check_wildcard_key(key: Any) -> None:
    """A star in a property key is legal ONLY as the whole instance in
    ``group:*|leaf``: exactly one ":*|", a star-free non-empty group and a
    star-free non-empty leaf. Any other key holding a star raises ValueError
    naming the key. Keys with no star pass untouched."""
    text = str(key)
    if "*" not in text:
        return
    parts = text.split(WILDCARD_MARK)
    if len(parts) == 2 and parts[0] and parts[1] and text.count("*") == 1:
        return
    raise ValueError(f'property key {text!r}: a star is legal only as the whole instance in '
                     'group:*|leaf - a non-empty group, ":*|" and a non-empty leaf')


def load_metric_fields(path: str, keys_header: str = 'statKeys',
                       data: Optional[bytes] = None) -> Dict[str, List[str]]:
    """``{kind: [keys]}`` from a CSV headed ``ResourceKind,<keys_header>``.

    The metrics file names its key column ``statKeys`` and the properties file
    ``propertyKeys``; pass ``keys_header`` for the latter. The first cell of a
    line is the kind; every cell after it is one key, kept exactly - keys hold
    ``|``, ``:`` and spaces. Blank lines and blank cells are skipped and a
    repeated key for a kind is kept once, in order. A missing header, or a file
    where no kind carries keys, is a one-line error.

    ``data``, when given, is the file's bytes to parse instead of re-opening
    ``path`` (fix 5, finding 9): the caller then digests exactly the bytes it
    parsed, and a second read can never see different content.
    """
    if data is None:
        with open(path, newline='', encoding='utf-8-sig') as handle:
            rows = list(csv.reader(handle))
    else:
        rows = list(csv.reader(io.StringIO(data.decode('utf-8-sig'), newline='')))
    if not rows or [cell.strip() for cell in rows[0]] != ['ResourceKind', keys_header]:
        raise ValueError(f'The metrics file must start with the header ResourceKind,{keys_header}')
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


def _unique_keys(keys) -> List[str]:
    """The keys with the repeats removed: the first spelling, in order."""
    seen, unique = set(), []
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def build_plan(objects: List[Dict[str, Any]], fields: Dict[str, List[str]], now_ms: int,
               days: int = 30, sample_budget: int = 200000,
               property_fields: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    """The whole fetch as plain data: no network, no clock, no files.

    ``objects`` are ``{"id", "adapter_kind", "kind"}`` records and ``fields`` maps
    a kind to its stat keys. The window is ``days`` UTC days ending at ``now_ms``
    rounded down to midnight. Objects of one kind sort by id and cut into chunks
    small enough for the sample budget; each kind-day-chunk is one unit.

    ``property_fields``, when given, maps a kind to its property keys and adds
    one unit per kind-chunk of at most 100 objects to ``prop_units``, after all
    the metric units. With no property_fields the plan has no ``prop_units``.
    """
    end = now_ms - now_ms % DAY_MS
    begin = end - days * DAY_MS
    by_kind: Dict[str, List[str]] = {}
    for obj in objects:
        by_kind.setdefault(obj["kind"], []).append(obj["id"])
    kinds: Dict[str, Dict[str, Any]] = {}
    units: List[Dict[str, Any]] = []
    for kind in sorted(by_kind):
        keys = _unique_keys(fields.get(kind) or [])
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
    plan = {"begin": begin, "end": end, "days": days, "sample_budget": sample_budget,
            "kinds": kinds, "units": units}
    prop_units: List[Dict[str, Any]] = []
    for kind in sorted(property_fields or {}):
        keys = _unique_keys(property_fields[kind] or [])
        for key in keys:
            check_wildcard_key(key)  # a malformed wildcard fails the plan by name
        ids = sorted(set(by_kind.get(kind) or []))
        if not keys or not ids:
            continue
        # A key carrying ":*|" is a per-instance (wildcard) key: the latest-
        # property POST has no wildcard, so these leave the ordinary units for
        # their own, one GET per object, after that kind's ordinary units.
        ordinary = [key for key in keys if WILDCARD_MARK not in key]
        wild = [key for key in keys if WILDCARD_MARK in key]
        if ordinary:
            for number, index in enumerate(range(0, len(ids), PROP_CAP), start=1):
                prop_units.append({
                    "id": f"props-{kind}-{number:03d}",
                    "kind": kind,
                    "keys": list(ordinary),
                    "objects": ids[index:index + PROP_CAP],
                })
        if wild:
            for number, index in enumerate(range(0, len(ids), PROP_CAP), start=1):
                prop_units.append({
                    "id": f"propsw-{kind}-{number:03d}",
                    "kind": kind,
                    "keys": list(wild),
                    "objects": ids[index:index + PROP_CAP],
                    "wildcard": True,
                })
    if prop_units:
        plan["prop_units"] = prop_units
    return plan


def fetch_metric_unit(client: Any, unit: Dict[str, Any], directory: str,
                      plan_id: Optional[str] = None) -> Dict[str, Any]:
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
    writer: Optional[TableWriter] = None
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
        if plan_id is not None:
            # Fix 4 (finding 3): the sidecar is bound to the plan that
            # fetched it - a sidecar from another plan is not done.
            sidecar["plan_id"] = plan_id
        with open(json_tmp, "w", encoding="utf-8") as handle:
            json.dump(sidecar, handle, sort_keys=True)
            handle.write("\n")
        os.replace(csv_tmp, csv_path)
        os.replace(json_tmp, json_path)
        return sidecar
    except BaseException:
        # No half-unit: nothing for this unit remains, whatever went wrong.
        # Windows cannot delete an open file, so every handle closes FIRST.
        if writer is not None:
            try:
                writer.close()
            except OSError:
                pass
        for path in (csv_path, json_path, csv_tmp, json_tmp):
            try:
                os.remove(path)
            except OSError:
                pass
        raise


def _wildcard_pattern(key: str) -> Tuple[str, str]:
    """The ``(prefix, suffix)`` a wildcard key matches, both lowercased.

    ``virtualDisk:*|datastore`` matches every name starting with
    ``virtualDisk:``, ending with ``|datastore`` and with a non-empty
    instance between - the instance may itself hold colons, like ``scsi0:0``.
    """
    group, _, leaf = str(key).partition(":*")
    return (group + ":").lower(), leaf.lower()


def _fetch_wildcard_unit(client: Any, unit: Dict[str, Any], directory: str,
                         secrets: Optional[List[str]],
                         plan_id: Optional[str] = None) -> Dict[str, Any]:
    """One GET /resources/{id}/properties per object, in order; no POST.

    Every answered property whose name matches one of the unit's wildcard
    keys becomes one properties.csv row: the answered spelling as its
    property key, no source timestamp (the GET carries none), and the
    observation time of THAT object's request. Held secrets are redacted
    from the values. The sidecar counts the rows per (object, wildcard key).
    """
    patterns = [_wildcard_pattern(key) for key in unit["keys"]]
    stem = os.path.join(directory, unit["id"])
    csv_tmp, json_tmp, csv_path, json_path = stem + ".csv.tmp", stem + ".json.tmp", stem + ".csv", stem + ".json"
    writer: Optional[TableWriter] = None
    try:
        started = time.perf_counter()
        response_bytes = 0
        pairs: List[Dict[str, Any]] = []
        rows = 0
        requests = 0
        writer = TableWriter("properties.csv", csv_tmp)
        for object_id in unit["objects"]:
            observed_at = int(time.time() * 1000)
            requests += 1
            answer = client._request("GET", "/resources/" + quote(object_id, safe="") + "/properties")
            response_bytes += len(json.dumps(answer).encode("utf-8"))
            # Only {"property": [...]} is a per-object properties answer.
            if not isinstance(answer, dict) or not isinstance(answer.get("property"), list):
                raise ValueError('The properties answer is not an object with a "property" list')
            # An answer naming another object is another object's answer: the
            # unit fails before a single row is written.
            if "resourceId" in answer and answer["resourceId"] != object_id:
                raise ValueError(
                    f'The properties answer for {object_id} names {answer["resourceId"]!r}')
            matched = {key: 0 for key in unit["keys"]}
            for prop in answer["property"]:
                name = prop.get("name")
                if name is None:
                    continue
                value = prop.get("value")
                if secrets:
                    # A held credential is redacted from the answered name as
                    # well as the value: nothing held reaches a written file.
                    name = redact_secrets(name, secrets)
                    value = redact_secrets(value, secrets)
                lowered = str(name).lower()
                hits = [(key, prefix, suffix) for key, (prefix, suffix) in zip(unit["keys"], patterns)
                        if (lowered.startswith(prefix) and lowered.endswith(suffix)
                            and len(lowered) > len(prefix) + len(suffix))]
                for key, _prefix, _suffix in hits:
                    matched[key] += 1
                if hits:
                    # One answered property writes at most ONE row, however
                    # many of the unit's keys it matches; each matched key
                    # still counts it.
                    writer.write(**{"pass": 1, "object_id": object_id, "property_key": name,
                                    "value": value, "source_type": "",
                                    "observed_at": observed_at, "source_timestamp": None})
                    rows += 1
            for key in unit["keys"]:
                pairs.append({"object_id": object_id, "key": key, "rows": matched[key]})
        digest = writer.close()
        sidecar = {"rows": rows, "requests": requests, "sha256": digest, "pairs": pairs,
                   "response_bytes": response_bytes,
                   "seconds": time.perf_counter() - started}
        if plan_id is not None:
            # Fix 4 (finding 3): the sidecar is bound to the plan that
            # fetched it - a sidecar from another plan is not done.
            sidecar["plan_id"] = plan_id
        with open(json_tmp, "w", encoding="utf-8") as handle:
            json.dump(sidecar, handle, sort_keys=True)
            handle.write("\n")
        os.replace(csv_tmp, csv_path)
        os.replace(json_tmp, json_path)
        return sidecar
    except BaseException:
        # No half-unit: nothing for this unit remains, whatever went wrong.
        # Windows cannot delete an open file, so every handle closes FIRST.
        if writer is not None:
            try:
                writer.close()
            except OSError:
                pass
        for path in (csv_path, json_path, csv_tmp, json_tmp):
            try:
                os.remove(path)
            except OSError:
                pass
        raise


def fetch_property_unit(client: Any, unit: Dict[str, Any], directory: str,
                        observed_at: Any, secrets: Optional[List[str]] = None,
                        plan_id: Optional[str] = None) -> Dict[str, Any]:
    """Fetch one property unit and write it: ``<unit>.csv``, then ``<unit>.json``
    last.

    Exactly one POST /resources/properties/latest/query. One properties.csv row
    per (requested object, requested key) that came back, with the value the
    LAST element of the entry's ``values`` or ``data`` carries; unasked objects
    and keys are ignored and an absent object simply has no rows. Any held
    credential in ``secrets`` is replaced by [REDACTED] inside a written value,
    the same redaction the plan and the provenance get. The sidecar
    JSON is the done marker; on any exception no file for the unit remains.
    Returns the sidecar.

    A wildcard unit (``"wildcard": true``) is the exception: it makes one
    GET /resources/{id}/properties per object instead of one POST, its rows
    take the answered spelling and no source timestamp, and ``observed_at``
    is taken at each object's own request, not passed in.
    """
    if unit.get("wildcard"):
        return _fetch_wildcard_unit(client, unit, directory, secrets, plan_id)
    body = {"resourceIds": list(unit["objects"]), "propertyKeys": list(unit["keys"])}
    stem = os.path.join(directory, unit["id"])
    csv_tmp, json_tmp, csv_path, json_path = stem + ".csv.tmp", stem + ".json.tmp", stem + ".csv", stem + ".json"
    writer: Optional[TableWriter] = None
    try:
        started = time.perf_counter()
        answer = client._request("POST", "/resources/properties/latest/query", body=body)
        seconds = time.perf_counter() - started
        # Only {"values": [...]} is a latest-property answer: a missing or
        # wrong-shaped envelope is a failed unit. {"values": []} is empty.
        if not isinstance(answer, dict) or not isinstance(answer.get("values"), list):
            raise ValueError('The latest-property answer is not an object with a "values" list')
        wanted_ids = set(unit["objects"])
        # A real server sometimes answers a statKey in a different letter case
        # than was asked. Each asked pair takes the answer whose statKey equals
        # it exactly, else the case-insensitive one. The CSV and the coverage
        # carry the ASKED spelling.
        answers: Dict[str, List[Tuple[str, Any, Any]]] = {}
        for row in answer["values"]:
            identifier = row.get("resourceId")
            if identifier not in wanted_ids:
                continue
            for entry in (row.get("property-contents") or {}).get("property-content") or []:
                key = entry.get("statKey")
                if key is None:
                    continue
                value, stamp = decode_latest_property(entry)
                answers.setdefault(identifier, []).append((str(key), value, stamp))
        written: Dict[Tuple[str, str], Tuple[Any, Any]] = {}
        for identifier in unit["objects"]:
            for key in unit["keys"]:
                entries = answers.get(identifier) or []
                entry = next((e for e in entries if e[0] == key), None)
                if entry is None:
                    lowered = str(key).lower()
                    entry = next((e for e in entries if e[0].lower() == lowered), None)
                if entry is not None:
                    value, stamp = entry[1:]
                    if secrets:
                        # A server may echo a held credential into a value; it
                        # never reaches a written file.
                        value = redact_secrets(value, secrets)
                    written[(identifier, key)] = (value, stamp)
        writer = TableWriter("properties.csv", csv_tmp)
        pairs: List[Dict[str, Any]] = []
        for (identifier, key) in sorted(written):
            value, stamp = written[(identifier, key)]
            kind, _text = classify_property_value(value)
            writer.write(**{"pass": 1, "object_id": identifier, "property_key": key,
                            "value": value, "source_type": "", "observed_at": observed_at,
                            "source_timestamp": stamp})
            pairs.append({"object_id": identifier, "key": key,
                          "empty": kind in ("null", "empty")})
        digest = writer.close()
        sidecar = {"rows": writer.rows, "sha256": digest, "pairs": pairs,
                   "response_bytes": len(json.dumps(answer).encode("utf-8")),
                   "seconds": seconds}
        if plan_id is not None:
            # Fix 4 (finding 3): the sidecar is bound to the plan that
            # fetched it - a sidecar from another plan is not done.
            sidecar["plan_id"] = plan_id
        with open(json_tmp, "w", encoding="utf-8") as handle:
            json.dump(sidecar, handle, sort_keys=True)
            handle.write("\n")
        os.replace(csv_tmp, csv_path)
        os.replace(json_tmp, json_path)
        return sidecar
    except BaseException:
        # No half-unit: nothing for this unit remains, whatever went wrong.
        # Windows cannot delete an open file, so every handle closes FIRST.
        if writer is not None:
            try:
                writer.close()
            except OSError:
                pass
        for path in (csv_path, json_path, csv_tmp, json_tmp):
            try:
                os.remove(path)
            except OSError:
                pass
        raise


class _UnitExpired(Exception):
    """One unit's session expired and the run has no second chance for it:
    the unit failed and the rest are not attempted."""


def _one_sign_in_between_completions(relogin: Optional[Callable[[], Any]]):
    """The run's re-sign-in with rule 3's guard against sign-in spins.

    After a sign-in, the next expiry earns another sign-in only if a unit
    completed in between - whatever the replay failed with. A replay that
    fails for any reason completes no unit, so with one still outstanding
    the guarded callable raises ``_UnitExpired``: the expiry stops the run
    as an expiry, and two sign-ins with nothing completed between them can
    never happen. Returns the (possibly None) callable to hand the fetcher
    and the state the runner marks when a unit completes.
    """
    state = {'signed': False, 'completed': True}
    if relogin is None:
        return None, state

    def guarded():
        if state['signed'] and not state['completed']:
            raise _UnitExpired()
        state['signed'] = True
        state['completed'] = False
        relogin()

    return guarded, state


def _fetch_with_one_relogin(relogin: Optional[Callable[[], Any]],
                            attempt: Callable[[], Any]) -> Any:
    """Run one unit's fetch, with at most one sign-in and one replay.

    ``attempt`` is a zero-argument callable that fetches the unit. On a
    ``SessionExpiredError`` the run signs in once through ``relogin`` and
    replays the SAME unit. A sign-in that raises, or a replay that expires
    again, raises ``_UnitExpired``: the unit failed and the run stops on it.
    Any other error the replay raises is the unit's own failure and travels
    on untouched. With ``relogin`` None the first expiry is final, exactly as
    before.
    """
    try:
        return attempt()
    except SessionExpiredError:
        pass
    if relogin is None:
        raise _UnitExpired()
    try:
        relogin()
    except Exception:
        raise _UnitExpired() from None
    try:
        return attempt()
    except SessionExpiredError:
        raise _UnitExpired() from None


def run_metric_units(client: Any, plan: Dict[str, Any], directory: str,
                     progress: Optional[Callable[[int, int], None]] = None,
                     relogin: Optional[Callable[[], Any]] = None) -> Dict[str, int]:
    """Fetch every unit of the plan, one at a time, in plan order.

    A unit that raises is counted failed and the run goes on; a session
    expiry stops it and the remaining units are not attempted. ``relogin``,
    when given, signs the run back in once on an expiry and the SAME unit is
    replayed; if that sign-in fails or the replay expires again the unit is
    exactly what an expiry was before. A replay that completes no unit earns
    no further sign-in: two sign-ins with no completed unit between them
    stop the run as an expiry. ``progress``
    is called with (number, total) after each unit that got its turn, the
    expired one included. Returns the run's tally, with the id of every
    failed unit mapped to "denied" (HTTP 403) or "failed".
    """
    units = plan["units"]
    done = failed = not_attempted = samples = 0
    errors: Dict[str, str] = {}
    stopped = False
    relogin, guard = _one_sign_in_between_completions(relogin)
    for number, unit in enumerate(units, start=1):
        try:
            sidecar = _fetch_with_one_relogin(
                relogin, lambda: fetch_metric_unit(client, unit, directory,
                                                   plan_id=plan.get('plan_id')))
        except _UnitExpired:
            # The token is gone and no second sign-in is left for this unit:
            # it failed and the rest are not attempted. All carry "expired".
            failed += 1
            for later in units[number - 1:]:
                errors[later["id"]] = "expired"
            not_attempted = len(units) - number
            stopped = True
        except Exception as exc:
            failed += 1
            errors[unit["id"]] = "denied" if getattr(exc, "status", None) == 403 else "failed"
        else:
            done += 1
            samples += sidecar["rows"]
            guard["completed"] = True
        if progress is not None:
            progress(number, len(units))
        if stopped:
            break
    return {"done": done, "failed": failed, "not_attempted": not_attempted,
            "samples": samples, "errors": errors}


def run_property_units(client: Any, plan: Dict[str, Any], directory: str,
                       secrets: Optional[List[str]] = None,
                       relogin: Optional[Callable[[], Any]] = None) -> Dict[str, int]:
    """Fetch the plan's property units, one at a time, in plan order.

    The same discipline as ``run_metric_units``, ``relogin`` included: a unit
    that raises is counted failed and the run goes on; a session expiry stops
    it and the remaining units are not attempted, all of them carrying
    "expired". A replay that completes no unit earns no further sign-in, as
    in the metric phase. There are no
    samples: the tally is done, failed, not_attempted and the errors map.
    ``secrets`` rides through to every unit for value redaction. Each unit's
    ``observed_at`` is taken when THAT unit's request is made.
    """
    units = plan.get("prop_units") or []
    done = failed = not_attempted = 0
    errors: Dict[str, str] = {}
    stopped = False
    relogin, guard = _one_sign_in_between_completions(relogin)
    for number, unit in enumerate(units, start=1):
        try:
            _fetch_with_one_relogin(
                relogin,
                lambda: fetch_property_unit(client, unit, directory, int(time.time() * 1000),
                                            secrets=secrets, plan_id=plan.get('plan_id')))
        except _UnitExpired:
            failed += 1
            for later in units[number - 1:]:
                errors[later["id"]] = "expired"
            not_attempted = len(units) - number
            stopped = True
        except Exception as exc:
            failed += 1
            errors[unit["id"]] = "denied" if getattr(exc, "status", None) == 403 else "failed"
        else:
            done += 1
            guard["completed"] = True
        if stopped:
            break
    return {"done": done, "failed": failed, "not_attempted": not_attempted, "errors": errors}


def unit_sidecar(unit: Dict[str, Any], units_dir: str,
                 plan_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The unit's sidecar when its data file verifies, else None: not done.

    The packager's own check (``_check_fragment``), applied to one unit: the
    sidecar must exist and read as a JSON object, the CSV must exist, and the
    CSV's sha256 must equal the sidecar's. A unit answered with nothing is
    done - its sidecar simply carries zero rows. When ``plan_id`` is given,
    the sidecar must also carry exactly that plan's id (fix 4, finding 3):
    a sidecar from another plan, or with none, is not done.
    """
    sidecar_path = os.path.join(units_dir, unit["id"] + ".json")
    csv_path = os.path.join(units_dir, unit["id"] + ".csv")
    try:
        with open(sidecar_path, encoding="utf-8") as handle:
            sidecar = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(sidecar, dict) or not os.path.isfile(csv_path):
        return None
    if plan_id is not None and sidecar.get("plan_id") != plan_id:
        return None
    digest = hashlib.sha256()
    try:
        with open(csv_path, "rb") as handle:
            while chunk := handle.read(65536):
                digest.update(chunk)
    except OSError:
        # Fix 8 (finding 7): a data file that cannot be OPENED or READ while
        # checking the unit is not done - the resume refetches it - never a
        # crash: the same verdict as a missing file or a mismatched digest.
        return None
    if digest.hexdigest() != sidecar.get("sha256"):
        return None
    return sidecar


def unit_is_done(unit: Dict[str, Any], units_dir: str,
                 plan_id: Optional[str] = None) -> bool:
    """Whether the unit counts as done: its sidecar exists and matches its
    data file (and the given plan's id, when one is given). A missing,
    unreadable or mismatched sidecar is not done."""
    return unit_sidecar(unit, units_dir, plan_id) is not None


def clear_temp_files(directory: str) -> None:
    """Remove ``*.tmp`` leftovers inside one directory - an interrupted unit
    or key discovery leaves them, and a resume clears them before fetching.
    Nothing outside the directory is touched; a missing directory is fine."""
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if name.endswith(".tmp"):
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass


def clear_unit_files(unit: Dict[str, Any], units_dir: str) -> None:
    """Remove one unit's own files - data, sidecar and temps - so a refetch
    starts from nothing. A file that is not there is fine."""
    stem = os.path.join(units_dir, unit["id"])
    for suffix in (".csv", ".json", ".csv.tmp", ".json.tmp"):
        try:
            os.unlink(stem + suffix)
        except OSError:
            pass


def redact_secrets(value: Any, secrets: List[str]) -> Any:
    """Every occurrence of any secret inside any string value AND any
    dictionary key becomes [REDACTED]; lists and dicts are walked, everything
    else passes through.

    The one redaction behind provenance, the plan and the statkeys cache:
    whatever a server reflects, no held credential reaches a written file -
    a secret reflected into a structured answer's KEYS is redacted exactly as
    one reflected into a value is.
    """
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, '[REDACTED]')
        return value
    if isinstance(value, list):
        return [redact_secrets(item, secrets) for item in value]
    if isinstance(value, dict):
        return {redact_secrets(key, secrets): redact_secrets(item, secrets)
                for key, item in value.items()}
    return value


def _read_statkeys_cache(path: str) -> Optional[List[str]]:
    """The statkeys cache at ``path``, or None when it is not a JSON list of
    strings. An empty list is valid: the object lists no keys. Discovery and
    coverage read the cache through this one reader, so the two never disagree
    about a malformed file."""
    try:
        with open(path, encoding='utf-8') as handle:
            keys = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        return None
    return keys


def discover_stat_keys(client: Any, object_id: str, directory: str,
                       secrets: Optional[List[str]] = None) -> Optional[List[str]]:
    """The stat keys one object lists, saved to ``directory/statkeys/<id>.json``.

    One GET /resources/{id}/statkeys per object, decoded with ``decode_stat_keys``
    and saved atomically. A valid existing file is read and no request is made;
    a malformed one is ignored and deleted, and the server is asked again. A
    malformed answer or any HTTP error is None with no file left; a session
    expiry is raised, never swallowed. ``secrets``, when given, are redacted
    from the keys before anything is returned or written.
    """
    target = os.path.join(directory, 'statkeys', object_id + '.json')
    if os.path.exists(target):
        keys = _read_statkeys_cache(target)
        if keys is not None:
            return keys
        try:
            os.remove(target)
        except OSError:
            pass
    tmp = target + '.tmp'
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        answer = client._request('GET', '/resources/' + quote(object_id, safe='') + '/statkeys')
        keys = redact_secrets(decode_stat_keys(answer), secrets or [])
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


def _unit_status(unit: Dict[str, Any], sidecars: Dict[str, Any],
                 unit_errors: Dict[str, str]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """One unit's standing: an entry in ``unit_errors`` ("denied", "failed" or
    "expired") wins over any sidecar on disk, for the unit is then exactly what
    the record says it is; else the sidecar if it exists, else "not_attempted"."""
    error = unit_errors.get(unit["id"])
    if error is not None:
        return error, None
    sidecar = sidecars.get(unit["id"])
    if sidecar is not None:
        return "ok", sidecar
    return "not_attempted", None


def build_coverage(plan: Dict[str, Any], units_dir: str, statkeys_dir: str,
                   unit_errors: Dict[str, str]) -> List[Dict[str, Any]]:
    """One coverage row per (object, key) pair in the plan, in plan order.

    A pure function over the files: the plan, the unit sidecars in ``units_dir``,
    the statkeys files in ``statkeys_dir`` and ``unit_errors``. The rows come
    from the plan, never from the answers. The outcome is decided first match
    wins: a denied unit holding the pair, then a failed or not-attempted one,
    then samples anywhere, then a failed key discovery, then the key listed for
    the object ("empty"), then "unsupported". A returned pair carries the sums
    and the range, and its cadence adds up the spacing histograms of all its
    units plus one spacing per pair of consecutive days that both hold samples.
    """
    sidecars: Dict[str, Any] = {}
    for unit in list(plan["units"]) + list(plan.get("prop_units") or []):
        path = os.path.join(units_dir, unit["id"] + ".json")
        try:
            with open(path, encoding="utf-8") as handle:
                sidecars[unit["id"]] = json.load(handle)
        except (OSError, ValueError):
            pass  # no sidecar, or an unreadable one: the unit failed

    # The pairs, in plan order, exactly once each.
    pairs: List[Tuple[str, str]] = []
    seen = set()
    for unit in plan["units"]:
        for object_id in unit["objects"]:
            for key in unit["keys"]:
                if (object_id, key) not in seen:
                    seen.add((object_id, key))
                    pairs.append((object_id, key))

    statkeys_cache: Dict[str, Optional[List[str]]] = {}

    def statkeys_for(object_id: str) -> Optional[List[str]]:
        if object_id not in statkeys_cache:
            # The same reader discovery writes and rewrites: a malformed file
            # is a failed key discovery, never a key list to trust.
            statkeys_cache[object_id] = _read_statkeys_cache(
                os.path.join(statkeys_dir, 'statkeys', object_id + '.json'))
        return statkeys_cache[object_id]

    rows: List[Dict[str, Any]] = []
    for object_id, key in pairs:
        # A pair belongs only to the units whose object list holds the object
        # AND whose key list holds the key; units of other kinds or other
        # chunks never affect it. Plan order is time order for a pair.
        holding = [(unit, _unit_status(unit, sidecars, unit_errors)) for unit in plan["units"]
                   if object_id in unit["objects"] and key in unit["keys"]]
        row: Dict[str, Any] = {"pass": 1, "object_id": object_id, "field_type": "metric",
                               "field_key": key, "requested_rollup": "AVG",
                               "requested_interval_seconds": INTERVAL_SECONDS}
        denied = any(status == "denied" for _unit, (status, _sidecar) in holding)
        bad = [(unit, status) for unit, (status, _sidecar) in holding
               if status in ("failed", "not_attempted", "expired")]
        entries = []
        for unit, (status, sidecar) in holding:
            if status != "ok":
                continue
            for pair in (sidecar or {}).get("pairs") or []:
                if pair.get("object_id") == object_id and pair.get("key") == key:
                    entries.append((unit, pair))
        if denied:
            row["outcome"], row["detail"] = "denied", "forbidden"
        elif bad:
            row["outcome"] = "failed"
            row["detail"] = {"failed": "unit failed", "not_attempted": "not attempted",
                             "expired": "session expired"}[bad[0][1]]
        elif any(int(pair.get("rows") or 0) > 0 for _unit, pair in entries):
            row["outcome"] = "returned"
            row["samples"] = sum(int(pair.get("rows") or 0) for _unit, pair in entries)
            row["first_timestamp"] = min(pair["first_timestamp"] for _unit, pair in entries)
            row["last_timestamp"] = max(pair["last_timestamp"] for _unit, pair in entries)
            row["conflicts"] = sum(int(pair.get("conflicts") or 0) for _unit, pair in entries)
            # The cadence: every within-unit spacing, plus one spacing between
            # each unit that holds samples and the NEXT unit in time that holds
            # samples for the pair, even when empty days lie between them.
            histogram: Dict[int, int] = {}
            for _unit, pair in entries:
                for spacing, count in (pair.get("gap_histogram") or {}).items():
                    histogram[int(spacing)] = histogram.get(int(spacing), 0) + int(count)
            for here, there in zip(entries, entries[1:]):
                spacing = (int(there[1]["first_timestamp"])
                           - int(here[1]["last_timestamp"])) // 1000
                histogram[spacing] = histogram.get(spacing, 0) + 1
            if histogram:
                # The modal spacing wins; a tie goes to the smaller (as oie_run.py
                # does near line 348: ORDER BY count DESC, seconds LIMIT 1).
                best = max(histogram.values())
                row["actual_interval_seconds"] = min(s for s in histogram if histogram[s] == best)
                row["largest_gap_seconds"] = max(histogram)
        elif statkeys_for(object_id) is None:
            row["outcome"], row["detail"] = "failed", "key discovery failed"
        elif key in statkeys_for(object_id):
            row["outcome"] = "empty"
        else:
            row["outcome"] = "unsupported"
        rows.append(row)

    # The plan's property units: one row per (object, property key), field_type
    # "property", every metric-only column left empty. Outcome, first match
    # wins: a denied unit, then a failed or not-attempted one, then the pair
    # written and not empty ("returned"), written but empty ("empty"), and
    # otherwise "unsupported".
    for unit in plan.get("prop_units") or []:
        status, sidecar = _unit_status(unit, sidecars, unit_errors)
        written = {(pair.get("object_id"), pair.get("key")): pair
                   for pair in (sidecar or {}).get("pairs") or []}
        for object_id in unit["objects"]:
            for key in unit["keys"]:
                row: Dict[str, Any] = {"pass": 1, "object_id": object_id,
                                       "field_type": "property", "field_key": key}
                if status == "denied":
                    row["outcome"], row["detail"] = "denied", "forbidden"
                elif status in ("failed", "not_attempted", "expired"):
                    row["outcome"] = "failed"
                    row["detail"] = {"failed": "unit failed",
                                     "not_attempted": "not attempted",
                                     "expired": "session expired"}[status]
                elif unit.get("wildcard"):
                    # A wildcard pair always came back; its count says returned
                    # or empty - there is no "unsupported" for a wildcard key.
                    pair = written.get((object_id, key)) or {}
                    row["outcome"] = "returned" if int(pair.get("rows") or 0) > 0 else "empty"
                elif (object_id, key) in written and not written[(object_id, key)].get("empty"):
                    row["outcome"] = "returned"
                elif (object_id, key) in written:
                    row["outcome"] = "empty"
                else:
                    row["outcome"] = "unsupported"
                rows.append(row)
    return rows


def _check_fragment(path: str, unit_id: str, sidecar: Dict[str, Any]) -> None:
    """One unit CSV must match its sidecar's digest; name the unit in the error.

    The digest is computed in 64 KiB chunks: a unit fragment can be large
    and packaging must not pull the whole file into memory.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    if digest.hexdigest() != sidecar.get("sha256"):
        raise ValueError(f"unit {unit_id} does not match its sidecar (sha256 mismatch)")


def _import_units(writer: Any, run_dir: str, table: str, units: List[Dict[str, Any]]) -> None:
    """Append each unit fragment through append_table, in plan order.

    A unit with no sidecar on disk contributes nothing. A fragment whose
    digest does not match its sidecar fails the packaging, and a fragment
    the writer refuses names the unit it came from.
    """
    units_dir = os.path.join(run_dir, "units")
    for unit in units or []:
        fragment = os.path.join(units_dir, unit["id"] + ".csv")
        sidecar_path = os.path.join(units_dir, unit["id"] + ".json")
        if not os.path.exists(sidecar_path):
            continue
        with open(sidecar_path, encoding="utf-8") as handle:
            sidecar = json.load(handle)
        _check_fragment(fragment, unit["id"], sidecar)
        try:
            writer.append_table(table, fragment, sidecar.get("rows", 0),
                                sidecar.get("sha256", ""))
        except ValueError as exc:
            raise ValueError(f"unit {unit['id']} was refused for {table}: {exc}") from exc


def _import_scope_rows(writer: Any, run_dir: str) -> None:
    """Read the scope files back and type each row as the writer needs.

    relationships.csv and roots.csv live in the run folder's ``scope``
    subfolder from the walk onward; every row goes in through
    writer.relationship / writer.root with the counts an int and the flag an
    int, so the ZIP rows equal the scope files' rows.
    """
    rel_path = os.path.join(run_dir, "scope", "relationships.csv")
    with open(rel_path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            writer.relationship(**row)
    roots_path = os.path.join(run_dir, "scope", "roots.csv")
    with open(roots_path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            row["depth"] = int(row["depth"])
            row["via_unexported"] = int(row["via_unexported"])
            writer.root(**row)


def _fixed_order(value: Any) -> Any:
    """One fixed key order for a JSON column's value: every nested dict's
    keys sorted, recursively. A fresh run writes identifiers in the order
    the walk received them; a resumed run re-reads the saved scope, whose
    sorted keys differ - the fixed order makes both cells byte-identical."""
    if isinstance(value, dict):
        return {key: _fixed_order(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_fixed_order(item) for item in value]
    return value


def _import_objects(writer: Any, prepared: Dict[str, Any]) -> None:
    """One objects.csv row per kept scope object, in id order.

    The source, identifiers, data status and selection the walk computed
    pass straight through; an entry without them keeps the old defaults.
    kind_name stays empty: the walk never fetched kind names and packaging
    makes no new request to fill it. The identifiers pass through ONE fixed
    key order, so a fresh run and a resumed run write the same bytes.
    """
    for entry in prepared.get("object_details") or []:
        writer.object(object_id=entry["id"], name=entry["name"],
                      kind_key=entry["kind"], adapter_kind_key=entry["adapter_kind"],
                      kind_name=entry.get("kind_name", ""),
                      source_id=entry.get("source_id", ""),
                      source_name=entry.get("source_name", ""),
                      selected_as=entry.get("selected_as", "found_under"),
                      identifiers=_fixed_order(entry.get("identifiers") or []),
                      data_status=entry.get("data_status", ""))


def _import_coverage(writer: Any, rows: List[Dict[str, Any]]) -> None:
    """One writer.coverage call per coverage row, in plan order."""
    for row in rows or []:
        writer.coverage(**row)


def _record_scope(writer: Any, prepared: Dict[str, Any]) -> None:
    """One writer.scope call: the scope status, the failure details including
    the failed clusters, and the kinds the walk passed through without keeping."""
    details = list(prepared.get("scope_details") or [])
    details += [f"Cluster not complete: {label}"
                for label in prepared.get("failed_clusters") or []]
    writer.scope(prepared.get("scope_status") or "COMPLETE", details,
                 prepared.get("omitted_kinds") or [])


def _record_zip_in_provenance(out: str, stem: str, result: Any,
                              sign_ins: Optional[int] = None,
                              secrets: Optional[List[str]] = None,
                              resumed: Optional[int] = None,
                              run_started_at: Optional[int] = None) -> None:
    """The run's provenance record gains the ZIP's file name and status, and
    the number of sign-ins the run needed (the first one included).
    Nothing else in OUT is touched: the crosswalk, the run folder and its
    scope files stay for as long as the operator keeps them.

    Finding 2: the whole record passes through the run's FULL secrets list -
    by packaging time every token the run ever held is known, including the
    one the server reflected during scope before it existed. What this does
    NOT do is re-scan the unit files and scope rows already written: data
    from before a later sign-in is never re-checked against that token.

    The update is written to a temp file in the same folder and renamed
    over the old record, so a write that fails part-way leaves the old
    provenance whole.
    """
    prov_path = os.path.join(out, stem + ".provenance.json")
    if not os.path.exists(prov_path):
        return
    with open(prov_path, encoding="utf-8") as handle:
        provenance = json.load(handle)
    provenance["zip_file"] = os.path.basename(result.path)
    provenance["zip_status"] = result.status
    if sign_ins is not None:
        provenance["sign_ins"] = sign_ins
    if resumed is not None:
        provenance["resumed"] = resumed
    # Fix 6 (finding 8): the manifest's start time rides in the provenance
    # too - the same run, from the same original start, however many resumes.
    if run_started_at is not None:
        provenance["run_started_at"] = format_timestamp(run_started_at)
    held = [s for s in (secrets or []) if s]
    if held:
        provenance = redact_secrets(provenance, held)
    fd, tmp_path = tempfile.mkstemp(dir=out, prefix="provenance.json.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(provenance, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_path, prov_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _source_label(plan: Dict[str, Any], phase: str) -> str:
    """Rule 4: which list the plan says a phase used - 'shipped (tool X)' or
    the user file's base name, never its path."""
    source = plan.get(f'{phase}_source')
    if source == 'shipped':
        return f"shipped (tool {plan.get('tool_version') or 'unknown'})"
    if source == 'user':
        return os.path.basename(plan.get(f'{phase}_file') or '') or 'user file'
    return 'none'


def package_run(out: str, stem: str, plan: Dict[str, Any], prepared: Dict[str, Any],
                selectors: List[str], coverage_rows: List[Dict[str, Any]],
                expired: bool = False, secrets: Optional[List[str]] = None,
                run_started_at: Optional[int] = None,
                run_finished_at: Optional[int] = None,
                sign_ins: Optional[int] = None,
                resumed: Optional[int] = None) -> Any:
    """Package a finished run into the deliverable ZIP; no network request.

    The whole run - the unit files, the scope files, the objects and the
    coverage - goes into ONE ``OUT/STEM.zip`` (or ``OUT/STEM-PARTIAL.zip``)
    through the existing ``ExportWriter``, the same package the desktop app
    makes. The function takes no client: packaging is pure disk work.

    Nothing held as a secret may reach the ZIP: the prepared scope record,
    the selectors, the coverage rows and the run info pass through the same
    ``redact_secrets`` the plan and the provenance get.
    """
    from .oie_export import ExportWriter

    held = [s for s in (secrets or []) if s]
    prepared = redact_secrets(prepared, held)
    selectors = list(redact_secrets(list(selectors), held))
    coverage_rows = redact_secrets(coverage_rows, held)
    files = ["metrics.csv", "relationships.csv", "roots.csv", "objects.csv"]
    if plan.get("prop_units"):
        files.append("properties.csv")
    run_info = {"server": redact_secrets(plan.get("server", ""), held),
                "tool_version": redact_secrets(plan.get("tool_version", ""), held),
                "days": plan.get("days"),
                "clusters": selectors,
                "metric_units": len(plan.get("units") or []),
                "property_units": len(plan.get("prop_units") or [])}
    # Rule 4: the manifest names which list each phase used - the shipped
    # list with this run's tool version, a user file by BASE name only.
    # Fix 1 (finding 1): the label is text the run writes, so it passes
    # through the same redaction as everything else - a file name carrying a
    # held credential must not reach the ZIP.
    run_info["metrics_source"] = redact_secrets(_source_label(plan, "metrics"), held)
    run_info["properties_source"] = redact_secrets(_source_label(plan, "properties"), held)
    # When the run started (before sign-in) and when its last unit finished,
    # in the contract's timestamp format.
    if run_started_at is not None:
        run_info["run_started_at"] = format_timestamp(run_started_at)
    if run_finished_at is not None:
        run_info["run_finished_at"] = format_timestamp(run_finished_at)
    # How many sign-ins the run needed; the first sign-in counts as one.
    if sign_ins is not None:
        run_info["sign_ins"] = sign_ins
    # A resumed run records how many units it fetched; a fresh run has none.
    if resumed is not None:
        run_info["resumed"] = resumed
    with ExportWriter(out, stem, files=files, expanded=True, manifest=True,
                      run_info=run_info) as writer:
        run_dir = os.path.join(out, stem + ".run")
        _record_scope(writer, prepared)
        _import_units(writer, run_dir, "metrics.csv", plan.get("units"))
        if plan.get("prop_units"):
            _import_units(writer, run_dir, "properties.csv", plan.get("prop_units"))
        _import_scope_rows(writer, run_dir)
        _import_objects(writer, prepared)
        _import_coverage(writer, coverage_rows)
        # Rule 8: PARTIAL when any coverage row is failed or denied, or the
        # scope is not COMPLETE; COMPLETE otherwise. Units that stopped on
        # expiry say so in the read-me and the manifest.
        gap = any(row.get("outcome") in ("failed", "denied") for row in coverage_rows or [])
        status = "PARTIAL" if gap or (prepared.get("scope_status") or "COMPLETE") != "COMPLETE" \
            else "COMPLETE"
        result = writer.finish(status, "the session expired" if expired else "")
        _record_zip_in_provenance(out, stem, result, sign_ins, secrets=held,
                                  resumed=resumed, run_started_at=run_started_at)
        return result
