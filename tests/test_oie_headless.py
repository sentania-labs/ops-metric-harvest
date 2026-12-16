"""Headless cluster discovery, selection and scope walking against the clustered estate.

The clustered fixture holds two vCenters with a duplicate cluster name, a powered-off
VM, a shared datastore, a vSAN cluster object and templates reachable only through the
parent-host property. Everything here runs over the loopback HTTP bridge; no live access.
"""
import csv

import pytest

from ops_metric_harvest import cli
from ops_metric_harvest.client import OpsClient
from ops_metric_harvest.oie_headless import (
    CLUSTER_CSV_COLUMNS, ClusterSelectorError, choose_clusters, list_clusters,
    match_selector, resolve_from, write_clusters_csv)
from tests.fixtures.oie_http import serve_fixture

PASSWORD = 'invented-password'
USER = 'invented-operator'


@pytest.fixture(scope='module')
def estate():
    with serve_fixture('clustered') as (url, fixture, calls, control):
        yield url, fixture, calls, control


@pytest.fixture()
def client(estate):
    made = OpsClient(estate[0], retries=1)
    made.login(USER, PASSWORD, 'Local Users')
    yield made
    made.release_token()


def read_csv(path):
    with open(path, newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


# ---------------------------------------------------------------------------
# Cluster listing and selectors
# ---------------------------------------------------------------------------


def test_listing_sees_the_duplicate_cluster_name_under_both_vcenters(client):
    clusters = list_clusters(client)
    labels = [(c.vcenter_name, c.cluster_name) for c in clusters]
    assert labels == [('vc-harbor-01', 'Quay-A'), ('vc-harbor-01', 'Quay-B'),
                      ('vc-harbor-02', 'Quay-A')]
    quay_a = [c for c in clusters if c.cluster_name == 'Quay-A']
    assert [(c.vcenter_name, c.mo_id) for c in quay_a] == [('vc-harbor-01', 'domain-c101'),
                                                           ('vc-harbor-02', 'domain-c201')]
    by_name = {c.cluster_name: c for c in clusters}
    assert by_name['Quay-B'].mo_id == 'domain-c102'


def test_clusters_csv_rows_carry_every_selector_form(client, tmp_path):
    clusters = list_clusters(client)
    path = tmp_path / 'clusters.csv'
    write_clusters_csv(str(path), clusters)
    with open(path, newline='', encoding='utf-8') as handle:
        header = handle.readline().strip().split(',')
    assert header == CLUSTER_CSV_COLUMNS
    rows = read_csv(str(path))
    assert len(rows) == 3
    quay_a = [r for r in rows if r['cluster_name'] == 'Quay-A']
    assert {r['vcenter_name'] for r in quay_a} == {'vc-harbor-01', 'vc-harbor-02'}
    assert all(r['cluster_resource_id'] and r['cluster_mo_id'] for r in rows)


def test_each_selector_form_resolves_to_one_cluster(client):
    clusters = list_clusters(client)
    by_id = {c.resource_id: c for c in clusters}
    harbor_a = by_id[[c.resource_id for c in clusters
                      if (c.vcenter_name, c.cluster_name) == ('vc-harbor-01', 'Quay-A')][0]]
    assert resolve_from(clusters, [harbor_a.resource_id]) == [harbor_a]
    assert resolve_from(clusters, ['vc-harbor-01/Quay-A']) == [harbor_a]
    assert resolve_from(clusters, ['vc-harbor-01/domain-c101']) == [harbor_a]
    # A second vCenter's cluster is found by its own name or object ID.
    other = [c for c in clusters if c.vcenter_name == 'vc-harbor-02'][0]
    assert resolve_from(clusters, ['vc-harbor-02/Quay-A']) == [other]
    assert resolve_from(clusters, ['vc-harbor-02/domain-c201']) == [other]
    # A unique bare name works; repeated selectors deduplicate.
    assert resolve_from(clusters, ['Quay-B', 'Quay-B']) == [
        c for c in clusters if c.cluster_name == 'Quay-B']


def test_ambiguous_and_missing_selectors_error_with_candidates(client):
    clusters = list_clusters(client)
    with pytest.raises(ClusterSelectorError) as excinfo:
        resolve_from(clusters, ['Quay-A'])
    message = str(excinfo.value)
    assert '2 clusters' in message
    assert 'vc-harbor-01/Quay-A (domain-c101)' in message
    assert 'vc-harbor-02/Quay-A (domain-c201)' in message
    with pytest.raises(ClusterSelectorError) as excinfo:
        resolve_from(clusters, ['no-such-cluster'])
    assert 'No cluster matches' in str(excinfo.value)
    assert 'vc-harbor-01/Quay-B (domain-c102)' in str(excinfo.value)
    with pytest.raises(ClusterSelectorError):
        resolve_from(clusters, ['vc-harbor-01/no-such'])
    # Matching is case-insensitive; the pair still disambiguates.
    assert len(match_selector(clusters, 'VC-HARBOR-01/quay-a')) == 1


def test_interactive_pick_lists_and_accepts_numbers(client):
    clusters = list_clusters(client)
    printed, answers = [], iter(['9', 'oops', '1, 3'])
    chosen = choose_clusters(clusters, input_fn=lambda prompt: next(answers),
                             print_fn=printed.append)
    assert [c.label for c in chosen] == ['vc-harbor-01/Quay-A', 'vc-harbor-02/Quay-A']
    assert printed[0].startswith('1. vc-harbor-01/Quay-A')
    assert any('from 1 to 3' in line for line in printed)
    assert any('Enter numbers' in line for line in printed)
    # A blank answer selects nothing.
    assert choose_clusters(clusters, input_fn=lambda prompt: '', print_fn=lambda *a: None) == []


# ---------------------------------------------------------------------------
# The clusters command
# ---------------------------------------------------------------------------


def test_cli_clusters_prints_and_writes_without_the_password(estate, tmp_path, capsys,
                                                             monkeypatch):
    url, _, calls, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    csv_path = tmp_path / 'clusters.csv'
    code = cli.main(['clusters', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--csv', str(csv_path)])
    captured = capsys.readouterr()
    assert code == 0
    assert 'vc-harbor-01/Quay-A' not in captured.out  # the label form is for scope
    assert 'Quay-A' in captured.out and 'domain-c101' in captured.out
    assert PASSWORD not in captured.out + captured.err
    assert len(read_csv(str(csv_path))) == 3
    for path in tmp_path.iterdir():
        assert PASSWORD not in path.read_text(encoding='utf-8', errors='ignore')
