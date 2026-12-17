"""Scope contract oracles: hand-worked graphs plus the independent Harbor API walk."""
import csv
import zipfile
from uuid import NAMESPACE_URL, uuid5

import pytest

from ops_metric_harvest.client import OpsClient, OpsClientError, SessionExpiredError
from ops_metric_harvest.oie_csv import validate_csv_file, format_row
from ops_metric_harvest.oie_export import ExportWriter
from ops_metric_harvest.oie_fixtures import make_server, FixtureError
from ops_metric_harvest.oie_scope import resolve_scope, cross_check_lines
from tests.fixtures.oie_http import serve_fixture


def obj(key, kind='node'):
    return dict(resourceId=key, name='duplicate', adapterKind='invented', resourceKind=kind)


def raw(value):
    return dict(identifier=value['resourceId'], resourceKey=dict(name=value['name'],
                adapterKindKey=value['adapterKind'], resourceKindKey=value['resourceKind']))


class GraphClient:
    def __init__(self, edges, kinds=None, failed=(), mismatch=()):
        self.edges, self.kinds = edges, kinds or {}
        self.failed, self.mismatch, self.calls = set(failed), set(mismatch), []

    def bulk_relationship_page(self, ids, relationship, page=0, page_size=1000, max_depth=10):
        self.calls.append((tuple(ids), relationship, page))
        if relationship == 'CHILD' and self.failed.intersection(ids):
            raise OpsClientError('HTTP 403 Forbidden')
        table = self.edges if relationship in ('CHILD', 'DESCENDANT') else [(b, a) for a, b in self.edges]
        rows = []
        for root in ids:
            frontier, visited = [root], {root}
            for _ in range(max_depth if relationship in ('DESCENDANT', 'ANCESTOR') else 1):
                nxt = []
                for source in frontier:
                    for a, b in table:
                        if a != source:
                            continue
                        rows.append(dict(resource=raw(obj(b, self.kinds.get(b, 'node'))), relatedResources=[a]))
                        if b not in visited:
                            visited.add(b)
                            nxt.append(b)
                frontier = nxt
        if relationship in ('DESCENDANT', 'ANCESTOR'):
            rows = [r for r in rows if r['resource']['identifier'] not in self.mismatch]
        # Deliberately cap below requested size, as a real server may.
        size = min(page_size, 2)
        return dict(relations=rows[page*size:(page+1)*size], has_next=(page+1)*size < len(rows))


def memberships(result):
    return {(m.root_id, m.object_id): (m.depth, m.via_unexported) for m in result.memberships}


def test_shared_cycle_duplicate_names_shortest_depth_and_unique_queries():
    # Hand-worked oracle: A and B share C and D; C-D-C must terminate.
    client = GraphClient([('a', 'c'), ('b', 'c'), ('c', 'd'), ('d', 'c')])
    result = resolve_scope(client, [obj('a'), obj('b'), obj('a')], direction='down', max_depth=5)
    assert result.complete
    assert set(result.objects) == {'a', 'b', 'c', 'd'}
    assert result.shared_ids == {'c', 'd'}
    assert memberships(result) == {('a', 'a'): (0, False), ('a', 'c'): (1, False),
        ('a', 'd'): (2, False), ('b', 'b'): (0, False), ('b', 'c'): (1, False), ('b', 'd'): (2, False)}
    first_pages = [ids for ids, relation, page in client.calls if relation == 'CHILD' and page == 0]
    assert first_pages == [('a', 'b'), ('c',), ('d',)]


def test_kind_filter_does_not_prune_intermediates_and_clean_longer_path():
    edges = [('a', 'x'), ('x', 'z'), ('a', 'b'), ('b', 'c'), ('c', 'z')]
    client = GraphClient(edges, {'x': 'omitted'})
    short = resolve_scope(client, [obj('a')], direction='down', max_depth=2,
                          export_kinds=[('invented', 'node')])
    assert memberships(short)[('a', 'z')] == (2, True)
    assert 'x' not in short.objects
    assert all('x' not in edge for edge in short.relationships)
    longer = resolve_scope(client, [obj('a')], direction='down', max_depth=3,
                           export_kinds=[('invented', 'node')])
    assert memberships(longer)[('a', 'z')] == (2, False)
    assert longer.complete  # Independent count includes traversed, omitted kinds.


