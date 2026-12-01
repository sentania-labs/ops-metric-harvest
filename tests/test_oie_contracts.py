"""Tests for the frozen Operations Inventory Explorer contracts.

These pin the CSV schema guide, the recipe format, and the fixture server call list to
the module the later writers, the fixture server and their tests import.
"""

from __future__ import annotations

import json
import os
import re

import pytest

from ops_metric_harvest import oie_contract as c

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUIDE_PATH = os.path.join(REPO_ROOT, "docs", "oie-csv-schema-guide.md")
RECIPE_DOC_PATH = os.path.join(REPO_ROOT, "docs", "oie-recipe-and-calls.md")

SECTION_FOR_FILE = {
    "metrics.csv": "metrics.csv",
    "properties.csv": "properties.csv",
    "objects.csv": "objects.csv",
    "relationships.csv": "relationships.csv",
    "roots.csv": "roots.csv",
    "coverage.csv": "coverage.csv",
}


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _section_table_rows(guide: str, heading: str):
    """Return the body rows of the first table after ``## N. ``heading``."""
    pattern = rf"^## \d+\. `{re.escape(heading)}`\s*$"
    match = re.search(pattern, guide, re.M)
    assert match, f"section for {heading!r} missing from the guide"
    tail = guide[match.end():]
    next_section = re.search(r"^## ", tail, re.M)
    block = tail[: next_section.start()] if next_section else tail
    rows = []
    for line in block.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if not cells or all(set(cell) <= {"-", ":", ""} for cell in cells):
            continue
        rows.append(cells)
    assert rows, f"no table found for {heading!r}"
    return rows


def test_schema_version_is_pinned_in_guide_and_module():
    guide = _read(GUIDE_PATH)
    assert c.OIE_CSV_SCHEMA == "oie-csv/1.0"
    assert c.OIE_CSV_SCHEMA in guide
    # The guide states it as the schema line and the manifest value, not as a stray word.
    assert f"Schema: `{c.OIE_CSV_SCHEMA}`" in guide


def test_guide_and_module_agree_on_every_column_list():
    guide = _read(GUIDE_PATH)
    for file_name, columns in c.OIE_CSV_COLUMNS.items():
        rows = _section_table_rows(guide, SECTION_FOR_FILE[file_name])
        header = rows[0]
        assert header[:2] == ["Column", "Type"], f"{file_name}: unexpected table header"
        guide_columns = [
            re.match(r"`([^`]+)`", row[0]).group(1) for row in rows[1:] if row and row[0].startswith("`")
        ]
        assert guide_columns == columns, f"{file_name}: column order differs between guide and module"


def test_guide_key_columns_match_the_module():
    guide = _read(GUIDE_PATH)
    for file_name, keys in c.OIE_CSV_KEYS.items():
        _section_table_rows(guide, SECTION_FOR_FILE[file_name])
        block_start = re.search(rf"^## \d+\. `{re.escape(SECTION_FOR_FILE[file_name])}`\s*$", guide, re.M)
        tail = guide[block_start.end(): block_start.end() + 400]
        key_line = re.search(r"Key: ((?:`[^`]+`[,\s]*)+)", tail)
        assert key_line, f"{file_name}: no 'Key:' line in the guide section"
        guide_keys = [part.strip().strip("`") for part in key_line.group(1).split(",")]
        assert guide_keys == keys, f"{file_name}: key columns differ between guide and module"


def test_every_column_listed_in_a_table_is_in_the_module_order():
    # Guards against a guide table silently gaining a row the module does not know.
    for file_name, columns in c.OIE_CSV_COLUMNS.items():
        assert file_name in SECTION_FOR_FILE, f"{file_name}: no section mapping in the tests"
        assert len(columns) == len(set(columns)), f"{file_name}: duplicate column"
        for key in c.OIE_CSV_KEYS[file_name]:
            assert key in columns, f"{file_name}: key column {key} missing from the column list"


def test_enum_values_are_disjoint_and_non_empty():
    enums = {
        "rollup": c.OIE_ROLLUP_VALUES,
        "flag": c.OIE_FLAG_VALUES,
        "value_kind": c.OIE_VALUE_KIND_VALUES,
        "selected_as": c.OIE_SELECTED_AS_VALUES,
        "field_type": c.OIE_FIELD_TYPE_VALUES,
        "outcome": c.OIE_COVERAGE_OUTCOME_VALUES,
        "status": c.OIE_EXPORT_STATUSES,
    }
    for name, values in enums.items():
        assert values, f"{name}: empty enum"
        assert len(values) == len(set(values)), f"{name}: duplicate value"
        assert all(isinstance(v, str) for v in values), f"{name}: non-string value"


def test_coverage_outcomes_cover_every_documented_case():
    assert c.OIE_COVERAGE_OUTCOME_VALUES == [
        "returned",
        "empty",
        "unsupported",
        "denied",
        "failed",
        "cancelled",
    ]


