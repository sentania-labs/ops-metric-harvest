"""Tests for the batch fetch module: the plan, and the fetch of one unit.

A unit is one UTC day for one chunk of objects of one kind: one POST per
unit, one file per finished unit. The desktop runner stays out of this.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
from pathlib import Path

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
        assert sidecar["rows"] == 0 and sidecar["pairs"] == [] and sidecar["sha256"]
        assert _csv_rows(str(tmp_path), unit) == []
        session.logout()


def test_the_sidecar_records_the_answer_size_and_the_request_time(tmp_path):
    """Item 9: the sidecar also carries response_bytes - the size of the
    answer body - and seconds, the time the request took. Neither is part of
    the CSV and neither changes its sha256."""
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj)
        answer = {"values": []}
        control['override'] = (lambda method, path, body: path == '/resources/stats/query', answer)
        sidecar = fetch_metric_unit(session.client, unit, str(tmp_path))
        assert isinstance(sidecar["response_bytes"], int)
        assert sidecar["response_bytes"] == len(json.dumps(answer).encode("utf-8"))
        assert isinstance(sidecar["seconds"], float) and sidecar["seconds"] >= 0.0
        # The CSV hash covers the CSV alone: the two new keys change nothing.
        digest = hashlib.sha256(open(os.path.join(str(tmp_path), unit["id"] + ".csv"),
                                     "rb").read()).hexdigest()
        assert sidecar["sha256"] == digest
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


def test_a_kindless_line_with_keys_is_a_one_line_error_naming_the_line(tmp_path):
    """Finding 7, first part: a line whose first cell is blank but which carries
    keys is a one-line error naming its line number - its first key is never
    promoted into a resource kind."""
    path = tmp_path / 'metrics.csv'
    path.write_text('ResourceKind,statKeys\n'
                    'VirtualMachine,cpu|demandmhz\n'
                    ',cpu|disk,mem|usage_average\n',
                    encoding='utf-8')
    with pytest.raises(ValueError) as caught:
        load_metric_fields(str(path))
    assert '3' in str(caught.value)  # the offending line number
    assert '\n' not in str(caught.value)


def test_run_metric_units_goes_on_after_a_failure_and_stops_at_expiry(tmp_path):
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(5)]}
    seen = []

    class Client:
        def _request(self, method, path, body=None):
            seen.append(path)
            if len(seen) == 2:
                raise ValueError('a bad answer')
            if len(seen) == 4:
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    progress = []
    summary = run_metric_units(Client(), plan, str(tmp_path),
                               progress=lambda number, total: progress.append(number))
    # Unit 2 fails and the run goes on; unit 4 expires and the last is not attempted.
    assert seen == ['/resources/stats/query'] * 4
    assert summary == {"done": 2, "failed": 2, "not_attempted": 1, "samples": 0,
                       "errors": {"u-001": "failed", "u-003": "expired", "u-004": "expired"}}
    assert progress == [1, 2, 3, 4]


def test_run_metric_units_marks_a_403_denied(tmp_path):
    """A unit refused with 403 is recorded "denied", not "failed"."""
    from ops_metric_harvest.client import OpsClientError
    from ops_metric_harvest.oie_batch import run_metric_units
    units = [{"id": "u-000", "objects": ["x"], "keys": ["k"], "begin": 0, "end": DAY_MS}]

    class Client:
        def _request(self, method, path, body=None):
            error = OpsClientError('forbidden')
            error.status = 403  # what the client stamps on any HTTP failure
            raise error

    summary = run_metric_units(Client(), {"units": units}, str(tmp_path))
    assert summary["errors"] == {"u-000": "denied"}
    assert summary["failed"] == 1


def test_run_metric_units_with_no_units_makes_no_requests(tmp_path):
    from ops_metric_harvest.oie_batch import run_metric_units
    summary = run_metric_units(None, {"units": []}, str(tmp_path))
    assert summary == {"done": 0, "failed": 0, "not_attempted": 0, "samples": 0,
                       "errors": {}}


@pytest.mark.parametrize("answer", [
    {"unexpected": []},   # an object with no "values" at all
    {"values": {}},       # "values" present but not a list
    {"values": None},
    [],                   # the whole answer is not an object
])
def test_an_answer_that_is_not_the_values_envelope_fails_the_unit(tmp_path, answer):
    """Finding 1: only {"values": [...]} is a stats answer; anything else - even
    with HTTP 200 - is a failed unit, and no file for it remains."""
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj)
        control['override'] = (lambda method, path, body: path == '/resources/stats/query', answer)
        with pytest.raises(ValueError):
            fetch_metric_unit(session.client, unit, str(tmp_path))
        assert os.listdir(tmp_path) == []
        session.logout()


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


# ---------------------------------------------------------------------------
# The run command, against the clustered estate.
# ---------------------------------------------------------------------------

USER = 'invented-operator'
PASSWORD = 'invented-password'


@pytest.fixture(scope='module')
def clustered():
    with serve_fixture('clustered') as made:
        yield made


def _metrics_file(directory):
    path = os.path.join(str(directory), 'metrics.csv')
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,statKeys\n'
                     'VirtualMachine,cpu|usage_average,cpu|not-a-real-key\n'
                     'HostSystem,sys|uptime\n'
                     'BorgKind,some|key\n')
    return path


def test_run_walks_scope_writes_one_plan_and_fetches_every_unit(clustered, tmp_path, capsys,
                                                                monkeypatch):
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    # The fake answers the 3rd stats call of a session with a throttling 429;
    # that retry story has its own tests. Here every unit must POST exactly once.
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # The estate is module-scoped, so only the calls this run makes are counted.
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '2', '--name', 'harvest'])
    captured = capsys.readouterr()
    # Step 3.8: a key with no data, powered-off VMs and a kind with no objects
    # are all normal - the run still exits 0.
    assert code == 0, captured.out + captured.err
    # Step 3.2: the scope files live in the run folder from the walk onward;
    # OUT keeps the crosswalk, the provenance record and the ZIP itself.
    assert {name for name in os.listdir(out)} >= {'harvest.vm-crosswalk.csv',
                                                   'harvest.provenance.json',
                                                   'harvest.zip'}
    assert not (out / 'relationships.csv').exists() and not (out / 'roots.csv').exists()
    run_dir = out / 'harvest.run'
    assert (run_dir / 'scope' / 'relationships.csv').exists()
    assert (run_dir / 'scope' / 'roots.csv').exists()
    # Step 3.3: the plan, written once, with the server and the tool version.
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    assert plan['server'] == url and plan['days'] == 2 and plan['units']
    # Step 3.4: one stats request per unit, one file pair per unit.
    queries = [call for call in calls[mark:] if call[1] == '/resources/stats/query']
    assert len(queries) == len(plan['units'])
    unit_files = sorted(os.listdir(run_dir / 'units'))
    assert unit_files == sorted([name for unit in plan['units']
                                 for name in (unit['id'] + '.csv', unit['id'] + '.json')])
    # Step 3.6: the last line is the tally; a short run shows no progress lines.
    # Batch part 3, step 2: it gains the discovery tail, and discovery makes
    # exactly one statkeys request per object appearing in a unit.
    # Batch part 3, step 4: the coverage line follows the tally.
    lines = [line for line in captured.out.splitlines() if line.strip()]
    done = sum(1 for name in unit_files if name.endswith('.json'))
    rows = sum(json.load(open(run_dir / 'units' / name))['rows']
               for name in unit_files if name.endswith('.json'))
    planned = []
    for unit in plan['units']:
        for object_id in unit['objects']:
            if object_id not in planned:
                planned.append(object_id)
    assert lines[-3] == (f'units: {done} done, 0 failed, 0 not attempted; samples: {rows}'
                         f'; discovery: {len(planned)} ok, 0 failed')
    assert len(_statkeys_calls(calls[mark:])) == len(planned)
    # Step 4: coverage.csv holds exactly one row per planned (object, key) pair,
    # and the last line counts its outcomes.
    import csv as _csv
    with open(run_dir / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(_csv.DictReader(handle))
    seen_pairs = set()
    for unit in plan['units']:
        for object_id in unit['objects']:
            for key in unit['keys']:
                seen_pairs.add((object_id, key))
    assert len(coverage) == len(seen_pairs)  # one row per pair, days not repeated
    outcomes = {}
    for row in coverage:
        outcomes[row['outcome']] = outcomes.get(row['outcome'], 0) + 1
    assert lines[-2] == (f"coverage: {outcomes.get('returned', 0)} returned, "
                         f"{outcomes.get('empty', 0)} empty, "
                         f"{outcomes.get('unsupported', 0)} unsupported, "
                         f"{outcomes.get('failed', 0)} failed, "
                         f"{outcomes.get('denied', 0)} denied")
    # The last line is the package: the ZIP path and its status.
    assert lines[-1] == f'packaged: {out / "harvest.zip"} (COMPLETE)'
    assert len(lines) == 3  # under ten units: tally, coverage and package lines
    # Step 3.7: neither the password nor the session token in any file under out.
    from ops_metric_harvest.oie_fixtures import FIXTURE_TOKEN
    for root, _dirs, files in os.walk(out):
        for name in files:
            text = open(os.path.join(root, name), encoding='utf-8', errors='replace').read()
            assert PASSWORD not in text and FIXTURE_TOKEN not in text


def test_run_refuses_before_signing_in_when_an_output_already_exists(clustered, tmp_path,
                                                                     monkeypatch, capsys):
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    for name in ('harvest.zip', 'harvest-PARTIAL.zip', 'harvest-CANCELLED.zip'):
        out = tmp_path / name.split('.')[0]
        out.mkdir()
        (out / name).write_text('x', encoding='utf-8')
        before = len(calls)
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A'])
        captured = capsys.readouterr()
        assert code == 1
        assert captured.out == ''
        assert captured.err.count('\n') == 1 and captured.err.strip()
        assert len(calls) == before, name  # refused before any request went out
    out = tmp_path / 'rerun'
    out.mkdir()
    (out / 'harvest.run').mkdir()
    before = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A'])
    assert code == 1
    assert len(calls) == before


def test_run_refuses_a_bad_metrics_file_before_signing_in(clustered, tmp_path, capsys,
                                                          monkeypatch):
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    before = len(calls)
    bad = tmp_path / 'bad.csv'
    bad.write_text('wrong,header\nVirtualMachine,cpu|usage_average\n', encoding='utf-8')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'never'), '--metrics',
                     str(bad), '--cluster', 'vc-harbor-01/Quay-A'])
    assert code == 1
    assert not (tmp_path / 'never').exists()
    assert len(calls) == before


def test_a_failed_unit_stops_nothing_but_expiry_stops_the_run(clustered, tmp_path, capsys,
                                                              monkeypatch):
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    # A failed unit: the run goes on and exits 1 because not every unit is done.
    # 403 is never retried, so every unit gets exactly one request.
    control['failure'] = (lambda method, path, body: path == '/resources/stats/query',
                          403, 'Forbidden')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    control['failure'] = None
    assert code == 1
    with open(out / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    queries = [call for call in calls[mark:] if call[1] == '/resources/stats/query']
    assert len(queries) == len(plan['units'])  # every unit got its turn despite failures
    assert 'failed' in captured.out.splitlines()[-2]
    assert not list((out / 'harvest.run' / 'units').iterdir())
    # Step 4: every planned pair is denied, the coverage line says so, and the
    # run exits 1 even though the scope was complete.
    import csv as _csv
    with open(out / 'harvest.run' / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(_csv.DictReader(handle))
    assert coverage and all(row['outcome'] == 'denied' for row in coverage)
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines[-2] == (f'coverage: 0 returned, 0 empty, 0 unsupported, '
                         f'0 failed, {len(coverage)} denied')
    # Every pair denied makes the package PARTIAL.
    assert lines[-1] == f'packaged: {out / "harvest-PARTIAL.zip"} (PARTIAL)'
    assert (out / 'harvest-PARTIAL.zip').exists()


def test_a_second_run_loses_its_place_before_it_touches_any_scope_file(clustered, tmp_path,
                                                                       capsys, monkeypatch):
    """Finding 2: the run folder DIR/STEM.run is reserved - created, must not
    already exist - before any scope file in DIR is written or deleted, so a
    concurrent second run dies at the door instead of overwriting the first."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    watched = []
    real_clear = cli._clear_stale_scope_files

    def watch(directory, *args, **kwargs):
        # At the moment the old scope files go, the run folder must already be
        # reserved: nothing in DIR is touched before that.
        watched.append((Path(out) / 'harvest.run').is_dir())
        real_clear(directory, *args, **kwargs)

    monkeypatch.setattr(cli, '_clear_stale_scope_files', watch)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    assert code == 0
    assert watched == [True]  # the reservation came before the deletion


def test_an_existing_run_folder_leaves_every_scope_file_untouched(clustered, tmp_path,
                                                                  capsys, monkeypatch):
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    out = tmp_path / 'harvest'
    out.mkdir()
    (out / 'harvest.run').mkdir()
    keeper = out / 'relationships.csv'
    keeper.write_text('keep me\n', encoding='utf-8')
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)  # the estate is module-scoped: only new calls count
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A'])
    assert code == 1
    assert keeper.read_text(encoding='utf-8') == 'keep me\n'
    assert len(calls) == mark  # refused before any request went out


def test_reflected_credentials_are_redacted_before_any_file_is_written(clustered, tmp_path,
                                                                       capsys, monkeypatch):
    """Finding 3: the fake's GET /versions/current reflects the password and
    the issued token inside releaseName; before provenance.json or plan.json
    is written, every occurrence of either inside any string value becomes
    [REDACTED], and neither reaches any file under the output folder."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    # The fake issues a NEW token per sign-in, so the reflected answer
    # carries the token this very run holds - read when the request is
    # served, after the run has signed in.
    control['tokens'] = []
    control['override'] = (lambda method, path, body: path == '/versions/current',
                           lambda body: {"releaseName":
                                         f"9.9.9 {PASSWORD} {control['tokens'][-1]}",
                                         "buildNumber": "12345"})
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    control['override'] = None
    held = control['tokens'][-1]
    control['tokens'] = None
    assert code == 0, captured.out + captured.err
    provenance = json.loads((out / 'harvest.provenance.json').read_text(encoding='utf-8'))
    assert '[REDACTED]' in provenance['operations']['release']
    for root, _dirs, files in os.walk(out):
        for name in files:
            text = open(os.path.join(root, name), encoding='utf-8', errors='replace').read()
            assert PASSWORD not in text, name
            assert held not in text, name


@pytest.mark.parametrize("days", ["0", "-1", "367"])
def test_days_outside_1_to_366_is_a_one_line_error_before_sign_in(days, clustered, tmp_path,
                                                                  capsys, monkeypatch):
    """Finding 8: --days must be 1 to 366; anything else is a one-line error
    before sign-in, and no output folder is created."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # Should the check ever be missing, a 403 on every stats query keeps the
    # wrongly-started run's units failing fast instead of fetching a year.
    control['failure'] = (lambda method, path, body: path == '/resources/stats/query',
                          403, 'Forbidden')
    mark = len(calls)
    out = tmp_path / f'harvest-{days}'
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', days])
    captured = capsys.readouterr()
    control['failure'] = None
    assert code == 1
    assert captured.err.strip() and '\n' not in captured.err.strip()
    assert len(calls) == mark  # refused before sign-in
    assert not out.exists()


def test_an_early_failure_writes_failed_provenance_exactly_as_scope_does(clustered, tmp_path,
                                                                         capsys, monkeypatch):
    """Finding 9: when the scope walk fails early in `run`, provenance.json is
    written with scope_status FAILED - on a failed inventory request and on a
    failed sign-in, just as `scope` does."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # A 403 on the inventory request: the run fails early, the record says FAILED.
    control['failure'] = (lambda method, path, body: method == 'GET'
                          and path.startswith('/resources'), 403, 'Forbidden')
    out = tmp_path / 'harvest'
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    control['failure'] = None
    assert code == 1
    provenance = json.loads((out / 'harvest.provenance.json').read_text(encoding='utf-8'))
    assert provenance['scope_status'] == 'FAILED'
    assert provenance['scope_details'] and all(line for line in provenance['scope_details'])
    # Finding 4: the FAILED record carries the run's sign-in count - here,
    # the one sign-in the run made before the inventory request failed.
    assert provenance['sign_ins'] == 1
    # And a failed sign-in records FAILED too, as in `scope`, with no
    # sign-in counted.
    control['failure'] = ('/auth/token/acquire', 401, 'Unauthorized')
    out2 = tmp_path / 'signin'
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out2), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    control['failure'] = None
    assert code == 1
    provenance = json.loads((out2 / 'harvest.provenance.json').read_text(encoding='utf-8'))
    assert provenance['scope_status'] == 'FAILED'
    assert provenance['scope_details'] == ['sign-in failed']
    assert provenance['sign_ins'] == 0


# ---------------------------------------------------------------------------
# Rules the review confirmed but no test proved (fix round, item 7).
# ---------------------------------------------------------------------------

VM_A = "00000000-0000-4000-8000-0000000000aa"
VM_B = "00000000-0000-4000-8000-0000000000bb"


def test_a_sample_at_the_unit_edges_lands_in_its_own_day(tmp_path):
    """7a: a sample stamped exactly at the unit's begin is kept; one stamped
    exactly at its end belongs to the next day and is dropped."""
    from ops_metric_harvest.oie_csv import format_timestamp
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj)
        begin, end = unit["begin"], unit["end"]
        control['override'] = (
            lambda method, path, body: path == '/resources/stats/query',
            {"values": [{"resourceId": obj["identifier"], "stat-list": {"stat": [
                {"statKey": {"key": "cpu|usage_average"},
                 "timestamps": [begin, end, end - 1], "data": [1.0, 2.0, 3.0],
                 "rollUpType": "AVG", "intervalUnit": {"intervalType": "MINUTES",
                                                       "quantifier": 5}}]}}]})
        fetch_metric_unit(session.client, unit, str(tmp_path))
        rows = _csv_rows(str(tmp_path), unit)
        assert [r["timestamp"] for r in rows] == [format_timestamp(begin),
                                                  format_timestamp(end - 1)]
        session.logout()


def test_the_csv_is_renamed_before_the_json(tmp_path, monkeypatch):
    """7b: the CSV lands first and the JSON sidecar last, so the JSON is the
    done marker; the order of the renames is the proof."""
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        unit = _day_unit(session, obj)
        order = []
        real_replace = os.replace

        def spy(src, dst, *args, **kwargs):
            order.append(dst)
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, 'replace', spy)
        fetch_metric_unit(session.client, unit, str(tmp_path))
        monkeypatch.undo()
        assert order == [str(tmp_path / (unit["id"] + ".csv")),
                         str(tmp_path / (unit["id"] + ".json"))]
        session.logout()


def test_units_are_requested_in_plan_order(tmp_path):
    """7c: the units go out one at a time in plan order; each request body
    names exactly its own unit's objects, keys and window."""
    from ops_metric_harvest.oie_batch import run_metric_units
    units = [{"id": f"u-{n}", "objects": [f"obj-{n}"], "keys": [f"k{n}|x"],
              "begin": n * DAY_MS, "end": (n + 1) * DAY_MS} for n in range(3)]
    bodies = []

    class Client:
        def _request(self, method, path, body=None):
            bodies.append(dict(body))
            return {"values": []}

    summary = run_metric_units(Client(), {"units": units}, str(tmp_path))
    assert summary == {"done": 3, "failed": 0, "not_attempted": 0, "samples": 0,
                       "errors": {}}
    assert len(bodies) == 3
    for unit, body in zip(units, bodies):
        assert body["resourceId"] == unit["objects"]
        assert body["statKey"] == unit["keys"]
        assert (body["begin"], body["end"]) == (unit["begin"], unit["end"])


def test_rows_are_sorted_by_object_key_and_time_whatever_the_answer_order(tmp_path):
    """7d: the answer arrives scrambled - another object first, keys and
    timestamps reversed - and the unit file still sorts by (object, key,
    timestamp)."""
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        unit = {"id": "metrics-sort", "begin": EPOCH_MS, "end": EPOCH_MS + DAY_MS,
                "kind": "VirtualMachine", "keys": ["cpu|usage_average", "mem|usage_average"],
                "objects": [VM_B, VM_A]}
        def stat(key, stamps, vals):
            return {"statKey": {"key": key}, "timestamps": stamps, "data": vals,
                    "rollUpType": "AVG", "intervalUnit": {"intervalType": "MINUTES",
                                                          "quantifier": 5}}
        t0, t1, t2 = EPOCH_MS, EPOCH_MS + 300000, EPOCH_MS + 600000
        control['override'] = (
            lambda method, path, body: path == '/resources/stats/query',
            {"values": [
                {"resourceId": VM_B, "stat-list": {"stat": [
                    stat("mem|usage_average", [t1], [2.0]),
                    stat("cpu|usage_average", [t1, t0], [4.0, 3.0])]}},
                {"resourceId": VM_A, "stat-list": {"stat": [
                    stat("cpu|usage_average", [t2], [1.0])]}},
            ]})
        fetch_metric_unit(session.client, unit, str(tmp_path))
        rows = _csv_rows(str(tmp_path), unit)
        keys = [(r["object_id"], r["stat_key"], r["timestamp"]) for r in rows]
        assert keys == sorted(keys)
        assert keys == [(VM_A, "cpu|usage_average", rows[0]["timestamp"]),
                        (VM_B, "cpu|usage_average", rows[1]["timestamp"]),
                        (VM_B, "cpu|usage_average", rows[2]["timestamp"]),
                        (VM_B, "mem|usage_average", rows[3]["timestamp"])]
        session.logout()


def test_a_partial_scope_exits_one_even_when_every_unit_is_done(clustered, tmp_path, capsys,
                                                                monkeypatch):
    """7e: a failed cluster query makes the scope PARTIAL; the units all finish
    anyway, and the run still exits 1."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    control['failure'] = (lambda method, path, body: path == '/resources/bulk/relationships',
                          403, 'Forbidden')
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    control['failure'] = None
    assert code == 1
    provenance = json.loads((out / 'harvest.provenance.json').read_text(encoding='utf-8'))
    assert provenance['scope_status'] == 'PARTIAL'
    with open(out / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    sidecars = [name for name in os.listdir(out / 'harvest.run' / 'units')
                if name.endswith('.json')]
    assert len(sidecars) == len(plan['units'])  # every unit is done
    assert '0 failed, 0 not attempted' in captured.out.splitlines()[-3]


def test_a_budget_below_one_objects_samples_still_cuts_chunks_of_one():
    """7f: with a budget too small for one object's samples, the chunk size is
    still 1, never 0."""
    plan = build_plan(_objects("a", "b", "c"), {"VirtualMachine": ["cpu|usage_average"]},
                      DAY_MS, days=1, sample_budget=1)
    assert plan["kinds"]["VirtualMachine"]["chunks"] == [["a"], ["b"], ["c"]]


def test_the_stray_end_sample_belongs_to_no_unit_and_the_next_day_starts_at_its_own_bucket(
        tmp_path):
    """Item 8: for a midnight-to-midnight window the real server sometimes
    answers ONE extra sample stamped end + 59999 ms, off the 5-minute grid.
    With the fake's option on, the stray sample lands in no unit file, and the
    next day's unit still starts at its own first bucket."""
    from ops_metric_harvest.oie_csv import format_timestamp
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        plan = build_plan([{"id": obj["identifier"], "adapter_kind": "VMWARE",
                            "kind": "VirtualMachine"}],
                          {"VirtualMachine": ["cpu|usage_average"]}, EPOCH_MS, days=2)
        first, second = plan["units"]
        fixture.extra_end_sample = True
        fetch_metric_unit(session.client, first, str(tmp_path))
        fetch_metric_unit(session.client, second, str(tmp_path))
        rows_a = _csv_rows(str(tmp_path), first)
        rows_b = _csv_rows(str(tmp_path), second)
        # Each day keeps exactly its own 288 five-minute samples.
        assert len(rows_a) == 288 and len(rows_b) == 288
        stray = format_timestamp(first["end"] + 59999)
        written = {r["timestamp"] for r in rows_a} | {r["timestamp"] for r in rows_b}
        assert stray not in written
        # The next day's unit starts at its own first bucket - the fake stamps
        # five-minute buckets at bucket end minus 1 ms - not at the stray.
        assert rows_b[0]["timestamp"] == format_timestamp(second["begin"] + 299999)
        session.logout()


# ---------------------------------------------------------------------------
# Batch part 3: key discovery and coverage rows.
# ---------------------------------------------------------------------------


def _statkeys_calls(calls):
    return [call for call in calls if call[1].endswith('/statkeys')]


def test_discover_stat_keys_requests_once_then_reads_the_saved_file(tmp_path):
    """Step 1: one GET per object, saved atomically to statkeys/<id>.json; a
    second discovery reads the file and makes no request."""
    from ops_metric_harvest.oie_batch import discover_stat_keys
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        mark = len(calls)
        keys = discover_stat_keys(session.client, obj["identifier"], str(tmp_path))
        assert isinstance(keys, list) and "cpu|usage_average" in keys
        assert len(_statkeys_calls(calls[mark:])) == 1
        saved = tmp_path / 'statkeys' / (obj["identifier"] + '.json')
        assert json.loads(saved.read_text(encoding='utf-8')) == keys
        # No .tmp remains: the save was tmp-then-rename.
        assert sorted(os.listdir(tmp_path / 'statkeys')) == [saved.name]
        mark = len(calls)
        again = discover_stat_keys(session.client, obj["identifier"], str(tmp_path))
        assert again == keys
        assert _statkeys_calls(calls[mark:]) == []  # read from the file, no request
        session.logout()


def test_discover_failures_return_none_and_leave_no_file(tmp_path):
    """Step 1.3: a malformed answer or any HTTP error is None with no file -
    never a raise, except a session expiry, which is raised."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import discover_stat_keys
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        # A malformed answer: the wrapper holds no list.
        control['override'] = (lambda method, path, body: path.endswith('/statkeys'),
                               {"stat-key": "not-a-list"})
        assert discover_stat_keys(session.client, obj["identifier"], str(tmp_path)) is None
        assert not (tmp_path / 'statkeys').exists() or list((tmp_path / 'statkeys').iterdir()) == []
        control['override'] = None
        # An HTTP error: 403 is never retried.
        control['failure'] = (lambda method, path, body: path.endswith('/statkeys'),
                              403, 'Forbidden')
        assert discover_stat_keys(session.client, obj["identifier"], str(tmp_path)) is None
        assert not (tmp_path / 'statkeys').exists() or list((tmp_path / 'statkeys').iterdir()) == []
        # A session expiry is raised, not swallowed.
        control['failure'] = (lambda method, path, body: path.endswith('/statkeys'),
                              401, 'Unauthorized')
        with pytest.raises(SessionExpiredError):
            discover_stat_keys(session.client, obj["identifier"], str(tmp_path))
        session.logout()


# ---------------------------------------------------------------------------
# Step 3: build_coverage, a pure function over the plan and the files.
# ---------------------------------------------------------------------------

VM_A = "11111111-1111-4111-8111-111111111111"
VM_B = "22222222-2222-4222-8222-222222222222"


def _plan_for(obj_ids, keys, days=1):
    return build_plan([{"id": i, "adapter_kind": "VMWARE", "kind": "VirtualMachine"}
                       for i in obj_ids],
                      {"VirtualMachine": list(keys)}, EPOCH_MS, days=days)


def _write_sidecar(units_dir, unit, pairs):
    with open(os.path.join(units_dir, unit["id"] + ".json"), "w", encoding="utf-8") as handle:
        json.dump({"rows": sum(pair["rows"] for pair in pairs), "sha256": "0" * 64,
                   "pairs": pairs, "response_bytes": 1, "seconds": 0.0}, handle)


def _pair(obj_id, key, stamps):
    """A sidecar pair entry: stamps are absolute epoch milliseconds."""
    stamps = sorted(stamps)
    histogram = {}
    for index in range(len(stamps) - 1):
        gap = str((stamps[index + 1] - stamps[index]) // 1000)
        histogram[gap] = histogram.get(gap, 0) + 1
    return {"object_id": obj_id, "key": key, "rows": len(stamps),
            "first_timestamp": stamps[0], "last_timestamp": stamps[-1],
            "conflicts": 0, "gap_histogram": histogram}


def _write_statkeys(statkeys_dir, obj_id, keys):
    directory = os.path.join(statkeys_dir, "statkeys")
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, obj_id + ".json"), "w", encoding="utf-8") as handle:
        json.dump(keys, handle)


def _assert_contract_rows(rows):
    """Step 3.6: every row passes format_row, with the constants of step 3.2."""
    from ops_metric_harvest.oie_csv import format_row
    for row in rows:
        cells = format_row("coverage.csv", row)
        assert len(cells) == 14
        assert row["pass"] == 1 and row["field_type"] == "metric"
        assert row["requested_rollup"] == "AVG" and row["requested_interval_seconds"] == 300


def test_build_coverage_one_row_per_plan_pair(tmp_path):
    """T1: a powered-off object and a listed-but-sampleless key are "empty"; a
    misspelled key is "unsupported" on every object; nothing is missing."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / "units", tmp_path / "run"
    units_dir.mkdir()
    plan = _plan_for([VM_A, VM_B], ["cpu|usage_average", "cpu|misspelled"])
    # A is powered off: it lists its keys but returns nothing. B returns samples.
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    _write_statkeys(str(statkeys_dir), VM_B, ["cpu|usage_average"])
    unit = plan["units"][0]
    _write_sidecar(str(units_dir), unit, [_pair(VM_B, "cpu|usage_average",
                                                [unit["begin"] + 299999,
                                                 unit["begin"] + 599999])])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    # One row per (object, key) pair in the plan, in plan order.
    assert [(row["object_id"], row["field_key"], row["outcome"]) for row in rows] == [
        (VM_A, "cpu|usage_average", "empty"),
        (VM_A, "cpu|misspelled", "unsupported"),
        (VM_B, "cpu|usage_average", "returned"),
        (VM_B, "cpu|misspelled", "unsupported"),
    ]
    returned = rows[2]
    assert returned["samples"] == 2 and returned["first_timestamp"] == unit["begin"] + 299999
    assert returned["last_timestamp"] == unit["begin"] + 599999 and returned["conflicts"] == 0
    assert returned["actual_interval_seconds"] == 300
    assert "samples" not in rows[0] or rows[0].get("samples") is None
    _assert_contract_rows(rows)


