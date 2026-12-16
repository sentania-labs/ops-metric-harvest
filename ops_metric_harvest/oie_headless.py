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
import re
from typing import Callable, Dict, List, Tuple

from .client import OpsClient

VMWARE = "VMWARE"
CLUSTER_KIND = "ClusterComputeResource"
VM_KIND = "VirtualMachine"
HOST_KIND = "HostSystem"
DATASTORE_KIND = "Datastore"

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
    payloads = {row["identifier"]: row
                for row in search_rows(client, {"adapterKind": VMWARE, "resourceKind": CLUSTER_KIND})}
    clusters = [
        ClusterRow(resource_id=row["identifier"],
                   cluster_name=(row.get("resourceKey") or {}).get("name") or row["identifier"],
                   vcenter_name=adapters.get(row.get("adapterInstanceId"), row.get("adapterInstanceId") or ""),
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
    """The listing CSV rows: what a selector can name a cluster by."""
    return [{"vcenter_name": c.vcenter_name, "cluster_name": c.cluster_name,
             "cluster_mo_id": c.mo_id, "cluster_resource_id": c.resource_id} for c in clusters]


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