def test_direction_up_keeps_parent_child_csv_orientation():
    client = GraphClient([('a', 'b'), ('b', 'c')])
    result = resolve_scope(client, [obj('c')], direction='up', max_depth=2)
    assert set(result.relationships) == {('a', 'b'), ('b', 'c')}
    assert memberships(result)[('c', 'a')] == (2, False)
    assert result.complete


def test_failed_batch_isolated_per_object_and_cross_check_difference_visible():
    client = GraphClient([('a', 'b'), ('a', 'c'), ('b', 'd'), ('c', 'e')], failed=['b'])
    result = resolve_scope(client, [obj('a')], direction='down', max_depth=3)
    assert set(result.objects) == {'a', 'b', 'c', 'e'}
    assert [(f.object_id, f.relationship) for f in result.failures] == [('b', 'CHILD')]
    assert '403' in result.failures[0].detail
    assert result.cross_checks[0].only_independent == {'d'}
    assert not result.complete
    mismatch = resolve_scope(GraphClient([('a', 'b')], mismatch=['b']), [obj('a')],
                             direction='down', max_depth=1)
    assert mismatch.cross_checks[0].only_walked == {'b'}
    assert not mismatch.complete


def test_a_fifty_object_mismatch_keeps_the_details_short():
    # Fix 2: when a real mismatch remains, scope_details stays small - per side
    # the count per kind and at most the first 5 IDs, never one long string of
    # every ID. Here 50 of the root's 60 children go missing from DESCENDANT.
    edges = [('a', f'c{n:02d}') for n in range(60)]
    hidden = [f'c{n:02d}' for n in range(10, 60)]
    result = resolve_scope(GraphClient(edges, mismatch=hidden), [obj('a')],
                           direction='down', max_depth=2)
    assert not result.complete
    lines = cross_check_lines(result.cross_checks)
    assert len(lines) == 1
    line = lines[0]
    assert 'only walked: 50 (invented/node x50)' in line
    assert 'c10' in line and 'c14' in line and '(+45 more)' in line
    assert 'c15' not in line and 'c59' not in line
    assert 'only independent: none' in line
    assert len(line) < 300


def test_zero_depth_filters_and_cancel():
    client = GraphClient([('a', 'b')])
    zero = resolve_scope(client, [obj('a')], direction='down', max_depth=0)
    assert client.calls == [] and memberships(zero) == {('a', 'a'): (0, False)}
    assert zero.complete
    empty = resolve_scope(client, [obj('a')], direction='down', max_depth=1, export_kinds=[])
    assert not empty.objects and not empty.memberships and empty.complete
    omitted = resolve_scope(client, [obj('a')], direction='down', max_depth=1, left_out_objects=['a'])
    assert memberships(omitted) == {('a', 'b'): (1, True)}
    stopped = resolve_scope(client, [obj('a')], direction='down', max_depth=2, should_stop=lambda: True)
    assert stopped.cancelled and not stopped.complete


def test_expiry_propagates_and_failed_cross_check_is_unknown():
    class Broken(GraphClient):
        def bulk_relationship_page(self, ids, relationship, **kwargs):
            if relationship == 'DESCENDANT':
                raise OpsClientError('HTTP 503 Service Unavailable')
            return super().bulk_relationship_page(ids, relationship, **kwargs)
    result = resolve_scope(Broken([]), [obj('a')], direction='down', max_depth=1)
    assert result.cross_checks[0].independent_count is None
    assert result.failures[0].relationship == 'DESCENDANT'
    class Expired(GraphClient):
        def bulk_relationship_page(self, *args, **kwargs):
            raise SessionExpiredError('Session ended')
    with pytest.raises(SessionExpiredError):
        resolve_scope(Expired([]), [obj('a')], direction='down', max_depth=1)