def test_build_coverage_hole_across_midnight_is_one_gap(tmp_path):
    """T2: the last sample of day 1 at 22:59:59.999 and the first of day 2 at
    01:04:59.999 leave one 7500-second hole, not a per-day one."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / "units", tmp_path / "run"
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"], days=2)
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    day1, day2 = plan["units"]
    # 300-second cadence within each day; day 1 ends at 22:59:59.999, day 2
    # begins its samples at 01:04:59.999.
    day1_stamps = [day1["begin"] + k * 300000 + 299999 for k in range(1, 276)]
    day2_stamps = [day2["begin"] + k * 300000 + 3899999 for k in range(0, 10)]
    assert day1_stamps[-1] - day1["begin"] == 82799999  # 22:59:59.999
    _write_sidecar(str(units_dir), day1, [_pair(VM_A, "cpu|usage_average", day1_stamps)])
    _write_sidecar(str(units_dir), day2, [_pair(VM_A, "cpu|usage_average", day2_stamps)])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    row = rows[0]
    assert row["outcome"] == "returned"
    assert row["samples"] == len(day1_stamps) + len(day2_stamps)
    assert row["actual_interval_seconds"] == 300
    assert row["largest_gap_seconds"] == 7500
    _assert_contract_rows(rows)


def test_build_coverage_denied_beats_samples_in_other_units(tmp_path):
    """T3: a unit that failed with 403 gives "denied" for every pair in it,
    even pairs that have samples in other days."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / "units", tmp_path / "run"
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average", "mem|usage"], days=2)
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average", "mem|usage"])
    day1, day2 = plan["units"]
    # Day 1 was refused; only day 2 came back, and only with cpu samples.
    _write_sidecar(str(units_dir), day2, [_pair(VM_A, "cpu|usage_average",
                                                [day2["begin"] + 299999])])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {day1["id"]: "denied"})
    assert [row["outcome"] for row in rows] == ["denied", "denied"]
    assert all(row["object_id"] == VM_A for row in rows)
    _assert_contract_rows(rows)


def test_build_coverage_failed_and_not_attempted_units(tmp_path):
    """A failed unit is "failed"; a unit with no sidecar and no entry is
    "failed" with detail "not attempted"."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / "units", tmp_path / "run"
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"], days=2)
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    day1, day2 = plan["units"]
    # Day 1 came back with no samples; day 2 never got its turn. One pair, one row.
    _write_sidecar(str(units_dir), day1, [])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    assert [row["outcome"] for row in rows] == ["failed"]
    assert [row["detail"] for row in rows] == ["not attempted"]
    _assert_contract_rows(rows)
    # A unit that failed with anything but 403 is "failed" too, detail "unit
    # failed", even where the other day returned samples.
    os.remove(os.path.join(str(units_dir), day1["id"] + ".json"))
    _write_sidecar(str(units_dir), day2,
                   [_pair(VM_A, "cpu|usage_average", [day2["begin"] + 299999])])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {day1["id"]: "failed"})
    assert [row["outcome"] for row in rows] == ["failed"]
    assert [row["detail"] for row in rows] == ["unit failed"]
    _assert_contract_rows(rows)


def test_build_coverage_no_samples_no_statkeys_file_is_failed(tmp_path):
    """T4: a pair with zero samples and no statkeys file is "failed", never
    "empty"."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / "units", tmp_path / "run"
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"])
    # A unit that fetched fine but came back empty, and no statkeys file for the
    # object: the pair is failed, not empty.
    _write_sidecar(str(units_dir), plan["units"][0], [])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["detail"] == "key discovery failed"
    _assert_contract_rows(rows)


def test_build_coverage_cadence_tie_goes_to_the_smaller_spacing(tmp_path):
    """A tie in the spacing histogram goes to the smaller spacing, as oie_run.py
    does near line 348."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / "units", tmp_path / "run"
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"])
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    unit = plan["units"][0]
    base = unit["begin"] + 299999
    _write_sidecar(str(units_dir), unit,
                   [_pair(VM_A, "cpu|usage_average",
                          [base, base + 300000, base + 900000, base + 1200000, base + 1800000])])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    # Gaps 300, 600, 300, 600: a tie, and 300 wins.
    assert rows[0]["actual_interval_seconds"] == 300
    assert rows[0]["largest_gap_seconds"] == 600
    _assert_contract_rows(rows)


# ---------------------------------------------------------------------------
# Coverage fixes, round 2: a pair belongs only to its own units.
# ---------------------------------------------------------------------------


def test_coverage_host_denial_leaves_vm_pairs_returned(tmp_path):
    """Fix 1(a): one host key and one VM key, a 403 on the host stats request
    only: the host pairs are denied, the VM pairs are returned."""
    from ops_metric_harvest.oie_batch import build_coverage, run_metric_units
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        inv = Inventory(session.client)
        vm = next(o for o in inv.search('web-01')
                  if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
        host = next(o for o in inv.search('esx-harbor', kind='HostSystem'))
        # A 403 on the host's stats request only; 403 is never retried.
        control['failure'] = (lambda method, path, body: (
            path == '/resources/stats/query'
            and host['identifier'] in (body or {}).get('resourceId', [])),
            403, 'Forbidden')
        plan = build_plan(
            [{"id": host['identifier'], "adapter_kind": host['resourceKey']['adapterKindKey'],
              "kind": "HostSystem"},
             {"id": vm['identifier'], "adapter_kind": vm['resourceKey']['adapterKindKey'],
              "kind": "VirtualMachine"}],
            {"HostSystem": ["sys|uptime"], "VirtualMachine": ["cpu|usage_average"]},
            EPOCH_MS, days=1)
        units_dir = str(tmp_path / 'units')
        os.makedirs(units_dir)
        summary = run_metric_units(session.client, plan, units_dir)
        assert summary["errors"], "the host unit must have failed"
        rows = build_coverage(plan, units_dir, str(tmp_path / 'run'), summary["errors"])
        control['failure'] = None
        session.logout()
    outcomes = {(row["field_key"], row["outcome"]) for row in rows}
    assert ("sys|uptime", "denied") in outcomes
    assert ("cpu|usage_average", "returned") in outcomes
    assert not any(outcome in ("denied", "failed") for _key, outcome in outcomes
                   if _key == "cpu|usage_average")
    _assert_contract_rows(rows)


def test_coverage_two_chunks_keep_their_own_midnight_gap(tmp_path):
    """Fix 1(b): two VM chunks and two days; an unrelated chunk sits between
    each pair's own units in plan order. The 7500-second midnight hole is
    measured for every pair, and only from the pair's own units."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    # One object per chunk: the budget fits a single object's day.
    plan = build_plan(_objects(VM_A, VM_B), {"VirtualMachine": ["cpu|usage_average"]},
                      EPOCH_MS, days=2, sample_budget=288)
    assert len(plan['units']) == 4
    for object_id in (VM_A, VM_B):
        _write_statkeys(str(statkeys_dir), object_id, ["cpu|usage_average"])
    day1, day2 = plan['units'][0], plan['units'][2]
    day1_stamps = [day1['begin'] + k * 300000 + 299999 for k in range(1, 276)]
    day2_stamps = [day2['begin'] + k * 300000 + 3899999 for k in range(0, 10)]
    for number, unit in enumerate(plan['units']):
        obj = VM_A if number % 2 == 0 else VM_B
        stamps = day1_stamps if number < 2 else day2_stamps
        _write_sidecar(str(units_dir), unit, [_pair(obj, "cpu|usage_average", stamps)])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    assert len(rows) == 2
    for row in rows:
        assert row["outcome"] == "returned"
        assert row["largest_gap_seconds"] == 7500
        assert row["actual_interval_seconds"] == 300
    _assert_contract_rows(rows)


def test_coverage_a_failed_chunk_leaves_the_other_chunks_pairs(tmp_path):
    """Fix 1(c): a 404 on one chunk does not change the pairs in another
    chunk: those stay returned, whatever the failed chunk's state."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    plan = build_plan(_objects(VM_A, VM_B), {"VirtualMachine": ["cpu|usage_average"]},
                      EPOCH_MS, days=1, sample_budget=288)
    assert [unit['objects'] for unit in plan['units']] == [[VM_A], [VM_B]]
    for object_id in (VM_A, VM_B):
        _write_statkeys(str(statkeys_dir), object_id, ["cpu|usage_average"])
    unit = plan['units'][0]
    _write_sidecar(str(units_dir), unit,
                   [_pair(VM_A, "cpu|usage_average", [unit['begin'] + 299999])])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir),
                          {plan['units'][1]['id']: 'failed'})
    assert [(row["object_id"], row["outcome"]) for row in rows] == [
        (VM_A, "returned"), (VM_B, "failed")]
    assert rows[0]["samples"] == 1
    _assert_contract_rows(rows)


def test_coverage_bridge_crosses_an_empty_day(tmp_path):
    """Fix 2: the bridge goes between each unit that has samples for the pair
    and the NEXT unit in time that has samples for it, even when empty days
    lie between them: one sample at 00:04:59.999 on days 1 and 3, day 2
    empty, leaves actual interval and largest gap both 172800 seconds."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"], days=3)
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    day1, day2, day3 = plan["units"]
    _write_sidecar(str(units_dir), day1,
                   [_pair(VM_A, "cpu|usage_average", [day1["begin"] + 299999])])
    _write_sidecar(str(units_dir), day2, [])  # fetched fine, nothing in it
    _write_sidecar(str(units_dir), day3,
                   [_pair(VM_A, "cpu|usage_average", [day3["begin"] + 299999])])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    row = rows[0]
    assert row["outcome"] == "returned" and row["samples"] == 2
    assert row["actual_interval_seconds"] == 172800
    assert row["largest_gap_seconds"] == 172800
    _assert_contract_rows(rows)


def test_discover_stat_keys_redacts_reflected_credentials(tmp_path):
    """Fix 3: keys the server reflects the password or token inside are written
    to the cache through the same redaction as provenance and plan."""
    from ops_metric_harvest.oie_batch import discover_stat_keys
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        control['override'] = (lambda method, path, body: path.endswith('/statkeys'),
                               {"stat-key": [{"key": "cpu|usage_average invented-password "
                                                         "oie-fixture-token-1"}]})
        keys = discover_stat_keys(session.client, obj["identifier"], str(tmp_path),
                                  secrets=['invented-password', 'oie-fixture-token-1'])
        control['override'] = None
        session.logout()
    assert keys == ["cpu|usage_average [REDACTED] [REDACTED]"]
    saved = json.loads((tmp_path / 'statkeys' / (obj["identifier"] + '.json')).read_text())
    text = json.dumps(saved)
    assert 'invented-password' not in text and 'oie-fixture-token-1' not in text


def test_run_never_writes_reflected_credentials_into_the_statkeys_cache(clustered, tmp_path,
                                                                       capsys, monkeypatch):
    """Fix 3, end to end: a successful statkeys reply whose key strings carry
    the login password and the issued token reaches no file under the output."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    # The fake issues a NEW token per sign-in, so the tainted answer carries
    # the token this very run holds - read when the request is served.
    control['tokens'] = []
    control['override'] = (lambda method, path, body: path.endswith('/statkeys'),
                           lambda body: {"stat-key": [
                               {"key": f"cpu|usage_average {PASSWORD} {control['tokens'][-1]}"}]})
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    control['override'] = None
    held = control['tokens'][-1]
    control['tokens'] = None
    assert code == 0, captured.out + captured.err
    cache = out / 'harvest.run' / 'statkeys'
    assert list(cache.iterdir())  # the cache exists and was scanned
    for path in cache.iterdir():
        text = path.read_text(encoding='utf-8')
        assert PASSWORD not in text and held not in text, path.name


def test_a_rejected_stat_key_fails_before_sign_in(clustered, tmp_path, capsys, monkeypatch):
    """Fix 4: every key in the --metrics file is checked with
    format_row('coverage.csv', ...) before sign-in. A rejected key - a formula
    character leading it - is a one-line error, exit 1, nothing fetched, no
    folder created."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    path = os.path.join(str(tmp_path), 'metrics.csv')
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,statKeys\nVirtualMachine,=invented-formula\n')
    mark = len(calls)
    out = tmp_path / 'harvest'
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics', path,
                     '--cluster', 'vc-harbor-01/Quay-A', '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() and '\n' not in captured.err.strip()
    assert len(calls) == mark  # refused before any request went out
    assert not out.exists()  # no folder created


def test_discover_stat_keys_replaces_a_malformed_cache(tmp_path):
    """Fix 5: a cache that is not a JSON list of strings is ignored and
    deleted, and discovery asks the server again. An empty list [] is valid."""
    from ops_metric_harvest.oie_batch import discover_stat_keys
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = _vm_object(session)
        directory = str(tmp_path)
        cache = tmp_path / 'statkeys' / (obj["identifier"] + '.json')
        cache.parent.mkdir(parents=True)
        # Not a list of strings: ignored, deleted, and the server is asked again.
        cache.write_text('[{"key": "cpu|usage_average"}]', encoding='utf-8')
        mark = len(calls)
        keys = discover_stat_keys(session.client, obj["identifier"], directory)
        assert keys and "cpu|usage_average" in keys
        assert len(_statkeys_calls(calls[mark:])) == 1
        assert json.loads(cache.read_text(encoding='utf-8')) == keys
        # An object map is not a list either: same treatment.
        cache.write_text('{"stat-key": []}', encoding='utf-8')
        mark = len(calls)
        keys = discover_stat_keys(session.client, obj["identifier"], directory)
        assert keys and "cpu|usage_average" in keys
        assert len(_statkeys_calls(calls[mark:])) == 1
        # An empty list is valid: read, no request.
        cache.write_text('[]', encoding='utf-8')
        mark = len(calls)
        assert discover_stat_keys(session.client, obj["identifier"], directory) == []
        assert _statkeys_calls(calls[mark:]) == []
        session.logout()


def test_coverage_agrees_with_discovery_about_a_malformed_cache(tmp_path):
    """Fix 5: build_coverage reads the cache through the same reader: a
    malformed cache is a failed key discovery, never an unsupported key; an
    empty list means the object has no keys, so any key is unsupported."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir = tmp_path / 'units'
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"])
    _write_sidecar(str(units_dir), plan["units"][0], [])
    cache = tmp_path / 'run' / 'statkeys' / (VM_A + '.json')
    cache.parent.mkdir(parents=True)
    cache.write_text('[{"key": "cpu|usage_average"}]', encoding='utf-8')
    row = build_coverage(plan, str(units_dir), str(tmp_path / 'run'), {})[0]
    assert (row["outcome"], row["detail"]) == ("failed", "key discovery failed")
    cache.write_text('[]', encoding='utf-8')
    row = build_coverage(plan, str(units_dir), str(tmp_path / 'run'), {})[0]
    assert row["outcome"] == "unsupported"
    _assert_contract_rows([row])


def test_coverage_a_recorded_error_wins_over_a_stale_sidecar(tmp_path):
    """Fix 6: an entry in unit_errors wins over a sidecar on disk for the same
    unit: a unit fetched with a sample, then recorded denied, is denied."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"])
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    unit = plan["units"][0]
    _write_sidecar(str(units_dir), unit,
                   [_pair(VM_A, "cpu|usage_average", [unit["begin"] + 299999])])
    for recorded, expected in (("denied", "denied"), ("failed", "failed")):
        rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {unit["id"]: recorded})
        assert rows[0]["outcome"] == expected, recorded
    _assert_contract_rows(rows)


def test_coverage_session_expiry_names_its_cause(tmp_path):
    """Fix 7: when a unit stops on a session expiry, its pairs and the pairs
    of units not attempted after it are "failed" with detail "session
    expired"."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    plan = _plan_for([VM_A], ["cpu|usage_average"], days=3)
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    day1, day2, day3 = plan["units"]
    _write_sidecar(str(units_dir), day1,
                   [_pair(VM_A, "cpu|usage_average", [day1["begin"] + 299999])])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir),
                          {day2["id"]: "expired", day3["id"]: "expired"})
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["detail"] == "session expired"
    _assert_contract_rows(rows)


def test_run_metric_units_marks_the_expired_unit_and_the_rest(tmp_path):
    """Fix 7: the run records the expired unit AND every unit not attempted
    after it as "expired"."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(4)]}
    seen = []

    class Client:
        def _request(self, method, path, body=None):
            seen.append(path)
            if len(seen) == 2:
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    summary = run_metric_units(Client(), plan, str(tmp_path))
    assert summary["errors"] == {"u-001": "expired", "u-002": "expired", "u-003": "expired"}
    assert summary["not_attempted"] == 2


def test_run_metric_units_replays_the_expired_unit_after_one_sign_in(tmp_path):
    """Rule 1: on an expiry the run signs in once through ``relogin`` and
    replays the SAME unit; every unit still finishes."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(3)]}
    calls, sign_ins = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) == 2:  # the second stats call loses its token
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    summary = run_metric_units(Client(), plan, str(tmp_path),
                               relogin=lambda: sign_ins.append(1))
    # One sign-in, and the expired unit (u-002) asked for twice: once when
    # the token died and once as the replay.
    assert sign_ins == [1]
    assert calls == ["/resources/stats/query"] * 4
    assert summary["done"] == 3 and summary["failed"] == 0
    assert summary["errors"] == {} and summary["not_attempted"] == 0


def test_run_property_units_replays_the_expired_unit_after_one_sign_in(tmp_path):
    """Rule 1 for the property phase: the same one sign-in and one replay of
    the same unit."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_property_units
    plan = {"prop_units": [{"id": f"props-x-{n:03d}", "objects": ["x"], "keys": ["k"]}
                           for n in range(3)]}
    calls, sign_ins = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) == 2:
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    summary = run_property_units(Client(), plan, str(tmp_path),
                                 relogin=lambda: sign_ins.append(1))
    assert sign_ins == [1]
    assert len(calls) == 4
    assert summary["done"] == 3 and summary["failed"] == 0
    assert summary["errors"] == {} and summary["not_attempted"] == 0


def test_a_sign_in_that_raises_stops_the_run_exactly_as_an_expiry_did(tmp_path):
    """Rule 2: a ``relogin`` that raises leaves the unit failed and the rest
    not attempted, every one of them "expired" - and it is asked only once."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(4)]}
    calls, attempts = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) == 2:
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    def refused():
        attempts.append(1)
        raise RuntimeError('sign-in refused')

    summary = run_metric_units(Client(), plan, str(tmp_path), relogin=refused)
    # One sign-in attempt, no replay: the story is exactly today's expiry.
    assert attempts == [1] and len(calls) == 2
    assert summary["done"] == 1 and summary["failed"] == 1
    assert summary["not_attempted"] == 2
    assert summary["errors"] == {"u-001": "expired", "u-002": "expired", "u-003": "expired"}


def test_a_replay_that_expires_again_never_signs_in_a_second_time(tmp_path):
    """Rule 2: the replay of the same unit expires again - one sign-in only,
    the run stops on the unit, and the rest carry "expired"."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(3)]}
    calls, sign_ins = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) >= 2:  # the first call is fine; everything after expires
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    summary = run_metric_units(Client(), plan, str(tmp_path),
                               relogin=lambda: sign_ins.append(1))
    assert sign_ins == [1] and len(calls) == 3
    assert summary["done"] == 1 and summary["failed"] == 1
    assert summary["not_attempted"] == 1
    assert summary["errors"] == {"u-001": "expired", "u-002": "expired"}


def test_a_property_unit_that_expires_twice_stops_the_property_phase(tmp_path):
    """Rule 2 in the property phase: the replay expires again, the sign-in is
    not repeated, and the rest of the property units carry "expired"."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_property_units
    plan = {"prop_units": [{"id": f"props-x-{n:03d}", "objects": ["x"], "keys": ["k"]}
                           for n in range(3)]}
    calls, sign_ins = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) >= 2:
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    summary = run_property_units(Client(), plan, str(tmp_path),
                                 relogin=lambda: sign_ins.append(1))
    assert sign_ins == [1] and len(calls) == 3
    assert summary["done"] == 1 and summary["failed"] == 1
    assert summary["errors"] == {"props-x-001": "expired", "props-x-002": "expired"}


def test_a_later_expiry_after_a_success_gets_its_own_single_sign_in(tmp_path):
    """Rule 3: an expiry on a later unit - after completed units - is a new
    expiry with its own one sign-in and one replay of its own unit."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(4)]}
    calls, sign_ins = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            # u-001 (call 2) and u-003 (call 5) each lose the token once.
            if len(calls) in (2, 5):
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    summary = run_metric_units(Client(), plan, str(tmp_path),
                               relogin=lambda: sign_ins.append(1))
    # Two sign-ins, each followed by the replay of its own unit: 6 calls, 4 done.
    assert sign_ins == [1, 1] and len(calls) == 6
    assert summary["done"] == 4 and summary["failed"] == 0
    assert summary["errors"] == {} and summary["not_attempted"] == 0


def test_a_replay_that_earns_nothing_stops_the_next_expiry_without_a_sign_in(tmp_path):
    """Finding 3: a replay that fails for any reason completes no unit, so a
    later expiry earns no second sign-in - two sign-ins with no completed
    unit between them stop the run, as an expiry."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(3)]}
    calls, sign_ins = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) in (1, 3):
                raise SessionExpiredError('expired', 'server', 0)
            if len(calls) == 2:
                # The replay of u-000 fails for a reason that is not an
                # expiry: the unit fails and the run goes on.
                raise RuntimeError('the replay was refused')
            return {"values": []}

    summary = run_metric_units(Client(), plan, str(tmp_path),
                               relogin=lambda: sign_ins.append(1))
    # One sign-in only: with nothing completed since it, u-001's expiry
    # stops the run instead of earning a second sign-in.
    assert sign_ins == [1] and len(calls) == 3
    assert summary["done"] == 0 and summary["failed"] == 2
    assert summary["not_attempted"] == 1
    assert summary["errors"] == {"u-000": "failed", "u-001": "expired", "u-002": "expired"}


def test_a_property_replay_that_earns_nothing_stops_the_next_expiry_without_a_sign_in(tmp_path):
    """Finding 3 in the property phase: same guard, same tally."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_property_units
    plan = {"prop_units": [{"id": f"props-x-{n:03d}", "objects": ["x"], "keys": ["k"]}
                           for n in range(3)]}
    calls, sign_ins = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) in (1, 3):
                raise SessionExpiredError('expired', 'server', 0)
            if len(calls) == 2:
                raise RuntimeError('the replay was refused')
            return {"values": []}

    summary = run_property_units(Client(), plan, str(tmp_path),
                                 relogin=lambda: sign_ins.append(1))
    assert sign_ins == [1] and len(calls) == 3
    assert summary["done"] == 0 and summary["failed"] == 2
    assert summary["errors"] == {"props-x-000": "failed",
                                 "props-x-001": "expired", "props-x-002": "expired"}


def test_relogin_none_is_exactly_the_behaviour_without_it(tmp_path):
    """Rule 4: ``relogin=None`` changes nothing - the expiry is final and the
    tally is the one the runner has always produced."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units, run_property_units
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(3)],
            "prop_units": [{"id": f"props-x-{n:03d}", "objects": ["x"], "keys": ["k"]}
                           for n in range(2)]}

    class Client:
        def _request(self, method, path, body=None):
            raise SessionExpiredError('expired', 'server', 0)

    # The first unit of each phase expires: without a sign-in the phase stops
    # exactly as it did before the parameter existed.
    assert run_metric_units(Client(), plan, str(tmp_path), relogin=None) == {
        "done": 0, "failed": 1, "not_attempted": 2, "samples": 0,
        "errors": {"u-000": "expired", "u-001": "expired", "u-002": "expired"}}
    assert run_property_units(Client(), plan, str(tmp_path), relogin=None) == {
        "done": 0, "failed": 1, "not_attempted": 1,
        "errors": {"props-x-000": "expired", "props-x-001": "expired"}}


def test_an_expired_unit_leaves_nothing_behind_and_the_replay_writes_it_once(tmp_path):
    """Rule 7: the unit that dies on its first request leaves no file of its
    own at that moment, and the replay after the one sign-in writes its file
    pair exactly once - no leftovers, no .tmp, no duplicate."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import run_metric_units
    directory = str(tmp_path)
    plan = {"units": [{"id": f"u-{n:03d}", "objects": ["x"], "keys": ["k"],
                       "begin": 0, "end": DAY_MS} for n in range(3)]}
    calls, snapshots = [], []

    class Client:
        def _request(self, method, path, body=None):
            calls.append(path)
            if len(calls) == 2:
                # At the failed request's own moment: only the unit that
                # finished before it has files.
                snapshots.append(sorted(os.listdir(directory)))
                raise SessionExpiredError('expired', 'server', 0)
            return {"values": []}

    summary = run_metric_units(Client(), plan, directory, relogin=lambda: None)
    assert summary["done"] == 3
    assert snapshots == [["u-000.csv", "u-000.json"]]
    # Every unit holds its pair exactly once, and nothing else is in the folder.
    assert sorted(os.listdir(directory)) == sorted(
        name for unit in plan["units"]
        for name in (unit["id"] + ".csv", unit["id"] + ".json"))


