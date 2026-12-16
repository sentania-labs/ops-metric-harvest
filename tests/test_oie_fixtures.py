"""Tests for the Operations Inventory Explorer fixture server.

The server is a local stand-in for the VCF Operations API. Each test names the awkward
case from the fixture plan that it checks.
"""

from __future__ import annotations

import pytest

from ops_metric_harvest import oie_fixtures as fx


@pytest.fixture()
def server():
    return fx.make_server("small", uuid_ids=False)


@pytest.fixture()
def large():
    return fx.make_server("large", uuid_ids=False)


def _ids(payload):
    return [row["identifier"] for row in payload["resourceList"]]


def _query(url, ids):
    """One raw POST /resources/stats/query; returns ``(status, body)``."""
    import json
    import urllib.error
    import urllib.request
    request = urllib.request.Request(
        url + "/suite-api/api/resources/stats/query",
        data=json.dumps({"resourceId": ids, "statKey": ["cpu|usage_average"],
                         "begin": fx.EPOCH_MS - 300000, "end": fx.EPOCH_MS,
                         "intervalType": "MINUTES", "intervalQuantifier": 5,
                         "rollUpType": "AVG"}).encode())
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_more_than_1000_resource_ids_is_the_captured_422():
    from tests.fixtures.oie_http import serve_fixture
    with serve_fixture() as (url, fixture, calls, control):
        # A thousand ids is under the cap: the query answers, unknown ids ignored
        # (the padding avoids vm-0006, whose own story is the 500).
        padding = [f"ghost-{n:04d}" for n in range(999)]
        status, body = _query(url, ["vm-0001"] + padding)
        assert status == 200
        # One real VM in the padding: it comes back; the ghosts are ignored.
        assert len(body["values"]) == 1
        # One past the cap, the captured 422 comes back, key for key.
        status, body = _query(url, ["vm-0001"] + [f"ghost-{n:04d}" for n in range(1000)])
        assert status == 422
        assert body == {
            "type": "Error",
            "message": 'Unable to process request due to semantically erroneous data in type "resourceId".',
            "moreInformation": [{"name": "Error", "value": "More than 1000 resourceId are provided."}],
            "httpStatusCode": 422, "apiErrorCode": 422}


def test_the_failure_hook_answers_one_expired_token_only_and_recovers():
    from tests.fixtures.oie_http import serve_fixture
    with serve_fixture() as (url, fixture, calls, control):
        asked = []

        def on_second_stats(method, path, body):
            # The failure matcher sees the path with the /suite-api/api prefix stripped.
            if path == "/resources/stats/query":
                asked.append(body)
                return len(asked) == 2
            return False

        control['failure'] = (
            on_second_stats, 401,
            'The provided token for auth scheme "OpsToken" is either invalid or has expired.',
            {"apiErrorCode": 1512})
        assert _query(url, ["vm-0001"])[0] == 200
        status, body = _query(url, ["vm-0001"])
        assert status == 401
        # The captured expired-token body: the message, the status, and the
        # 1512 api error code - which is not the HTTP status.
        assert body == {
            "message": 'The provided token for auth scheme "OpsToken" is either invalid or has expired.',
            "httpStatusCode": 401, "apiErrorCode": 1512, "type": "Error"}
        # And the next call recovers.
        assert _query(url, ["vm-0001"])[0] == 200


def _acquire(url, user='invented-operator', password='invented-password'):
    """One raw sign-in; returns the token the fake issues."""
    import json
    import urllib.request
    request = urllib.request.Request(
        url + "/suite-api/api/auth/token/acquire",
        data=json.dumps({"username": user, "password": password}).encode())
    with urllib.request.urlopen(request) as answer:
        return json.loads(answer.read())["token"]


def _authed_query(url, auth):
    """One raw stats query carrying the given headers; returns (status, body)."""
    import json
    import urllib.error
    import urllib.request
    request = urllib.request.Request(
        url + "/suite-api/api/resources/stats/query",
        data=json.dumps({"resourceId": ["vm-0001"], "statKey": ["cpu|usage_average"],
                         "begin": fx.EPOCH_MS - 300000, "end": fx.EPOCH_MS,
                         "intervalType": "MINUTES", "intervalQuantifier": 5,
                         "rollUpType": "AVG"}).encode(),
        headers=auth)
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_expire_after_serves_n_token_requests_then_kills_the_held_token():
    from tests.fixtures.oie_http import serve_fixture, EXPIRED_TOKEN_MESSAGE
    with serve_fixture() as (url, fixture, calls, control):
        fixture.throttle_served = True
        control['expire_after'] = 1
        try:
            auth = {"Authorization": "OpsToken " + _acquire(url)}
            # The sign-in itself never counts, and the first token-holding
            # request is served.
            assert _authed_query(url, auth)[0] == 200
            # The next one gets the captured expired-token body: the message,
            # the status, and the 401's apiErrorCode of 1512.
            status, body = _authed_query(url, auth)
            assert status == 401
            assert body == {"message": EXPIRED_TOKEN_MESSAGE,
                            "httpStatusCode": 401, "apiErrorCode": 1512, "type": "Error"}
            # The expiry kills the held token for good: the same header is
            # refused again, and only a sign-in - which issues a NEW token -
            # is served afterwards.
            assert _authed_query(url, auth)[0] == 401
            fresh = {"Authorization": "OpsToken " + _acquire(url)}
            assert _authed_query(url, fresh)[0] == 200
            # A request with no token at all never consumes the count.
            assert _query(url, ["vm-0001"])[0] == 200
        finally:
            control['expire_after'] = None
            control['expire_served'] = 0
            control['expire_done'] = False


def test_the_fake_issues_a_new_token_on_every_sign_in_and_refuses_the_earlier_one():
    """Finding 6: every sign-in issues a NEW token, and every earlier token
    the fake issued is refused with the captured expired-token answer - so a
    replay that reuses the expired token cannot pass an end-to-end test."""
    from tests.fixtures.oie_http import serve_fixture, EXPIRED_TOKEN_MESSAGE
    with serve_fixture() as (url, fixture, calls, control):
        first = _acquire(url)
        assert first == fx.FIXTURE_TOKEN  # the first token is the fixture's own
        second = _acquire(url)
        assert second != first
        # The earlier token is refused, key for key as the real server
        # refuses an expired one.
        status, body = _authed_query(url, {"Authorization": "OpsToken " + first})
        assert status == 401
        assert body == {"message": EXPIRED_TOKEN_MESSAGE,
                        "httpStatusCode": 401, "apiErrorCode": 1512, "type": "Error"}
        # The newest token is served.
        assert _authed_query(url, {"Authorization": "OpsToken " + second})[0] == 200


def test_refuse_sign_in_turns_away_only_the_next_sign_in():
    import urllib.error
    import urllib.request
    from ops_metric_harvest.oie_fixtures import FIXTURE_TOKEN
    from tests.fixtures.oie_http import serve_fixture
    with serve_fixture() as (url, fixture, calls, control):
        control['refuse_sign_in'] = True
        try:
            request = urllib.request.Request(
                url + "/suite-api/api/auth/token/acquire",
                data=b'{"username": "invented-operator", "password": "invented-password"}')
            with pytest.raises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request)
            assert caught.value.code == 401
            # The refusal was for the next sign-in only: the one after it
            # gets a token as always.
            assert _acquire(url) == FIXTURE_TOKEN
        finally:
            control['refuse_sign_in'] = False


# ---------------------------------------------------------------------------
# Call coverage
# ---------------------------------------------------------------------------


def test_small_and_large_are_the_two_sizes(server, large):
    assert server.size == "small"
    assert large.size == "large"
    assert fx.make_server("medium", uuid_ids=False).size == "small"


