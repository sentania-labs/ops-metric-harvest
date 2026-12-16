"""Tests for the batch fetch module: the plan, and the fetch of one unit.

A unit is one UTC day for one chunk of objects of one kind: one POST per
unit, one file per finished unit. The desktop runner stays out of this.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os

import pytest

from ops_metric_harvest.engine import Inventory
from ops_metric_harvest.oie_batch import DAY_MS, build_plan, fetch_metric_unit, load_metric_fields
from ops_metric_harvest.oie_fixtures import EPOCH_MS
from ops_metric_harvest.session import Session
from tests.fixtures.oie_http import serve_fixture


def _objects(*ids, kind="VirtualMachine"):
    return [{"id": i, "adapter_kind": "VMWARE", "kind": kind} for i in ids]


def _vm_object(session):
    inv = Inventory(session.client)
    return next(o for o in inv.search('web-01') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')


def _day_unit(session, obj, keys=("cpu|usage_average",), days=1):
    plan = build_plan([{"id": obj["identifier"],
                        "adapter_kind": obj["resourceKey"]["adapterKindKey"],
                        "kind": obj["resourceKey"]["resourceKindKey"]}],
                      {obj["resourceKey"]["resourceKindKey"]: list(keys)}, EPOCH_MS, days=days)
    return plan["units"][0]


def _csv_rows(directory, unit):
    with open(os.path.join(directory, unit["id"] + ".csv"), newline="") as handle:
        return list(csv.DictReader(handle))


def _sidecar(directory, unit):
    with open(os.path.join(directory, unit["id"] + ".json")) as handle:
        return json.load(handle)


def test_fetch_metric_unit_posts_once_and_writes_the_day(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        control['bodies'] = []
        unit = _day_unit(session, obj)
        sidecar = fetch_metric_unit(session.client, unit, str(tmp_path))
        # Exactly one request, with exactly the captured body.
        assert [call for call in calls if call[1] == '/resources/stats/query'] == [('POST', '/resources/stats/query')]
        assert control['bodies'] == [{"resourceId": [obj["identifier"]], "statKey": ["cpu|usage_average"],
                                      "begin": unit["begin"], "end": unit["end"],
                                      "intervalType": "MINUTES", "intervalQuantifier": 5,
                                      "rollUpType": "AVG"}]
        # A full UTC day of 5-minute samples: 288 rows, sorted, with the answer's cadence.
        rows = _csv_rows(str(tmp_path), unit)
        assert len(rows) == 288
        assert [r["timestamp"] for r in rows] == sorted(r["timestamp"] for r in rows)
        assert {r["pass"] for r in rows} == {"1"}
        assert {r["stat_key"] for r in rows} == {"cpu|usage_average"}
        assert {r["base_key"] for r in rows} == {"cpu|usage_average"}
        assert {r["instance"] for r in rows} == {""}
        assert {r["unit"] for r in rows} == {""}
        assert {r["rollup"] for r in rows} == {"AVG"}
        assert {r["interval_seconds"] for r in rows} == {"300"}
        assert {r["conflict"] for r in rows} == {"0"}
        # The sidecar counts the fragment and hashes it; the CSV is what it hashes.
        digest = hashlib.sha256(open(os.path.join(str(tmp_path), unit["id"] + ".csv"), "rb").read()).hexdigest()
        assert sidecar["rows"] == 288 and sidecar["sha256"] == digest
        pair, = sidecar["pairs"]
        assert (pair["object_id"], pair["key"]) == (obj["identifier"], "cpu|usage_average")
        assert pair["rows"] == 288 and pair["conflicts"] == 0
        assert pair["first_timestamp"] < pair["last_timestamp"]
        assert pair["gap_histogram"] == {"300": 287}
        # The JSON is the done marker: no .tmp remains, both files are there.
        assert sorted(os.listdir(tmp_path)) == sorted([unit["id"] + ".csv", unit["id"] + ".json"])
        session.logout()


def test_only_asked_rows_in_the_window_are_written_and_repeats_collapse(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj, keys=("cpu|usage_average",))
        begin = unit["begin"]
        t0, t1 = begin + 299999, begin + 599999
        control['override'] = (
            lambda method, path, body: path == '/resources/stats/query',
            {"values": [
                {"resourceId": obj["identifier"], "stat-list": {"stat": [
                    {"statKey": {"key": "cpu|usage_average"},
                     "timestamps": [t0, t0, t1, t1, begin - 1, unit["end"] + 299999],
                     "data": [1.0, 1.0, 3.0, 4.0, 8.8, 9.9],
                     "rollUpType": "AVG",
                     "intervalUnit": {"intervalType": "MINUTES", "quantifier": 5}}]}},
                # A resource and a key this unit never asked for: both ignored.
                {"resourceId": "someone-else", "stat-list": {"stat": [
                    {"statKey": {"key": "cpu|usage_average"}, "timestamps": [t0], "data": [7.0],
                     "rollUpType": "AVG"}]}},
                {"resourceId": obj["identifier"], "stat-list": {"stat": [
                    {"statKey": {"key": "disk|requests"}, "timestamps": [t0], "data": [2.0],
                     "rollUpType": "AVG"}]}},
            ]})
        fetch_metric_unit(session.client, unit, str(tmp_path))
        rows = _csv_rows(str(tmp_path), unit)
        # The exact repeat collapses; the conflict keeps both values, in answer order.
        from ops_metric_harvest.oie_csv import format_timestamp
        assert [(r["timestamp"], r["value"], r["conflict"]) for r in rows] == [
            (format_timestamp(t0), "1.0", "0"),
            (format_timestamp(t1), "3.0", "1"),
            (format_timestamp(t1), "4.0", "1"),
        ]
        sidecar = _sidecar(str(tmp_path), unit)
        pair, = sidecar["pairs"]
        assert (pair["rows"], pair["conflicts"]) == (3, 2)
        assert pair["gap_histogram"] == {"300": 1}
        session.logout()


def test_an_empty_answer_is_a_finished_unit(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj)
        control['override'] = (lambda method, path, body: path == '/resources/stats/query', {"values": []})
        sidecar = fetch_metric_unit(session.client, unit, str(tmp_path))
        assert sidecar == {"rows": 0, "sha256": sidecar["sha256"], "pairs": []}
        assert _csv_rows(str(tmp_path), unit) == []
        session.logout()


@pytest.mark.parametrize("shape", ["no-rollup", "unequal", "nan"])
def test_a_bad_answer_raises_and_leaves_no_files(tmp_path, shape):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj)
        stat = {"statKey": {"key": "cpu|usage_average"}, "timestamps": [unit["begin"] + 299999]}
        if shape == "no-rollup":
            # A stat entry without rollUpType.
            stat["data"] = [1.0]
        elif shape == "unequal":
            # Unequal timestamp and data lengths.
            stat.update(data=[1.0, 2.0], rollUpType="AVG",
                        intervalUnit={"intervalType": "MINUTES", "quantifier": 5})
        else:
            # A value no number column can hold.
            stat.update(data=[float("nan")], rollUpType="AVG",
                        intervalUnit={"intervalType": "MINUTES", "quantifier": 5})
        control['override'] = (lambda method, path, body: path == '/resources/stats/query',
                               {"values": [{"resourceId": obj["identifier"],
                                            "stat-list": {"stat": [stat]}}]})
        with pytest.raises(Exception):
            fetch_metric_unit(session.client, unit, str(tmp_path))
        assert os.listdir(tmp_path) == []
        session.logout()


def test_load_metric_fields_reads_kind_rows_exactly(tmp_path):
    path = tmp_path / 'metrics.csv'
    path.write_text(
        'ResourceKind,statKeys\n'
        'VirtualMachine,cpu|demandmhz,virtualDisk:Aggregate of all instances|commandsAveraged_average\n'
        '\n'
        'HostSystem,sys|shortVersion,,mem|usage_average\n'
        # A kind with no keys on its line is skipped; a repeated key is kept once.
        'Datastore\n'
        'VirtualMachine,cpu|demandmhz,disk|requests\n',
        encoding='utf-8')
    assert load_metric_fields(str(path)) == {
        'VirtualMachine': ['cpu|demandmhz',
                           'virtualDisk:Aggregate of all instances|commandsAveraged_average',
                           'disk|requests'],
        'HostSystem': ['sys|shortVersion', 'mem|usage_average']}


@pytest.mark.parametrize("text", [
    # No header at all.
    'VirtualMachine,cpu|demandmhz\n',
    # A header, but no kind on any line carries a key.
    'ResourceKind,statKeys\n'
    'Datastore\n'
    '\n',
])
def test_a_bad_metrics_file_is_a_one_line_error(tmp_path, text):
    path = tmp_path / 'metrics.csv'
    path.write_text(text, encoding='utf-8')
    with pytest.raises(ValueError) as caught:
        load_metric_fields(str(path))
    assert '\n' not in str(caught.value)


def test_an_http_error_raises_and_leaves_no_files(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj)
        control['failure'] = ('/resources/stats/query', 503, 'Service Unavailable')
        with pytest.raises(Exception):
            fetch_metric_unit(session.client, unit, str(tmp_path))
        assert os.listdir(tmp_path) == []
        session.logout()


def test_the_plan_days_are_utc_days_ending_at_the_rounded_midnight():
    now = 5 * DAY_MS + 123456  # mid-day, deliberately off any boundary
    plan = build_plan(_objects("a", "b", "c"), {"VirtualMachine": ["cpu|usage_average"]},
                      now, days=2)
    assert plan["end"] == 5 * DAY_MS
    assert plan["begin"] == 3 * DAY_MS
    assert [(u["begin"], u["end"]) for u in plan["units"]] == [
        (3 * DAY_MS, 4 * DAY_MS), (4 * DAY_MS, 5 * DAY_MS)]
    assert all(u["end"] - u["begin"] == DAY_MS for u in plan["units"])


def test_unit_ids_name_the_day_kind_and_chunk():
    plan = build_plan(_objects("a"), {"VirtualMachine": ["cpu|usage_average"]},
                      3 * DAY_MS, days=1)
    assert [u["id"] for u in plan["units"]] == ["metrics-1970-01-03-VirtualMachine-001"]
    unit = plan["units"][0]
    assert (unit["kind"], unit["keys"], unit["objects"]) == (
        "VirtualMachine", ["cpu|usage_average"], ["a"])


def test_objects_are_cut_into_chunks_of_the_sample_budget():
    ids = [f"id-{n:05d}" for n in range(2500)]
    plan = build_plan(_objects(*ids), {"VirtualMachine": ["cpu|usage_average", "mem|usage_average"]},
                      DAY_MS, days=1)
    # 200000 // (2 * 288) = 347 objects per chunk; the ids sort, so the cut is stable.
    chunks = plan["kinds"]["VirtualMachine"]["chunks"]
    assert [len(chunk) for chunk in chunks] == [347] * 7 + [71]
    assert chunks[0] == sorted(ids[:347])
    assert [u["id"].rsplit("-", 1)[1] for u in plan["units"]] == [f"{n:03d}" for n in range(1, 9)]


def test_a_chunk_never_exceeds_1000_objects():
    ids = [f"id-{n:05d}" for n in range(3000)]
    plan = build_plan(_objects(*ids), {"VirtualMachine": ["cpu|usage_average"]},
                      DAY_MS, days=1, sample_budget=10 ** 9)
    assert [len(chunk) for chunk in plan["kinds"]["VirtualMachine"]["chunks"]] == [1000, 1000, 1000]


def test_a_kind_without_keys_or_without_objects_gets_no_units():
    plan = build_plan(_objects("vm-1") + _objects("host-1", kind="HostSystem"),
                      {"VirtualMachine": []}, DAY_MS, days=2)
    # The VM has objects but no keys; the host has keys nowhere. Neither plans.
    assert plan["units"] == []
    assert plan["kinds"] == {}


def test_the_same_input_gives_a_byte_identical_plan():
    ids = [f"id-{n:05d}" for n in range(50)]
    fields = {"VirtualMachine": ["cpu|usage_average"]}
    plan = build_plan(_objects(*ids), fields, 4 * DAY_MS, days=2)
    again = build_plan(_objects(*reversed(ids)), dict(fields), 4 * DAY_MS, days=2)
    assert json.dumps(plan, sort_keys=True) == json.dumps(again, sort_keys=True)
    # The plan records the window, the budget, and per kind its keys and chunks.
    assert {key: plan[key] for key in ("begin", "end", "days", "sample_budget")} == {
        "begin": 2 * DAY_MS, "end": 4 * DAY_MS, "days": 2, "sample_budget": 200000}
    assert plan["kinds"]["VirtualMachine"]["keys"] == ["cpu|usage_average"]