def test_run_coverage_says_session_expired_after_a_401_on_a_stats_query(clustered, tmp_path,
                                                                       capsys, monkeypatch):
    """Fix 7, end to end: discovery succeeds, the first stats query of a
    two-day run gets a 401: the run exits 1 and every coverage row says the
    session expired."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    control['failure'] = (lambda method, path, body: path == '/resources/stats/query',
                          401, 'Unauthorized')
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '2', '--name', 'harvest'])
    captured = capsys.readouterr()
    control['failure'] = None
    assert code == 1, captured.out + captured.err
    with open(out / 'harvest.run' / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(csv.DictReader(handle))
    assert coverage and all(row["outcome"] == "failed" and row["detail"] == "session expired"
                            for row in coverage)


def test_an_expiry_during_discovery_replays_that_object_and_the_run_finishes(
        clustered, tmp_path, capsys, monkeypatch):
    """Rule 5: a session expiry on an object's discovery request gets one
    sign-in and one replay of that request; the run finishes as if nothing
    had happened, and the records count both sign-ins."""
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    discovery = []

    def expire_on_the_third_discovery(method, path, body):
        # Called for every request before it is served. When the 3rd
        # per-object statkeys request arrives, arming the option with 0
        # expires this very request - whatever the walk asked before it,
        # the count starts where the option is set.
        if path.startswith('/resources/') and path.endswith('/statkeys'):
            discovery.append(path)
            if len(discovery) == 3:
                control['expire_after'] = 0
        return 0

    control['delay'] = expire_on_the_third_discovery
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '2', '--name', 'harvest'])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    run_calls = calls[mark:]
    # Exactly two sign-ins: the first, and the one that healed the expiry.
    assert sum(1 for _method, path in run_calls if path == '/auth/token/acquire') == 2
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines.count('Session expired; signed in again.') == 1
    # Every planned object still holds its key file, the replayed one included.
    run_dir = out / 'harvest.run'
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    planned = {object_id for unit in plan['units'] for object_id in unit['objects']}
    keys = {name[:-len('.json')] for name in os.listdir(run_dir / 'statkeys')}
    assert keys == planned
    # Both records count the run's two sign-ins.
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        assert json.loads(archive.read('manifest.json'))['sign_ins'] == 2
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        assert json.load(handle)['sign_ins'] == 2


def test_a_discovery_replay_that_returns_nothing_earns_no_further_sign_in(
        clustered, tmp_path, capsys, monkeypatch):
    """Finding 3: a discovery replay that returns nothing completes no
    object, so the next object's expiry earns no sign-in: the run stops as
    the expiry it is, having made the one healing sign-in only."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    seen = []

    def hook(method, path, body):
        if path.startswith('/resources/') and path.endswith('/statkeys'):
            seen.append(path)
            n = len(seen)
            if n == 1:
                control['expire_after'] = 0             # this request 401s
            elif n == 2:
                # The replay: the server refuses it, so the replay
                # returns nothing and earns no next sign-in.
                control['failure'] = (lambda m, p, b: p.endswith('/statkeys'),
                                      403, 'Forbidden')
            elif n == 3:
                # The next object's discovery request expires too.
                control['failure'] = None
                control['expire_served'] = 0
                control['expire_done'] = False
                control['expire_after'] = 0
        return 0

    control['delay'] = hook
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '2', '--name', 'harvest'])
    finally:
        control['delay'] = 0
        control['failure'] = None
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
    captured = capsys.readouterr()
    run_calls = calls[mark:]
    # Only the one healing sign-in: the second expiry earns no second one.
    assert sum(1 for _m, p in run_calls if p == '/auth/token/acquire') == 2
    assert code == 1, captured.out + captured.err
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines.count('Session expired; signed in again.') == 1
    # The run failed, exactly as an unrepaired expiry did.
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        assert json.load(handle)['scope_status'] == 'FAILED'


def test_a_refused_discovery_sign_in_reports_the_original_expiry(clustered, tmp_path, capsys,
                                                                 monkeypatch):
    """Finding 4: a discovery sign-in that is refused must not replace the
    expiry - the run reports the ORIGINAL expired discovery request, as the
    run without relogin did, and the FAILED record carries the sign-ins."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    seen = []

    def hook(method, path, body):
        if path.startswith('/resources/') and path.endswith('/statkeys'):
            seen.append(path)
            if len(seen) == 1:
                control['expire_after'] = 0
                control['refuse_sign_in'] = True
        return 0

    control['delay'] = hook
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '2', '--name', 'harvest'])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
        control['refuse_sign_in'] = False
    captured = capsys.readouterr()
    assert code == 1
    # The note names the expired discovery GET, never the sign-in POST.
    assert '/statkeys' in captured.err
    assert '/auth/token/acquire' not in captured.err
    # The refused sign-in is not a sign-in: no line was printed.
    assert 'Session expired; signed in again.' not in captured.out
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        prov = json.load(handle)
    assert prov['scope_status'] == 'FAILED'
    assert prov['sign_ins'] == 1


def test_a_discovery_replay_that_expires_again_records_both_sign_ins(clustered, tmp_path,
                                                                     capsys, monkeypatch):
    """Finding 4, the other path: the healing sign-in succeeds and the replay
    expires again - the run reports the expiry and the FAILED record counts
    both sign-ins the run made."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    seen = []

    def hook(method, path, body):
        if path.startswith('/resources/') and path.endswith('/statkeys'):
            seen.append(path)
            if len(seen) == 1:
                control['expire_after'] = 0
            elif len(seen) == 2:
                # The replay of the same request expires again.
                control['expire_served'] = 0
                control['expire_done'] = False
                control['expire_after'] = 0
        return 0

    control['delay'] = hook
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '2', '--name', 'harvest'])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
    captured = capsys.readouterr()
    assert code == 1
    # The healing sign-in happened, and its one line was printed.
    assert 'Session expired; signed in again.' in captured.out
    assert '/statkeys' in captured.err
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        prov = json.load(handle)
    assert prov['scope_status'] == 'FAILED'
    assert prov['sign_ins'] == 2


def test_an_expiry_midway_through_the_metrics_phase_recovers_and_completes(
        clustered, tmp_path, capsys, monkeypatch):
    """Rule 11a: the token dies on a unit's first request mid-metrics; the
    run signs in once, replays that unit, and finishes COMPLETE with every
    unit present."""
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    queries = []

    def expire_on_the_second_query(method, path, body):
        if path == '/resources/stats/query':
            queries.append(body)
            if len(queries) == 2:
                control['expire_after'] = 0
        return 0

    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # Pin the run window to the fixture epoch, as the packaging test does, so
    # the runs carry real metric rows to compare.
    import time as _time
    from ops_metric_harvest.oie_fixtures import EPOCH_MS
    monkeypatch.setattr(_time, 'time', lambda: EPOCH_MS / 1000)
    # The same run WITHOUT an expiry first: the replayed run must carry
    # exactly its metric sample rows - none lost, none duplicated.
    base = tmp_path / 'base'
    assert cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(base), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '2', '--name', 'base']) == 0
    control['delay'] = expire_on_the_second_query
    mark = len(calls)
    control['tokens'] = []
    control['auth_log'] = []
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '2', '--name', 'harvest'])
        issued, served_log = control['tokens'], control['auth_log']
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
        control['tokens'] = None
        control['auth_log'] = None
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines.count('Session expired; signed in again.') == 1
    assert lines[-1] == f'packaged: {out / "harvest.zip"} (COMPLETE)'
    # Every unit holds its pair exactly once; the expired unit asked twice.
    run_dir = out / 'harvest.run'
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    assert sorted(os.listdir(run_dir / 'units')) == sorted(
        name for unit in plan['units']
        for name in (unit["id"] + ".csv", unit["id"] + ".json"))
    stats = [call for call in calls[mark:] if call[1] == '/resources/stats/query']
    assert len(stats) == len(plan['units']) + 1  # the replay of the expired unit
    # No coverage row says the session expired; the tally is all done.
    with open(run_dir / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(csv.DictReader(handle))
    assert coverage and not any(row['detail'] == 'session expired' for row in coverage)
    # One sign-in healed the expiry, and both records say so.
    assert sum(1 for _method, path in calls[mark:]
               if path == '/auth/token/acquire') == 2
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        assert json.loads(archive.read('manifest.json'))['sign_ins'] == 2
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        assert json.load(handle)['sign_ins'] == 2
    # The replay carried the NEW token: the run signed in twice, the fake
    # issued two distinct tokens, the expired attempt wore the first one and
    # every served stats query after the re-sign-in wears the second.
    first, second = issued
    assert second != first
    stats_tokens = [token for path, token in served_log
                    if path == '/resources/stats/query']
    assert stats_tokens[0] == first
    assert second in stats_tokens
    assert first in stats_tokens
    # The EXACT metric sample count matches the run without an expiry: the
    # replay neither lost a sample nor wrote a second copy of one.
    with zipfile.ZipFile(base / 'base.zip') as archive:
        base_rows = archive.read('metrics.csv').decode('utf-8').splitlines()
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        harvest_rows = archive.read('metrics.csv').decode('utf-8').splitlines()
    assert len(harvest_rows) > 1
    assert len(harvest_rows) == len(base_rows)


def test_an_expiry_with_a_refused_sign_in_packages_a_partial(clustered, tmp_path, capsys,
                                                             monkeypatch):
    """Rule 11b: the token dies mid-metrics and the server refuses the
    sign-in; the run stops on the unit exactly as an expiry always did, and
    packages a PARTIAL whose stopped-because says the session expired."""
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    queries = []

    def expire_on_the_second_query_and_refuse_the_sign_in(method, path, body):
        if path == '/resources/stats/query':
            queries.append(body)
            if len(queries) == 2:
                control['expire_after'] = 0
                control['refuse_sign_in'] = True
        return 0

    control['delay'] = expire_on_the_second_query_and_refuse_the_sign_in
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '2', '--name', 'harvest'])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
        control['refuse_sign_in'] = False
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    # The refused sign-in is not a sign-in: no line was printed, and the
    # refused attempt was the only one made.
    assert 'Session expired; signed in again.' not in captured.out
    assert sum(1 for _method, path in calls[mark:]
               if path == '/auth/token/acquire') == 2
    # The deliverable is a PARTIAL, and it says the session expired.
    partial = out / 'harvest-PARTIAL.zip'
    assert partial.exists()
    with zipfile.ZipFile(partial) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        readme = archive.read('README.txt').decode('utf-8')
    assert manifest['stopped_because'] == 'the session expired'
    assert 'the session expired' in readme
    assert manifest['sign_ins'] == 1
    # The coverage rows the expiry touched say so; the run exited 1.
    with open(out / 'harvest.run' / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(csv.DictReader(handle))
    assert any(row['detail'] == 'session expired' for row in coverage)
    lines = captured.out.splitlines()
    assert any('packaged:' in line and 'PARTIAL' in line for line in lines)


def test_an_expiry_during_the_property_phase_recovers(clustered, tmp_path, capsys,
                                                      monkeypatch):
    """Rule 11c: the token dies on a property unit's first request; the run
    signs in once, replays that unit, and finishes COMPLETE."""
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    prop_queries = []

    def expire_on_the_first_asked_property_query(method, path, body):
        # The walk asks latest-properties too; only the file's own key marks
        # the property phase's units.
        if path == '/resources/properties/latest/query' \
                and 'summary|hostname' in (body.get('propertyKeys') or []):
            prop_queries.append(body)
            if len(prop_queries) == 1:
                control['expire_after'] = 0
        return 0

    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n')
    # The same run WITHOUT an expiry first: the replayed run must carry
    # exactly its property rows - none lost, none duplicated.
    base = tmp_path / 'base'
    assert cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(base), '--metrics',
                     _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'base', '--properties', props]) == 0
    control['delay'] = expire_on_the_first_asked_property_query
    mark = len(calls)
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '1', '--name', 'harvest', '--properties', props])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines.count('Session expired; signed in again.') == 1
    assert lines[-1] == f'packaged: {out / "harvest.zip"} (COMPLETE)'
    # The property unit was asked twice - the expired request and its replay -
    # and holds its file pair exactly once.
    assert len(prop_queries) == 2
    run_dir = out / 'harvest.run'
    unit_files = [name for name in os.listdir(run_dir / 'units') if name.startswith('props-')]
    assert sorted(unit_files) == ['props-VirtualMachine-001.csv', 'props-VirtualMachine-001.json']
    # No coverage row says the session expired; both sign-ins are recorded.
    with open(run_dir / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(csv.DictReader(handle))
    prop_rows = [row for row in coverage if row['field_type'] == 'property']
    assert prop_rows
    assert not any(row['detail'] == 'session expired' for row in coverage)
    assert sum(1 for _method, path in calls[mark:]
               if path == '/auth/token/acquire') == 2
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        assert json.loads(archive.read('manifest.json'))['sign_ins'] == 2
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        assert json.load(handle)['sign_ins'] == 2
    # The EXACT property row count matches the run without an expiry: the
    # replay neither lost a row nor wrote a second copy of one.
    with zipfile.ZipFile(base / 'base.zip') as archive:
        base_rows = archive.read('properties.csv').decode('utf-8').splitlines()
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        harvest_rows = archive.read('properties.csv').decode('utf-8').splitlines()
    assert len(harvest_rows) > 1
    assert len(harvest_rows) == len(base_rows)


def test_an_expiry_midway_through_a_wildcard_unit_replays_it_whole(clustered, tmp_path, capsys,
                                                                   monkeypatch):
    """Finding 7: the token dies on a wildcard unit's FIRST object. The one
    sign-in replays the WHOLE unit - every object's GET in order - no partial
    file of the failed attempt survives past the sign-in, and the unit's rows
    are exactly the run without an expiry's."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\n'
                     'VirtualMachine,summary|hostname,virtualDisk:*|datastore\n')
    run_cmd = ['--server', url, '--user', USER, '--password-env', 'OMH_TEST_PASSWORD',
               '--metrics', _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
               '--days', '1', '--properties', props]
    # The same run WITHOUT an expiry first: its per-object GETs and rows are
    # the exact counts the replayed run must match.
    base = tmp_path / 'base'
    assert cli.main(['run', '--out', str(base), *run_cmd, '--name', 'base']) == 0
    base_gets = [path for method, path in calls
                 if method == 'GET' and path.endswith('/properties')]
    assert base_gets, 'the baseline run made no per-object property GETs'

    gets, leftovers = [], []
    units_dir = str(tmp_path / 'harvest' / 'harvest.run' / 'units')

    def expire_on_the_first_object_get(method, path, body):
        if method == 'GET' and path.endswith('/properties'):
            gets.append(path)
            if len(gets) == 1:
                control['expire_after'] = 0  # this very request 401s
        elif gets and path == '/auth/token/acquire' and not leftovers:
            # The healing sign-in: by NOW the failed attempt's temp file is
            # gone - nothing partial may survive into the replay.
            leftovers.append([name for name in os.listdir(units_dir)
                              if name.endswith('.tmp')])
        return 0

    out = tmp_path / 'harvest'
    mark = len(calls)
    control['delay'] = expire_on_the_first_object_get
    try:
        code = cli.main(['run', '--out', str(out), *run_cmd, '--name', 'harvest'])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines.count('Session expired; signed in again.') == 1
    assert sum(1 for _method, path in calls[mark:]
               if path == '/auth/token/acquire') == 2
    # The failed attempt's temp file was removed before the sign-in, and no
    # temp file remains at the end.
    assert leftovers == [[]]
    assert not [name for name in os.listdir(units_dir) if name.endswith('.tmp')]
    # The replay repeated EVERY object's GET in order: the first object's
    # request appears twice (the dead one and the replay), the rest once,
    # and the count is exactly the baseline's plus one.
    expiry_gets = [path for method, path in calls[mark:]
                   if method == 'GET' and path.endswith('/properties')]
    assert len(expiry_gets) == len(base_gets) + 1
    assert expiry_gets[0] == expiry_gets[1] == base_gets[0]
    assert expiry_gets[2:] == base_gets[1:]
    # The unit's rows are EXACTLY the baseline's: none lost, none duplicated.
    with open(out / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
        wild = next(unit for unit in json.load(handle)['prop_units'] if unit.get('wildcard'))
    with open(base / 'base.run' / 'plan.json', encoding='utf-8') as handle:
        base_wild = next(unit for unit in json.load(handle)['prop_units']
                         if unit.get('wildcard'))

    def rows_of(run_dir, unit):
        return [(row['object_id'], row['property_key'], row['value'], row['source_timestamp'])
                for row in _csv_rows(str(run_dir / 'units'), unit)]

    assert rows_of(out / 'harvest.run', wild) == rows_of(base / 'base.run', base_wild)
    assert rows_of(out / 'harvest.run', wild)  # and the estate really has rows


def test_secrets_in_property_answer_keys_reach_no_file_after_a_re_sign_in(
        clustered, tmp_path, capsys, monkeypatch):
    """Finding 1 end to end: after a real re-sign-in, a latest-property
    answer whose structured value carries the password and BOTH tokens as
    dictionary keys reaches no unit file and no ZIP member - the keys are
    redacted exactly as the values are."""
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_fixtures import EPOCH_MS
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    queries = []

    def expire_on_the_second_query(method, path, body):
        if path == '/resources/stats/query':
            queries.append(body)
            if len(queries) == 2:
                control['expire_after'] = 0
        return 0

    def tainted(body):
        # The keys are the password and whatever tokens the run has held by
        # the time the answer is served - the walk asks before the re-sign-in,
        # the property units after it.
        keys = {PASSWORD: 'host-a'}
        for number, token in enumerate(control['tokens']):
            keys[token] = f'host-b{number}'
        identifier = (body.get('resourceIds') or [None])[0]
        return {"values": [{"resourceId": identifier,
                            "property-contents": {"property-content": [
                                {"statKey": "summary|hostname", "timestamps": [EPOCH_MS],
                                 "values": [{"data": [keys]}]}]}}]}

    control['delay'] = expire_on_the_second_query
    control['tokens'] = []
    control['override'] = (lambda method, path, body: path == '/resources/properties/latest/query',
                           tainted)
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n')
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '1', '--name', 'harvest', '--properties', props])
        issued = list(control['tokens'])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
        control['tokens'] = None
        control['override'] = None
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    # The run re-signed in once, so both tokens and the password were held.
    first, second = issued
    written = ''
    for name in os.listdir(out / 'harvest.run' / 'units'):
        if name.startswith('props-') and name.endswith('.csv'):
            written += open(out / 'harvest.run' / 'units' / name, encoding='utf-8').read()
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        written += archive.read('properties.csv').decode('utf-8')
    assert '[REDACTED]' in written
    for held in (PASSWORD, first, second):
        assert held not in written


def test_the_final_provenance_update_applies_the_runs_full_secrets(
        clustered, tmp_path, capsys, monkeypatch):
    """Finding 2: the server reflects the token it will issue at the NEXT
    sign-in into the version metadata during scope. The record written then
    cannot know that secret yet; the FINAL provenance update must apply the
    run's expanded secrets to the whole record, or the replacement token is
    republished next to sign_ins: 2."""
    import json as _json
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    queries = []

    def expire_on_the_second_query(method, path, body):
        if path == '/resources/stats/query':
            queries.append(body)
            if len(queries) == 2:
                control['expire_after'] = 0
        return 0

    def tainted(body):
        # The token the fake issues at the NEXT sign-in: by packaging time the
        # run holds it, the record written during scope could not know it.
        held = control['tokens'][-1]
        return {"releaseName": f"9.9.9 {PASSWORD} "
                               f"oie-fixture-token-{int(held.rsplit('-', 1)[1]) + 1}",
                "buildNumber": "12345"}

    control['delay'] = expire_on_the_second_query
    control['tokens'] = []
    control['override'] = (lambda method, path, body: path == '/versions/current', tainted)
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    try:
        code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                         'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                         _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                         '--days', '1', '--name', 'harvest'])
        issued = list(control['tokens'])
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
        control['tokens'] = None
        control['override'] = None
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    first, second = issued
    assert second != first
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        text = handle.read()
    prov = _json.loads(text)
    assert prov['sign_ins'] == 2
    assert prov['zip_status']  # the final update really ran
    # The replacement token, reflected during scope before it existed, is
    # gone from the final record; the release line says redacted.
    assert second not in text
    assert PASSWORD not in text
    assert '[REDACTED]' in prov['operations']['release']


# ---------------------------------------------------------------------------
# Batch part 4: latest properties.
# ---------------------------------------------------------------------------


def test_build_plan_adds_property_units_after_every_metric_unit():
    """Step 1: property units come after all metric units, and with no
    property_fields the plan is byte-identical to before."""
    objects = _objects("a", "b")
    fields = {"VirtualMachine": ["cpu|usage_average"]}
    plain = build_plan(objects, fields, EPOCH_MS, days=2)
    assert "prop_units" not in plain
    plan = build_plan(objects, fields, EPOCH_MS, days=2,
                      property_fields={"VirtualMachine": ["summary|hostname"]})
    assert plan["units"] == plain["units"]  # the metric units are untouched
    assert plan["prop_units"] == [
        {"id": "props-VirtualMachine-001", "kind": "VirtualMachine",
         "keys": ["summary|hostname"], "objects": ["a", "b"]}]
    # No keys or no objects plans nothing, as the metric units do.
    empty = build_plan(objects, fields, EPOCH_MS, days=2,
                       property_fields={"VirtualMachine": [], "HostSystem": ["x"]})
    assert "prop_units" not in empty


def test_build_plan_cuts_property_chunks_of_at_most_100():
    """Step 1.1: objects sort by id and cut into chunks of at most 100; the
    unit id is props-<kind>-<chunk number, 3 digits>."""
    ids = [f"obj-{n:03d}" for n in range(150)]
    plan = build_plan(_objects(*ids), {"VirtualMachine": ["cpu|usage_average"]},
                      EPOCH_MS, days=1,
                      property_fields={"VirtualMachine": ["summary|hostname"]})
    units = plan["prop_units"]
    assert [unit["id"] for unit in units] == ["props-VirtualMachine-001",
                                              "props-VirtualMachine-002"]
    assert [len(unit["objects"]) for unit in units] == [100, 50]
    assert units[0]["objects"] == sorted(ids)[:100]
    assert units[1]["objects"] == sorted(ids)[100:]


def _host_object(session):
    inv = Inventory(session.client)
    return next(o for o in inv.search('esx-harbor', kind='HostSystem'))


def test_fetch_property_unit_writes_one_row_per_returned_pair(tmp_path):
    """T1: a host answer with one string and one numeric property: two rows,
    each with its own source timestamp. Unasked objects and keys are ignored."""
    from ops_metric_harvest.oie_batch import fetch_property_unit
    from ops_metric_harvest.oie_csv import validate_csv_file
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        host = _host_object(session)
        control['override'] = (lambda method, path, body: path == '/resources/properties/latest/query',
                               {"values": [
                                   {"resourceId": host["identifier"],
                                    "property-contents": {"property-content": [
                                        {"statKey": "summary|hostname",
                                         "timestamps": [EPOCH_MS], "values": ["host-alpha"]},
                                        {"statKey": "summary|numCpuCore",
                                         "timestamps": [EPOCH_MS + 60000], "data": [8.0]},
                                        {"statKey": "summary|not-asked",
                                         "timestamps": [EPOCH_MS], "values": ["no"]},
                                    ]}},
                                   {"resourceId": "00000000-9999-4999-8999-999999999999",
                                    "property-contents": {"property-content": [
                                        {"statKey": "summary|hostname",
                                         "timestamps": [EPOCH_MS], "values": ["other-object"]},
                                    ]}},
                               ]})
        unit = {"id": "props-HostSystem-001", "kind": "HostSystem",
                "keys": ["summary|hostname", "summary|numCpuCore"],
                "objects": [host["identifier"]]}
        mark = len(calls)
        sidecar = fetch_property_unit(session.client, unit, str(tmp_path), EPOCH_MS + 123456)
        control['override'] = None
        assert [call for call in calls[mark:]
                if call[1] == '/resources/properties/latest/query'] == [
            ('POST', '/resources/properties/latest/query')]
        rows = _csv_rows(str(tmp_path), unit)
        assert [(row["object_id"], row["property_key"], row["value"], row["value_kind"])
                for row in rows] == [
            (host["identifier"], "summary|hostname", "host-alpha", "text"),
            (host["identifier"], "summary|numCpuCore", "8.0", "number"),
        ]
        from ops_metric_harvest.oie_csv import format_timestamp
        assert [row["source_timestamp"] for row in rows] == [
            format_timestamp(EPOCH_MS), format_timestamp(EPOCH_MS + 60000)]
        assert all(row["observed_at"] == format_timestamp(EPOCH_MS + 123456) for row in rows)
        assert all(row["pass"] == "1" and row["source_type"] == "" for row in rows)
        # Step 2.4: the sidecar carries the tally, the digest, the size, the time
        # and every written pair with its emptiness.
        assert sidecar["rows"] == 2 and sidecar["response_bytes"] > 0
        assert sidecar["sha256"] == hashlib.sha256(
            open(os.path.join(str(tmp_path), unit["id"] + ".csv"), "rb").read()).hexdigest()
        assert sidecar["pairs"] == [
            {"object_id": host["identifier"], "key": "summary|hostname", "empty": False},
            {"object_id": host["identifier"], "key": "summary|numCpuCore", "empty": False},
        ]
        assert sorted(os.listdir(tmp_path)) == [unit["id"] + ".csv", unit["id"] + ".json"]
        # T4: the unit file is a valid properties.csv.
        assert validate_csv_file(os.path.join(str(tmp_path), unit["id"] + ".csv"),
                                 file_name="properties.csv") == 2
        session.logout()


def test_fetch_property_unit_absent_objects_write_nothing_and_bad_answers_fail(tmp_path):
    """Step 2.5 and T2's fetch side: an absent object simply writes no rows; an
    answer that is not an object with a "values" list leaves no file."""
    from ops_metric_harvest.oie_batch import fetch_property_unit
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        host = _host_object(session)
        unit = {"id": "props-HostSystem-001", "kind": "HostSystem",
                "keys": ["summary|hostname"], "objects": [host["identifier"]]}
        # The object is simply absent from values[].
        control['override'] = (lambda method, path, body: path == '/resources/properties/latest/query',
                               {"values": []})
        sidecar = fetch_property_unit(session.client, unit, str(tmp_path), EPOCH_MS)
        control['override'] = None
        assert sidecar["rows"] == 0 and sidecar["pairs"] == []
        assert _csv_rows(str(tmp_path), unit) == []
        # A missing or wrong-shaped envelope is a failed unit: nothing remains
        # of the unit it fetches.
        control['override'] = (lambda method, path, body: path == '/resources/properties/latest/query',
                               {"unexpected": []})
        failed_dir = tmp_path / 'failed'
        failed_dir.mkdir()
        with pytest.raises(ValueError):
            fetch_property_unit(session.client, unit, str(failed_dir), EPOCH_MS)
        control['override'] = None
        assert os.listdir(failed_dir) == []
        assert sorted(n for n in os.listdir(tmp_path) if n != 'failed') == [
            unit["id"] + ".csv", unit["id"] + ".json"]
        session.logout()


def _write_prop_sidecar(units_dir, unit, pairs):
    with open(os.path.join(units_dir, unit["id"] + ".json"), "w", encoding="utf-8") as handle:
        json.dump({"rows": len(pairs), "sha256": "0" * 64,
                   "pairs": pairs, "response_bytes": 1, "seconds": 0.0}, handle)


def test_build_coverage_adds_one_row_per_planned_property_pair(tmp_path):
    """Step 3: one row per (object, property key) in the plan's property units;
    returned, empty and unsupported follow the sidecar; every metric-only
    column is left empty."""
    from ops_metric_harvest.oie_batch import build_coverage
    from ops_metric_harvest.oie_csv import format_row
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    plan = build_plan(_objects(VM_A), {"VirtualMachine": ["cpu|usage_average"]}, EPOCH_MS,
                      days=1,
                      property_fields={"VirtualMachine": ["summary|hostname",
                                                          "summary|numCpuCore",
                                                          "summary|absent"]})
    metric_unit, prop_unit = plan["units"][0], plan["prop_units"][0]
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    _write_sidecar(str(units_dir), metric_unit,
                   [_pair(VM_A, "cpu|usage_average", [metric_unit["begin"] + 299999])])
    _write_prop_sidecar(str(units_dir), prop_unit, [
        {"object_id": VM_A, "key": "summary|hostname", "empty": False},
        {"object_id": VM_A, "key": "summary|numCpuCore", "empty": True},
    ])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    properties = [row for row in rows if row["field_type"] == "property"]
    assert [(row["object_id"], row["field_key"], row["outcome"]) for row in properties] == [
        (VM_A, "summary|hostname", "returned"),
        (VM_A, "summary|numCpuCore", "empty"),
        (VM_A, "summary|absent", "unsupported"),
    ]
    for row in properties:
        assert row["pass"] == 1
        # Every metric-only column is empty on a property row.
        for column in ("samples", "first_timestamp", "last_timestamp", "requested_rollup",
                       "requested_interval_seconds", "actual_interval_seconds",
                       "largest_gap_seconds", "conflicts"):
            assert row.get(column) is None, column
        format_row("coverage.csv", row)
    # A property row with a metric column filled is refused by the contract.
    with pytest.raises(ValueError):
        format_row("coverage.csv", dict(properties[0], samples=1))
    # The metric row is untouched by all of this.
    metrics = [row for row in rows if row["field_type"] == "metric"]
    assert metrics[0]["outcome"] == "returned" and metrics[0]["samples"] == 1


def test_build_coverage_property_denial_stays_inside_its_unit(tmp_path):
    """T3: a 403 on one property unit denies every pair in THAT unit; metric
    rows and the other property unit's pairs are unaffected."""
    from ops_metric_harvest.oie_batch import build_coverage
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    plan = build_plan(_objects(VM_A, VM_B), {"VirtualMachine": ["cpu|usage_average"]},
                      EPOCH_MS, days=1,
                      property_fields={"VirtualMachine": ["summary|hostname"]})
    # Two property chunks: cut the one planned unit in two by hand is not the
    # way; instead give the plan a second kind so a second unit exists.
    plan["prop_units"].append({"id": "props-HostSystem-001", "kind": "HostSystem",
                               "keys": ["sys|shortVersion"], "objects": [VM_A]})
    metric_unit, prop_vm, prop_host = plan["units"][0], plan["prop_units"][0], plan["prop_units"][1]
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    _write_statkeys(str(statkeys_dir), VM_B, ["cpu|usage_average"])
    _write_sidecar(str(units_dir), metric_unit, [])
    _write_prop_sidecar(str(units_dir), prop_vm,
                        [{"object_id": VM_A, "key": "summary|hostname", "empty": False}])
    errors = {prop_host["id"]: "denied"}
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), errors)
    by_pair = {(row["field_type"], row["object_id"], row["field_key"]): row["outcome"]
               for row in rows}
    assert by_pair[("property", VM_A, "sys|shortVersion")] == "denied"
    # The other property unit is unaffected, and VM_B simply has no such
    # property: unsupported, from the unit that DID run.
    assert by_pair[("property", VM_A, "summary|hostname")] == "returned"
    assert by_pair[("property", VM_B, "summary|hostname")] == "unsupported"
    # Metrics unaffected: the unit ran and came back empty.
    assert by_pair[("metric", VM_A, "cpu|usage_average")] == "empty"
    assert by_pair[("metric", VM_B, "cpu|usage_average")] == "empty"


