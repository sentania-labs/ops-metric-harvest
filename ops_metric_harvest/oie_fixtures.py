"""Fixture server for the Operations Inventory Explorer: an invented estate.

Serves the calls in ``ops_metric_harvest/oie_calls.json`` and nothing else, with the
documented response shapes. Two sizes: ``small`` for unit tests, ``large`` for the scale
walk. Both come from the same generator, so the small estate is a prefix of the large one.

The estate is named Harbor. All names, addresses, users, versions and values are invented.
Times on the wire are integer epoch milliseconds; ``EPOCH_MS`` is the observation time the
fixture series are anchored to.

No step, wait or timer is needed: every call is answered from the generated tables.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from ops_metric_harvest.oie_contract import OPS_CALLS

#: Every call path sits under this prefix.
BASE_PATH = "/suite-api/api"

#: 2026-11-30T14:00:00.000Z, the observation time the fixture series end at.
EPOCH_MS = 1764508800000
#: The collected cadence: 5 minutes, 8,640 samples over 30 days.
INTERVAL_MS = 300000
SAMPLES_5M = 8640
#: An hourly key over the same 30 days.
SAMPLES_1H = 720
#: Last 14 days at 5 minutes, before that hourly.
DAY_SAMPLES = 288
#: The 3-hour hole in the sparse object.
HOLE_MS = 10800000

#: The server-side page cap: a larger request is answered with fewer rows, silently.
PAGE_CAP = 1000

#: The ordinal of the history call answered 429 with ``Retry-After``; the next one succeeds.
THROTTLED_CALL_INDEX = 3

#: The token the fixture server issues. Held in memory only.
FIXTURE_TOKEN = "oie-fixture-token-1"
TOKEN_VALIDITY_MS = 21600000
TOKEN_EXPIRES_AT = EPOCH_MS + TOKEN_VALIDITY_MS

#: Small is a prefix of large: the same objects in the same order with the same keys.
SMALL_COUNTS: Dict[str, int] = {
    "ClusterComputeResource": 3,
    "HostSystem": 4,
    "VirtualMachine": 12,
    "Datastore": 6,
    "ResPool": 5,
    "StorageArray": 2,
    "StoragePool": 2,
    "StorageVolume": 4,
    "StorageSnapshot": 2,
}

LARGE_COUNTS: Dict[str, int] = {
    "ClusterComputeResource": 3,
    "HostSystem": 24,
    "VirtualMachine": 4900,
    "Datastore": 90,
    "ResPool": 40,
    "StorageArray": 2,
    "StoragePool": 2,
    "StorageVolume": 5000,
    "StorageSnapshot": 30,
}

#: The pool holding the 2,500-volume branch, and the volume whose child list repeats the pool.
CYCLE_POOL = "sap-0002"
CYCLE_VOLUME = "vol-0003"
#: The branch with 2,500 volumes, to exercise paging.
BULK_VOLUME_COUNT = 2500
#: The last volume of the first pool, whose samples fall exactly on a 12-hour window edge.
EDGE_SAMPLE = EPOCH_MS - 43200000

#: Objects with a named quirk, listed by ``describe_fixture``.
QUIRKS: Dict[str, str] = {
    "ds-0001": "Datastore under both Quay-A and Quay-B: a shared descendant of two roots",
    "vm-dup-01": "Duplicate name build-agent, first of three under Quay-A",
    "vm-ledger-01": "Duplicate name ledger-db-01, first of two in the vCenter source",
    "vol-ledger": "Duplicate name ledger-db-01 in the storage source",
    "vm-0003": "3-hour hole in the middle of the range, 5-minute keys",
    "vm-0001": "5-minute samples for the last 14 days, hourly before that",
    "vm-0004": "disk|requests listed, no samples in any range",
    "vm-0005": "hourly disk|requests beside 5-minute keys",
    "vm-0006": "history call never succeeds",
    "vol-0003": "child list repeats the pool sap-0002: a cycle",
    "vm-0011": "one sample at the 12-hour window edge differs between passes",
    "host-0003": "children call answers 403",
    "host-0004": "property call answers 403",
    "vm-tpl-0001": "template with no data at all",
}

_KINDEX: Dict[str, Tuple[str, str]] = {
    "ClusterComputeResource": ("Compute resource", "VMWARE"),
    "HostSystem": ("Host System", "VMWARE"),
    "VirtualMachine": ("Virtual Machine", "VMWARE"),
    "Datastore": ("Datastore", "VMWARE"),
    "ResPool": ("Resource Pool", "VMWARE"),
    "StorageArray": ("Storage Array", "STORAGE"),
    "StoragePool": ("Storage Pool", "STORAGE"),
    "StorageVolume": ("Storage Volume", "STORAGE"),
    "StorageSnapshot": ("Storage Snapshot", "STORAGE"),
}


class FixtureError(Exception):
    """A non-200 answer: an HTTP status with the reason the server gives."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(f"HTTP {status}: {reason}")
        self.status = status
        self.reason = reason


# ---------------------------------------------------------------------------
# Catalogues, as the documented calls return them
# ---------------------------------------------------------------------------