def test_every_call_on_the_list_is_answered(server):
    template = {
        ("GET", "/auth/sources"),
        ("POST", "/auth/token/acquire"),
        ("GET", "/versions/current"),
        ("GET", "/auth/currentuser"),
        ("GET", "/auth/currentuser/permissions"),
        ("POST", "/auth/token/release"),
        ("GET", "/adapterkinds"),
        ("GET", "/adapters"),
        ("GET", "/adapterkinds/{adapterKindKey}/resourcekinds"),
        ("GET", "/adapterkinds/{adapterKindKey}/resourcekinds/{resourceKindKey}/statkeys"),
        ("GET", "/adapterkinds/{adapterKindKey}/resourcekinds/{resourceKindKey}/properties"),
        ("GET", "/resources/{id}"),
        ("GET", "/resources"),
        ("POST", "/resources/query"),
        ("GET", "/resources/{id}/relationships"),
        ("POST", "/resources/bulk/relationships"),
        ("GET", "/resources/{id}/statkeys"),
        ("GET", "/resources/{id}/stats/latest"),
        ("POST", "/resources/stats/latest/query"),
        ("GET", "/resources/{id}/properties"),
        ("POST", "/resources/properties/latest/query"),
        ("POST", "/resources/stats/query"),
    }
    assert template == {(call["method"], call["path"]) for call in fx.call_list()}

    answered = [
        "/auth/sources",
        "/versions/current",
        "/auth/currentuser",
        "/auth/currentuser/permissions",
        "/adapterkinds",
        "/adapters",
        "/adapterkinds/VMWARE/resourcekinds",
        "/adapterkinds/VMWARE/resourcekinds/VirtualMachine/statkeys",
        "/adapterkinds/VMWARE/resourcekinds/VirtualMachine/properties",
        "/resources/vm-0001",
        "/resources",
        "/resources/vm-0001/relationships",
        "/resources/vm-0001/statkeys",
        "/resources/vm-0001/stats/latest",
        "/resources/vm-0001/properties",
    ]
    for path in answered:
        assert server.handle("GET", path) is not None, path
    for path, body in (
        ("/auth/token/acquire", {}),
        ("/auth/token/release", None),
        ("/resources/query", {"resourceId": ["vm-0001"]}),
        ("/resources/bulk/relationships", {"relationshipType": "CHILD", "resourceIds": ["ccr-a"]}),
        ("/resources/stats/latest/query", {"resourceIds": ["vm-0001"], "statKeys": ["cpu|usage_average"]}),
        ("/resources/properties/latest/query", {"resourceIds": ["vm-0001"], "propertyKeys": ["summary|nics"]}),
        ("/resources/stats/query", {"resourceId": ["vm-0001"], "statKey": ["cpu|usage_average"]}),
    ):
        assert server.handle("POST", path, None, body) is not None, path


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/nothing"),
        ("GET", "/adapterkinds/"),
        ("GET", "/adapterkinds/VMWARE"),
        ("GET", "/adapterkinds/VMWARE/resourcekinds/VirtualMachine"),
        ("GET", "/adapterkinds/VMWARE/resourcekinds/VirtualMachine/statkeys/extra"),
        ("GET", "/resources/"),
        ("GET", "/resources/vm-0001/nothing"),
        ("POST", "/adapterkinds"),
        ("POST", "/resources/vm-0001"),
    ],
)
def test_a_path_off_the_call_list_is_404(server, method, path):
    with pytest.raises(fx.FixtureError) as info:
        server.handle(method, path)
    assert info.value.status == 404


# ---------------------------------------------------------------------------
# Authentication and metadata
# ---------------------------------------------------------------------------


def test_adapters_name_the_two_adapter_instances_the_resources_refer_to(server):
    payload = server.handle("GET", "/adapters")
    assert set(payload) == {"adapterInstancesInfoDto"}
    named = {row["id"]: row["resourceKey"]["name"] for row in payload["adapterInstancesInfoDto"]}
    assert named == {"ai-0001": "vc-harbor-01", "ai-0002": "sa-harbor-01"}
    sources = {state["adapterInstanceId"]
               for row in server.handle("GET", "/resources", {"pageSize": 1000})["resourceList"]
               for state in row["resourceStatusStates"]}
    assert sources <= set(named)


def test_auth_sources_keep_their_wrapper(server):
    payload = server.handle("GET", "/auth/sources")
    assert set(payload) == {"sources"}
    assert [source["name"] for source in payload["sources"]] == ["Local Users", "Harbor LDAP"]
    assert all("sourceType" in source for source in payload["sources"])
    assert not any(source["sourceType"]["key"] == "SSO" for source in payload["sources"])


def test_acquire_returns_token_validity_expiry_and_roles_in_milliseconds(server):
    payload = server.handle("POST", "/auth/token/acquire", body={})
    assert set(payload) == {"token", "validity", "expiresAt", "roles"}
    assert payload["token"] == fx.FIXTURE_TOKEN
    assert payload["validity"] == fx.TOKEN_VALIDITY_MS
    assert payload["expiresAt"] == fx.EPOCH_MS + fx.TOKEN_VALIDITY_MS
    assert isinstance(payload["validity"], int) and isinstance(payload["expiresAt"], int)
    assert payload["roles"] == ["ReadOnly"]


def test_release_returns_a_uuid(server):
    assert set(server.handle("POST", "/auth/token/release")) == {"uuid"}


def test_version_current_shape(server):
    payload = server.handle("GET", "/versions/current")
    # The 9.1.2 answer, keys for keys as the real server sends them.
    assert set(payload) == {"buildNumber", "description", "humanlyReadableReleaseDate",
                            "major", "minor", "minorMinor", "patch", "releaseName", "releasedDate"}
    assert payload["releaseName"] == "9.1.2"
    assert isinstance(payload["buildNumber"], int)


def test_the_eighteen_version_reports_no_patch_key():
    payload = fx.make_server("small", uuid_ids=False, version="8.18.7").handle("GET", "/versions/current")
    assert "patch" not in payload
    assert payload["releaseName"] == "8.18.7"


def test_current_user_and_permissions(server):
    user = server.handle("GET", "/auth/currentuser")
    assert set(user) == {"username", "role-permissions"}
    permissions = server.handle("GET", "/auth/currentuser/permissions")
    assert set(permissions) == {"role", "role-permissions"}
    assert permissions["role"] == "ReadOnly"


# ---------------------------------------------------------------------------
# Catalogues
# ---------------------------------------------------------------------------


def test_adapter_and_resource_kind_collections_keep_their_keys(server):
    kinds = server.handle("GET", "/adapterkinds")
    assert set(kinds) == {"adapter-kind"}
    assert {row["key"] for row in kinds["adapter-kind"]} == {"VMWARE", "STORAGE"}

    resource_kinds = server.handle("GET", "/adapterkinds/VMWARE/resourcekinds")
    assert set(resource_kinds) == {"resourceKind"}
    assert {"key", "name"} <= set(resource_kinds["resourceKind"][0])

    storage = server.handle("GET", "/adapterkinds/STORAGE/resourcekinds")["resourceKind"]
    assert {row["key"] for row in storage} == {
        "StorageArray",
        "StoragePool",
        "StorageVolume",
        "StorageSnapshot",
    }


def test_kind_catalogues_are_the_documented_shape(server):
    stats = server.handle("GET", "/adapterkinds/VMWARE/resourcekinds/VirtualMachine/statkeys")
    assert set(stats) == {"resourceTypeAttributes"}
    assert set(stats["resourceTypeAttributes"][0]) == {
        "key",
        "name",
        "unit",
        "dataType",
        "instanceType",
        "rollupType",
        "defaultMonitored",
    }
    properties = server.handle("GET", "/adapterkinds/VMWARE/resourcekinds/VirtualMachine/properties")
    assert set(properties["resourceTypeAttributes"][0]) == {"key", "name", "dataType", "property"}


def test_two_unrelated_hierarchies_have_their_own_keys(server):
    vm = server.handle("GET", "/adapterkinds/VMWARE/resourcekinds/VirtualMachine/statkeys")
    volume = server.handle("GET", "/adapterkinds/STORAGE/resourcekinds/StorageVolume/statkeys")
    vm_keys = {row["key"] for row in vm["resourceTypeAttributes"]}
    volume_keys = {row["key"] for row in volume["resourceTypeAttributes"]}
    assert {"cpu|usage_average", "guestfilesystem:*|usage"} <= vm_keys
    assert {"volume|used", "volume:*|iops"} <= volume_keys
    assert not vm_keys & volume_keys


def test_unknown_adapter_or_kind_is_404(server):
    with pytest.raises(fx.FixtureError) as info:
        server.handle("GET", "/adapterkinds/NONE/resourcekinds")
    assert info.value.status == 404
    with pytest.raises(fx.FixtureError) as info:
        server.handle("GET", "/adapterkinds/VMWARE/resourcekinds/Nothing/statkeys")
    assert info.value.status == 404