def test_the_loader_takes_its_header_as_a_parameter(tmp_path):
    """Step 4: one loader for both files; the header name is a parameter."""
    path = os.path.join(str(tmp_path), 'properties.csv')
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n')
    assert load_metric_fields(path, keys_header='propertyKeys') == {
        "VirtualMachine": ["summary|hostname"]}
    with pytest.raises(ValueError):
        load_metric_fields(path)  # the statKeys header is not this file's
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,statKeys\nVirtualMachine,cpu|usage_average\n')
    assert load_metric_fields(path) == {"VirtualMachine": ["cpu|usage_average"]}


def test_run_with_properties_fetches_their_units_and_covers_them(clustered, tmp_path, capsys,
                                                                 monkeypatch):
    """Step 4: run --properties fetches the property units after the metric
    units, the units line counts both kinds, and coverage.csv carries the
    property rows and validates (T4)."""
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_csv import validate_csv_file
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n')
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--properties', props])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    with open(out / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    prop_units = plan['prop_units']
    assert prop_units and all(unit['id'].startswith('props-') for unit in prop_units)
    prop_calls = [call for call in calls[mark:]
                  if call[1] == '/resources/properties/latest/query']
    # The scope walk also asks latest properties, so the exact count is not
    # visible in the flat log: every unit must at least have posted, and its
    # unit file pair must exist.
    assert len(prop_calls) >= len(prop_units)
    lines = [line for line in captured.out.splitlines() if line.strip()]
    total = len(plan['units']) + len(prop_units)
    assert lines[-3].startswith(f'units: {total} done')  # both kinds counted
    with open(out / 'harvest.run' / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(csv.DictReader(handle))
    prop_rows = [row for row in coverage if row['field_type'] == 'property']
    assert prop_rows and all(row['outcome'] == 'returned' for row in prop_rows)
    # T4: coverage.csv with both row kinds is a valid coverage.csv, and so is
    # every property unit file.
    assert validate_csv_file(str(out / 'harvest.run' / 'coverage.csv')) == len(coverage)
    for unit in prop_units:
        assert validate_csv_file(os.path.join(str(out / 'harvest.run' / 'units'),
                                              unit['id'] + '.csv'),
                                 file_name='properties.csv') > 0


def test_a_rejected_property_key_fails_before_sign_in(clustered, tmp_path, capsys, monkeypatch):
    """Step 4: property keys are validated with the same contract check as
    metric keys, before sign-in."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,=invented-formula\n')
    mark = len(calls)
    out = tmp_path / 'harvest'
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--properties', props])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() and '\n' not in captured.err.strip()
    assert len(calls) == mark  # refused before any request went out
    assert not out.exists()  # no folder created


def test_a_case_changed_answer_matches_the_asked_key(tmp_path):
    """Item 1 (live bug): the real server answered a property with its statKey
    in a different case than asked. The answer matches ignoring case, the CSV
    and the coverage carry the ASKED spelling, and the outcome is "returned"."""
    from ops_metric_harvest.oie_batch import build_coverage, fetch_property_unit
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        host = _host_object(session)
        unit = {"id": "props-HostSystem-001", "kind": "HostSystem",
                "keys": ["summary|hostname"], "objects": [host["identifier"]]}
        # The fake answers the key with its first letter cased up.
        control['case_mangle'] = lambda key: key[:1].upper() + key[1:]
        sidecar = fetch_property_unit(session.client, unit, str(tmp_path), EPOCH_MS)
        control['case_mangle'] = None
        rows = _csv_rows(str(tmp_path), unit)
        assert [row["property_key"] for row in rows] == ["summary|hostname"]  # the asked spelling
        assert [row["value"] for row in rows] and all(row["value"] for row in rows)
        assert sidecar["pairs"] == [{"object_id": host["identifier"],
                                     "key": "summary|hostname", "empty": False}]
        # Coverage reads the unit as written: returned, under the asked key.
        plan = {"units": [], "prop_units": [unit]}
        coverage = build_coverage(plan, str(tmp_path), str(tmp_path), {})
        assert [(row["object_id"], row["field_key"], row["outcome"]) for row in coverage] == [
            (host["identifier"], "summary|hostname", "returned")]


def test_two_asked_keys_differing_only_by_case_each_take_their_answer(tmp_path):
    """Item 1, second half: each asked key takes the answer whose statKey equals
    it exactly, else the case-insensitive one; each row carries its own asked
    spelling."""
    from ops_metric_harvest.oie_batch import fetch_property_unit
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        host = _host_object(session)
        unit = {"id": "props-HostSystem-001", "kind": "HostSystem",
                "keys": ["summary|hostname", "Summary|hostname"],
                "objects": [host["identifier"]]}
        # One answer only, in the cased-up spelling: the "Summary|hostname"
        # key takes it exactly, the lowercase key takes it case-insensitively.
        control['case_mangle'] = lambda key: key[:1].upper() + key[1:]
        fetch_property_unit(session.client, unit, str(tmp_path), EPOCH_MS)
        control['case_mangle'] = None
        rows = _csv_rows(str(tmp_path), unit)
        assert sorted(row["property_key"] for row in rows) == ["Summary|hostname", "summary|hostname"]


def test_run_redacts_held_credentials_from_property_values(clustered, tmp_path, capsys,
                                                           monkeypatch):
    """Finding 1: a property value echoing the sign-in password or the session
    token is written with those occurrences replaced by [REDACTED], exactly as
    the plan and the provenance already are."""
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_fixtures import EPOCH_MS
    url, fixture, calls, control = clustered
    fixture.throttle_served = True

    def tainted(body):
        identifier = (body.get('resourceIds') or [None])[0]
        # The fake issues a NEW token per sign-in, so the tainted answer
        # carries the token this very run holds - read when served.
        return {"values": [{"resourceId": identifier,
                            "property-contents": {"property-content": [
                                {"statKey": "summary|hostname", "timestamps": [EPOCH_MS],
                                 "values": [f"host {USER} holds {PASSWORD} and "
                                            f"{control['tokens'][-1]}"]}]}}]}
    control['tokens'] = []
    control['override'] = (lambda method, path, request_body:
                           path == '/resources/properties/latest/query', tainted)
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--properties', props])
    control['override'] = None
    held = control['tokens'][-1]
    control['tokens'] = None
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    written = ''
    for name in os.listdir(out / 'harvest.run' / 'units'):
        if name.startswith('props-') and name.endswith('.csv'):
            written += open(out / 'harvest.run' / 'units' / name, encoding='utf-8').read()
    assert '[REDACTED]' in written
    assert PASSWORD not in written and held not in written


def test_validate_reads_an_oversized_property_field(tmp_path):
    """Finding 2: a long property value writes fine but the validator's csv
    field limit (128KiB by default) refuses to read it back. validate_csv_file
    must read a field of at least 4,000,000 characters."""
    from ops_metric_harvest.oie_csv import TableWriter, validate_csv_file
    path = os.path.join(str(tmp_path), 'props-HostSystem-001.csv')
    writer = TableWriter('properties.csv', path)
    writer.write(**{"pass": 1, "object_id": VM_A, "property_key": "summary|hostname",
                    "value": 'x' * 200_000, "source_type": "", "observed_at": EPOCH_MS})
    writer.close()
    assert validate_csv_file(path, file_name='properties.csv') == 1


def test_property_coverage_rows_leave_conflicts_empty(tmp_path):
    """Finding 3: the writer fills a missing metric-only column with 0, so
    property coverage rows carried conflicts "0". Read back through
    csv.DictReader: conflicts is empty like every other metric-only column,
    and a property row with conflicts filled is refused."""
    from ops_metric_harvest.oie_batch import build_coverage
    from ops_metric_harvest.oie_csv import TableWriter, format_row
    units_dir, statkeys_dir = tmp_path / 'units', tmp_path / 'run'
    units_dir.mkdir()
    plan = build_plan(_objects(VM_A), {"VirtualMachine": ["cpu|usage_average"]}, EPOCH_MS,
                      days=1, property_fields={"VirtualMachine": ["summary|hostname"]})
    metric_unit, prop_unit = plan["units"][0], plan["prop_units"][0]
    _write_statkeys(str(statkeys_dir), VM_A, ["cpu|usage_average"])
    _write_sidecar(str(units_dir), metric_unit,
                   [_pair(VM_A, "cpu|usage_average", [metric_unit["begin"] + 1])])
    _write_prop_sidecar(str(units_dir), prop_unit,
                        [{"object_id": VM_A, "key": "summary|hostname", "empty": False}])
    rows = build_coverage(plan, str(units_dir), str(statkeys_dir), {})
    path = os.path.join(str(tmp_path), 'coverage.csv')
    writer = TableWriter('coverage.csv', path)
    for row in rows:
        writer.write(**row)
    writer.close()
    with open(path, newline='', encoding='utf-8') as handle:
        written = list(csv.DictReader(handle))
    metric = next(row for row in written if row["field_type"] == "metric")
    prop = next(row for row in written if row["field_type"] == "property")
    assert metric["conflicts"] == "0"  # metric rows keep the writer's fill
    for column in ("conflicts", "samples", "first_timestamp", "last_timestamp"):
        assert prop[column] == "", column
    with pytest.raises(ValueError):
        format_row('coverage.csv', dict(prop, field_type="property", field_key="summary|hostname",
                                        object_id=VM_A, conflicts=7))


def test_an_expired_metric_session_requests_no_property_unit(clustered, tmp_path, capsys,
                                                             monkeypatch):
    """Finding 5: when the metric phase stops on a session expiry, NO property
    unit is requested; every property pair is failed with the detail
    'session expired' and the run exits 1."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    control['failure'] = (lambda method, path, body: path == '/resources/stats/query',
                          401, 'Unauthorized')
    control['prop_bodies'] = []
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--properties', props])
    control['failure'] = None
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    # No property unit was requested: only the scope walk's own calls, none
    # asking the file's key.
    asked = [body for body in control['prop_bodies']
             if 'summary|hostname' in (body.get('propertyKeys') or [])]
    assert asked == []
    with open(out / 'harvest.run' / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(csv.DictReader(handle))
    prop_rows = [row for row in coverage if row['field_type'] == 'property']
    assert prop_rows
    assert all(row['outcome'] == 'failed' and row['detail'] == 'session expired'
               for row in prop_rows)


def test_a_failed_unit_closes_its_handles_before_deleting(tmp_path, monkeypatch):
    """Finding 6: a write-time exception left the writer's file handle open,
    and Windows cannot delete an open file. Simulate the sharing rule:
    os.remove refuses a path whose handle is still open; after the failure no
    .tmp remains and no delete was ever refused."""
    import builtins
    from ops_metric_harvest.oie_batch import fetch_property_unit
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        host = _host_object(session)
        control['override'] = (lambda method, path, body: path == '/resources/properties/latest/query',
                               {"values": [{"resourceId": host["identifier"],
                                            "property-contents": {"property-content": [
                                                {"statKey": "summary|hostname",
                                                 "timestamps": [EPOCH_MS],
                                                 "values": ["first", "bad\x00second"]}]}}]})
        real_open, real_remove = builtins.open, os.remove
        handles: list = []

        def tracking_open(file, *args, **kwargs):
            handle = real_open(file, *args, **kwargs)
            handles.append(handle)
            return handle

        refused: list = []

        def sharing_remove(path):
            for handle in handles:
                if not handle.closed and getattr(handle, 'name', None) == path:
                    refused.append(str(path))
                    raise PermissionError(13, 'Permission denied', str(path))
            real_remove(path)

        monkeypatch.setattr(builtins, 'open', tracking_open)
        monkeypatch.setattr(os, 'remove', sharing_remove)
        unit = {"id": "props-HostSystem-001", "kind": "HostSystem",
                "keys": ["summary|hostname"], "objects": [host["identifier"]]}
        with pytest.raises(ValueError):
            fetch_property_unit(session.client, unit, str(tmp_path), EPOCH_MS)
        monkeypatch.undo()
        assert refused == []  # no handle was open when a delete was asked
        assert os.listdir(tmp_path) == []


def test_build_plan_deduplicates_repeated_keys():
    """Finding 7: a repeated key passed directly to build_plan duplicated the
    coverage row. The plan keeps the first spelling, in order, for metrics and
    for properties alike."""
    fields = {"VirtualMachine": ["cpu|usage_average", "mem|usage", "cpu|usage_average"]}
    plan = build_plan(_objects("a"), fields, EPOCH_MS, days=1,
                      property_fields={"VirtualMachine": ["summary|hostname",
                                                          "summary|hostname", "config|x"]})
    assert plan["units"][0]["keys"] == ["cpu|usage_average", "mem|usage"]
    assert plan["prop_units"][0]["keys"] == ["summary|hostname", "config|x"]


def test_each_property_unit_observes_its_own_time(tmp_path):
    """Finding 10: observed_at is when THIS unit's request was made, not one
    stamp taken before the whole phase. Two units, each request delayed: the
    rows carry different observation times, in request order."""
    import time as time_mod
    from ops_metric_harvest.oie_batch import run_property_units

    class SlowClient:
        def _request(self, method, path, body=None):
            time_mod.sleep(0.05)
            identifier = body["resourceIds"][0]
            return {"values": [{"resourceId": identifier,
                                "property-contents": {"property-content": [
                                    {"statKey": "summary|hostname", "timestamps": [EPOCH_MS],
                                     "values": ["v-" + identifier]}]}}]}

    units = [
        {"id": "props-HostSystem-001", "kind": "HostSystem",
         "keys": ["summary|hostname"], "objects": [VM_A]},
        {"id": "props-HostSystem-002", "kind": "HostSystem",
         "keys": ["summary|hostname"], "objects": [VM_B]},
    ]
    summary = run_property_units(SlowClient(), {"prop_units": units}, str(tmp_path))
    assert summary["done"] == 2
    first = _csv_rows(str(tmp_path), units[0])[0]["observed_at"]
    second = _csv_rows(str(tmp_path), units[1])[0]["observed_at"]
    assert first < second  # the second unit was observed after the first returned


# ---------------------------------------------------------------------------
# Per-instance properties: wildcard keys (":*|").
# ---------------------------------------------------------------------------


def test_build_plan_gives_wildcard_keys_their_own_units():
    """Rule 1: wildcard keys leave the ordinary property units for their own
    propsw-<kind>-<NNN> units, after that kind's ordinary units, each marked
    "wildcard". A kind with only wildcard keys has no ordinary unit."""
    plan = build_plan(_objects("a", "b") + _objects("h1", kind="HostSystem"),
                      {"VirtualMachine": ["cpu|usage_average"]},
                      EPOCH_MS, days=1,
                      property_fields={"VirtualMachine": ["summary|hostname",
                                                          "virtualDisk:*|datastore"],
                                       "HostSystem": ["virtualDisk:*|datastore"]})
    units = plan["prop_units"]
    by_id = {unit["id"]: unit for unit in units}
    assert set(by_id) == {"props-VirtualMachine-001", "propsw-VirtualMachine-001",
                          "propsw-HostSystem-001"}
    # The ordinary unit keeps only the ordinary key.
    assert by_id["props-VirtualMachine-001"]["keys"] == ["summary|hostname"]
    assert "wildcard" not in by_id["props-VirtualMachine-001"]
    # The wildcard units follow their kind's ordinary units and carry the mark.
    ordinary_at = units.index(by_id["props-VirtualMachine-001"])
    wildcard_at = units.index(by_id["propsw-VirtualMachine-001"])
    assert wildcard_at > ordinary_at
    assert by_id["propsw-VirtualMachine-001"]["wildcard"] is True
    assert by_id["propsw-VirtualMachine-001"]["keys"] == ["virtualDisk:*|datastore"]
    assert by_id["propsw-HostSystem-001"]["wildcard"] is True
    assert by_id["propsw-HostSystem-001"]["keys"] == ["virtualDisk:*|datastore"]
    # A kind with only wildcard keys has no ordinary unit - and none appeared.
    assert not any(unit["id"].startswith("props-HostSystem") for unit in units)


def test_build_plan_cuts_wildcard_units_into_chunks_of_at_most_100():
    """Rule 1.1: wildcard units chunk like the ordinary ones: sorted ids, at
    most 100 each, numbered propsw-<kind>-NNN."""
    ids = [f"obj-{n:03d}" for n in range(150)]
    plan = build_plan(_objects(*ids), {"VirtualMachine": ["cpu|usage_average"]},
                      EPOCH_MS, days=1,
                      property_fields={"VirtualMachine": ["virtualDisk:*|datastore"]})
    units = plan["prop_units"]
    assert [unit["id"] for unit in units] == ["propsw-VirtualMachine-001",
                                              "propsw-VirtualMachine-002"]
    assert [len(unit["objects"]) for unit in units] == [100, 50]
    assert units[0]["objects"] == sorted(ids)[:100]
    assert units[0]["wildcard"] is True


def test_a_plan_without_wildcard_keys_is_untouched():
    """Finding 7 (Rule 1.2): no wildcard key anywhere plans exactly what it
    plans today - the WHOLE serialized plan, every top-level field, compared
    against a frozen literal, so even an extra field fails the test."""
    import json
    plain = build_plan(_objects("a", "b"), {"VirtualMachine": ["cpu|usage_average"]},
                       EPOCH_MS, days=1,
                       property_fields={"VirtualMachine": ["summary|hostname"]})
    expected = {
        "begin": 1764374400000,
        "end": 1764460800000,
        "days": 1,
        "sample_budget": 200000,
        "kinds": {"VirtualMachine": {"keys": ["cpu|usage_average"], "chunks": [["a", "b"]]}},
        "units": [{"id": "metrics-2025-11-29-VirtualMachine-001",
                   "begin": 1764374400000, "end": 1764460800000,
                   "kind": "VirtualMachine", "keys": ["cpu|usage_average"],
                   "objects": ["a", "b"]}],
        "prop_units": [{"id": "props-VirtualMachine-001", "kind": "VirtualMachine",
                        "keys": ["summary|hostname"], "objects": ["a", "b"]}],
    }
    assert json.dumps(plain, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _wildcard_client(answers):
    class Client:
        def __init__(self):
            self.calls = []

        def _request(self, method, path, body=None):
            self.calls.append((method, path, body))
            return answers[path]
    return Client()


def test_a_wildcard_unit_asks_one_get_per_object_and_matches_the_instance(tmp_path, monkeypatch):
    """Rules 2, 3, 4 and 6: a wildcard unit makes exactly one GET per object,
    in order, and no POST. One row per matching answered property, the
    answered spelling, empty source timestamp, held secrets redacted, and the
    sidecar counts the rows per (object, wildcard key). Finding 8: two
    objects with matches, each row stamped at ITS object's own request time,
    and an empty instance ("virtualDisk:|datastore") matches nothing."""
    import time as time_module
    from ops_metric_harvest.oie_batch import fetch_property_unit
    from ops_metric_harvest.oie_csv import format_timestamp, validate_csv_file
    answers = {
        f"/resources/{VM_A}/properties": {"resourceId": VM_A, "property": [
            {"name": "virtualDisk:scsi0:0|datastore", "value": "ds-one invented-password"},
            {"name": "virtualDisk:scsi0:1|datastore", "value": "ds-two"},
            {"name": "virtualdisk:SCSI0:2|datastore", "value": "case-insensitive match"},
            {"name": "virtualDisk:|datastore", "value": "empty instance, no match"},
            {"name": "virtualDisk:scsi0:0|capacity", "value": "matches no wildcard"},
            {"name": "summary|hostname", "value": "matches no wildcard either"},
        ]},
        f"/resources/{VM_B}/properties": {"resourceId": VM_B, "property": [
            {"name": "virtualDisk:ide:0:0|datastore", "value": "ds-three"},
        ]},
    }
    # A clock that advances one second per read: the GETs read it in order,
    # so a fixed stamp for all requests cannot pass.
    ticks = iter([1764508800.0, 1764508801.0])
    monkeypatch.setattr(time_module, "time", lambda: next(ticks))
    client = _wildcard_client(answers)
    unit = {"id": "propsw-VirtualMachine-001", "kind": "VirtualMachine",
            "keys": ["virtualDisk:*|datastore"],
            "objects": [VM_A, VM_B], "wildcard": True}
    sidecar = fetch_property_unit(client, unit, str(tmp_path), EPOCH_MS,
                                  secrets=["invented-password"])
    assert [(method, path) for method, path, _ in client.calls] == [
        ("GET", f"/resources/{VM_A}/properties"), ("GET", f"/resources/{VM_B}/properties")]
    rows = _csv_rows(str(tmp_path), unit)
    # In the order the server answered, matching the answered spelling.
    assert [(row["object_id"], row["property_key"], row["value"], row["source_timestamp"])
            for row in rows] == [
        (VM_A, "virtualDisk:scsi0:0|datastore", "ds-one [REDACTED]", ""),
        (VM_A, "virtualDisk:scsi0:1|datastore", "ds-two", ""),
        (VM_A, "virtualdisk:SCSI0:2|datastore", "case-insensitive match", ""),
        (VM_B, "virtualDisk:ide:0:0|datastore", "ds-three", ""),
    ]
    # Each row carries its OWN object's request time, not a fixed stamp.
    first, second = format_timestamp(1764508800000), format_timestamp(1764508801000)
    assert [row["observed_at"] for row in rows] == [first, first, first, second]
    path = os.path.join(str(tmp_path), unit["id"] + ".csv")
    assert validate_csv_file(path, file_name="properties.csv") == 4
    assert sidecar["rows"] == 4
    assert sidecar["requests"] == 2  # the GETs the unit made
    assert sidecar["pairs"] == [
        {"object_id": VM_A, "key": "virtualDisk:*|datastore", "rows": 3},
        {"object_id": VM_B, "key": "virtualDisk:*|datastore", "rows": 1},
    ]


def test_a_wildcard_unit_fails_wholesale_and_leaves_nothing(tmp_path):
    """Rule 5: if any object's GET fails, the whole unit fails and no file
    remains; a session expiry propagates as it does for ordinary units."""
    from ops_metric_harvest.client import SessionExpiredError
    from ops_metric_harvest.oie_batch import fetch_property_unit

    class BoomClient:
        def __init__(self, error):
            self.error = error
            self.calls = 0

        def _request(self, method, path, body=None):
            self.calls += 1
            if self.calls == 2:
                raise self.error
            return {"resourceId": path.split("/")[2], "property": []}

    unit = {"id": "propsw-VirtualMachine-001", "kind": "VirtualMachine",
            "keys": ["virtualDisk:*|datastore"],
            "objects": [VM_A, VM_B], "wildcard": True}
    for error, expected in ((RuntimeError("boom"), RuntimeError),
                            (SessionExpiredError("gone", "server", 0), SessionExpiredError)):
        directory = tmp_path / f"case-{type(error).__name__}"
        directory.mkdir()
        with pytest.raises(expected):
            fetch_property_unit(BoomClient(error), unit, str(directory), EPOCH_MS)
        assert os.listdir(directory) == []
    # A malformed envelope is a failed unit too.
    client = _wildcard_client({f"/resources/{VM_A}/properties": {"nope": True}})
    directory = tmp_path / "malformed"
    directory.mkdir()
    with pytest.raises(ValueError):
        fetch_property_unit(client, {"id": "propsw-VirtualMachine-001", "kind": "VirtualMachine",
                                     "keys": ["virtualDisk:*|datastore"],
                                     "objects": [VM_A], "wildcard": True}, str(directory), EPOCH_MS)
    assert os.listdir(directory) == []


def test_build_coverage_tells_wildcard_units_returned_and_empty(tmp_path):
    """Rule 7: one property row per planned (object, wildcard key), field_key
    the wildcard as asked. A wildcard sidecar counts rows per pair: >= 1 is
    "returned", the unit done with 0 is "empty" - never "unsupported". The
    denied/failed/not-attempted/expired rules stand as they are."""
    from ops_metric_harvest.oie_batch import build_plan, build_coverage
    units_dir, statkeys_dir = tmp_path / "units", tmp_path / "run"
    units_dir.mkdir()
    plan = build_plan(_objects(VM_A, VM_B), {"VirtualMachine": ["cpu|usage_average"]},
                      EPOCH_MS, days=1,
                      property_fields={"VirtualMachine": ["virtualDisk:*|datastore"]})
    unit = plan["prop_units"][0]
    _write_prop_sidecar(str(units_dir), unit, [
        {"object_id": VM_A, "key": "virtualDisk:*|datastore", "rows": 3},
        {"object_id": VM_B, "key": "virtualDisk:*|datastore", "rows": 0},
    ])
    rows = [row for row in build_coverage(plan, str(units_dir), str(statkeys_dir), {})
            if row["field_type"] == "property"]
    assert [(row["object_id"], row["outcome"]) for row in rows] == [
        (VM_A, "returned"), (VM_B, "empty")]
    assert {row["field_key"] for row in rows} == {"virtualDisk:*|datastore"}
    # An expired unit's wildcard pairs are failed, exactly like ordinary ones.
    rows = [row for row in build_coverage(plan, str(units_dir), str(statkeys_dir),
                                          {unit["id"]: "expired"})
            if row["field_type"] == "property"]
    assert {row["outcome"] for row in rows} == {"failed"}
    assert {row["detail"] for row in rows} == {"session expired"}


def test_the_fake_answers_disk_properties_and_mangles_their_names():
    """Rule 8: the fake's GET /resources/{id}/properties carries the virtual
    disks of some VMs and none for others, and the opt-in case mangle reaches
    the answered names too, so a wildcard unit still matches them."""
    from ops_metric_harvest.oie_batch import fetch_property_unit
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        first = session.client._request("GET", "/resources/vm-0001/properties")
        second = session.client._request("GET", "/resources/vm-0002/properties")
        disks = [row["name"] for row in first["property"]
                 if row["name"].startswith("virtualDisk:")]
        assert disks == ["virtualDisk:scsi0:0|datastore", "virtualDisk:scsi0:1|datastore"]
        # The envelope echoes the object's public UUID, as the real GET does.
        assert first["resourceId"] == fixture._public_ids["vm-0001"]
        assert not [row for row in second["property"] if row["name"].startswith("virtualDisk:")]
        # A wildcard fetch through the fake: the two disks match, the rest not.
        first_id, second_id = fixture._public_ids["vm-0001"], fixture._public_ids["vm-0002"]
        unit = {"id": "propsw-VirtualMachine-001", "kind": "VirtualMachine",
                "keys": ["virtualDisk:*|datastore"],
                "objects": [first_id, second_id], "wildcard": True}
        with tempfile.TemporaryDirectory() as directory:
            sidecar = fetch_property_unit(session.client, unit, directory, EPOCH_MS)
        assert sidecar["pairs"] == [{"object_id": first_id, "key": "virtualDisk:*|datastore",
                                     "rows": 2},
                                    {"object_id": second_id, "key": "virtualDisk:*|datastore",
                                     "rows": 0}]
        # The mangle reaches the GET names: cased-up spellings still match, and
        # the rows carry the answered spelling.
        control['case_mangle'] = lambda key: key[:1].upper() + key[1:]
        with tempfile.TemporaryDirectory() as directory:
            fetch_property_unit(session.client, unit, directory, EPOCH_MS)
            rows = _csv_rows(directory, unit)
        control['case_mangle'] = None
        assert [row["property_key"] for row in rows] == [
            "VirtualDisk:scsi0:0|datastore", "VirtualDisk:scsi0:1|datastore"]


def test_run_with_a_wildcard_key_fetches_disks_and_covers_them(clustered, tmp_path, capsys,
                                                               monkeypatch):
    """Rule 9: no new CLI flag - a properties file mixing one ordinary key and
    virtualDisk:*|datastore plans both a props- and a propsw- unit; the
    wildcard unit's rows are exactly the disks the estate holds, and coverage
    returns the wildcard pair for the VM with disks and finds the others
    empty."""
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_csv import validate_csv_file
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\n'
                     'VirtualMachine,summary|hostname,virtualDisk:*|datastore\n')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--properties', props])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    run = out / 'harvest.run'
    with open(run / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    by_id = {unit['id']: unit for unit in plan['prop_units']}
    assert by_id['props-VirtualMachine-001']['keys'] == ['summary|hostname']
    assert 'wildcard' not in by_id['props-VirtualMachine-001']
    wild = by_id['propsw-VirtualMachine-001']
    assert wild['wildcard'] is True and wild['keys'] == ['virtualDisk:*|datastore']
    # The wildcard unit's rows: exactly the disks the estate holds for one VM.
    disk_rows = _csv_rows(str(run / 'units'), wild)
    disk_vm = fixture._public_ids['vm-3001']
    assert [(row['object_id'], row['property_key'], row['value'], row['source_timestamp'])
            for row in disk_rows] == [
        (disk_vm, 'virtualDisk:scsi0:0|datastore', 'ds-harbor-31', ''),
        (disk_vm, 'virtualDisk:scsi0:1|datastore', 'ds-harbor-32', ''),
    ]
    # Coverage: the wildcard pair returns for the VM with disks and is empty
    # for every other VM in scope; the ordinary key returns everywhere.
    with open(run / 'coverage.csv', newline='', encoding='utf-8') as handle:
        coverage = list(csv.DictReader(handle))
    wild_rows = [row for row in coverage
                 if row['field_type'] == 'property' and row['field_key'] == 'virtualDisk:*|datastore']
    outcomes = {row['object_id']: row['outcome'] for row in wild_rows}
    assert outcomes[disk_vm] == 'returned'
    assert set(outcomes.values()) == {'returned', 'empty'} and len(outcomes) > 2
    assert {row['outcome'] for row in coverage
            if row['field_type'] == 'property' and row['field_key'] == 'summary|hostname'} == {
        'returned'}
    # Every unit file validates.
    for unit in plan['prop_units']:
        assert validate_csv_file(os.path.join(str(run / 'units'), unit['id'] + '.csv'),
                                 file_name='properties.csv') >= 0


def test_a_wildcard_unit_redacts_a_held_secret_from_an_answered_name(tmp_path):
    """Finding 1: a held credential inside an answered property NAME is
    redacted before anything is written - the row's property_key carries
    [REDACTED], the name still matches its wildcard, and the count stands."""
    from ops_metric_harvest.oie_batch import fetch_property_unit
    answers = {
        f"/resources/{VM_A}/properties": {"resourceId": VM_A, "property": [
            {"name": "virtualDisk:invented-password|datastore", "value": "ds-one"},
        ]},
    }
    client = _wildcard_client(answers)
    unit = {"id": "propsw-VirtualMachine-001", "kind": "VirtualMachine",
            "keys": ["virtualDisk:*|datastore"], "objects": [VM_A], "wildcard": True}
    sidecar = fetch_property_unit(client, unit, str(tmp_path), EPOCH_MS,
                                  secrets=["invented-password"])
    rows = _csv_rows(str(tmp_path), unit)
    assert [(row["property_key"], row["value"]) for row in rows] == [
        ("virtualDisk:[REDACTED]|datastore", "ds-one")]
    assert "invented-password" not in open(os.path.join(str(tmp_path), unit["id"] + ".csv"),
                                           encoding="utf-8").read()
    assert sidecar["pairs"][0]["rows"] == 1


def test_one_answered_property_writes_at_most_one_row(tmp_path):
    """Finding 2: with two wildcard keys that differ only by case, one
    answered property writes ONE row, however many keys it matches; each
    matching key still counts it in the sidecar."""
    from ops_metric_harvest.oie_batch import fetch_property_unit
    answers = {
        f"/resources/{VM_A}/properties": {"resourceId": VM_A, "property": [
            {"name": "virtualDisk:scsi0:0|datastore", "value": "ds-one"},
        ]},
    }
    client = _wildcard_client(answers)
    unit = {"id": "propsw-VirtualMachine-001", "kind": "VirtualMachine",
            "keys": ["virtualDisk:*|datastore", "VIRTUALDISK:*|DATASTORE"],
            "objects": [VM_A], "wildcard": True}
    sidecar = fetch_property_unit(client, unit, str(tmp_path), EPOCH_MS)
    rows = _csv_rows(str(tmp_path), unit)
    assert [(row["property_key"], row["value"]) for row in rows] == [
        ("virtualDisk:scsi0:0|datastore", "ds-one")]
    assert sidecar["rows"] == 1
    assert sidecar["pairs"] == [
        {"object_id": VM_A, "key": "virtualDisk:*|datastore", "rows": 1},
        {"object_id": VM_A, "key": "VIRTUALDISK:*|DATASTORE", "rows": 1},
    ]


def test_a_wildcard_answer_naming_another_object_fails_the_unit(tmp_path):
    """Finding 3: a GET for object A whose answer carries object B's
    resourceId fails the unit before anything is written - B's disks never
    land under A."""
    from ops_metric_harvest.oie_batch import fetch_property_unit
    answers = {
        f"/resources/{VM_A}/properties": {"resourceId": VM_B, "property": [
            {"name": "virtualDisk:scsi0:0|datastore", "value": "ds-one"},
        ]},
        f"/resources/{VM_B}/properties": {"resourceId": VM_B, "property": []},
    }
    unit = {"id": "propsw-VirtualMachine-001", "kind": "VirtualMachine",
            "keys": ["virtualDisk:*|datastore"], "objects": [VM_A, VM_B], "wildcard": True}
    directory = tmp_path / "units"
    directory.mkdir()
    with pytest.raises(ValueError):
        fetch_property_unit(_wildcard_client(answers), unit, str(directory), EPOCH_MS)
    assert os.listdir(directory) == []
    # An answer without a resourceId is accepted: the endpoint carries one,
    # but its absence is not a mismatch.
    client = _wildcard_client({f"/resources/{VM_A}/properties": {"property": [
        {"name": "virtualDisk:scsi0:0|datastore", "value": "ds-one"}]}})
    unit_one = dict(unit, objects=[VM_A])
    sidecar = fetch_property_unit(client, unit_one, str(directory), EPOCH_MS)
    assert sidecar["rows"] == 1


@pytest.mark.parametrize("key", [":*|x", "g:*|", "g:*|a:*|b",
                                 # A star is legal ONLY as the whole instance.
                                 "group:*", "*|leaf", "group:*:*|leaf",
                                 "group:x*|leaf", "group:*|le*"])
def test_build_plan_refuses_a_malformed_wildcard_key(key):
    """Finding 4: a wildcard key is valid only as group:*|leaf - exactly one
    ":*|", a non-empty group and a non-empty leaf. Follow-up: a star in ANY
    other position is refused too. build_plan raises ValueError naming the
    key otherwise."""
    with pytest.raises(ValueError) as caught:
        build_plan(_objects("a"), {"VirtualMachine": ["cpu|usage_average"]}, EPOCH_MS, days=1,
                   property_fields={"VirtualMachine": [key]})
    assert key in str(caught.value)


@pytest.mark.parametrize("key", ["group:x|leaf", "sys|uptime", "g::|x", "a|b|c"])
def test_a_key_with_no_star_is_untouched(key):
    """The follow-up changes nothing for keys with no star: they pass."""
    from ops_metric_harvest.oie_batch import check_wildcard_key
    check_wildcard_key(key)


@pytest.mark.parametrize("key", [":*|x", "group:*", "*|leaf", "group:*:*|leaf",
                                 "group:x*|leaf", "group:*|le*"])
def test_run_reports_a_malformed_wildcard_key_before_any_request(clustered, tmp_path, capsys,
                                                                 monkeypatch, key):
    """Finding 4 + follow-up: run reports the malformed wildcard as a one-line
    usage error before any request goes out and before the folder exists."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    props = os.path.join(str(tmp_path), 'properties.csv')
    with open(props, 'w', encoding='utf-8') as handle:
        handle.write('ResourceKind,propertyKeys\nVirtualMachine,' + key + '\n')
    mark = len(calls)
    out = tmp_path / 'harvest'
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--properties', props])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() and '\n' not in captured.err.strip()
    assert key in captured.err
    assert len(calls) == mark
    assert not out.exists()


def test_a_run_that_fails_before_the_first_unit_does_not_block_the_retry(clustered, tmp_path,
                                                                         capsys, monkeypatch):
    """Follow-up 2: a failed sign-in leaves a FAILED provenance record and NO
    run folder; the next run with the same --out and the right password runs
    to the end."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # The wrong password: the token request answers 401, nothing is fetched.
    control['failure'] = ('/auth/token/acquire', 401, 'Unauthorized')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    control['failure'] = None
    captured = capsys.readouterr()
    assert code == 1, captured.out
    provenance = json.loads((out / 'harvest.provenance.json').read_text(encoding='utf-8'))
    assert provenance['scope_status'] == 'FAILED'
    # No run folder was created: nothing blocks the retry.
    assert not (out / 'harvest.run').exists()
    # The same command with the right password runs to the end.
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert (out / 'harvest.run' / 'plan.json').exists()


def test_an_existing_run_folder_is_refused_even_beside_a_failed_record(clustered, tmp_path,
                                                                       capsys, monkeypatch):
    """A FAILED record - this run's or another's - never licenses deleting
    the run folder. An existing STEM.run always refuses the run and is left
    untouched, before any request."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    out = tmp_path / 'harvest'
    out.mkdir()
    (out / 'harvest.provenance.json').write_text(json.dumps({"scope_status": "FAILED",
                                                              "scope_details": ["sign-in failed"]}),
                                                 encoding='utf-8')
    leftover = out / 'harvest.run' / 'units'
    leftover.mkdir(parents=True)
    (leftover / 'stale.json').write_text('{}', encoding='utf-8')
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 1
    assert 'harvest.run already exists' in captured.err
    assert (leftover / 'stale.json').read_text(encoding='utf-8') == '{}'
    assert len(calls) == mark  # refused before any request went out


# ---------------------------------------------------------------------------
# Packaging the finished run into the deliverable ZIP.
# ---------------------------------------------------------------------------


def _run_layout(tmp_path, *, rel_rows=(), root_rows=(), unit_files=(), provenance=True):
    """A finished run on disk: OUT with the crosswalk and provenance, and
    STEM.run holding the scope files and the units."""
    out = tmp_path / "out"
    out.mkdir()
    run_dir = out / "harvest.run"
    (run_dir / "units").mkdir(parents=True)
    scope_dir = run_dir / "scope"
    scope_dir.mkdir()
    with open(scope_dir / "relationships.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["parent_id", "child_id", "observed_at"])
        writer.writerows(rel_rows)
    with open(scope_dir / "roots.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["root_id", "object_id", "depth", "via_unexported"])
        writer.writerows(root_rows)
    if provenance:
        with open(out / "harvest.provenance.json", "w", encoding="utf-8") as handle:
            json.dump({"scope_status": "COMPLETE"}, handle)
    for unit_id, rows, sidecar in unit_files:
        with open(run_dir / "units" / (unit_id + ".csv"), "w", encoding="utf-8") as handle:
            handle.write(rows)
        with open(run_dir / "units" / (unit_id + ".json"), "w", encoding="utf-8") as handle:
            json.dump(sidecar, handle)
    return out, run_dir


def test_package_run_makes_the_zip_and_needs_no_client(tmp_path):
    """Rule 1: package_run makes the deliverable ZIP through the existing
    ExportWriter and takes no client - it cannot make a network request.
    run calls it after the coverage is written."""
    from ops_metric_harvest.oie_batch import package_run
    out, _run_dir = _run_layout(tmp_path)
    plan = {"units": [], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    result = package_run(str(out), "harvest", plan, prepared, [], [])
    assert result.status == "COMPLETE" and result.packaged
    assert result.path == os.path.join(str(out), "harvest.zip")
    assert os.path.exists(result.path)
    # The run folder and its scope files stay after the ZIP is out.
    assert (out / "harvest.run").is_dir()
    assert (out / "harvest.run" / "scope" / "relationships.csv").exists()
    assert (out / "harvest.run" / "scope" / "roots.csv").exists()


def test_the_manifest_carries_the_run_info(tmp_path):
    """Rule 2: run_info carries the server, the tool version, the days, the
    cluster selectors and the plan's unit counts, and passes the writer's
    secret check (the manifest exists at all)."""
    import zipfile
    from ops_metric_harvest.oie_batch import package_run
    from ops_metric_harvest.version import __version__
    out, _run_dir = _run_layout(tmp_path)
    plan = {"units": [{"id": "metrics-2025-11-29-VirtualMachine-001"}],
            "prop_units": [{"id": "props-VirtualMachine-001"}, {"id": "propsw-VirtualMachine-001"}],
            "days": 3, "server": "https://vc-harbor.example", "tool_version": __version__}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    result = package_run(str(out), "harvest", plan, prepared, ["vc-harbor-01/Quay-A"], [])
    with zipfile.ZipFile(result.path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["server"] == "https://vc-harbor.example"
    assert manifest["tool_version"] == __version__
    assert manifest["days"] == 3
    assert manifest["clusters"] == ["vc-harbor-01/Quay-A"]
    assert manifest["metric_units"] == 1
    assert manifest["property_units"] == 2


def test_the_package_records_how_many_sign_ins_the_run_needed(tmp_path):
    """Rule 9: sign_ins rides in the manifest's run_info and into the run's
    provenance record; a run that never re-signed in still records 1, and a
    package without the count records no key at all."""
    import zipfile
    from ops_metric_harvest.oie_batch import package_run
    out, _run_dir = _run_layout(tmp_path)
    plan = {"units": [], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    result = package_run(str(out), "harvest", plan, prepared, [], [], sign_ins=2)
    with zipfile.ZipFile(result.path) as archive:
        assert json.loads(archive.read("manifest.json"))["sign_ins"] == 2
    with open(out / "harvest.provenance.json", encoding="utf-8") as handle:
        assert json.load(handle)["sign_ins"] == 2
    # A run with no re-sign-in records the one sign-in it did make.
    second = tmp_path / "second"
    second.mkdir()
    other, _other_dir = _run_layout(second, provenance=False)
    (other / "harvest.provenance.json").write_text('{"scope_status": "COMPLETE"}',
                                                   encoding="utf-8")
    result = package_run(str(other), "harvest", plan, prepared, [], [], sign_ins=1)
    with zipfile.ZipFile(result.path) as archive:
        assert json.loads(archive.read("manifest.json"))["sign_ins"] == 1
    with open(other / "harvest.provenance.json", encoding="utf-8") as handle:
        assert json.load(handle)["sign_ins"] == 1


def test_the_redactor_redacts_dictionary_keys_as_well_as_values():
    """Finding 1: a secret reflected in a structured answer's dictionary KEYS
    is redacted too - the review's case wrote the password and both tokens
    into a unit CSV and the ZIP through property keys."""
    from ops_metric_harvest.oie_batch import redact_secrets
    secrets = ['invented-password', 'first-invented-token', 'second-invented-token']
    redacted = redact_secrets({
        'invented-password': {'second-invented-token': 'value invented-password'},
        'plain': [{'invented-password': 1, 'ok': 'x'}],
    }, secrets)
    assert redacted == {'[REDACTED]': {'[REDACTED]': 'value [REDACTED]'},
                        'plain': [{'[REDACTED]': 1, 'ok': 'x'}]}


def _metric_unit_row(object_id, key="cpu|usage_average", value=1.0):
    return {"pass": 1, "object_id": object_id, "stat_key": key, "base_key": key.split("|")[0],
            "timestamp": "2025-11-29T00:00:00.000Z", "value": value, "rollup": "AVG"}


def _write_unit_file(directory, unit_id, file_name, rows):
    """One real unit file with its sidecar: rows in, digest out."""
    from ops_metric_harvest.oie_csv import TableWriter
    writer = TableWriter(file_name, os.path.join(directory, unit_id + ".csv"))
    for row in rows:
        writer.write(**row)
    digest = writer.close()
    with open(os.path.join(directory, unit_id + ".json"), "w", encoding="utf-8") as handle:
        json.dump({"rows": writer.rows, "sha256": digest, "pairs": []}, handle)
    return digest


def test_package_run_imports_unit_fragments_in_plan_order(tmp_path):
    """Rule 3: metric and property rows enter through append_table, one call
    per unit that has a sidecar, in plan order, with the sidecar's rows and
    sha256. A unit without a sidecar contributes nothing."""
    import zipfile
    from ops_metric_harvest.oie_batch import package_run
    out, run_dir = _run_layout(tmp_path)
    units = run_dir / "units"
    _write_unit_file(str(units), "metrics-001", "metrics.csv",
                     [_metric_unit_row(VM_A), _metric_unit_row(VM_B)])
    _write_unit_file(str(units), "metrics-002", "metrics.csv", [_metric_unit_row(VM_A, value=2.0)])
    _write_unit_file(str(units), "props-001", "properties.csv",
                     [{"pass": 1, "object_id": VM_A, "property_key": "summary|hostname",
                       "value": "web-01.harbor.example", "source_type": "string",
                       "observed_at": "2025-11-29T00:00:00.000Z"}])
    # A unit with no sidecar on disk contributes nothing at all.
    plan = {"units": [{"id": "metrics-001"}, {"id": "metrics-missing"}, {"id": "metrics-002"}],
            "prop_units": [{"id": "props-001"}], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    result = package_run(str(out), "harvest", plan, prepared, [], [])
    with zipfile.ZipFile(result.path) as archive:
        metrics = archive.read("metrics.csv").decode("utf-8").splitlines()
        props = archive.read("properties.csv").decode("utf-8").splitlines()
    # Header + 3 metric rows in plan order, header + 1 property row.
    assert len(metrics) == 4 and len(props) == 2
    assert [line.split(",")[1] for line in metrics[1:]] == [VM_A, VM_B, VM_A]
    assert manifest_rows(result.path)["metrics.csv"] == 3
    assert manifest_rows(result.path)["properties.csv"] == 1


def manifest_rows(zip_path):
    import zipfile
    with zipfile.ZipFile(zip_path) as archive:
        return {name: entry["rows"] for name, entry in json.loads(archive.read("manifest.json"))["files"].items()}


def test_package_run_fails_naming_a_unit_whose_fragment_does_not_match(tmp_path):
    """Rule 3: a unit CSV whose hash does not match its sidecar fails the
    packaging with an error naming the unit; no ZIP is published."""
    from ops_metric_harvest.oie_batch import package_run
    out, run_dir = _run_layout(tmp_path)
    units = run_dir / "units"
    _write_unit_file(str(units), "metrics-001", "metrics.csv", [_metric_unit_row(VM_A)])
    # Tamper: one byte of the fragment changes behind its sidecar's back.
    path = units / "metrics-001.csv"
    path.write_bytes(path.read_bytes().replace(b"1.0", b"9.9"))
    plan = {"units": [{"id": "metrics-001"}], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    with pytest.raises(ValueError) as caught:
        package_run(str(out), "harvest", plan, prepared, [], [])
    assert "metrics-001" in str(caught.value)
    assert "\n" not in str(caught.value)
    assert not (out / "harvest.zip").exists()
    assert not (out / "harvest-PARTIAL.zip").exists()


def test_the_package_carries_the_scope_rows_from_the_run_folder(tmp_path):
    """Rule 4: the relationships and roots rows read back from the run
    folder's scope files are typed the way the writer requires (depth an
    int, the flag an int) and the ZIP rows equal the scope files' rows."""
    import zipfile
    from ops_metric_harvest.oie_batch import package_run
    out, run_dir = _run_layout(
        tmp_path,
        rel_rows=[("22222222-2222-2222-2222-222222222222",
                   "33333333-3333-3333-3333-333333333333",
                   "2025-11-29T00:00:00.000Z")],
        root_rows=[("11111111-1111-1111-1111-111111111111",
                    "44444444-4444-4444-4444-444444444444", "0", "0")])
    scope_rel = (run_dir / "scope" / "relationships.csv").read_text(encoding="utf-8").splitlines()
    scope_roots = (run_dir / "scope" / "roots.csv").read_text(encoding="utf-8").splitlines()
    plan = {"units": [], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    result = package_run(str(out), "harvest", plan, prepared, [], [])
    with zipfile.ZipFile(result.path) as archive:
        rel = archive.read("relationships.csv").decode("utf-8").splitlines()
        roots = archive.read("roots.csv").decode("utf-8").splitlines()
    assert rel == scope_rel
    assert roots == scope_roots


def test_the_package_carries_one_object_row_per_kept_object(tmp_path):
    """Rule 5: objects.csv holds one row per scope object_details object,
    typed the way the writer requires."""
    import zipfile
    from ops_metric_harvest.oie_batch import package_run
    out, _run_dir = _run_layout(tmp_path)
    details = [{"id": VM_A, "name": "web-01.harbor.example",
                "adapter_kind": "VirtualMachine", "kind": "VirtualMachine"},
               {"id": VM_B, "name": "db-01.harbor.example",
                "adapter_kind": "VirtualMachine", "kind": "VirtualMachine"}]
    plan = {"units": [], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": details, "omitted_kinds": []}
    result = package_run(str(out), "harvest", plan, prepared, [], [])
    with zipfile.ZipFile(result.path) as archive:
        rows = archive.read("objects.csv").decode("utf-8").splitlines()
    assert manifest_rows(result.path)["objects.csv"] == 2
    ids = [line.split(",")[0] for line in rows[1:]]
    assert ids == [VM_A, VM_B]
    assert any("web-01.harbor.example" in line for line in rows)


def _coverage_row(object_id, key, outcome="returned", **extra):
    row = {"pass": 1, "object_id": object_id, "field_type": "metric",
           "field_key": key, "outcome": outcome,
           "requested_rollup": "AVG"}
    row.update(extra)
    return row


def test_the_package_coverage_equals_the_run_coverage(tmp_path):
    """Rule 6: the coverage rows go through writer.coverage, and the ZIP's
    coverage.csv holds the same rows the run wrote to STEM.run/coverage.csv."""
    import zipfile
    from ops_metric_harvest.oie_csv import TableWriter
    from ops_metric_harvest.oie_batch import package_run
    out, run_dir = _run_layout(tmp_path)
    rows = [_coverage_row(VM_A, "cpu|usage_average", samples=3,
                          first_timestamp="2025-11-29T00:00:00.000Z",
                          last_timestamp="2025-11-29T23:59:00.000Z"),
            _coverage_row(VM_B, "cpu|usage_average", outcome="unsupported")]
    # The loose run coverage, written the way the run writes it.
    loose = TableWriter("coverage.csv", os.path.join(str(run_dir), "coverage.csv"))
    for row in rows:
        loose.write(**row)
    loose.close()
    plan = {"units": [], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    result = package_run(str(out), "harvest", plan, prepared, [], rows)
    with zipfile.ZipFile(result.path) as archive:
        zipped = archive.read("coverage.csv").decode("utf-8").splitlines()
    with open(os.path.join(str(run_dir), "coverage.csv"), encoding="utf-8") as handle:
        written = handle.read().splitlines()
    assert zipped == written
    assert manifest_rows(result.path)["coverage.csv"] == 2


def test_the_package_records_the_scope_exactly_once(tmp_path, monkeypatch):
    """Rule 7: writer.scope is called exactly once with the scope status,
    the failed-cluster details and the kinds walked through but not kept."""
    from ops_metric_harvest import oie_export
    from ops_metric_harvest.oie_batch import package_run
    calls = []
    real_scope = oie_export.ExportWriter.scope

    def spy(self, status, details, omitted_kinds=()):
        calls.append((status, list(details), list(omitted_kinds)))
        return real_scope(self, status, details, omitted_kinds)

    monkeypatch.setattr(oie_export.ExportWriter, "scope", spy)
    out, _run_dir = _run_layout(tmp_path)
    prepared = {"scope_status": "COMPLETE",
                "scope_details": ["Relationship query failed: "
                                  "11111111-1111-4111-8111-111111111111 (hosts, boom)"],
                "failed_clusters": ["vc-harbor-01/Quay-A"],
                "object_details": [], "omitted_kinds": ["Datastore/datastore at depth 1: 3"]}
    plan = {"units": [], "prop_units": [], "days": 1}
    package_run(str(out), "harvest", plan, prepared, [], [])
    assert len(calls) == 1
    status, details, omitted = calls[0]
    assert status == "COMPLETE"
    assert any("Relationship query failed" in d for d in details)
    assert any("vc-harbor-01/Quay-A" in d for d in details)
    assert omitted == ["Datastore/datastore at depth 1: 3"]


def _prepared(**over):
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    prepared.update(over)
    return prepared


def test_a_failed_coverage_row_makes_the_package_partial(tmp_path):
    """Rule 8: PARTIAL when any coverage row is failed or denied, or the scope
    is not COMPLETE; COMPLETE otherwise."""
    from ops_metric_harvest.oie_batch import package_run
    out, _run_dir = _run_layout(tmp_path)
    plan = {"units": [], "prop_units": [], "days": 1}
    rows = [_coverage_row(VM_A, "cpu|usage_average"),
            _coverage_row(VM_B, "cpu|usage_average", outcome="failed", detail="boom")]
    result = package_run(str(out), "harvest", plan, _prepared(), [], rows)
    assert result.status == "PARTIAL"
    assert result.path == os.path.join(str(out), "harvest-PARTIAL.zip")

    other = tmp_path / "second"
    (other / "harvest.run" / "units").mkdir(parents=True)
    (other / "harvest.run" / "scope").mkdir()
    with open(other / "harvest.run" / "scope" / "relationships.csv", "w", newline="",
              encoding="utf-8") as handle:
        handle.write("parent_id,child_id,observed_at\n")
    with open(other / "harvest.run" / "scope" / "roots.csv", "w", newline="",
              encoding="utf-8") as handle:
        handle.write("root_id,object_id,depth,via_unexported\n")
    result2 = package_run(str(other), "harvest", plan, _prepared(scope_status="PARTIAL"), [],
                          [_coverage_row(VM_A, "cpu|usage_average")])
    assert result2.status == "PARTIAL"


def test_the_fragment_digest_is_computed_in_chunks(tmp_path, monkeypatch):
    """Finding 7: the sidecar digest is computed in bounded reads, never by
    pulling the whole fragment into memory."""
    import builtins
    import hashlib
    from ops_metric_harvest.oie_batch import _check_fragment
    fragment = tmp_path / "unit.csv"
    body = "header\n" + ("x" * 200000)
    fragment.write_text(body, encoding="utf-8")
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()

    real_open = builtins.open
    reads = []

    class Tracked:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            reads.append(size)
            return self._handle.read(size)

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *args):
            return self._handle.__exit__(*args)

    def watching_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        return Tracked(handle) if mode == "rb" else handle

    monkeypatch.setattr(builtins, "open", watching_open)
    _check_fragment(str(fragment), "unit-001", {"sha256": digest})
    assert reads  # the fragment was read
    assert all(size > 0 and size <= 65536 for size in reads), reads


def test_a_refused_fragment_names_the_unit(tmp_path):
    """Finding 7: when the writer refuses a fragment - a header that is not
    the contract's - the error names the unit, not just the table."""
    from ops_metric_harvest.oie_batch import package_run
    unit_id = "metrics-2025-11-29-VirtualMachine-001"
    body = "wrong,header\nrow,row\n"
    sidecar = {"rows": 1, "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}
    out, _run_dir = _run_layout(tmp_path, unit_files=[(unit_id, body, sidecar)])
    plan = {"units": [{"id": unit_id}], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    with pytest.raises(ValueError) as excinfo:
        package_run(str(out), "harvest", plan, prepared, [], [])
    assert unit_id in str(excinfo.value)


def test_a_failed_provenance_update_leaves_the_old_record_whole(tmp_path, monkeypatch):
    """Finding 4: the provenance update goes to a temp file and is renamed
    over the old record, so a write that fails part-way leaves the old
    provenance whole and no temp file behind."""
    from ops_metric_harvest import oie_batch
    out, _run_dir = _run_layout(tmp_path, provenance=False)
    old = {"scope_status": "COMPLETE", "selectors": ["vc-harbor-01/Quay-A"]}
    with open(out / "harvest.provenance.json", "w", encoding="utf-8") as handle:
        json.dump(old, handle)

    def no_replace(*args, **kwargs):
        raise OSError("the disk is full")

    monkeypatch.setattr(oie_batch.os, "replace", no_replace)
    plan = {"units": [], "prop_units": [], "days": 1}
    prepared = {"scope_status": "COMPLETE", "scope_details": [], "failed_clusters": [],
                "object_details": [], "omitted_kinds": []}
    with pytest.raises(OSError):
        oie_batch.package_run(str(out), "harvest", plan, prepared, [], [])
    with open(out / "harvest.provenance.json", encoding="utf-8") as handle:
        assert json.load(handle) == old
    assert sorted(os.listdir(out)) == ["harvest.provenance.json", "harvest.run", "harvest.zip"]


def test_the_package_records_when_the_session_expired(tmp_path):
    """Rule 8: units stopped on expiry say so - the read-me and the manifest
    carry stopped_because 'the session expired'."""
    import zipfile
    from ops_metric_harvest.oie_batch import package_run
    out, _run_dir = _run_layout(tmp_path)
    plan = {"units": [], "prop_units": [], "days": 1}
    result = package_run(str(out), "harvest", plan, _prepared(), [],
                         [_coverage_row(VM_A, "cpu|usage_average"),
                          _coverage_row(VM_B, "cpu|usage_average", outcome="failed",
                                        detail="session expired")],
                         expired=True)
    assert result.status == "PARTIAL"
    with zipfile.ZipFile(result.path) as archive:
        readme = archive.read("README.txt").decode("utf-8")
        manifest = json.loads(archive.read("manifest.json"))
    assert "the session expired" in readme
    assert manifest.get("stopped_because") == "the session expired"


def test_publishing_the_package_keeps_the_scope_files_in_the_run_folder(tmp_path):
    """Rule 9 as revised: the scope files live in STEM.run/scope from the
    walk onward and packaging does not delete them; the crosswalk, the
    provenance record and the whole run folder stay, and the provenance
    gains the ZIP's file name and status."""
    from ops_metric_harvest.oie_batch import package_run
    out, run_dir = _run_layout(tmp_path,
                               rel_rows=[("22222222-2222-2222-2222-222222222222",
                                          "33333333-3333-3333-3333-333333333333",
                                          "2025-11-29T00:00:00.000Z")])
    with open(out / "harvest.vm-crosswalk.csv", "w", encoding="utf-8") as handle:
        handle.write("vcenter_name\n")
    with open(out / "harvest.provenance.json", "w", encoding="utf-8") as handle:
        json.dump({"scope_status": "COMPLETE", "selectors": ["vc-harbor-01/Quay-A"]}, handle)
    plan = {"units": [], "prop_units": [], "days": 1}
    package_run(str(out), "harvest", plan, _prepared(), [], [])
    assert (run_dir / "scope" / "relationships.csv").exists()
    assert (run_dir / "scope" / "roots.csv").exists()
    assert (out / "harvest.vm-crosswalk.csv").exists()
    assert (out / "harvest.provenance.json").exists()
    assert (run_dir / "units").is_dir()
    with open(out / "harvest.provenance.json", encoding="utf-8") as handle:
        provenance = json.load(handle)
    assert provenance["selectors"] == ["vc-harbor-01/Quay-A"]
    assert provenance["zip_file"] == "harvest.zip"
    assert provenance["zip_status"] == "COMPLETE"


def test_two_runs_in_one_out_never_touch_each_other(clustered, tmp_path, capsys,
                                                    monkeypatch):
    """LIVE DEFECT: runs with different --name in one --out must not touch
    each other. Run A completes; run B with another name and the wrong
    password fails at sign-in; every byte run A left is unchanged, and the
    failure record names run B."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert (out / 'harvest.provenance.json').exists()
    assert (out / 'harvest.vm-crosswalk.csv').exists()

    def snapshot():
        state = {}
        for root, _dirs, files in os.walk(out):
            for name in sorted(files):
                path = os.path.join(root, name)
                state[os.path.relpath(path, out)] = open(path, 'rb').read()
        return state

    before = snapshot()
    # Run B: a different name, the wrong password. It fails at sign-in.
    control['failure'] = ('/auth/token/acquire', 401, 'Unauthorized')
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD + '-wrong')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'other'])
    control['failure'] = None
    captured = capsys.readouterr()
    assert code == 1, captured.out
    assert (out / 'other.provenance.json').exists()  # the failure names run B
    assert not (out / 'other.run').exists()
    after = snapshot()
    # Every file run A left is byte-identical; run B added only its own record.
    assert {name: after[name] for name in before} == before
    assert set(after) - set(before) == {'other.provenance.json'}


def test_a_refused_stem_is_a_usage_error_before_sign_in(clustered, tmp_path, capsys,
                                                        monkeypatch):
    """Finding 10: the stem the writer's rule refuses never reaches sign-in;
    the run dies with the writer's own one-line reason."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', '../evil'])
    captured = capsys.readouterr()
    assert code == 1
    assert "stem '../evil': use letters, digits, dot, dash, underscore and space only" \
        in captured.err
    assert calls[mark:] == []  # refused before sign-in
    assert not (tmp_path / 'harvest').exists()


def test_a_dangling_symlink_named_like_the_zip_refuses_the_run(clustered, tmp_path,
                                                               capsys, monkeypatch):
    """Finding 6: a dangling symlink named STEM.zip still names the path the
    package would publish over; the preflight uses lexists and refuses
    before sign-in."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    out = tmp_path / 'harvest'
    out.mkdir()
    (out / 'harvest.zip').symlink_to(tmp_path / 'nowhere')
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 1
    assert 'harvest.zip already exists' in captured.err
    assert calls[mark:] == []  # refused before sign-in
    assert (out / 'harvest.zip').is_symlink()


def test_an_unfinished_package_folder_stops_the_run_before_sign_in(clustered, tmp_path,
                                                                   capsys, monkeypatch):
    """Rule 10: an existing OUT/STEM.zip, the PARTIAL or CANCELLED ZIP, or
    the writer's unfinished work folder STEM.incomplete is a usage error
    naming the path - before sign-in, never an overwrite."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    out = tmp_path / 'harvest'
    out.mkdir()
    (out / 'harvest.incomplete').mkdir()
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '2', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 1
    assert 'harvest.incomplete' in captured.err
    # No request reached the server: the refusal comes before sign-in.
    assert calls[mark:] == []


def test_a_packaging_raise_is_a_one_line_cause_and_leaves_the_run_intact(clustered, tmp_path,
                                                                         capsys, monkeypatch):
    """Rule 11: a packaging raise is one line on stderr, exit 1, and the run
    folder stays exactly as it was."""
    from ops_metric_harvest import cli, oie_batch
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)

    def boom(*args, **kwargs):
        raise ValueError('the disk is full\nand then some more')

    monkeypatch.setattr(oie_batch, 'package_run', boom)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() == 'the disk is full'
    run_dir = out / 'harvest.run'
    assert (run_dir / 'plan.json').exists()
    assert (run_dir / 'coverage.csv').exists()
    assert (run_dir / 'units').is_dir()
    assert not (out / 'harvest.zip').exists()


def test_a_packaging_raise_without_a_message_still_prints_one_line(clustered, tmp_path,
                                                                   capsys, monkeypatch):
    """Finding 8: a packaging exception whose message is empty must still be
    one line on stderr - the exception's class name - and exit 1."""
    from ops_metric_harvest import cli, oie_batch
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)

    def boom(*args, **kwargs):
        raise RuntimeError()

    monkeypatch.setattr(oie_batch, 'package_run', boom)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() == 'RuntimeError'


def test_the_run_publishes_a_validated_zip(clustered, tmp_path, capsys, monkeypatch):
    """Rule 13: the e2e package - open the ZIP, check its file list, validate
    every CSV inside, the metric rows equal the sum of the unit sidecars, and
    the ZIP comment carries the status."""
    import time
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_csv import validate_csv_file
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # Pin the run window to the fixture epoch, or the days-old samples fall
    # outside the window and the ZIP carries no metric rows at all.
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '2', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        assert archive.comment == b'oie-csv/1.0 COMPLETE'
        names = set(archive.namelist())
        assert names == {'README.txt', 'manifest.json', 'metrics.csv', 'relationships.csv',
                         'roots.csv', 'objects.csv', 'coverage.csv'}
        extract = tmp_path / 'extracted'
        archive.extractall(extract)
        rows_total = 0
        for name in sorted(n for n in names if n.endswith('.csv')):
            rows_total += validate_csv_file(str(extract / name), file_name=name)
        with open(out / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
            plan = json.load(handle)
        sidecar_rows = 0
        for unit in plan['units']:
            with open(out / 'harvest.run' / 'units' / (unit['id'] + '.json'),
                      encoding='utf-8') as handle:
                sidecar_rows += json.load(handle)['rows']
    assert rows_total > 0
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        metrics = archive.read('metrics.csv').decode('utf-8').splitlines()
    # The pinned window holds the fixture's samples: the package carries real
    # metric rows, not an empty metrics.csv.
    assert len(metrics) - 1 > 0
    assert len(metrics) - 1 == sidecar_rows


def test_the_package_fills_what_the_walk_already_holds(clustered, tmp_path, capsys,
                                                       monkeypatch):
    """Finding 12: objects.csv marks the selected clusters picked and every
    other kept object found_under, and fills source, identifiers and
    data_status from the payloads the walk already holds - no new request."""
    import csv
    import io
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        rows = list(csv.DictReader(io.StringIO(archive.read("objects.csv").decode("utf-8"))))
    by_name = {row["name"]: row for row in rows}
    # The selected cluster is the walk's chosen root: picked. Everything the
    # walk found under it: found_under.
    assert by_name["Quay-A"]["selected_as"] == "picked"
    assert by_name["esx-harbor-11"]["selected_as"] == "found_under"
    assert by_name["web-31"]["selected_as"] == "found_under"
    # The vCenter that reports on the object, from its status entry.
    assert by_name["web-31"]["source_name"] == "vc-harbor-01"
    assert by_name["web-31"]["source_id"]
    # The status the walk's own payload holds. web-32 has one reporting
    # adapter; web-31 answers through two (SAN first, VMWARE second) and its
    # join says so.
    assert by_name["web-32"]["data_status"] == "DATA_RECEIVING"
    assert by_name["web-31"]["data_status"] == "DATA_RECEIVING, DATA_RECEIVING"
    # The vCenter identifiers, from the walk's own payload.
    assert "VMEntityObjectID" in by_name["web-31"]["identifiers"]
    assert "VMEntityVCID" in by_name["web-31"]["identifiers"]
    # kind_name stays empty: the walk never fetched kind names and packaging
    # makes no new request to fill it (documented in PR-BODY.md).
    assert all(row["kind_name"] == "" for row in rows)
    # No kind-name endpoint was ever called.
    assert not [call for call in calls[mark:] if "resource-kind" in call[1]]


def test_the_manifest_carries_when_the_run_started_and_finished(clustered, tmp_path, capsys,
                                                                monkeypatch):
    """Finding 12: the manifest's run_info carries run_started_at (captured
    before sign-in) and run_finished_at (when the last unit finished), both
    in the contract's timestamp format."""
    import re
    from datetime import datetime, timezone
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    started_before = datetime.now(timezone.utc)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        manifest = json.loads(archive.read("manifest.json"))
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$"
    assert re.match(pattern, manifest["run_started_at"])
    assert re.match(pattern, manifest["run_finished_at"])
    started = datetime.strptime(manifest["run_started_at"], "%Y-%m-%dT%H:%M:%S.%fZ") \
        .replace(tzinfo=timezone.utc)
    finished = datetime.strptime(manifest["run_finished_at"], "%Y-%m-%dT%H:%M:%S.%fZ") \
        .replace(tzinfo=timezone.utc)
    # The start is when the run began (just before this call), the finish
    # when the last unit finished - never before the start.
    assert started_before <= started <= finished <= datetime.now(timezone.utc)


def test_the_read_me_lists_the_kinds_the_walk_passed_through(clustered, tmp_path, capsys,
                                                             monkeypatch):
    """Finding 3: the walk computes the omitted kinds itself, the run carries
    them into the package, and the read-me lists them - the supervisor estate
    holds a Namespace and a GuestCluster under Quay-A that no file names."""
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        readme = archive.read("README.txt").decode("utf-8")
    assert "Traversed but not exported" in readme
    assert "VMWARE/Namespace at depth 1: 1" in readme
    assert "VMWARE/GuestCluster at depth 1: 1" in readme


def test_a_failing_unit_yields_a_partial_zip_and_exit_one(clustered, tmp_path, capsys,
                                                         monkeypatch):
    """Rule 13: with one unit failing, the run publishes STEM-PARTIAL.zip and
    exits 1; the ZIP is still the complete package of everything fetched."""
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # The HostSystem unit fails with 403 (never retried, so it lands as a
    # denied pair); the VM units succeed.
    control['failure'] = (lambda method, path, body: path == '/resources/stats/query'
                          and 'sys|uptime' in (body.get('statKey') or []),
                          403, 'Forbidden')
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest'])
    captured = capsys.readouterr()
    control['failure'] = None
    assert code == 1, captured.out + captured.err
    assert (out / 'harvest-PARTIAL.zip').exists()
    assert not (out / 'harvest.zip').exists()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines[-1] == f'packaged: {out / "harvest-PARTIAL.zip"} (PARTIAL)'
    with zipfile.ZipFile(out / 'harvest-PARTIAL.zip') as archive:
        assert archive.comment == b'oie-csv/1.0 PARTIAL'
        with open(out / 'harvest.run' / 'coverage.csv', newline='', encoding='utf-8') as handle:
            coverage = list(csv.DictReader(handle))
    # The failing unit's pairs are denied; the healthy units' pairs are not.
    assert any(row['outcome'] == 'denied' for row in coverage)
    assert any(row['outcome'] != 'denied' for row in coverage)


def test_nothing_held_as_a_secret_reaches_any_zip_member(tmp_path, capsys, monkeypatch):
    """Finding 1: a held password and token placed in a cluster name reach no
    member of the packaged ZIP - not the data, the manifest or the read-me -
    through the same redaction the plan and provenance get."""
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_fixtures import FIXTURE_TOKEN
    with serve_fixture('clustered') as (url, fixture, calls, control):
        fixture.throttle_served = True
        secret = f"{PASSWORD}-{FIXTURE_TOKEN}"
        # The clustered world is a module-level cache: restore its name so no
        # later test sees the secret in it.
        world = fixture.world.by_id["ccr-a"]
        original = world["name"]
        world["name"] = f"Quay-{secret}"
        try:
            out = tmp_path / 'harvest'
            monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
            code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                             'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                             _metrics_file(tmp_path), '--no-properties', '--cluster', f'vc-harbor-01/Quay-{secret}',
                             '--days', '1', '--name', 'harvest'])
            captured = capsys.readouterr()
            assert code == 0, captured.out + captured.err
            with zipfile.ZipFile(out / 'harvest.zip') as archive:
                for name in archive.namelist():
                    text = archive.read(name).decode('utf-8', 'replace')
                    assert PASSWORD not in text, name
                    assert FIXTURE_TOKEN not in text, name
        finally:
            world["name"] = original