@pytest.mark.parametrize('kwargs', [dict(direction='sideways', max_depth=1),
    dict(direction='down', max_depth=11), dict(direction='down', max_depth=True),
    dict(direction='down', max_depth=1, batch_size=0)])
def test_invalid_walk_settings(kwargs):
    with pytest.raises(ValueError):
        resolve_scope(GraphClient([]), [obj('a')], **kwargs)


def test_http_fixture_two_roots_and_csv_package(tmp_path):
    # Real OpsClient over loopback, invented Harbor estate, server-capped pages.
    with serve_fixture() as (url, fixture, calls, _):
        client = OpsClient(url, token='invented', retries=1)
        roots = [obj(fixture._public_ids[key]) for key in ('ccr-a', 'ccr-b')]
        result = resolve_scope(client, roots, direction='down', max_depth=10)
    assert {fixture._public_ids['ds-0001'], fixture._public_ids['ds-0002']} <= result.shared_ids
    assert fixture._public_ids['vm-0001'] in result.shared_ids
    assert result.complete
    assert all(c.matches for c in result.cross_checks)
    writer = ExportWriter(str(tmp_path), 'scope', files=['relationships.csv', 'roots.csv'], expanded=True)
    result.write_csv(writer)
    packaged = writer.finish('COMPLETE')
    with zipfile.ZipFile(packaged.path) as archive:
        for name, count in [('relationships.csv', len(result.relationships)), ('roots.csv', len(result.memberships))]:
            path = tmp_path / name
            path.write_bytes(archive.read(name))
            assert validate_csv_file(str(path)) == count
            with path.open() as handle:
                assert len(list(csv.DictReader(handle))) == count
        assert b'Paths through omitted kinds' in archive.read('README.txt')
    assert ('POST', '/resources/bulk/relationships') in calls


@pytest.mark.parametrize('root', ['ccr-a', 'sa-0001'])
def test_large_fixture_both_hierarchies_independent_set(root):
    # Fixture transport executes the production client method. The fixture's deep
    # traversal is an independent oracle, not the resolver's cached graph.
    fixture = make_server('large', uuid_ids=False)
    client = OpsClient('http://harbor.example')
    def request(method, path, params=None, body=None):
        try:
            return fixture.handle(method, path, params, body)
        except FixtureError as exc:
            raise OpsClientError(f'HTTP {exc.status}: {exc.reason}') from exc
    client._request = request
    result = resolve_scope(client, [obj(root)], direction='down', max_depth=10)
    assert result.traversed_count > 500
    assert len(result.objects) == len(set(result.objects))
    assert len(result.cross_checks) == 1
    check = result.cross_checks[0]
    assert not check.only_walked
    if result.failures:
        assert check.only_independent  # Denied host descendants are explicitly missing.
    else:
        assert result.complete


def test_csv_required_flags_depth_and_ids():
    uid = str(uuid5(NAMESPACE_URL, 'https://harbor.example/root'))
    row = dict(root_id=uid, object_id=uid, depth=0, via_unexported=False)
    assert format_row('roots.csv', row) == [uid, uid, '0', '0']
    for changes in [dict(depth=-1), dict(depth=True), dict(via_unexported=None), dict(object_id='bad')]:
        with pytest.raises(ValueError):
            format_row('roots.csv', dict(row, **changes))


