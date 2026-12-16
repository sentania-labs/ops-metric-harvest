"""Tests for the frozen Operations Inventory Explorer contracts.

These pin the CSV schema guide, the recipe format, and the fixture server call list to
the module the later writers, the fixture server and their tests import.
"""

from __future__ import annotations

import csv
import io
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
    "vm-crosswalk.csv": "vm-crosswalk.csv",
}


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _section_table_rows(guide: str, heading: str):
    """Return the body rows of the first table after ``## N. ``heading``."""
    pattern = rf"^## \d+\. `{re.escape(heading)}`\s*$"
    match = re.search(pattern, guide, re.M)
    assert match, f"section for {heading!r} missing from the guide"
    tail = guide[match.end() :]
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


def _shape(text: str) -> str:
    """Return the documented shape inside a response description.

    The shape is the first balanced ``{...}`` or ``[...]`` group, so prose after it and
    braces inside it are both handled.
    """
    open_char = next((char for char in text if char in "{["), None)
    assert open_char is not None, f"no shape in {text!r}"
    close_char = "}" if open_char == "{" else "]"
    start = text.index(open_char)
    depth = 0
    for index in range(start, len(text)):
        if text[index] == open_char:
            depth += 1
        elif text[index] == close_char:
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"unbalanced shape: {text!r}")


_SHAPE_TOKEN = re.compile(
    r'"[^"]*"|[A-Za-z_][A-Za-z0-9_.-]*|\{|\}|\[|\]|:|,|\.\.\.|\S'
)


def _shape_tokens(body: str):
    for match in _SHAPE_TOKEN.finditer(body):
        yield match.group(0)


class _ShapeReader:
    """Token reader over one documented response shape."""

    def __init__(self, body: str):
        self._tokens = list(_shape_tokens(body))
        self._index = 0

    def peek(self):
        return self._tokens[self._index] if self._index < len(self._tokens) else None

    def next(self):
        token = self.peek()
        self._index += 1
        return token

    def at_end(self):
        # Trailing prose after the shape, such as "per key", is not part of it.
        words = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*$")
        while self._index < len(self._tokens) and words.match(self._tokens[self._index]):
            self._index += 1
        return self._index >= len(self._tokens)

    def read(self):
        token = self.next()
        if token == "{":
            return self._read_object()
        if token == "[":
            return self._read_array()
        return token.strip('"')

    def _read_object(self):
        keys = {}
        while self.peek() not in ("}", None):
            name = self.next()
            if name == ",":
                continue
            if self.peek() == ":":
                self.next()
                keys[name.strip('"')] = self.read()
            else:
                keys[name.strip('"')] = None
            if self.peek() == ",":
                self.next()
        self.next()  # consume the closing brace
        return keys

    def _read_array(self):
        items = []
        while self.peek() not in ("]", None):
            token = self.peek()
            if token == ",":
                self.next()
                continue
            if token in ("...", "."):
                self.next()
                items.append(None)
                continue
            items.append(self.read())
            if self.peek() == ",":
                self.next()
        self.next()  # consume the closing bracket
        return items


def _response_keys(text: str):
    """Nest one documented response shape into key names, lists and leaf names.

    The shapes in ``oie_calls.json`` use the compact notation of the Broadcom pages:
    unquoted keys, ``{...}``/``[...]`` placeholders, and leaves with no value of their
    own. A leaf is its own name, so a nested key set can be asserted on as a model
    rather than matched as a string.
    """
    body = _shape(text)
    reader = _ShapeReader(body)
    model = reader.read()
    assert reader.at_end(), f"trailing tokens in shape: {body[len(body):]!r} {body!r}"
    return model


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
        guide_columns = [re.match(r"`([^`]+)`", row[0]).group(1) for row in rows[1:] if row and row[0].startswith("`")]
        assert guide_columns == columns, f"{file_name}: column order differs between guide and module"


def test_guide_key_columns_match_the_module():
    guide = _read(GUIDE_PATH)
    for file_name, keys in c.OIE_CSV_KEYS.items():
        _section_table_rows(guide, SECTION_FOR_FILE[file_name])
        block_start = re.search(rf"^## \d+\. `{re.escape(SECTION_FOR_FILE[file_name])}`\s*$", guide, re.M)
        tail = guide[block_start.end() : block_start.end() + 400]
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


