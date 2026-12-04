# Operations Inventory Explorer: recipe format and call list

Machine-readable companions to this page:

- `docs/oie-csv-schema-guide.md` for the CSV contract.
- `ops_metric_harvest/oie_contract.py` for the CSV columns, the recipe schema name and
  the enums, as code.
- `ops_metric_harvest/oie_calls.json` for the fixture server's call list.

## 1. The recipe (`oie-recipe/1`)

A recipe is JSON. It holds choices and what was seen when they were made. It never holds
a user name, password, token or authentication source. `ops_metric_harvest
.oie_contract.validate_recipe` returns a list of `path: message` strings, empty when the
document is valid. A key not listed below is an error at every level, which is how a
credential key is refused.

| Path | Type | Notes |
|---|---|---|
| `schema` | string | Exactly `oie-recipe/1`. |
| `name` | string | Operator's name for the recipe. |
| `saved_at` | timestamp | RFC 3339 UTC with milliseconds and `Z`. |
| `server.address` | string | Scheme and host, no path. |
| `server.version_seen` | string | From `GET /versions/current` at save time. |
| `server.build_seen` | string | Optional. Omitted when the server supplied none. |
| `selection.picked[]` | array | At least one entry. |
| `selection.picked[].id` | string | Resource ID. |
| `selection.picked[].name_seen` | string | Name as seen at save time. |
| `selection.picked[].adapter_kind` | string | |
| `selection.picked[].kind` | string | Resource kind key. |
| `selection.expand.how_far` | enum | `none`, `one_level`, `all`. |
| `selection.expand.max_depth` | integer | 1 to 10. |
| `selection.expand.direction` | enum | `down`, `up`. |
| `selection.expand.export_kinds[]` | array | Optional. Each entry has `adapter_kind` and `kind`. |
| `selection.expand.left_out_objects[]` | array | Optional. Object IDs the operator left out. |
| `resolved_seen` | object | Optional; present once a scope has been resolved. |
| `resolved_seen.at` | timestamp | |
| `resolved_seen.objects` | integer | |
| `resolved_seen.ids_sha256` | string | Hash of the resolved ID set. |
| `resolved_seen.by_kind` | object | `"<adapter>/<kind>"` to a count. |
| `resolved_seen.failed_relationship_queries` | integer | |
| `fields[]` | array | At least one entry. Each has `adapter_kind`, `kind`, and at least one of `metrics` or `properties`. |
| `fields[].metrics[]` | array | Each entry has `key`, and optional `instances`. |
| `fields[].metrics[].instances` | enum | `all`, or an array of instance names. |
| `fields[].properties[]` | array | Each entry has `key`. |
| `object_overrides[]` | array | Optional. Each entry has `id`, and optional `remove_metrics` and `remove_properties`. |
| `plan.metrics` | boolean | |
| `plan.properties` | boolean | |
| `plan.time` | object | `{"preset": "30d"}` or `{"start": ..., "end": ...}` with RFC 3339 UTC values, never both. The range includes `start` and excludes `end`, so `start` must be before `end`. |
| `plan.samples` | object | `{"mode": "as_collected"}` or `{"mode": "averaged", "interval_seconds": 3600}`. |
| `plan.share_safe` | boolean | |
| `plan.left_out_fields[]` | array | Optional. Keys the operator excluded. |

On open, the app signs in, re-resolves the selection, compares the ID set's hash and the
keys per kind with what was seen, and requires the review again if either changed.
Profiles in schema 1.0 and 2.0 are not read; tag `v0.1.0` remains for them.

Example:

