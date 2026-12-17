"""Tests for the OIE CSV writers, packaging, read-me and manifest."""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import textwrap
import tracemalloc
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ops_metric_harvest import oie_contract as c
from ops_metric_harvest.oie_csv import (
    TableWriter,
    classify_property_value,
    encode_field,
    format_number,
    format_row,
    format_timestamp,
    guard_text,
    validate_csv_file,
)
from ops_metric_harvest.oie_export import ExportWriter, count_phrase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OBJ_A = "6a2f0000-0000-4000-8000-0000000000a1"
OBJ_B = "6a2f0000-0000-4000-8000-0000000000b2"
T0 = datetime(2026, 11, 30, 13, 55, tzinfo=timezone.utc)


def metric_row(**over):
    row = dict(
        **{"pass": 1},
        object_id=OBJ_A,
        stat_key="cpu|usage_average",
        base_key="cpu|usage_average",
        timestamp=T0,
        value=17.5,
        unit="%",
        rollup="AVG",
        interval_seconds=300,
    )
    row.update(over)
    return row


def coverage_row(**over):
    row = dict(
        **{"pass": 1},
        object_id=OBJ_A,
        field_type="metric",
        field_key="cpu|usage_average",
        outcome="returned",
        samples=3,
        first_timestamp=T0,
        last_timestamp=T0 + timedelta(minutes=10),
        requested_rollup="AVG",
        requested_interval_seconds=300,
        actual_interval_seconds=300,
        largest_gap_seconds=300,
    )
    row.update(over)
    return row


def object_row(**over):
    row = dict(
        object_id=OBJ_A,
        name="web-01",
        kind_key="VirtualMachine",
        kind_name="Virtual Machine",
        adapter_kind_key="VMWARE",
        source_id="ai-0001",
        source_name="vc-harbor-01",
        selected_as="picked",
        identifiers=[{"name": "configId", "value": "421", "encoded": False}],
        data_status="Data receiving",
    )
    row.update(over)
    return row


def property_row(**over):
    row = dict(
        **{"pass": 1},
        object_id=OBJ_A,
        property_key="summary|guest|fullName",
        value="Ubuntu 22.04.3 LTS",
        source_type="string",
        observed_at=T0,
    )
    row.update(over)
    return row


def read_rows(path):
    with open(path, "r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# -- value formatting ----------------------------------------------------------


def test_timestamps_are_utc_milliseconds_with_z():
    assert format_timestamp(T0) == "2026-11-30T13:55:00.000Z"
    central = datetime(2026, 11, 30, 7, 55, 0, 123999, tzinfo=timezone(timedelta(hours=-6)))
    assert format_timestamp(central) == "2026-11-30T13:55:00.123Z"
    assert format_timestamp(1796046900000) == "2026-11-30T13:55:00.000Z"
    assert format_timestamp("2026-11-30T13:55:00.000Z") == "2026-11-30T13:55:00.000Z"


@pytest.mark.parametrize("bad", [datetime(2026, 1, 1), "2026-11-30 13:55:00", "2026-11-30T13:55:00Z", True, 1.5, None])
def test_timestamps_refuse_anything_else(bad):
    with pytest.raises((TypeError, ValueError)):
        format_timestamp(bad)


@pytest.mark.parametrize(
    "value,text",
    [(17.5, "17.5"), (4.0, "4.0"), (3, "3"), (-2, "-2"), (1e-7, "0.0000001"), (1.5e16, "15000000000000000"),
     (Decimal("0.10"), "0.10"), (123456789.123456, "123456789.123456")],
)
def test_numbers_are_invariant_without_exponent(value, text):
    assert format_number(value) == text


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, "7", None])
def test_numbers_refuse_what_is_not_a_value(bad):
    with pytest.raises((TypeError, ValueError)):
        format_number(bad)


def test_quoting_follows_rfc_4180_with_leading_and_trailing_space():
    assert encode_field("plain") == "plain"
    assert encode_field("a,b") == '"a,b"'
    assert encode_field('say "hi"') == '"say ""hi"""'
    assert encode_field("two\nlines") == '"two\nlines"'
    assert encode_field("cr\rhere") == '"cr\rhere"'
    assert encode_field(" lead") == '" lead"'
    assert encode_field("trail ") == '"trail "'
    assert encode_field("") == ""