# ---------------------------------------------------------------------------
# Object, search, paging
# ---------------------------------------------------------------------------


def test_one_object_has_the_documented_fields(server):
    payload = server.handle("GET", "/resources/vm-0001")
    assert set(payload) == {
        "badges",
        "creationTime",
        "dtEnabled",
        "identifier",
        "relatedResources",
        "resourceHealth",
        "resourceHealthValue",
        "resourceKey",
        "resourceStatusStates",
    }
    assert set(payload["resourceKey"]) == {
        "adapterKindKey",
        "name",
        "resourceIdentifiers",
        "resourceKindKey",
    }
    # No top-level adapterInstanceId: the reporting adapters sit in the status states.
    assert "adapterInstanceId" not in payload
    state = payload["resourceStatusStates"][0]
    assert set(state) == {"adapterInstanceId", "resourceState", "resourceStatus", "statusMessage"}
    assert state["adapterInstanceId"] == "ai-0001"
    assert state["resourceStatus"] == "DATA_RECEIVING"
    # Identifiers wear the identifierType envelope, and nothing else.
    entry = payload["resourceKey"]["resourceIdentifiers"][0]
    assert set(entry) == {"identifierType", "value"}
    assert set(entry["identifierType"]) == {"dataType", "isPartOfUniqueness", "name"}


def test_an_object_two_adapters_report_carries_one_state_each(server):
    # The clustered estate's vSAN datastore is reported by the SAN adapter and
    # the vCenter adapter alike: two entries, the SAN one first.
    clustered = fx.make_server("clustered", uuid_ids=False)
    payload = clustered.handle("GET", "/resources/ds-3001")
    instances = [state["adapterInstanceId"] for state in payload["resourceStatusStates"]]
    assert instances == ["ai-0004", "ai-0001"]
    # A VMWARE cluster answers exactly one entry, its own adapter.
    single = clustered.handle("GET", "/resources/ccr-a")
    assert [state["adapterInstanceId"] for state in single["resourceStatusStates"]] == ["ai-0001"]


def test_search_by_name_takes_one_value(server):
    payload = server.handle("GET", "/resources", {"name": "web-01", "page": 0, "pageSize": 100})
    assert payload["pageInfo"]["totalCount"] == 1
    assert _ids(payload) == ["vm-0001"]


def test_regex_is_a_search_and_name_wins_when_both_are_sent(server):
    regex = server.handle("GET", "/resources", {"regex": "web-0[12]", "pageSize": 100})
    assert sorted(_ids(regex)) == ["vm-0001", "vm-0002"]
    both = server.handle("GET", "/resources", {"name": "web-01", "regex": "web-0[12]", "pageSize": 100})
    assert _ids(both) == ["vm-0001"]


def test_filters_narrow_by_kind_source_and_id(server):
    kind = server.handle("GET", "/resources", {"resourceKind": "Datastore", "pageSize": 100})
    assert all(row["resourceKey"]["resourceKindKey"] == "Datastore" for row in kind["resourceList"])
    source = server.handle("GET", "/resources", {"adapterInstanceId": "ai-0002", "pageSize": 100})
    assert all(state["adapterInstanceId"] == "ai-0002"
               for row in source["resourceList"] for state in row["resourceStatusStates"])
    by_id = server.handle("POST", "/resources/query", None, {"resourceId": ["vm-0001", "vm-0002"]})
    assert sorted(_ids(by_id)) == ["vm-0001", "vm-0002"]


def test_duplicate_names_in_one_source_and_across_sources(server):
    same_source = _ids(server.handle("GET", "/resources", {"name": "build-agent", "pageSize": 100}))
    assert same_source == ["vm-dup-01", "vm-dup-02", "vm-dup-03"]
    assert len({server.handle("GET", f"/resources/{item}")["resourceKey"]["name"] for item in same_source}) == 1
    across = _ids(server.handle("GET", "/resources", {"name": "ledger-db-01", "pageSize": 100}))
    assert "vm-ledger-01" in across and "vol-ledger" in across
    sources = {state["adapterInstanceId"]
               for item in across
               for state in server.handle("GET", f"/resources/{item}")["resourceStatusStates"]}
    assert sources == {"ai-0001", "ai-0002"}


def test_page_cap_answers_fewer_than_asked(large):
    payload = large.handle("GET", "/resources", {"pageSize": 5000})
    assert payload["pageInfo"]["pageSize"] == fx.PAGE_CAP
    assert len(payload["resourceList"]) == fx.PAGE_CAP
    assert payload["pageInfo"]["totalCount"] > fx.PAGE_CAP


def test_paging_walks_the_whole_result_without_repeats(server):
    total = server.handle("GET", "/resources", {"pageSize": 10})["pageInfo"]["totalCount"]
    seen = []
    page = 0
    while len(seen) < total:
        seen += _ids(server.handle("GET", "/resources", {"page": page, "pageSize": 10}))
        page += 1
    assert len(seen) == total
    assert len(set(seen)) == total


# ---------------------------------------------------------------------------
# Relationships and scope
# ---------------------------------------------------------------------------


def test_one_level_relationships_child_and_parent(server):
    children = server.handle("GET", "/resources/ccr-a/relationships", {"relationshipType": "CHILD", "pageSize": 100})
    assert {"host-0001", "ds-0001", "ds-0002"} <= set(_ids(children))
    parents = server.handle(
        "GET", "/resources/host-0001/relationships", {"relationshipType": "PARENT", "pageSize": 100}
    )
    assert _ids(parents) == ["ccr-a"]
    every = server.handle("GET", "/resources/host-0001/relationships", {"relationshipType": "ALL", "pageSize": 100})
    assert {"ccr-a", "pool-0001"} <= set(_ids(every))


def test_a_datastore_sits_under_both_roots(server):
    for root in ("ccr-a", "ccr-b"):
        children = _ids(
            server.handle("GET", f"/resources/{root}/relationships", {"relationshipType": "CHILD", "pageSize": 100})
        )
        assert "ds-0001" in children


def test_an_object_with_several_parents_lists_them_all(server):
    parents = _ids(
        server.handle("GET", "/resources/vm-0001/relationships", {"relationshipType": "PARENT", "pageSize": 100})
    )
    assert parents == ["host-0001", "pool-0001", "ds-0002"]


def _bulk(server, relation, ids, **extra):
    return server.handle(
        "POST",
        "/resources/bulk/relationships",
        {"page": 0, "pageSize": 1000},
        {"relationshipType": relation, "resourceIds": ids, **extra},
    )


def _edges(payload):
    return {(row["relatedResources"][0], row["resource"]["identifier"]) for row in payload["resourcesRelations"]}


def _all_rows(server, relation, ids, **extra):
    rows, page = [], 0
    while True:
        payload = server.handle(
            "POST",
            "/resources/bulk/relationships",
            {"page": page, "pageSize": fx.PAGE_CAP},
            {"relationshipType": relation, "resourceIds": ids, **extra},
        )
        rows += payload["resourcesRelations"]
        page += 1
        if page * fx.PAGE_CAP >= payload["pageInfo"]["totalCount"]:
            return rows


def test_a_resource_query_narrows_the_rows_not_the_walk(large):
    # The kind filter leaves the walk itself at depth 10, so the deeper kinds still appear.
    rows = _all_rows(
        large,
        "DESCENDANT",
        ["ccr-a"],
        resourceQuery={"resourceKind": ["VirtualMachine", "Datastore"]},
    )
    kinds = [row["resource"]["resourceKey"]["resourceKindKey"] for row in rows]
    assert kinds
    assert set(kinds) == {"VirtualMachine", "Datastore"}
    unfiltered = _all_rows(large, "DESCENDANT", ["ccr-a"])
    assert (
        len(rows)
        < len(unfiltered)
        == large.handle(
            "POST",
            "/resources/bulk/relationships",
            {"page": 0, "pageSize": 1},
            {"relationshipType": "DESCENDANT", "resourceIds": ["ccr-a"]},
        )["pageInfo"]["totalCount"]
    )
    # The count the paging reports is the filtered one.
    single = large.handle(
        "POST",
        "/resources/bulk/relationships",
        {"page": 0, "pageSize": fx.PAGE_CAP},
        {
            "relationshipType": "DESCENDANT",
            "resourceIds": ["sap-0001"],
            "resourceQuery": {"resourceKind": "StorageVolume"},
        },
    )
    assert single["pageInfo"]["totalCount"] == fx.LARGE_COUNTS["StorageVolume"] // fx.LARGE_COUNTS["StorageArray"] + 1
    assert {row["resource"]["resourceKey"]["resourceKindKey"] for row in single["resourcesRelations"]} == {
        "StorageVolume"
    }