```json
{
  "schema": "oie-recipe/1",
  "name": "quay-clusters",
  "saved_at": "2026-11-30T14:05:40.000Z",
  "server": { "address": "https://ops.example", "version_seen": "9.1.0", "build_seen": "25004417" },
  "selection": {
    "picked": [
      { "id": "c41b0000-0000-4000-8000-000000008d20", "name_seen": "Quay-A", "adapter_kind": "VMWARE", "kind": "ClusterComputeResource" },
      { "id": "c41b0000-0000-4000-8000-000000008d21", "name_seen": "Quay-B", "adapter_kind": "VMWARE", "kind": "ClusterComputeResource" }
    ],
    "expand": {
      "how_far": "all",
      "max_depth": 10,
      "direction": "down",
      "export_kinds": [ { "adapter_kind": "VMWARE", "kind": "VirtualMachine" } ],
      "left_out_objects": []
    },
    "resolved_seen": {
      "at": "2026-11-30T14:02:11.000Z",
      "objects": 412,
      "ids_sha256": "0f2c8e1d4b6a9057e3d1c8b4a2f6095d3e1b7c8a90f26e5d4c3b2a190817f6e5",
      "by_kind": { "VMWARE/VirtualMachine": 380 },
      "failed_relationship_queries": 1
    }
  },
  "fields": [
    {
      "adapter_kind": "VMWARE",
      "kind": "VirtualMachine",
      "metrics": [ { "key": "cpu|usage_average" }, { "key": "guestfilesystem|usage", "instances": "all" } ],
      "properties": [ { "key": "summary|guest|fullName" } ]
    }
  ],
  "object_overrides": [ { "id": "6a2f0000-0000-4000-8000-00000000d3c8", "remove_metrics": [ "cpu|readyPct" ] } ],
  "plan": {
    "metrics": true,
    "properties": true,
    "time": { "preset": "30d" },
    "samples": { "mode": "as_collected" },
    "share_safe": false,
    "left_out_fields": []
  }
}
```

## 2. Fixture server call list

Every Operations API call the app is allowed to make. The fixture server answers these
and nothing else; the client is tested against the same list. All paths are under
`/suite-api/api`. Every call is read-only: authentication plus GETs and POSTs to query
endpoints. Requests carry `Accept: application/json`; the unsupported header is not sent.

`ops_metric_harvest/oie_calls.json` is the machine-readable list, keyed the same way.
`ops_metric_harvest.oie_contract.OPS_CALLS` is the same content as Python data.

Parameter kinds, in both the table and the JSON: `path` is a path segment, `query` a query
string parameter, `body` a member of the JSON request body, `int-ms` an integer count of
milliseconds since the Unix epoch, `rfc3339` an RFC 3339 string in UTC with milliseconds
and `Z`. On the wire a time is `int-ms`; in a recipe, a manifest or a CSV column it is
`rfc3339`. The two are not interchangeable.