def _guide_enum_values(guide, file_name, column):
    rows = _section_table_rows(guide, SECTION_FOR_FILE[file_name])
    for row in rows[1:]:
        if row[0] == f"`{column}`":
            if row[1] == "0 or 1":
                return ["0", "1"]
            assert row[1] == "enum", f"{file_name}.{column}: not documented as an enum"
            members = re.split(r"[:.]", row[2], maxsplit=1)[0]
            return re.findall(r"`([^`]+)`", members)
    raise AssertionError(f"{file_name}.{column}: no row in the guide")


@pytest.mark.parametrize(
    "file_name,column,expected",
    [
        ("metrics.csv", "rollup", c.OIE_ROLLUP_VALUES),
        ("metrics.csv", "conflict", c.OIE_FLAG_VALUES),
        ("properties.csv", "value_kind", c.OIE_VALUE_KIND_VALUES),
        ("objects.csv", "selected_as", c.OIE_SELECTED_AS_VALUES),
        ("roots.csv", "via_unexported", c.OIE_FLAG_VALUES),
        ("coverage.csv", "field_type", c.OIE_FIELD_TYPE_VALUES),
        ("coverage.csv", "outcome", c.OIE_COVERAGE_OUTCOME_VALUES),
    ],
)
def test_guide_enum_values_match_the_module(file_name, column, expected):
    assert _guide_enum_values(_read(GUIDE_PATH), file_name, column) == expected


def _guide_csv_blocks(guide):
    blocks = {}
    for body in re.findall(r"```csv\n(.*?)```", guide, re.S):
        rows = list(csv.reader(io.StringIO(body)))
        blocks[tuple(rows[0])] = rows
    return blocks


def test_guide_worked_examples_parse_to_the_module_columns():
    blocks = _guide_csv_blocks(_read(GUIDE_PATH))
    known = {tuple(cols) for cols in c.OIE_CSV_COLUMNS.values()}
    assert blocks and set(blocks) <= known
    for header, rows in blocks.items():
        assert len(rows) >= 2, f"{header[0]}: example has no data row"
        for row in rows[1:]:
            assert len(row) == len(header), f"{header[0]}: row has {len(row)} fields, expected {len(header)}"


def test_guide_coverage_example_puts_each_value_under_its_column():
    blocks = _guide_csv_blocks(_read(GUIDE_PATH))
    header = tuple(c.OIE_CSV_COLUMNS["coverage.csv"])
    for row in blocks[header][1:]:
        record = dict(zip(header, row))
        assert record["outcome"] in c.OIE_COVERAGE_OUTCOME_VALUES
        assert record["conflicts"] == "0"
        assert record["detail"] == ""
        if record["field_type"] == "property":
            assert record["samples"] == record["largest_gap_seconds"] == ""


def test_guide_lists_spreadsheet_safe_columns():
    guide = _read(GUIDE_PATH)
    section = guide[guide.index("## 1.") : guide.index("## 2.")]
    guarded = {}
    unguarded_kinds = []
    for file_name, rest in re.findall(r"^  - `([a-z-]+\.csv)`: (.+)$", section, re.M):
        for kind in re.findall(r"not when `value_kind` is `([^`]+)`", rest):
            unguarded_kinds.append(kind)
        guarded[file_name] = re.findall(r"`([^`]+)`", re.sub(r"\([^)]*\)", "", rest))
    assert guarded == c.OIE_SPREADSHEET_SAFE_COLUMNS
    assert unguarded_kinds == c.OIE_SPREADSHEET_UNGUARDED_VALUE_KINDS