def test_bulk_child_is_one_level_and_names_the_requested_id_each_row_belongs_to(server):
    payload = _bulk(server, "CHILD", ["ccr-a"])
    assert set(payload) == {"resourcesRelations", "pageInfo", "links", "relationshipType"}
    assert payload["relationshipType"] == "CHILD"
    one_level = server.handle("GET", "/resources/ccr-a/relationships", {"relationshipType": "CHILD", "pageSize": 100})
    assert _edges(payload) == {("ccr-a", identifier) for identifier in _ids(one_level)}
    assert payload["pageInfo"]["totalCount"] == len(_ids(one_level))
    assert all(row["relatedResources"] == ["ccr-a"] for row in payload["resourcesRelations"])
    # No self edge, and no grandchildren.
    assert ("ccr-a", "ccr-a") not in _edges(payload)
    assert "vm-0001" not in {row["resource"]["identifier"] for row in payload["resourcesRelations"]}


def test_bulk_child_on_a_large_root_is_still_one_level(large):
    payload = _bulk(large, "CHILD", ["ccr-a"])
    one_level = large.handle("GET", "/resources/ccr-a/relationships", {"relationshipType": "CHILD", "pageSize": 1000})
    assert payload["pageInfo"]["totalCount"] == one_level["pageInfo"]["totalCount"] < 100


def test_bulk_parent_is_one_level_and_descendant_goes_deeper(server):
    parents = _bulk(server, "PARENT", ["vm-0001"])
    assert _edges(parents) == {("vm-0001", "host-0001"), ("vm-0001", "pool-0001"), ("vm-0001", "ds-0002")}
    descendants = {
        row["resource"]["identifier"] for row in _bulk(server, "DESCENDANT", ["ccr-a"])["resourcesRelations"]
    }
    assert {"host-0001", "vm-0001"} <= descendants
    shallow = {
        row["resource"]["identifier"]
        for row in _bulk(server, "DESCENDANT", ["ccr-a"], hierarchyDepth=1)["resourcesRelations"]
    }
    assert "host-0001" in shallow and "vm-0001" not in shallow


def test_descendant_rows_name_only_the_requested_root(server):
    """The real DESCENDANT answer never repeats an immediate parent: every row's
    relatedResources is just the root the query asked for."""
    deep = _all_rows(server, "DESCENDANT", ["ccr-a"])
    assert deep
    assert all(row["relatedResources"] == ["ccr-a"] for row in deep)
    # The depth cap still holds: with depth 1 only the first level comes back.
    shallow = _bulk(server, "DESCENDANT", ["ccr-a"], hierarchyDepth=1)
    assert all(row["relatedResources"] == ["ccr-a"] for row in shallow["resourcesRelations"])


@pytest.mark.parametrize("size", ["small", "large"])
@pytest.mark.parametrize("relation", ["PARENT", "ANCESTOR"])
def test_bulk_upward_walks_answer_for_every_kind_of_root(size, relation):
    server = fx.make_server(size, uuid_ids=False)
    for root in ("ccr-a", "host-0001", "vm-0001", "ds-0001", "vol-0001", "snap-0001", "sap-0001", "sa-0001"):
        rows = _all_rows(server, relation, [root])
        listed = {row["resource"]["identifier"] for row in rows}
        one_level = server.handle("GET", f"/resources/{root}/relationships", {"relationshipType": "PARENT"})
        assert set(_ids(one_level)) <= listed, root
        assert all(item for row in rows for item in row["relatedResources"])
    chain = {row["resource"]["identifier"] for row in _all_rows(server, "ANCESTOR", ["vm-0001"])}
    assert {"host-0001", "ccr-a"} <= chain


@pytest.mark.parametrize("size", ["small", "large"])
def test_bulk_descendant_walk_terminates_on_a_cycle_in_both_sizes(size):
    server = fx.make_server(size, uuid_ids=False)
    rows = _all_rows(server, "DESCENDANT", [fx.CYCLE_POOL])
    # The real rows name only the root, so the cycle shows as a repeat reached
    # but never followed: every row names the pool, and the pool is emitted once.
    assert rows
    assert all(row["relatedResources"] == [fx.CYCLE_POOL] for row in rows)
    identifiers = [row["resource"]["identifier"] for row in rows]
    assert len(identifiers) == len(set(identifiers))
    assert sum(1 for identifier in identifiers if identifier == fx.CYCLE_POOL) == 1
    assert fx.CYCLE_VOLUME in identifiers


@pytest.mark.parametrize("relation", ["CHILD", "DESCENDANT"])
def test_a_bulk_children_query_on_host_0003_is_403(server, relation):
    with pytest.raises(fx.FixtureError) as info:
        _bulk(server, relation, ["host-0003"])
    assert info.value.status == 403
    assert _bulk(server, "PARENT", ["host-0003"])["resourcesRelations"]
    assert _bulk(server, "CHILD", ["host-0001"])["resourcesRelations"]


def test_bulk_relationships_404_when_no_id_exists(server):
    with pytest.raises(fx.FixtureError) as info:
        server.handle(
            "POST",
            "/resources/bulk/relationships",
            {},
            {"relationshipType": "CHILD", "resourceIds": ["nope-1", "nope-2"]},
        )
    assert info.value.status == 404


def test_a_failed_relationship_query_is_403_and_names_nothing_else(server):
    with pytest.raises(fx.FixtureError) as info:
        server.handle("GET", "/resources/host-0003/relationships", {"relationshipType": "CHILD"})
    assert info.value.status == 403
    assert info.value.reason == "Forbidden"
    for relation in ("ALL",):
        with pytest.raises(fx.FixtureError):
            server.handle("GET", "/resources/host-0003/relationships", {"relationshipType": relation})
    with pytest.raises(fx.FixtureError):
        server.handle("GET", "/resources/host-0003/relationships")
    parents = server.handle("GET", "/resources/host-0003/relationships", {"relationshipType": "PARENT"})
    assert _ids(parents)


def test_a_property_key_the_kind_does_not_define_is_not_listed(server):
    payload = server.handle(
        "POST",
        "/resources/properties/latest/query",
        None,
        {"resourceIds": ["ds-0001", "vm-0001"], "propertyKeys": ["summary|guest|fullName", "summary|nics"]},
    )
    listed = {row["resourceId"]: [entry["statKey"] for entry in row["property-contents"]["property-content"]]
              for row in payload["values"]}
    assert listed == {"vm-0001": ["summary|guest|fullName", "summary|nics"]}


# ---------------------------------------------------------------------------
# Keys on an object
# ---------------------------------------------------------------------------


def _keys(server, identifier):
    """The stat keys one object lists, out of the real ``{"stat-key": [{"key"}]}`` wrapper."""
    return [entry["key"] for entry in server.handle("GET", f"/resources/{identifier}/statkeys")["stat-key"]]


def test_object_statkeys_are_keys_only(server):
    payload = server.handle("GET", "/resources/vm-0001/statkeys")
    assert set(payload) == {"stat-key"}
    assert {"key": "cpu|usage_average"} in payload["stat-key"]
    assert all(set(entry) == {"key"} for entry in payload["stat-key"])


def test_an_instanced_key_is_listed_in_full_with_colon_and_spaces(server):
    # The real server lists the virtual disk aggregate under its full name.
    assert "virtualDisk:Aggregate of all instances|commandsAveraged_average" in _keys(server, "vm-0001")
    assert "virtualDisk|commandsAveraged_average" not in _keys(server, "vm-0001")


def test_instanced_keys_are_expanded_and_differ_per_object(server):
    def instanced(identifier):
        return sorted(key for key in _keys(server, identifier) if ":" in key)

    vm1 = instanced("vm-0001")
    assert "cpu:1|usage_average" in vm1 and "cpu:4|usage_average" in vm1 and "cpu:5|usage_average" not in vm1
    assert "mem:nic0|usage_average" in vm1 and "mem:nic2|usage_average" in vm1
    assert "guestfilesystem:/var|usage" in vm1
    assert len(vm1) == 11
    # The same keys with different instance counts on the next objects.
    assert len(instanced("vm-0002")) == 9
    assert len(instanced("vm-0003")) == 7
    assert len(instanced("vm-0004")) == 14
    host = _keys(server, "host-0001")
    assert "cpu|usage_average" in host and "cpu:1|usage_average" not in host
    assert "cpu:3|usage_average" in instanced("ccr-a")