def test_property_value_kinds_tell_null_from_empty():
    assert classify_property_value(None) == ("null", "")
    assert classify_property_value("") == ("empty", "")
    assert classify_property_value("x") == ("text", "x")
    assert classify_property_value(12) == ("number", "12")
    assert classify_property_value(0) == ("number", "0")
    assert classify_property_value(True) == ("json", "true")
    assert classify_property_value({"a": [1, 2]}) == ("json", '{"a":[1,2]}')


# -- spreadsheet safety, keyed by file and column ------------------------------------


@pytest.mark.parametrize("lead", ["=", "+", "-", "@", "\t", "\r"])
def test_guard_prefixes_every_formula_leader(lead):
    assert guard_text(lead + "SUM(A1)") == "'" + lead + "SUM(A1)"
    assert guard_text("safe" + lead) == "safe" + lead


def test_a_plain_number_keeps_its_leading_minus():
    """Live bug: the API answered the string "-1.0" and the guard wrote
    "'-1.0". A text that is a plain number - optional leading minus, digits,
    optional .digits, optional exponent - is written as it is; anything else
    that starts with a formula leader stays guarded."""
    for text in ("-1.0", "-1", "-1.5e10", "-0.001", "-12E-3"):
        assert guard_text(text) == text
        kind, _t = classify_property_value(text)
        assert kind == "text"  # the kind stays text; only the guard stands down
    for text in ("-cmd|x", "-1.0cmd", "--1", "+1", "-.", "-1e", "=-1.0"):
        assert guard_text(text).startswith("'")


def test_guard_applies_to_exactly_the_contract_columns():
    dangerous = "=cmd|' /C calc'!A0"
    for file_name, columns in c.OIE_CSV_COLUMNS.items():
        if file_name not in ("metrics.csv", "properties.csv", "objects.csv", "coverage.csv"):
            continue
        guarded = set(c.OIE_SPREADSHEET_SAFE_COLUMNS[file_name])
        builders = {
            "metrics.csv": lambda col: format_row(file_name, metric_row(**{col: dangerous})),
            "properties.csv": lambda col: format_row(file_name, property_row(**{col: dangerous})),
            "objects.csv": lambda col: format_row(file_name, object_row(**{col: dangerous})),
            "coverage.csv": lambda col: format_row(file_name, coverage_row(**{col: dangerous})),
        }
        for column in guarded:
            if column == "identifiers":
                continue
            cells = dict(zip(columns, builders[file_name](column)))
            assert cells[column] == "'" + dangerous, (file_name, column)


@pytest.mark.parametrize("lead", ["=", "+", "-", "@", "\t", "\r", " =", "\n="])
def test_writer_rejects_formula_text_in_unguarded_columns(tmp_path, lead):
    builders = {"metrics.csv": metric_row, "properties.csv": property_row,
                "objects.csv": object_row, "coverage.csv": coverage_row}
    columns = {"metrics.csv": ["stat_key", "base_key"],
               "properties.csv": ["property_key"],
               "objects.csv": ["kind_key", "adapter_kind_key", "source_id", "data_status"],
               "coverage.csv": ["field_key"]}
    for file_name, names in columns.items():
        for column in names:
            path = tmp_path / (column + ".csv")
            writer = TableWriter(file_name, str(path))
            try:
                with pytest.raises(ValueError, match="spreadsheet formula character"):
                    writer.write(**builders[file_name](**{column: lead + "1+1"}))
            finally:
                writer.close()
            assert validate_csv_file(str(path), file_name) == 0
            assert "1+1" not in path.read_text(encoding="utf-8-sig")


def test_safe_keys_are_not_renamed():
    key = "cpu:0|usage_average"
    cells = dict(zip(c.OIE_CSV_COLUMNS["metrics.csv"], format_row("metrics.csv", metric_row(stat_key=key))))
    assert cells["stat_key"] == key


def test_numeric_property_value_is_never_guarded_but_text_is():
    negative = dict(zip(c.OIE_CSV_COLUMNS["properties.csv"], format_row("properties.csv", property_row(value=-5))))
    assert negative["value"] == "-5" and negative["value_kind"] == "number"
    # Live bug: the string "-5" is a plain number; the guard stands down and
    # the kind stays text. Text that merely starts with a leader stays guarded.
    text = dict(zip(c.OIE_CSV_COLUMNS["properties.csv"], format_row("properties.csv", property_row(value="-5"))))
    assert text["value"] == "-5" and text["value_kind"] == "text"
    guarded = dict(zip(c.OIE_CSV_COLUMNS["properties.csv"], format_row("properties.csv", property_row(value="-cmd|x"))))
    assert guarded["value"] == "'-cmd|x" and guarded["value_kind"] == "text"