# ---------------------------------------------------------------------------
# Resume: finishing an unfinished run with `run --resume`.
# ---------------------------------------------------------------------------


def test_resume_without_a_plan_json_is_a_usage_error_before_sign_in(clustered, tmp_path,
                                                                    capsys, monkeypatch):
    """Rule 1: `run --resume` with no STEM.run/plan.json is a usage error
    BEFORE sign-in: one line saying there is nothing to resume, exit 2, and
    no request of any kind - the sign-in never happens."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    # No run folder at all.
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--resume'])
    captured = capsys.readouterr()
    assert code == 2
    lines = [line for line in (captured.out + captured.err).splitlines() if line.strip()]
    assert len(lines) == 1 and 'resume' in lines[0]
    # A run folder WITHOUT a plan.json is nothing to resume either.
    (out / 'harvest.run').mkdir(parents=True)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--resume'])
    captured = capsys.readouterr()
    assert code == 2
    lines = [line for line in (captured.out + captured.err).splitlines() if line.strip()]
    assert len(lines) == 1 and 'resume' in lines[0]
    # Not one request was made: no sign-in, no scope walk.
    assert calls[mark:] == []


def test_a_unit_counts_as_done_only_with_a_sidecar_that_matches_its_data(tmp_path):
    """Rule 4: a unit counts as done when its sidecar exists, reads as an
    object, and its data file matches the sidecar's digest - the packager's
    own check. A missing, unreadable or mismatched sidecar is fetched again;
    a sidecar with zero rows is a unit answered-with-nothing: done."""
    from ops_metric_harvest.oie_batch import unit_is_done
    units_dir = tmp_path / 'units'
    units_dir.mkdir()
    unit = {"id": "u-001"}
    data = units_dir / 'u-001.csv'
    data.write_text('pass,object_id\n1,x\n', encoding='utf-8')
    digest = hashlib.sha256(data.read_bytes()).hexdigest()
    sidecar = units_dir / 'u-001.json'
    sidecar.write_text(json.dumps({"rows": 1, "sha256": digest}), encoding='utf-8')
    assert unit_is_done(unit, str(units_dir)) is True
    # A sidecar whose digest does not match the data file: fetched again.
    data.write_text('pass,object_id\n1,y\n', encoding='utf-8')
    assert unit_is_done(unit, str(units_dir)) is False
    # An unreadable sidecar: fetched again.
    data.write_text('pass,object_id\n1,x\n', encoding='utf-8')
    sidecar.write_text('{not json', encoding='utf-8')
    assert unit_is_done(unit, str(units_dir)) is False
    # A missing sidecar, or a missing data file: fetched again.
    sidecar.unlink()
    assert unit_is_done(unit, str(units_dir)) is False
    sidecar.write_text(json.dumps({"rows": 1, "sha256": digest}), encoding='utf-8')
    data.unlink()
    assert unit_is_done(unit, str(units_dir)) is False
    # A unit answered with NOTHING is done: its sidecar simply has zero rows.
    empty = units_dir / 'u-002.csv'
    empty.write_text('', encoding='utf-8')
    (units_dir / 'u-002.json').write_text(
        json.dumps({"rows": 0, "sha256": hashlib.sha256(b'').hexdigest()}), encoding='utf-8')
    assert unit_is_done({"id": "u-002"}, str(units_dir)) is True


def test_leftover_temp_files_and_stale_unit_files_are_cleared(tmp_path):
    """Rules 4 and 5: a unit to fetch again has its old files removed first,
    and temporary files left by an interrupted unit are removed before any
    fetching - both inside the units folder, and nothing else."""
    from ops_metric_harvest.oie_batch import clear_temp_files, clear_unit_files
    units_dir = tmp_path / 'units'
    units_dir.mkdir()
    (units_dir / 'u-003.csv.tmp').write_text('half', encoding='utf-8')
    (units_dir / 'u-003.json.tmp').write_text('{', encoding='utf-8')
    keeper = units_dir / 'u-004.csv'
    keeper.write_text('keep', encoding='utf-8')
    clear_temp_files(str(units_dir))
    assert not list(units_dir.glob('*.tmp'))
    assert keeper.read_text(encoding='utf-8') == 'keep'
    # The unit's own files - data, sidecar and temps - all go.
    (units_dir / 'u-004.csv').write_text('old', encoding='utf-8')
    (units_dir / 'u-004.json').write_text('{}', encoding='utf-8')
    (units_dir / 'u-004.csv.tmp').write_text('half', encoding='utf-8')
    clear_unit_files({"id": "u-004"}, str(units_dir))
    assert sorted(os.listdir(units_dir)) == []


def test_a_cancelled_run_resumes_and_finishes(clustered, tmp_path, capsys, monkeypatch):
    """Rules 2, 9, 10: a run cancelled mid-metrics leaves its frozen plan,
    its scope and the units it finished. `--resume` fetches ONLY the units
    without a sidecar - no scope walk, no re-plan, zero GET requests - and
    packages the run COMPLETE, recording the resume count and the ORIGINAL
    start time."""
    import time
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    from ops_metric_harvest.oie_csv import format_timestamp
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    # A fixed clock, so the resumed run sees exactly the data an
    # uninterrupted run would.
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
               _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
               '--days', '2', '--name', 'harvest']
    # Cancelled on the SECOND stats query: a KeyboardInterrupt is the
    # Ctrl-C, and it travels out of the run exactly as it would in a
    # terminal - the first unit is done, the rest are not.
    real_request = OpsClient._request
    queries = []

    def interrupted(self, method, path, params=None, body=None, **kwargs):
        if path == '/resources/stats/query':
            queries.append(body)
            if len(queries) > 1:
                raise KeyboardInterrupt('the operator pressed Ctrl-C')
        return real_request(self, method, path, params, body=body, **kwargs)

    monkeypatch.setattr(OpsClient, '_request', interrupted)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    run_dir = out / 'harvest.run'
    plan_bytes = (run_dir / 'plan.json').read_bytes()
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    total = len(plan['units']) + len(plan.get('prop_units') or [])
    assert total == 4  # two kinds over two days, one chunk each
    assert len(list(run_dir.glob('units/*.json'))) == 1  # only the first unit

    capsys.readouterr()
    mark = len(calls)
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    lines = [line for line in captured.out.splitlines() if line.strip()]
    # Rule 10: one line naming what is done and what is still to fetch.
    assert 'resuming: 1 units already done, 3 to fetch.' in lines
    assert lines[-1] == f'packaged: {out / "harvest.zip"} (COMPLETE)'
    run_calls = calls[mark:]
    # Rule 2: nothing walked and nothing re-planned - the resume makes no
    # GET request at all (every statkeys cache survived) and only the three
    # missing units are POSTed.
    assert not any(method == 'GET' for method, _path in run_calls)
    stats = [path for _method, path in run_calls if path == '/resources/stats/query']
    assert len(stats) == 3
    # The frozen plan is byte-for-byte untouched.
    assert (run_dir / 'plan.json').read_bytes() == plan_bytes
    # Rule 9: the manifest and the provenance record how many times this run
    # was resumed and the ORIGINAL start time.
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        manifest = json.loads(archive.read('manifest.json'))
    assert manifest['status'] == 'COMPLETE'
    assert manifest['resumed'] == 1
    assert manifest['run_started_at'] == format_timestamp(plan['run_started_at'])
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        assert json.load(handle)['resumed'] == 1
    # Every unit holds its pair; the finished run is a whole run.
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        assert sorted(os.listdir(run_dir / 'units')) == sorted(
            name for unit in json.load(handle)['units']
            for name in (unit['id'] + '.csv', unit['id'] + '.json'))


def _interrupt_after(monkeypatch, n):
    """Patch the client so the run's stats queries interrupt with a
    KeyboardInterrupt after ``n`` have been attempted. Returns the real
    ``_request`` so the caller can restore it before the resume."""
    from ops_metric_harvest.client import OpsClient
    real_request = OpsClient._request
    queries = []

    def interrupted(self, method, path, params=None, body=None, **kwargs):
        if path == '/resources/stats/query':
            queries.append(body)
            if len(queries) > n:
                raise KeyboardInterrupt('the operator pressed Ctrl-C')
        return real_request(self, method, path, params, body=body, **kwargs)

    monkeypatch.setattr(OpsClient, '_request', interrupted)
    return real_request


def _cancelled_run(clustered, tmp_path, monkeypatch, *, out='harvest', days='2',
                   cluster='vc-harbor-01/Quay-A', metrics=None):
    """One fresh run cancelled mid-metrics: the first unit is done, the rest
    are not, and nothing was packaged. Returns the run command."""
    import time
    from ops_metric_harvest import cli
    url = clustered[0]
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    metrics = metrics or _metrics_file(tmp_path)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / out), '--metrics',
               metrics, '--no-properties', '--cluster', cluster, '--days', days, '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    from ops_metric_harvest.client import OpsClient
    monkeypatch.setattr(OpsClient, '_request', real_request)
    return run_cmd


def test_resume_with_a_changed_plan_argument_is_refused_by_name(clustered, tmp_path, capsys,
                                                                monkeypatch):
    """Rule 3 (and 11b): a plan-changing argument that no longer matches the
    frozen plan is refused before anything happens - exit 2, one line naming
    the argument, nothing fetched and nothing on disk changed."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    out = tmp_path / 'harvest'
    run_dir = out / 'harvest.run'
    plan_bytes = (run_dir / 'plan.json').read_bytes()
    capsys.readouterr()
    mark = len(calls)

    def refused(extra, named):
        code = cli.main([*run_cmd, '--resume', *extra])
        captured = capsys.readouterr()
        assert code == 2, captured.out + captured.err
        assert named in (captured.out + captured.err)
        # Nothing fetched and nothing changed: no zip, plan untouched.
        assert not (out / 'harvest.zip').exists()
        assert (run_dir / 'plan.json').read_bytes() == plan_bytes

    # A different window: --days, refused before sign-in - not one request.
    refused(['--days', '3'], '--days')
    assert calls[mark:] == []
    # A different metrics file: --metrics named, again before sign-in.
    other = tmp_path / 'metrics-other.csv'
    other.write_text('ResourceKind,statKeys\nVirtualMachine,cpu|usage_average\n',
                     encoding='utf-8')
    refused(['--metrics', str(other)], '--metrics')
    assert calls[mark:] == []
    # A different server: --server named, before sign-in.
    refused(['--server', 'https://somewhere.invalid'], '--server')
    assert calls[mark:] == []
    # A different selection: --cluster named. The plan records the selection's
    # digest, so even this comparison happens before sign-in: not one request.
    mark = len(calls)
    refused(['--cluster', 'vc-harbor-01/Quay-B'], '--cluster')
    assert calls[mark:] == []