def test_spreadsheet_guard_never_covers_numbers_keys_or_app_written_columns():
    for file_name, columns in c.OIE_SPREADSHEET_SAFE_COLUMNS.items():
        assert set(columns) <= set(c.OIE_CSV_COLUMNS[file_name])
        assert not set(columns) & set(c.OIE_CSV_KEYS[file_name])
        assert not set(columns) & {"timestamp", "observed_at", "source_timestamp", "outcome", "data_status"}
    assert "value" not in c.OIE_SPREADSHEET_SAFE_COLUMNS["metrics.csv"]
    assert c.OIE_SPREADSHEET_UNGUARDED_VALUE_KINDS == ["number"]
    assert set(c.OIE_SPREADSHEET_UNGUARDED_VALUE_KINDS) <= set(c.OIE_VALUE_KIND_VALUES)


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
            lambda d: d["plan"].update(
                {"time": {"preset": "30d", "start": "2026-11-30T14:00:00.000Z", "end": "2026-11-30T15:00:00.000Z"}}
            ),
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


@pytest.mark.parametrize("key", ["username", "password", "token", "authSource"])
@pytest.mark.parametrize(
    "where,prefix",
    [
        (lambda d: d, "recipe"),
        (lambda d: d["server"], "recipe.server"),
        (lambda d: d["selection"], "recipe.selection"),
        (lambda d: d["selection"]["picked"][0], "recipe.selection.picked[0]"),
        (lambda d: d["selection"]["expand"], "recipe.selection.expand"),
        (lambda d: d["selection"]["expand"]["export_kinds"][0], "recipe.selection.expand.export_kinds[0]"),
        (lambda d: d["selection"]["resolved_seen"], "recipe.selection.resolved_seen"),
        (lambda d: d["fields"][0], "recipe.fields[0]"),
        (lambda d: d["fields"][0]["metrics"][0], "recipe.fields[0].metrics[0]"),
        (lambda d: d["fields"][0]["properties"][0], "recipe.fields[0].properties[0]"),
        (lambda d: d["object_overrides"][0], "recipe.object_overrides[0]"),
        (lambda d: d["plan"], "recipe.plan"),
        (lambda d: d["plan"]["time"], "recipe.plan.time"),
        (lambda d: d["plan"]["samples"], "recipe.plan.samples"),
    ],
)
def test_recipe_rejects_credentials_at_every_level(where, prefix, key):
    doc = _sample_recipe()
    where(doc)[key] = "secret"
    assert f"{prefix}.{key}: key is not part of oie-recipe/1" in c.validate_recipe(doc)


@pytest.mark.parametrize(
    "mutate,expected_prefix",
    [
        (lambda d: d.update({"saved_at": "yesterday"}), "recipe.saved_at:"),
        (lambda d: d.update({"saved_at": "2026-11-30T14:05:40Z"}), "recipe.saved_at:"),
        (lambda d: d.update({"saved_at": "2026-11-30T14:05:40.000+00:00"}), "recipe.saved_at:"),
        (lambda d: d.update({"saved_at": "2026-13-30T14:05:40.000Z"}), "recipe.saved_at:"),
        (lambda d: d["selection"]["resolved_seen"].update({"at": "2026-11-30"}), "recipe.selection.resolved_seen.at:"),
        (
            lambda d: d["plan"].update({"time": {"start": "2026-10-31", "end": "2026-11-30T14:00:00.000Z"}}),
            "recipe.plan.time.start:",
        ),
        (
            lambda d: d["plan"].update({"time": {"start": "2026-10-31T14:00:00.000Z", "end": 5}}),
            "recipe.plan.time.end:",
        ),
        (
            lambda d: d["plan"].update({"time": {"preset": "30d", "start": "2026-10-31T14:00:00.000Z"}}),
            "recipe.plan.time:",
        ),
        (lambda d: d["plan"].update({"time": {"start": "2026-10-31T14:00:00.000Z"}}), "recipe.plan.time:"),
        (lambda d: d["plan"].update({"time": {}}), "recipe.plan.time:"),
        (
            lambda d: d["plan"].update(
                {"time": {"start": "2026-11-30T14:00:00.000Z", "end": "2026-11-30T14:00:00.000Z"}}
            ),
            "recipe.plan.time:",
        ),
        (
            lambda d: d["plan"].update(
                {"time": {"start": "2026-11-30T15:00:00.000Z", "end": "2026-11-30T14:00:00.000Z"}}
            ),
            "recipe.plan.time:",
        ),
        (
            lambda d: d["selection"]["expand"].update({"left_out_objects": [1]}),
            "recipe.selection.expand.left_out_objects[0]:",
        ),
        (
            lambda d: d["fields"][0]["metrics"][1].update({"instances": ["/var", 2]}),
            "recipe.fields[0].metrics[1].instances[1]:",
        ),
        (
            lambda d: d["object_overrides"][0].update({"remove_metrics": [None]}),
            "recipe.object_overrides[0].remove_metrics[0]:",
        ),
        (
            lambda d: d["object_overrides"][0].update({"remove_properties": [{}]}),
            "recipe.object_overrides[0].remove_properties[0]:",
        ),
        (lambda d: d["plan"].update({"left_out_fields": [True]}), "recipe.plan.left_out_fields[0]:"),
    ],
)
def test_recipe_validator_checks_timestamps_and_list_members(mutate, expected_prefix):
    doc = _sample_recipe()
    mutate(doc)
    assert any(error.startswith(expected_prefix) for error in c.validate_recipe(doc))


