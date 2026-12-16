"""Scale-run observations checked against explicit range and pass examples."""
from dataclasses import replace
import csv
import io
from pathlib import Path
from threading import Event, Lock
import time
import zipfile

import pytest

from ops_metric_harvest.client import OpsClientError, RequestCancelledError, SessionExpiredError
from ops_metric_harvest.engine import ExportPlan, Inventory
from ops_metric_harvest.oie_run import RunSettings, ScaleRun, estimate
from ops_metric_harvest.oie_csv import validate_csv_file
from ops_metric_harvest.oie_fixtures import EPOCH_MS, INTERVAL_MS
from ops_metric_harvest.session import Session
from tests.fixtures.oie_http import serve_fixture


class Reads:
    server = 'https://invented.example'
    retry_count = 0

    def __init__(self):
        self.calls = []
        self.failure = None
        self.delay = 0
        self.active = self.maximum = 0
        self.lock = Lock()
        self.conflict = False

    def _request(self, method, path, params=None, body=None, **options):
        if options['stop']():
            raise RequestCancelledError()
        with self.lock:
            self.calls.append((method, path, body))
            self.active += 1
            self.maximum = max(self.maximum, self.active)
        try:
            time.sleep(self.delay)
            if self.failure and path.endswith('/query'):
                raise self.failure
            if path.endswith('/statkeys'):
                return ['load', 'temperature']
            begin, end = body['begin'], body['end']
            stamps = list(range(begin, end + 1, 1000))
            data = [t // 1000 for t in stamps]
            if self.conflict and begin == 2000:
                data[0] = 99
            return {'values': [{'resourceId': body['resourceId'][0], 'stat-list': {'stat': [
                {'statKey': {'key': body['statKey'][0]}, 'timestamps': stamps, 'data': data,
                 'rollUpType': 'NONE'}]}}]}
        finally:
            with self.lock:
                self.active -= 1


def plan(tmp_path, n=1, keys=('load',)):
    return ExportPlan({'identifier': f'00000000-0000-4000-8000-{n:012d}',
                       'resourceKey': {'name': f'Object {n}', 'adapterKindKey': 'InventedAdapter',
                                       'resourceKindKey': 'InventedKind'}},
                      tuple({'key': k, 'keys': [k], 'unit': '%',
                             'latest': {k: [{'timestamp': 1000}, {'timestamp': 2000}]}} for k in keys),
                      (), 0, 6000, 'NONE', None, str(tmp_path), 'run', manifest=True)


def rows(result, name):
    with zipfile.ZipFile(result.path) as archive:
        return list(csv.DictReader(io.StringIO(archive.read(name).decode())))


def test_windows_trim_dedupe_and_mark_both_conflicts(tmp_path):
    client = Reads()
    client.conflict = True
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    result = run.run(client)
    assert result.status == 'COMPLETE'
    data = rows(result, 'metrics.csv')
    assert [(r['timestamp'][-7:], r['value'], r['conflict']) for r in data] == [
        ('00.000Z', '0', '0'), ('01.000Z', '1', '0'), ('02.000Z', '2', '1'),
        ('02.000Z', '99', '1'), ('03.000Z', '3', '0'), ('04.000Z', '4', '0'), ('05.000Z', '5', '0')]
    coverage = rows(result, 'coverage.csv')[0]
    assert (coverage['samples'], coverage['actual_interval_seconds'], coverage['largest_gap_seconds'], coverage['conflicts']) == ('7', '1', '1', '2')
    assert [(b['begin'], b['end']) for _, p, b in client.calls if p.endswith('/query')] == [(0, 2001), (2000, 4001), (4000, 6000)]
    with zipfile.ZipFile(result.path) as archive:
        archive.extractall(tmp_path / 'inspect')
    for name in result.files:
        validate_csv_file(str(tmp_path / 'inspect' / name))
    run.close()


def test_cancel_resume_only_missing_pairs_in_new_pass(tmp_path):
    client, cancelled = Reads(), Event()
    run = ScaleRun.create(client, [plan(tmp_path, n) for n in (1, 2, 3)], RunSettings(1, 2))
    partial = run.run(client, cancelled.is_set, lambda value: cancelled.set())
    assert partial.status == 'CANCELLED'
    assert [r['outcome'] for r in rows(partial, 'coverage.csv')] == ['returned', 'cancelled', 'cancelled']
    assert len(rows(partial, 'metrics.csv')) == 6
    assert 'NOT FINISHED' in (run.path / 'README.txt').read_text()
    path = run.path
    run.close()
    client.calls.clear()
    resumed = ScaleRun(path)
    complete = resumed.run(client)
    assert complete.status == 'COMPLETE' and Path(partial.path).exists()
    assert len(rows(complete, 'metrics.csv')) == 18
    assert {r['pass'] for r in rows(complete, 'metrics.csv')} == {'1', '2'}
    assert {b['resourceId'][0] for _, p, b in client.calls if p.endswith('/query')} == {
        plan(tmp_path, 2).obj['identifier'], plan(tmp_path, 3).obj['identifier']}
    assert [r['outcome'] for r in resumed.coverage(latest=True)] == ['returned'] * 3
    assert all(r['requested_rollup'] == 'NONE' for r in rows(complete, 'coverage.csv'))
    resumed.close()


def test_expiry_stops_dispatch_and_same_server_is_required(tmp_path):
    client = Reads()
    client.failure = SessionExpiredError('token rejected')
    run = ScaleRun.create(client, [plan(tmp_path, n) for n in range(1, 5)], RunSettings(1, 2))
    result = run.run(client)
    assert result.status == 'PARTIAL'
    assert len(client.calls) == 2
    assert len(rows(result, 'coverage.csv')) == 4
    assert {r['detail'] for r in rows(result, 'coverage.csv')} == {'session expired'}
    client.server = 'https://different.example'
    with pytest.raises(ValueError, match='original'):
        run.run(client)
    client.server = Reads.server
    client.failure = None
    assert run.run(client).status == 'COMPLETE'
    run.close()


def test_concurrency_bounded_and_overlapping_pairs_deduped(tmp_path):
    client = Reads()
    client.delay = .01
    plans = [plan(tmp_path, n) for n in range(1, 13)]
    run = ScaleRun.create(client, plans + plans, RunSettings(3, 2))
    result = run.run(client)
    assert client.maximum == 3
    assert len(rows(result, 'coverage.csv')) == 12
    assert len(rows(result, 'objects.csv')) == 12
    assert len(rows(result, 'metrics.csv')) == 72
    run.close()


@pytest.mark.parametrize('error,outcome', [(OpsClientError('HTTP 403 secret-body'), 'denied'),
                                          (OpsClientError('HTTP 503 secret-body'), 'failed')])
def test_failed_reads_never_complete_and_error_body_not_persisted(tmp_path, error, outcome):
    client = Reads()
    client.failure = error
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    result = run.run(client)
    assert result.status == 'PARTIAL'
    assert rows(result, 'coverage.csv')[0]['outcome'] == outcome
    assert 'secret-body' not in str(list(run.coverage()))
    assert b'secret-body' not in (run.path / 'run.sqlite').read_bytes()
    run.close()


def test_unsupported_is_distinct_from_empty(tmp_path):
    client = Reads()
    p = plan(tmp_path, keys=('absent',))
    run = ScaleRun.create(client, [p], RunSettings(1, 2))
    result = run.run(client)
    assert rows(result, 'coverage.csv')[0]['outcome'] == 'unsupported'
    assert len(client.calls) == 1
    run.close()


def test_estimate_uses_windows_cadence_and_never_guesses_unknown(tmp_path):
    p = plan(tmp_path)
    result = estimate([p, p, plan(tmp_path, 2)], RunSettings(2, 2), .5)
    assert result == {'objects': 2, 'series': 2, 'properties': 0, 'rows': 12, 'known_rows': 12,
                      'unknown_series': 0, 'requests': 8, 'seconds': 2}
    assert estimate([replace(p, metrics=({'keys': ['load']},))])['rows'] is None
    assert estimate([p], RunSettings(4, 2), .5)['seconds'] == 2


def test_fragment_tampering_refuses_complete_publication(tmp_path):
    client = Reads()
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    def tamper(value):
        with (run.path / '1-1.csv').open('ab') as output:
            output.write(b'changed\n')
    with pytest.raises(ValueError, match='NOT FINISHED'):
        run.run(client, progress=tamper)
    assert not (tmp_path / 'run.zip').exists()
    assert 'NOT FINISHED' in (run.path / 'README.txt').read_text()
    run.close()


def test_real_client_retry_and_property_only_without_history(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = Inventory(session.client).search('ledger-db-01', kind='VirtualMachine')[0]
        p = replace(plan(tmp_path), obj=obj, begin=EPOCH_MS-86400000, end=EPOCH_MS)
        control['failure'] = ('/resources/stats/query', 503, 'Transient failure')
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        # Use a fixture-advertised key; the runner itself has no adapter presets.
        run.close()
        p = replace(p, stem='retry', metrics=({'keys': ['cpu|usage_average'], 'unit': '%'},))
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        result = run.run(session.client)
        assert result.status == 'PARTIAL'
        assert calls.count(('POST', '/resources/stats/query')) == 3
        assert session.client.retry_count == 2
        run.close()
        control['failure'] = None
        p = replace(p, stem='properties', metrics=(), props=({'key': 'summary|guest|fullName', 'source_type': 'STRING'},))
        before = fixture.history_calls
        run = ScaleRun.create(session.client, [p])
        assert run.run(session.client).status == 'COMPLETE'
        assert fixture.history_calls == before
        run.close()
        session.logout()


def test_discovery_reads_the_real_statkeys_wrapper_and_tells_empty_from_unsupported(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        inv = Inventory(session.client)
        obj = next(o for o in inv.search('web-04') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
        full = 'virtualDisk:Aggregate of all instances|commandsAveraged_average'
        p = replace(plan(tmp_path), obj=obj, begin=EPOCH_MS - 86400000, end=EPOCH_MS,
                    metrics=({'keys': ['disk|requests', 'cpu|readyPct', full], 'unit': '%'},))
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        result = run.run(session.client)
        assert result.status == 'COMPLETE'
        # A listed key with no samples is empty; a key the object does not list is
        # unsupported; a full instanced key is fetched under its exact name.
        outcomes = {row['field_key']: row['outcome'] for row in run.coverage(latest=True)}
        assert outcomes == {'disk|requests': 'empty', 'cpu|readyPct': 'unsupported', full: 'returned'}
        assert ('POST', '/resources/stats/query') in calls
        run.close()
        session.logout()


def test_a_malformed_statkeys_answer_fails_discovery_not_unsupported(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        inv = Inventory(session.client)
        obj = next(o for o in inv.search('web-04') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
        control['override'] = (lambda method, path, body: path.endswith('/statkeys'), {'not': 'a wrapper'})
        p = replace(plan(tmp_path), obj=obj, begin=EPOCH_MS - 86400000, end=EPOCH_MS,
                    metrics=({'keys': ['cpu|usage_average'], 'unit': '%'},))
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        run.run(session.client)
        assert [row['outcome'] for row in run.coverage(latest=True)] == ['failed']
        assert ('POST', '/resources/stats/query') not in calls
        run.close()
        session.logout()


def test_a_statkeys_list_with_entries_that_are_not_key_objects_fails(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        inv = Inventory(session.client)
        obj = next(o for o in inv.search('web-04') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
        control['override'] = (lambda method, path, body: path.endswith('/statkeys'), [None, {}])
        p = replace(plan(tmp_path), obj=obj, begin=EPOCH_MS - 86400000, end=EPOCH_MS,
                    metrics=({'keys': ['cpu|usage_average'], 'unit': '%'},))
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        result = run.run(session.client)
        assert [row['outcome'] for row in run.coverage(latest=True)] == ['failed']
        assert result.status != 'COMPLETE'
        run.close()
        session.logout()


def test_discovery_still_reads_the_old_statkeys_map_shape(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        control['shapes'] = {'statkeys'}
        inv = Inventory(session.client)
        obj = next(o for o in inv.search('web-04') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
        p = replace(plan(tmp_path), obj=obj, begin=EPOCH_MS - 86400000, end=EPOCH_MS,
                    metrics=({'keys': ['cpu|usage_average'], 'unit': '%'},))
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        result = run.run(session.client)
        assert result.status == 'COMPLETE'
        assert [row['outcome'] for row in run.coverage(latest=True)] == ['returned']
        run.close()
        session.logout()


def test_flat_rollup_metadata_writes_the_unit_times_the_quantifier(tmp_path):
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('invented-operator', 'invented-password', 'Local Users')
        inv = Inventory(session.client)
        obj = next(o for o in inv.search('web-04') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
        control['override'] = (
            lambda method, path, body: path == '/resources/stats/query',
            {'values': [{'resourceId': obj['identifier'], 'stat-list': {'stat': [
                {'statKey': {'key': 'cpu|usage_average'}, 'timestamps': [EPOCH_MS - 1],
                 'data': [17.5], 'rollUpType': 'AVG',
                 'intervalUnit': 'MINUTES', 'intervalQuantifier': 5}]}}]})
        p = replace(plan(tmp_path), obj=obj, begin=EPOCH_MS - 3600000, end=EPOCH_MS,
                    metrics=({'keys': ['cpu|usage_average'], 'unit': '%'},),
                    rollup='AVG', interval=300)
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        result = run.run(session.client)
        metrics = rows(result, 'metrics.csv')
        # The older flat metadata counts its quantifier in the unit it names:
        # MINUTES 5 is 300 seconds, never the bare 5.
        assert metrics and {r['interval_seconds'] for r in metrics} == {'300'}
        run.close()
        session.logout()


def test_interrupt_keeps_every_pair_in_journal_then_resumes(tmp_path):
    client = Reads()
    run = ScaleRun.create(client, [plan(tmp_path, n) for n in (1, 2)], RunSettings(1, 2))
    def crash(value):
        raise RuntimeError('Interrupted window')
    with pytest.raises(RuntimeError, match='Interrupted'):
        run.run(client, progress=crash)
    assert [r['outcome'] for r in run.coverage()] == ['returned', 'failed']
    assert not (tmp_path / 'run.zip').exists()
    path = run.path
    run.close()
    reopened = ScaleRun(path)
    assert reopened.run(client).status == 'COMPLETE'
    assert len(list(reopened.coverage(latest=True))) == 2
    reopened.close()


def test_packaging_interruption_can_resume_without_fetch(tmp_path, monkeypatch):
    client = Reads()
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    original = run._package
    def interrupt(*args):
        raise OSError('Output unavailable')
    monkeypatch.setattr(run, '_package', interrupt)
    with pytest.raises(OSError):
        run.run(client)
    before = len(client.calls)
    monkeypatch.setattr(run, '_package', original)
    assert run.run(client).status == 'COMPLETE'
    assert len(client.calls) == before
    assert [p.name for p in tmp_path.glob('*.incomplete')] == ['run.run.incomplete']
    run.close()


def test_real_fixture_boundary_conflict_and_retention_gaps(tmp_path):
    with serve_fixture() as (url, fixture, _, _):
        session = Session(url, retries=3)
        session.login('invented-operator', 'invented-password', 'Local Users')
        # IDs come from the fixture API. The fixture's documented 11th VM owns
        # the changed sample stamped EPOCH_MS minus 12 hours (bucket end minus 1 ms).
        # The run begins one shifted stamp before that point so the window edge
        # lands on the sample: the runner retains it and the next window, which
        # begins on it, re-reads a different value.
        identifier = fixture._public_ids['vm-0011']
        obj = Inventory(session.client).search(identifier)[0]
        p = replace(plan(tmp_path), obj=obj, begin=EPOCH_MS - 86400000 + INTERVAL_MS - 1, end=EPOCH_MS,
                    metrics=({'keys': ['cpu|usage_average'], 'unit': '%'},))
        run = ScaleRun.create(session.client, [p], RunSettings(1, 43200, 3, 0))
        result = run.run(session.client)
        conflicts = [r for r in rows(result, 'metrics.csv') if r['conflict'] == '1']
        assert len(conflicts) == 2
        assert conflicts[0]['timestamp'] == conflicts[1]['timestamp']
        assert conflicts[0]['value'] != conflicts[1]['value']
        assert len(rows(result, 'metrics.csv')) == 289
        run.close()
        identifier = fixture._public_ids['vm-0003']
        obj = Inventory(session.client).search(identifier)[0]
        p = replace(p, obj=obj, stem='gap', begin=EPOCH_MS-30*86400000, rollup='AVG', interval=300)
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 0))
        result = run.run(session.client)
        coverage = rows(result, 'coverage.csv')[0]
        # A MINUTES request keeps the collected 5-minute series, holes aside;
        # the rolled rows carry the response's own cadence, never blank.
        assert coverage['requested_interval_seconds'] == '300'
        assert coverage['actual_interval_seconds'] == '300'
        assert int(coverage['largest_gap_seconds']) > 3600
        assert {r['interval_seconds'] for r in rows(result, 'metrics.csv')} == {'300'}
        run.close()
        session.logout()


def test_retry_backoff_can_be_cancelled_without_next_request(tmp_path, monkeypatch):
    with serve_fixture() as (url, _, calls, control):
        session = Session(url, retries=3)
        session.login('invented-operator', 'invented-password', 'Local Users')
        obj = Inventory(session.client).search('ledger-db-01', kind='VirtualMachine')[0]
        p = replace(plan(tmp_path), obj=obj, metrics=({'keys': ['cpu|usage_average']},),
                    begin=EPOCH_MS-86400000, end=EPOCH_MS)
        control['failure'] = ('/resources/stats/query', 429, 'Throttled', {'Retry-After': '99999'})
        cancel = Event()
        import ops_metric_harvest.client as client_module
        real_sleep = time.sleep
        def sleep(delay):
            # The HTTP fixture also uses time.sleep(0); only backoff triggers stop.
            if delay > 0:
                cancel.set()
            real_sleep(0)
        monkeypatch.setattr(client_module.time, 'sleep', sleep)
        run = ScaleRun.create(session.client, [p], RunSettings(1, 86400, 3, 30))
        assert run.run(session.client, cancel.is_set).status == 'CANCELLED'
        assert calls.count(('POST', '/resources/stats/query')) == 1
        run.close()
        session.logout()


def test_invalid_sample_reports_only_written_range(tmp_path):
    class InvalidReads(Reads):
        def _request(self, *args, **kwargs):
            data = super()._request(*args, **kwargs)
            if isinstance(data, dict) and data.get('values'):
                data['values'][0]['stat-list']['stat'][0]['data'][1] = float('nan')
            return data
    client = InvalidReads()
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    result = run.run(client)
    assert result.status == 'PARTIAL'
    data = rows(result, 'metrics.csv')
    coverage = rows(result, 'coverage.csv')[0]
    assert len(data) == 1 and coverage['samples'] == '1'
    assert coverage['detail'] == 'Invalid stats response'
    assert coverage['first_timestamp'] == coverage['last_timestamp'] == data[0]['timestamp']
    run.close()


def test_unequal_counts_keep_held_window_edge(tmp_path):
    class Unequal(Reads):
        def _request(self, method, path, params=None, body=None, **options):
            data = super()._request(method, path, params, body, **options)
            if isinstance(data, dict) and data.get('values') and body['begin'] == 2000:
                data['values'][0]['stat-list']['stat'][0]['data'].pop()
            return data
    client = Unequal()
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    result = run.run(client)
    assert result.status == 'PARTIAL'
    assert [int(r['value']) for r in rows(result, 'metrics.csv')] == [0, 1, 2]
    assert rows(result, 'coverage.csv')[0]['samples'] == '3'
    run.close()


def test_failed_create_leaves_no_run_folder_and_can_be_retried(tmp_path):
    client = Reads()
    bad = replace(plan(tmp_path), begin=6000, end=0)
    with pytest.raises(ValueError):
        ScaleRun.create(client, [bad], RunSettings(1, 2))
    assert not (tmp_path / 'run.run.incomplete').exists()
    with pytest.raises(ValueError):
        ScaleRun.create(client, [replace(plan(tmp_path), metrics=(), props=())], RunSettings(1, 2))
    assert not (tmp_path / 'run.run.incomplete').exists()
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    assert run.run(client).status == 'COMPLETE'
    run.close()


@pytest.mark.parametrize('stage', ['aggregate', 'zip'])
def test_cancel_while_saving_never_publishes_complete_and_resumes_without_reads(tmp_path, stage):
    client, cancel = Reads(), Event()
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    def progress(value):
        if value.phase == 'package' and stage == 'aggregate':
            cancel.set()
    def stop():
        return cancel.is_set() or (stage == 'zip' and (run.path / 'run.incomplete' / 'package.zip').exists())
    result = run.run(client, stop, progress)
    assert result.status == 'CANCELLED'
    assert not (tmp_path / 'run.zip').exists()
    assert 'NOT FINISHED' in (run.path / 'README.txt').read_text()
    assert list(run.coverage(latest=True))[0]['outcome'] == 'returned'
    assert validate_csv_file(str(run.path / 'run.incomplete' / 'coverage.csv')) == 1
    assert not (run.path / 'run.incomplete' / 'package.zip').exists()
    calls = len(client.calls)
    resumed = run.run(client)
    assert resumed.status == 'COMPLETE'
    assert len(client.calls) == calls
    assert len(rows(resumed, 'metrics.csv')) == 6
    assert [p.name for p in tmp_path.glob('*.incomplete')] == ['run.run.incomplete']
    run.close()


@pytest.mark.parametrize('packaged', [True, False])
def test_complete_keeps_recovery_folder_until_user_removes_it(tmp_path, packaged):
    client = Reads()
    run = ScaleRun.create(client, [replace(plan(tmp_path), manifest=packaged, objects=False)], RunSettings(1, 2))
    result = run.run(client)
    assert result.status == 'COMPLETE' and result.packaged == packaged and not result.recovery_path
    assert Path(result.path).is_file() and run.path.is_dir()
    assert (run.path / 'README.txt').read_text().splitlines()[0] == 'COMPLETE'
    assert list(run.coverage())[0]['samples'] == 6
    run.close()


@pytest.mark.parametrize('cancelled', [True, False])
def test_retained_recovery_is_named_in_result_and_readmes(tmp_path, cancelled):
    client = Reads()
    client.failure = OpsClientError('HTTP 503')
    run = ScaleRun.create(client, [plan(tmp_path)], RunSettings(1, 2))
    result = run.run(client, stop=lambda: cancelled)
    assert result.status == ('CANCELLED' if cancelled else 'PARTIAL')
    assert result.recovery_path == str(run.path.absolute())
    with zipfile.ZipFile(result.path) as archive:
        for text in [archive.read('README.txt').decode(), (run.path / 'README.txt').read_text()]:
            assert result.recovery_path in text and 'can be removed' in text
    run.close()