def test_a_key_present_on_most_objects_but_not_all(server):
    missing = [key for key in _keys(server, "vm-0001") if key == "cpu|readyPct"]
    assert missing == []
    assert "cpu|readyPct" in _keys(server, "vm-0007")


@pytest.mark.parametrize("size", ["small", "large"])
def test_the_datastore_count_is_the_configured_count(size):
    counts = fx.SMALL_COUNTS if size == "small" else fx.LARGE_COUNTS
    described = fx.describe_fixture(size)
    assert described["by_kind"]["VMWARE/Datastore"] == counts["Datastore"]
    server = fx.make_server(size, uuid_ids=False)
    found = server.handle("GET", "/resources", {"resourceKind": "Datastore", "pageSize": 1})
    assert found["pageInfo"]["totalCount"] == counts["Datastore"]


def test_the_ordinal_rules_apply_to_vm_ids_only(server):
    absent = {f"vm-{n:04d}" for n in range(1, 7)}
    for identifier in ("vm-dup-01", "vm-dup-02", "vm-ledger-01", "vm-0007"):
        assert "cpu|readyPct" in _keys(server, identifier), identifier
    for identifier in absent:
        assert "cpu|readyPct" not in _keys(server, identifier), identifier
    vm1 = [key for key in _keys(server, "vm-0001") if key.startswith("cpu:")]
    dup = [key for key in _keys(server, "vm-dup-01") if key.startswith("cpu:")]
    assert len(vm1) == 4 and len(dup) > len(vm1)


def test_ip_addresses_are_unique_per_object(server):
    ids = [row["identifier"] for row in server.world.objects if row["resourceKindKey"] == "VirtualMachine"]
    body = {"resourceIds": ids, "propertyKeys": ["summary|ipAddress"]}
    values = server.handle("POST", "/resources/properties/latest/query", None, body)["values"]
    addresses = [row["property-contents"]["property-content"][0]["values"][0] for row in values]
    assert len(addresses) == len(ids) == len(set(addresses))


@pytest.mark.parametrize("key", ["cpu|usage_average", "cpu:1|usage_average", "mem:nic0|usage_average"])
def test_cpu_and_memory_usage_samples_follow_the_usage_rule_for_instanced_keys_too(server, key):
    stat = _history(server, "vm-0002", [key], "MINUTES", 5)[key]
    # The usage rule runs from 17.5 to 24.5 percent; the generic rule climbs to 99.
    assert stat["data"]
    assert all(17.5 <= value <= 24.5 for value in stat["data"])


@pytest.mark.parametrize("size", ["small", "large"])
def test_no_object_lists_a_stat_key_twice(size):
    server = fx.make_server(size, uuid_ids=False)
    for identifier in ("sap-0001", "pool-0001", "vm-0001", "vol-0001", "vol-ledger", "snap-0001"):
        keys = _keys(server, identifier)
        assert len(keys) == len(set(keys)), identifier
    volume = _keys(server, "vol-0001")
    assert {"volume:0|iops", "volume:1|iops", "volume:0|latency", "volume:2|latency"} <= set(volume)
    latest = server.handle("GET", "/resources/vol-0001/stats/latest")
    assert len(latest["values"]) == len(volume)


def test_a_template_lists_no_keys_at_all(server):
    assert server.handle("GET", "/resources/vm-tpl-0001/statkeys") == {"stat-key": []}


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

_RANGE = {"begin": fx.EPOCH_MS - 2592000000, "end": fx.EPOCH_MS}


def test_history_response_nests_as_the_client_parses_it(server):
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": ["vm-0001"],
            "statKey": ["cpu|usage_average"],
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
            **_RANGE,
        },
    )
    assert set(payload) == {"values"}
    entry = payload["values"][0]
    assert set(entry) == {"resourceId", "stat-list"}
    assert set(entry["stat-list"]) == {"stat"}
    stat = entry["stat-list"]["stat"][0]
    assert set(stat) == {"statKey", "timestamps", "data", "rollUpType", "intervalUnit"}
    assert set(stat["statKey"]) == {"key"}
    assert len(stat["timestamps"]) == len(stat["data"])
    assert all(isinstance(stamp, int) for stamp in stat["timestamps"])
    assert isinstance(stat["rollUpType"], str)
    # The interval is an object, never a bare unit string or a top-level quantifier.
    assert stat["intervalUnit"] == {"intervalType": "MINUTES", "quantifier": 5}


def test_history_trims_to_a_range_that_excludes_its_end(server):
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": ["vm-0002"],
            "statKey": ["cpu|usage_average"],
            "begin": fx.EPOCH_MS - 86400000,
            "end": fx.EPOCH_MS,
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
        },
    )
    stat = payload["values"][0]["stat-list"]["stat"][0]
    # 24 hours of 5-minute samples is 288 rows, not 289, stamped at bucket end minus 1 ms.
    assert len(stat["timestamps"]) == 288
    assert stat["timestamps"][0] == fx.EPOCH_MS - 86400000 + fx.INTERVAL_MS - 1
    assert stat["timestamps"][-1] == fx.EPOCH_MS - 1
    assert all(stamp % fx.INTERVAL_MS == fx.INTERVAL_MS - 1 for stamp in stat["timestamps"])


def test_begin_defaults_to_24_hours_before_end(server):
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {"resourceId": ["vm-0002"], "statKey": ["cpu|usage_average"], "end": fx.EPOCH_MS},
    )
    assert len(payload["values"][0]["stat-list"]["stat"][0]["timestamps"]) == 288


def _history(server, resource, keys, unit, quantifier, rollup="AVG"):
    return _history_range(server, resource, keys, unit, quantifier, _RANGE["begin"], _RANGE["end"], rollup)


def _history_range(server, resource, keys, unit, quantifier, begin, end, rollup="AVG"):
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": [resource],
            "statKey": keys,
            "intervalType": unit,
            "intervalQuantifier": quantifier,
            "rollUpType": rollup,
            "begin": begin,
            "end": end,
        },
    )
    return {stat["statKey"]["key"]: stat for stat in payload["values"][0]["stat-list"]["stat"]}


@pytest.mark.parametrize("unit, quantifier", [("MINUTES", 5), ("MINUTES", 1)])
def test_the_interval_unit_reports_the_collected_cadence_in_its_own_unit(server, unit, quantifier):
    stats = _history(server, "vm-0002", ["cpu|usage_average"], unit, quantifier)
    stat = stats["cpu|usage_average"]
    stamps = stat["timestamps"]
    interval = stat["intervalUnit"]
    # The reported cadence is the real spacing of the samples, counted in the reported unit.
    unit_seconds = {"SECONDS": 1, "MINUTES": 60, "HOURS": 3600, "DAYS": 86400}[interval["intervalType"]]
    assert {stamps[i + 1] - stamps[i] for i in range(len(stamps) - 1)} == {
        interval["quantifier"] * unit_seconds * 1000}
    assert interval == {"intervalType": "MINUTES", "quantifier": 5}
    assert stat["rollUpType"] == "AVG"


@pytest.mark.parametrize("unit, quantifier, step_ms, stamp_mod",
                         [("HOURS", 1, 3600000, 3599999), ("DAYS", 1, 86400000, 86399999)])
def test_an_hourly_or_daily_request_returns_buckets_in_its_own_unit(server, unit, quantifier, step_ms, stamp_mod):
    stats = _history(server, "vm-0002", ["cpu|usage_average"], unit, quantifier)
    stat = stats["cpu|usage_average"]
    stamps = stat["timestamps"]
    # The fake honours the request: hourly buckets stamped hh:59:59.999 or
    # daily buckets stamped 23:59:59.999 UTC, and the metadata says so.
    assert stat["intervalUnit"] == {"intervalType": unit, "quantifier": quantifier}
    assert {stamp % step_ms for stamp in stamps} == {stamp_mod}
    assert {stamps[i + 1] - stamps[i] for i in range(len(stamps) - 1)} == {step_ms}