| id | Method and path | Parameters | Response shape |
|---|---|---|---|
| `auth_sources` | `GET /auth/sources` | none | `{sources: [{name, sourceType: {key, ...}}]}`. Works without a token. |
| `auth_acquire` | `POST /auth/token/acquire` | body `{username, password, authSource}` | `{token, validity, expiresAt, roles}`. `validity` is the absolute expiry as an `int-ms` epoch, not a duration; `expiresAt` is a display string and is not read. The window is 6 hours from the last successful call. At log in the client takes the window from `validity` minus the current time, or 6 hours when that is not positive; each later call pushes the expiry out by that window. To be confirmed by the lab check. 401 on failure. |
| `version_current` | `GET /versions/current` | none | `{releaseName, major, minor, minorMinor, patch, buildNumber?}` |
| `current_user` | `GET /auth/currentuser` | none | `{username, role-permissions}` |
| `current_permissions` | `GET /auth/currentuser/permissions` | none | `{role, role-permissions}` |
| `auth_release` | `POST /auth/token/release` | none | `{uuid}` of the released token |
| `adapter_kinds` | `GET /adapterkinds` | none | `{adapter-kind: [{key, name}]}` |
| `adapters` | `GET /adapters` | none | `{adapterInstancesInfoDto: [{id, resourceKey: {name, adapterKindKey, resourceKindKey}}]}`. Names the adapter instances. To be confirmed by the lab check. |
| `resource_kinds` | `GET /adapterkinds/{adapterKindKey}/resourcekinds` | path `adapterKindKey` | `{resourceKind: [{key, name}]}` |
| `resource_kind_statkeys` | `GET /adapterkinds/{adapterKindKey}/resourcekinds/{resourceKindKey}/statkeys` | path `adapterKindKey`, `resourceKindKey` | `{resourceTypeAttributes: [{key, name, unit, dataType, instanceType, rollupType, defaultMonitored}]}` |
| `resource_kind_properties` | `GET /adapterkinds/{adapterKindKey}/resourcekinds/{resourceKindKey}/properties` | path `adapterKindKey`, `resourceKindKey` | `{resourceTypeAttributes: [{key, name, dataType, property}]}` |
| `resource` | `GET /resources/{id}` | path `id` | `{identifier, name, resourceKey: {name, adapterKindKey, resourceKindKey, resourceIdentifiers}, resourceStatusStates, adapterInstanceId, creationTime}` |
| `resources_search` | `GET /resources` | query `name` or `regex`, `adapterKind`, `resourceKind`, `adapterInstanceId`, `resourceId`, `page` (default 0), `pageSize` (default 1000) | `{resourceList: [...], pageInfo: {page, pageSize, totalCount}, links}`. `name` takes one value; `regex` is a Java regex and loses to `name` if both are sent. |
| `resources_query` | `POST /resources/query` | query `page`, `pageSize`; body `{resourceId: [...]}` plus the same filters | Same shape as `resources_search`. |
| `relationships` | `GET /resources/{id}/relationships` | path `id`; query `relationshipType` (`PARENT`, `CHILD`, `ALL`), `page`, `pageSize` | `{resourceList: [...], pageInfo: {...}, links}` |
| `bulk_relationships` | `POST /resources/bulk/relationships` | query `page`, `pageSize`; body `{relationshipType, resourceIds: [...], hierarchyDepth?, resourceQuery?}` | `{resourcesRelations: [{resource, relatedResources: [...]}], pageInfo: {...}, links}`. With `CHILD`, `relatedResources` names which requested ID each row relates to. `CHILD` and `PARENT` answer one level and never a row for the requested ID itself. `DESCENDANT` and `ANCESTOR` take `hierarchyDepth` (default 10). 404 when none of the IDs exist. |
| `resource_statkeys` | `GET /resources/{id}/statkeys` | path `id` | `{"<stat-key>": [{"key": "cpu|demand"}]}`. Keys only: no label, unit or instance flag. |
| `stats_latest` | `GET /resources/{id}/stats/latest` | path `id`; query `statKey`, `maxSamples` (default 1), `currentOnly` | `{values: [{timestamp, data}]}` per key; `timestamp` is `int-ms` |
| `stats_latest_query` | `POST /resources/stats/latest/query` | body `{resourceIds: [1 to 1000 IDs], statKeys, maxSamples?, currentOnly?}` | `{values: [{objectId, stat-list: [{key, values: [{timestamp, data}]}]}]}`; `timestamp` is `int-ms` |
| `properties` | `GET /resources/{id}/properties` | path `id` | `[{name, value}]`. No timestamp. |
| `properties_latest_query` | `POST /resources/properties/latest/query` | body `{resourceIds, propertyKeys, instanced}` | `{values: [{objectId, property-list: [{key, values: [{timestamps, values?, data?}]}]}]}`; `timestamps` is an array of `int-ms` |
| `stats_query` | `POST /resources/stats/query` | body `{resourceId: [], statKey: [], begin, end, intervalType, intervalQuantifier, rollUpType}`; `begin` and `end` are `int-ms` | `{values: [{resourceId, stat-list: {stat: [{statKey: {key}, timestamps, data, rollUpType, intervalUnit}]}}]}`; `timestamps` is an array of `int-ms` and `data` is the parallel array of numbers. `rollUpType`: `SUM`, `AVG`, `MIN`, `MAX`, `NONE`, `LATEST`, `COUNT`. `intervalType`: `SECONDS` to `YEARS`. `begin` defaults to 24 hours before `end`. No paging parameters. |

Scope is resolved level by level with `bulk_relationships` and `CHILD`, not with one
`DESCENDANT` call: each level returns edges, so the app has the parent-to-child links,
the depth of every object, which kinds were passed through, and a visited set that makes
a cycle harmless. One `DESCENDANT` call per root is the cross-check, and a difference
between the two is shown rather than resolved silently.

### 2.1 The fixture server

`ops_metric_harvest/oie_fixtures.py` answers the calls above and nothing else, for one
invented estate named Harbor. Two sizes come from the same generator: `small` for unit
tests and `large` at 5,000-plus objects for the scale walk. `make_server(size)` returns
the server; `describe_fixture(size)` lists the object counts, the two adapter instances
and the objects holding an awkward shape.

