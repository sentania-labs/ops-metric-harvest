"""Headless cluster discovery, selection and scope walking against the clustered estate.

The clustered fixture holds two vCenters with a duplicate cluster name, a powered-off
VM, a shared datastore, a vSAN cluster object and templates reachable only through the
parent-host property. Everything here runs over the loopback HTTP bridge; no live access.
"""
from collections import Counter
import copy
import csv
import json
import os

import pytest

from ops_metric_harvest import cli
from ops_metric_harvest.client import OpsClient
from ops_metric_harvest.oie_csv import validate_csv_file
from ops_metric_harvest.oie_headless import (
    CLUSTER_CSV_COLUMNS, PARENT_HOST_KEY, POWER_KEY, TEMPLATE_FLAG_KEY, ClusterRow,
    ClusterSelectorError, ScopeTables, _identifier, choose_clusters, cluster_inventory,
    crosswalk_rows, expand_cluster, find_templates, list_clusters, match_selector,
    merge_templates, properties_latest, resolve_from, search_rows, scope_provenance,
    walk_scope, write_clusters_csv, write_provenance)
from tests.fixtures.oie_http import serve_fixture

PASSWORD = 'invented-password'
QUOTED_PASSWORD = 'invented-"quoted-password'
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


def test_tls_flags_reach_the_client(estate, tmp_path, capsys, monkeypatch):
    """Step 3: ``--ca-bundle FILE`` and ``--insecure`` parse on both commands
    and reach the client; --insecure prints exactly one warning line."""
    import argparse

    import ops_metric_harvest.client as client_module
    from ops_metric_harvest.client import OpsClient as RealClient
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)

    # Both commands parse the flags into their arguments.
    captured = []
    with monkeypatch.context() as parsing:
        parsing.setattr(cli, '_connect', lambda args: captured.append(args))
        for command, extra in (('clusters', []), ('scope', ['--out', str(tmp_path / 'tls')])):
            cli.main([command, '--server', url, '--user', USER,
                      '--password-env', 'OMH_TEST_PASSWORD',
                      '--ca-bundle', str(tmp_path / 'ca.pem'), '--insecure'] + extra)
            assert captured, f'{command} parsed no arguments'
            assert captured[-1].ca_bundle == str(tmp_path / 'ca.pem')
            assert captured[-1].insecure

    # _connect passes them to the client; --insecure warns once on stderr.
    seen = []

    class _Client:
        def __init__(self, server, **kwargs):
            seen.append(dict(kwargs, server=server))

        def login(self, *args):
            pass

    monkeypatch.setattr(client_module, 'OpsClient', _Client)
    base = dict(auth_source=None, user=USER, password_env='OMH_TEST_PASSWORD')
    assert cli._connect(argparse.Namespace(server=url, ca_bundle=str(tmp_path / 'ca.pem'),
                                           insecure=False, **base)) is not None
    assert seen[-1] == {'server': url, 'verify': True, 'ca_bundle': str(tmp_path / 'ca.pem')}
    capsys.readouterr()
    assert cli._connect(argparse.Namespace(server=url, ca_bundle=None, insecure=True,
                                           **base)) is not None
    assert seen[-1] == {'server': url, 'verify': False, 'ca_bundle': None}
    # The client itself prints exactly one warning line when verification is off.
    RealClient(url, verify=False)
    warnings = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(warnings) == 1 and 'insecure' in warnings[0]


def test_connect_holds_the_user_and_password_for_a_later_sign_in(estate, monkeypatch):
    """Rule 6: the credentials a re-sign-in needs are held in memory by
    _connect - the user name beside the password - and never in a file."""
    import argparse
    import ops_metric_harvest.client as client_module
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    seen = []

    class _Client:
        def __init__(self, server, **kwargs):
            pass

        def login(self, *args):
            seen.append(args)

    monkeypatch.setattr(client_module, 'OpsClient', _Client)
    args = argparse.Namespace(server=url, ca_bundle=None, insecure=False,
                              auth_source='Harbor LDAP', user=USER,
                              password_env='OMH_TEST_PASSWORD')
    assert cli._connect(args) is not None
    assert args._sign_in_user == USER and args._sign_in_password == PASSWORD
    assert seen == [(USER, PASSWORD, 'Harbor LDAP')]


def test_the_re_sign_in_signs_in_with_the_held_credentials_and_shares_the_token(
        capsys, monkeypatch):
    """Rules 6 and 8: the run's re-sign-in signs back in through the client
    with the held credentials - no prompt, no file - the new token joins the
    run's secrets while the old one stays, the sign-in count grows, and the
    one line it prints names neither the user, the password nor a token."""
    import argparse

    class _Client:
        def __init__(self):
            self.token = 'first-invented-token'
            self.logins = []

        def login(self, user, password, auth_source=None):
            self.logins.append((user, password, auth_source))
            self.token = 'second-invented-token'
            return self.token

    client = _Client()
    args = argparse.Namespace(_sign_in_user=USER, _sign_in_password=PASSWORD,
                              auth_source='Harbor LDAP')
    secrets = ['first-invented-token', PASSWORD]
    sign_ins = [1]
    cli._build_relogin(client, args, secrets, sign_ins)()
    # One sign-in with exactly the held credentials, and nothing else.
    assert client.logins == [(USER, PASSWORD, 'Harbor LDAP')]
    # The new token joins the list; the old token and the password stay.
    assert secrets == ['first-invented-token', PASSWORD, 'second-invented-token']
    assert sign_ins == [2]
    # The one line, and nothing in it identifies anyone or anything held.
    out = capsys.readouterr().out
    assert out == 'Session expired; signed in again.\n'
    for held in (USER, PASSWORD, 'first-invented-token', 'second-invented-token'):
        assert held not in out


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


def test_plain_http_is_refused_unless_the_host_is_loopback(estate, tmp_path, capsys,
                                                           monkeypatch):
    """Finding 2: an http:// server that is not loopback is refused before any
    request is sent - the GUI's rule, reused by both headless commands."""
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    argvs = [['clusters', '--server', 'http://ops.example.test', '--user', USER,
              '--password-env', 'OMH_TEST_PASSWORD'],
             ['scope', '--server', 'http://ops.example.test', '--user', USER,
              '--password-env', 'OMH_TEST_PASSWORD', '--out', str(tmp_path / 'plain')]]
    for argv in argvs:
        code = cli.main(argv)
        captured = capsys.readouterr()
        assert code == 1
        assert 'HTTPS is required' in captured.err
        # No request went out: a refused server never yields a network error.
        assert 'Network error' not in captured.err
    # Loopback plain HTTP remains allowed: the fixture estate itself runs on it.
    url = estate[0]
    assert url.startswith('http://127.0.0.1:')


def test_sign_in_errors_never_print_the_response_body(estate, tmp_path, capsys, monkeypatch):
    """Finding 1: a 403 on the token request whose body echoes a password
    containing a double quote - the console gets the HTTP status and 'sign-in
    failed', never the body, the password or its escaped form."""
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', QUOTED_PASSWORD)
    control['failure'] = ('/auth/token/acquire', 403, QUOTED_PASSWORD + ' echoed by the server')
    argvs = [['clusters', '--server', url, '--user', USER, '--password-env', 'OMH_TEST_PASSWORD'],
             ['scope', '--server', url, '--user', USER, '--password-env', 'OMH_TEST_PASSWORD',
              '--out', str(tmp_path / 'signin')]]
    try:
        for argv in argvs:
            code = cli.main(argv)
            captured = capsys.readouterr()
            text = captured.out + captured.err
            assert code == 1, text
            assert QUOTED_PASSWORD not in text
            assert '\\"' not in text and 'echoed by the server' not in text
            assert 'HTTP 403' in text and 'sign-in failed' in text
            lines = [line for line in text.splitlines() if line.strip()]
            assert len(lines) == 1, text
    finally:
        control['failure'] = None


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