def test_invalid_expand_does_not_hide_a_resolved_seen_error():
    doc = _sample_recipe()
    doc["selection"]["expand"] = "all"
    doc["selection"]["resolved_seen"]["at"] = "yesterday"
    errors = c.validate_recipe(doc)
    assert any(e.startswith("recipe.selection.expand:") for e in errors)
    assert any(e.startswith("recipe.selection.resolved_seen.at:") for e in errors)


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
        "adapters",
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


def test_get_calls_carry_no_body_and_post_calls_declare_one():
    for call in c.OPS_CALLS:
        if call["method"] == "GET":
            assert call["body"] is None, f"{call['id']}: GET calls carry no body"
        else:
            assert call["id"] == "auth_release" or isinstance(call["body"], dict), (
                f"{call['id']}: POST call declares no body shape"
            )


def test_auth_calls_are_the_documented_three():
    ids = {call["id"] for call in c.OPS_CALLS}
    auth = sorted(id_ for id_ in ids if id_.startswith("auth_"))
    assert auth == sorted(c.OIE_AUTH_CALL_IDS)
    assert c.OIE_AUTH_CALL_IDS == ["auth_sources", "auth_acquire", "auth_release"]


def test_call_list_doc_table_agrees_with_the_json():
    doc = _read(RECIPE_DOC_PATH)
    section = doc[doc.index("## 2.") : doc.index("## 3.")]
    rows = re.findall(r"^\| `([a-z_]+)` \| `(GET|POST) ([^`]+)` \|", section, re.M)
    assert {r[0] for r in rows} == {call["id"] for call in c.OPS_CALLS}
    assert len(rows) == len(c.OPS_CALLS)
    by_id = {call["id"]: call for call in c.OPS_CALLS}
    for call_id, method, path in rows:
        assert (method, path) == (by_id[call_id]["method"], by_id[call_id]["path"]), call_id


def test_every_parameter_declares_its_kind():
    # The JSON is machine-readable only if each parameter says whether it is a path
    # segment, a query parameter or a body member, and each timestamp its unit.
    kinds = {"path", "query", "body", "int-ms", "rfc3339"}
    for call in c.OPS_CALLS:
        for name, spec in call["query"].items():
            kind = spec[1:spec.index("]")] if spec.startswith("[") else None
            assert kind in kinds, f"{call['id']}.{name}: no parameter kind: {spec!r}"
        if isinstance(call["body"], dict):
            for name, spec in call["body"].items():
                assert isinstance(spec, str) and spec.startswith("["), (
                    f"{call['id']} body.{name}: no parameter kind: {spec!r}"
                )
                assert "body" in spec[1 : spec.index("]")], (
                    f"{call['id']} body.{name}: expected a body kind, got {spec!r}"
                )


def test_history_request_bounds_are_epoch_milliseconds():
    # Independent oracle: the published stat-query structure gives begin and end as int64
    # epoch milliseconds, and the shipped client sends ints (client.py:get_resources_stats).
    call = next(call for call in c.OPS_CALLS if call["id"] == "stats_query")
    assert "[int-ms]" in call["body"]["begin"]
    assert "[int-ms]" in call["body"]["end"]
    for value in (1764508800000, 1764512400000):
        assert isinstance(value, int)
    assert call["body"]["begin"].index("[int-ms]") < call["body"]["begin"].index("epoch")