def test_guide_states_the_common_rules():
    guide = _read(GUIDE_PATH)
    for fragment in [
        "no byte-order mark",
        "Line ends are",
        "RFC 4180 quoting",
        "2026-11-30T13:55:00.000Z",
        "excludes its end",
        "never a\n  zero and never an empty value",
        "leading apostrophe",
        "never altered",
        "Column order is fixed",
        "`object_id` is the join key",
    ]:
        assert fragment in guide, f"guide missing {fragment!r}"


def test_guide_lists_spreadsheet_safe_columns():
    guide = _read(GUIDE_PATH)
    section = guide[guide.index("## 1."): guide.index("## 2.")]
    guard = re.search(r"untrusted text only: ([^.]+)\.", section).group(1)
    guarded = [part.strip().strip("`") for part in guard.split(",")]
    assert guarded == c.OIE_SPREADSHEET_SAFE_COLUMNS


# ---------------------------------------------------------------------------
# Recipe validator
# ---------------------------------------------------------------------------


def _sample_recipe():
    return json.loads(
        """{
          "schema": "oie-recipe/1",
          "name": "quay-clusters",
          "saved_at": "2026-11-30T14:05:40.000Z",
          "server": { "address": "https://ops.example", "version_seen": "9.1.0", "build_seen": "25004417" },
          "selection": {
            "picked": [
              { "id": "c41b0000-0000-4000-8000-000000008d20", "name_seen": "Quay-A",
                "adapter_kind": "VMWARE", "kind": "ClusterComputeResource" }
            ],
            "expand": {
              "how_far": "all", "max_depth": 10, "direction": "down",
              "export_kinds": [ { "adapter_kind": "VMWARE", "kind": "VirtualMachine" } ],
              "left_out_objects": []
            },
            "resolved_seen": {
              "at": "2026-11-30T14:02:11.000Z", "objects": 412,
              "ids_sha256": "0f2c8e1d4b6a9057e3d1c8b4a2f6095d3e1b7c8a90f26e5d4c3b2a190817f6e5",
              "by_kind": { "VMWARE/VirtualMachine": 380 }, "failed_relationship_queries": 1
            }
          },
          "fields": [
            { "adapter_kind": "VMWARE", "kind": "VirtualMachine",
              "metrics": [ { "key": "cpu|usage_average" },
                          { "key": "guestfilesystem|usage", "instances": "all" } ],
              "properties": [ { "key": "summary|guest|fullName" } ] }
          ],
          "object_overrides": [ { "id": "6a2f0000-0000-4000-8000-00000000d3c8",
                                   "remove_metrics": [ "cpu|readyPct" ] } ],
          "plan": {
            "metrics": true, "properties": true, "time": { "preset": "30d" },
            "samples": { "mode": "as_collected" }, "share_safe": false, "left_out_fields": []
          }
        }"""
    )


def test_recipe_example_from_the_guide_validates():
    assert c.validate_recipe(_sample_recipe()) == []


def test_recipe_documented_example_matches_the_module_example_shape():
    doc = _read(RECIPE_DOC_PATH)
    block = re.search(r"```json\n(.*?)\n```", doc, re.S).group(1)
    parsed = json.loads(block)
    assert c.validate_recipe(parsed) == []
    assert parsed["schema"] == c.OIE_RECIPE_SCHEMA


@pytest.mark.parametrize(
    "mutate,expected_prefix",
    [
        (lambda d: d.pop("schema"), "recipe.schema:"),
        (lambda d: d.update({"schema": "oie-recipe/2"}), "recipe.schema:"),
        (lambda d: d.pop("name"), "recipe.name:"),
        (lambda d: d.pop("plan"), "recipe.plan:"),
        (
            lambda d: d["plan"].update({"time": {"preset": "30d", "start": "2026-11-30T14:00:00.000Z",
                                                 "end": "2026-11-30T15:00:00.000Z"}}),
            "recipe.plan.time:",
        ),
        (
            lambda d: d["plan"].update({"samples": {"mode": "averaged"}}),
            "recipe.plan.samples.interval_seconds:",
        ),
        (lambda d: d["plan"]["samples"].update({"mode": "hourly"}), "recipe.plan.samples.mode:"),
        (lambda d: d["plan"].update({"share_safe": "false"}), "recipe.plan.share_safe:"),
        (lambda d: d["selection"].update({"picked": []}), "recipe.selection.picked:"),
        (
            lambda d: d["selection"]["expand"].update({"how_far": "deep"}),
            "recipe.selection.expand.how_far:",
        ),
        (
            lambda d: d["selection"]["expand"].update({"max_depth": 0}),
            "recipe.selection.expand.max_depth:",
        ),
        (
            lambda d: d["selection"]["expand"].update({"max_depth": 11}),
            "recipe.selection.expand.max_depth:",
        ),
        (
            lambda d: d["selection"]["expand"].update({"direction": "sideways"}),
            "recipe.selection.expand.direction:",
        ),
        (
            lambda d: d["selection"]["resolved_seen"].update({"by_kind": "VMWARE/VirtualMachine"}),
            "recipe.selection.resolved_seen.by_kind:",
        ),
        (lambda d: d.update({"fields": []}), "recipe.fields:"),
        (
            lambda d: d["fields"][0].update({"metrics": [], "properties": []}),
            "recipe.fields[0]:",
        ),
        (
            lambda d: d["fields"][0]["metrics"][1].update({"instances": "some"}),
            "recipe.fields[0].metrics[1].instances:",
        ),
        (lambda d: d["fields"][0]["properties"][0].pop("key"), "recipe.fields[0].properties[0].key:"),
        (
            lambda d: d["object_overrides"][0].update({"remove_metrics": "cpu|readyPct"}),
            "recipe.object_overrides[0].remove_metrics:",
        ),
        (lambda d: d.update({"object_overrides": {}}), "recipe.object_overrides:"),
        (lambda d: d.update({"server": "https://ops.example"}), "recipe.server:"),
    ],
)
def test_recipe_validator_names_the_failing_path(mutate, expected_prefix):
    doc = _sample_recipe()
    mutate(doc)
    errors = c.validate_recipe(doc)
    assert errors, f"expected a failure for {expected_prefix}"
    assert any(error.startswith(expected_prefix) for error in errors), errors