def test_the_clusters_csv_guards_formula_looking_text(tmp_path):
    """Finding 10: the listing CSV goes through the shared CSV writer's text
    guard - a cluster name a spreadsheet would read as a formula is written
    with the leading apostrophe, like every other guarded CSV in the tool."""
    row = ClusterRow(resource_id='res-1', cluster_name='=1+1', vcenter_name='vc-harbor-01',
                     vcenter_id='vc-1', mo_id='domain-c101')
    path = tmp_path / 'clusters.csv'
    write_clusters_csv(str(path), [row])
    assert read_csv(str(path))[0]['cluster_name'] == "'=1+1"


# ---------------------------------------------------------------------------
# Scope expansion, the templates and the crosswalk
# ---------------------------------------------------------------------------


def cluster_named(client, vcenter, name):
    return [c for c in list_clusters(client)
            if (c.vcenter_name, c.cluster_name) == (vcenter, name)][0]


def vm_payloads(client):
    return {row['identifier']: row for row in
            search_rows(client, {'adapterKind': 'VMWARE', 'resourceKind': 'VirtualMachine'})}


def test_expansion_reaches_hosts_datastores_and_the_vsan_object(client):
    cluster = cluster_named(client, 'vc-harbor-01', 'Quay-A')
    scope = expand_cluster(client, cluster)
    kinds = Counter(obj['resourceKind'] for obj in scope.objects.values())
    assert kinds['HostSystem'] == 3
    assert kinds['VirtualMachine'] == 6  # web-31/32/33/36, tpl-harbor-34's edge and svc-harbor-31
    assert kinds['Pod'] == 1  # under the Namespace, which is itself not kept
    assert 'Namespace' not in kinds and 'GuestCluster' not in kinds
    assert kinds['Datastore'] >= 1
    # The vSAN cluster object hangs under the cluster under a second adapter kind.
    vsan = [obj for obj in scope.objects.values()
            if obj['resourceKind'] == 'VirtualSANDCCluster']
    assert len(vsan) == 1 and vsan[0]['adapterKind'] == 'VirtualAndPhysicalSANAdapter'
    # The shared datastore belongs to both clusters.
    shared = scope.raw and [obj for obj in scope.objects.values() if obj['name'] == 'ds-harbor-31']
    assert len(shared) == 1


def test_templates_enter_only_through_the_parent_host_property(client):
    cluster = cluster_named(client, 'vc-harbor-01', 'Quay-A')
    scope = expand_cluster(client, cluster)
    inventory, _payloads = cluster_inventory(client)
    adapters = client.list_adapter_instances()
    vm_rows = vm_payloads(client)
    found = find_templates(client, scope, cluster, vm_rows, adapters)
    parents = {entry['row']['resourceKey']['name']: entry['parent_host'] for entry in found.values()}
    # The template whose property names an estate host of this cluster's vCenter
    # is found; the one naming an outside host is not. tpl-harbor-34 belongs to
    # Quay-A through an observed relationship now, so the search never sees it.
    # tpl-harbor-35 names the shared esx-harbor-15 and is found here too.
    assert parents == {'tpl-harbor-31': 'esx-harbor-12',
                       'tpl-harbor-35': 'esx-harbor-15'}
    merge_templates(scope, cluster, found)
    names = {obj['name'] for obj in scope.objects.values()}
    assert 'tpl-harbor-31' in names and 'tpl-harbor-32' not in names
    # The other vCenter's template belongs to the other cluster, not this one.
    second = cluster_named(client, 'vc-harbor-02', 'Quay-A')
    scope2 = expand_cluster(client, second)
    found2 = find_templates(client, scope2, second, vm_rows, adapters)
    assert {e['row']['resourceKey']['name'] for e in found2.values()} == {'tpl-harbor-33'}


def test_walk_scope_returns_one_object_detail_entry_per_kept_object(client, estate, tmp_path):
    """Batch part 2, step 1: the scope walk also hands back what the batch plan
    needs - one entry per kept object - and nothing else about the walk
    changes. Finding 12 extended the entry: the source, the identifiers and
    the data status come from the walk's own payloads, and a selected cluster
    is 'picked', everything else 'found_under'."""
    _, fixture, _, _ = estate
    inventory, payloads = cluster_inventory(client)
    resolved = resolve_from(inventory, ['vc-harbor-01/Quay-A'])
    prepared = walk_scope(client, resolved, payloads, str(tmp_path / 'details'))
    details = prepared['object_details']
    by_id = {entry['id']: entry for entry in details}
    # One entry per kept object, and exactly the object list the record names.
    assert len(by_id) == len(details)
    assert sorted(by_id) == prepared['objects']
    keys = {'id', 'name', 'adapter_kind', 'kind', 'kind_name', 'source_id',
            'source_name', 'selected_as', 'identifiers', 'data_status'}
    assert all(set(entry) == keys for entry in details)
    off = by_id[fixture._public_ids['vm-3002']]
    assert (off['name'], off['adapter_kind'], off['kind']) == ('web-32', 'VMWARE', 'VirtualMachine')
    # The selected cluster is the chosen root; the VM found under it is not.
    assert by_id[fixture._public_ids['ccr-a']]['selected_as'] == 'picked'
    assert off['selected_as'] == 'found_under'
    # The source is the VMWARE adapter reporting the row, named from /adapters.
    assert off['source_id'] == fixture._public_ids['ai-0001']
    assert off['source_name'] == 'vc-harbor-01'
    # kind_name stays empty: the walk never fetched kind names.
    assert off['kind_name'] == ''
    # The identifiers and the data status come from the payload the walk holds.
    names = [entry['identifierType']['name'] for entry in off['identifiers']]
    assert 'VMEntityObjectID' in names and 'VMEntityVCID' in names
    assert off['data_status'] == 'DATA_RECEIVING'


def test_templates_report_their_host_and_datastore_from_plain_string_values(estate, client,
                                                                            tmp_path):
    """Step 1: a plain-string property value is the value itself - the last one
    in values[]. A cluster with templates reports each template with its
    parent-host property's host and its datastore, and the record's inferred
    hosts lists those links."""
    _, fixture, _, _ = estate
    out = tmp_path / 'plain-strings'
    inventory, payloads = cluster_inventory(client)
    resolved = resolve_from(inventory, ['vc-harbor-01/Quay-A'])
    prepared = walk_scope(client, resolved, payloads, str(out))
    by_vm = {row['vm_name']: row for row in read_csv(str(out / 'vm-crosswalk.csv'))}
    tpl = by_vm['tpl-harbor-31']
    # The flag, the power state and the host all come out of plain strings.
    assert tpl['is_template'] == '1'
    assert tpl['power_state'] == 'Powered Off'
    assert tpl['host_name'] == 'esx-harbor-12'
    # The template's datastore, fetched as an observed edge once it is found.
    assert json.loads(tpl['datastores']) == ['ds-harbor-31']
    recorded = {(entry['resource_id'], entry['host']) for entry in prepared['inferred_hosts']}
    assert recorded == {(fixture._public_ids['vm-3100'], 'esx-harbor-12'),
                        (fixture._public_ids['vm-3104'], 'esx-harbor-15')}


