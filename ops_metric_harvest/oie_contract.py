"""Frozen contracts for the Operations Inventory Explorer.

One module holds the machine-readable form of every sprint 1 contract so the CSV
writers, the recipe validator, the fixture server and their tests import the same
lists. The prose authority for each contract is named above each block.

This module is intentionally dependency-free so it imports under any runner.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# CSV contract. Prose authority: docs/oie-csv-schema-guide.md
# ---------------------------------------------------------------------------

OIE_CSV_SCHEMA = "oie-csv/1.0"

#: Export status values, written on the first line of README.txt and in manifest.json.
OIE_EXPORT_STATUSES: List[str] = ["COMPLETE", "PARTIAL", "CANCELLED"]

#: Column lists in the fixed order each file is written. New columns go at the end and
#: bump the minor version of OIE_CSV_SCHEMA.
OIE_CSV_COLUMNS: Dict[str, List[str]] = {
    "metrics.csv": [
        "pass",
        "object_id",
        "stat_key",
        "base_key",
        "instance",
        "timestamp",
        "value",
        "unit",
        "rollup",
        "interval_seconds",
        "conflict",
    ],
    "properties.csv": [
        "pass",
        "object_id",
        "property_key",
        "value",
        "value_kind",
        "source_type",
        "observed_at",
        "source_timestamp",
    ],
    "objects.csv": [
        "object_id",
        "name",
        "kind_key",
        "kind_name",
        "adapter_kind_key",
        "source_id",
        "source_name",
        "selected_as",
        "identifiers",
        "data_status",
    ],
    "relationships.csv": [
        "parent_id",
        "child_id",
        "observed_at",
    ],
    "roots.csv": [
        "root_id",
        "object_id",
        "depth",
        "via_unexported",
    ],
    "coverage.csv": [
        "pass",
        "object_id",
        "field_type",
        "field_key",
        "outcome",
        "samples",
        "first_timestamp",
        "last_timestamp",
        "requested_rollup",
        "requested_interval_seconds",
        "actual_interval_seconds",
        "largest_gap_seconds",
        "conflicts",
        "detail",
    ],
    "vm-crosswalk.csv": [
        "vcenter_name",
        "cluster_name",
        "host_name",
        "vm_name",
        "vm_resource_id",
        "vm_object_id",
        "power_state",
        "is_template",
        "datastores",
    ],
}

#: Key columns per file, in order.
OIE_CSV_KEYS: Dict[str, List[str]] = {
    "metrics.csv": ["pass", "object_id", "stat_key", "timestamp"],
    "properties.csv": ["pass", "object_id", "property_key"],
    "objects.csv": ["object_id"],
    "relationships.csv": ["parent_id", "child_id"],
    "roots.csv": ["root_id", "object_id"],
    "coverage.csv": ["pass", "object_id", "field_type", "field_key"],
    "vm-crosswalk.csv": ["vm_resource_id"],
}

#: Rollup values, as Operations reports them: metrics.csv column ``rollup`` and
#: coverage.csv column ``requested_rollup``.
OIE_ROLLUP_VALUES: List[str] = ["NONE", "AVG", "MIN", "MAX", "SUM", "LATEST", "COUNT"]

#: metrics.csv ``conflict``, roots.csv ``via_unexported``.
OIE_FLAG_VALUES: List[str] = ["0", "1"]

#: properties.csv ``value_kind``. ``empty`` is a returned empty string, ``null`` is a
#: key the object has with no value; both leave ``value`` empty.
OIE_VALUE_KIND_VALUES: List[str] = ["text", "number", "json", "empty", "null"]

#: objects.csv ``selected_as``.
OIE_SELECTED_AS_VALUES: List[str] = ["picked", "found_under"]

#: coverage.csv ``field_type``.
OIE_FIELD_TYPE_VALUES: List[str] = ["metric", "property"]

#: coverage.csv ``outcome``.
OIE_COVERAGE_OUTCOME_VALUES: List[str] = [
    "returned",
    "empty",
    "unsupported",
    "denied",
    "failed",
    "cancelled",
]

#: Columns carrying text set in the source system, which take the spreadsheet-safety
#: guard, per file. Numbers, keys, IDs, enums, timestamps and values the app writes
#: itself are never guarded.
OIE_SPREADSHEET_SAFE_COLUMNS: Dict[str, List[str]] = {
    "objects.csv": ["name", "kind_name", "source_name", "identifiers"],
    "metrics.csv": ["instance", "unit"],
    "properties.csv": ["value", "source_type"],
    "coverage.csv": ["detail"],
    "vm-crosswalk.csv": [
        "vcenter_name",
        "cluster_name",
        "host_name",
        "vm_name",
        "vm_object_id",
        "power_state",
        "datastores",
    ],
}

#: properties.csv ``value`` is not guarded when ``value_kind`` is one of these.
OIE_SPREADSHEET_UNGUARDED_VALUE_KINDS: List[str] = ["number"]

# ---------------------------------------------------------------------------
# Recipe contract (oie-recipe/1). Prose authority: docs/oie-recipe-and-calls.md
# ---------------------------------------------------------------------------

OIE_RECIPE_SCHEMA = "oie-recipe/1"

OIE_RECIPE_TOP_LEVEL_KEYS: List[str] = [
    "schema",
    "name",
    "saved_at",
    "server",
    "selection",
    "fields",
    "object_overrides",
    "plan",
]

OIE_RECIPE_EXPAND_HOW_FAR: List[str] = ["none", "one_level", "all"]

OIE_RECIPE_EXPAND_DIRECTIONS: List[str] = ["down", "up"]

OIE_RECIPE_SAMPLE_MODES: List[str] = ["as_collected", "averaged"]

OIE_RECIPE_METRIC_INSTANCES: List[str] = ["all"]

_MAX_EXPAND_DEPTH = 10

_TIMESTAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _expect_object(value: Any, path: str, errors: List[str]) -> Optional[Dict[str, Any]]:
    if not isinstance(value, dict):
        errors.append(f"{path}: expected an object, found {_type_name(value)}")
        return None
    return value


def _check_str(value: Any, path: str, errors: List[str], required: bool = True) -> None:
    if value is None:
        if required:
            errors.append(f"{path}: required string missing")
        return
    if not isinstance(value, str):
        errors.append(f"{path}: expected a string, found {_type_name(value)}")


def _check_timestamp(value: Any, path: str, errors: List[str]) -> None:
    if value is None:
        errors.append(f"{path}: required timestamp missing")
        return
    if not isinstance(value, str):
        errors.append(f"{path}: expected a timestamp string, found {_type_name(value)}")
        return
    valid = bool(_TIMESTAMP_PATTERN.match(value))
    if valid:
        try:
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            valid = False
    if not valid:
        errors.append(f"{path}: expected an RFC 3339 UTC timestamp with milliseconds and Z, found {value!r}")


def _check_str_list(value: Any, path: str, errors: List[str]) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        errors.append(f"{path}: expected an array, found {_type_name(value)}")
        return
    for index, entry in enumerate(value):
        if not isinstance(entry, str):
            errors.append(f"{path}[{index}]: expected a string, found {_type_name(entry)}")


def _check_keys(obj: Dict[str, Any], allowed: List[str], path: str, errors: List[str]) -> None:
    for key in obj:
        if key not in allowed:
            errors.append(f"{path}.{key}: key is not part of oie-recipe/1")


def _check_int(value: Any, path: str, errors: List[str], low: int, high: int) -> None:
    if value is None:
        errors.append(f"{path}: required integer missing")
        return
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{path}: expected an integer, found {_type_name(value)}")
        return
    if not (low <= value <= high):
        errors.append(f"{path}: expected an integer between {low} and {high}, found {value}")


def _validate_server(value: Any, path: str, errors: List[str]) -> None:
    obj = _expect_object(value, path, errors)
    if obj is None:
        return
    _check_keys(obj, ["address", "version_seen", "build_seen"], path, errors)
    _check_str(obj.get("address"), f"{path}.address", errors)
    _check_str(obj.get("version_seen"), f"{path}.version_seen", errors)
    _check_str(obj.get("build_seen"), f"{path}.build_seen", errors, required=False)


def _validate_selection(value: Any, path: str, errors: List[str]) -> None:
    obj = _expect_object(value, path, errors)
    if obj is None:
        return
    _check_keys(obj, ["picked", "expand", "resolved_seen"], path, errors)

    picked = obj.get("picked")
    if not isinstance(picked, list) or not picked:
        errors.append(f"{path}.picked: expected a non-empty array of picked objects")
    else:
        for index, entry in enumerate(picked):
            item_path = f"{path}.picked[{index}]"
            entry_obj = _expect_object(entry, item_path, errors)
            if entry_obj is None:
                continue
            _check_keys(entry_obj, ["id", "name_seen", "adapter_kind", "kind"], item_path, errors)
            for key in ("id", "name_seen", "adapter_kind", "kind"):
                _check_str(entry_obj.get(key), f"{item_path}.{key}", errors)

    _validate_expand(obj.get("expand"), f"{path}.expand", errors)
    _validate_resolved_seen(obj.get("resolved_seen"), f"{path}.resolved_seen", errors)


def _validate_expand(value: Any, path: str, errors: List[str]) -> None:
    expand = _expect_object(value, path, errors)
    if expand is None:
        return
    _check_keys(
        expand,
        ["how_far", "max_depth", "direction", "export_kinds", "left_out_objects"],
        path,
        errors,
    )
    how_far = expand.get("how_far")
    if how_far not in OIE_RECIPE_EXPAND_HOW_FAR:
        errors.append(
            f"{path}.how_far: expected one of {'|'.join(OIE_RECIPE_EXPAND_HOW_FAR)}, found {_type_name(how_far)}"
        )
    _check_int(expand.get("max_depth"), f"{path}.max_depth", errors, 1, _MAX_EXPAND_DEPTH)
    direction = expand.get("direction")
    if direction not in OIE_RECIPE_EXPAND_DIRECTIONS:
        errors.append(
            f"{path}.direction: expected one of {'|'.join(OIE_RECIPE_EXPAND_DIRECTIONS)}, found {_type_name(direction)}"
        )
    kinds = expand.get("export_kinds")
    if kinds is not None:
        if not isinstance(kinds, list):
            errors.append(f"{path}.export_kinds: expected an array, found {_type_name(kinds)}")
        else:
            for index, entry in enumerate(kinds):
                item_path = f"{path}.export_kinds[{index}]"
                entry_obj = _expect_object(entry, item_path, errors)
                if entry_obj is None:
                    continue
                _check_keys(entry_obj, ["adapter_kind", "kind"], item_path, errors)
                for key in ("adapter_kind", "kind"):
                    _check_str(entry_obj.get(key), f"{item_path}.{key}", errors)
    _check_str_list(expand.get("left_out_objects"), f"{path}.left_out_objects", errors)


def _validate_resolved_seen(value: Any, path: str, errors: List[str]) -> None:
    if value is None:
        return
    resolved_obj = _expect_object(value, path, errors)
    if resolved_obj is None:
        return
    _check_keys(
        resolved_obj,
        ["at", "objects", "ids_sha256", "by_kind", "failed_relationship_queries"],
        path,
        errors,
    )
    _check_timestamp(resolved_obj.get("at"), f"{path}.at", errors)
    _check_str(resolved_obj.get("ids_sha256"), f"{path}.ids_sha256", errors)
    _check_int(resolved_obj.get("objects"), f"{path}.objects", errors, 0, 10**12)
    _check_int(
        resolved_obj.get("failed_relationship_queries"),
        f"{path}.failed_relationship_queries",
        errors,
        0,
        10**12,
    )
    by_kind = resolved_obj.get("by_kind")
    if by_kind is None:
        errors.append(f"{path}.by_kind: required object missing")
    elif not isinstance(by_kind, dict):
        errors.append(f"{path}.by_kind: expected an object, found {_type_name(by_kind)}")
    else:
        for key, count in by_kind.items():
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                errors.append(f"{path}.by_kind[{key}]: expected a non-negative integer, found {_type_name(count)}")


def _validate_fields(value: Any, path: str, errors: List[str]) -> None:
    if not isinstance(value, list) or not value:
        errors.append(f"{path}: expected a non-empty array of field groups")
        return
    for index, entry in enumerate(value):
        item_path = f"{path}[{index}]"
        entry_obj = _expect_object(entry, item_path, errors)
        if entry_obj is None:
            continue
        _check_keys(entry_obj, ["adapter_kind", "kind", "metrics", "properties"], item_path, errors)
        for key in ("adapter_kind", "kind"):
            _check_str(entry_obj.get(key), f"{item_path}.{key}", errors)

        metrics = entry_obj.get("metrics")
        properties = entry_obj.get("properties")
        metric_count = len(metrics) if isinstance(metrics, list) else 0
        property_count = len(properties) if isinstance(properties, list) else 0
        if metric_count == 0 and property_count == 0:
            errors.append(f"{item_path}: expected at least one metric or property")

        if metrics is not None:
            if not isinstance(metrics, list):
                errors.append(f"{item_path}.metrics: expected an array, found {_type_name(metrics)}")
            else:
                for m_index, metric in enumerate(metrics):
                    m_path = f"{item_path}.metrics[{m_index}]"
                    metric_obj = _expect_object(metric, m_path, errors)
                    if metric_obj is None:
                        continue
                    _check_keys(metric_obj, ["key", "instances"], m_path, errors)
                    _check_str(metric_obj.get("key"), f"{m_path}.key", errors)
                    instances = metric_obj.get("instances")
                    if instances is None:
                        continue
                    if isinstance(instances, str):
                        if instances not in OIE_RECIPE_METRIC_INSTANCES:
                            errors.append(
                                f"{m_path}.instances: expected "
                                f"{'|'.join(OIE_RECIPE_METRIC_INSTANCES)} or an array of names, "
                                f"found {instances!r}"
                            )
                    elif not isinstance(instances, list):
                        errors.append(
                            f"{m_path}.instances: expected "
                            f"{'|'.join(OIE_RECIPE_METRIC_INSTANCES)} or an array of names, "
                            f"found {_type_name(instances)}"
                        )
                    else:
                        _check_str_list(instances, f"{m_path}.instances", errors)

        if properties is not None:
            if not isinstance(properties, list):
                errors.append(f"{item_path}.properties: expected an array, found {_type_name(properties)}")
            else:
                for p_index, prop in enumerate(properties):
                    p_path = f"{item_path}.properties[{p_index}]"
                    prop_obj = _expect_object(prop, p_path, errors)
                    if prop_obj is None:
                        continue
                    _check_keys(prop_obj, ["key"], p_path, errors)
                    _check_str(prop_obj.get("key"), f"{p_path}.key", errors)


def _validate_object_overrides(value: Any, path: str, errors: List[str]) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        errors.append(f"{path}: expected an array, found {_type_name(value)}")
        return
    for index, entry in enumerate(value):
        item_path = f"{path}[{index}]"
        entry_obj = _expect_object(entry, item_path, errors)
        if entry_obj is None:
            continue
        _check_keys(entry_obj, ["id", "remove_metrics", "remove_properties"], item_path, errors)
        _check_str(entry_obj.get("id"), f"{item_path}.id", errors)
        for key in ("remove_metrics", "remove_properties"):
            _check_str_list(entry_obj.get(key), f"{item_path}.{key}", errors)


def _validate_plan(value: Any, path: str, errors: List[str]) -> None:
    obj = _expect_object(value, path, errors)
    if obj is None:
        return
    _check_keys(obj, ["metrics", "properties", "time", "samples", "share_safe", "left_out_fields"], path, errors)
    for key in ("metrics", "properties", "share_safe"):
        flag = obj.get(key)
        if not isinstance(flag, bool):
            errors.append(f"{path}.{key}: expected a boolean, found {_type_name(flag)}")

    time_obj = _expect_object(obj.get("time"), f"{path}.time", errors)
    if time_obj is not None:
        _check_keys(time_obj, ["preset", "start", "end"], f"{path}.time", errors)
        if "preset" in time_obj:
            if "start" in time_obj or "end" in time_obj:
                errors.append(f"{path}.time: expected either 'preset' or 'start' and 'end', not both")
            _check_str(time_obj.get("preset"), f"{path}.time.preset", errors)
        else:
            if "start" not in time_obj or "end" not in time_obj:
                errors.append(f"{path}.time: expected either 'preset' or 'start' and 'end'")
            range_errors: List[str] = []
            for key in ("start", "end"):
                _check_timestamp(time_obj.get(key), f"{path}.time.{key}", range_errors)
            errors.extend(range_errors)
            if not range_errors and time_obj["start"] >= time_obj["end"]:
                errors.append(f"{path}.time: expected start before end, found an empty or inverted range")

    samples = _expect_object(obj.get("samples"), f"{path}.samples", errors)
    if samples is not None:
        _check_keys(samples, ["mode", "interval_seconds"], f"{path}.samples", errors)
        mode = samples.get("mode")
        if mode not in OIE_RECIPE_SAMPLE_MODES:
            errors.append(
                f"{path}.samples.mode: expected one of {'|'.join(OIE_RECIPE_SAMPLE_MODES)}, found {_type_name(mode)}"
            )
        if mode == "averaged":
            _check_int(
                samples.get("interval_seconds"),
                f"{path}.samples.interval_seconds",
                errors,
                1,
                10**9,
            )

    _check_str_list(obj.get("left_out_fields"), f"{path}.left_out_fields", errors)


def validate_recipe(document: Any) -> List[str]:
    """Return ``path: message`` strings for every problem found, empty when valid."""
    errors: List[str] = []
    obj = _expect_object(document, "recipe", errors)
    if obj is None:
        return errors

    schema = obj.get("schema")
    if schema != OIE_RECIPE_SCHEMA:
        errors.append(f"recipe.schema: expected {OIE_RECIPE_SCHEMA!r}, found {schema!r}")
    for key in OIE_RECIPE_TOP_LEVEL_KEYS:
        if key not in obj and key != "object_overrides":
            errors.append(f"recipe.{key}: required key missing")

    _check_keys(obj, OIE_RECIPE_TOP_LEVEL_KEYS, "recipe", errors)
    _check_str(obj.get("name"), "recipe.name", errors)
    _check_timestamp(obj.get("saved_at"), "recipe.saved_at", errors)
    _validate_server(obj.get("server"), "recipe.server", errors)
    _validate_selection(obj.get("selection"), "recipe.selection", errors)
    _validate_fields(obj.get("fields"), "recipe.fields", errors)
    _validate_object_overrides(obj.get("object_overrides"), "recipe.object_overrides", errors)
    _validate_plan(obj.get("plan"), "recipe.plan", errors)
    return errors


# ---------------------------------------------------------------------------
# Fixture server call list. Prose authority: docs/oie-recipe-and-calls.md
# ---------------------------------------------------------------------------

_OIE_CALLS_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oie_calls.json")


def load_ops_calls(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return the call list from ``oie_calls.json`` in the package directory."""
    target = path or _OIE_CALLS_JSON
    with open(target, "r", encoding="utf-8") as handle:
        document = json.load(handle)
    calls = document.get("calls")
    if not isinstance(calls, list):
        raise ValueError("oie_calls.json: expected a top-level object with a 'calls' array")
    return calls


OPS_CALLS: List[Dict[str, Any]] = load_ops_calls()

#: The authentication calls, for reference by tests.
OIE_AUTH_CALL_IDS: List[str] = ["auth_sources", "auth_acquire", "auth_release"]