def test_a_plan_missing_a_compared_field_is_refused_by_name(clustered, tmp_path, capsys,
                                                            monkeypatch):
    """Fix 4 (finding 3): a comparison field missing from the plan is a
    refusal that NAMES it, never a silent skip. And the saved scope record
    must carry the plan's id: one from another plan, or with none, refuses
    the resume - before sign-in, changing nothing."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    out = tmp_path / 'harvest'
    run_dir = out / 'harvest.run'
    plan_path = run_dir / 'plan.json'
    original = json.loads(plan_path.read_text(encoding='utf-8'))
    capsys.readouterr()

    def refused_without(key, named):
        plan = dict(original)
        plan.pop(key)
        plan_path.write_text(json.dumps(plan, sort_keys=True) + '\n', encoding='utf-8')
        mark = len(calls)
        code = cli.main([*run_cmd, '--resume'])
        captured = capsys.readouterr()
        assert code == 2, captured.out + captured.err
        assert named in (captured.out + captured.err)
        assert calls[mark:] == []
        assert not (out / 'harvest.zip').exists()

    refused_without('metrics_sha256', '--metrics')
    refused_without('properties_sha256', '--properties')
    refused_without('selectors_sha256', '--cluster')
    refused_without('run_started_at', 'run_started_at')
    refused_without('plan_id', 'plan_id')
    plan_path.write_text(json.dumps(original, sort_keys=True) + '\n', encoding='utf-8')
    # The saved scope record belongs to the plan or refuses: another plan's
    # record, or none at all, is refused before sign-in.
    scope_path = run_dir / 'scope.json'
    scope = json.loads(scope_path.read_text(encoding='utf-8'))
    for broken in ({**scope, 'plan_id': 'another-plan'}, {k: v for k, v in scope.items()
                                                          if k != 'plan_id'}):
        scope_path.write_text(json.dumps(broken, sort_keys=True), encoding='utf-8')
        mark = len(calls)
        code = cli.main([*run_cmd, '--resume'])
        captured = capsys.readouterr()
        assert code == 2, captured.out + captured.err
        assert 'scope' in (captured.out + captured.err)
        assert calls[mark:] == []
    scope_path.write_text(json.dumps(scope, sort_keys=True), encoding='utf-8')


def test_a_sidecar_from_another_plan_is_not_done(clustered, tmp_path, capsys, monkeypatch):
    """Fix 4 (finding 3): every unit sidecar carries the plan's id, and a
    sidecar with another or no plan_id is NOT done: the resume removes it
    and fetches the unit again, however good its digest looks."""
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_batch import unit_is_done, unit_sidecar
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    run_dir = tmp_path / 'harvest' / 'harvest.run'
    units_dir = run_dir / 'units'
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    first = plan['units'][0]
    sidecar_path = units_dir / (first['id'] + '.json')
    sidecar = json.loads(sidecar_path.read_text(encoding='utf-8'))
    assert sidecar['plan_id'] == plan['plan_id']
    # The helper: another plan's id, or no check at all, decides it.
    assert unit_is_done(first, str(units_dir)) is True
    assert unit_is_done(first, str(units_dir), plan_id='another-plan') is False
    # A sidecar holding another plan's id: the resume refetches its unit.
    sidecar['plan_id'] = 'another-plan'
    sidecar_path.write_text(json.dumps(sidecar, sort_keys=True) + '\n', encoding='utf-8')
    assert unit_sidecar(first, str(units_dir), plan_id=plan['plan_id']) is None
    assert unit_is_done(first, str(units_dir), plan_id=plan['plan_id']) is False
    capsys.readouterr()
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert 'resuming: 0 units already done, 4 to fetch.' in captured.out.splitlines()
    with zipfile.ZipFile(tmp_path / 'harvest' / 'harvest.zip') as archive:
        assert json.loads(archive.read('manifest.json'))['status'] == 'COMPLETE'


def test_resume_refuses_an_existing_package_and_clears_a_dead_packaging(clustered, tmp_path,
                                                                        capsys, monkeypatch):
    """Rule 6 (and 11d): a resume refuses an existing COMPLETE ZIP - a PARTIAL
    ZIP is the one package a resume REPLACES (fix 1) - and removes a
    STEM.incomplete left by packaging that died: that junk never blocks the
    resume's own packaging, and a run resumed twice counts twice."""
    import zipfile
    from ops_metric_harvest import cli
    import ops_metric_harvest.oie_batch as oie_batch
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    out = tmp_path / 'harvest'
    capsys.readouterr()
    # An existing COMPLETE ZIP refuses the resume: one line naming the file,
    # exit 2 (follow-up 4).
    (out / 'harvest.zip').write_bytes(b'not really a zip')
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 2
    assert (captured.out + captured.err).strip() == \
        'This run is already complete: harvest.zip exists.'
    (out / 'harvest.zip').unlink()
    # A packaging that dies the way a real one does on Ctrl-C: it leaves its
    # STEM.incomplete behind and the resume exits 1 with the one-line cause.
    real_package = oie_batch.package_run

    def dead_packaging(*args, **kwargs):
        junk = out / 'harvest.incomplete'
        junk.mkdir(exist_ok=True)
        (junk / 'metrics.csv').write_text('half-written', encoding='utf-8')
        raise KeyboardInterrupt  # the packaging step is where the operator stopped

    monkeypatch.setattr(oie_batch, 'package_run', dead_packaging)
    assert cli.main([*run_cmd, '--resume']) == 130
    monkeypatch.setattr(oie_batch, 'package_run', real_package)
    # The next resume removes the dead packaging's leftover and packages as a
    # normal run does: nothing blocks it, and the run has now been resumed
    # twice - the manifest and provenance say so.
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert not (out / 'harvest.incomplete').exists()
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        manifest = json.loads(archive.read('manifest.json'))
    assert manifest['status'] == 'COMPLETE'
    assert manifest['resumed'] == 2
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        assert json.load(handle)['resumed'] == 2
    assert (out / 'harvest.zip').exists()