def test_hourly_and_daily_requests_return_one_bucket_past_the_end(server):
    for unit, step_ms in (("HOURS", 3600000), ("DAYS", 86400000)):
        aligned = fx.EPOCH_MS - fx.EPOCH_MS % step_ms  # a bucket boundary of the unit
        stats = _history_range(server, "vm-0002", ["cpu|usage_average"], unit, 1,
                               aligned - 7 * 86400000, aligned)
        stamps = stats["cpu|usage_average"]["timestamps"]
        # The partial bucket in progress at end comes back stamped past it, as
        # the real servers answer: the next hh:59:59.999, or the next day's
        # 23:59:59.999.
        assert stamps[-1] == aligned + step_ms - 1
        assert all(stamps[i + 1] - stamps[i] == step_ms for i in range(len(stamps) - 1))


def test_a_powered_off_vm_answers_history_with_no_values():
    server = fx.make_server("clustered", uuid_ids=False)
    body = {"resourceId": ["vm-3002"], "statKey": ["cpu|usage_average"],
            "begin": fx.EPOCH_MS - 86400000, "end": fx.EPOCH_MS,
            "intervalType": "MINUTES", "intervalQuantifier": 5, "rollUpType": "AVG"}
    # vm-3002 reports Powered Off; the captured powered-off case is 200 with
    # an empty values array, on both routes.
    assert server.handle("POST", "/resources/stats/query", None, body)["values"] == []
    assert server.handle("GET", "/resources/stats",
                         {"resourceId": "vm-3002", "statKey": "cpu|usage_average",
                          "begin": str(fx.EPOCH_MS - 86400000), "end": str(fx.EPOCH_MS)})["values"] == []


def test_an_hourly_key_beside_5_minute_keys_is_labelled_hourly(server):
    stats = _history(server, "vm-0005", ["cpu|usage_average", "disk|requests"], "MINUTES", 5)
    assert stats["disk|requests"]["intervalUnit"] == {"intervalType": "HOURS", "quantifier": 1}
    assert stats["cpu|usage_average"]["intervalUnit"] == {"intervalType": "MINUTES", "quantifier": 5}
    hourly = stats["disk|requests"]["timestamps"]
    assert {hourly[i + 1] - hourly[i] for i in range(len(hourly) - 1)} == {3600000}


def test_only_vm_0005_carries_the_hourly_key(server):
    for identifier in ("vm-0001", "vm-0002", "vm-dup-01"):
        stat = _history(fx.make_server("small", uuid_ids=False), identifier, ["disk|requests"], "MINUTES", 5)["disk|requests"]
        stamps = stat["timestamps"]
        assert {stamps[i + 1] - stamps[i] for i in range(len(stamps) - 1)} == {300000}, identifier


def test_instanced_catalogue_keys_say_so(server):
    entries = server.handle("GET", "/adapterkinds/STORAGE/resourcekinds/StorageVolume/statkeys")[
        "resourceTypeAttributes"
    ]
    instanced = {entry["key"]: entry["instanceType"] for entry in entries if "*" in entry["key"]}
    assert instanced == {"volume:*|iops": "Other", "volume:*|latency": "Other"}


def test_no_rollup_still_nests_the_interval_unit(server):
    stat = _history(server, "vm-0002", ["cpu|usage_average"], "MINUTES", 5, rollup="NONE")["cpu|usage_average"]
    assert stat["rollUpType"] == "NONE"
    # The interval is an object; there is no bare top-level quantifier in any answer.
    assert stat["intervalUnit"] == {"intervalType": "MINUTES", "quantifier": 5}
    assert "intervalQuantifier" not in stat


def test_14_days_at_5_minutes_hourly_before(server):
    stat = _history(server, "vm-0001", ["cpu|usage_average"], "MINUTES", 5)["cpu|usage_average"]
    stamps = stat["timestamps"]
    day_ms = 86400000
    recent_from = fx.EPOCH_MS - 14 * day_ms
    recent = [stamp for stamp in stamps if stamp >= recent_from]
    older = [stamp for stamp in stamps if stamp < recent_from]
    # 14 days at 5 minutes, then the other 16 days of the 30-day range at one an hour.
    assert len(recent) == 14 * 24 * 12
    assert len(older) == 16 * 24
    assert {recent[i + 1] - recent[i] for i in range(len(recent) - 1)} == {300000}
    assert {older[i + 1] - older[i] for i in range(len(older) - 1)} == {3600000}
    assert stat["intervalUnit"] == {"intervalType": "MINUTES", "quantifier": 5}


def test_an_hourly_only_window_reports_the_hourly_cadence(server):
    # A window entirely inside the hourly part of the mixed series: the reported cadence is 1 hour.
    stats = _history_range(
        server, "vm-0001", ["cpu|usage_average"], "HOURS", 1, fx.EPOCH_MS - 25 * 86400000, fx.EPOCH_MS - 20 * 86400000
    )
    stat = stats["cpu|usage_average"]
    stamps = stat["timestamps"]
    assert {stamps[i + 1] - stamps[i] for i in range(len(stamps) - 1)} == {3600000}
    assert stat["intervalUnit"] == {"intervalType": "HOURS", "quantifier": 1}


def test_a_sparse_key_has_one_3_hour_hole(server):
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": ["vm-0003"],
            "statKey": ["cpu|usage_average"],
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
            **_RANGE,
        },
    )
    stamps = payload["values"][0]["stat-list"]["stat"][0]["timestamps"]
    gaps = [stamps[i + 1] - stamps[i] for i in range(len(stamps) - 1)]
    assert max(gaps) == 10800000
    assert gaps.count(300000) == len(gaps) - 1


def test_a_key_listed_with_no_samples_returns_nothing(server):
    assert "disk|requests" in _keys(server, "vm-0004")
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": ["vm-0004"],
            "statKey": ["disk|requests"],
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
            **_RANGE,
        },
    )
    assert payload["values"] == []
    # The same call for a key the object does not have is indistinguishable.
    assert "cpu|readyPct" not in _keys(server, "vm-0001")


def test_a_bad_key_beside_a_good_one_returns_only_the_good_one(server):
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": ["vm-0001"],
            "statKey": ["made|up|key", "cpu|usage_average"],
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
            **_RANGE,
        },
    )
    stats = payload["values"][0]["stat-list"]["stat"]
    assert [stat["statKey"]["key"] for stat in stats] == ["cpu|usage_average"]


def test_a_post_query_ignores_an_unknown_resource_with_200(server):
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": ["vm-0002", "vm-9999"],
            "statKey": ["cpu|usage_average"],
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
            **_RANGE,
        },
    )
    assert [row["resourceId"] for row in payload["values"]] == ["vm-0002"]


def _get_history(server, resource, keys, begin=None, end=None):
    return server.handle(
        "GET",
        "/resources/stats",
        {
            "resourceId": resource,
            "statKey": keys,
            "begin": str(fx.EPOCH_MS - 86400000 if begin is None else begin),
            "end": str(fx.EPOCH_MS if end is None else end),
            "intervalType": "MINUTES",
            "intervalQuantifier": "5",
            "rollUpType": "AVG",
        },
    )


def test_the_get_history_route_answers_the_same_shape_as_the_post(server):
    payload = _get_history(server, "vm-0002", ["cpu|usage_average", "mem|usage_average"])
    assert set(payload) == {"values"}
    entry = payload["values"][0]
    assert entry["resourceId"] == "vm-0002"
    stats = {stat["statKey"]["key"]: stat for stat in entry["stat-list"]["stat"]}
    assert set(stats) == {"cpu|usage_average", "mem|usage_average"}
    for stat in stats.values():
        assert stat["intervalUnit"] == {"intervalType": "MINUTES", "quantifier": 5}
        assert all(stamp % fx.INTERVAL_MS == fx.INTERVAL_MS - 1 for stamp in stat["timestamps"])


def test_an_unknown_resource_on_the_get_history_route_is_404(server):
    with pytest.raises(fx.FixtureError) as info:
        _get_history(server, "vm-9999", ["cpu|usage_average"])
    assert info.value.status == 404