def test_objects_identifiers_are_compact_json():
    cells = dict(zip(c.OIE_CSV_COLUMNS["objects.csv"], format_row("objects.csv", object_row())))
    assert cells["identifiers"] == '[{"name":"configId","value":"421","encoded":false}]'


# -- row rules -------------------------------------------------------------------


def test_column_order_is_the_contract_order_whatever_the_argument_order():
    row = metric_row()
    shuffled = dict(reversed(list(row.items())))
    assert format_row("metrics.csv", row) == format_row("metrics.csv", shuffled)


@pytest.mark.parametrize(
    "file_name,row",
    [
        ("metrics.csv", metric_row(**{"pass": 0})),
        ("metrics.csv", metric_row(object_id="not-a-uuid")),
        ("metrics.csv", metric_row(object_id=OBJ_A + "\n")),
        ("objects.csv", object_row(identifiers="{not json")),
        ("properties.csv", property_row(value="a\x00b")),
        ("metrics.csv", metric_row(value=None)),
        ("metrics.csv", metric_row(value=float("nan"))),
        ("metrics.csv", metric_row(rollup="MEDIAN")),
        ("metrics.csv", metric_row(rollup="NONE", interval_seconds=300)),
        ("metrics.csv", metric_row(conflict=2)),
        ("metrics.csv", metric_row(extra="x")),
        ("metrics.csv", metric_row(stat_key="")),
        ("objects.csv", object_row(selected_as="clicked")),
        ("coverage.csv", coverage_row(outcome="ok")),
        ("coverage.csv", coverage_row(first_timestamp=T0 + timedelta(days=1))),
        ("coverage.csv", coverage_row(field_type="property", field_key="a|b")),
        ("properties.csv", property_row(value_kind="text")),
        ("properties.csv", property_row(observed_at=None)),
    ],
)
def test_bad_rows_are_refused(file_name, row):
    with pytest.raises((TypeError, ValueError)):
        format_row(file_name, row)


def test_a_property_coverage_row_leaves_metric_columns_empty():
    row = coverage_row(field_type="property", field_key="summary|guest|fullName",
                       samples=None, first_timestamp=None, last_timestamp=None, requested_rollup=None,
                       requested_interval_seconds=None, actual_interval_seconds=None, largest_gap_seconds=None)
    cells = dict(zip(c.OIE_CSV_COLUMNS["coverage.csv"], format_row("coverage.csv", row)))
    assert cells["samples"] == "" and cells["conflicts"] == ""


def test_none_unit_and_instance_are_empty_not_text():
    cells = dict(zip(c.OIE_CSV_COLUMNS["metrics.csv"], format_row("metrics.csv", metric_row(unit=None, instance=None))))
    assert cells["unit"] == "" and cells["instance"] == "" and cells["conflict"] == "0"


# -- table writer and validator ------------------------------------------------------


def test_every_file_validates_against_the_guide(tmp_path):
    samples = {
        "metrics.csv": [metric_row(), metric_row(instance="/var", unit="=GB", value=-4, stat_key="a|b,c", timestamp=T0 + timedelta(minutes=5)),
                        metric_row(rollup="NONE", interval_seconds=None, conflict=1)],
        "properties.csv": [property_row(), property_row(value=None, property_key="a"), property_row(value="", property_key="b"),
                           property_row(value=3.25, property_key="c"), property_row(value=["x", 1], property_key="d"),
                           property_row(value="=1+1", property_key="e", source_timestamp=T0), property_row(value="line\nbreak", property_key="f")],
        "objects.csv": [object_row(), object_row(object_id=OBJ_B, name="-neg", identifiers=None, selected_as="found_under", source_name=" padded ")],
        "coverage.csv": [coverage_row(), coverage_row(outcome="failed", detail="=Server said no\nretry"),
                         coverage_row(field_type="property", field_key="p", samples=None, first_timestamp=None, last_timestamp=None,
                                      requested_rollup=None, requested_interval_seconds=None, actual_interval_seconds=None,
                                      largest_gap_seconds=None)],
    }
    for name, rows in samples.items():
        path = str(tmp_path / name)
        writer = TableWriter(name, path)
        for row in rows:
            writer.write(**row)
        digest = writer.close()
        assert validate_csv_file(path) == len(rows)
        assert len(digest) == 64
        raw = open(path, "rb").read()
        assert not raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in raw
        assert read_rows(path)[0].keys() == set(c.OIE_CSV_COLUMNS[name])
        assert list(read_rows(path)[0].keys()) == c.OIE_CSV_COLUMNS[name]


