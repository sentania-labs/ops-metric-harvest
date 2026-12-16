"""Headless cluster discovery, selection and scope walking for the CLI.

``clusters`` lists the VMWARE clusters Operations holds, with the vCenter each
belongs to and the identifiers a selector can use. ``scope`` turns cluster
selectors into a scope with the shared resolver, adds the templates a
relationship walk cannot reach, and writes the scope CSVs and the VM crosswalk
into an output folder. It fetches no metrics.

Passwords are read from an environment variable or a prompt at the command
line; nothing here takes or stores one.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
from typing import Callable, Dict, List, Optional, Tuple

from .client import OpsClient, OpsClientError, SessionExpiredError
from .engine import decode_latest_property
from .oie_csv import TableWriter, format_timestamp, guard_text
from .oie_scope import (Membership, RelationshipFailure, ScopeResult, cross_check_lines,
                        failure_line, resolve_scope)
from .version import __version__

VMWARE = "VMWARE"
SAN_ADAPTER = "VirtualAndPhysicalSANAdapter"
CLUSTER_KIND = "ClusterComputeResource"
VM_KIND = "VirtualMachine"
HOST_KIND = "HostSystem"
DATASTORE_KIND = "Datastore"

#: The kinds a sizing export keeps; the walk holds nothing else, wherever it
#: hangs. Everything else stays out of relationships.csv, roots.csv and the
#: provenance object list, and out of the CHILD-vs-DESCENDANT cross-check.
SCOPE_KEEP_KINDS = ((VMWARE, CLUSTER_KIND), (VMWARE, HOST_KIND), (VMWARE, VM_KIND),
                    (VMWARE, DATASTORE_KIND), (VMWARE, "Pod"), (VMWARE, "ResourcePool"),
                    (SAN_ADAPTER, "VirtualSANDCCluster"), (SAN_ADAPTER, "StoragePool"),
                    (SAN_ADAPTER, "Vsan2Disk"))

#: The inventory properties the crosswalk reads for every virtual machine.
POWER_KEY = "summary|runtime|powerState"
TEMPLATE_FLAG_KEY = "summary|config|isTemplate"
PARENT_HOST_KEY = "summary|parentHost"

#: How far one cluster reaches down: hosts, their VMs, datastores and the vSAN
#: cluster object all sit within four levels.
CLUSTER_MAX_DEPTH = 4

_RESOURCE_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", re.ASCII)

CLUSTER_CSV_COLUMNS = ["vcenter_name", "cluster_name", "cluster_mo_id", "cluster_resource_id"]


class ClusterSelectorError(Exception):
    """A selector matched no cluster, or more than one."""


@dataclass(frozen=True)
class ClusterRow:
    """One VMWARE cluster as Operations reports it."""
    resource_id: str
    cluster_name: str
    vcenter_name: str
    vcenter_id: str
    mo_id: str

    @property
    def label(self):
        return f"{self.vcenter_name}/{self.cluster_name}"


def _identifier(row: dict, name: str) -> str:
    """One resource identifier value, or the empty string.

    Both identifier envelopes are accepted: the flat ``name`` and ``value``
    pair, and the reference script's ``identifierType.name`` with ``value``.
    """
    for entry in (row.get("resourceKey") or {}).get("resourceIdentifiers", []) or []:
        label = entry.get("name")
        if label is None:
            label = (entry.get("identifierType") or {}).get("name")
        if label == name:
            return str(entry.get("value", ""))
    return ""


def vmware_instances(client: OpsClient) -> set:
    """The adapter instance IDs whose adapter kind is VMWARE."""
    return {instance for instance, kind in client.list_adapter_instance_kinds().items()
            if kind == VMWARE}


def vmware_state(row: dict, vmware: set) -> Optional[dict]:
    """The ``resourceStatusStates`` entry of the VMWARE adapter reporting a row.

    A row carries no top-level adapter instance: ``resourceStatusStates`` holds
    one entry per reporting adapter, and the VMWARE one is the entry whose
    ``adapterInstanceId`` belongs to a VMWARE adapter. The other entries - a
    SAN adapter reporting on a vSAN datastore, say - are ignored. On an object
    deleted in vCenter this is the only entry left: it reads ``resourceState``
    ``NOT_EXISTING`` with the ``resourceStatus`` and ``statusMessage`` keys
    ABSENT.
    """
    for state in (row.get("resourceStatusStates") or []):
        instance = state.get("adapterInstanceId")
        if instance and instance in vmware:
            return state
    return None


def vcenter_reporter(row: dict, vmware: set) -> str:
    """The adapter instance that reports on a row, per the vCenter rule.

    The VMWARE entry's instance; the empty string when no VMWARE adapter
    reports on the row.
    """
    state = vmware_state(row, vmware)
    return state.get("adapterInstanceId", "") if state else ""


def search_rows(client: OpsClient, params: dict, page_size: int = 1000) -> List[dict]:
    """Every page of ``GET /resources`` for one filter, keeping full payloads."""
    rows, page = [], 0
    while True:
        query = dict(params, page=page, pageSize=page_size, _no_links="true")
        data = client._request("GET", "/resources", params=query)
        batch = data.get("resourceList", []) or []
        rows.extend(batch)
        total = (data.get("pageInfo") or {}).get("totalCount")
        if not batch or (isinstance(total, int) and len(rows) >= total):
            return rows
        page += 1


def cluster_inventory(client: OpsClient) -> Tuple[List[ClusterRow], Dict[str, dict]]:
    """The clusters, and each one's full resource payload by resource ID."""
    adapters = client.list_adapter_instances()
    vmware = vmware_instances(client)
    payloads = {row["identifier"]: row
                for row in search_rows(client, {"adapterKind": VMWARE, "resourceKind": CLUSTER_KIND})}
    clusters = [
        ClusterRow(resource_id=row["identifier"],
                   cluster_name=(row.get("resourceKey") or {}).get("name") or row["identifier"],
                   vcenter_name=adapters.get(vcenter_reporter(row, vmware), ""),
                   vcenter_id=_identifier(row, "VMEntityVCID"),
                   mo_id=_identifier(row, "VMEntityObjectID"))
        for row in payloads.values()
    ]
    clusters.sort(key=lambda c: (c.vcenter_name.lower(), c.cluster_name.lower()))
    return clusters, payloads


