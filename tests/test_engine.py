"""Single-object task against real loopback HTTP and the frozen CSV schema oracle."""
import csv
from dataclasses import replace
import io
import json
import zipfile
from uuid import UUID

import pytest

from ops_metric_harvest.session import Session
from ops_metric_harvest.engine import Inventory, ExportPlan, export_object, metric_samples, history, properties
from ops_metric_harvest.oie_fixtures import EPOCH_MS
from ops_metric_harvest.oie_csv import validate_csv_file
from tests.fixtures.oie_http import serve_fixture


@pytest.fixture
def connected():
    with serve_fixture() as (url, fixture, calls, control):
        session = Session(url, retries=1)
        session.login('harbor-operator', 'invented-password', 'Local Users')
        yield session, fixture, calls, control
        session.logout()


def task(session, tmp_path, name='ledger-db-01'):
    inv = Inventory(session.client)
    obj = next(o for o in inv.search(name) if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    metrics, props, error = inv.fields(obj)
    assert error is None
    metric = next(m for m in metrics if m['key'] == 'cpu|usage_average')
    prop = next(p for p in props if p['key'] == 'summary|guest|fullName')
    return ExportPlan(obj, (metric,), (prop,), EPOCH_MS-86400000, EPOCH_MS, 'NONE', None, str(tmp_path), 'ledger')


def read_zip(result):
    with zipfile.ZipFile(result.path) as archive:
        return {name: list(csv.DictReader(io.StringIO(archive.read(name).decode())))
                for name in archive.namelist() if name.endswith('.csv')}


def test_single_object_task_and_schema(connected, tmp_path):
    session, fixture, calls, _ = connected
    plan = task(session, tmp_path)
    assert fixture.history_calls == 0, 'Discovery must not fetch history'
    result, detail = export_object(session.client, plan)
    assert result.status == 'COMPLETE'
    rows = read_zip(result)
    assert len(rows['metrics.csv']) == 288  # 24 hours, five-minute fixture samples, exclusive end
    assert len(rows['properties.csv']) == 1
    assert len(rows['objects.csv']) == 1
    assert len(rows['coverage.csv']) == 2
    assert {r['object_id'] for file in rows.values() for r in file} == {plan.obj['identifier']}
    assert all(int(r['pass']) == 1 for r in rows['metrics.csv'])
    assert detail[0]['actual_interval_seconds'] == 300
    with zipfile.ZipFile(result.path) as archive:
        archive.extractall(tmp_path/'read')
    for name, data in rows.items():
        assert validate_csv_file(str(tmp_path/'read'/name)) == len(data)
    assert calls.count(('POST', '/auth/token/acquire')) == 1


def test_property_only_has_no_history(connected, tmp_path):
    session, fixture, _, _ = connected
    plan = replace(task(session, tmp_path), metrics=())
    result, _ = export_object(session.client, plan)
    assert result.status == 'COMPLETE'
    assert fixture.history_calls == 0
    assert 'metrics.csv' not in result.files
    assert len(read_zip(result)['properties.csv']) == 1


def test_metrics_only_plain_csv(connected, tmp_path):
    session, _, _, _ = connected
    plan = replace(task(session, tmp_path), props=(), objects=False)
    result, _ = export_object(session.client, plan)
    assert not result.packaged
    assert validate_csv_file(result.path) == 288


def test_cancel_keeps_finished_series_and_marks_rest(connected, tmp_path):
    session, _, _, _ = connected
    plan = task(session, tmp_path)
    progress = []
    result, _ = export_object(session.client, plan, lambda: bool(progress and progress[-1] == 1),
                              lambda done, total, key: progress.append(done))
    assert result.status == 'CANCELLED'
    rows = read_zip(result)
    assert len(rows['metrics.csv']) == 288
    assert [r['outcome'] for r in rows['coverage.csv']] == ['returned', 'cancelled']
    assert result.path.endswith('-CANCELLED.zip')


def test_failed_history_names_object_and_http_reason(connected, tmp_path):
    session, _, _, control = connected
    plan = task(session, tmp_path)
    control['failure'] = ('/resources/stats/query', 503, 'Service Unavailable')
    result, details = export_object(session.client, plan)
    assert result.status == 'PARTIAL'
    assert 'ledger-db-01' in details[0]['reason'] and 'HTTP 503' in details[0]['reason']
    assert details[1]['outcome'] == 'returned'
    assert read_zip(result)['coverage.csv'][0]['detail'] == 'HTTP 503'


def test_expiry_is_a_partial_export_not_a_cancellation(connected, tmp_path):
    session, _, calls, control = connected
    plan = task(session, tmp_path)
    before = len(calls)
    control['failure'] = ('/resources/stats/query', 401, 'Unauthorized')
    result, details = export_object(session.client, plan)
    assert session.state == 'expired'
    assert result.status == 'PARTIAL'
    assert result.path.endswith('-PARTIAL.zip')
    assert [d['outcome'] for d in details] == ['failed', 'failed']
    assert [d['expired'] for d in details] == [True, True]
    assert calls[before:] == [('POST', '/resources/stats/query')]
    coverage = read_zip(result)['coverage.csv']
    assert [r['outcome'] for r in coverage] == ['failed', 'failed']
    assert coverage[1]['detail'] == 'session expired'
    with zipfile.ZipFile(result.path) as archive:
        assert b'PARTIAL' in archive.comment
        readme = archive.read('README.txt').decode()
    assert readme.splitlines()[0].endswith('PARTIAL')
    assert 'Stopped because the session expired.' in readme
    assert 'cancelled' not in readme.lower().replace('failed, denied or cancelled', '')


def test_expiry_is_named_in_the_manifest(connected, tmp_path):
    session, _, _, control = connected
    plan = replace(task(session, tmp_path), manifest=True)
    control['failure'] = ('/resources/stats/query', 401, 'Unauthorized')
    result, _ = export_object(session.client, plan)
    with zipfile.ZipFile(result.path) as archive:
        manifest = json.loads(archive.read('manifest.json'))
    assert manifest['status'] == 'PARTIAL' and manifest['stopped_because'] == 'the session expired'


def test_only_a_403_is_denied(connected, tmp_path):
    session, _, _, control = connected
    control['failure'] = ('/resources/stats/query', 403, 'Forbidden')
    result, details = export_object(session.client, task(session, tmp_path))
    assert result.status == 'PARTIAL'
    assert [d['outcome'] for d in details] == ['denied', 'returned']
    assert not any(d['expired'] for d in details)


def test_uuid_identity_roundtrip_and_non_vmware_kind(connected):
    session, _, calls, _ = connected
    inv = Inventory(session.client)
    before = len(calls)
    kinds, sources = inv.resource_kinds(), session.client.list_adapter_instances()
    assert sorted(sources.values()) == ['sa-harbor-01', 'vc-harbor-01'] and 'StorageVolume' in kinds
    assert ('GET', '/adapters') in calls[before:] and ('GET', '/resources') not in calls[before:]
    obj = inv.search('ledger-db-01', kind='StorageVolume')[0]
    UUID(obj['identifier'])
    assert inv.search(obj['identifier']) == [obj]
    assert inv.details(obj)['PARENT']
    metrics, props, error = inv.fields(obj)
    assert error is None
    assert metrics and props


def test_field_discovery_reads_the_real_statkeys_wrapper(connected):
    session, _, _, _ = connected
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-04') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    metrics, _props, error = inv.fields(obj)
    assert error is None
    by_key = {m['key']: m for m in metrics}
    # The wrapper decodes to real keys: the literal 'stat-key' is never a field, and
    # a full instance key with colon and spaces survives discovery and fetches.
    assert 'stat-key' not in by_key
    full = 'virtualDisk:Aggregate of all instances|commandsAveraged_average'
    group = by_key['virtualDisk:*|commandsAveraged_average']
    assert group['keys'] == [full] and group['instances'] == ['Aggregate of all instances']
    stats = history(session.client, obj, full, EPOCH_MS - 3600000, EPOCH_MS, 'NONE', None)
    assert stats and all(len(stat['timestamps']) for stat in stats)


def test_a_malformed_statkeys_answer_fails_field_discovery(connected):
    session, _, _, control = connected
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-04') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    for malformed in ({'not': 'a wrapper'}, [None, {}], {'stat-key': [{'nope': 1}]}):
        control['override'] = (lambda method, path, body: path.endswith('/statkeys') and path.startswith('/resources/'),
                               malformed)
        metrics, props, error = inv.fields(obj)
        assert error is not None and not metrics and not props, malformed


def test_property_fields_reads_the_real_envelope(connected):
    session, _, _, _ = connected
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-01') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    metrics, props, error = inv.fields(obj)
    # The {"property": [...], "resourceId"} envelope decodes without crashing.
    assert error is None and props
    by_key = {p['key']: p for p in props}
    assert by_key['summary|guest|fullName']['value'] == 'Ubuntu 22.04.3 LTS'


def test_latest_properties_write_strings_and_numbers_alike(connected):
    session, _, _, _ = connected
    obj = Inventory(session.client).search('web-01')[0]
    got = properties(session.client, obj, ['summary|guest|fullName', 'config|hardware|numVirtualPhysDisk'])
    # The real answer: the string property carries "values", the numeric one
    # carries flat "data" floats. Both write their value and its timestamp.
    assert got['summary|guest|fullName'] == ('Ubuntu 22.04.3 LTS', EPOCH_MS)
    assert got['config|hardware|numVirtualPhysDisk'] == (2.0, EPOCH_MS)


def test_stat_interval_seconds_reads_the_nested_interval_unit():
    from ops_metric_harvest.engine import stat_interval_seconds
    assert stat_interval_seconds({'intervalUnit': {'intervalType': 'MINUTES', 'quantifier': 5}}) == 300
    assert stat_interval_seconds({'intervalUnit': {'intervalType': 'HOURS', 'quantifier': 1}}) == 3600
    assert stat_interval_seconds({'intervalUnit': {'intervalType': 'DAYS', 'quantifier': 1}}) == 86400
    # The older flat shape: a unit string whose quantifier counts that unit.
    assert stat_interval_seconds({'intervalUnit': 'MINUTES', 'intervalQuantifier': 5}) == 300
    assert stat_interval_seconds({'intervalUnit': 'HOURS', 'intervalQuantifier': 2}) == 7200
    assert stat_interval_seconds({'intervalUnit': 'BOGUS', 'intervalQuantifier': 5}) is None
    assert stat_interval_seconds({'rollUpType': 'NONE'}) is None


def test_a_requested_cadence_goes_out_in_the_real_interval_vocabulary():
    from ops_metric_harvest.engine import request_interval
    assert request_interval(300) == ('MINUTES', 5)
    assert request_interval(60) == ('MINUTES', 1)
    assert request_interval(3600) == ('HOURS', 1)
    assert request_interval(86400) == ('DAYS', 1)
    assert request_interval(45) == ('SECONDS', 45)


@pytest.mark.parametrize('interval, unit, quantifier', [(300, 'MINUTES', 5), (3600, 'HOURS', 1),
                                                        (86400, 'DAYS', 1)])
def test_the_rolled_request_sends_the_real_interval_fields_and_the_exact_key(connected, tmp_path,
                                                                             interval, unit, quantifier):
    session, _, _, control = connected
    bodies = []
    control['bodies'] = bodies
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-01') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    key = 'virtualDisk:Aggregate of all instances|commandsAveraged_average'
    plan = ExportPlan(obj, ({'key': key, 'name': 'Virtual Disk Commands Averaged', 'unit': 'number/sec',
                             'keys': [key], 'instances': ['Aggregate of all instances'], 'latest': {}},),
                      (), EPOCH_MS - 86400000, EPOCH_MS, 'AVG', interval, str(tmp_path), 'interval')
    result, _detail = export_object(session.client, plan)
    assert result.status == 'COMPLETE'
    # The request carries the cadence as intervalType/intervalQuantifier in the
    # real vocabulary, and the stat key exactly as given, colon and spaces intact.
    assert bodies
    for body in bodies:
        assert body['intervalType'] == unit and body['intervalQuantifier'] == quantifier
        assert body['statKey'] == [key]


def test_rolled_metrics_carry_the_interval_from_the_response(connected, tmp_path):
    session, _, _, _ = connected
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-01') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    metric = next(m for m in inv.fields(obj)[0] if m['key'] == 'cpu|usage_average')
    plan = ExportPlan(obj, (metric,), (), EPOCH_MS - 86400000, EPOCH_MS, 'AVG', 300,
                      str(tmp_path), 'rolled')
    result, _detail = export_object(session.client, plan)
    metrics = read_zip(result)['metrics.csv']
    # A rolled export never writes a blank interval: the response's own
    # intervalUnit object says MINUTES 5, which is 300 seconds.
    assert metrics and {r['interval_seconds'] for r in metrics} == {'300'}


def test_the_old_statkeys_map_shape_still_decodes(connected):
    session, _, _, control = connected
    control['shapes'] = {'statkeys'}
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-01') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    metrics, props, error = inv.fields(obj)
    assert error is None
    by_key = {m['key']: m for m in metrics}
    assert 'cpu|usage_average' in by_key
    full = 'virtualDisk:Aggregate of all instances|commandsAveraged_average'
    group = by_key['virtualDisk:*|commandsAveraged_average']
    assert group['keys'] == [full] and group['instances'] == ['Aggregate of all instances']
    control['shapes'] = set()


def test_flat_rollup_metadata_writes_the_unit_times_the_quantifier(connected, tmp_path):
    session, _, _, control = connected
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-01') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    control['override'] = (
        lambda method, path, body: path == '/resources/stats/query',
        {'values': [{'resourceId': obj['identifier'], 'stat-list': {'stat': [
            {'statKey': {'key': 'cpu|usage_average'}, 'timestamps': [EPOCH_MS - 1],
             'data': [17.5], 'rollUpType': 'AVG',
             'intervalUnit': 'MINUTES', 'intervalQuantifier': 5}]}}]})
    metric = next(m for m in inv.fields(obj)[0] if m['key'] == 'cpu|usage_average')
    plan = ExportPlan(obj, (metric,), (), EPOCH_MS - 3600000, EPOCH_MS, 'AVG', 300,
                      str(tmp_path), 'flat')
    result, _detail = export_object(session.client, plan)
    metrics = read_zip(result)['metrics.csv']
    # The older flat metadata counts its quantifier in the unit it names:
    # MINUTES 5 is 300 seconds, never the bare 5.
    assert metrics and {r['interval_seconds'] for r in metrics} == {'300'}