def test_an_instanced_key_round_trips_through_the_get_route_with_colon_and_spaces(server):
    key = "virtualDisk:Aggregate of all instances|commandsAveraged_average"
    assert key in _keys(server, "vm-0001")
    payload = _get_history(server, "vm-0001", [key])
    stat = payload["values"][0]["stat-list"]["stat"][0]
    assert stat["statKey"]["key"] == key


def test_samples_exactly_on_window_edges(server):
    boundary = fx.EPOCH_MS - 43200000
    payload = server.handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": ["vm-0002"],
            "statKey": ["cpu|usage_average"],
            "begin": boundary,
            "end": boundary + 300000,
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
        },
    )
    stat = payload["values"][0]["stat-list"]["stat"][0]
    # The bucket beginning on the boundary is stamped at its end minus 1 ms, inside the window.
    assert stat["timestamps"] == [boundary + fx.INTERVAL_MS - 1]


def _edge_value(resource, begin):
    payload = fx.make_server("small", uuid_ids=False).handle(
        "POST",
        "/resources/stats/query",
        None,
        {
            "resourceId": [resource],
            "statKey": ["cpu|usage_average"],
            "begin": begin,
            "end": fx.EDGE_SAMPLE + 300000,
            "intervalType": "MINUTES",
            "intervalQuantifier": 5,
            "rollUpType": "AVG",
        },
    )
    stat = payload["values"][0]["stat-list"]["stat"][0]
    return stat["data"][stat["timestamps"].index(fx.EDGE_SAMPLE)]


def test_one_sample_differs_between_two_fetches_of_the_same_object_and_time():
    # The same object, key and time, fetched by a window that contains it and by one that begins on it.
    wide = _edge_value("vm-0011", fx.EDGE_SAMPLE - 3600000)
    narrow = _edge_value("vm-0011", fx.EDGE_SAMPLE)
    assert wide != narrow
    assert _edge_value("vm-0011", fx.EDGE_SAMPLE - 3600000) == wide
    assert _edge_value("vm-0010", fx.EDGE_SAMPLE - 3600000) == _edge_value("vm-0010", fx.EDGE_SAMPLE)


# ---------------------------------------------------------------------------
# Preview and properties
# ---------------------------------------------------------------------------


def test_stats_latest_honours_max_samples_and_current_only(server):
    two = server.handle("GET", "/resources/vm-0002/stats/latest", {"statKey": "cpu|usage_average", "maxSamples": 2})
    # One entry per sample, each with a scalar timestamp and a scalar value, stamped at
    # bucket end minus 1 ms like every other sample.
    assert [row["timestamp"] for row in two["values"]] == [
        fx.EPOCH_MS - fx.INTERVAL_MS - 1,
        fx.EPOCH_MS - 1,
    ]
    assert all(isinstance(row["timestamp"], int) and isinstance(row["data"], float) for row in two["values"])
    empty = server.handle("GET", "/resources/vm-0004/stats/latest", {"statKey": "disk|requests", "maxSamples": 2})
    assert empty["values"] == []
    trimmed = server.handle(
        "GET",
        "/resources/vm-0004/stats/latest",
        {"statKey": ["disk|requests", "cpu|usage_average"], "maxSamples": 1, "currentOnly": "true"},
    )
    assert len(trimmed["values"]) == 1
    assert trimmed["values"][0]["timestamp"] == fx.EPOCH_MS - 1


def test_a_1000_id_latest_query_on_the_large_estate_returns_the_last_6_hours(large):
    ids = [f"vm-{n:04d}" for n in range(1, 1001)]
    payload = large.handle(
        "POST",
        "/resources/stats/latest/query",
        None,
        {
            "resourceIds": ids,
            "statKeys": ["cpu|usage_average", "mem|usage_average", "cpu|corecount_provisioned"],
            "maxSamples": 500,
        },
    )
    assert len(payload["values"]) == 1000
    for entry in payload["values"][:3]:
        for stat in entry["stat-list"]:
            stamps = [row["timestamp"] for row in stat["values"]]
            assert len(stamps) == 6 * 12
            assert stamps[-1] == fx.EPOCH_MS - 1
            assert stamps[0] == fx.EPOCH_MS - 6 * 3600000 + fx.INTERVAL_MS - 1


def test_stats_latest_query_carries_object_id_and_per_key_values(server):
    payload = server.handle(
        "POST",
        "/resources/stats/latest/query",
        None,
        {"resourceIds": ["vm-0001", "vm-0002"], "statKeys": ["cpu|usage_average"], "maxSamples": 2},
    )
    for entry in payload["values"]:
        assert set(entry) == {"objectId", "stat-list"}
        for item in entry["stat-list"]:
            assert set(item) == {"key", "values"}
            assert all(set(row) == {"timestamp", "data"} for row in item["values"])


def test_properties_for_one_object_arrive_in_the_envelope(server):
    payload = server.handle("GET", "/resources/vm-0001/properties")
    assert set(payload) == {"property", "resourceId"}
    assert payload["resourceId"] == "vm-0001"
    rows = payload["property"]
    assert all(set(row) == {"name", "value"} for row in rows)
    by_key = {row["name"]: row["value"] for row in rows}
    assert by_key["summary|guest|fullName"] == "Ubuntu 22.04.3 LTS"
    assert by_key["summary|nics"] == ""


def test_an_unknown_resource_404_carries_the_captured_error_body():
    import json
    import urllib.error
    import urllib.request
    from tests.fixtures.oie_http import serve_fixture
    with serve_fixture() as (url, fixture, calls, control):
        request = urllib.request.Request(url + "/suite-api/api/resources/stats?resourceId=vm-9999")
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        assert caught.value.code == 404
        # The captured 404 names the missing resources and carries the status
        # twice; every 9.1.2 error body also carries the type.
        assert json.loads(caught.value.read()) == {
            "message": "The Resources vm-9999 were not found.",
            "httpStatusCode": 404, "apiErrorCode": 404, "type": "Error"}


def test_the_older_server_error_body_carries_no_type():
    import json
    import urllib.error
    import urllib.request
    from tests.fixtures.oie_http import serve_fixture
    with serve_fixture(version="8.18.7") as (url, fixture, calls, control):
        request = urllib.request.Request(url + "/suite-api/api/resources/stats?resourceId=vm-9999")
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        assert json.loads(caught.value.read()) == {
            "message": "The Resources vm-9999 were not found.",
            "httpStatusCode": 404, "apiErrorCode": 404}


def test_the_default_host_and_datastore_carry_string_and_numeric_properties(server):
    for identifier in ("host-0001", "ds-0001"):
        envelope = server.handle("GET", f"/resources/{identifier}/properties")
        # Both captures hold both sample shapes on each kind, and the GET
        # envelope's values are strings throughout.
        assert all(isinstance(row["value"], str) for row in envelope["property"]), identifier
        names = [row["name"] for row in envelope["property"]]
        payload = server.handle(
            "POST", "/resources/properties/latest/query", None,
            {"resourceIds": [identifier], "propertyKeys": names},
        )
        content = payload["values"][0]["property-contents"]["property-content"]
        assert any("values" in entry for entry in content), identifier
        assert any("data" in entry for entry in content), identifier


def test_properties_query_answers_strings_and_numbers_the_real_way(server):
    payload = server.handle(
        "POST",
        "/resources/properties/latest/query",
        None,
        {
            "resourceIds": ["vm-0001", "ccr-a"],
            "propertyKeys": [
                "summary|guest|fullName",
                "config|hardware|numVirtualPhysDisk",
                "summary|nics",
                "summary|haEnabled",
            ],
        },
    )
    # The real envelope: resourceId, then property-contents.property-content with
    # parallel timestamps. A string property carries "values" and no "data"; a
    # numeric property carries "data" floats and no "values".
    assert all(set(row) == {"resourceId", "property-contents"} for row in payload["values"])
    by_object = {row["resourceId"]: {entry["statKey"]: entry
                                     for entry in row["property-contents"]["property-content"]}
                 for row in payload["values"]}
    guest = by_object["vm-0001"]["summary|guest|fullName"]
    assert set(guest) == {"statKey", "timestamps", "values"}
    assert guest["values"] == ["Ubuntu 22.04.3 LTS"]
    numeric = by_object["vm-0001"]["config|hardware|numVirtualPhysDisk"]
    assert set(numeric) == {"statKey", "timestamps", "data"}
    assert numeric["data"] == [2.0]
    # A null property travels as the empty string; an empty one too.
    assert by_object["vm-0001"]["summary|nics"]["values"] == [""]
    assert by_object["ccr-a"]["summary|haEnabled"]["values"] == [""]
    assert all(entry["timestamps"] == [fx.EPOCH_MS]
               for row in by_object.values() for entry in row.values())