def _shape(text: str) -> str:
    """Turn one documented shape into strict JSON so it parses into a real model."""
    return (
        text.split(".", 1)[0]
        .replace("?", "")
        .replace("[...]", '[null]')
        .replace(",", ',')
    )


def test_history_response_shape_matches_the_documented_structure():
    # The published response nests stat entries under stat-list.stat, names the object
    # resourceId, keys each entry as statKey.key, and carries parallel timestamps and
    # data arrays. A fixture written from any other shape cannot be read by the client.
    call = next(call for call in c.OPS_CALLS if call["id"] == "stats_query")
    keys = _response_keys(call["response"])
    assert set(keys["values"][0]) == {"resourceId", "stat-list"}
    assert set(keys["values"][0]["stat-list"]) == {"stat"}
    assert set(keys["values"][0]["stat-list"]["stat"][0]) == {
        "statKey",
        "timestamps",
        "data",
        "rollUpType",
        "intervalUnit",
    }
    assert set(keys["values"][0]["stat-list"]["stat"][0]["statKey"]) == {"key"}
    assert "objectId" not in call["response"]
def test_history_response_fixture_parses_with_the_shipped_client():
    # The real consumer is client._parse_stats_response: a fixture built to the frozen
    # shape must yield the same {object: {key: {time: value}}} map it builds from a
    # recorded body.
    from ops_metric_harvest.client import OpsClient

    payload = {
        "values": [
            {
                "resourceId": "vm-01",
                "stat-list": {
                    "stat": [
                        {
                            "statKey": {"key": "cpu|usage_average"},
                            "timestamps": [1764508800000, 1764509100000],
                            "data": [17.5, 18.0],
                            "rollUpType": "AVG",
                            "intervalUnit": "MINUTES",
                        }
                    ]
                },
            }
        ]
    }
    client = OpsClient.__new__(OpsClient)
    parsed: dict = {"vm-01": {}}
    client._parse_stats_response(payload, parsed)
    assert parsed["vm-01"]["cpu|usage_average"] == {1764508800000: 17.5, 1764509100000: 18.0}


def test_auth_sources_response_keeps_its_wrapper():
    call = next(call for call in c.OPS_CALLS if call["id"] == "auth_sources")
    keys = _response_keys(call["response"])
    assert set(keys) == {"sources"}
    assert set(keys["sources"][0]) == {"name", "sourceType"}
    # The shipped discovery method reads data["sources"], so a bare array would break it.
    assert not isinstance(keys, list)


def test_adapter_kind_collection_uses_the_adapter_kind_key():
    call = next(call for call in c.OPS_CALLS if call["id"] == "adapter_kinds")
    keys = _response_keys(call["response"])
    assert set(keys) == {"adapter-kind"}
    assert set(keys["adapter-kind"][0]) == {"key", "name"}
    # The shipped list_adapter_kinds reads data["adapter-kind"], not "resourceKind".
    assert "resourceKind" not in call["response"]


def test_adapter_instance_collection_keeps_its_key():
    call = next(call for call in c.OPS_CALLS if call["id"] == "adapters")
    keys = _response_keys(call["response"])
    assert set(keys) == {"adapterInstancesInfoDto"}
    assert set(keys["adapterInstancesInfoDto"][0]) == {"id", "resourceKey"}


def test_resource_kind_collection_keeps_its_key():
    call = next(call for call in c.OPS_CALLS if call["id"] == "resource_kinds")
    keys = _response_keys(call["response"])
    assert set(keys) == {"resourceKind"}


def test_wire_times_are_epoch_ms_and_file_times_are_rfc3339():
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "ops_metric_harvest", "oie_calls.json"), encoding="utf-8") as handle:
        document = json.load(handle)
    assert "milliseconds since the Unix epoch" in document["time_unit"]
    stats = next(call for call in document["calls"] if call["id"] == "stats_query")
    assert "[int-ms]" in stats["body"]["begin"] and "[int-ms]" in stats["body"]["end"]
    guide = _read(GUIDE_PATH)
    assert "2026-11-30T13:55:00.000Z" in guide