def test_other_adapter_objects_under_datastores_stay_out_and_the_scope_completes(
        estate, tmp_path, capsys, monkeypatch):
    """Step 4: a real cluster holds extra objects of other adapters under its
    datastores. The walk keeps only the one list of kinds - they reach no file,
    and the cross-check, comparing kept kinds only, still ends COMPLETE, exit 0."""
    url, fixture, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'kept-kinds'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'COMPLETE'
    junk = fixture._public_ids['vsandisk-9001']
    for name in ('relationships.csv', 'roots.csv', 'vm-crosswalk.csv'):
        assert junk not in (out / name).read_text(encoding='utf-8')
    assert junk not in record['objects']


def test_a_foreign_kind_under_a_host_reads_no_gap(estate, tmp_path, capsys, monkeypatch):
    """Fix 1: a per-host vSAN diagnostic kind hangs under a host the walk
    follows. Both sides of the cross-check compare kept kinds only, so the run
    ends COMPLETE, exit 0, and the foreign object reaches no file."""
    url, fixture, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'foreign-host'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'COMPLETE'
    junk = fixture._public_ids['vsandisk-9002']
    for name in ('relationships.csv', 'roots.csv', 'vm-crosswalk.csv'):
        assert junk not in (out / name).read_text(encoding='utf-8')
    assert junk not in record['objects']


def test_supervisor_kinds_are_walked_through_and_not_kept(estate, tmp_path, capsys,
                                                          monkeypatch):
    """Fix 1: a supervisor cluster holds Namespace and GuestCluster between the
    cluster and its Pods. They are walked THROUGH but not kept: the Pod and the
    VM under them stay in scope, the two kinds appear in no file, every ID in
    the files still resolves, and the run ends COMPLETE, exit 0."""
    url, fixture, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'supervisor'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'COMPLETE'
    ns = fixture._public_ids['ns-3001']
    gc = fixture._public_ids['gc-3001']
    pod = fixture._public_ids['pod-3001']
    svc = fixture._public_ids['vm-3009']
    for name in ('relationships.csv', 'roots.csv', 'vm-crosswalk.csv'):
        text = (out / name).read_text(encoding='utf-8')
        assert ns not in text and gc not in text
    assert ns not in record['objects'] and gc not in record['objects']
    # The Pod under the Namespace and the VM under the GuestCluster stay in scope.
    assert pod in record['objects'] and svc in record['objects']
    assert pod in (out / 'roots.csv').read_text(encoding='utf-8')
    rows = {row['vm_name']: row for row in read_csv(str(out / 'vm-crosswalk.csv'))}
    assert rows['svc-harbor-31']['power_state'] == 'Powered On'


def test_a_cross_check_difference_names_the_objects_in_scope_details(client, tmp_path):
    """Step 4: when the cross-check still finds a difference after the run has
    explained what it can, scope_details says what differed - never an empty
    detail list with a PARTIAL status."""
    cluster = cluster_named(client, 'vc-harbor-01', 'Quay-A')
    web32 = next(resource_id for resource_id, row in vm_payloads(client).items()
                 if row['resourceKey']['name'] == 'web-32')
    real = client.bulk_relationship_page

    def hide_one_descendant(ids, relationship, **kwargs):
        data = real(ids, relationship, **kwargs)
        if relationship == 'DESCENDANT':
            data = dict(data, relations=[row for row in data['relations']
                                         if (row['resource'].get('resourceKey') or {}).get('name')
                                         != 'web-32'])
        return data

    client.bulk_relationship_page = hide_one_descendant
    prepared = walk_scope(client, [cluster], {}, str(tmp_path / 'difference'))
    assert prepared['scope_status'] == 'PARTIAL'
    assert any('Scope cross-check' in detail and web32 in detail
               for detail in prepared['scope_details'])


def test_a_template_of_another_vcenter_stays_out_when_the_adapter_names_match(estate, tmp_path,
                                                                              capsys, monkeypatch):
    """Finding 3: fallback template candidates match on the vCenter's identity,
    not its display name. Two VMWARE adapters sharing a display name, and the
    second vCenter's template naming the first vCenter's host, must not let the
    template into the first vCenter's scope."""
    url, fixture, calls, control = estate
    world = fixture.world
    saved_instances = dict(world.adapter_instances)
    saved_info = copy.deepcopy(world._adapter_info_rows)
    saved_facts = dict(world.vm_facts['vm-3102'])
    try:
        # The names lie; the identifiers do not.
        world.adapter_instances['ai-0003'] = ('vc-harbor-01', 'VMWARE')
        for row in world._adapter_info_rows:
            if row['id'] == 'ai-0003':
                row['resourceKey']['name'] = 'vc-harbor-01'
        world.vm_facts['vm-3102']['summary|parentHost'] = 'esx-harbor-12'
        monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
        made = OpsClient(url, retries=1)
        made.login(USER, PASSWORD, 'Local Users')
        try:
            inventory, _payloads = cluster_inventory(made)
            first = [c for c in inventory if c.mo_id == 'domain-c101'][0]
        finally:
            made.release_token()
        out = tmp_path / 'shared-name'
        code = cli.main(['scope', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                         '--cluster', first.resource_id])
        captured = capsys.readouterr()
        assert code == 0, captured.out + captured.err
        rows = read_csv(str(out / 'vm-crosswalk.csv'))
        names = {row['vm_name'] for row in rows}
        # tpl-harbor-33 belongs to the second vCenter: its property now names a
        # first-vCenter host, but its vCenter identity keeps it out.
        assert 'tpl-harbor-33' not in names
        assert 'tpl-harbor-31' in names
    finally:
        world.adapter_instances.clear()
        world.adapter_instances.update(saved_instances)
        for row, original in zip(world._adapter_info_rows, saved_info):
            row.clear()
            row.update(original)
        world.vm_facts['vm-3102'].clear()
        world.vm_facts['vm-3102'].update(saved_facts)


def test_crosswalk_rows_cover_power_state_templates_and_datastores(client, tmp_path):
    out = tmp_path / 'out'
    inventory, payloads = cluster_inventory(client)
    resolved = resolve_from(inventory, ['vc-harbor-01/Quay-A', 'vc-harbor-02/Quay-A'])
    prepared = walk_scope(client, resolved, payloads, str(out))
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    by_vm = {row['vm_name']: row for row in rows}
    assert len(rows) == 10  # nine VMs plus tpl-harbor-35, inferred under Quay-A
    # A powered-off VM is in the crosswalk with its state.
    assert by_vm['web-32']['power_state'] == 'Powered Off'
    assert by_vm['web-31']['power_state'] == 'Powered On'
    # Templates carry the flag and take their host from the parent-host property.
    tpl = by_vm['tpl-harbor-31']
    assert tpl['is_template'] == '1' and tpl['host_name'] == 'esx-harbor-12'
    assert by_vm['tpl-harbor-33']['cluster_name'] == 'Quay-A'
    assert by_vm['tpl-harbor-33']['vcenter_name'] == 'vc-harbor-02'
    # The shared datastore appears for every VM that uses it.
    assert 'ds-harbor-31' in json.loads(by_vm['web-32']['datastores'])
    assert json.loads(by_vm['web-35']['datastores']) == ['ds-harbor-33']
    # Every VM row carries the identifiers the selectors and joins use.
    assert all(row['vm_resource_id'] and row['cluster_name'] for row in rows)
    # The scope files validate against the schema, and so does the crosswalk.
    for name in ('relationships.csv', 'roots.csv', 'vm-crosswalk.csv'):
        validate_csv_file(str(out / name))
    assert prepared['scope_status'] == 'COMPLETE'
    assert prepared['crosswalk_rows'] == 10