def test_property_null_and_empty_survive_a_round_trip(tmp_path):
    path = str(tmp_path / "properties.csv")
    writer = TableWriter("properties.csv", path)
    writer.write(**property_row(value=None, property_key="n"))
    writer.write(**property_row(value="", property_key="e"))
    writer.close()
    rows = {r["property_key"]: r for r in read_rows(path)}
    assert rows["n"]["value"] == rows["e"]["value"] == ""
    assert (rows["n"]["value_kind"], rows["e"]["value_kind"]) == ("null", "empty")


def test_validator_catches_a_hand_edited_file(tmp_path):
    path = str(tmp_path / "metrics.csv")
    writer = TableWriter("metrics.csv", path)
    writer.write(**metric_row())
    writer.close()
    good = open(path, encoding="utf-8").read()
    cases = {
        "header": good.replace("pass,object_id", "object_id,pass", 1),
        "timestamp": good.replace("13:55:00.000Z", "13:55:00Z"),
        "exponent": good.replace(",17.5,", ",1.75e1,"),
        "enum": good.replace(",AVG,", ",MEDIAN,"),
        "unguarded": good.replace(",%,", ",=%,"),
        "unsafe key": good.replace("cpu|usage_average", "=1+1"),
        "short row": good.rstrip("\n") + "\n1,2\n",
    }
    for label, text in cases.items():
        broken = tmp_path / f"{label}.csv"
        broken.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            validate_csv_file(str(broken), "metrics.csv")


# -- packaging ---------------------------------------------------------------------


def finish_simple(tmp_path, status="COMPLETE", **kwargs):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv"], **kwargs)
    writer.metric(**metric_row())
    writer.coverage(**coverage_row(outcome="returned" if status == "COMPLETE" else "failed", detail=None))
    return writer


def test_metrics_only_picked_export_is_one_plain_csv(tmp_path):
    result = finish_simple(tmp_path).finish("COMPLETE")
    assert not result.packaged
    assert os.path.basename(result.path) == "metrics.csv"
    assert sorted(os.listdir(tmp_path)) == ["metrics.csv"]
    assert validate_csv_file(result.path) == 1


@pytest.mark.parametrize("kwargs", [dict(expanded=True), dict(share_safe=True), dict(manifest=True)])
def test_expansion_share_safe_or_manifest_makes_a_zip(tmp_path, kwargs):
    result = finish_simple(tmp_path, **kwargs).finish("COMPLETE")
    assert result.packaged and result.path.endswith("export.zip")
    with zipfile.ZipFile(result.path) as archive:
        names = archive.namelist()
    assert names[0] == "README.txt" and "metrics.csv" in names and "coverage.csv" in names
    assert ("manifest.json" in names) == bool(kwargs.get("manifest"))
    assert not any(n.endswith(".incomplete") for n in os.listdir(tmp_path))


def build_full(tmp_path, status, **kwargs):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv", "properties.csv", "objects.csv"], **kwargs)
    writer.object(**object_row(identifiers=None if kwargs.get("share_safe") else object_row()["identifiers"]))
    writer.metric(**metric_row())
    writer.property(**property_row())
    writer.coverage(**coverage_row())
    if status != "COMPLETE":
        outcome = "cancelled" if status == "CANCELLED" else "failed"
        writer.coverage(**coverage_row(object_id=OBJ_B, outcome=outcome, samples=None, first_timestamp=None,
                                       last_timestamp=None, requested_rollup=None, requested_interval_seconds=None,
                                       actual_interval_seconds=None, largest_gap_seconds=None, detail="retries exhausted"))
    return writer


def test_properties_make_a_zip_and_every_csv_validates(tmp_path):
    result = build_full(tmp_path, "COMPLETE").finish("COMPLETE")
    extract = tmp_path / "x"
    with zipfile.ZipFile(result.path) as archive:
        archive.extractall(extract)
    for name in ("metrics.csv", "properties.csv", "objects.csv", "coverage.csv"):
        assert validate_csv_file(str(extract / name)) >= 1
    readme = (extract / "README.txt").read_text(encoding="utf-8")
    assert readme.splitlines()[0] == "oie-csv/1.0 COMPLETE"