_STATKEYS: Dict[str, List[Dict[str, Any]]] = {
    "VMWARE/VirtualMachine": [
        {
            "key": "cpu|usage_average",
            "name": "CPU Usage (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": True,
        },
        {
            "key": "cpu|corecount_provisioned",
            "name": "CPU|Provisioned vCPU(s)",
            "unit": "vCPUs",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": True,
        },
        {
            "key": "cpu|readyPct",
            "name": "CPU Ready (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "cpu:*|usage_average",
            "name": "CPU Usage per vCPU (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "Other",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "mem|usage_average",
            "name": "Memory Usage (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": True,
        },
        {
            "key": "mem:*|usage_average",
            "name": "Memory Usage per NIC (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "Other",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "guestfilesystem:*|usage",
            "name": "Filesystem Usage",
            "unit": "GB",
            "dataType": "numeric",
            "instanceType": "Other",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "disk|requests",
            "name": "Disk Requests",
            "unit": "number/sec",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
    ],
    "VMWARE/HostSystem": [
        {
            "key": "cpu|usage_average",
            "name": "CPU Usage (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": True,
        },
        {
            "key": "cpu|capacity_usage|summation",
            "name": "CPU In Use (MHz)",
            "unit": "MHz",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "mem|used_capacity",
            "name": "Memory In Use",
            "unit": "KB",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "summary|total_number_vm",
            "name": "Total number of VMs",
            "unit": "number",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": False,
        },
    ],
    "VMWARE/Datastore": [
        {
            "key": "summary|unique_summation",
            "name": "Total Capacity",
            "unit": "KB",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": True,
        },
        {
            "key": "diskspace|used",
            "name": "Used Capacity",
            "unit": "KB",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
    ],
    "VMWARE/ClusterComputeResource": [
        {
            "key": "cpu|usage_average",
            "name": "CPU Usage (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": True,
        },
        {
            "key": "cpu:*|usage_average",
            "name": "CPU Usage per vCPU (%)",
            "unit": "%",
            "dataType": "numeric",
            "instanceType": "Other",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "summary|total_number_vm",
            "name": "Total number of VMs",
            "unit": "number",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": False,
        },
    ],
    "VMWARE/ResPool": [
        {
            "key": "config|memoryCapacityUnit",
            "name": "Capacity",
            "unit": "KB",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": False,
        },
        {
            "key": "pool:iops",
            "name": "Pool IOPS",
            "unit": "number/sec",
            "dataType": "numeric",
            "instanceType": "Other",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
    ],
    "STORAGE/StorageArray": [
        {
            "key": "array|capacity",
            "name": "Array Capacity",
            "unit": "GB",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": True,
        },
        {
            "key": "array|iops",
            "name": "Array IOPS",
            "unit": "number/sec",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
    ],
    "STORAGE/StoragePool": [
        {
            "key": "pool|provisioned",
            "name": "Pool Provisioned",
            "unit": "GB",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": False,
        },
        {
            "key": "pool:iops",
            "name": "Pool IOPS",
            "unit": "number/sec",
            "dataType": "numeric",
            "instanceType": "Other",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
    ],
    "STORAGE/StorageVolume": [
        {
            "key": "volume|used",
            "name": "Volume Used",
            "unit": "GB",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": True,
        },
        {
            "key": "volume:iops",
            "name": "Volume IOPS",
            "unit": "number/sec",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "volume:latency",
            "name": "Volume Latency",
            "unit": "ms",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
    ],
    "STORAGE/StorageSnapshot": [
        {
            "key": "snapshot|age",
            "name": "Snapshot Age",
            "unit": "h",
            "dataType": "numeric",
            "instanceType": "None",
            "rollupType": "LATEST",
            "defaultMonitored": False,
        },
    ],
}

_PROPERTIES: Dict[str, List[Dict[str, Any]]] = {
    "VMWARE/VirtualMachine": [
        {"key": "summary|guest|fullName", "name": "Guest OS", "dataType": "STRING", "property": True},
        {
            "key": "config|hardware|numVirtualPhysDisk",
            "name": "Number of virtual disks",
            "dataType": "NUMBER",
            "property": True,
        },
        {"key": "summary|hostname", "name": "Hostname", "dataType": "STRING", "property": True},
        {"key": "summary|ipAddress", "name": "IP Address", "dataType": "STRING", "property": True},
        {"key": "summary|nics", "name": "Network interfaces", "dataType": "STRING", "property": True},
    ],
    "VMWARE/HostSystem": [
        {"key": "sys|shortVersion", "name": "Build", "dataType": "STRING", "property": True},
        {"key": "summary|hostname", "name": "Hostname", "dataType": "STRING", "property": True},
    ],
    "VMWARE/Datastore": [
        {"key": "summary|maxCapacity", "name": "Max Capacity", "dataType": "NUMBER", "property": True},
    ],
    "VMWARE/ClusterComputeResource": [
        {"key": "summary|haEnabled", "name": "HA enabled", "dataType": "STRING", "property": True},
    ],
    "VMWARE/ResPool": [
        {"key": "config|name", "name": "Name", "dataType": "STRING", "property": True},
    ],
    "STORAGE/StorageArray": [
        {"key": "model|name", "name": "Model", "dataType": "STRING", "property": True},
    ],
    "STORAGE/StoragePool": [
        {"key": "pool|total", "name": "Total", "dataType": "NUMBER", "property": True},
    ],
    "STORAGE/StorageVolume": [
        {"key": "volume|type", "name": "Type", "dataType": "STRING", "property": True},
        {"key": "volume|replicaGroup", "name": "Replica group", "dataType": "STRING", "property": True},
    ],
    "STORAGE/StorageSnapshot": [
        {"key": "snapshot|created", "name": "Created", "dataType": "STRING", "property": True},
    ],
}

#: Instance names per instanced base key and resource kind. Instance counts differ by kind.
#: The first six virtual machines are the small estate's prefix; their counts follow.
#: cpu 4, 4, 2, 8, 4, 4   mem 3, 1, 3, 2, 3, 3   guestfilesystem 3, 3, 1, 3, 2, 3
_INSTANCES: Dict[str, Dict[str, List[str]]] = {
    "cpu:*|usage_average": {
        "VirtualMachine": ["1", "2", "3", "4", "5", "6", "7", "8"],
        "HostSystem": ["1", "2", "3", "4", "5", "6", "7", "8"],
        "ClusterComputeResource": ["1", "2", "3"],
    },
    "mem:*|usage_average": {"VirtualMachine": ["nic0", "nic1", "nic2"]},
    "guestfilesystem:*|usage": {"VirtualMachine": ["/", "/var", "/tmp"]},
    # Invented kinds carry instance names of their own, so no code path relies on a vSphere shape.
    "pool:iops": {"VirtualMachine": ["0", "1"], "StoragePool": ["0", "1"], "ResPool": ["0", "1", "2"]},
    "volume:iops": {"StorageVolume": ["0", "1"]},
    "volume:latency": {"StorageVolume": ["0", "1", "2"]},
}

#: Ordinal 1 is the newest object. cpu 4, 4, 2, 8, 4, 4   mem 3, 1, 3, 2, 3, 3
#: filesystem 3, 3, 1, 3, 2, 3
_INSTANCE_COUNTS = {
    "cpu:*|usage_average": [4, 4, 2, 8, 4, 4],
    "mem:*|usage_average": [3, 1, 3, 2, 3, 3],
    "guestfilesystem:*|usage": [3, 3, 1, 3, 2, 3],
}

#: The keys with the awkward shapes, by object ID.
#: A key listed on the object that has no samples in any range.
_NO_SAMPLES = {"vm-0004": {"disk|requests"}}
#: 5-minute samples for the last 14 days, hourly before that.
_MIXED = {"vm-0001": {"cpu|usage_average"}}
_HOLED = {"vm-0003": {"cpu|usage_average", "mem|usage_average"}}
#: A sample that differs between two fetches: the value on vm-0011 at ``EDGE_SAMPLE``.
_EDGE_CONFLICT_OFFSET = 1.5
_EDGE_CONFLICT = "vm-0011"

#: Keys with a fixed value, so a preview has something to show.
_LATEST = {
    "cpu|corecount_provisioned": 4.0,
    "summary|total_number_vm": 8.0,
    "summary|unique_summation": 1048576.0,
    "config|memoryCapacityUnit": 262144.0,
    "array|capacity": 40960.0,
    "pool|provisioned": 12800.0,
    "snapshot|age": 48.0,
}


def _start_for(count: int, step_ms: int) -> int:
    return EPOCH_MS - count * step_ms


def _value_for(key: str, index: int) -> float:
    base = key.split(":")[0] if ":" in key else key
    if base in _LATEST:
        return _LATEST[base]
    if base in {"cpu|usage_average", "cpu:*|usage_average", "mem:*|usage_average"}:
        return round(17.5 + (index % 7) + (index % 3) * 0.5, 1)
    if base == "mem|usage_average":
        return round(42.0 + (index % 5), 1)
    if base.startswith("guestfilesystem"):
        return round(4.0 + (index % 4) * 0.5, 1)
    if base in {"cpu|capacity_usage|summation", "mem|used_capacity"}:
        return float(1200 + (index % 9) * 12)
    return round(float(index % 100) + 0.25, 2)


def _pairs(count: int, step_ms: int, key: str) -> List[Tuple[int, float]]:
    start = _start_for(count, step_ms)
    return [(start + index * step_ms, _value_for(key, index)) for index in range(count)]


def _modal(spacings: List[int]) -> int:
    counts: Dict[int, int] = {}
    for spacing in spacings:
        counts[spacing] = counts.get(spacing, 0) + 1
    return max(counts, key=lambda spacing: (counts[spacing], -spacing))


def _summarize(pairs: List[Tuple[int, float]], fallback: int):
    stamps = [stamp for stamp, _ in pairs]
    data = [value for _, value in pairs]
    if len(stamps) > 1:
        spacings = [stamps[index + 1] - stamps[index] for index in range(len(stamps) - 1)]
        return stamps, data, _modal(spacings), max(spacings)
    return stamps, data, fallback, fallback


def _series(obj_id: str, key: str, begin: int, end: int):
    """Return ``(timestamps, data, actual_ms, largest_gap_ms, unit, unit_seconds)`` for one object and key."""
    if obj_id in _NO_SAMPLES and key in _NO_SAMPLES[obj_id]:
        return [], [], INTERVAL_MS, INTERVAL_MS, "MINUTES", 60
    if obj_id == "vm-tpl-0001":
        return [], [], INTERVAL_MS, INTERVAL_MS, "MINUTES", 60

    if key == "disk|requests" and obj_id.startswith("vm-"):
        # An hourly key beside the 5-minute keys.
        pairs = _pairs(SAMPLES_1H, 3600000, key)
        stamps, data, actual, gap = _summarize(_clip(pairs, begin, end), 3600000)
        return stamps, data, actual, gap, "HOURS", 3600

    if _MIXED.get(obj_id) and key in _MIXED[obj_id]:
        hourly = _pairs(SAMPLES_1H, 3600000, key)
        five = _pairs(DAY_SAMPLES, INTERVAL_MS, key)
        boundary = five[0][0]
        pairs = [pair for pair in hourly if pair[0] < boundary] + [pair for pair in five if pair[0] >= boundary]
        stamps, data, _actual, gap = _summarize(_clip(pairs, begin, end), INTERVAL_MS)
        # The modal spacing of a mixed series is the collected 5 minutes, which is what is reported.
        return stamps, data, INTERVAL_MS, gap, "MINUTES", 60

    if _HOLED.get(obj_id) and key in _HOLED[obj_id]:
        pairs = []
        hole_start = None
        for stamp, value in _pairs(SAMPLES_5M, INTERVAL_MS, key):
            if hole_start is None:
                hole_start = stamp + (SAMPLES_5M // 2) * INTERVAL_MS
            if hole_start < stamp < hole_start + HOLE_MS:
                continue
            pairs.append((stamp, value))
        stamps, data, actual, gap = _summarize(_clip(pairs, begin, end), INTERVAL_MS)
        return stamps, data, actual, gap, "MINUTES", 60

    pairs = _pairs(SAMPLES_5M, INTERVAL_MS, key)
    if obj_id == _EDGE_CONFLICT and key == "cpu|usage_average":
        # One sample differs between the two passes, so a conflict is recorded at the join.
        pairs = list(pairs)
        for position, (stamp, value) in enumerate(pairs):
            if stamp == EDGE_SAMPLE:
                pairs[position] = (stamp, round(value + _EDGE_CONFLICT_OFFSET, 1))
                break
    stamps, data, actual, gap = _summarize(_clip(pairs, begin, end), INTERVAL_MS)
    return stamps, data, actual, gap, "MINUTES", 60


def _clip(pairs: List[Tuple[int, float]], begin: int, end: int) -> List[Tuple[int, float]]:
    return [pair for pair in pairs if begin <= pair[0] < end]


def _property_value(obj: Dict[str, Any], key: str) -> Tuple[Any, str]:
    if key == "summary|guest|fullName":
        return "Ubuntu 22.04.3 LTS", "text"
    if key == "config|hardware|numVirtualPhysDisk":
        return 2, "number"
    if key == "summary|hostname":
        return f"{obj['name']}.harbor.example", "text"
    if key == "summary|ipAddress":
        return f"10.10.{_ordinal(obj['identifier']) % 250 or 1}.1", "text"
    if key == "summary|nics":
        return "", "empty"
    if key == "sys|shortVersion":
        return "9.1.0", "text"
    if key == "summary|maxCapacity":
        return 1099511627776, "number"
    if key == "summary|haEnabled":
        return None, "null"
    if key == "config|name":
        return obj["name"], "text"
    if key == "model|name":
        return "Harbor 9000", "text"
    if key == "pool|total":
        return 4096, "number"
    if key == "volume|type":
        return "thin", "text"
    if key == "volume|replicaGroup":
        return json.dumps([obj["identifier"], CYCLE_POOL], separators=(",", ":")), "json"
    if key == "snapshot|created":
        return "2026-11-29T06:00:00.000Z", "text"
    return "", "empty"


def _ordinal(identifier: str) -> int:
    tail = identifier.split("-")[-1]
    try:
        return int(tail)
    except ValueError:
        return 0


def _regex_match(pattern: str, value: str) -> bool:
    try:
        return re.search(pattern, value) is not None
    except re.error:
        return False


# ---------------------------------------------------------------------------
# The estate
# ---------------------------------------------------------------------------


class _World:
    """The invented estate, generated in one pass."""

    def __init__(self, counts: Dict[str, int]) -> None:
        self.counts = counts
        self.objects: List[Dict[str, Any]] = []
        self.children: Dict[str, List[str]] = {}
        self.parents: Dict[str, List[str]] = {}
        self.stat_keys: Dict[str, List[str]] = {}
        self._index = 0

        self.adapter_kinds = [
            {"key": "VMWARE", "name": "vCenter"},
            {"key": "STORAGE", "name": "Storage Array"},
        ]
        self.adapter_instances = {
            "VMWARE": {"id": "ai-0001", "name": "vc-harbor-01"},
            "STORAGE": {"id": "ai-0002", "name": "sa-harbor-01"},
        }
        self.resource_kinds = {
            "VMWARE": ["ClusterComputeResource", "HostSystem", "VirtualMachine", "Datastore", "ResPool"],
            "STORAGE": ["StorageArray", "StoragePool", "StorageVolume", "StorageSnapshot"],
        }
        self._adapter_rows = [
            {
                "identifier": self.adapter_instances[adapter]["id"],
                "name": self.adapter_instances[adapter]["name"],
                "adapterKindKey": adapter,
                "resourceKindKey": "SA",
                "kindName": "Adapter Instance",
                "adapterInstanceId": self.adapter_instances[adapter]["id"],
                "sourceName": self.adapter_instances[adapter]["name"],
                "sourceId": self.adapter_instances[adapter]["id"],
                "dataStatus": "Data receiving",
                "resourceIdentifiers": [],
            }
            for adapter in ("VMWARE", "STORAGE")
        ]

        self._build_vsphere()
        self._build_storage()

    def _add(
        self,
        kind: str,
        name: str,
        identifier: str,
        adapter: str,
        parents: Tuple[str, ...] = (),
        data_status: str = "Data receiving",
    ) -> Dict[str, Any]:
        self._index += 1
        obj = {
            "identifier": identifier,
            "name": name,
            "adapterKindKey": adapter,
            "resourceKindKey": kind,
            "kindName": _KINDEX[kind][0] if kind in _KINDEX else kind,
            "adapterInstanceId": self.adapter_instances[adapter]["id"],
            "sourceName": self.adapter_instances[adapter]["name"],
            "sourceId": self.adapter_instances[adapter]["id"],
            "dataStatus": data_status,
            "resourceIdentifiers": [{"name": "Unit Number", "value": str(self._index), "encoded": False}],
        }
        self.objects.append(obj)
        self.children[identifier] = []
        self.parents[identifier] = list(parents)
        for parent in parents:
            if parent in self.children and identifier not in self.children[parent]:
                self.children[parent].append(identifier)
        return obj

    def _build_vsphere(self) -> None:
        counts = self.counts
        self._add("Datastore", "Harbor-DC", "dc-0001", "VMWARE")  # the adapter-instance row
        clusters = [
            self._add(
                "ClusterComputeResource",
                label,
                f"ccr-{label[-1].lower()}",
                "VMWARE",
                ("ai-0001",),
            )
            for label in ("Quay-A", "Quay-B", "Quay-C")
        ]

        datastore_ids: List[str] = []
        shared = min(2, counts["Datastore"])
        for index in range(1, counts["Datastore"] + 1):
            parents: Tuple[str, ...] = tuple(cluster["identifier"] for cluster in clusters[:shared])
            if index > shared:
                parents = (clusters[index % len(clusters)]["identifier"],)
            datastore_ids.append(
                self._add("Datastore", f"ds-harbor-{index:02d}", f"ds-{index:04d}", "VMWARE", parents)["identifier"]
            )

        hosts = counts["HostSystem"]
        vms_per_host = max(1, counts["VirtualMachine"] // hosts)
        placed = 0
        for host_number in range(1, hosts + 1):
            cluster = clusters[(host_number - 1) % len(clusters)]
            host = self._add(
                "HostSystem",
                f"esx-harbor-{host_number:02d}",
                f"host-{host_number:04d}",
                "VMWARE",
                (cluster["identifier"],),
            )
            pool = self._add(
                "ResPool",
                f"pool-harbor-{host_number:02d}",
                f"pool-{host_number:04d}",
                "VMWARE",
                (host["identifier"],),
            )
            for _ in range(vms_per_host):
                if placed >= counts["VirtualMachine"]:
                    break
                placed += 1
                self._add(
                    "VirtualMachine",
                    f"web-{placed:02d}",
                    f"vm-{placed:04d}",
                    "VMWARE",
                    (host["identifier"], pool["identifier"], datastore_ids[placed % len(datastore_ids)]),
                )
        while placed < counts["VirtualMachine"]:
            placed += 1
            self._add(
                "VirtualMachine",
                f"web-{placed:02d}",
                f"vm-{placed:04d}",
                "VMWARE",
                (clusters[(placed - 1) % len(clusters)]["identifier"],),
            )

        # Duplicate display names, in one source and across sources.
        for index, cluster in enumerate(clusters, start=1):
            self._add(
                "VirtualMachine",
                "build-agent",
                f"vm-dup-{index:02d}",
                "VMWARE",
                (cluster["identifier"],),
                "No data received",
            )
        for index in (1, 2):
            self._add(
                "VirtualMachine",
                "ledger-db-01",
                f"vm-ledger-{index:02d}",
                "VMWARE",
                (clusters[0]["identifier"],),
            )
        # A template: listed, no data at all.
        self._add(
            "VirtualMachine",
            "tpl-harbor-01",
            "vm-tpl-0001",
            "VMWARE",
            (clusters[0]["identifier"],),
            "No data received",
        )

    def _build_storage(self) -> None:
        counts = self.counts
        per_pool = max(1, counts["StorageVolume"] // counts["StorageArray"])
        volume_index = 0
        for pool_number in range(1, counts["StorageArray"] + 1):
            self._add(
                "StorageArray",
                f"sa-harbor-{pool_number:02d}",
                f"sa-{pool_number:04d}",
                "STORAGE",
            )
            pool = self._add(
                "StoragePool",
                f"pool-{pool_number:02d}",
                f"sap-{pool_number:04d}",
                "STORAGE",
                (f"sa-{pool_number:04d}",),
            )
            branch = BULK_VOLUME_COUNT if pool["identifier"] == CYCLE_POOL else per_pool
            for _ in range(branch):
                if volume_index >= counts["StorageVolume"]:
                    break
                volume_index += 1
                self._add(
                    "StorageVolume",
                    f"vol-{volume_index:04d}",
                    f"vol-{volume_index:04d}",
                    "STORAGE",
                    (pool["identifier"],),
                )
            if pool["identifier"] == CYCLE_POOL and CYCLE_VOLUME in self.children:
                # The volume's child list repeats the pool: a cycle the walk must end.
                if CYCLE_POOL not in self.children[CYCLE_VOLUME]:
                    self.children[CYCLE_VOLUME].append(CYCLE_POOL)
                    self.parents[CYCLE_POOL].append(CYCLE_VOLUME)
        for index in range(1, counts["StorageSnapshot"] + 1):
            self._add(
                "StorageSnapshot",
                f"snap-{index:02d}",
                f"snap-{index:04d}",
                "STORAGE",
                (CYCLE_VOLUME,),
            )
        self._add(
            "StorageVolume",
            "ledger-db-01",
            "vol-ledger",
            "STORAGE",
            (CYCLE_VOLUME,),
        )


_SMALL: Optional[_World] = None
_LARGE: Optional[_World] = None


def _world(size: str = "small") -> _World:
    global _SMALL, _LARGE
    if size == "large":
        if _LARGE is None:
            _LARGE = _World(LARGE_COUNTS)
        return _LARGE
    if _SMALL is None:
        _SMALL = _World(SMALL_COUNTS)
    return _SMALL


def _object_by_id(world: _World, identifier: str) -> Optional[Dict[str, Any]]:
    for obj in world.objects:
        if obj["identifier"] == identifier:
            return obj
    return None


# ---------------------------------------------------------------------------
# Per-object keys
# ---------------------------------------------------------------------------


def _instances_for(obj: Dict[str, Any], base_key: str) -> List[str]:
    names = _INSTANCES.get(base_key, {})
    kind_names = names.get(obj["resourceKindKey"])
    if kind_names is None:
        return []
    ordinal = _ordinal(obj["identifier"])
    if obj["resourceKindKey"] == "VirtualMachine" and 1 <= ordinal <= 6:
        return kind_names[: _INSTANCE_COUNTS[base_key][ordinal - 1]]
    return kind_names


def _stat_keys_for(world: _World, obj: Dict[str, Any]) -> List[str]:
    """Keys the object reports, instance names expanded, as ``GET /resources/{id}/statkeys``."""
    identifier = obj["identifier"]
    if identifier in world.stat_keys:
        return world.stat_keys[identifier]
    if identifier == "vm-tpl-0001":
        # A template: listed, no data at all.
        world.stat_keys[identifier] = []
        return []
    catalogue = _STATKEYS.get(f"{obj['adapterKindKey']}/{obj['resourceKindKey']}", [])
    ordinal = _ordinal(identifier)
    keys: List[str] = []
    for entry in catalogue:
        base = entry["key"]
        if base == "cpu|readyPct" and obj["resourceKindKey"] == "VirtualMachine" and 0 < ordinal <= 6:
            # The key some objects do not have: the coverage counts differ by it.
            continue
        if base in _INSTANCES:
            for name in _instances_for(obj, base):
                keys.append(base.replace("*", name))
        else:
            keys.append(base)
    world.stat_keys[identifier] = keys
    return keys


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------


class FixtureServer:
    """Answers the frozen call list for one invented estate. No step or timer is needed."""

    def __init__(self, size: str = "small") -> None:
        self.size = size if size in {"small", "large"} else "small"
        self.world = _world(self.size)
        self.history_calls = 0
        self.throttle_served = False

    def handle(self, method: str, path: str, query: Any = None, body: Any = None) -> Any:
        """Return the documented response for one call, or raise ``FixtureError``."""
        query = dict(query or {})
        body = body if isinstance(body, dict) else {}
        simple = {
            "GET /auth/sources": self._auth_sources,
            "POST /auth/token/acquire": self._acquire,
            "POST /auth/token/release": self._release,
            "GET /versions/current": self._version,
            "GET /auth/currentuser": self._current_user,
            "GET /auth/currentuser/permissions": self._permissions,
            "GET /adapterkinds": self._adapter_kinds,
            "GET /resources": self._search,
            "POST /resources/query": self._search,
            "POST /resources/bulk/relationships": self._bulk_relationships,
            "POST /resources/stats/latest/query": self._stats_latest_many,
            "POST /resources/properties/latest/query": self._properties_latest_many,
            "POST /resources/stats/query": self._stats_query,
        }
        key = f"{method} {path}"
        if key in simple:
            return simple[key](query, body)
        if method == "GET" and path.startswith("/adapterkinds/"):
            return self._kind_routes(path)
        if method == "GET" and path.startswith("/resources/"):
            return self._resource_routes(path, query)
        raise FixtureError(404, f"{method} {path}")

    # -- authentication and metadata ---------------------------------------

    def _auth_sources(self, query, body):
        return {
            "sources": [
                {"name": "Local Users", "sourceType": {"key": "LOCAL", "name": "Local"}},
                {"name": "Harbor LDAP", "sourceType": {"key": "ldap", "name": "LDAP"}},
            ]
        }

    def _acquire(self, query, body):
        return {
            "token": FIXTURE_TOKEN,
            "validity": TOKEN_VALIDITY_MS,
            "expiresAt": TOKEN_EXPIRES_AT,
            "roles": ["ReadOnly"],
        }

    def _release(self, query, body):
        return {"uuid": "0d1f2a3b-0000-4000-8000-000000000001"}

    def _version(self, query, body):
        return {
            "releaseName": "9.1.0",
            "major": 9,
            "minor": 1,
            "minorMinor": 0,
            "patch": 0,
            "buildNumber": "25004417",
        }

    def _current_user(self, query, body):
        return {"username": "harbor-operator", "role-permissions": ["READ"]}

    def _permissions(self, query, body):
        return {"role": "ReadOnly", "role-permissions": ["READ"]}

    def _adapter_kinds(self, query, body):
        return {"adapter-kind": list(self.world.adapter_kinds)}

    # -- catalogues ----------------------------------------------------------

    def _kind_routes(self, path: str) -> Any:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 2 or parts[1] not in self.world.resource_kinds:
            raise FixtureError(404, path)
        adapter = parts[1]
        if len(parts) == 3 and parts[2] == "resourcekinds":
            return self._resource_kinds(adapter)
        if parts[2] != "resourcekinds" or len(parts) < 4:
            raise FixtureError(404, path)
        kind = parts[3]
        if len(parts) == 4:
            return self._single_kind(adapter, kind)
        if parts[4] == "statkeys":
            attributes = _STATKEYS.get(f"{adapter}/{kind}")
            if attributes is None:
                raise FixtureError(404, kind)
            return {"resourceTypeAttributes": [dict(entry) for entry in attributes]}
        if parts[4] == "properties":
            attributes = _PROPERTIES.get(f"{adapter}/{kind}")
            if attributes is None:
                raise FixtureError(404, kind)
            return {"resourceTypeAttributes": [dict(entry) for entry in attributes]}
        raise FixtureError(404, path)

    def _resource_kinds(self, adapter: str):
        return {
            "resourceKind": [{"key": kind, "name": _KINDEX[kind][0]} for kind in self.world.resource_kinds[adapter]]
        }

    def _single_kind(self, adapter: str, kind: str):
        known = {key for key in self.world.resource_kinds[adapter]}
        if kind not in known:
            raise FixtureError(404, kind)
        return {"key": kind, "name": _KINDEX[kind][0], "adapterKind": adapter}

    # -- resources -----------------------------------------------------------

    def _resource_routes(self, path: str, query) -> Any:
        parts = [part for part in path.split("/") if part]
        identifier = parts[1]
        obj = _object_by_id(self.world, identifier)
        if obj is None:
            raise FixtureError(404, identifier)
        tail = parts[2:]
        if not tail:
            return _resource_payload(obj)
        if tail == ["relationships"]:
            return self._relationships(identifier, query)
        if tail == ["statkeys"]:
            return {key: [{"key": key}] for key in _stat_keys_for(self.world, obj)}
        if tail == ["properties"]:
            return self._properties_one(obj)
        if tail == ["stats", "latest"]:
            return self._stats_latest(obj, query)
        raise FixtureError(404, path)

    def _properties_one(self, obj: Dict[str, Any]):
        if obj["identifier"] == "host-0004":
            raise FixtureError(403, "Forbidden")
        rows = []
        for entry in _PROPERTIES.get(f"{obj['adapterKindKey']}/{obj['resourceKindKey']}", []):
            value, _kind = _property_value(obj, entry["key"])
            rows.append({"name": entry["key"], "value": "" if value is None else value})
        return rows

    def _paged(self, rows: List[Any], query) -> Dict[str, Any]:
        page = int(query.get("page", 0) or 0)
        size = min(int(query.get("pageSize", 1000) or 1000), PAGE_CAP)
        window = rows[page * size : (page + 1) * size]
        return {
            "resourceList": [_resource_payload(row) for row in window],
            "pageInfo": {"page": page, "pageSize": size, "totalCount": len(rows)},
            "links": [],
        }

    def _matches(self, rows, query, body) -> List[Dict[str, Any]]:
        name = body.get("name", query.get("name"))
        regex = body.get("regex", query.get("regex"))
        adapter = body.get("adapterKind", query.get("adapterKind"))
        kind = body.get("resourceKind", query.get("resourceKind"))
        source = body.get("adapterInstanceId", query.get("adapterInstanceId"))
        only = body.get("resourceId", query.get("resourceId"))
        selected = only if isinstance(only, list) else ([only] if only else None)
        out = []
        for row in rows:
            if adapter and row["adapterKindKey"] != adapter:
                continue
            if kind and row["resourceKindKey"] != kind:
                continue
            if source and row["adapterInstanceId"] != source:
                continue
            if selected and row["identifier"] not in selected:
                continue
            if name:
                if row["name"] != name:
                    continue
            elif regex:
                if not _regex_match(regex, row["name"]):
                    continue
            out.append(row)
        return out

    def _search(self, query, body):
        rows = list(self.world._adapter_rows) + list(self.world.objects)
        return self._paged(self._matches(rows, query, body), query)

    def _relationships(self, identifier: str, query) -> Any:
        if identifier == "host-0003":
            raise FixtureError(403, "Forbidden")
        relation = query.get("relationshipType", "CHILD")
        if relation == "CHILD":
            ids = list(self.world.children.get(identifier, []))
        elif relation == "PARENT":
            ids = list(self.world.parents.get(identifier, []))
        else:
            ids = list(self.world.children.get(identifier, [])) + list(self.world.parents.get(identifier, []))
        rows = [row for row in (_object_by_id(self.world, item) for item in ids) if row]
        return self._paged(rows, query)

    def _stats_latest(self, obj: Dict[str, Any], query) -> Any:
        max_samples = int(query.get("maxSamples", 1) or 1)
        requested = query.get("statKey")
        keys = _stat_keys_for(self.world, obj)
        wanted = requested if isinstance(requested, list) else ([requested] if requested else keys)
        current_only = str(query.get("currentOnly", "")).lower() in {"true", "1"}
        values = []
        for key in wanted:
            if key not in keys:
                continue
            stamps, data, _actual, _gap, _unit, _unit_seconds = _series(
                obj["identifier"], key, EPOCH_MS - 21600000, EPOCH_MS
            )
            tail = list(zip(stamps, data))[-max_samples:]
            if current_only and not tail:
                continue
            values.append({"timestamp": [stamp for stamp, _ in tail], "data": [value for _, value in tail]})
        return {"values": values}

    def _stats_latest_many(self, query, body) -> Any:
        ids = body.get("resourceIds") or []
        keys = body.get("statKeys") or []
        max_samples = int(body.get("maxSamples", 1) or 1)
        current_only = bool(body.get("currentOnly", False))
        values = []
        for identifier in ids:
            obj = _object_by_id(self.world, identifier)
            if obj is None:
                continue
            available = _stat_keys_for(self.world, obj)
            entries = []
            for key in keys:
                if key not in available:
                    continue
                stamps, data, _i, _g, _u, _us = _series(identifier, key, EPOCH_MS - 21600000, EPOCH_MS)
                tail = list(zip(stamps, data))[-max_samples:]
                if current_only and not tail:
                    continue
                entries.append({"key": key, "values": [{"timestamp": stamp, "data": value} for stamp, value in tail]})
            if entries:
                values.append({"objectId": identifier, "stat-list": entries})
        return {"values": values}

    def _properties_latest_many(self, query, body) -> Any:
        ids = body.get("resourceIds") or []
        keys = body.get("propertyKeys") or []
        values = []
        for identifier in ids:
            obj = _object_by_id(self.world, identifier)
            if obj is None:
                continue
            if identifier == "host-0004":
                raise FixtureError(403, "Forbidden")
            listed = []
            for key in keys:
                value, kind = _property_value(obj, key)
                entry: Dict[str, Any] = {"key": key, "timestamps": [EPOCH_MS]}
                if kind == "number":
                    entry["data"] = [value]
                elif kind == "null":
                    entry["values"] = [None]
                else:
                    entry["values"] = ["" if value is None else value]
                listed.append(entry)
            if listed:
                values.append({"objectId": identifier, "property-list": listed})
        return {"values": values}

    def _stats_query(self, query, body) -> Any:
        self.history_calls += 1
        if self.history_calls == THROTTLED_CALL_INDEX and not self.throttle_served:
            self.throttle_served = True
            raise FixtureError(429, "Too Many Requests")
        end = int(body.get("end", EPOCH_MS) or EPOCH_MS)
        begin = int(body.get("begin", end - 86400000) or end - 86400000)
        rollup = body.get("rollUpType", "NONE")
        interval = int(body.get("intervalQuantifier", 1) or 1)
        interval_unit = body.get("intervalType", "MINUTES")
        keys = body.get("statKey") or []
        values = []
        for identifier in body.get("resourceId") or []:
            obj = _object_by_id(self.world, identifier)
            if obj is None:
                continue
            if identifier == "vm-0006":
                raise FixtureError(500, "Internal Server Error")
            available = _stat_keys_for(self.world, obj)
            stats = []
            for key in keys:
                if key not in available:
                    continue
                stamps, data, actual, _gap, unit, unit_seconds = _series(identifier, key, begin, end)
                if not stamps:
                    continue
                applied, interval_seconds = _applied_rollup(rollup, interval, interval_unit, actual)
                entry: Dict[str, Any] = {
                    "statKey": {"key": key},
                    "timestamps": stamps,
                    "data": data,
                    "rollUpType": applied,
                    "intervalUnit": unit if interval_seconds is None else interval_unit,
                }
                if interval_seconds is not None:
                    entry["intervalQuantifier"] = interval_seconds
                    if interval_seconds % 60 == 0:
                        entry["intervalUnit"] = "HOURS" if interval_seconds % 3600 == 0 else "MINUTES"
                stats.append(entry)
            if stats:
                values.append({"resourceId": identifier, "stat-list": {"stat": stats}})
        return {"values": values}

    def _walk(self, root: str, upward: bool, depth: int) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = [
            {"resource": _resource_payload(_object_by_id(self.world, root)), "relatedResources": [root]}
        ]
        frontier = [root]
        visited = {root}
        level = 0
        while frontier and level < depth:
            nxt: List[str] = []
            for item in frontier:
                table = self.world.parents if upward else self.world.children
                for child in table.get(item, []):
                    rows.append(
                        {
                            "resource": _resource_payload(_object_by_id(self.world, child)),
                            "relatedResources": [item],
                        }
                    )
                    if child not in visited:
                        visited.add(child)
                        nxt.append(child)
            frontier = nxt
            level += 1
        return rows

    def _bulk_relationships(self, query, body) -> Any:
        relation = body.get("relationshipType", "CHILD")
        requested = [item for item in (body.get("resourceIds") or []) if _object_by_id(self.world, item)]
        if not requested:
            raise FixtureError(404, "no such object")
        depth = int(body.get("hierarchyDepth", 10) or 10)
        upward = relation in {"PARENT", "ANCESTOR"}
        rows: List[Dict[str, Any]] = []
        for root in requested:
            rows.extend(self._walk(root, upward, depth))
        page = int(query.get("page", 0) or 0)
        size = min(int(query.get("pageSize", 1000) or 1000), PAGE_CAP)
        window = rows[page * size : (page + 1) * size]
        return {
            "resourcesRelations": window,
            "pageInfo": {"page": page, "pageSize": size, "totalCount": len(rows)},
            "links": [],
        }


def _applied_rollup(rollup, interval, interval_unit, actual_ms) -> Tuple[str, Optional[int]]:
    if rollup == "NONE":
        return "NONE", None
    seconds = int(interval or 1) * _unit_seconds(interval_unit)
    if seconds and actual_ms and seconds < actual_ms:
        # A finer request than the data returns is answered at the collected cadence.
        return rollup, actual_ms // 1000
    return rollup, seconds


def _unit_seconds(unit) -> int:
    return {
        "SECONDS": 1,
        "MINUTES": 60,
        "HOURS": 3600,
        "DAYS": 86400,
        "WEEKS": 604800,
        "MONTHS": 2592000,
        "YEARS": 31536000,
    }.get(str(unit), 60)


def _resource_payload(obj: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "identifier": obj["identifier"],
        "name": obj["name"],
        "resourceKey": {
            "name": obj["name"],
            "adapterKindKey": obj["adapterKindKey"],
            "resourceKindKey": obj["resourceKindKey"],
            "resourceIdentifiers": obj["resourceIdentifiers"],
        },
        "resourceStatusStates": [{"dataState": obj["dataStatus"], "inventoryState": "UNKNOWN"}],
        "adapterInstanceId": obj["adapterInstanceId"],
        "creationTime": EPOCH_MS,
    }


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def make_server(size: str = "small") -> FixtureServer:
    """Return a fixture server for one invented estate: ``small`` or ``large``."""
    return FixtureServer(size)


def call_list() -> List[Dict[str, Any]]:
    """Return the frozen call list the server answers and nothing else."""
    return OPS_CALLS


def describe_fixture(size: str = "small") -> Dict[str, Any]:
    """Return the counts and the awkward cases of one estate."""
    world = _world(size)
    by_kind: Dict[str, int] = {}
    for obj in world.objects:
        key = f"{obj['adapterKindKey']}/{obj['resourceKindKey']}"
        by_kind[key] = by_kind.get(key, 0) + 1
    return {
        "size": world is _LARGE and "large" or "small",
        "objects": len(world.objects),
        "adapter_instances": [
            {"id": row["identifier"], "name": row["name"], "adapter_kind": row["adapterKindKey"]}
            for row in world._adapter_rows
        ],
        "by_kind": by_kind,
        "quirks": dict(QUIRKS),
    }