def test_a_deleted_vm_leaves_the_files_and_a_stalled_vm_stays(estate, tmp_path, capsys,
                                                              monkeypatch):
    """Step 5: a VM deleted in vCenter keeps exactly one status entry - its
    VMWARE adapter reading resourceState NOT_EXISTING, with no resourceStatus
    or statusMessage - and the properties query answers no row for it. It
    leaves all three files and is counted per cluster in the provenance record.
    A VM whose VMWARE entry reads NO_DATA_RECEIVING is live and stays."""
    url, fixture, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'gone'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-B'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    deleted, stalled = fixture._public_ids['vm-3007'], fixture._public_ids['vm-3008']
    for name in ('relationships.csv', 'roots.csv', 'vm-crosswalk.csv'):
        assert deleted not in (out / name).read_text(encoding='utf-8')
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['not_existing'] == {'vc-harbor-01/Quay-B': 1}
    assert deleted not in record['objects']
    rows = {row['vm_name']: row for row in read_csv(str(out / 'vm-crosswalk.csv'))}
    assert 'web-38' in rows and rows['web-38']['power_state'] == 'Powered On'
    assert stalled in (out / 'vm-crosswalk.csv').read_text(encoding='utf-8')


def test_crosswalk_rows_accept_a_prebuilt_scope(client):
    cluster = cluster_named(client, 'vc-harbor-01', 'Quay-B')
    scope = expand_cluster(client, cluster)
    vm_rows = {obj_id: {'identifier': obj_id,
                        'resourceKey': {'resourceIdentifiers': [
                            {'name': 'VMEntityObjectID', 'value': 'vm-' + obj_id[-4:]}]}}
               for obj_id in scope.objects if scope.objects[obj_id]['resourceKind'] == 'VirtualMachine'}
    rows = crosswalk_rows(client, scope, cluster, vm_rows, {})
    # Datastores are end points of the walk: the shared datastore enters through
    # Quay-B's own hosts, and no VM of the sibling cluster follows it. Quay-B
    # does reach web-36, the VM on the host both clusters hold, and
    # tpl-harbor-34, the template related to its own host. web-37 (deleted in
    # vCenter) and web-38 (NO_DATA_RECEIVING) hang under esx-harbor-13; the
    # drop of the deleted one happens when the run writes its files.
    by_name = {row['vm_name']: row for row in rows}
    assert set(by_name) == {'web-34', 'web-36', 'tpl-harbor-34', 'web-37', 'web-38'}
    assert by_name['web-34']['is_template'] == 0
    assert by_name['web-34']['cluster_name'] == 'Quay-B'


def test_datastores_are_end_points_of_the_walk(client):
    """Rule 1: a datastore ends the walk; a shared one never pulls another cluster's VMs."""
    cluster = cluster_named(client, 'vc-harbor-01', 'Quay-B')
    scope = expand_cluster(client, cluster)
    names = {obj['name'] for obj in scope.objects.values()}
    assert 'web-34' in names and 'ds-harbor-31' in names
    # web-36 and tpl-harbor-34 belong to Quay-B through its own hosts; web-31 to
    # web-33 belong to Quay-A and may enter only through the shared datastore,
    # which never happens.
    assert 'web-36' in names and 'tpl-harbor-34' in names
    assert not {'web-31', 'web-32', 'web-33'} & names
    # The walk never asked a datastore for children: only the cluster, its hosts
    # and its VMs were queried. web-37 (deleted) and web-38 (stalled) hang
    # under esx-harbor-13; the run's files drop the deleted one later.
    kinds = Counter(obj['resourceKind'] for obj in scope.objects.values())
    assert kinds == Counter({'HostSystem': 2, 'VirtualMachine': 5, 'Datastore': 2,
                             'ClusterComputeResource': 1})


def test_parent_host_matches_case_insensitively_and_the_csv_keeps_the_estate_spelling(client,
                                                                                      tmp_path):
    """Rule 6: a property naming the estate host in another case still finds it.

    The fixture names esx-harbor-12 as 'ESX-HARBOR-12': Operations answers the
    property in whatever case the vCenter holds, so the match ignores case and
    the written CSV carries the estate's own spelling.
    """
    out = tmp_path / 'case'
    inventory, payloads = cluster_inventory(client)
    cluster = resolve_from(inventory, ['vc-harbor-01/Quay-A'])[0]
    walk_scope(client, [cluster], payloads, str(out))
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    tpl = next(row for row in rows if row['vm_name'] == 'tpl-harbor-31')
    assert tpl['host_name'] == 'esx-harbor-12'


def test_fallback_templates_keep_their_datastores_but_no_observed_host_edge(client, tmp_path):
    """Rule 4: a property-found template keeps its datastores, and its host link
    is recorded as inferred in provenance.json, never as a relationships.csv row."""
    out = tmp_path / 'tpl'
    inventory, payloads = cluster_inventory(client)
    cluster = resolve_from(inventory, ['vc-harbor-01/Quay-A'])[0]
    prepared = walk_scope(client, [cluster], payloads, str(out))
    assert prepared['scope_status'] == 'COMPLETE'
    write_provenance(str(out), scope_provenance(client, [cluster], ['vc-harbor-01/Quay-A'],
                                                prepared))
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    tpl = next(r for r in rows if r['vm_name'] == 'tpl-harbor-31')
    # The template's own datastore links are walked, like every other VM's.
    assert json.loads(tpl['datastores']) == ['ds-harbor-31']
    # The host comes from the parent-host property, and that inference is never
    # written as an observed relationship: relationships.csv holds no edge to
    # the template, only its datastore edge.
    rel = read_csv(str(out / 'relationships.csv'))
    assert all(r['child_id'] != tpl['vm_resource_id'] for r in rel)
    assert [r for r in rel if r['parent_id'] == tpl['vm_resource_id']]
    # The inference is recorded as inferred, in the provenance record: the
    # template naming esx-harbor-12 in another case and the one naming the
    # shared esx-harbor-15 are inferred here. tpl-harbor-34 is observed
    # through its own relationship, never inferred.
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    by_name = {row['vm_name']: row for row in rows}
    assert {(entry['resource_id'], entry['host']) for entry in record['inferred_hosts']} == {
        (by_name['tpl-harbor-31']['vm_resource_id'], 'esx-harbor-12'),
        (by_name['tpl-harbor-35']['vm_resource_id'], 'esx-harbor-15')}
    # The template still roots under its cluster.
    roots = read_csv(str(out / 'roots.csv'))
    assert any(r['object_id'] == tpl['vm_resource_id'] for r in roots)


# ---------------------------------------------------------------------------
# Both wire shapes
# ---------------------------------------------------------------------------