@pytest.mark.parametrize("status", ["PARTIAL", "CANCELLED"])
def test_unfinished_export_is_unmistakable(tmp_path, status):
    result = build_full(tmp_path, status, failed_relationship_queries=["descendants of esx-quay-b-07"]).finish(status)
    assert os.path.basename(result.path) == f"export-{status}.zip"
    assert os.listdir(tmp_path) == [f"export-{status}.zip"]
    with zipfile.ZipFile(result.path) as archive:
        assert archive.comment == f"oie-csv/1.0 {status}".encode()
        lines = archive.read("README.txt").decode().splitlines()
        coverage = list(csv.DictReader(archive.read("coverage.csv").decode().splitlines()))
    assert lines[0] == f"oie-csv/1.0 {status}"
    assert lines[1] == "Not in scope: descendants of esx-quay-b-07"
    assert any(r["outcome"] in ("failed", "cancelled") for r in coverage)
    assert "One object and field pair is missing" in "\n".join(lines)


def test_a_cancelled_single_metrics_file_still_becomes_a_zip(tmp_path):
    result = finish_simple(tmp_path, "CANCELLED")
    result.coverage(**coverage_row(object_id=OBJ_B, outcome="cancelled", samples=None, first_timestamp=None, last_timestamp=None,
                                   requested_rollup=None, requested_interval_seconds=None, actual_interval_seconds=None,
                                   largest_gap_seconds=None))
    done = result.finish("CANCELLED")
    assert done.packaged and done.path.endswith("export-CANCELLED.zip")
    assert "metrics.csv" not in os.listdir(tmp_path)


def test_a_run_that_never_finishes_leaves_an_incomplete_folder(tmp_path):
    with pytest.raises(RuntimeError):
        with ExportWriter(str(tmp_path), "export", files=["metrics.csv"]) as writer:
            writer.metric(**metric_row())
            raise RuntimeError("worker died")
    assert os.listdir(tmp_path) == ["export.incomplete"]
    with pytest.raises(FileExistsError):
        ExportWriter(str(tmp_path), "export", files=["metrics.csv"])


@pytest.mark.parametrize(
    "status,outcome",
    [("COMPLETE", "failed"), ("COMPLETE", "cancelled"), ("COMPLETE", "denied"), ("PARTIAL", "returned"),
     ("CANCELLED", "failed"), ("CANCELLED", "returned")],
)
def test_status_must_agree_with_coverage(tmp_path, status, outcome):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv"], expanded=True)
    writer.coverage(**coverage_row(outcome=outcome, samples=None, first_timestamp=None, last_timestamp=None,
                                   requested_rollup=None, requested_interval_seconds=None,
                                   actual_interval_seconds=None, largest_gap_seconds=None))
    with pytest.raises(ValueError):
        writer.finish(status)


def test_unknown_status_and_missing_table_are_refused(tmp_path):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv"])
    with pytest.raises(ValueError):
        writer.property(**property_row())
    with pytest.raises(ValueError):
        writer.finish("DONE")


def test_an_export_never_overwrites_a_file(tmp_path):
    finish_simple(tmp_path).finish("COMPLETE")
    before = (tmp_path / "metrics.csv").read_bytes()
    with pytest.raises(FileExistsError):
        finish_simple(tmp_path)
    assert (tmp_path / "metrics.csv").read_bytes() == before
    assert sorted(os.listdir(tmp_path)) == ["metrics.csv"]


def test_a_file_that_appears_mid_run_is_refused_before_anything_is_closed(tmp_path):
    writer = finish_simple(tmp_path)
    (tmp_path / "metrics.csv").write_text("someone else's file")
    with pytest.raises(FileExistsError):
        writer.finish("COMPLETE")
    assert (tmp_path / "metrics.csv").read_text() == "someone else's file"
    (tmp_path / "metrics.csv").unlink()
    result = writer.finish("COMPLETE")
    assert validate_csv_file(result.path) == 1


def test_an_earlier_partial_zip_blocks_a_new_export_up_front(tmp_path):
    (tmp_path / "export-PARTIAL.zip").write_bytes(b"earlier")
    with pytest.raises(FileExistsError):
        finish_simple(tmp_path)
    assert (tmp_path / "export-PARTIAL.zip").read_bytes() == b"earlier"


def test_a_stem_with_a_trailing_newline_is_refused(tmp_path):
    with pytest.raises(ValueError):
        ExportWriter(str(tmp_path), "abc\n", files=["metrics.csv"])
    assert os.listdir(tmp_path) == []