| Shape | Object |
|---|---|
| Datastore under two clusters | `ds-0001` |
| Duplicate name in one source | `vm-dup-01`, `vm-dup-02`, `vm-dup-03` (`build-agent`) |
| Duplicate name across sources | `vm-ledger-01`, `vm-ledger-02`, `vol-ledger` (`ledger-db-01`) |
| Cycle in the storage source | `vol-0001` lists `sap-0001` as its child, in both sizes |
| 3-hour hole in a 5-minute series | `vm-0003` |
| 5-minute samples for 14 days, hourly before | `vm-0001` |
| Hourly key beside 5-minute keys | `vm-0005`, key `disk\|requests` |
| Key listed with no samples | `vm-0004`, key `disk\|requests` |
| Template with no data | `vm-tpl-0001` |
| Instanced keys with differing counts | `vm-0001` to `vm-0006` |
| Key present on most objects, not all | `cpu\|readyPct`, absent on `vm-0001` to `vm-0006` |
| Children call answers 403 | `host-0003`, on `relationships` with `CHILD` or `ALL` and on `bulk_relationships` with `CHILD` or `DESCENDANT`; `PARENT` answers |
| Property call answers 403 | `host-0004` |
| History call never succeeds | `vm-0006` |
| 429 with a `Retry-After` header on the third history call | once per server |
| Sample on a window edge, one differing value | `vm-0011`, key `cpu\|usage_average`, at `2025-11-30T01:20:00.000Z`: a window that begins exactly on it returns a different value than a window that begins earlier |
| Server-side page cap below what is asked | any paged call, cap 1000 |

`stats_query` also answers `intervalQuantifier` as an integer count of seconds, beside
the `intervalUnit` the request asked for, so the two are not a count and its unit: read
`intervalQuantifier` as seconds alone. The count is the cadence the samples were collected at
(the most common spacing of the timestamps in the window that was returned), whatever interval
was requested: the fixture does not roll samples up. A mixed series reports the cadence of its
window, so a window entirely before the boundary answers 3600 and a window inside the last 14
days answers 300. With `NONE` there is no `intervalQuantifier` and `intervalUnit` is the
unit the samples were collected in. Times on the wire are integer epoch
milliseconds throughout.

`bulk_relationships` answers the optional `resourceQuery` as a kind filter on the rows it
returns, after the walk: the filter narrows what is returned, not what is followed, and
`pageInfo.totalCount` counts the filtered rows.

## 3. Authentication

User name and password with an authentication source only. `GET /auth/sources` lists the
sources, and the log in form offers those that take a user name and password. VCF single
sign-on is unsupported for now, and there is no browser sign-in. The `Authorization`
scheme the fixture server accepts is pinned by the live checklist (item A4); until that
answers, the fixture server accepts the token as the current app sends it.

## 4. Scope resolver interface

`oie_scope.resolve_scope` accepts the normalized resources returned by the client,
`direction="down"` or `"up"`, and `max_depth` from zero to ten. The recipe's `none`
choice maps to zero and `one_level` to one. `export_kinds` is `None` for all kinds,
or an iterable of `(adapter_kind, resource_kind)` pairs; an empty iterable exports
no kinds. `left_out_objects` removes IDs from output. Both filters leave traversal
unchanged, including for selected roots.

Each level uses `OpsClient.bulk_relationship_page` with CHILD or PARENT. Failed
batches are split to identify the failed objects without losing the other queries.
The existing client handles retry limits. Session expiry propagates to the caller.
Cancellation returns `cancelled=True` and `complete=False`. The progress callback
receives the completed level and the number of discovered IDs.

The result contains exported objects by ID, observed parent-to-child edges, shortest
membership depth per root, shared IDs, and relationship failures with object ID,
relationship type and client error. `via_unexported` is true when no path within the
chosen depth remains entirely in the exported set, including paths through explicitly
omitted objects. Each root is cross-checked independently with DESCENDANT or ANCESTOR
at the same depth, before output filters. Counts and differences in both directions
are retained. A failed cross-check has an unknown independent count, never zero.

`ScopeResult.omitted_kinds` tallies the objects traversed but not exported, by
`(adapter_kind, resource_kind, depth)`, where depth is the level at which the walk
first reached them (selected objects are level zero). The scope review screen reads it,
and `write_csv` passes the same tally to the export writer for the README.

`ScopeResult.write_csv` writes the two tables through an `ExportWriter` configured
with `relationships.csv` and `roots.csv`. The caller supplies `objects.csv` and
presents scope failures and count differences before data collection. Writing the
result records its scope status in the export writer; an incomplete scope refuses
COMPLETE, and a cancelled scope requires CANCELLED. This module
has no window dependency; the parallel browse and scope review work consumes this
interface. No API call was added to the frozen list.