def test_the_reference_property_shape_answers_the_same_latest_values(tmp_path):
    """Both response shapes for latest properties give one answer.

    The fake API answers with ``resourceId`` and
    ``property-contents.property-content`` with ``statKey``; the recast hook
    answers the old guessed ``objectId`` and ``property-list`` shape. A scope
    walk over either shape writes the same values.
    """
    answers = {}
    for shape in ('reference', 'guessed'):
        with serve_fixture('clustered') as (url, fixture, calls, control):
            control['shapes'] = set() if shape == 'reference' else {'properties'}
            made = OpsClient(url, retries=1)
            made.login(USER, PASSWORD, 'Local Users')
            try:
                vm_ids = sorted(row['identifier'] for row in
                                search_rows(made, {'adapterKind': 'VMWARE',
                                                   'resourceKind': 'VirtualMachine'}))
                answers[shape] = properties_latest(
                    made, vm_ids, (POWER_KEY, TEMPLATE_FLAG_KEY, PARENT_HOST_KEY))
            finally:
                made.release_token()
    assert answers['reference'] == answers['guessed']
    assert answers['reference']
    assert {entry[POWER_KEY] for entry in answers['reference'].values()} >= {'Powered On',
                                                                              'Powered Off'}
    # And a whole scope walk over the guessed shape collects the same crosswalk.
    with serve_fixture('clustered') as (url, fixture, calls, control):
        control['shapes'] = {'properties'}
        made = OpsClient(url, retries=1)
        made.login(USER, PASSWORD, 'Local Users')
        try:
            inventory, payloads = cluster_inventory(made)
            cluster = resolve_from(inventory, ['vc-harbor-01/Quay-A'])[0]
            prepared = walk_scope(made, [cluster], payloads, str(tmp_path / 'refshape'))
            assert prepared['scope_status'] == 'COMPLETE'
            by_vm = {row['vm_name']: row
                     for row in read_csv(str(tmp_path / 'refshape' / 'vm-crosswalk.csv'))}
            assert by_vm['web-32']['power_state'] == 'Powered Off'
            assert by_vm['tpl-harbor-31']['is_template'] == '1'
            assert 'ds-harbor-31' in json.loads(by_vm['web-31']['datastores'])
        finally:
            made.release_token()


def test_the_reference_identifier_envelope_still_names_every_cluster(tmp_path):
    """The identifier shape the reference script reads: identifierType.name."""
    row = {'resourceKey': {'resourceIdentifiers': [
        {'name': 'VMEntityObjectID', 'value': 'domain-c101'},
        {'identifierType': {'name': 'VMEntityVCID'}, 'value': 'domain-c9'}]}}
    assert _identifier(row, 'VMEntityObjectID') == 'domain-c101'
    assert _identifier(row, 'VMEntityVCID') == 'domain-c9'
    assert _identifier(row, 'no-such') == ''
    with serve_fixture('clustered') as (url, fixture, calls, control):
        control['shapes'] = {'identifiers'}
        made = OpsClient(url, retries=1)
        made.login(USER, PASSWORD, 'Local Users')
        try:
            clusters = list_clusters(made)
            assert {(c.vcenter_name, c.cluster_name): c.mo_id for c in clusters} == {
                ('vc-harbor-01', 'Quay-A'): 'domain-c101',
                ('vc-harbor-01', 'Quay-B'): 'domain-c102',
                ('vc-harbor-02', 'Quay-A'): 'domain-c201'}
            assert all(c.vcenter_id for c in clusters)
            # The managed-object-ID selector form resolves.
            assert resolve_from(clusters, ['vc-harbor-01/domain-c101'])[0].cluster_name == 'Quay-A'
            inventory, payloads = cluster_inventory(made)
            cluster = resolve_from(inventory, ['vc-harbor-02/domain-c201'])[0]
            walk_scope(made, [cluster], payloads, str(tmp_path / 'ids'))
            rows = read_csv(str(tmp_path / 'ids' / 'vm-crosswalk.csv'))
            # Every VM carries a managed object ID: the template's literal one,
            # and a resolved one for web-35 (the fixture recasts IDs that name
            # estate objects, as the live API's UUID identifiers do).
            assert {r['vm_name']: r['vm_object_id'] for r in rows}['tpl-harbor-33'] == 'vm-533'
            assert all(r['vm_object_id'] for r in rows)
        finally:
            made.release_token()


# ---------------------------------------------------------------------------
# The scope command
# ---------------------------------------------------------------------------


def test_scope_tables_write_plain_csv_files(tmp_path):
    from datetime import datetime, timezone
    directory = tmp_path / 'tables'
    tables = ScopeTables(str(directory))
    tables.scope('COMPLETE', [])
    tables.relationship(parent_id='00000000-0000-4000-8000-000000000001',
                        child_id='00000000-0000-4000-8000-000000000002',
                        observed_at=datetime.now(timezone.utc))
    tables.root(root_id='00000000-0000-4000-8000-000000000001',
                object_id='00000000-0000-4000-8000-000000000002', depth=1, via_unexported=False)
    counts = tables.close()
    assert counts == {'relationships.csv': 1, 'roots.csv': 1}
    assert tables.scope_status == 'COMPLETE'
    validate_csv_file(str(directory / 'relationships.csv'))
    validate_csv_file(str(directory / 'roots.csv'))


def test_cli_scope_writes_the_four_files_and_exits_zero(estate, tmp_path, capsys, monkeypatch):
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'scope'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert 'COMPLETE' in captured.out
    # Exactly the scope walk's four files: no metrics, no journal, no ZIP.
    assert sorted(os.listdir(out)) == ['provenance.json', 'relationships.csv',
                                       'roots.csv', 'vm-crosswalk.csv']
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'COMPLETE'
    assert record['selectors'] == ['vc-harbor-01/Quay-A']
    assert PASSWORD not in captured.out + captured.err
    for path in out.iterdir():
        assert PASSWORD not in path.read_text(encoding='utf-8', errors='ignore')


def test_two_selected_clusters_sharing_a_host_produce_no_duplicate_rows(estate, tmp_path,
                                                                        capsys, monkeypatch):
    """Rule 2: the shared host is walked from both clusters, yet every one of the
    three files holds each row once. The fixture's esx-harbor-15 sits under both
    Quay-A and Quay-B, so the walks really do overlap."""
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'dedup'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A', '--cluster', 'vc-harbor-01/Quay-B'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    rel = read_csv(str(out / 'relationships.csv'))
    assert len({(row['parent_id'], row['child_id']) for row in rel}) == len(rel)
    roots = read_csv(str(out / 'roots.csv'))
    assert len({(row['root_id'], row['object_id']) for row in roots}) == len(roots)
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    assert len({row['vm_resource_id'] for row in rows}) == len(rows)
    # The VM on the shared host is in the crosswalk once, under the first
    # cluster in canonical order, with the shared datastore.
    shared = [row for row in rows if row['vm_name'] == 'web-36']
    assert len(shared) == 1
    web36 = shared[0]
    assert web36['cluster_name'] == 'Quay-A' and web36['vcenter_name'] == 'vc-harbor-01'
    assert json.loads(web36['datastores']) == ['ds-harbor-31']
    # The host is really shared: it roots under both clusters, one row each.
    host_ids = {row['parent_id'] for row in rel if row['child_id'] == web36['vm_resource_id']}
    assert len(host_ids) == 1
    host_roots = sorted(row['root_id'] for row in roots if row['object_id'] in host_ids)
    cluster_ids = sorted(entry['resource_id']
                         for entry in json.loads((out / 'provenance.json')
                                                 .read_text(encoding='utf-8'))['clusters'])
    assert host_roots == cluster_ids