def test_a_denied_property_query_is_403(server):
    with pytest.raises(fx.FixtureError) as info:
        server.handle(
            "POST",
            "/resources/properties/latest/query",
            None,
            {"resourceIds": ["host-0004"], "propertyKeys": ["sys|shortVersion"]},
        )
    assert info.value.status == 403


def test_a_property_that_is_structured_json_round_trips(server):
    payload = server.handle(
        "POST",
        "/resources/properties/latest/query",
        None,
        {"resourceIds": [fx.CYCLE_VOLUME], "propertyKeys": ["volume|replicaGroup"]},
    )
    import json

    row = payload["values"][0]["property-contents"]["property-content"][0]["values"][0]
    assert json.loads(row) == [fx.CYCLE_VOLUME, fx.CYCLE_POOL]


# ---------------------------------------------------------------------------
# The old guessed shapes: extra test cases only, never the default
# ---------------------------------------------------------------------------


def test_the_legacy_server_answers_the_guessed_shapes():
    legacy = fx.make_server("small", uuid_ids=False, legacy=True)
    row = legacy.handle("GET", "/resources/vm-0001")
    assert row["adapterInstanceId"] == "ai-0001"
    assert row["name"] == "web-01"
    assert row["resourceStatusStates"] == [{"dataState": "Data receiving", "inventoryState": "UNKNOWN"}]
    assert row["resourceKey"]["resourceIdentifiers"][0]["name"] == "Unit Number"
    payload = legacy.handle("POST", "/resources/properties/latest/query", None,
                            {"resourceIds": ["vm-0001"], "propertyKeys": ["summary|nics"]})
    entry = payload["values"][0]["property-list"][0]
    assert entry["key"] == "summary|nics" and entry["values"][0]["values"] == [""]
    assert "objectId" in payload["values"][0]
    assert "relationshipType" not in legacy.handle("POST", "/resources/bulk/relationships", None,
                                                   {"relationshipType": "CHILD", "resourceIds": ["ccr-a"]})
    descendant = legacy.handle("POST", "/resources/bulk/relationships", None,
                               {"relationshipType": "DESCENDANT", "resourceIds": ["ccr-a"]})
    # The legacy DESCENDANT rows name the immediate parent, not the root.
    vm_rows = [row for row in descendant["resourcesRelations"]
               if row["resource"]["identifier"] == "vm-0001"]
    assert vm_rows, "vm-0001 is a descendant of ccr-a"
    assert all(row["relatedResources"] != ["ccr-a"] for row in vm_rows)
    assert any(row["relatedResources"] == ["host-0001"] for row in vm_rows)


def test_the_recast_hooks_still_produce_the_old_guessed_stats_shapes():
    from tests.fixtures.oie_http import _legacy_shape

    server = fx.make_server("small", uuid_ids=False)
    keys = _legacy_shape(server.handle("GET", "/resources/vm-0001/statkeys"),
                         "/resources/vm-0001/statkeys", {"statkeys"}, server)
    assert keys["cpu|usage_average"] == [{"key": "cpu|usage_average"}]
    body = {"resourceId": ["vm-0002"], "statKey": ["cpu|usage_average"],
            "begin": fx.EPOCH_MS - 3600000, "end": fx.EPOCH_MS,
            "intervalType": "MINUTES", "intervalQuantifier": 5, "rollUpType": "AVG"}
    stats = _legacy_shape(server.handle("POST", "/resources/stats/query", None, body),
                          "/resources/stats/query", {"stats"}, server)
    stat = stats["values"][0]["stat-list"]["stat"][0]
    # The flat shape counts its quantifier in the unit it names: MINUTES 5.
    assert stat["intervalUnit"] == "MINUTES" and stat["intervalQuantifier"] == 5
    properties = _legacy_shape(server.handle("GET", "/resources/vm-0001/properties"),
                               "/resources/vm-0001/properties", {"getprops"}, server)
    assert isinstance(properties, list) and {"name", "value"} <= set(properties[0])


# ---------------------------------------------------------------------------
# Throttling, retries
# ---------------------------------------------------------------------------


def test_the_third_history_call_is_throttled_once_then_succeeds():
    server = fx.make_server("small", uuid_ids=False)
    body = {
        "resourceId": ["vm-0002"],
        "statKey": ["cpu|usage_average"],
        "begin": fx.EPOCH_MS - 3600000,
        "end": fx.EPOCH_MS,
        "intervalType": "MINUTES",
        "intervalQuantifier": 5,
        "rollUpType": "AVG",
    }
    # The 429 is the third history call, so two go through first.
    assert server.handle("POST", "/resources/stats/query", None, body)["values"]
    assert server.handle("POST", "/resources/stats/query", None, body)["values"]
    with pytest.raises(fx.FixtureError) as info:
        server.handle("POST", "/resources/stats/query", None, body)
    assert info.value.status == 429
    assert info.value.headers["Retry-After"] == "1"
    assert server.history_calls == 3
    for _ in range(2):
        assert server.handle("POST", "/resources/stats/query", None, body)["values"]
    assert server.throttle_served is True


def test_one_call_never_succeeds(server):
    with pytest.raises(fx.FixtureError) as info:
        server.handle(
            "POST",
            "/resources/stats/query",
            None,
            {"resourceId": ["vm-0006"], "statKey": ["cpu|usage_average"], **_RANGE},
        )
    assert info.value.status == 500


# ---------------------------------------------------------------------------
# The two sizes
# ---------------------------------------------------------------------------


def test_small_and_large_start_with_the_same_objects():
    small_ids = _all_ids(fx.make_server("small", uuid_ids=False))
    large_ids = _all_ids(fx.make_server("large", uuid_ids=False))
    # Both estates start with the same 11 objects: the two adapter instances, the three
    # clusters and the first six datastores. After that the counts diverge.
    assert small_ids[:11] == large_ids[:11]
    assert len(small_ids) < len(large_ids)
    assert len(set(small_ids)) == len(small_ids)


def _all_ids(server):
    ids = []
    total = None
    page = 0
    while total is None or len(ids) < total:
        payload = server.handle("GET", "/resources", {"page": page, "pageSize": 1000})
        total = payload["pageInfo"]["totalCount"]
        ids += [row["identifier"] for row in payload["resourceList"]]
        page += 1
    return ids


def test_large_is_a_5000_object_walk(large):
    described = fx.describe_fixture("large")
    assert described["size"] == "large"
    assert described["objects"] >= 5000
    assert described["by_kind"]["STORAGE/StorageVolume"] >= 5000
    per_pool = fx.LARGE_COUNTS["StorageVolume"] // fx.LARGE_COUNTS["StorageArray"]
    bulk = _bulk(large, "DESCENDANT", [fx.CYCLE_POOL])
    assert bulk["pageInfo"]["totalCount"] >= per_pool
    # More rows than one page holds, and the server's cap answers fewer than were asked for.
    assert bulk["pageInfo"]["totalCount"] > fx.PAGE_CAP


def test_describe_fixture_lists_the_awkward_cases():
    described = fx.describe_fixture("small")
    assert described["size"] == "small"
    assert described["objects"] == len(fx.make_server("small", uuid_ids=False).world.objects)
    assert {"vm-0003", "vm-tpl-0001", "host-0003", "vm-0011", fx.CYCLE_VOLUME} <= set(described["quirks"])
    assert all(isinstance(line, str) and line for line in described["quirks"].values())
    assert [row["adapter_kind"] for row in described["adapter_instances"]] == ["VMWARE", "STORAGE"]


def test_no_fixture_string_holds_a_lab_host_name():
    import json

    for size in ("small", "large"):
        server = fx.make_server(size, uuid_ids=False)
        texts = [
            json.dumps(server.handle("GET", path)) for path in ("/auth/sources", "/versions/current", "/adapterkinds")
        ]
        texts += [json.dumps(fx._resource_payload(obj)) for obj in server.world.objects]
        texts += [json.dumps(server.handle("GET", "/resources/vm-0001/properties"))]
        for text in texts:
            assert ".local" not in text
            assert "sentania" not in text