def test_a_unit_that_failed_without_a_sidecar_is_fetched_again_on_resume(clustered, tmp_path,
                                                                         capsys, monkeypatch):
    """Rule 7: a unit that failed for a transport reason left no sidecar, so
    the resume fetches it again - while the unit that completed before the
    interruption stays done."""
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_batch import unit_is_done
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    import time
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    # The FIRST stats query fails (403 is never retried): unit 1 has no
    # sidecar. The run goes on; unit 2 completes; the third query is the
    # operator's Ctrl-C.
    seen = []

    def fail_first(method, path, body):
        if path == '/resources/stats/query':
            seen.append(body)
            return len(seen) == 1
        return False

    control['failure'] = (fail_first, 403, 'Forbidden')
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'), '--metrics',
               _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
               '--days', '2', '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 2)
    assert cli.main(run_cmd) == 130
    from ops_metric_harvest.client import OpsClient
    monkeypatch.setattr(OpsClient, '_request', real_request)
    control['failure'] = None
    units_dir = tmp_path / 'harvest' / 'harvest.run' / 'units'
    assert len(list(units_dir.glob('*.json'))) == 1  # unit 2 only
    capsys.readouterr()
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert 'resuming: 1 units already done, 3 to fetch.' in captured.out.splitlines()
    with open(tmp_path / 'harvest' / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    assert all(unit_is_done(unit, str(units_dir)) for unit in plan['units'])


def test_a_resumed_run_packages_exactly_what_an_uninterrupted_run_would(clustered, tmp_path,
                                                                        capsys, monkeypatch):
    """Rules 8 and 11a: with the run clock pinned, a cancelled-then-resumed
    run packages a ZIP whose every data member is byte-identical to the
    uninterrupted run's - the manifest alone differs (the resume count)."""
    import datetime as dt
    import zipfile
    from ops_metric_harvest import cli
    import ops_metric_harvest.oie_headless as oie_headless
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    metrics = _metrics_file(tmp_path)
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    import time
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)

    # The walks stamp observed_at with datetime.now (in oie_headless and
    # oie_scope): pin both to the same frozen instant, or relationships.csv
    # carries the wall clock.
    class FrozenDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(EPOCH_MS / 1000, tz or dt.timezone.utc)

    monkeypatch.setattr(oie_headless, 'datetime', FrozenDatetime)
    import ops_metric_harvest.oie_scope as oie_scope
    monkeypatch.setattr(oie_scope, 'datetime', FrozenDatetime)

    def run_cmd(out_name):
        return ['run', '--server', url, '--user', USER, '--password-env',
                'OMH_TEST_PASSWORD', '--out', str(tmp_path / out_name), '--metrics',
                metrics, '--no-properties', '--cluster', 'vc-harbor-01/Quay-A', '--days', '2',
                '--name', 'harvest']

    # Run A: uninterrupted, all the way to a COMPLETE ZIP.
    assert cli.main(run_cmd('whole')) == 0
    capsys.readouterr()
    # Run B: cancelled after the first unit, then resumed to completion.
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd('broken')) == 130
    from ops_metric_harvest.client import OpsClient
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    assert cli.main([*run_cmd('broken'), '--resume']) == 0
    with zipfile.ZipFile(tmp_path / 'whole' / 'harvest.zip') as whole, \
            zipfile.ZipFile(tmp_path / 'broken' / 'harvest.zip') as resumed:
        assert whole.namelist() == resumed.namelist()
        for name in whole.namelist():
            if name != 'manifest.json':
                assert whole.read(name) == resumed.read(name), name
        # The manifest is the same run, plus the resume's own count.
        manifest_a = json.loads(whole.read('manifest.json'))
        manifest_b = json.loads(resumed.read('manifest.json'))
        assert manifest_a['status'] == manifest_b['status'] == 'COMPLETE'
        assert manifest_a['run_started_at'] == manifest_b['run_started_at']
        assert 'resumed' not in manifest_a
        assert manifest_b['resumed'] == 1


def test_a_corrupted_unit_is_fetched_again_on_resume(clustered, tmp_path, capsys, monkeypatch):
    """Rule 11c (finding 12): a unit whose data file no longer matches its
    sidecar is not done - the resume removes it and fetches it again, and
    the finished run is COMPLETE with every unit verified. The corruption
    must land on a unit that HAS a valid sidecar: corrupting a unit that
    was never done proves nothing about the digest check."""
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_batch import unit_is_done
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    run_dir = tmp_path / 'harvest' / 'harvest.run'
    units_dir = run_dir / 'units'
    capsys.readouterr()
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    # The DONE unit: sidecar present and matching. Corrupt its CSV, so the
    # digest check - not the missing-sidecar check - decides it is not done.
    done = next(unit for unit in plan['units']
                if (units_dir / (unit['id'] + '.json')).exists())
    assert unit_is_done(done, str(units_dir)) is True
    (units_dir / (done['id'] + '.csv')).write_bytes(b'corrupted')
    assert unit_is_done(done, str(units_dir)) is False
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert 'resuming: 0 units already done, 4 to fetch.' in captured.out.splitlines()
    assert all(unit_is_done(unit, str(units_dir), plan['plan_id']) for unit in plan['units'])
    with zipfile.ZipFile(tmp_path / 'harvest' / 'harvest.zip') as archive:
        assert json.loads(archive.read('manifest.json'))['status'] == 'COMPLETE'


def test_a_partial_package_is_resumed_and_replaced(clustered, tmp_path, capsys, monkeypatch):
    """Fix 1 (finding 4): a run that published STEM-PARTIAL.zip - an expiry
    that could not recover - CAN be resumed; --resume refuses only a COMPLETE
    ZIP. The resume refetches the units that are not done and packages again:
    STEM.zip appears, STEM-PARTIAL.zip is gone afterwards, and every data
    member is byte-identical to an uninterrupted run."""
    import datetime as dt
    import time
    import zipfile
    from ops_metric_harvest import cli
    import ops_metric_harvest.oie_headless as oie_headless
    import ops_metric_harvest.oie_scope as oie_scope
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    metrics = _metrics_file(tmp_path)
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)

    class FrozenDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(EPOCH_MS / 1000, tz or dt.timezone.utc)

    monkeypatch.setattr(oie_headless, 'datetime', FrozenDatetime)
    monkeypatch.setattr(oie_scope, 'datetime', FrozenDatetime)

    def run_cmd(out_name):
        return ['run', '--server', url, '--user', USER, '--password-env',
                'OMH_TEST_PASSWORD', '--out', str(tmp_path / out_name), '--metrics',
                metrics, '--no-properties', '--cluster', 'vc-harbor-01/Quay-A', '--days', '2',
                '--name', 'harvest']

    # Run A: uninterrupted, all the way to a COMPLETE ZIP.
    assert cli.main(run_cmd('whole')) == 0
    capsys.readouterr()
    # Run B: the SECOND stats query expires and the healing sign-in is
    # refused, so the run ends in a PARTIAL package and exits 1.
    seen = []

    def expire_on_the_second_query(method, path, body):
        if path == '/resources/stats/query':
            seen.append(body)
            if len(seen) == 2:
                control['expire_after'] = 0    # this request 401s
                control['refuse_sign_in'] = True
        return 0

    control['delay'] = expire_on_the_second_query
    try:
        code = cli.main(run_cmd('broken'))
    finally:
        control['delay'] = 0
        control['expire_after'] = None
        control['expire_served'] = 0
        control['expire_done'] = False
        control['refuse_sign_in'] = False
    captured = capsys.readouterr()
    broken = tmp_path / 'broken'
    assert code == 1, captured.out + captured.err
    assert (broken / 'harvest-PARTIAL.zip').exists()
    assert not (broken / 'harvest.zip').exists()
    # The resume: the server healthy again, the PARTIAL is replaced.
    capsys.readouterr()
    code = cli.main([*run_cmd('broken'), '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert 'resuming: 1 units already done, 3 to fetch.' in captured.out.splitlines()
    assert (broken / 'harvest.zip').exists()
    assert not (broken / 'harvest-PARTIAL.zip').exists()
    assert not (broken / 'harvest-PARTIAL.zip.superseded').exists()
    # Every data member is what the uninterrupted run holds.
    with zipfile.ZipFile(tmp_path / 'whole' / 'harvest.zip') as whole, \
            zipfile.ZipFile(broken / 'harvest.zip') as resumed:
        assert whole.namelist() == resumed.namelist()
        for name in whole.namelist():
            if name != 'manifest.json':
                assert whole.read(name) == resumed.read(name), name
        manifest = json.loads(resumed.read('manifest.json'))
        assert manifest['status'] == 'COMPLETE'
        assert manifest['resumed'] == 1


def _snapshot_tree(directory):
    """Every file under ``directory`` as {relative path: bytes}."""
    tree = {}
    for root, _dirs, names in os.walk(directory):
        for name in names:
            path = Path(root) / name
            tree[str(path.relative_to(directory))] = path.read_bytes()
    return tree


def test_a_refused_resume_changes_nothing_on_disk(clustered, tmp_path, capsys, monkeypatch):
    """Fix 2 (findings 6, 11): every comparison - the selectors included -
    and the saved-scope check happen BEFORE sign-in and BEFORE anything is
    deleted. A refused resume leaves the whole OUT directory byte-identical,
    leftover packaging junk included, and makes not one request."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    out = tmp_path / 'harvest'
    # Leftover packaging junk a refusal must never remove.
    junk = out / 'harvest.incomplete'
    junk.mkdir()
    (junk / 'metrics.csv').write_text('half-written', encoding='utf-8')
    before = _snapshot_tree(out)
    capsys.readouterr()
    mark = len(calls)
    # A changed selection: refused, with no sign-in and no deletion.
    code = cli.main([*run_cmd, '--resume', '--cluster', 'vc-harbor-01/Quay-B'])
    captured = capsys.readouterr()
    assert code == 2
    assert '--cluster' in (captured.out + captured.err)
    assert calls[mark:] == []
    assert _snapshot_tree(out) == before
    # A missing saved scope record: refused the same way, before sign-in.
    (out / 'harvest.run' / 'scope.json').unlink()
    before = _snapshot_tree(out)
    mark = len(calls)
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 2
    assert 'scope' in (captured.out + captured.err)
    assert calls[mark:] == []
    assert _snapshot_tree(out) == before


def test_a_missing_plan_is_diagnosed_before_the_input_files(clustered, tmp_path, capsys,
                                                            monkeypatch):
    """Fix 2 (finding 11): with no plan AND a metrics file that is not there,
    the diagnostic is still the one line about nothing to resume, exit 2 -
    the input files are read after the plan check, never before."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    out = tmp_path / 'harvest'
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    mark = len(calls)
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out), '--metrics',
                     str(tmp_path / 'gone.csv'), '--cluster', 'vc-harbor-01/Quay-A',
                     '--days', '1', '--name', 'harvest', '--resume'])
    captured = capsys.readouterr()
    assert code == 2
    lines = [line for line in (captured.out + captured.err).splitlines() if line.strip()]
    assert len(lines) == 1 and 'resume' in lines[0]
    assert calls[mark:] == []


def test_the_same_server_spelling_always_matches(clustered, tmp_path, capsys, monkeypatch):
    """Fix 3 (finding 10): the server is compared in its normalized form, so
    the same command line always matches: a trailing slash on --server - or
    the /suite-api/api suffix, or a bare host - no longer fails a resume's
    own comparison, because the client normalizes all of them the same way."""
    import time
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    # The normalization itself: every spelling of the same server is one.
    assert (OpsClient(url).server == OpsClient(url + '/').server
            == OpsClient(url + '/suite-api/api').server)
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    run_cmd = ['run', '--server', url + '/', '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'), '--metrics',
               _metrics_file(tmp_path), '--no-properties', '--cluster', 'vc-harbor-01/Quay-A',
               '--days', '2', '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    # The identical command line with --resume: no refusal, a finished run.
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert (tmp_path / 'harvest' / 'harvest.zip').exists()


def test_the_plan_digests_the_bytes_it_parsed(clustered, tmp_path, capsys, monkeypatch):
    """Fix 5 (finding 9): the digest the plan records is of the SAME bytes
    that were parsed - each input file is read once. A file edited between
    the parse and a second read cannot bind the plan to one content while
    its digest describes another."""
    import time
    import ops_metric_harvest.oie_batch as oie_batch
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    metrics = tmp_path / 'metrics.csv'
    metrics.write_text('ResourceKind,statKeys\nVirtualMachine,cpu|usage_average\n'
                       'HostSystem,cpu|usage_average\n', encoding='utf-8')
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    real_load = oie_batch.load_metric_fields
    edited = []

    def load_and_edit(path, *args, **kwargs):
        fields = real_load(path, *args, **kwargs)
        if not edited and path == str(metrics):
            edited.append(True)
            # The operator edits the file WHILE the run parses it: the plan
            # must digest the bytes it actually parsed, not what follows.
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('ResourceKind,statKeys\nVirtualMachine,cpu|ready\n')
        return fields

    monkeypatch.setattr(oie_batch, 'load_metric_fields', load_and_edit)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'), '--metrics',
               str(metrics), '--cluster', 'vc-harbor-01/Quay-A', '--days', '2',
               '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    monkeypatch.setattr(oie_batch, 'load_metric_fields', real_load)
    assert edited  # the edit happened during the fresh run
    capsys.readouterr()
    # Resume with the EDITED file: the plan's digest is of the bytes it
    # parsed, so the resume is refused - --metrics named, before sign-in.
    mark = len(calls)
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 2, captured.out + captured.err
    assert '--metrics' in (captured.out + captured.err)
    assert calls[mark:] == []


def test_an_interrupted_resume_still_counts(clustered, tmp_path, capsys, monkeypatch):
    """Fix 6 (finding 8): `resumed` is incremented and written atomically at
    the START of each resume, so a resume interrupted before it packaged
    still counts - and the provenance carries the original run_started_at,
    as the manifest does."""
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    from ops_metric_harvest.oie_csv import format_timestamp
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    out = tmp_path / 'harvest'
    run_dir = out / 'harvest.run'
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    # Resume #1: cancelled during collection, before any packaging.
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main([*run_cmd, '--resume']) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    # The count rode in the run folder from the START: resume #1 is counted
    # even though it died mid-fetch.
    assert (run_dir / 'resumed').read_text(encoding='utf-8').strip() == '1'
    # Resume #2 finishes the run.
    capsys.readouterr()
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        manifest = json.loads(archive.read('manifest.json'))
    assert manifest['status'] == 'COMPLETE'
    assert manifest['resumed'] == 2
    assert manifest['run_started_at'] == format_timestamp(plan['run_started_at'])
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        provenance = json.load(handle)
    assert provenance['resumed'] == 2
    assert provenance['run_started_at'] == format_timestamp(plan['run_started_at'])


def test_a_resume_refuses_symlinked_paths_and_ids_the_planner_never_made(
        clustered, tmp_path, capsys, monkeypatch):
    """Fix 7 (finding 1): a symlink at STEM.run or its units/statkeys/scope
    folder, and a unit or object id in the saved plan the planner never
    made, refuse the resume BEFORE sign-in - one line, exit 2, nothing
    fetched and nothing outside the run touched."""
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    out = tmp_path / 'harvest'
    run_dir = out / 'harvest.run'
    plan_path = run_dir / 'plan.json'
    original = json.loads(plan_path.read_text(encoding='utf-8'))
    capsys.readouterr()

    def refused(named):
        mark = len(calls)
        code = cli.main([*run_cmd, '--resume'])
        captured = capsys.readouterr()
        assert code == 2, captured.out + captured.err
        assert named in (captured.out + captured.err)
        assert calls[mark:] == []
        return captured

    # The units folder is a symlink to a sibling: refused, the sibling untouched.
    sibling = tmp_path / 'sibling-units'
    sibling.mkdir()
    (run_dir / 'units').rename(run_dir / 'units-real')
    (run_dir / 'units').symlink_to(sibling)
    refused('units')
    assert list(sibling.iterdir()) == []
    (run_dir / 'units').unlink()
    (run_dir / 'units-real').rename(run_dir / 'units')
    # The statkeys folder the same way.
    (run_dir / 'statkeys').rename(run_dir / 'statkeys-real')
    (run_dir / 'statkeys').symlink_to(sibling)
    refused('statkeys')
    assert list(sibling.iterdir()) == []
    (run_dir / 'statkeys').unlink()
    (run_dir / 'statkeys-real').rename(run_dir / 'statkeys')
    # STEM.run itself is a symlink: the plan check passes THROUGH it; refuse.
    run_dir.rename(out / 'harvest.run-real')
    run_dir.symlink_to(out / 'harvest.run-real')
    refused('harvest.run')
    run_dir.unlink()
    (out / 'harvest.run-real').rename(run_dir)
    # Unit ids and object ids from the saved plan must match the planner's
    # patterns: an id carrying slashes could direct cleanup outside the run.
    for mutation, named in (
            ({'units': [{**original['units'][0], 'id': '../escape'}]
              + original['units'][1:]}, '../escape'),
            ({'units': [{**original['units'][0], 'objects': ['../evil']}]
              + original['units'][1:]}, '../evil')):
        plan_path.write_text(json.dumps({**original, **mutation}, sort_keys=True),
                             encoding='utf-8')
        refused(named)
    plan_path.write_text(json.dumps(original, sort_keys=True), encoding='utf-8')
    # The plan is intact again: the resume runs to completion.
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert (out / 'harvest.zip').exists()


def test_an_unreadable_unit_file_means_not_done_never_a_crash(clustered, tmp_path,
                                                              capsys, monkeypatch):
    """Fix 8 (finding 7): an error OPENING or READING a unit's files while
    checking it means the unit is NOT done - the resume refetches it - and
    never a traceback. The sidecar's own read and the CSV's digest read are
    both covered."""
    import builtins
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.oie_batch import unit_is_done
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    run_cmd = _cancelled_run(clustered, tmp_path, monkeypatch)
    run_dir = tmp_path / 'harvest' / 'harvest.run'
    units_dir = run_dir / 'units'
    with open(run_dir / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    first = plan['units'][0]
    assert unit_is_done(first, str(units_dir)) is True
    real_open = builtins.open

    def read_error(path, *args, **kwargs):
        if str(path).endswith('.csv'):
            raise OSError('input/output error')
        return real_open(path, *args, **kwargs)

    # The CSV cannot be read at all: not done, no crash.
    monkeypatch.setattr(builtins, 'open', read_error)
    assert unit_is_done(first, str(units_dir)) is False
    # A sidecar that fails to open mid-read the same way.
    def sidecar_read_error(path, *args, **kwargs):
        if str(path).endswith('.json') and '.run/units/' in str(path):
            raise OSError('input/output error')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', sidecar_read_error)
    assert unit_is_done(first, str(units_dir)) is False
    # And the resume itself survives the unreadable file without a traceback:
    # the single-shot guard fires on the done-check only, then the unit is
    # cleaned and refetched like any not-done unit.
    fired = []

    def one_shot_error(path, *args, **kwargs):
        p = str(path)
        if '.run/units/' in p and p.endswith('.csv') and not fired:
            fired.append(p)
            raise OSError('input/output error')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', one_shot_error)
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert fired, 'the done-check never read the unit CSV'
    assert code == 0, captured.out + captured.err
    assert 'Traceback' not in captured.out + captured.err
    with zipfile.ZipFile(tmp_path / 'harvest' / 'harvest.zip') as archive:
        assert json.loads(archive.read('manifest.json'))['status'] == 'COMPLETE'


def test_a_run_with_no_flags_fetches_the_shipped_lists(clustered, tmp_path, capsys, monkeypatch):
    """Rule 1: run with neither --metrics nor --properties fetches the key
    lists shipped inside the package - metrics AND properties - and
    --no-properties, the one way to skip property fetching, plans none."""
    import csv
    import io
    import time
    from ops_metric_harvest import cli, defaults
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)

    def lists():
        out = {}
        for name in ('metrics.csv', 'properties.csv'):
            rows = list(csv.reader(io.StringIO(defaults.read(name).decode('utf-8-sig'))))
            out[name] = {row[0]: row[1:] for row in rows[1:] if row}
        return out

    shipped = lists()

    def run_cmd(out_name, *extra):
        return ['run', '--server', url, '--user', USER, '--password-env',
                'OMH_TEST_PASSWORD', '--out', str(tmp_path / out_name),
                '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest',
                *extra]

    def plan_of(out_name):
        with open(tmp_path / out_name / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
            return json.load(handle)

    # No flags: cancelled mid-metrics, the plan on disk plans the shipped
    # lists - the shipped keys of every kind the estate holds, and the
    # shipped properties beside them.
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd('harvest')) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    plan = plan_of('harvest')
    kinds = {unit['kind'] for unit in plan['units']}
    assert kinds and kinds <= set(shipped['metrics.csv'])
    assert {'VirtualMachine', 'HostSystem'} <= kinds
    for unit in plan['units']:
        assert unit['keys'] == shipped['metrics.csv'][unit['kind']]
    assert plan.get('prop_units'), 'the shipped properties list planned nothing'
    for unit in plan['prop_units']:
        assert unit['kind'] in shipped['properties.csv']
        assert set(unit['keys']) <= set(shipped['properties.csv'][unit['kind']])
    # --no-properties: the one way to skip property fetching; the metrics
    # list is still the shipped one.
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd('noprops', '--no-properties')) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    plan = plan_of('noprops')
    assert {unit['kind'] for unit in plan['units']} <= set(shipped['metrics.csv'])
    assert not plan.get('prop_units')
    # --properties together with --no-properties is a usage error: one line,
    # before sign-in, no request.
    mark = len(calls)
    code = cli.main(run_cmd('both', '--properties', 'x.csv', '--no-properties'))
    captured = capsys.readouterr()
    assert code == 1
    lines = [line for line in (captured.out + captured.err).splitlines() if line.strip()]
    assert len(lines) == 1 and '--no-properties' in lines[0]
    assert calls[mark:] == []


def _repeated_pairs(rows):
    """The normalized (kind, key) pairs a list file repeats across the WHOLE
    file. The loader deduplicates across rows, so a per-row check would never
    see a repeat split over two lines; whitespace around a cell is not a
    different key."""
    seen = set()
    repeats = set()
    for row in rows[1:]:
        if row and row[0].strip():
            kind = row[0].strip()
            for key in row[1:]:
                key = key.strip()
                if not key:
                    continue
                pair = (kind, key)
                if pair in seen:
                    repeats.add(pair)
                seen.add(pair)
    return repeats


def test_the_shipped_lists_pass_the_validation_user_files_must():
    """Rule 2: the shipped lists pass the SAME validation a user file must:
    the real loader parses them, no key is refused by the coverage contract,
    no wildcard key breaks the wildcard rules, and no kind repeats a key
    anywhere in the file."""
    import csv
    import io
    from ops_metric_harvest import defaults
    from ops_metric_harvest.oie_batch import check_wildcard_key, load_metric_fields
    from ops_metric_harvest.oie_csv import format_row
    for name, header, field_type in ((defaults.METRICS, 'statKeys', 'metric'),
                                     (defaults.PROPERTIES, 'propertyKeys', 'property')):
        data = defaults.read(name)
        rows = list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))
        assert rows and [cell.strip() for cell in rows[0]] == ['ResourceKind', header]
        # The loader would keep a repeated key once; a shipped list must not
        # need that mercy - and the check spans rows, not just lines.
        repeats = _repeated_pairs(rows)
        assert not repeats, f'{name}: repeats a key across the file: {sorted(repeats)}'
        # The real loader: a refused file raises here.
        fields = load_metric_fields(name, keys_header=header, data=data)
        assert fields, f'{name}: the loader kept nothing'
        for kind, keys in fields.items():
            assert keys, f'{name}: {kind} carries no keys'
            for key in keys:
                if field_type == 'property':
                    check_wildcard_key(key)  # a malformed wildcard raises
                format_row('coverage.csv', {"pass": 1,
                                            "object_id": "00000000-0000-4000-8000-000000000000",
                                            "field_type": field_type, "field_key": key,
                                            "outcome": "empty"})