def test_an_observed_host_beats_the_inferred_one_whatever_the_selection_order(estate, tmp_path,
                                                                              capsys, monkeypatch):
    """Rule 5: tpl-harbor-34 is observed under esx-harbor-13 (Quay-B) while its
    parent-host property names esx-harbor-12, a host in Quay-A's scope.
    Selecting both clusters gives identical scope files in either selector
    order, and the host is the observed one, never the inferred."""
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    outs = {}
    for name, order in (('ab', ('vc-harbor-01/Quay-A', 'vc-harbor-01/Quay-B')),
                        ('ba', ('vc-harbor-01/Quay-B', 'vc-harbor-01/Quay-A'))):
        out = tmp_path / name
        outs[name] = out
        code = cli.main(['scope', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                         '--cluster', order[0], '--cluster', order[1]])
        assert code == 0
    # The three files hold the same rows, in the same order; only the
    # observed_at stamps of two separate walks may differ.
    def rows_of(name):
        return read_csv(str(outs['ab'] / name)), read_csv(str(outs['ba'] / name))
    rel_a, rel_b = rows_of('relationships.csv')
    edges_a = sorted((row['parent_id'], row['child_id']) for row in rel_a)
    edges_b = sorted((row['parent_id'], row['child_id']) for row in rel_b)
    assert edges_a == edges_b
    roots_a, roots_b = rows_of('roots.csv')
    assert roots_a == roots_b
    cross_a, cross_b = rows_of('vm-crosswalk.csv')
    assert cross_a == cross_b
    rows = cross_a
    tpl = next(row for row in rows if row['vm_name'] == 'tpl-harbor-34')
    # The observed host wins over the property's host.
    assert tpl['host_name'] == 'esx-harbor-13'
    assert tpl['is_template'] == '1'
    # It is not an inference: provenance names no inferred link for it, and the
    # two records differ only in the selector order they were asked in.
    records = {name: json.loads((outs[name] / 'provenance.json').read_text(encoding='utf-8'))
               for name in outs}
    assert tpl['vm_resource_id'] not in {entry['resource_id']
                                         for entry in records['ab']['inferred_hosts']}
    for key in records['ab']:
        if key != 'selectors':
            assert records['ab'][key] == records['ba'][key], key


