"""Tests for the batch fetch module: the plan, and the fetch of one unit.

A unit is one UTC day for one chunk of objects of one kind: one POST per
unit, one file per finished unit. The desktop runner stays out of this.
"""

from __future__ import annotations

import json

from ops_metric_harvest.oie_batch import build_plan

DAY_MS = 86400000


def _objects(*ids, kind="VirtualMachine"):
    return [{"id": i, "adapter_kind": "VMWARE", "kind": kind} for i in ids]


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