def test_the_plan_records_which_lists_it_used(clustered, tmp_path, capsys, monkeypatch):
    """Rule 3: the plan records, for each list, whether it was the shipped
    one or a user file. A plain resume of a shipped run re-digests the
    shipped list; a --metrics named against a shipped plan, or none named
    against a user plan, refuses by name."""
    import time
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'),
               '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    plan_path = tmp_path / 'harvest' / 'harvest.run' / 'plan.json'
    with open(plan_path, encoding='utf-8') as handle:
        plan = json.load(handle)
    assert plan['metrics_source'] == 'shipped'
    assert plan['properties_source'] == 'shipped'
    capsys.readouterr()
    # A --metrics named against a shipped plan: refused, naming both.
    mark = len(calls)
    code = cli.main([*run_cmd, '--resume', '--metrics', _metrics_file(tmp_path)])
    captured = capsys.readouterr()
    assert code == 2, captured.out + captured.err
    assert '--metrics' in (captured.out + captured.err)
    assert 'shipped' in (captured.out + captured.err)
    assert calls[mark:] == []
    # The plain resume: the shipped list re-digests to the same bytes.
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert (tmp_path / 'harvest' / 'harvest.zip').exists()


def test_a_newer_tool_with_a_changed_shipped_list_is_refused_by_name(
        clustered, tmp_path, capsys, monkeypatch):
    """Rule 3: a resume re-digests the SHIPPED list, so a newer tool whose
    shipped list changed refuses the old plan - naming the list - and a plan
    that does not record a list's source refuses the same way."""
    import time
    from ops_metric_harvest import cli, defaults
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'),
               '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    plan_path = tmp_path / 'harvest' / 'harvest.run' / 'plan.json'
    with open(plan_path, encoding='utf-8') as handle:
        plan = json.load(handle)
    capsys.readouterr()
    # The newer tool ships a different metrics list: the resume of the old
    # plan refuses, naming the shipped metrics list, before sign-in.
    monkeypatch.setattr(defaults, 'read_metrics', lambda: b'ResourceKind,statKeys\n')
    mark = len(calls)
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 2, captured.out + captured.err
    assert 'shipped metrics list' in (captured.out + captured.err)
    assert calls[mark:] == []
    # A plan without the source record: refused by name.
    monkeypatch.undo()
    plan_path.write_text(json.dumps({k: v for k, v in plan.items() if k != 'metrics_source'},
                                    sort_keys=True) + '\n', encoding='utf-8')
    mark = len(calls)
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 2, captured.out + captured.err
    assert 'metrics_source' in (captured.out + captured.err)
    assert calls[mark:] == []


def test_a_resume_without_the_flags_keeps_the_plans_own_lists(clustered, tmp_path, capsys,
                                                              monkeypatch):
    """Rule 3, the user-file side: a plan that used a --metrics file refuses
    a resume that names no file, and a plan frozen with --no-properties
    records source 'none' and resumes without fetching properties."""
    import time
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    metrics = _metrics_file(tmp_path)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'),
               '--metrics', metrics, '--no-properties',
               '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    with open(tmp_path / 'harvest' / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    assert plan['metrics_source'] == 'user'
    assert plan['properties_source'] == 'none'
    assert plan['properties_sha256'] is None
    capsys.readouterr()
    # No --metrics named: refused, naming the flag.
    mark = len(calls)
    without = []
    skip = False
    for arg in run_cmd:
        if skip:
            skip = False
            continue
        if arg == '--metrics':
            skip = True
            continue
        without.append(arg)
    code = cli.main(without + ['--resume'])
    captured = capsys.readouterr()
    assert code == 2, captured.out + captured.err
    assert '--metrics' in (captured.out + captured.err)
    assert calls[mark:] == []
    # The identical command resumed: completes, no properties anywhere.
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert 'resuming:' in captured.out


def test_the_manifest_and_provenance_name_which_lists_the_run_used(clustered, tmp_path, capsys,
                                                                   monkeypatch):
    """Rule 4: the manifest and the provenance say WHICH list each phase
    used - 'shipped (tool <version>)' for the shipped list, the user file's
    BASE NAME for a file, never its full path."""
    import zipfile
    from ops_metric_harvest import __version__, cli
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    shipped_label = f'shipped (tool {__version__})'
    # A run with no flags: both lists shipped.
    assert cli.main(['run', '--server', clustered[0], '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'),
                     '--cluster', 'vc-harbor-01/Quay-A', '--days', '1',
                     '--name', 'harvest']) == 0
    capsys.readouterr()
    with zipfile.ZipFile(tmp_path / 'harvest' / 'harvest.zip') as archive:
        manifest = json.loads(archive.read('manifest.json'))
    assert manifest['metrics_source'] == shipped_label
    assert manifest['properties_source'] == shipped_label
    with open(tmp_path / 'harvest' / 'harvest.provenance.json', encoding='utf-8') as handle:
        provenance = json.load(handle)
    assert provenance['metrics_source'] == shipped_label
    assert provenance['properties_source'] == shipped_label
    # A run with both user files: the base names, never the paths.
    metrics = _metrics_file(tmp_path)
    props = tmp_path / 'props.csv'
    props.write_text('ResourceKind,propertyKeys\n'
                     'VirtualMachine,summary|hostname\n', encoding='utf-8')
    assert cli.main(['run', '--server', clustered[0], '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'files'),
                     '--metrics', metrics, '--properties', str(props),
                     '--cluster', 'vc-harbor-01/Quay-A', '--days', '1',
                     '--name', 'files']) == 0
    capsys.readouterr()
    with zipfile.ZipFile(tmp_path / 'files' / 'files.zip') as archive:
        raw = archive.read('manifest.json').decode('utf-8')
        manifest = json.loads(raw)
    assert manifest['metrics_source'] == 'metrics.csv'
    assert manifest['properties_source'] == 'props.csv'
    assert str(tmp_path) not in raw
    with open(tmp_path / 'files' / 'files.provenance.json', encoding='utf-8') as handle:
        provenance = json.load(handle)
    assert provenance['metrics_source'] == 'metrics.csv'
    assert provenance['properties_source'] == 'props.csv'


def test_the_defaults_command_writes_the_shipped_lists_without_a_server(tmp_path, capsys):
    """Rule 5: 'ops-metric-harvest defaults --out DIR' writes the two shipped
    files - no server, no sign-in - and refuses to overwrite: exit 2, one
    line, and a refused run changes nothing on disk."""
    from ops_metric_harvest import cli, defaults
    out = tmp_path / 'lists'
    assert cli.main(['defaults', '--out', str(out)]) == 0
    capsys.readouterr()
    for name in (defaults.METRICS, defaults.PROPERTIES):
        assert (out / name).read_bytes() == defaults.read(name)
    # Refuses to overwrite: exit 2, and NOTHING changes - not even a file
    # that did not exist yet.
    (out / defaults.METRICS).unlink()
    (out / defaults.PROPERTIES).write_text('do not touch\n', encoding='utf-8')
    code = cli.main(['defaults', '--out', str(out)])
    captured = capsys.readouterr()
    assert code == 2
    lines = [line for line in (captured.out + captured.err).splitlines() if line.strip()]
    assert len(lines) == 1 and 'exists' in lines[0]
    assert (out / defaults.PROPERTIES).read_text(encoding='utf-8') == 'do not touch\n'
    assert not (out / defaults.METRICS).exists()


def test_a_run_with_no_flags_completes_with_units_for_the_kinds_and_unsupported_rows_for_the_rest(
        clustered, tmp_path, capsys, monkeypatch):
    """Rule 8: through `run` with neither flag the run finishes COMPLETE
    against the fake - units for the shipped kinds the fake holds, and
    coverage rows `unsupported` (not errors) for the shipped keys the fake
    does not collect."""
    import csv as csvmod
    import io as iomod
    import zipfile
    from ops_metric_harvest import cli, defaults
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'harvest'
    assert cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A', '--days', '1',
                     '--name', 'harvest']) == 0
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines[-1] == f'packaged: {out / "harvest.zip"} (COMPLETE)'
    # Units exist for the shipped kinds the fake holds, with the shipped keys.
    with open(out / 'harvest.run' / 'plan.json', encoding='utf-8') as handle:
        plan = json.load(handle)
    shipped = {}
    for row in list(csvmod.reader(iomod.StringIO(
            defaults.read_metrics().decode('utf-8-sig'))))[1:]:
        if row and row[0].strip():
            shipped[row[0]] = row[1:]
    kinds = {unit['kind'] for unit in plan['units']}
    assert {'VirtualMachine', 'HostSystem', 'ClusterComputeResource'} <= kinds
    assert kinds <= set(shipped)
    for unit in plan['units']:
        assert unit['keys'] == shipped[unit['kind']]
    # Coverage: the fake lacks shipped keys, so rows exist marked
    # 'unsupported' - and nothing failed or was denied: COMPLETE holds.
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        rows = list(csvmod.DictReader(iomod.StringIO(
            archive.read('coverage.csv').decode('utf-8'))))
    assert rows
    outcomes = {row['outcome'] for row in rows}
    assert outcomes <= {'returned', 'empty', 'unsupported'}, outcomes
    assert 'unsupported' in outcomes, 'the fake lacks shipped keys, yet nothing is unsupported'
    # Every requested key on a coverage row comes from a shipped list.
    shipped_properties = set()
    for row in list(csvmod.reader(iomod.StringIO(
            defaults.read_properties().decode('utf-8-sig'))))[1:]:
        if row and row[0].strip():
            shipped_properties.update(row[1:])
    union_metrics = {key for keys in shipped.values() for key in keys}
    for row in rows:
        if row['field_type'] == 'metric':
            assert row['field_key'] in union_metrics
        elif row['field_type'] == 'property':
            assert row['field_key'] in shipped_properties


def test_ctrl_c_prints_one_line_and_exits_130_in_every_phase(clustered, tmp_path, capsys,
                                                             monkeypatch):
    """Follow-up 1: Ctrl-C in any phase of run prints ONE line and exits
    130 - 'Interrupted.' while no plan exists, 'Interrupted. Finish this run
    with --resume.' once the plan does. Never a traceback."""
    import time
    from ops_metric_harvest import cli, oie_batch, oie_headless
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    fixture.throttle_served = True
    real_request = OpsClient._request
    RESUME_LINE = 'Interrupted. Finish this run with --resume.'

    def run_cmd(out_name, *extra):
        return ['run', '--server', url, '--user', USER, '--password-env',
                'OMH_TEST_PASSWORD', '--out', str(tmp_path / out_name),
                '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest',
                *extra]

    def stop_when(predicate):
        """Interrupt the run on the first request the predicate accepts."""
        def interrupted(self, method, path, params=None, body=None, **kwargs):
            if predicate(path):
                raise KeyboardInterrupt('the operator pressed Ctrl-C')
            return real_request(self, method, path, params, body=body, **kwargs)
        monkeypatch.setattr(OpsClient, '_request', interrupted)

    def check(out_name, message):
        code = cli.main(run_cmd(out_name))
        captured = capsys.readouterr()
        assert code == 130, (captured.out + captured.err)
        assert 'Traceback' not in captured.out + captured.err
        assert (captured.out + captured.err).strip() == message
        capsys.readouterr()
        monkeypatch.setattr(OpsClient, '_request', real_request)

    # Scope walk: no plan exists yet, so the line is 'Interrupted.' only.
    real_walk = oie_headless.walk_scope

    def dead_walk(*a, **k):
        raise KeyboardInterrupt('the operator pressed Ctrl-C')

    monkeypatch.setattr(oie_headless, 'walk_scope', dead_walk)
    code = cli.main(run_cmd('walk'))
    captured = capsys.readouterr()
    assert code == 130
    assert (captured.out + captured.err).strip() == 'Interrupted.'
    monkeypatch.setattr(oie_headless, 'walk_scope', real_walk)
    # Discovery: the plan exists, so the line names --resume.
    stop_when(lambda path: '/statkeys' in path)
    check('discovery', RESUME_LINE)
    # Metrics: the stats queries interrupt.
    stop_when(lambda path: path == '/resources/stats/query')
    check('metrics', RESUME_LINE)
    # Properties: the latest-property queries interrupt - the ones the
    # property units make, after the plan exists (the scope walk itself
    # queries latest properties too, and that is the walk's phase).
    props = tmp_path / 'props.csv'
    props.write_text('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n',
                     encoding='utf-8')
    plan_file = tmp_path / 'props' / 'harvest.run' / 'plan.json'
    stop_when(lambda path: path == '/resources/properties/latest/query'
             and plan_file.exists())
    code = cli.main(run_cmd('props', '--metrics', _metrics_file(tmp_path),
                            '--properties', str(props)))
    captured = capsys.readouterr()
    assert code == 130, captured.out + captured.err
    assert (captured.out + captured.err).strip() == RESUME_LINE
    capsys.readouterr()
    monkeypatch.setattr(OpsClient, '_request', real_request)
    # Packaging: the writer dies under the operator's hand.
    real_package = oie_batch.package_run

    def dead_package(*a, **k):
        raise KeyboardInterrupt('the operator pressed Ctrl-C')

    monkeypatch.setattr(oie_batch, 'package_run', dead_package)
    code = cli.main(run_cmd('pack', '--metrics', _metrics_file(tmp_path),
                            '--no-properties'))
    captured = capsys.readouterr()
    assert code == 130, captured.out + captured.err
    assert 'Traceback' not in captured.out + captured.err
    # The run's own progress lines come first; the interruption is the last
    # line the operator sees.
    assert (captured.out + captured.err).strip().splitlines()[-1] == RESUME_LINE
    monkeypatch.setattr(oie_batch, 'package_run', real_package)


def test_objects_identifiers_write_in_one_fixed_key_order(tmp_path):
    """Follow-up 2: the identifiers column of objects.csv carries ONE fixed
    key order, so a fresh run and a resumed run - whose saved scope was
    re-read from disk with keys in another order - write byte-identical
    cells."""
    import zipfile
    from ops_metric_harvest import oie_batch
    from ops_metric_harvest.oie_export import ExportWriter

    def detail(identifiers):
        return {"object_details": [
            {"id": "00000000-0000-4000-8000-000000000001", "name": "vm-a",
             "kind": "VirtualMachine", "adapter_kind": "VMWARE",
             "identifiers": identifiers}]}

    in_walk_order = [{"value": "7",
                      "identifierType": {"name": "VMEntityObjectID", "dataType": "STRING",
                                         "isPartOfUniqueness": False}}]
    re_read_order = [{"identifierType": {"dataType": "STRING", "isPartOfUniqueness": False,
                                         "name": "VMEntityObjectID"},
                      "value": "7"}]
    cells = []
    for name, identifiers in (('walk', in_walk_order), ('resumed', re_read_order)):
        out = tmp_path / name
        with ExportWriter(str(out), 'harvest', files=['objects.csv']) as writer:
            oie_batch._import_objects(writer, detail(identifiers))
            writer.finish('COMPLETE')
        with zipfile.ZipFile(out / 'harvest.zip') as archive:
            cells.append(archive.read('objects.csv'))
    assert cells[0] == cells[1], 'the fresh and the resumed cell differ'
    row = cells[0].decode('utf-8').splitlines()[-1]
    assert '""identifierType"":{""dataType"":""STRING"",""isPartOfUniqueness"":false,' \
           '""name"":""VMEntityObjectID""},""value"":""7""' in row


def test_sign_ins_counts_the_whole_run_across_resumes(clustered, tmp_path, capsys,
                                                      monkeypatch):
    """Follow-up 3: the manifest's and the provenance's sign_ins count the
    WHOLE run - every sign-in of the original attempt and of each resume -
    the way the resumed count persists in the run folder."""
    import time
    import zipfile
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'),
               '--metrics', _metrics_file(tmp_path), '--no-properties',
               '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest']
    # Attempt 1: cancelled mid-metrics - one sign-in.
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    # Resume 1: cancelled again - a second sign-in.
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main([*run_cmd, '--resume']) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    # Resume 2: completes - the third sign-in. The records count all three.
    assert cli.main([*run_cmd, '--resume']) == 0
    capsys.readouterr()
    with zipfile.ZipFile(tmp_path / 'harvest' / 'harvest.zip') as archive:
        manifest = json.loads(archive.read('manifest.json'))
    assert manifest['sign_ins'] == 3
    assert manifest['resumed'] == 2
    with open(tmp_path / 'harvest' / 'harvest.provenance.json', encoding='utf-8') as handle:
        assert json.load(handle)['sign_ins'] == 3


def test_a_resume_of_a_complete_run_says_so_before_sign_in(clustered, tmp_path, capsys,
                                                           monkeypatch):
    """Follow-up 4: --resume when STEM.zip (COMPLETE) exists exits 2 with
    'This run is already complete: STEM.zip exists.' - before sign-in, with
    no request made."""
    import time
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'),
               '--metrics', _metrics_file(tmp_path), '--no-properties',
               '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest']
    real_request = _interrupt_after(monkeypatch, 1)
    assert cli.main(run_cmd) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    assert cli.main([*run_cmd, '--resume']) == 0
    capsys.readouterr()
    assert (tmp_path / 'harvest' / 'harvest.zip').exists()
    # The COMPLETE package refuses the resume: one line, exit 2, no request.
    mark = len(calls)
    code = cli.main([*run_cmd, '--resume'])
    captured = capsys.readouterr()
    assert code == 2
    assert (captured.out + captured.err).strip() == \
        'This run is already complete: harvest.zip exists.'
    assert calls[mark:] == []


def test_the_list_label_in_the_manifest_is_redacted_like_every_other_text(clustered, tmp_path,
                                                                          capsys, monkeypatch):
    """Fix 1 (finding 1): the manifest's and the provenance's list label (a
    user file's base name) passes through the run's full secrets at
    packaging time - a file name that carries the held password must not
    reach the ZIP, and every credential held at packaging redacts it.
    """
    import time
    import zipfile
    from ops_metric_harvest import cli
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    # The input files' names carry the held password.
    metrics = tmp_path / f'metrics-{PASSWORD}.csv'
    metrics.write_text('ResourceKind,statKeys\nVirtualMachine,cpu|usage_average\n',
                       encoding='utf-8')
    props = tmp_path / f'props-{PASSWORD}.csv'
    props.write_text('ResourceKind,propertyKeys\nVirtualMachine,summary|hostname\n',
                     encoding='utf-8')
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    out = tmp_path / 'harvest'
    code = cli.main(['run', '--server', url, '--user', USER, '--password-env',
                     'OMH_TEST_PASSWORD', '--out', str(out),
                     '--metrics', str(metrics), '--properties', str(props),
                     '--cluster', 'vc-harbor-01/Quay-A', '--days', '2',
                     '--name', 'harvest'])
    assert code == 0
    with zipfile.ZipFile(out / 'harvest.zip') as archive:
        manifest = archive.read('manifest.json').decode('utf-8')
        assert PASSWORD not in manifest, 'the manifest leaks the file name'
        assert 'metrics_source' in json.loads(manifest)
    with open(out / 'harvest.provenance.json', encoding='utf-8') as handle:
        provenance = handle.read()
        assert PASSWORD not in provenance


def test_a_resume_compares_no_properties_with_the_plan_in_both_directions(clustered, tmp_path,
                                                                          capsys, monkeypatch):
    """Fix 2 (finding 2): --no-properties is checked against the plan BEFORE
    sign-in, in both directions: a run that fetched properties cannot resume
    with the flag, and a run that skipped the phase cannot resume without
    it. Either mismatch is one line naming --no-properties, exit 2."""
    import time
    from ops_metric_harvest import cli
    from ops_metric_harvest.client import OpsClient
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)

    def run_cmd(out_name, *extra):
        return ['run', '--server', url, '--user', USER, '--password-env',
                'OMH_TEST_PASSWORD', '--out', str(tmp_path / out_name),
                '--cluster', 'vc-harbor-01/Quay-A', '--days', '2',
                '--name', 'harvest', *extra]

    def refuse(mark):
        code = cli.main(LAST[0])
        captured = capsys.readouterr()
        assert code == 2
        assert (captured.out + captured.err).strip() == \
            '--no-properties does not match the frozen plan; start a fresh run.'
        assert calls[mark:] == [], 'the refusal came after sign-in'
        capsys.readouterr()

    # Direction 1: the plan fetched the shipped properties; the resume
    # adds --no-properties.
    real_request = _interrupt_after(monkeypatch, 1)
    LAST = [run_cmd('props-run')]
    assert cli.main(LAST[0]) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    LAST[0] = [*LAST[0], '--resume', '--no-properties']
    refuse(len(calls))
    # The resume WITHOUT the flag still works.
    LAST[0] = [*run_cmd('props-run'), '--resume']
    assert cli.main(LAST[0]) == 0
    capsys.readouterr()
    # Direction 2: the plan skipped the phase; the resume omits the flag.
    real_request = _interrupt_after(monkeypatch, 1)
    LAST[0] = run_cmd('skip-run', '--no-properties')
    assert cli.main(LAST[0]) == 130
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    LAST[0] = [*run_cmd('skip-run'), '--resume']
    refuse(len(calls))
    # The resume WITH the flag still works.
    LAST[0] = [*run_cmd('skip-run'), '--resume', '--no-properties']
    assert cli.main(LAST[0]) == 0


def test_the_defaults_command_leaves_nothing_behind_when_a_shipped_list_cannot_be_read(
        tmp_path, capsys, monkeypatch):
    """Fix 3 (finding 5): both shipped lists are READ before anything is
    written, so a second list that cannot be read leaves nothing on disk -
    no complete metrics.csv, no empty properties.csv - and the retry works."""
    import os
    from ops_metric_harvest import cli, defaults
    real_read = defaults.read

    def bad_read(name):
        if name == defaults.PROPERTIES:
            raise FileNotFoundError('the shipped properties list cannot be read')
        return real_read(name)

    out = tmp_path / 'lists'
    monkeypatch.setattr(defaults, 'read', bad_read)
    code = cli.main(['defaults', '--out', str(out)])
    captured = capsys.readouterr()
    assert code == 1
    assert (captured.out + captured.err).strip()
    # Nothing this call could have created survives the failure.
    assert not os.path.exists(out / 'metrics.csv')
    assert not os.path.exists(out / 'properties.csv')
    monkeypatch.setattr(defaults, 'read', real_read)
    # The retry on clean ground succeeds.
    code = cli.main(['defaults', '--out', str(out)])
    assert code == 0
    assert os.path.exists(out / 'metrics.csv')
    assert os.path.exists(out / 'properties.csv')


def test_the_defaults_command_never_truncates_a_file_and_cleans_up_its_own(tmp_path, capsys,
                                                                            monkeypatch):
    """Fix 3 (finding 3): publication is exclusive - a target that appears
    between the check and the write is never truncated, and the file this
    call DID create is removed so a retry starts clean."""
    import os
    from ops_metric_harvest import cli
    out = tmp_path / 'lists'
    out.mkdir()
    (out / 'metrics.csv').write_text('stolen', encoding='utf-8')
    # The check misses the file; the exclusive create must catch it.
    monkeypatch.setattr(os.path, 'lexists', lambda p: False)
    code = cli.main(['defaults', '--out', str(out)])
    captured = capsys.readouterr()
    assert code == 2
    assert str(out / 'metrics.csv') in (captured.out + captured.err)
    # The pre-existing file is untouched, and no file of this call remains.
    assert (out / 'metrics.csv').read_text(encoding='utf-8') == 'stolen'
    assert not os.path.exists(out / 'properties.csv')


def test_every_list_refusal_names_both_the_list_and_its_flag(clustered, tmp_path, capsys,
                                                             monkeypatch):
    """Fix 5 (finding 7): every resume refusal about a list names the list
    AND its flag - changed shipped bytes, an unreadable shipped list, an
    unreadable user file, a digest mismatch."""
    import time
    from ops_metric_harvest import cli, defaults
    url, fixture, calls, control = clustered
    fixture.throttle_served = True
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(time, 'time', lambda: EPOCH_MS / 1000)
    run_cmd = ['run', '--server', url, '--user', USER, '--password-env',
               'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'harvest'),
               '--cluster', 'vc-harbor-01/Quay-A', '--days', '2', '--name', 'harvest']

    def interrupted_once(out_name='harvest'):
        real_request = _interrupt_after(monkeypatch, 1)
        assert cli.main([*run_cmd, '--out', str(tmp_path / out_name)]) == 130
        from ops_metric_harvest.client import OpsClient
        monkeypatch.setattr(OpsClient, '_request', real_request)
        capsys.readouterr()
        return [*run_cmd, '--out', str(tmp_path / out_name), '--resume']

    # Changed shipped metrics bytes: the refusal names the list and the flag.
    resume = interrupted_once()
    real_metrics = defaults.read_metrics
    monkeypatch.setattr(defaults, 'read_metrics',
                        lambda: b'ResourceKind,statKeys\nHostSystem,sys|uptime\n')
    code = cli.main(resume)
    captured = capsys.readouterr()
    monkeypatch.setattr(defaults, 'read_metrics', real_metrics)
    assert code == 2
    line = (captured.out + captured.err).strip()
    assert '--metrics' in line and 'shipped metrics list' in line, line
    capsys.readouterr()
    # Unreadable shipped properties list: names the list and the flag.
    resume = interrupted_once('unreadable')
    real_props = defaults.read_properties

    def dead_props():
        raise FileNotFoundError('the shipped properties list is gone')

    monkeypatch.setattr(defaults, 'read_properties', dead_props)
    code = cli.main(resume)
    captured = capsys.readouterr()
    monkeypatch.setattr(defaults, 'read_properties', real_props)
    assert code == 2
    line = (captured.out + captured.err).strip()
    assert '--properties' in line and 'shipped properties list' in line, line
    capsys.readouterr()
    # Unreadable user file: names the flag.
    metrics = tmp_path / 'metrics.csv'
    metrics.write_text('ResourceKind,statKeys\nVirtualMachine,cpu|usage_average\n',
                       encoding='utf-8')
    real_request = _interrupt_after(monkeypatch, 1)
    user_run = [*run_cmd, '--out', str(tmp_path / 'user-file'), '--metrics', str(metrics)]
    assert cli.main(user_run) == 130
    from ops_metric_harvest.client import OpsClient
    monkeypatch.setattr(OpsClient, '_request', real_request)
    capsys.readouterr()
    metrics.unlink()
    code = cli.main([*user_run, '--resume'])
    captured = capsys.readouterr()
    assert code == 2
    line = (captured.out + captured.err).strip()
    assert '--metrics' in line and 'cannot be read' in line, line


def test_the_duplicate_check_catches_a_key_repeated_across_rows():
    """Fix 7 (finding 9): the shipped-list duplicate check compares normalized
    (kind, key) pairs across the WHOLE file - the loader deduplicates across
    rows, so a per-row check would never see a repeat split over two lines,
    and whitespace around a cell is not a different key."""
    rows = [['ResourceKind', 'statKeys'],
            ['VirtualMachine', 'cpu|usage_average', 'cpu|not-a-real-key'],
            ['VirtualMachine', 'cpu|usage_average']]
    assert _repeated_pairs(rows) == {('VirtualMachine', 'cpu|usage_average')}
    # Split across rows with stray whitespace: the same pair.
    rows = [['ResourceKind', 'propertyKeys'],
            [' VirtualMachine ', ' summary|hostname '],
            ['VirtualMachine', 'summary|hostname']]
    assert _repeated_pairs(rows) == {('VirtualMachine', 'summary|hostname')}
    # A clean file has none.
    rows = [['ResourceKind', 'statKeys'], ['VirtualMachine', 'cpu|usage_average'],
            ['HostSystem', 'cpu|usage_average']]
    assert _repeated_pairs(rows) == set()