def test_a_get_properties_reply_without_the_envelope_fails_field_load(connected):
    session, _, _, control = connected
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('web-01') if o['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    control['override'] = (lambda method, path, body: path.endswith('/properties') and not path.startswith('/adapterkinds'),
                           {'unexpected': []})
    metrics, props, error = inv.fields(obj)
    # A reply that is neither the envelope nor a bare list is a field-load
    # error, never a silently emptied table.
    assert error is not None and not props
    control['override'] = None


def test_a_mixed_host_answer_writes_a_string_row_and_a_number_row(connected, tmp_path):
    session, _, _, _ = connected
    inv = Inventory(session.client)
    obj = next(o for o in inv.search('esx-harbor') if o['resourceKey']['resourceKindKey'] == 'HostSystem')
    _metrics, props, error = inv.fields(obj)
    assert error is None
    by_key = {p['key']: p for p in props}
    assert 'sys|shortVersion' in by_key and 'summary|numCpuCore' in by_key
    plan = ExportPlan(obj, (), (by_key['sys|shortVersion'], by_key['summary|numCpuCore']),
                      EPOCH_MS - 86400000, EPOCH_MS, 'NONE', None, str(tmp_path), 'host')
    result, _detail = export_object(session.client, plan)
    rows = read_zip(result)
    by = {r['property_key']: r for r in rows['properties.csv']}
    assert by['sys|shortVersion']['value'] == '9.1.0'
    assert by['sys|shortVersion']['value_kind'] == 'text'
    assert by['summary|numCpuCore']['value'] == '16.0'
    assert by['summary|numCpuCore']['value_kind'] == 'number'
    # Each row carries its own timestamp, and both pairs return.
    assert all(r['source_timestamp'] for r in rows['properties.csv'])
    assert {r['field_key']: r['outcome'] for r in rows['coverage.csv']} == {
        'sys|shortVersion': 'returned', 'summary|numCpuCore': 'returned'}