@pytest.mark.parametrize('cancelled', [False, True])
def test_incomplete_scope_cannot_publish_complete(tmp_path, cancelled):
    uid = str(uuid5(NAMESPACE_URL, 'https://harbor.example/root'))
    client = GraphClient([], failed=[uid])
    result = resolve_scope(client, [obj(uid)], direction='down', max_depth=1,
                           should_stop=(lambda: True) if cancelled else None)
    writer = ExportWriter(str(tmp_path), 'scope', files=['relationships.csv', 'roots.csv'], expanded=True)
    result.write_csv(writer)
    with pytest.raises(ValueError, match='scope resolution is incomplete'):
        writer.finish('COMPLETE')
    status = 'CANCELLED' if cancelled else 'PARTIAL'
    packaged = writer.finish(status)
    assert packaged.status == status and status in packaged.path
    with zipfile.ZipFile(packaged.path) as archive:
        assert archive.read('README.txt').startswith(f'oie-csv/1.0 {status}'.encode())
        assert b'Scope resolution is incomplete' in archive.read('README.txt')


def test_overlapping_roots_preserve_each_depth_limit():
    client = GraphClient([('a', 'b'), ('b', 'c'), ('c', 'd'), ('d', 'e')])
    result = resolve_scope(client, [obj('a'), obj('c')], direction='down', max_depth=2)
    assert memberships(result) == {('a', 'a'): (0, False), ('a', 'b'): (1, False),
        ('a', 'c'): (2, False), ('c', 'c'): (0, False), ('c', 'd'): (1, False), ('c', 'e'): (2, False)}
    assert result.complete


def test_omitted_kinds_tally_by_depth_and_readme_states_it(tmp_path):
    # Hand-worked: a reaches x1 and x2 (level 1), x1 reaches x3 (level 2), x3 reaches z (level 3).
    a, x1, x2, x3, z = (str(uuid5(NAMESPACE_URL, f'https://harbor.example/{n}')) for n in ('a', 'x1', 'x2', 'x3', 'z'))
    client = GraphClient([(a, x1), (a, x2), (x1, x3), (x3, z)], {k: 'omitted' for k in (x1, x2, x3)})
    result = resolve_scope(client, [obj(a)], direction='down', max_depth=3,
                           export_kinds=[('invented', 'node')])
    assert [(o.adapter_kind, o.resource_kind, o.depth, o.count) for o in result.omitted_kinds] == [
        ('invented', 'omitted', 1, 2), ('invented', 'omitted', 2, 1)]
    assert set(result.objects) == {a, z}
    assert memberships(result)[(a, z)] == (3, True)
    everything = resolve_scope(client, [obj(a)], direction='down', max_depth=3)
    assert everything.omitted_kinds == []
    writer = ExportWriter(str(tmp_path), 'scope', files=['relationships.csv', 'roots.csv'], expanded=True)
    result.write_csv(writer)
    with zipfile.ZipFile(writer.finish('COMPLETE').path) as archive:
        readme = archive.read('README.txt').decode()
    assert 'Traversed but not exported' in readme
    assert 'invented/omitted at depth 1: 2' in readme and 'invented/omitted at depth 2: 1' in readme
    writer = ExportWriter(str(tmp_path), 'all', files=['relationships.csv', 'roots.csv'], expanded=True)
    everything.write_csv(writer)
    with zipfile.ZipFile(writer.finish('COMPLETE').path) as archive:
        assert 'Traversed but not exported' not in archive.read('README.txt').decode()


def test_omitted_root_and_up_direction_counted_at_their_levels():
    client = GraphClient([('a', 'b'), ('b', 'c')], {'a': 'top', 'b': 'mid'})
    result = resolve_scope(client, [obj('c')], direction='up', max_depth=2,
                           export_kinds=[('invented', 'node')])
    assert [(o.resource_kind, o.depth, o.count) for o in result.omitted_kinds] == [('mid', 1, 1), ('top', 2, 1)]
    hidden_root = resolve_scope(client, [obj('a', 'top')], direction='down', max_depth=1,
                                export_kinds=[('invented', 'node')])
    assert sorted((o.resource_kind, o.depth, o.count) for o in hidden_root.omitted_kinds) == [
        ('mid', 1, 1), ('top', 0, 1)]