def test_a_cluster_failure_prints_one_stderr_line_and_a_stalled_error_body_is_a_timeout(
        estate, tmp_path, capsys, monkeypatch):
    """Finding 8: a cluster-specific 403 prints exactly one stderr line per
    failed cluster, and a 403 whose error body never finishes is caught and
    reported as a timeout - one line, no traceback."""
    from ops_metric_harvest import client as client_module
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    made = OpsClient(url, retries=1)
    made.login(USER, PASSWORD, 'Local Users')
    try:
        inventory, _payloads = cluster_inventory(made)
        second = [c for c in inventory
                  if (c.vcenter_name, c.cluster_name) == ('vc-harbor-02', 'Quay-A')][0]
    finally:
        made.release_token()
    control['failure'] = (lambda command, path, body:
                          path == '/resources/bulk/relationships'
                          and body.get('relationshipType') == 'CHILD'
                          and second.resource_id in (body.get('resourceIds') or []),
                          403, 'Forbidden')
    try:
        code = cli.main(['scope', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD',
                         '--out', str(tmp_path / 'lines'),
                         '--cluster', 'vc-harbor-01/Quay-A',
                         '--cluster', 'vc-harbor-02/Quay-A'])
    finally:
        control['failure'] = None
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert lines == ['Scope incomplete for vc-harbor-02/Quay-A']
    capsys.readouterr()

    class QuickClient(client_module.OpsClient):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault('timeout', 1)
            kwargs.setdefault('retries', 1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(client_module, 'OpsClient', QuickClient)
    # A 403 whose body stalls past the client timeout.
    control['stall'] = (lambda command, path, body: path == '/resources', 3)
    try:
        code = cli.main(['scope', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD',
                         '--out', str(tmp_path / 'stalled'),
                         '--cluster', 'vc-harbor-01/Quay-A'])
    except Exception as exc:
        pytest.fail(f'the CLI raised {type(exc).__name__} instead of a code: {exc}')
    finally:
        control['stall'] = None
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert code == 1, text
    assert 'Traceback' not in text
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, text
    assert 'Timeout' in lines[0], text


def test_inferred_hosts_never_repeats_an_entry(estate, tmp_path, capsys, monkeypatch):
    """Finding 11: a template inferred under two selected clusters - the host
    both belong to is shared - appears once in the provenance record, not once
    per scope."""
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'dedup'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A', '--cluster', 'vc-harbor-01/Quay-B'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    entries = [(entry['resource_id'], entry['host']) for entry in record['inferred_hosts']]
    assert len(entries) == len(set(entries)), entries
    # The shared-host template is inferred - under both clusters - once here.
    by_name = {row['vm_name']: row for row in read_csv(str(out / 'vm-crosswalk.csv'))}
    assert by_name['tpl-harbor-35']['vm_resource_id'] in {rid for rid, _ in entries}


def test_a_failed_rerun_never_leaves_a_complete_provenance(estate, tmp_path, capsys,
                                                           monkeypatch):
    """Finding 4: the output folder's old scope files are removed before the
    walk starts, and every failure writes a provenance.json that says FAILED -
    an old COMPLETE record can never survive a failed rerun."""
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'rerun'
    argv = ['scope', '--server', url, '--user', USER, '--password-env', 'OMH_TEST_PASSWORD',
            '--out', str(out), '--cluster', 'vc-harbor-01/Quay-A']
    assert cli.main(argv) == 0
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'COMPLETE'
    capsys.readouterr()
    # A rerun that fails after the CSVs are already replaced: the record must
    # say FAILED, and nothing may still claim COMPLETE.
    control['failure'] = ('/versions/current', 403, 'Forbidden')
    try:
        assert cli.main(argv) == 1
    finally:
        control['failure'] = None
    capsys.readouterr()
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'FAILED'
    assert 'COMPLETE' not in json.dumps(record)
    # A rerun that fails at sign-in leaves no old CSV behind either.
    control['failure'] = ('/auth/token/acquire', 401, 'Unauthorized')
    try:
        assert cli.main(argv) == 1
    finally:
        control['failure'] = None
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'FAILED'
    assert sorted(os.listdir(out)) == ['provenance.json']


def test_an_observed_host_survives_when_another_scope_holds_the_vm(estate, tmp_path, capsys,
                                                                   monkeypatch):
    """Finding 7: tpl-harbor-34 has a direct Quay-A edge with no host and its
    observed host edge under Quay-B. Selecting both: the one crosswalk row is
    attributed to the first cluster in canonical order, and it carries the
    host ANY selected scope observed."""
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'observed-host'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A', '--cluster', 'vc-harbor-01/Quay-B'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    shared = [row for row in rows if row['vm_name'] == 'tpl-harbor-34']
    assert len(shared) == 1
    row = shared[0]
    assert row['cluster_name'] == 'Quay-A'  # the first cluster in canonical order
    assert row['host_name'] == 'esx-harbor-13'  # the observed host, never empty
    rel = read_csv(str(out / 'relationships.csv'))
    host_ids = {r['parent_id'] for r in rel if r['child_id'] == row['vm_resource_id']}
    assert host_ids  # the observed host edge is in the file too


def test_a_401_during_a_cluster_query_is_handled_like_a_403(estate, tmp_path, capsys,
                                                            monkeypatch):
    """Finding 6: a rejected token on the selected cluster's queries does not
    drop partial reporting - the cluster is named on stderr, the record says
    PARTIAL, and the exit is non-zero."""
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    control['failure'] = (lambda command, path, body:
                          path == '/resources/bulk/relationships', 401, 'Unauthorized')
    out = tmp_path / 'expired'
    try:
        code = cli.main(['scope', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                         '--cluster', 'vc-harbor-01/Quay-A'])
    finally:
        control['failure'] = None
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    assert 'vc-harbor-01/Quay-A' in captured.out + captured.err
    assert 'Traceback' not in captured.out + captured.err
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'PARTIAL'
    assert record['failed_clusters'] == ['vc-harbor-01/Quay-A']


class _StubClient:
    """Answers one frozen latest-properties payload; nothing else is called."""

    def __init__(self, payload):
        self.payload = payload

    def _request(self, method, path, params=None, body=None):
        assert path == '/resources/properties/latest/query'
        return self.payload


def test_null_property_samples_are_skipped_in_both_envelopes():
    """Finding 9: a null sample in a latest-property response is skipped, not
    a crash - in the property-list envelope and the reference
    property-contents envelope alike."""
    envelope = {'values': [{'objectId': 'vm-1', 'resourceId': 'vm-1',
                            'property-list': [
                                {'key': POWER_KEY, 'values': [None]},
                                {'key': TEMPLATE_FLAG_KEY,
                                 'values': [{'timestamp': 1, 'data': ['true']}]}]}]}
    reference = {'values': [{'resourceId': 'vm-1',
                             'property-contents': {'property-content': [
                                 {'statKey': POWER_KEY, 'values': [None]},
                                 {'statKey': TEMPLATE_FLAG_KEY,
                                  'values': [{'timestamp': 1, 'data': ['true']}]}]}}]}
    for payload in (envelope, reference):
        got = properties_latest(_StubClient(payload), ['vm-1'],
                                (POWER_KEY, TEMPLATE_FLAG_KEY))
        assert got == {'vm-1': {POWER_KEY: None, TEMPLATE_FLAG_KEY: 'true'}}


def test_latest_properties_decode_numeric_data_entries():
    """The real latest-properties answer: a string property carries "values" and
    a numeric one carries flat "data" floats; the shared decoder writes both."""
    payload = {'values': [{'resourceId': 'vm-1',
                           'property-contents': {'property-content': [
                               {'statKey': POWER_KEY, 'timestamps': [5], 'values': ['Powered On']},
                               {'statKey': TEMPLATE_FLAG_KEY, 'timestamps': [7], 'data': [2.0]}]}}]}
    got = properties_latest(_StubClient(payload), ['vm-1'], (POWER_KEY, TEMPLATE_FLAG_KEY))
    assert got == {'vm-1': {POWER_KEY: 'Powered On', TEMPLATE_FLAG_KEY: 2.0}}


def test_an_unrecognized_bulk_response_is_an_error_not_an_empty_walk(estate, tmp_path, capsys,
                                                                     monkeypatch):
    """Finding 5: a relationships response without the expected list is an
    error - exit non-zero, the cluster named, PARTIAL provenance - never a
    silently emptied walk that claims COMPLETE."""
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    control['override'] = (lambda command, path, body:
                           command == 'POST' and path == '/resources/bulk/relationships', {})
    out = tmp_path / 'unrecognized'
    try:
        code = cli.main(['scope', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                         '--cluster', 'vc-harbor-01/Quay-A'])
    finally:
        control['override'] = None
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    assert 'vc-harbor-01/Quay-A' in captured.out + captured.err
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'PARTIAL'
    assert record['failed_clusters'] == ['vc-harbor-01/Quay-A']
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    assert rows == []


def test_cli_scope_marks_a_failed_scope_partial_and_exits_non_zero(estate, tmp_path, capsys,
                                                                  monkeypatch):
    """Rule 7: a 403 on one cluster's direct CHILD query - exit 1, the cluster
    named on stderr and nothing else for it, and scope_status PARTIAL in
    provenance.json. The fault hits the direct query only, so the test proves
    that path and not the independent descendant query."""
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    made = OpsClient(url, retries=1)
    made.login(USER, PASSWORD, 'Local Users')
    try:
        inventory, _payloads = cluster_inventory(made)
        second = [c for c in inventory
                  if (c.vcenter_name, c.cluster_name) == ('vc-harbor-02', 'Quay-A')][0]
    finally:
        made.release_token()
    control['failure'] = (lambda command, path, body:
                          path == '/resources/bulk/relationships'
                          and body.get('relationshipType') == 'CHILD'
                          and second.resource_id in (body.get('resourceIds') or []),
                          403, 'Forbidden')
    out = tmp_path / 'partial'
    try:
        code = cli.main(['scope', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                         '--cluster', 'vc-harbor-01/Quay-A',
                         '--cluster', 'vc-harbor-02/Quay-A'])
    finally:
        control['failure'] = None
    captured = capsys.readouterr()
    assert code == 1, captured.out + captured.err
    # The failed cluster is named, and nothing claims COMPLETE.
    assert 'vc-harbor-02/Quay-A' in captured.out + captured.err
    assert 'COMPLETE' not in captured.out.replace('PARTIAL', '')
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    assert record['scope_status'] == 'PARTIAL'
    assert record['failed_clusters'] == ['vc-harbor-02/Quay-A']
    # The failure was the direct cluster query itself.
    assert any('CHILD' in detail for detail in record['scope_details'])
    # The healthy cluster's rows still ship.
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    assert {row['vcenter_name'] for row in rows} == {'vc-harbor-01'}


def test_cli_scope_never_prints_or_writes_a_server_error_body(estate, tmp_path, capsys,
                                                              monkeypatch):
    """Rule 8: a 403 body echoing the password - neither the password nor any
    fragment of the body reaches stdout, stderr or a file; only the HTTP status
    and the failed query are reported."""
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'echo'
    argv = ['scope', '--server', url, '--user', USER, '--password-env', 'OMH_TEST_PASSWORD',
            '--out', str(out), '--cluster', 'vc-harbor-01/Quay-A']
    # The body echoes the password plus a marker, so a redacted leak of the
    # password alone would still show up through the marker.
    control['failure'] = (lambda command, path, body:
                          command == 'POST' and path == '/resources/properties/latest/query',
                          403, PASSWORD + ' echoed by the server')
    try:
        code = cli.main(argv)
    finally:
        control['failure'] = None
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert code == 1, text
    assert PASSWORD not in text
    assert 'echoed by the server' not in text
    for path in out.iterdir():
        assert PASSWORD not in path.read_text(encoding='utf-8', errors='ignore')
        assert 'echoed by the server' not in path.read_text(encoding='utf-8', errors='ignore')
    # What is reported instead: one cluster line on stderr, and the status
    # and the failed query in the record - never the body.
    assert captured.err.splitlines() == ['Scope incomplete for vc-harbor-01/Quay-A']
    joined = (out / 'provenance.json').read_text(encoding='utf-8')
    assert 'HTTP 403' in joined and '/resources/properties/latest/query' in joined
    assert PASSWORD not in joined and 'echoed by the server' not in joined
    capsys.readouterr()
    # The same body on the inventory query: a one-line error, nothing echoed.
    control['failure'] = (lambda command, path, body:
                          command == 'GET' and path == '/resources',
                          403, PASSWORD + ' echoed by the server')
    try:
        code = cli.main(argv)
    finally:
        control['failure'] = None
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert code == 1, text
    assert PASSWORD not in text and 'echoed by the server' not in text
    assert 'HTTP 403 on GET /resources' in text


def test_cli_turns_http_errors_and_timeouts_into_one_line_errors(estate, tmp_path, capsys,
                                                                 monkeypatch):
    """Rule 9: 503 at login, 403 and 401 at inventory, a response slower than
    the client timeout - each ends as one console line with the status, exit 1,
    and never a Python traceback."""
    from ops_metric_harvest import client as client_module
    url, _, _, control = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    base = ['scope', '--server', url, '--user', USER, '--password-env', 'OMH_TEST_PASSWORD',
            '--out', str(tmp_path / 'out'), '--cluster', 'vc-harbor-01/Quay-A']
    for path, status in (('/auth/token/acquire', 503), ('/resources', 403), ('/resources', 401)):
        control['failure'] = (path, status, 'injected')
        try:
            code = cli.main(base)
        except Exception as exc:
            pytest.fail(f'the CLI raised {type(exc).__name__} instead of a code: {exc}')
        finally:
            control['failure'] = None
        captured = capsys.readouterr()
        text = captured.out + captured.err
        assert code == 1, text
        assert 'Traceback' not in text, text
        lines = [line for line in text.splitlines() if line.strip()]
        assert len(lines) == 1, text
        assert str(status) in lines[0], text
    capsys.readouterr()

    class QuickClient(client_module.OpsClient):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault('timeout', 1)
            kwargs.setdefault('retries', 1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(client_module, 'OpsClient', QuickClient)
    # Only the inventory query stalls; sign-in stays fast.
    control['delay'] = lambda command, path, body: 3 if path == '/resources' else 0
    try:
        code = cli.main(['clusters', '--server', url, '--user', USER,
                         '--password-env', 'OMH_TEST_PASSWORD'])
    except Exception as exc:
        pytest.fail(f'the CLI raised {type(exc).__name__} instead of a code: {exc}')
    finally:
        control['delay'] = 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert code == 1, text
    assert 'Traceback' not in text, text
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, text
    assert 'Network error' in lines[0], text


def test_every_id_in_the_three_files_resolves(estate, tmp_path, capsys, monkeypatch):
    """Rule 10: no ID floats free. Every ID the three files name is the
    crosswalk's own VM, a row of roots.csv, or an endpoint provenance.json's
    object list names - there is no objects.csv in this part to lean on."""
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    out = tmp_path / 'resolve'
    code = cli.main(['scope', '--server', url, '--user', USER,
                     '--password-env', 'OMH_TEST_PASSWORD', '--out', str(out),
                     '--cluster', 'vc-harbor-01/Quay-A', '--cluster', 'vc-harbor-01/Quay-B',
                     '--cluster', 'vc-harbor-02/Quay-A'])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    rel = read_csv(str(out / 'relationships.csv'))
    roots = read_csv(str(out / 'roots.csv'))
    rows = read_csv(str(out / 'vm-crosswalk.csv'))
    record = json.loads((out / 'provenance.json').read_text(encoding='utf-8'))
    # What the files can resolve an ID against.
    known = ({row['vm_resource_id'] for row in rows}
             | {row['object_id'] for row in roots} | set(record['objects']))
    named = ({row['parent_id'] for row in rel} | {row['child_id'] for row in rel}
             | {row['root_id'] for row in roots} | {row['object_id'] for row in roots}
             | {row['vm_resource_id'] for row in rows})
    assert named - known == set()
    # The object list is real: it names the walked objects, not just the files'.
    assert len(record['objects']) >= len(known)
    assert all(isinstance(item, str) and item for item in record['objects'])


def test_readme_documents_only_the_headless_commands_and_runs_when_pasted(estate, tmp_path,
                                                                          capsys, monkeypatch):
    """Rule 11, batch part 2: the README documents ``clusters``, ``scope`` and
    ``run`` - no recipe, no window export command - and every documented command
    works when copied literally, retargeted at the fake estate."""
    import builtins
    import re
    import shlex
    from pathlib import Path
    url, _, _, _ = estate
    monkeypatch.setenv('OMH_TEST_PASSWORD', PASSWORD)
    monkeypatch.setattr(cli, 'getpass', lambda prompt: PASSWORD)
    monkeypatch.setattr(builtins, 'input', lambda prompt='': USER)
    readme = Path(__file__).resolve().parents[1] / 'README.md'
    text = readme.read_text(encoding='utf-8')
    # The headless surface is exactly the three commands these parts add.
    assert 'ops-metric-harvest clusters' in text
    assert 'ops-metric-harvest scope' in text
    assert 'ops-metric-harvest run' in text
    assert '--recipe' not in text
    assert 'ResourceKind,statKeys' in text
    lines = []
    for block in re.findall(r'```sh\n(.*?)```', text, re.S):
        for line in block.replace('\\\n', ' ').splitlines():
            line = line.strip()
            if line.startswith('ops-metric-harvest'):
                lines.append(line)
    assert lines, 'the README documents no commands'
    root = readme.parent
    metrics = tmp_path / 'metrics.csv'
    metrics.write_text('ResourceKind,statKeys\n'
                       'VirtualMachine,cpu|usage_average\n'
                       'HostSystem,sys|uptime\n', encoding='utf-8')
    retarget = {'ops.example.test': url,
                'examples/sample-recipe.json': str(root / 'examples' / 'sample-recipe.json'),
                'clusters.csv': str(tmp_path / 'clusters.csv'),
                'metrics.csv': str(metrics),
                './key-lists': str(tmp_path / 'key-lists'),
                './scope-out': str(tmp_path / 'scope-out'),
                './harvest-out': str(tmp_path / 'harvest-out'),
                'vc-1/cluster-1': 'vc-harbor-01/Quay-A',
                'vc-2/cluster-2': 'vc-harbor-02/Quay-A'}
    ran = 0
    for line in lines:
        argv = shlex.split(line)[1:]
        if argv and argv[0] == 'gui':
            continue  # opening the window is the window tests' job
        argv = [retarget.get(arg, arg) for arg in argv]
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            pytest.fail(f'the documented command does not parse as written: {line} '
                        f'(argparse exited {exc.code})')
        captured = capsys.readouterr()
        assert code == 0, f'{line} exited {code}: {captured.out + captured.err}'
        assert 'Traceback' not in captured.out + captured.err
        ran += 1
    assert ran >= 4, 'the listing, scope, run and recipe examples must all execute'
    assert len(read_csv(str(tmp_path / 'clusters.csv'))) == 3
    assert (tmp_path / 'scope-out' / 'vm-crosswalk.csv').exists()
    assert (tmp_path / 'scope-out' / 'provenance.json').exists()
    # The pasted run wrote its plan and at least one finished unit.
    assert (tmp_path / 'harvest-out' / 'harvest.run' / 'plan.json').exists()
    units = list((tmp_path / 'harvest-out' / 'harvest.run' / 'units').iterdir())
    assert units and all(name.endswith(('.csv', '.json')) for name in
                         (path.name for path in units))


def test_readme_run_section_describes_the_defaults_and_the_resume():
    """Rule 7 + fix 6 (finding 8): the README's run section matches the tool -
    the shipped defaults, the three list flags, the defaults command with its
    exit codes, the consolidated ZIP contents, the expiry replay, the
    resume's checksum re-fetch - and no stale sentence saying no ZIP is
    written."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / 'README.md').read_text(encoding='utf-8')
    assert 'no ZIP yet' not in text, 'the README still says no ZIP is written'
    for phrase in ('ops-metric-harvest defaults', '--no-properties', '--resume',
                   '-PARTIAL.zip', 'ships', 'signs the run in again',
                   # Fix 6 (finding 8):
                   'also fetches the shipped properties',
                   'restores the earlier behaviour',
                   'exit 0', 'exit 2',
                   'consolidated',
                   'stops the run only',
                   'fails its sidecar checksum'):
        assert phrase in text, f'the run section does not mention {phrase!r}'