def test_samples_deduplicate_trim_and_keep_conflicts():
    stats = [{'timestamps': [0, 1, 1, 2, 3], 'data': [9, 10, 10, 12, 13]},
             {'timestamps': [1, 2], 'data': [11, 12]}]
    rows = list(metric_samples(stats, 1, 3))
    assert [(t, v, conflict) for t, v, _, conflict in rows] == [(1, 10, 1), (1, 11, 1), (2, 12, 0)]


def test_duplicate_names_are_told_apart_by_adapter_instance_and_path(connected):
    session, _, _, _ = connected
    inv = Inventory(session.client)
    sources = session.client.list_adapter_instances()
    rows = inv.search('ledger-db-01')
    paths = inv.paths(rows, sources)
    assert len(rows) >= 2 and set(paths) == {o['identifier'] for o in rows}
    assert {p.split(' › ')[0] for p in paths.values()} == {'vc-harbor-01', 'sa-harbor-01'}
    assert all(' › ' in p for p in paths.values())
    unique = inv.search('esx-prod')
    assert inv.paths(unique, sources) == {}


def test_formula_key_cannot_reach_export_files(connected, tmp_path):
    session, _, _, _ = connected
    plan = task(session, tmp_path)
    metric = dict(plan.metrics[0], key='=1+1', keys=['=1+1'])
    plan = replace(plan, metrics=(metric,), props=())
    with pytest.raises(ValueError, match='spreadsheet formula character'):
        export_object(session.client, plan)
    for path in tmp_path.rglob('*.csv'):
        assert '=1+1' not in path.read_text(encoding='utf-8-sig')