def list_clusters(client: OpsClient) -> List[ClusterRow]:
    """Every VMWARE cluster, each with its vCenter name and identifiers."""
    return cluster_inventory(client)[0]


def clusters_csv_rows(clusters: List[ClusterRow]) -> List[dict]:
    """The listing CSV rows: what a selector can name a cluster by.

    Text cells go through the shared CSV writer's formula guard, so a
    cluster name a spreadsheet would evaluate is written inert.
    """
    return [{"vcenter_name": guard_text(c.vcenter_name),
             "cluster_name": guard_text(c.cluster_name),
             "cluster_mo_id": guard_text(c.mo_id),
             "cluster_resource_id": guard_text(c.resource_id)} for c in clusters]


def write_clusters_csv(path: str, clusters: List[ClusterRow]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CLUSTER_CSV_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(clusters_csv_rows(clusters))


def _candidates(clusters: List[ClusterRow]) -> str:
    return "; ".join(f"{c.label} ({c.mo_id or 'no object ID'})" for c in clusters)


def match_selector(clusters: List[ClusterRow], selector: str) -> List[ClusterRow]:
    """The clusters one selector names: a resource ID, ``vcenter/cluster``,
    ``vcenter/object-id``, or a bare cluster name across all vCenters."""
    selector = selector.strip()
    if _RESOURCE_ID_RE.fullmatch(selector):
        return [c for c in clusters if c.resource_id.lower() == selector.lower()]
    if "/" in selector:
        vcenter, _, target = selector.partition("/")
        return [c for c in clusters
                if c.vcenter_name.lower() == vcenter.lower()
                and (c.cluster_name.lower() == target.lower() or (c.mo_id and c.mo_id == target))]
    return [c for c in clusters if c.cluster_name.lower() == selector.lower()]


def resolve_from(clusters: List[ClusterRow], selectors: List[str]) -> List[ClusterRow]:
    """Turn selectors into distinct clusters from an inventory already in hand.

    A selector that matches nothing, or a bare name that matches clusters under
    two vCenters, is an error naming every candidate.
    """
    resolved, seen = [], set()
    for selector in selectors:
        matches = match_selector(clusters, selector)
        if not matches:
            raise ClusterSelectorError(
                f"No cluster matches {selector!r}. Candidates: {_candidates(clusters) or '(none)'}")
        if len(matches) > 1:
            raise ClusterSelectorError(
                f"{selector!r} matches {len(matches)} clusters. Use vcenter/cluster or the "
                f"Operations resource ID. Candidates: {_candidates(matches)}")
        if matches[0].resource_id not in seen:
            seen.add(matches[0].resource_id)
            resolved.append(matches[0])
    return resolved


def resolve_clusters(client: OpsClient, selectors: List[str]) -> List[ClusterRow]:
    """``resolve_from`` against a fresh inventory from the server."""
    return resolve_from(list_clusters(client), selectors)


def choose_clusters(clusters: List[ClusterRow], input_fn: Callable[[str], str] = input,
                    print_fn: Callable[[str], None] = print) -> List[ClusterRow]:
    """The interactive pick: a numbered list, then numbers until the operator is done."""
    if not clusters:
        return []
    for index, cluster in enumerate(clusters, 1):
        print_fn(f"{index}. {cluster.label} ({cluster.mo_id or 'no object ID'})")
    chosen: List[ClusterRow] = []
    while True:
        answer = input_fn("Cluster numbers (comma separated), or blank to run: ").strip()
        if not answer:
            break
        try:
            numbers = [int(part) for part in re.split(r"[,\s]+", answer)]
        except ValueError:
            print_fn("Enter numbers from the list.")
            continue
        if any(not 1 <= number <= len(clusters) for number in numbers):
            print_fn(f"Numbers must be from 1 to {len(clusters)}.")
            continue
        for number in numbers:
            cluster = clusters[number - 1]
            if all(cluster.resource_id != pick.resource_id for pick in chosen):
                chosen.append(cluster)
        break
    return chosen


def properties_latest(client: OpsClient, resource_ids: List[str], keys,
                      batch_size: int = 100) -> Dict[str, dict]:
    """Latest values of ``keys`` for each ID, as ``id -> {key: value}``.

    Both response shapes are accepted: the API's ``objectId`` with
    ``property-list`` entries of ``key`` and ``values``, and the reference
    script's ``resourceId`` with ``property-contents.property-content`` entries
    of ``statKey``, parallel ``timestamps`` and ``values`` strings or ``data``
    floats. IDs the response does not mention, and keys it omits, are simply
    absent.
    """
    values: Dict[str, dict] = {}
    keys = list(keys)
    for start in range(0, len(resource_ids), batch_size):
        chunk = resource_ids[start:start + batch_size]
        data = client._request("POST", "/resources/properties/latest/query",
                               body={"resourceIds": chunk, "propertyKeys": keys})
        for row in data.get("values", []) or []:
            resource_id = row.get("objectId", row.get("resourceId"))
            if resource_id is None:
                continue
            found = values.setdefault(resource_id, {})
            entries = [(prop.get("key"), prop) for prop in row.get("property-list", []) or []]
            entries += [(prop.get("statKey"), prop)
                        for prop in ((row.get("property-contents") or {})
                                     .get("property-content", []) or [])]
            for key, prop in entries:
                if key is None:
                    continue
                found[key] = decode_latest_property(prop)[0]
    return values


def expand_cluster(client: OpsClient, cluster: ClusterRow, raw_root: Optional[dict] = None,
                   *, max_depth: int = CLUSTER_MAX_DEPTH,
                   should_stop: Optional[Callable[[], bool]] = None) -> ScopeResult:
    """The relationship walk below one cluster, through the shared resolver.

    Datastores are end points: they join the scope, but nothing under a datastore
    is ever walked, so a datastore shared with another cluster brings in no VM
    that does not belong to this one. Only the kinds a sizing export keeps enter
    the result; the cross-check compares those kinds too.
    """
    root = {"resourceId": cluster.resource_id, "name": cluster.cluster_name,
            "adapterKind": VMWARE, "resourceKind": CLUSTER_KIND}
    return resolve_scope(client, [root], direction="down", max_depth=max_depth,
                         end_kinds={(VMWARE, DATASTORE_KIND)},
                         export_kinds=SCOPE_KEEP_KINDS, crosscheck_kinds=SCOPE_KEEP_KINDS,
                         should_stop=should_stop,
                         root_payloads={cluster.resource_id: raw_root} if raw_root else None)


def find_templates(client: OpsClient, scope: ScopeResult, cluster: ClusterRow,
                   vm_rows: Dict[str, dict], adapters: Dict[str, str],
                   exclude=(), vmware=()) -> Dict[str, dict]:
    """The templates Operations relates to no host, by the parent-host property.

    Only templates of the cluster's vCenter count - matched on the vCenter's
    identity, never on a display name two adapters can share - and only when
    the host the property names is a host already in the scope; a property
    naming a host outside the estate never enters it. IDs in ``exclude`` -
    templates another selected cluster holds through an observed relationship -
    are left to their observed host. Host names come back in whatever case the
    vCenter keeps, so the match ignores case and the record holds the estate's
    own spelling. Returns ``id -> {row, parent_host}``.
    """
    hosts = {obj["name"].lower(): obj["name"] for obj in scope.objects.values()
             if obj["resourceKind"] == HOST_KIND}
    excluded = set(exclude)
    candidates = [resource_id for resource_id, row in vm_rows.items()
                  if resource_id not in scope.objects
                  and resource_id not in excluded
                  and (cluster.vcenter_id
                       == _identifier(row, "VMEntityVCID")
                       or (not cluster.vcenter_id
                           and vcenter_reporter(row, vmware)
                           and adapters.get(vcenter_reporter(row, vmware), "")
                           == cluster.vcenter_name))]
    found: Dict[str, dict] = {}
    if not candidates:
        return found
    props = properties_latest(client, candidates, (TEMPLATE_FLAG_KEY, PARENT_HOST_KEY))
    for resource_id in candidates:
        entry = props.get(resource_id) or {}
        if str(entry.get(TEMPLATE_FLAG_KEY, "")).lower() != "true":
            continue
        parent = entry.get(PARENT_HOST_KEY)
        canonical = hosts.get(str(parent).lower()) if parent is not None else None
        if canonical is not None:
            found[resource_id] = {"row": vm_rows[resource_id], "parent_host": canonical}
    return found


def merge_templates(scope: ScopeResult, cluster: ClusterRow, templates: Dict[str, dict]) -> List[dict]:
    """Add discovered templates to a scope result as VMs under the cluster.

    The host a template's property names is an inference, not an observed
    relationship: nothing about it is written to the scope's relationships.
    Returns the inferred links as ``[{resource_id, host}]`` for the record.
    """
    inferred: List[dict] = []
    for resource_id, entry in sorted(templates.items()):
        row = entry["row"]
        scope.objects[resource_id] = {
            "resourceId": resource_id,
            "name": (row.get("resourceKey") or {}).get("name") or resource_id,
            "adapterKind": VMWARE, "resourceKind": VM_KIND}
        scope.raw.setdefault(resource_id, row)
        scope.memberships.append(Membership(cluster.resource_id, resource_id, 2, False))
        inferred.append({"resource_id": resource_id, "host": str(entry["parent_host"])})
        scope.traversed_count += 1
    return inferred


def walk_template_datastores(client: OpsClient, cluster: ClusterRow, scope: ScopeResult,
                             templates: Dict[str, dict]) -> None:
    """Fetch the datastore links the fallback templates never got walked.

    A template found by the parent-host property entered the scope without its
    relationships. Its children - datastores, and nothing else - are queried
    once per template here, as observed edges; a datastore is still an end
    point, so nothing under it is followed. A failed query marks the scope
    incomplete, exactly like any other failed relationship query.
    """
    for resource_id in sorted(templates):
        try:
            rows, page = [], 0
            while True:
                data = client.bulk_relationship_page([resource_id], "CHILD",
                                                     page=page, page_size=100)
                rows.extend(data["relations"])
                if not data["has_next"]:
                    break
                page += 1
        except OpsClientError as exc:
            scope.failures.append(RelationshipFailure(resource_id, "CHILD", failure_line(exc)))
            continue
        observed_at = format_timestamp(datetime.now(timezone.utc))
        for row in rows:
            resource = row.get("resource") or {}
            key = resource.get("resourceKey") or {}
            if key.get("resourceKindKey") != DATASTORE_KIND:
                continue
            datastore_id = resource.get("identifier")
            if not datastore_id:
                continue
            scope.relationships.setdefault((resource_id, datastore_id), observed_at)
            if datastore_id not in scope.objects:
                scope.objects[datastore_id] = {
                    "resourceId": datastore_id,
                    "name": key.get("name") or datastore_id,
                    "adapterKind": key.get("adapterKindKey", VMWARE),
                    "resourceKind": DATASTORE_KIND}
                scope.raw.setdefault(datastore_id, resource)
                scope.memberships.append(
                    Membership(cluster.resource_id, datastore_id, 3, False))
                scope.traversed_count += 1


def crosswalk_rows(client: OpsClient, scope: ScopeResult, cluster: ClusterRow,
                   vm_rows: Dict[str, dict], templates: Dict[str, dict]) -> List[dict]:
    """One row per virtual machine in the scope, in resource ID order.

    Host and datastore names come from the observed relationships; a template
    takes its host from the parent-host property instead.
    """
    vm_ids = sorted(resource_id for resource_id, obj in scope.objects.items()
                    if obj["resourceKind"] == VM_KIND)
    props = properties_latest(client, vm_ids, (POWER_KEY, TEMPLATE_FLAG_KEY, PARENT_HOST_KEY)) if vm_ids else {}
    parents: Dict[str, List[str]] = {}
    children: Dict[str, List[str]] = {}
    for parent, child in scope.relationships:
        children.setdefault(child, []).append(parent)
        parents.setdefault(parent, []).append(child)
    rows = []
    for resource_id in vm_ids:
        connected = parents.get(resource_id, []) + children.get(resource_id, [])
        host_names = sorted({scope.objects[item]["name"] for item in connected
                             if scope.objects.get(item, {}).get("resourceKind") == HOST_KIND})
        datastore_names = sorted({scope.objects[item]["name"] for item in connected
                                  if scope.objects.get(item, {}).get("resourceKind") == DATASTORE_KIND})
        entry = props.get(resource_id) or {}
        if not host_names and resource_id in templates:
            # The estate's own host name, matched case-insensitively against
            # the parent-host property when the template was found.
            host_names = [templates[resource_id]["parent_host"]]
        rows.append({
            "vcenter_name": cluster.vcenter_name,
            "cluster_name": cluster.cluster_name,
            "host_name": ";".join(host_names),
            "vm_name": scope.objects[resource_id]["name"],
            "vm_resource_id": resource_id,
            "vm_object_id": _identifier(vm_rows.get(resource_id) or {}, "VMEntityObjectID"),
            "power_state": "" if entry.get(POWER_KEY) is None else str(entry[POWER_KEY]),
            "is_template": int(str(entry.get(TEMPLATE_FLAG_KEY, "")).lower() == "true"),
            "datastores": json.dumps(datastore_names),
        })
    return rows


class ScopeTables:
    """Plain CSV files for one scope, matching the ``ScopeResult.write_csv`` writer.

    The headless scope keeps relationships.csv and roots.csv beside the crosswalk
    in the output folder; the scope status and details go to the provenance
    record.
    """

    def __init__(self, directory: str):
        os.makedirs(directory, exist_ok=True)
        self.relationships = TableWriter("relationships.csv", os.path.join(directory, "relationships.csv"))
        self.roots = TableWriter("roots.csv", os.path.join(directory, "roots.csv"))
        self.scope_status = "COMPLETE"
        self.scope_details: List[str] = []
        self.omitted: List[str] = []
        self._seen_relationships = set()
        self._seen_roots = set()

    def scope(self, status: str, details, omitted_kinds=()):
        self.scope_status = status
        self.scope_details = list(details)
        self.omitted = list(omitted_kinds)

    def relationship(self, **row):
        # Overlapping scopes (two selected clusters, one shared object) never
        # produce the same edge or membership twice.
        key = (row.get("parent_id"), row.get("child_id"))
        if key in self._seen_relationships:
            return
        self._seen_relationships.add(key)
        self.relationships.write(**row)

    def root(self, **row):
        key = (row.get("root_id"), row.get("object_id"))
        if key in self._seen_roots:
            return
        self._seen_roots.add(key)
        self.roots.write(**row)

    def close(self) -> Dict[str, int]:
        counts = {}
        for name, table in (("relationships.csv", self.relationships), ("roots.csv", self.roots)):
            table.close()
            counts[name] = table.rows
        return counts


def walk_scope(client: OpsClient, clusters: List[ClusterRow],
               cluster_payloads: Dict[str, dict], directory: str, *,
               max_depth: int = CLUSTER_MAX_DEPTH,
               should_stop: Optional[Callable[[], bool]] = None,
               tables_directory: Optional[str] = None,
               crosswalk_name: str = "vm-crosswalk.csv") -> dict:
    """Walk every selected cluster, write the scope files and the crosswalk.

    Two phases keep the output independent of the order the clusters were
    selected in: every cluster is walked first, and only then are templates
    searched for by property - and only those no observed walk already holds.
    An observed host therefore always beats an inferred one, whatever the
    selection order. Datastores end the walk; nothing here fetches metrics.

    ``tables_directory`` places relationships.csv and roots.csv somewhere
    other than the crosswalk's folder (a run keeps them in its own run
    folder); the crosswalk and provenance always stay in ``directory``.
    """
    adapters = client.list_adapter_instances()
    vmware = vmware_instances(client)
    vm_rows = {row["identifier"]: row for row in
               search_rows(client, {"adapterKind": VMWARE, "resourceKind": VM_KIND})}
    scopes: Dict[str, ScopeResult] = {}
    for cluster in clusters:
        try:
            scopes[cluster.resource_id] = expand_cluster(
                client, cluster, cluster_payloads.get(cluster.resource_id),
                max_depth=max_depth, should_stop=should_stop)
        except SessionExpiredError as exc:
            # A rejected token on a cluster's queries is handled like any
            # failed cluster query: the cluster is named, the record says
            # PARTIAL, and the walk continues with the next cluster.
            failed = ScopeResult()
            failed.failures.append(
                RelationshipFailure(cluster.resource_id, "CHILD", failure_line(exc)))
            scopes[cluster.resource_id] = failed
    # A VM deleted in vCenter stays in Operations for a while: its VMWARE
    # status entry reads NOT_EXISTING and the properties query answers no row
    # for it. Such an object leaves every file of the run, counted per cluster
    # in the provenance record; a NO_DATA_RECEIVING entry is a live object and
    # stays. Only the VMWARE entry decides - other adapters may still read it.
    not_existing: Dict[str, int] = {}
    for cluster in clusters:
        scope = scopes[cluster.resource_id]
        dropped = 0
        for object_id in sorted(scope.objects):
            state = vmware_state(scope.raw.get(object_id) or {}, vmware)
            if state is None or state.get("resourceState") != "NOT_EXISTING":
                continue
            del scope.objects[object_id]
            scope.memberships = [m for m in scope.memberships if m.object_id != object_id]
            for edge in [e for e in scope.relationships if object_id in e]:
                del scope.relationships[edge]
            scope.traversed_count -= 1
            dropped += 1
        if dropped:
            not_existing[cluster.label] = dropped
    observed_vms = {resource_id for scope in scopes.values()
                    for resource_id, obj in scope.objects.items()
                    if obj["resourceKind"] == VM_KIND}
    # A canonical order: the files depend only on the selection set.
    ordered = sorted(clusters, key=lambda c: (c.vcenter_name.lower(), c.cluster_name.lower(),
                                              c.resource_id))
    # Every host any selected scope observed for a VM, wherever it was seen:
    # a row attributed to the first cluster still carries the observed host.
    observed_hosts: Dict[str, set] = {}
    for scope in scopes.values():
        kinds = {resource_id: obj["resourceKind"] for resource_id, obj in scope.objects.items()}
        for first, second in scope.relationships:
            for vm, host in ((first, second), (second, first)):
                if kinds.get(vm) == VM_KIND and kinds.get(host) == HOST_KIND:
                    observed_hosts.setdefault(vm, set()).add(scope.objects[host]["name"])
    tables = ScopeTables(tables_directory or directory)
    crosswalk: List[dict] = []
    seen_vms: set = set()
    inferred_hosts: List[dict] = []
    seen_inferences: set = set()
    for cluster in ordered:
        scope = scopes[cluster.resource_id]
        try:
            templates = find_templates(client, scope, cluster, vm_rows, adapters,
                                       exclude=observed_vms, vmware=vmware)
        except OpsClientError as exc:
            # A failed template query marks the cluster incomplete, like any
            # failed relationship query; the walk still writes what it saw.
            scope.failures.append(RelationshipFailure(cluster.resource_id,
                                                      "TEMPLATE_PROPERTIES", failure_line(exc)))
            templates = {}
        # A template two clusters both infer is recorded once, not per scope.
        for entry in merge_templates(scope, cluster, templates):
            key = (entry['resource_id'], entry['host'])
            if key in seen_inferences:
                continue
            seen_inferences.add(key)
            inferred_hosts.append(entry)
        walk_template_datastores(client, cluster, scope, templates)
        # One row per virtual machine: an object belongs to the first cluster
        # in canonical order that holds it, never to two.
        try:
            rows = crosswalk_rows(client, scope, cluster, vm_rows, templates)
        except OpsClientError as exc:
            scope.failures.append(RelationshipFailure(cluster.resource_id,
                                                      "VM_PROPERTIES", failure_line(exc)))
            rows = []
        for row in rows:
            if row["vm_resource_id"] in seen_vms:
                continue
            seen_vms.add(row["vm_resource_id"])
            hosts = observed_hosts.get(row["vm_resource_id"])
            if hosts:
                row["host_name"] = ";".join(sorted(hosts))
            crosswalk.append(row)
    for cluster in ordered:
        scopes[cluster.resource_id].write_csv(tables)
    counts = tables.close()
    crosswalk_path = write_crosswalk(directory, crosswalk, path_name=crosswalk_name)
    status = "CANCELLED" if any(s.cancelled for s in scopes.values()) else (
        "COMPLETE" if all(s.complete for s in scopes.values()) else "PARTIAL")
    details = [f"Relationship query failed: {f.object_id} ({f.relationship}, {f.detail})"
               for s in scopes.values() for f in s.failures]
    details += [line for s in scopes.values() for line in cross_check_lines(s.cross_checks)]
    failed_clusters = [cluster.label for cluster in ordered
                       if not scopes[cluster.resource_id].complete]
    # What a batch fetch needs to plan from: one entry per kept object, whatever
    # scope saw it first. The details also feed objects.csv: the source, the
    # identifiers and the data status come from the payloads the walk already
    # holds (ScopeResult.raw) - no new request - and a selected cluster is the
    # walk's chosen root, "picked"; everything else is "found_under".
    kept: Dict[str, dict] = {}
    for scope in scopes.values():
        for resource_id, obj in scope.objects.items():
            kept[resource_id] = obj
    raw_by_id: Dict[str, dict] = {}
    for scope in scopes.values():
        for resource_id, payload in scope.raw.items():
            raw_by_id.setdefault(resource_id, payload)
    picked = {cluster.resource_id for cluster in clusters}
    object_details = []
    for resource_id, obj in sorted(kept.items()):
        payload = raw_by_id.get(resource_id) or {}
        source_id = vcenter_reporter(payload, vmware)
        states = payload.get("resourceStatusStates") or []
        object_details.append({
            "id": resource_id, "name": obj["name"],
            "adapter_kind": obj["adapterKind"], "kind": obj["resourceKind"],
            "kind_name": "",
            "source_id": source_id,
            "source_name": adapters.get(source_id, "") if source_id else "",
            "selected_as": "picked" if resource_id in picked else "found_under",
            "identifiers": (payload.get("resourceKey") or {}).get("resourceIdentifiers") or [],
            "data_status": ", ".join(state.get("resourceStatus") or state.get("dataState", "")
                                     for state in states),
        })
    # Every omitted kind, aggregated across the scopes: the same line the
    # desktop export writes, so the read-me can list them.
    tally: Dict[tuple, int] = {}
    for scope in scopes.values():
        for o in scope.omitted_kinds:
            key = (o.adapter_kind, o.resource_kind, o.depth)
            tally[key] = tally.get(key, 0) + o.count
    omitted_kinds = [f"{adapter}/{kind} at depth {depth}: {count}"
                     for (adapter, kind, depth), count in sorted(tally.items())]
    return {"scope_status": status, "scope_details": details,
            "failed_clusters": failed_clusters, "scope_files": counts,
            "crosswalk": crosswalk_path, "inferred_hosts": inferred_hosts,
            "not_existing": not_existing,
            "omitted_kinds": omitted_kinds,
            "objects": sorted({resource_id for scope in scopes.values()
                               for resource_id in scope.objects}),
            "object_details": object_details,
            "crosswalk_rows": len(crosswalk)}


def write_crosswalk(directory: str, rows: List[dict], path_name: str = "vm-crosswalk.csv") -> str:
    """Write the vm-crosswalk table; returns its path. ``path_name`` lets a
    run name the file for itself (``STEM.vm-crosswalk.csv``) beside the
    scope command's plain ``vm-crosswalk.csv``."""
    path = os.path.join(directory, path_name)
    writer = TableWriter("vm-crosswalk.csv", path)
    for row in rows:
        writer.write(**row)
    writer.close()
    return path


def write_provenance(directory: str, provenance: dict,
                     file_name: str = "provenance.json") -> str:
    """Write the scope's provenance record; returns its path. ``file_name``
    lets a run name the record for itself (``STEM.provenance.json``)."""
    path = os.path.join(directory, file_name)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(provenance, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path


def scope_provenance(client: OpsClient, clusters: List[ClusterRow], selectors: List[str],
                     prepared: dict) -> dict:
    """Tool and server versions, selectors and scope status; nothing secret.

    The object list names every ID the walked scopes hold, so every ID the
    scope files name resolves to an object here or in the crosswalk itself.
    """
    return {
        "tool_version": __version__,
        "server": client.server,
        "operations": client.server_version(),
        "selectors": list(selectors),
        "clusters": sorted(({"resource_id": c.resource_id, "vcenter": c.vcenter_name,
                             "cluster": c.cluster_name, "mo_id": c.mo_id} for c in clusters),
                           key=lambda entry: entry["resource_id"]),
        "scope_status": prepared["scope_status"],
        "scope_details": prepared["scope_details"],
        "failed_clusters": prepared["failed_clusters"],
        "not_existing": prepared["not_existing"],
        "inferred_hosts": prepared["inferred_hosts"],
        "objects": prepared["objects"],
    }


__all__ = ["CLUSTER_CSV_COLUMNS", "CLUSTER_MAX_DEPTH", "PARENT_HOST_KEY", "POWER_KEY",
           "SCOPE_KEEP_KINDS", "TEMPLATE_FLAG_KEY", "ClusterRow", "ClusterSelectorError",
           "ScopeTables",
           "choose_clusters", "cluster_inventory", "clusters_csv_rows", "crosswalk_rows",
           "expand_cluster", "find_templates", "list_clusters", "match_selector",
           "merge_templates", "properties_latest", "resolve_clusters", "resolve_from",
           "search_rows", "scope_provenance", "vcenter_reporter", "vmware_instances",
           "vmware_state", "walk_scope", "walk_template_datastores", "write_clusters_csv", "write_crosswalk",
           "write_provenance"]