def test_a_filesystem_without_hard_links_still_publishes_whole_files(tmp_path, monkeypatch):
    def no_links(source, final):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    result = finish_simple(tmp_path).finish("COMPLETE")
    assert validate_csv_file(result.path) == 1
    assert sorted(os.listdir(tmp_path)) == ["metrics.csv"]


def test_a_failed_copy_leaves_nothing_under_the_deliverable_name(tmp_path, monkeypatch):
    def no_links(source, final):
        raise OSError(1, "Operation not permitted")

    def broken_copy(reader, writer):
        writer.write(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(shutil, "copyfileobj", broken_copy)
    with pytest.raises(OSError):
        finish_simple(tmp_path).finish("COMPLETE")
    assert not (tmp_path / "metrics.csv").exists()
    assert not (tmp_path / "metrics.csv.part").exists()


@pytest.mark.parametrize("bad", [{"range": T0}, {"n": float("nan")}, {"s": {1, 2}}])
def test_run_info_that_cannot_be_json_is_refused_up_front(tmp_path, bad):
    with pytest.raises((TypeError, ValueError)):
        ExportWriter(str(tmp_path), "export", files=["metrics.csv"], manifest=True, run_info=bad)
    assert os.listdir(tmp_path) == []


FAILED = dict(outcome="failed", samples=None, first_timestamp=None, last_timestamp=None, requested_rollup=None,
              requested_interval_seconds=None, actual_interval_seconds=None, largest_gap_seconds=None)


def test_a_later_pass_that_returns_a_pair_clears_its_gap(tmp_path):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv"], manifest=True)
    writer.metric(**metric_row())
    writer.coverage(**coverage_row(**FAILED))
    writer.coverage(**coverage_row(**{"pass": 2}))
    result = writer.finish("COMPLETE")
    with zipfile.ZipFile(result.path) as archive:
        rows = list(csv.DictReader(archive.read("coverage.csv").decode().splitlines()))
    assert [(r["pass"], r["outcome"]) for r in rows] == [("1", "failed"), ("2", "returned")]


def test_a_pair_that_still_fails_in_the_latest_pass_stays_a_gap(tmp_path):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv"])
    writer.coverage(**coverage_row(**FAILED))
    writer.coverage(**coverage_row(**{"pass": 2}, **FAILED))
    with pytest.raises(ValueError):
        writer.finish("COMPLETE")
    with zipfile.ZipFile(writer.finish("PARTIAL").path) as archive:
        assert "One object and field pair is missing" in archive.read("README.txt").decode()


def test_a_pair_returned_then_failed_in_a_later_pass_is_a_gap(tmp_path):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv"])
    writer.coverage(**coverage_row())
    writer.coverage(**coverage_row(**{"pass": 2}, **FAILED))
    with pytest.raises(ValueError):
        writer.finish("COMPLETE")


def test_a_cancelled_pair_is_not_cleared_by_another_pairs_return(tmp_path):
    writer = ExportWriter(str(tmp_path), "export", files=["metrics.csv"])
    writer.coverage(**coverage_row(**dict(FAILED, outcome="cancelled")))
    writer.coverage(**coverage_row(object_id=OBJ_B, **{"pass": 2}))
    with pytest.raises(ValueError):
        writer.finish("COMPLETE")
    assert writer.finish("CANCELLED").path.endswith("export-CANCELLED.zip")


def test_text_that_cannot_be_utf8_is_refused_at_write_time(tmp_path):
    writer = ExportWriter(str(tmp_path), "export", files=["objects.csv"])
    with pytest.raises(ValueError):
        writer.object(**object_row(name="vm\ud800"))
    writer.object(**object_row())
    writer.coverage(**coverage_row())
    result = writer.finish("COMPLETE")
    with zipfile.ZipFile(result.path) as archive:
        assert len(archive.read("objects.csv").decode("utf-8").splitlines()) == 2


def test_a_second_zip_export_into_the_same_folder_is_refused_up_front(tmp_path):
    build_full(tmp_path, "COMPLETE").finish("COMPLETE")
    with pytest.raises(FileExistsError):
        build_full(tmp_path, "COMPLETE")


def test_share_safe_refuses_identifiers(tmp_path):
    writer = ExportWriter(str(tmp_path), "export", files=["objects.csv"], share_safe=True)
    with pytest.raises(ValueError):
        writer.object(**object_row())
    writer.object(**object_row(identifiers=None))


def test_bad_stems_and_files_are_refused(tmp_path):
    for stem in ("../x", "a/b", ""):
        with pytest.raises(ValueError):
            ExportWriter(str(tmp_path), stem, files=["metrics.csv"])
    for files in ([], ["coverage.csv"], ["unknown.csv"]):
        with pytest.raises(ValueError):
            ExportWriter(str(tmp_path), "ok", files=files)


# -- read-me and manifest ----------------------------------------------------------


def test_manifest_is_off_by_default_and_hashes_every_file(tmp_path):
    plain = build_full(tmp_path, "COMPLETE").finish("COMPLETE")
    with zipfile.ZipFile(plain.path) as archive:
        assert "manifest.json" not in archive.namelist()
    other = tmp_path / "other"
    result = build_full(other, "COMPLETE", manifest=True, run_info={"ops_version": "9.0.0", "roots": ["cluster-a"]}).finish("COMPLETE")
    import hashlib
    with zipfile.ZipFile(result.path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["schema"] == "oie-csv/1.0" and manifest["status"] == "COMPLETE"
        assert manifest["identifiers"] == "vcf_operations" and manifest["passes"] == [1]
        assert manifest["ops_version"] == "9.0.0"
        for name, entry in manifest["files"].items():
            data = archive.read(name)
            assert entry["sha256"] == hashlib.sha256(data).hexdigest()
            assert entry["rows"] == len(data.decode().splitlines()) - 1 or name == "coverage.csv"
        assert manifest["started_at"].endswith("Z") and manifest["finished_at"].endswith("Z")
        assert "manifest.json" in archive.read("README.txt").decode()


@pytest.mark.parametrize("key", ["password", "api_token", "Authorization", "client_secret"])
def test_credentials_never_enter_run_info(tmp_path, key):
    with pytest.raises(ValueError):
        ExportWriter(str(tmp_path), "export", files=["metrics.csv"], manifest=True, run_info={"server": {key: "x"}})


def test_share_safe_readme_says_what_changed(tmp_path):
    result = build_full(tmp_path, "COMPLETE", share_safe=True).finish("COMPLETE")
    with zipfile.ZipFile(result.path) as archive:
        text = archive.read("README.txt").decode()
    assert "Share-safe" in text and "Free-text values are not replaced" in text
    plain = build_full(tmp_path / "p", "COMPLETE").finish("COMPLETE")
    with zipfile.ZipFile(plain.path) as archive:
        assert "Share-safe" not in archive.read("README.txt").decode()


def test_readme_text_follows_the_ui_text_rules(tmp_path):
    texts = []
    for status in ("COMPLETE", "PARTIAL", "CANCELLED"):
        folder = tmp_path / status
        result = build_full(folder, status, share_safe=True, manifest=True,
                            failed_relationship_queries=["descendants of esx-quay-b-07"]).finish(status)
        with zipfile.ZipFile(result.path) as archive:
            texts.append(archive.read("README.txt").decode())
    for text in texts:
        assert "—" not in text and "–" not in text and "!" not in text
        for banned in ("thing", "stuff", "Just ", "Simply", "Let's", "Don't worry", "(s)"):
            assert banned not in text
        assert "\r" not in text
        for line in text.splitlines()[3:]:
            if line.endswith(":"):
                continue
            first = line.split(" ", 1)[0]
            assert not first[:1].islower() or ":" in first or first in ("object_id", "identifiers", "metrics.csv"), line


def test_count_phrase_spells_one_to_nine_and_uses_digits_from_ten():
    assert count_phrase(1, "row") == "one row"
    assert count_phrase(0, "row") == "no rows"
    assert count_phrase(9, "row") == "nine rows"
    assert count_phrase(10, "row") == "10 rows"
    assert count_phrase(1234567, "row") == "1234567 rows"
    assert count_phrase(2, "object and field pair") == "two object and field pairs"


# -- scale -------------------------------------------------------------------------

LARGE_RUN = textwrap.dedent(
    """
    import resource, sys
    sys.path.insert(0, sys.argv[3])
    from datetime import datetime, timedelta, timezone
    from ops_metric_harvest.oie_export import ExportWriter

    rows = int(sys.argv[2])
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    ids = [f"6a2f0000-0000-4000-8000-{n:012d}" for n in range(200)]
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    writer = ExportWriter(sys.argv[1], "big", files=["metrics.csv"], expanded=True)
    for i in range(rows):
        writer.metric(**{"pass": 1}, object_id=ids[i % 200], stat_key="cpu|usage_average",
                      base_key="cpu|usage_average", instance="inst,%d" % (i % 7),
                      timestamp=start + timedelta(seconds=300 * (i // 200)), value=i / 7,
                      unit="%", rollup="AVG", interval_seconds=300)
    writer.coverage(**{"pass": 1}, object_id=ids[0], field_type="metric", field_key="cpu|usage_average",
                    outcome="returned", samples=rows)
    writer.finish("COMPLETE")
    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(after - before)
    """
)


def test_large_synthetic_export_holds_memory_flat(tmp_path):
    rows = 1_500_000
    done = subprocess.run(
        [sys.executable, "-c", LARGE_RUN, str(tmp_path), str(rows), REPO_ROOT],
        capture_output=True, text=True, timeout=600, check=True, cwd=str(tmp_path),
    )
    growth_kb = int(done.stdout.strip())
    assert growth_kb < 60_000, f"memory grew by {growth_kb} kB over {rows} rows"
    zip_path = tmp_path / "big.zip"
    extract = tmp_path / "out"
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(extract)
    assert validate_csv_file(str(extract / "metrics.csv")) == rows
    assert validate_csv_file(str(extract / "coverage.csv")) == 1


def test_peak_python_allocation_does_not_grow_with_rows(tmp_path):
    def run(rows, folder):
        tracemalloc.start()
        writer = ExportWriter(str(folder), "t", files=["metrics.csv"], expanded=True)
        for i in range(rows):
            writer.metric(**metric_row(timestamp=T0 + timedelta(seconds=i), value=i * 0.5))
        writer.coverage(**coverage_row())
        writer.finish("COMPLETE")
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return peak

    small = run(20_000, tmp_path / "s")
    large = run(200_000, tmp_path / "l")
    assert large < small * 1.5 + 200_000, (small, large)
    assert large < 2_000_000


# -- publication fallback and metadata checks (review threads) ------------------------


def _no_hard_links(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("hard links not supported")

    monkeypatch.setattr(os, "link", refuse)


def test_tuples_in_run_info_are_checked_for_credentials(tmp_path):
    with pytest.raises(ValueError):
        ExportWriter(str(tmp_path), "export", files=["metrics.csv"], manifest=True,
                     run_info={"scope": ({"api_token": "x"},)})


def test_fallback_publish_refuses_a_file_that_appears_late(tmp_path, monkeypatch):
    _no_hard_links(monkeypatch)
    writer = finish_simple(tmp_path)
    final = tmp_path / "metrics.csv"
    # A file created after the early check must survive.
    original = ExportWriter._refuse_existing

    def create_after_check(path):
        original(path)
        final.write_text("someone else's file")

    monkeypatch.setattr(ExportWriter, "_refuse_existing", staticmethod(create_after_check))
    with pytest.raises(FileExistsError):
        writer.finish("COMPLETE")
    assert final.read_text() == "someone else's file"


def test_fallback_publish_works_and_leaves_no_part_file(tmp_path, monkeypatch):
    _no_hard_links(monkeypatch)
    result = finish_simple(tmp_path).finish("COMPLETE")
    assert validate_csv_file(result.path) == 1
    assert sorted(os.listdir(tmp_path)) == ["metrics.csv"]


def test_fallback_publish_keeps_a_part_file_it_did_not_create(tmp_path, monkeypatch):
    _no_hard_links(monkeypatch)
    writer = finish_simple(tmp_path)
    other = tmp_path / "metrics.csv.part"
    other.write_text("another export's output")
    with pytest.raises(FileExistsError):
        writer.finish("COMPLETE")
    assert other.read_text() == "another export's output"


def test_close_closes_the_handle_even_when_a_flush_raises(tmp_path):
    """Finding 6: if the flush fails, close() still closes the handle, so
    cleanup can always delete the tmp file (Windows cannot delete an open
    one); the error itself still propagates."""
    path = tmp_path / "properties.csv"
    writer = TableWriter("properties.csv", str(path))
    writer.write(**property_row())

    class Broken:
        closed = False

        def write(self, _data):
            raise OSError("flush fails")

        def close(self):
            self.closed = True

    broken = Broken()
    writer._handle = broken
    with pytest.raises(OSError):
        writer.close()
    assert broken.closed
    assert writer._handle is None
    os.remove(path)  # the tmp file is deletable: nothing holds it open