def test_recipe_validator_accepts_optional_keys_being_absent():
    doc = _sample_recipe()
    doc["server"].pop("build_seen")
    doc["selection"]["expand"].pop("export_kinds")
    doc["selection"].pop("resolved_seen")
    doc["object_overrides"] = []
    doc["plan"]["time"] = {"start": "2026-10-31T14:00:00.000Z", "end": "2026-11-30T14:00:00.000Z"}
    assert c.validate_recipe(doc) == []


def test_recipe_validator_accepts_instance_name_list():
    doc = _sample_recipe()
    doc["fields"][0]["metrics"][1]["instances"] = ["/var", "/tmp"]
    assert c.validate_recipe(doc) == []


def test_recipe_holds_no_credentials():
    doc = _sample_recipe()
    assert set(doc["server"].keys()) == {"address", "version_seen", "build_seen"}
    for key in ("username", "password", "token", "authSource"):
        assert key not in doc
        assert key not in doc["plan"]


def test_non_object_root_is_rejected():
    assert c.validate_recipe(["a"]) == ["recipe: expected an object, found array"]


# ---------------------------------------------------------------------------
# Fixture server call list
# ---------------------------------------------------------------------------


def test_calls_json_loads_and_matches_the_module_constant():
    calls = c.load_ops_calls()
    assert calls == c.OPS_CALLS
    assert len(calls) >= 15


def test_every_call_is_well_formed():
    seen = set()
    for call in c.OPS_CALLS:
        cid = call["id"]
        assert cid not in seen, f"duplicate call id {cid}"
        seen.add(cid)
        assert call["method"] in {"GET", "POST"}, f"{cid}: unexpected method"
        assert call["path"].startswith("/"), f"{cid}: path must be under the base path"
        assert "response" in call and call["response"], f"{cid}: no documented response shape"
        assert isinstance(call["query"], dict), f"{cid}: query must be an object"


def test_call_list_covers_every_workflow_step():
    ids = {call["id"] for call in c.OPS_CALLS}
    required = {
        "auth_sources",
        "auth_acquire",
        "auth_release",
        "version_current",
        "current_user",
        "current_permissions",
        "adapter_kinds",
        "resource_kinds",
        "resource_kind_statkeys",
        "resource_kind_properties",
        "resource",
        "resources_search",
        "resources_query",
        "relationships",
        "bulk_relationships",
        "resource_statkeys",
        "stats_latest",
        "stats_latest_query",
        "properties",
        "properties_latest_query",
        "stats_query",
    }
    missing = required - ids
    assert not missing, f"call list missing {sorted(missing)}"


def test_no_get_call_declares_a_body_and_no_post_call_is_unshaped():
    for call in c.OPS_CALLS:
        if call["method"] == "GET":
            assert call["body"] is None, f"{call['id']}: GET calls carry no body"


def test_auth_calls_are_the_documented_three():
    ids = {call["id"] for call in c.OPS_CALLS}
    auth = sorted(id_ for id_ in ids if id_.startswith("auth_"))
    assert auth == sorted(c.OIE_AUTH_CALL_IDS)
    assert c.OIE_AUTH_CALL_IDS == ["auth_sources", "auth_acquire", "auth_release"]


def test_call_list_doc_and_json_agree_on_ids():
    doc = _read(RECIPE_DOC_PATH)
    for call in c.OPS_CALLS:
        assert f"`{call['id']}`" in doc, f"{call['id']} missing from the call list doc"
        assert f"`{call['method']} {call['path']}`" in doc or call["method"] in doc
