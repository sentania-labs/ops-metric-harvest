"""Fixture server for the Operations Inventory Explorer: an invented estate.

Serves the calls in ``ops_metric_harvest/oie_calls.json`` and nothing else, with the
documented response shapes. Sizes: ``small`` for unit tests, ``large`` for the scale walk,
and ``clustered``, a hand-built estate for the headless commands with two vCenters, a
repeated cluster name, templates and a vSAN cluster object. ``small`` and ``large`` come
from the same generator and start with the same leading objects; the counts per kind
differ, so placement beyond those differs too.

The estate is named Harbor. All names, addresses, users, versions and values are invented.
Times on the wire are integer epoch milliseconds; ``EPOCH_MS`` is the observation time the
fixture series are anchored to.

No step, wait or timer is needed: every call is answered from the generated tables.
"""

from __future__ import annotations

import json
import re
from uuid import NAMESPACE_URL, uuid5
from typing import Any, Dict, List, Optional, Tuple

from ops_metric_harvest.oie_contract import OPS_CALLS

#: Every call path sits under this prefix.
BASE_PATH = "/suite-api/api"

#: 2025-11-30T13:20:00.000Z, the observation time the fixture series end at.
EPOCH_MS = 1764508800000
#: The collected cadence: 5 minutes, 8,640 samples over 30 days.
INTERVAL_MS = 300000
SAMPLES_5M = 8640
#: An hourly key over the same 30 days.
SAMPLES_1H = 720
#: Last 14 days at 5 minutes, before that hourly.
DAY_SAMPLES = 14 * 288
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

#: Object counts per kind for the small estate.
SMALL_COUNTS: Dict[str, int] = {
    "ClusterComputeResource": 3,
    "HostSystem": 4,
    "VirtualMachine": 12,
    "Datastore": 6,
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
    "StorageArray": 2,
    "StoragePool": 2,
    "StorageVolume": 5000,
    "StorageSnapshot": 30,
}

#: The pool holding a branch of volumes, and its first volume, whose child list repeats the pool.
CYCLE_POOL = "sap-0001"
CYCLE_VOLUME = "vol-0001"
#: The sample stamped 12 hours before ``EPOCH_MS`` (bucket end minus 1 ms, like every sample):
#: the one ``vm-0011`` returns differently when a window begins on it.
EDGE_SAMPLE = EPOCH_MS - 43200000 + INTERVAL_MS - 1

#: Objects with a named quirk, listed by ``describe_fixture``.
QUIRKS: Dict[str, str] = {
    "ds-0001": "Datastore under both Quay-A and Quay-B: a shared descendant of two roots",
    "vm-dup-01": "Duplicate name build-agent, first of three under Quay-A, Quay-B and Quay-C",
    "vm-ledger-01": "Duplicate name ledger-db-01, first of two in the vCenter source",
    "vol-ledger": "Duplicate name ledger-db-01 in the storage source",
    "vm-0003": "3-hour hole in the middle of the range, 5-minute keys",
    "vm-0001": "5-minute samples for the last 14 days, hourly before that; two virtual disks under per-instance keys",
    "vm-0004": "disk|requests listed, no samples in any range",
    "vm-0005": "hourly disk|requests beside 5-minute keys",
    "vm-0006": "history call never succeeds",
    "vol-0001": "child list repeats the pool sap-0001: a cycle",
    "vm-0011": "the sample at the 12-hour edge has a different value when a window begins exactly on it",
    "host-0003": "children call answers 403",
    "host-0004": "property call answers 403",
    "vm-tpl-0001": "template with no data at all",
    "vm-3007": "deleted in vCenter: one NOT_EXISTING status entry, no properties row",
    "vm-3001": "two virtual disks under per-instance keys; the estate's other VMs hold none",
    "vm-3008": "the VMWARE status entry reads NO_DATA_RECEIVING: a live object",
    "vsandisk-9002": "a vSAN diagnostic kind under a host, not only under the datastore",
    "ns-3001": "a supervisor kind between the cluster and its Pods: walked through, not kept",
    "gc-3001": "a supervisor kind between the cluster and its VMs: walked through, not kept",
}

_KINDEX: Dict[str, Tuple[str, str]] = {
    "ClusterComputeResource": ("Compute resource", "VMWARE"),
    "VirtualSANDCCluster": ("vSAN Cluster", "VirtualAndPhysicalSANAdapter"),
    "VsanDisk": ("vSAN disk", "VirtualAndPhysicalSANAdapter"),
    "HostSystem": ("Host System", "VMWARE"),
    "VirtualMachine": ("Virtual Machine", "VMWARE"),
    "Datastore": ("Datastore", "VMWARE"),
    "Namespace": ("Namespace", "VMWARE"),
    "GuestCluster": ("Guest Cluster", "VMWARE"),
    "Pod": ("Pod", "VMWARE"),
    "ResPool": ("Resource Pool", "VMWARE"),
    "StorageArray": ("Storage Array", "STORAGE"),
    "StoragePool": ("Storage Pool", "STORAGE"),
    "StorageVolume": ("Storage Volume", "STORAGE"),
    "StorageSnapshot": ("Storage Snapshot", "STORAGE"),
}


class FixtureError(Exception):
    """A non-200 answer: an HTTP status, the reason the server gives, any response
    headers and any extra keys the captured error body carries beyond the usual
    ``message``/``httpStatusCode``/``apiErrorCode``."""

    def __init__(self, status: int, reason: str, headers: Optional[Dict[str, str]] = None,
                 body_extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(f"HTTP {status}: {reason}")
        self.status = status
        self.reason = reason
        self.headers: Dict[str, str] = dict(headers or {})
        self.body_extra: Dict[str, Any] = dict(body_extra or {})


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
        {
            "key": "virtualDisk:*|commandsAveraged_average",
            "name": "Virtual Disk Commands Averaged",
            "unit": "number/sec",
            "dataType": "numeric",
            "instanceType": "Other",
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
            "key": "pool:*|iops",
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
            "key": "pool:*|iops",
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
            "key": "volume:*|iops",
            "name": "Volume IOPS",
            "unit": "number/sec",
            "dataType": "numeric",
            "instanceType": "Other",
            "rollupType": "AVG",
            "defaultMonitored": False,
        },
        {
            "key": "volume:*|latency",
            "name": "Volume Latency",
            "unit": "ms",
            "dataType": "numeric",
            "instanceType": "Other",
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
        {"key": "summary|numCpuCore", "name": "CPU cores", "dataType": "NUMBER", "property": True},
    ],
    "VMWARE/Datastore": [
        {"key": "summary|maxCapacity", "name": "Max Capacity", "dataType": "NUMBER", "property": True},
        {"key": "summary|protocol", "name": "Protocol", "dataType": "STRING", "property": True},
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
    # The real server lists this aggregate under its full name, colon and spaces included.
    "virtualDisk:*|commandsAveraged_average": {"VirtualMachine": ["Aggregate of all instances"]},
    # Invented kinds carry instance names of their own, so no code path relies on a vSphere shape.
    "pool:*|iops": {"VirtualMachine": ["0", "1"], "StoragePool": ["0", "1"], "ResPool": ["0", "1", "2"]},
    "volume:*|iops": {"StorageVolume": ["0", "1"]},
    "volume:*|latency": {"StorageVolume": ["0", "1", "2"]},
}

#: Ordinal 1 is the newest object. cpu 4, 4, 2, 8, 4, 4   mem 3, 1, 3, 2, 3, 3
#: filesystem 3, 3, 1, 3, 2, 3
_INSTANCE_COUNTS = {
    "cpu:*|usage_average": [4, 4, 2, 8, 4, 4],
    "mem:*|usage_average": [3, 1, 3, 2, 3, 3],
    "guestfilesystem:*|usage": [3, 3, 1, 3, 2, 3],
    "virtualDisk:*|commandsAveraged_average": [1, 1, 1, 1, 1, 1],
}

#: The keys with the awkward shapes, by object ID.
#: A key listed on the object that has no samples in any range.
_NO_SAMPLES = {"vm-0004": {"disk|requests"}}
#: 5-minute samples for the last 14 days, hourly before that.
_MIXED = {"vm-0001": {"cpu|usage_average"}}
_HOLED = {"vm-0003": {"cpu|usage_average", "mem|usage_average"}}
#: The value on vm-0011 at ``EDGE_SAMPLE`` is offset when the window begins on it, so two overlapping fetches disagree.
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
    base = re.sub(r":[^|]*\|", ":*|", key)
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


def _pairs(count: int, step_ms: int, key: str, begin: int, end: int) -> List[Tuple[int, float]]:
    """The samples of one series that fall in ``[begin, end)``; only those are generated.

    Like the real server, every sample is stamped at its bucket end minus 1 ms
    (``stamp % step_ms == step_ms - 1``, UTC-aligned), and a sample belongs to
    the window by its stamp.
    """
    start = _start_for(count, step_ms)
    first = max(0, -((start - begin - 1) // step_ms) - 1)
    last = min(count, -((start - end - 1) // step_ms) - 1)
    return [(start + (index + 1) * step_ms - 1, _value_for(key, index)) for index in range(first, last)]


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


def _series(obj_id: str, key: str, begin: int, end: int, unit: str = "MINUTES", quantifier: int = 1):
    """Return ``(timestamps, data, actual_ms, largest_gap_ms, unit, unit_seconds)`` for one object and key."""
    if obj_id in _NO_SAMPLES and key in _NO_SAMPLES[obj_id]:
        return [], [], INTERVAL_MS, INTERVAL_MS, "MINUTES", 60
    if obj_id == "vm-tpl-0001":
        return [], [], INTERVAL_MS, INTERVAL_MS, "MINUTES", 60

    if unit in ("HOURS", "DAYS"):
        # The request is honoured: regular rolled buckets of the requested unit,
        # aligned to UTC hour and day boundaries, stamped at bucket end minus
        # 1 ms. The partial bucket in progress at end comes back stamped past
        # it, one bucket past the requested end, exactly as the real servers
        # answer.
        step_ms = max(1, quantifier) * (3600000 if unit == "HOURS" else 86400000)
        first = (begin + step_ms) // step_ms
        ks = range(first, end // step_ms + 2)
        stamps = [k * step_ms - 1 for k in ks]
        data = [_value_for(key, k) for k in ks]
        return stamps, data, step_ms, step_ms, unit, 3600 if unit == "HOURS" else 86400

    if key == "disk|requests" and obj_id == "vm-0005":
        # An hourly key beside the 5-minute keys.
        pairs = _pairs(SAMPLES_1H, 3600000, key, begin, end)
        stamps, data, actual, gap = _summarize(pairs, 3600000)
        return stamps, data, actual, gap, "HOURS", 3600

    if _MIXED.get(obj_id) and key in _MIXED[obj_id]:
        boundary = _start_for(DAY_SAMPLES, INTERVAL_MS)
        hourly = [pair for pair in _pairs(SAMPLES_1H, 3600000, key, begin, end) if pair[0] < boundary]
        five = _pairs(DAY_SAMPLES, INTERVAL_MS, key, begin, end)
        stamps, data, actual, gap = _summarize(hourly + five, INTERVAL_MS)
        # The modal spacing of the returned samples is what is reported: 5 minutes when both parts
        # are in the window, 1 hour when the window sits entirely before the boundary.
        if actual >= 3600000:
            return stamps, data, actual, gap, "HOURS", 3600
        return stamps, data, actual, gap, "MINUTES", 60

    if _HOLED.get(obj_id) and key in _HOLED[obj_id]:
        hole_start = _start_for(SAMPLES_5M, INTERVAL_MS) + (SAMPLES_5M // 2) * INTERVAL_MS
        pairs = [
            (stamp, value)
            for stamp, value in _pairs(SAMPLES_5M, INTERVAL_MS, key, begin, end)
            # The hole is cut by bucket start, as the estate defines it; the stamps carry the offset.
            if not hole_start < stamp - INTERVAL_MS + 1 < hole_start + HOLE_MS
        ]
        stamps, data, actual, gap = _summarize(pairs, INTERVAL_MS)
        return stamps, data, actual, gap, "MINUTES", 60

    pairs = _pairs(SAMPLES_5M, INTERVAL_MS, key, begin, end)
    if obj_id == _EDGE_CONFLICT and key == "cpu|usage_average" and begin == EDGE_SAMPLE:
        pairs = list(pairs)
        for position, (stamp, value) in enumerate(pairs):
            if stamp == EDGE_SAMPLE:
                pairs[position] = (stamp, round(value + _EDGE_CONFLICT_OFFSET, 1))
                break
    stamps, data, actual, gap = _summarize(pairs, INTERVAL_MS)
    return stamps, data, actual, gap, "MINUTES", 60


def _property_value(obj: Dict[str, Any], key: str) -> Tuple[Any, str]:
    if key == "summary|guest|fullName":
        return "Ubuntu 22.04.3 LTS", "text"
    if key == "config|hardware|numVirtualPhysDisk":
        return 2, "number"
    if key == "summary|hostname":
        return f"{obj['name']}.harbor.example", "text"
    if key == "summary|ipAddress":
        unit = int(obj["resourceIdentifiers"][0]["value"])
        return f"10.10.{unit // 250}.{unit % 250 + 1}", "text"
    if key == "summary|nics":
        return "", "empty"
    if key == "sys|shortVersion":
        return "9.1.0", "text"
    if key == "summary|numCpuCore":
        return 16, "number"
    if key == "summary|maxCapacity":
        return 1099511627776, "number"
    if key == "summary|protocol":
        return "NFS", "text"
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
        return "2025-11-29T06:00:00.000Z", "text"
    return "", "empty"


def _vm_ordinal(identifier: str) -> int:
    """The number in a ``vm-NNNN`` ID, or 0 for any other object."""
    match = re.fullmatch(r"vm-(\d{4})", identifier)
    return int(match.group(1)) if match else 0


#: Inventory properties the ``clustered`` estate answers for virtual machines, on top of
#: the shared catalog: the power state, the template flag and the parent host a template
#: reports when Operations relates it to no host.
_VM_INVENTORY_KEYS = ("summary|runtime|powerState", "summary|config|isTemplate", "summary|parentHost")


def _inventory_property(world: "_World", obj: Dict[str, Any], key: str) -> Optional[Tuple[Any, str]]:
    """The value of an inventory property for one object, or None when the estate does not hold it."""
    if obj["resourceKindKey"] != "VirtualMachine":
        return None
    facts = getattr(world, "vm_facts", {}).get(obj["identifier"])
    if facts is None or key not in facts:
        return None
    return facts[key], "text"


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
        self.size = "large" if counts is LARGE_COUNTS else "small"
        self.objects: List[Dict[str, Any]] = []
        self.by_id: Dict[str, Dict[str, Any]] = {}
        self.children: Dict[str, List[str]] = {}
        self.parents: Dict[str, List[str]] = {}
        self.stat_keys: Dict[str, List[str]] = {}
        #: Virtual machines with inventory facts beyond the shared catalog, by ID.
        self.vm_facts: Dict[str, Dict[str, str]] = {}
        #: Per-instance (wildcard) property facts: the virtual disks the first
        #: VM reports under "virtualDisk:<instance>|datastore" keys. Every
        #: other VM simply has no disks, so a wildcard unit finds some and
        #: misses others.
        self.vm_disk_facts: Dict[str, Dict[str, str]] = {
            "vm-0001": {"virtualDisk:scsi0:0|datastore": "ds-harbor-01",
                        "virtualDisk:scsi0:1|datastore": "ds-harbor-02"},
        }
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
        #: The rows ``GET /adapters`` answers, one per adapter instance, in the
        #: real shape: the id and the resourceKey, with the identifier envelope.
        self._adapter_info_rows = [
            {"collectorGroupId": f"cg-{instance['id']}",
             "collectorId": 1,
             "credentialInstanceId": instance["id"],
             "description": "Invented fixture adapter instance",
             "id": instance["id"],
             "lastCollected": EPOCH_MS,
             "lastHeartbeat": EPOCH_MS,
             "messageFromAdapterInstance": "",
             "monitoringInterval": 300,
             "numberOfMetricsCollected": 0,
             "numberOfResourcesCollected": 0,
             "resourceKey": {"name": instance["name"], "adapterKindKey": adapter,
                             "resourceIdentifiers": [],
                             "resourceKindKey": adapter + "_ADAPTER_INSTANCE"}}
            for adapter, instance in self.adapter_instances.items()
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
        reporters: Tuple[str, ...] = (),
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
            "reporters": tuple(reporters) or (self.adapter_instances[adapter]["id"],),
        }
        self.objects.append(obj)
        self.by_id[identifier] = obj
        self.children[identifier] = []
        self.parents[identifier] = list(parents)
        for parent in parents:
            if parent in self.children and identifier not in self.children[parent]:
                self.children[parent].append(identifier)
        return obj

    def _build_vsphere(self) -> None:
        counts = self.counts
        clusters = [
            self._add(
                "ClusterComputeResource",
                label,
                f"ccr-{label[-1].lower()}",
                "VMWARE",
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
            for _ in range(per_pool):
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
            if pool["identifier"] == CYCLE_POOL:
                # The volume's child list repeats the pool: a cycle the walk must end.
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


#: The vCenter instance UUIDs the ``clustered`` estate reports as ``VMEntityVCID``.
#: Invented values, stable across runs, so a test can name them.
CLUSTERED_VC_IDS = {
    "vc-harbor-01": str(uuid5(NAMESPACE_URL, "https://harbor.example/vcenters/vc-harbor-01")),
    "vc-harbor-02": str(uuid5(NAMESPACE_URL, "https://harbor.example/vcenters/vc-harbor-02")),
}


class _ClusteredWorld:
    """The ``clustered`` estate, hand-built for the headless commands.

    Two vCenters that each hold a cluster named ``Quay-A``, hosts, VMs including one
    powered off, one host and one datastore shared by two clusters, a vSAN cluster
    object under a second adapter kind, and templates Operations relates to no host:
    they answer only the ``summary|parentHost`` and ``summary|config|isTemplate``
    properties. Every VMWARE object carries the ``VMEntityVCID`` and
    ``VMEntityObjectID`` resource identifiers. The same interface as ``_World``; no
    storage source.
    """

    size = "clustered"

    def __init__(self) -> None:
        self.objects: List[Dict[str, Any]] = []
        self.by_id: Dict[str, Dict[str, Any]] = {}
        self.vm_disk_facts: Dict[str, Dict[str, str]] = {
            # One VM with two virtual disks under per-instance (wildcard) keys;
            # every other VM of the estate holds none.
            "vm-3001": {"virtualDisk:scsi0:0|datastore": "ds-harbor-31",
                        "virtualDisk:scsi0:1|datastore": "ds-harbor-32"},
        }
        self.children: Dict[str, List[str]] = {}
        self.parents: Dict[str, List[str]] = {}
        self.stat_keys: Dict[str, List[str]] = {}
        self.vm_facts: Dict[str, Dict[str, str]] = {}
        self._index = 0
        self.adapter_kinds = [
            {"key": "VMWARE", "name": "vCenter"},
            {"key": "VirtualAndPhysicalSANAdapter", "name": "vSAN"},
        ]
        self.resource_kinds = {
            "VMWARE": ["ClusterComputeResource", "HostSystem", "VirtualMachine", "Datastore",
                       "Namespace", "GuestCluster", "Pod"],
            "VirtualAndPhysicalSANAdapter": ["VirtualSANDCCluster", "VsanDisk"],
        }
        #: id -> (name, adapter kind), the instances ``GET /adapters`` and the resource
        #: rows refer to.
        self.adapter_instances = {
            "ai-0001": ("vc-harbor-01", "VMWARE"),
            "ai-0003": ("vc-harbor-02", "VMWARE"),
            "ai-0004": ("san-harbor-01", "VirtualAndPhysicalSANAdapter"),
        }
        self._adapter_rows = [
            {
                "identifier": identifier,
                "name": name,
                "adapterKindKey": adapter,
                "resourceKindKey": "SA",
                "kindName": "Adapter Instance",
                "adapterInstanceId": identifier,
                "sourceName": name,
                "sourceId": identifier,
                "dataStatus": "Data receiving",
                "resourceIdentifiers": [],
            }
            for identifier, (name, adapter) in self.adapter_instances.items()
        ]
        self._adapter_info_rows = [
            {"collectorGroupId": f"cg-{identifier}",
             "collectorId": 1,
             "credentialInstanceId": identifier,
             "description": "Invented fixture adapter instance",
             "id": identifier,
             "lastCollected": EPOCH_MS,
             "lastHeartbeat": EPOCH_MS,
             "messageFromAdapterInstance": "",
             "monitoringInterval": 300,
             "numberOfMetricsCollected": 0,
             "numberOfResourcesCollected": 0,
             "resourceKey": {"name": name, "adapterKindKey": adapter,
                             "resourceIdentifiers": [],
                             "resourceKindKey": adapter + "_ADAPTER_INSTANCE"}}
            for identifier, (name, adapter) in self.adapter_instances.items()
        ]
        self._build()

    def _add(self, kind, name, identifier, adapter, parents=(), instance="ai-0001",
             mo_id=None, vc_id=None, reporters=()) -> Dict[str, Any]:
        self._index += 1
        inst_name, inst_adapter = self.adapter_instances[instance]
        assert inst_adapter == adapter
        identifiers = [{"name": "Unit Number", "value": str(self._index), "encoded": False}]
        if vc_id:
            identifiers.append({"name": "VMEntityVCID", "value": vc_id, "encoded": False})
        if mo_id:
            identifiers.append({"name": "VMEntityObjectID", "value": mo_id, "encoded": False})
        obj = {
            "identifier": identifier,
            "name": name,
            "adapterKindKey": adapter,
            "resourceKindKey": kind,
            "kindName": _KINDEX[kind][0] if kind in _KINDEX else kind,
            "adapterInstanceId": instance,
            "sourceName": inst_name,
            "sourceId": instance,
            "dataStatus": "Data receiving",
            "resourceIdentifiers": identifiers,
            "reporters": tuple(reporters) or (instance,),
        }
        self.objects.append(obj)
        self.by_id[identifier] = obj
        self.children[identifier] = []
        self.parents[identifier] = list(parents)
        for parent in parents:
            if parent in self.children and identifier not in self.children[parent]:
                self.children[parent].append(identifier)
        return obj

    def _build(self) -> None:
        vc1 = CLUSTERED_VC_IDS["vc-harbor-01"]
        vc2 = CLUSTERED_VC_IDS["vc-harbor-02"]
        # The same cluster name under two vCenters: only the pair disambiguates.
        ccr_a = self._add("ClusterComputeResource", "Quay-A", "ccr-a", "VMWARE", mo_id="domain-c101", vc_id=vc1)
        ccr_b = self._add("ClusterComputeResource", "Quay-B", "ccr-b", "VMWARE", mo_id="domain-c102", vc_id=vc1)
        ccr_d = self._add("ClusterComputeResource", "Quay-A", "ccr-d", "VMWARE",
                          instance="ai-0003", mo_id="domain-c201", vc_id=vc2)
        # The vSAN cluster object belongs to a different adapter kind and hangs under
        # the cluster it serves.
        self._add("VirtualSANDCCluster", "vsan-harbor-01", "vsan-3001", "VirtualAndPhysicalSANAdapter",
                  parents=(ccr_a["identifier"],), instance="ai-0004")
        # One datastore shared by two clusters, one per remaining cluster. A
        # datastore hangs under its clusters and its hosts, and every VM on it
        # relates to it, exactly as the live API does; nothing hangs under a
        # datastore that a walk should follow.
        hosts = [
            self._add("HostSystem", "esx-harbor-11", "host-3001", "VMWARE", (ccr_a["identifier"],),
                      mo_id="host-301", vc_id=vc1),
            self._add("HostSystem", "esx-harbor-12", "host-3002", "VMWARE", (ccr_a["identifier"],),
                      mo_id="host-302", vc_id=vc1),
            self._add("HostSystem", "esx-harbor-13", "host-3003", "VMWARE", (ccr_b["identifier"],),
                      mo_id="host-303", vc_id=vc1),
            self._add("HostSystem", "esx-harbor-14", "host-3004", "VMWARE", (ccr_d["identifier"],),
                      instance="ai-0003", mo_id="host-304", vc_id=vc2),
        ]
        # A host shared by two clusters: Quay-A and Quay-B both walk into it and
        # its VM, so a selection holding both must never write its rows twice.
        hosts.append(self._add("HostSystem", "esx-harbor-15", "host-3005", "VMWARE",
                               (ccr_a["identifier"], ccr_b["identifier"]),
                               mo_id="host-305", vc_id=vc1))
        ds1 = self._add("Datastore", "ds-harbor-31", "ds-3001", "VMWARE",
                        parents=(ccr_a["identifier"], ccr_b["identifier"],
                                 hosts[0]["identifier"], hosts[1]["identifier"],
                                 hosts[4]["identifier"]),
                        mo_id="datastore-401", vc_id=vc1,
                        # The SAN adapter reports on the vSAN datastore too, and
                        # its status entry comes first: code that picks an entry
                        # by position instead of by adapter kind reads the wrong one.
                        reporters=("ai-0004", "ai-0001"))
        ds2 = self._add("Datastore", "ds-harbor-32", "ds-3002", "VMWARE",
                        parents=(ccr_b["identifier"], hosts[2]["identifier"]),
                        mo_id="datastore-402", vc_id=vc1)
        ds3 = self._add("Datastore", "ds-harbor-33", "ds-3003", "VMWARE",
                        parents=(ccr_d["identifier"], hosts[3]["identifier"]),
                        instance="ai-0003", mo_id="datastore-403", vc_id=vc2)
        vms = [
            ("vm-3001", "web-31", hosts[0], ds1, {"summary|runtime|powerState": "Powered On"}),
            # Powered off, but still related to its host and datastore.
            ("vm-3002", "web-32", hosts[0], ds1, {"summary|runtime|powerState": "Powered Off"}),
            ("vm-3003", "web-33", hosts[1], ds1, {"summary|runtime|powerState": "Powered On"}),
            ("vm-3004", "web-34", hosts[2], ds2, {"summary|runtime|powerState": "Powered On"}),
            ("vm-3005", "web-35", hosts[3], ds3, {"summary|runtime|powerState": "Powered On"}),
            # On the host both clusters share, on the datastore both share.
            ("vm-3006", "web-36", hosts[4], ds1, {"summary|runtime|powerState": "Powered On"}),
        ]
        for identifier, name, host, datastore, facts in vms:
            vc = vc1 if host["adapterInstanceId"] == "ai-0001" else vc2
            # The VM on the vSAN datastore is reported by the SAN adapter as
            # well, with its entry first, like the datastore itself.
            self._add("VirtualMachine", name, identifier, "VMWARE",
                      parents=(host["identifier"], datastore["identifier"]),
                      instance=host["adapterInstanceId"],
                      mo_id="vm-" + identifier.split("-")[1], vc_id=vc,
                      reporters=("ai-0004", "ai-0001") if identifier == "vm-3001" else ())
            self.vm_facts[identifier] = dict(facts)
        # The live API relates a VM to its datastore in both directions: a VM's
        # children include its datastores, and a datastore's children are the VMs
        # on it. Both exist here so a walk that follows datastore children would
        # leak the sibling cluster's VMs, exactly as the reviewer saw. A correct
        # walk stops at the datastore and never queries it.
        for identifier, name, host, datastore, facts in vms:
            self.parents[datastore["identifier"]].append(identifier)
            self.children[identifier].append(datastore["identifier"])
        # Templates: no host parent, so no relationship walk reaches them. They are
        # found by the parent-host property of the vCenter they belong to. The last one
        # names a host that is not in the estate: it must never enter the scope.
        # The first names its host in another case than the estate holds it: the
        # property comes back in whatever case the vCenter keeps, so matching is
        # case-insensitive within the vCenter.
        templates = [
            ("vm-3100", "tpl-harbor-31", "ai-0001", "ESX-HARBOR-12", "vm-531"),
            ("vm-3101", "tpl-harbor-32", "ai-0001", "esx-harbor-99", "vm-532"),
            ("vm-3102", "tpl-harbor-33", "ai-0003", "esx-harbor-14", "vm-533"),
        ]
        for identifier, name, instance, parent_host, mo_id in templates:
            vc = CLUSTERED_VC_IDS["vc-harbor-01" if instance == "ai-0001" else "vc-harbor-02"]
            self._add("VirtualMachine", name, identifier, "VMWARE", instance=instance,
                      mo_id=mo_id, vc_id=vc)
            self.vm_facts[identifier] = {
                "summary|runtime|powerState": "Powered Off",
                "summary|config|isTemplate": "true",
                "summary|parentHost": parent_host,
            }
        # An observed template: a real child of esx-harbor-13, so Quay-B's walk
        # finds it by relationship, while its parent-host property still names
        # esx-harbor-12 under Quay-A. It also hangs directly under Quay-A with
        # no host: a row attributed to Quay-A must still carry the host Quay-B
        # observed. The observed host wins over the inferred one, whatever
        # order the two clusters were selected in.
        self._add("VirtualMachine", "tpl-harbor-34", "vm-3103", "VMWARE",
                  parents=(hosts[2]["identifier"], ccr_a["identifier"]), instance="ai-0001",
                  mo_id="vm-534", vc_id=vc1)
        self.vm_facts["vm-3103"] = {
            "summary|runtime|powerState": "Powered Off",
            "summary|config|isTemplate": "true",
            "summary|parentHost": "esx-harbor-12",
        }
        # A template naming the host BOTH Quay-A and Quay-B hold: each scope
        # infers it on its own, so the provenance record must deduplicate the
        # inference instead of repeating it per scope.
        self._add("VirtualMachine", "tpl-harbor-35", "vm-3104", "VMWARE", instance="ai-0001",
                  mo_id="vm-535", vc_id=vc1)
        self.vm_facts["vm-3104"] = {
            "summary|runtime|powerState": "Powered Off",
            "summary|config|isTemplate": "true",
            "summary|parentHost": "esx-harbor-15",
        }
        # A template found by its parent-host property still relates to a
        # datastore, exactly as the live API does: the run that discovers it by
        # property must fetch its datastore links itself. The middle template
        # names an outside host and has no datastore of its own.
        for vm_id, ds in (("vm-3100", ds1), ("vm-3102", ds3)):
            self.parents[ds["identifier"]].append(vm_id)
            self.children[vm_id].append(ds["identifier"])
            self.children[ds["identifier"]].append(vm_id)
        # An other-adapter object hanging under the shared datastore, as real
        # clusters hold: a kind outside the export's kept list must never reach
        # the scope files, and the cross-check must not read it as a gap.
        self._add("VsanDisk", "vsandisk-harbor-01", "vsandisk-9001",
                  "VirtualAndPhysicalSANAdapter", parents=(ds1["identifier"],),
                  instance="ai-0004")
        # A vSAN diagnostic kind under a host the walk follows, as a real cluster
        # holds: a foreign-kind child of a WALKED object must not read as a gap.
        self._add("VsanDisk", "vsandisk-harbor-02", "vsandisk-9002",
                  "VirtualAndPhysicalSANAdapter", parents=(hosts[0]["identifier"],),
                  instance="ai-0004")
        # A supervisor cluster holds kinds BETWEEN the cluster and its Pods and
        # VMs: Namespace and GuestCluster are walked THROUGH but not kept - the
        # objects under them stay in scope, they appear in no file.
        ns = self._add("Namespace", "ns-harbor-01", "ns-3001", "VMWARE",
                       parents=(ccr_a["identifier"],))
        self._add("Pod", "pod-harbor-01", "pod-3001", "VMWARE",
                  parents=(ns["identifier"],))
        gc = self._add("GuestCluster", "gc-harbor-01", "gc-3001", "VMWARE",
                       parents=(ccr_a["identifier"],))
        self._add("VirtualMachine", "svc-harbor-31", "vm-3009", "VMWARE",
                  parents=(gc["identifier"],), mo_id="vm-309", vc_id=vc1)
        self.vm_facts["vm-3009"] = {"summary|runtime|powerState": "Powered On"}
        # A VM deleted in vCenter stays in Operations for a while: one status
        # entry, its VMWARE adapter reading NOT_EXISTING, and the properties
        # query answers no row for it. Beside it, a live VM whose VMWARE entry
        # reads NO_DATA_RECEIVING.
        gone = self._add("VirtualMachine", "web-37", "vm-3007", "VMWARE",
                         parents=(hosts[2]["identifier"],), mo_id="vm-3007", vc_id=vc1)
        gone["not_existing"] = True
        stalled = self._add("VirtualMachine", "web-38", "vm-3008", "VMWARE",
                            parents=(hosts[2]["identifier"],), mo_id="vm-3008", vc_id=vc1)
        stalled["dataStatus"] = "No data received"
        self.vm_facts["vm-3008"] = {"summary|runtime|powerState": "Powered On"}


_SMALL: Optional[_World] = None
_LARGE: Optional[_World] = None
_CLUSTERED: Optional[_ClusteredWorld] = None

#: The estate sizes ``make_server`` and ``_world`` accept.
SIZES = ("small", "large", "clustered")


def _world(size: str = "small") -> _World:
    global _SMALL, _LARGE, _CLUSTERED
    if size == "large":
        if _LARGE is None:
            _LARGE = _World(LARGE_COUNTS)
        return _LARGE
    if size == "clustered":
        if _CLUSTERED is None:
            _CLUSTERED = _ClusteredWorld()
        return _CLUSTERED
    if _SMALL is None:
        _SMALL = _World(SMALL_COUNTS)
    return _SMALL


def _object_by_id(world: _World, identifier: str) -> Optional[Dict[str, Any]]:
    return world.by_id.get(identifier)


def _resource_query_kinds(resource_query) -> List[str]:
    """The ``resourceKind`` values of a bulk request's ``resourceQuery``, in order."""
    if not isinstance(resource_query, dict):
        return []
    value = resource_query.get("resourceKind")
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


# ---------------------------------------------------------------------------
# Per-object keys
# ---------------------------------------------------------------------------


def _instances_for(obj: Dict[str, Any], base_key: str) -> List[str]:
    names = _INSTANCES.get(base_key, {})
    kind_names = names.get(obj["resourceKindKey"])
    if kind_names is None:
        return []
    ordinal = _vm_ordinal(obj["identifier"])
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
    ordinal = _vm_ordinal(identifier)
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


#: The two real server versions the metadata answers as, keys for keys: the
#: 8.18.7 response carries no ``patch`` key; the 9.1.2 one does.
_VERSIONS: Dict[str, Dict[str, Any]] = {
    "9.1.2": {
        "buildNumber": 25004417,
        "description": None,
        "humanlyReadableReleaseDate": "2025-09-15",
        "major": 9,
        "minor": 1,
        "minorMinor": 2,
        "patch": 2,
        "releaseName": "9.1.2",
        "releasedDate": EPOCH_MS - 86400000,
    },
    "8.18.7": {
        "buildNumber": 24712286,
        "description": None,
        "humanlyReadableReleaseDate": "2025-01-15",
        "major": 8,
        "minor": 18,
        "minorMinor": 7,
        "releaseName": "8.18.7",
        "releasedDate": EPOCH_MS - 86400000,
    },
}


class FixtureServer:
    """Answers the frozen call list for one invented estate. No step or timer is needed.

    ``legacy`` answers the old guessed response shapes instead of the real
    ones; ``version`` picks which real server version's metadata is answered
    (``8.18.7`` reports no ``patch`` key, ``9.1.2`` does).
    """

    def __init__(self, size: str = "small", *, uuid_ids: bool = True,
                 legacy: bool = False, version: str = "9.1.2") -> None:
        self.size = size if size in SIZES else "small"
        self.world = _world(self.size)
        self.uuid_ids = uuid_ids
        self.legacy = legacy
        self.version = version if version in _VERSIONS else "9.1.2"
        self._public_ids = {key: str(uuid5(NAMESPACE_URL, 'https://harbor.example/objects/' + key))
                            for key in [*self.world.by_id, *(r['identifier'] for r in self.world._adapter_rows)]}
        self._internal_ids = {value: key for key, value in self._public_ids.items()}
        self.history_calls = 0
        self.throttle_served = False
        # A live quirk: for a midnight-to-midnight window the server sometimes
        # answers ONE extra sample stamped end + 59999 ms, off the grid.
        self.extra_end_sample = False

    def handle(self, method: str, path: str, query: Any = None, body: Any = None) -> Any:
        """Public IDs are stable UUIDs, matching the frozen CSV schema. Named aliases
        remain available to focused fixture tests through uuid_ids=False."""
        if not self.uuid_ids:
            return self._handle(method, path, query, body)

        def translate(value, mapping):
            if isinstance(value, str):
                return mapping.get(value, value)
            if isinstance(value, list):
                return [translate(v, mapping) for v in value]
            if isinstance(value, dict):
                return {mapping.get(k, k): translate(v, mapping) for k, v in value.items()}
            return value

        path = '/'.join(self._internal_ids.get(part, part) for part in path.split('/'))
        result = self._handle(method, path, translate(query, self._internal_ids), translate(body, self._internal_ids))
        return translate(result, self._public_ids)

    def _handle(self, method: str, path: str, query: Any = None, body: Any = None) -> Any:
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
            "GET /adapters": self._adapters,
            "GET /resources": self._search,
            "GET /resources/stats": self._stats_get,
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
        if self.legacy:
            return {
                "releaseName": "9.1.0",
                "major": 9,
                "minor": 1,
                "minorMinor": 0,
                "patch": 0,
                "buildNumber": "25004417",
            }
        return dict(_VERSIONS[self.version])

    def _current_user(self, query, body):
        return {"username": "harbor-operator", "role-permissions": ["READ"]}

    def _permissions(self, query, body):
        return {"role": "ReadOnly", "role-permissions": ["READ"]}

    def _adapter_kinds(self, query, body):
        return {"adapter-kind": list(self.world.adapter_kinds)}

    def _adapters(self, query, body):
        rows = []
        for row in self.world._adapter_info_rows:
            if self.legacy:
                key = row["resourceKey"]
                rows.append({"id": row["id"],
                             "resourceKey": {"name": key["name"], "adapterKindKey": key["adapterKindKey"],
                                             "resourceKindKey": key["resourceKindKey"]}})
                continue
            entry = json.loads(json.dumps(row))
            if self.version == "8.18.7":
                # The 8.18.7 row carries no physical datacenter key; 9.1.2 does.
                entry.pop("physicalDatacenterId", None)
            else:
                entry["physicalDatacenterId"] = entry["id"]
            rows.append(entry)
        return {"adapterInstancesInfoDto": rows}

    # -- catalogues ----------------------------------------------------------

    def _kind_routes(self, path: str) -> Any:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 3 or parts[0] != "adapterkinds" or parts[2] != "resourcekinds":
            raise FixtureError(404, path)
        adapter = parts[1]
        if adapter not in self.world.resource_kinds:
            raise FixtureError(404, path)
        if len(parts) == 3:
            return self._resource_kinds(adapter)
        if len(parts) != 5 or parts[4] not in {"statkeys", "properties"}:
            raise FixtureError(404, path)
        kind = parts[3]
        catalogue = _STATKEYS if parts[4] == "statkeys" else _PROPERTIES
        attributes = catalogue.get(f"{adapter}/{kind}")
        if attributes is None:
            raise FixtureError(404, kind)
        return {"resourceTypeAttributes": [dict(entry) for entry in attributes]}

    def _resource_kinds(self, adapter: str):
        return {
            "resourceKind": [{"key": kind, "name": _KINDEX[kind][0]} for kind in self.world.resource_kinds[adapter]]
        }

    # -- resources -----------------------------------------------------------

    def _resource_routes(self, path: str, query) -> Any:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 2:
            raise FixtureError(404, path)
        identifier = parts[1]
        obj = _object_by_id(self.world, identifier)
        if obj is None:
            raise FixtureError(404, identifier)
        tail = parts[2:]
        if not tail:
            return _resource_payload(obj, legacy=self.legacy)
        if tail == ["relationships"]:
            return self._relationships(identifier, query)
        if tail == ["statkeys"]:
            # The real answer: one wrapper key, entries carry the key alone, instanced keys in full.
            return {"stat-key": [{"key": key} for key in _stat_keys_for(self.world, obj)]}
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
            # The real GET envelope carries every value as a string; the
            # numeric kind travels in the latest-property query's "data".
            rows.append({"name": entry["key"], "value": "" if value is None else str(value)})
        for key in _VM_INVENTORY_KEYS:
            found = _inventory_property(self.world, obj, key)
            if found is not None:
                rows.append({"name": key, "value": "" if found[0] is None else str(found[0])})
        # The estate's per-instance (wildcard) keys: virtual disks under
        # "virtualDisk:<instance>|datastore" for the VMs that hold any.
        for key, value in getattr(self.world, "vm_disk_facts", {}).get(obj["identifier"], {}).items():
            rows.append({"name": key, "value": "" if value is None else str(value)})
        return {"property": rows, "resourceId": obj["identifier"]}

    def _paged(self, rows: List[Any], query) -> Dict[str, Any]:
        page = int(query.get("page", 0) or 0)
        size = min(int(query.get("pageSize", 1000) or 1000), PAGE_CAP)
        window = rows[page * size : (page + 1) * size]
        return {
            "resourceList": [_resource_payload(row, legacy=self.legacy) for row in window],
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
        relation = query.get("relationshipType", "CHILD")
        if identifier == "host-0003" and relation != "PARENT":
            raise FixtureError(403, "Forbidden")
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
            # One entry per sample: the contract is {timestamp, data} scalars, not parallel arrays.
            values.extend({"timestamp": stamp, "data": value} for stamp, value in tail)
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
            if obj is None or obj.get("not_existing"):
                # A VM deleted in vCenter gets no properties row at all.
                continue
            if identifier == "host-0004":
                raise FixtureError(403, "Forbidden")
            defined = {
                entry["key"] for entry in _PROPERTIES.get(f"{obj['adapterKindKey']}/{obj['resourceKindKey']}", [])
            } | {key for key in _VM_INVENTORY_KEYS if _inventory_property(self.world, obj, key) is not None}
            found = []
            for key in keys:
                if key not in defined:
                    continue
                inventory = _inventory_property(self.world, obj, key)
                value, kind = inventory if inventory is not None else _property_value(obj, key)
                found.append((key, value, kind))
            if not found:
                continue
            if self.legacy:
                listed = []
                for key, value, kind in found:
                    sample: Dict[str, Any] = {"timestamps": [EPOCH_MS]}
                    if kind == "number":
                        sample["data"] = [value]
                    elif kind == "null":
                        sample["values"] = [None]
                    else:
                        sample["values"] = ["" if value is None else value]
                    listed.append({"key": key, "values": [sample]})
                values.append({"objectId": identifier, "property-list": listed})
                continue
            # The real answer: one entry per property with parallel timestamps. A
            # numeric property carries flat "data" floats and no "values"; a string
            # property carries "values" and no "data". A null value travels as "".
            contents = []
            for key, value, kind in found:
                entry: Dict[str, Any] = {"statKey": key, "timestamps": [EPOCH_MS]}
                if kind == "number":
                    entry["data"] = [float(value)]
                else:
                    entry["values"] = ["" if value is None else str(value)]
                contents.append(entry)
            values.append({"resourceId": identifier,
                           "property-contents": {"property-content": contents}})
        return {"values": values}

    def _stats_rows(self, ids, keys, begin, end, rollup, unit="MINUTES", quantifier=1):
        """The real history answer, shared by ``GET /resources/stats`` and the POST query."""
        values = []
        for identifier in ids:
            obj = _object_by_id(self.world, identifier)
            if obj is None:
                continue
            if identifier == "vm-0006":
                raise FixtureError(500, "Internal Server Error")
            facts = getattr(self.world, "vm_facts", {}).get(identifier)
            if facts and facts.get("summary|runtime|powerState") == "Powered Off":
                # The captured powered-off answer is a 200 with no values at all.
                continue
            available = _stat_keys_for(self.world, obj)
            stats = []
            for key in keys:
                if key not in available:
                    continue
                stamps, data, actual, _gap, unit, unit_seconds = _series(identifier, key, begin, end,
                                                                         unit, quantifier)
                if not stamps:
                    continue
                # The rolled stats report their cadence as an intervalUnit object: the
                # collected spacing counted in the reported unit, never a bare number.
                stats.append({
                    "statKey": {"key": key},
                    "timestamps": stamps,
                    "data": data,
                    "rollUpType": rollup,
                    "intervalUnit": {"intervalType": unit,
                                     "quantifier": max(1, actual // (unit_seconds * 1000))},
                })
                if (self.extra_end_sample and end - begin == 86400000
                        and begin % 86400000 == 0):
                    # The captured quirk: one stray sample past the window end,
                    # 59999 ms into the next day and off the 5-minute grid.
                    stats[-1]["timestamps"].append(end + 59999)
                    stats[-1]["data"].append(_value_for(key, end + 59999))
            if stats:
                values.append({"resourceId": identifier, "stat-list": {"stat": stats}})
        return {"values": values}

    def _stats_get(self, query, body) -> Any:
        ids = query.get("resourceId") or []
        ids = [ids] if isinstance(ids, str) else list(ids)
        keys = query.get("statKey") or []
        keys = [keys] if isinstance(keys, str) else list(keys)
        end = int(query.get("end", EPOCH_MS) or EPOCH_MS)
        begin = int(query.get("begin", end - 86400000) or end - 86400000)
        for identifier in ids:
            if _object_by_id(self.world, identifier) is None:
                # GET answers an unknown resource with 404; the POST query ignores it.
                raise FixtureError(404, f"The Resources {identifier} were not found.")
        return self._stats_rows(ids, keys, begin, end, str(query.get("rollUpType", "NONE")),
                                str(query.get("intervalType", "MINUTES") or "MINUTES"),
                                int(query.get("intervalQuantifier", 1) or 1))

    def _stats_query(self, query, body) -> Any:
        if len(body.get("resourceId") or []) > 1000:
            # The captured hard cap: 1000 resourceIds per POST query and no more.
            raise FixtureError(
                422, 'Unable to process request due to semantically erroneous data in type "resourceId".',
                None, {"moreInformation": [{"name": "Error", "value": "More than 1000 resourceId are provided."}]})
        self.history_calls += 1
        if self.history_calls == THROTTLED_CALL_INDEX and not self.throttle_served:
            self.throttle_served = True
            raise FixtureError(429, "Too Many Requests", {"Retry-After": "1"})
        end = int(body.get("end", EPOCH_MS) or EPOCH_MS)
        begin = int(body.get("begin", end - 86400000) or end - 86400000)
        return self._stats_rows(body.get("resourceId") or [], body.get("statKey") or [],
                                begin, end, body.get("rollUpType", "NONE"),
                                str(body.get("intervalType", "MINUTES") or "MINUTES"),
                                int(body.get("intervalQuantifier", 1) or 1))

    def _walk(self, root: str, upward: bool, depth: int) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        frontier = [root]
        visited = {root}
        level = 0
        while frontier and level < depth:
            nxt: List[str] = []
            for item in frontier:
                table = self.world.parents if upward else self.world.children
                for child in table.get(item, []):
                    if upward or (self.legacy and depth > 1):
                        # Upward walks and the legacy shape name the immediate
                        # related resource on every row.
                        related = [item]
                    else:
                        # A downward walk names only the requested root: the
                        # real DESCENDANT answer never repeats an immediate parent.
                        related = [root]
                    rows.append(
                        {
                            "resource": _resource_payload(_object_by_id(self.world, child), legacy=self.legacy),
                            "relatedResources": related,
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
        if relation in {"CHILD", "DESCENDANT"} and "host-0003" in requested:
            raise FixtureError(403, "Forbidden")
        deep = relation in {"DESCENDANT", "ANCESTOR"}
        depth = int(body.get("hierarchyDepth", 10) or 10) if deep else 1
        upward = relation in {"PARENT", "ANCESTOR"}
        rows: List[Dict[str, Any]] = []
        for root in requested:
            rows.extend(self._walk(root, upward, depth))
        kinds = _resource_query_kinds(body.get("resourceQuery"))
        if kinds:
            # The filter narrows what is returned, not what is followed, so it applies after the walk.
            rows = [row for row in rows if row["resource"]["resourceKey"]["resourceKindKey"] in kinds]
        page = int(query.get("page", 0) or 0)
        size = min(int(query.get("pageSize", 1000) or 1000), PAGE_CAP)
        window = rows[page * size : (page + 1) * size]
        payload: Dict[str, Any] = {
            "resourcesRelations": window,
            "pageInfo": {"page": page, "pageSize": size, "totalCount": len(rows)},
            "links": [],
        }
        if not self.legacy:
            payload["relationshipType"] = relation
        return payload


#: The wire ``resourceStatus`` each collected data state answers as.
_RESOURCE_STATUS = {"Data receiving": "DATA_RECEIVING", "No data received": "NO_DATA_RECEIVING"}


def _resource_payload(obj: Dict[str, Any], *, legacy: bool = False) -> Dict[str, Any]:
    """One resource row, in the shape the real servers answer with.

    The real row carries no top-level ``adapterInstanceId``: the reporting
    adapters live in ``resourceStatusStates``, one entry each, and the
    identifiers wear the ``identifierType`` envelope. ``legacy`` answers the
    old guessed shape instead, kept only as extra test cases.
    """
    if legacy:
        return {
            "identifier": obj["identifier"],
            "name": obj["name"],
            "resourceKey": {
                "name": obj["name"],
                "adapterKindKey": obj["adapterKindKey"],
                "resourceKindKey": obj["resourceKindKey"],
                "resourceIdentifiers": [dict(entry) for entry in obj["resourceIdentifiers"]],
            },
            "resourceStatusStates": [{"dataState": obj["dataStatus"], "inventoryState": "UNKNOWN"}],
            "adapterInstanceId": obj["adapterInstanceId"],
            "creationTime": EPOCH_MS,
        }
    reporters = obj.get("reporters") or (obj["adapterInstanceId"],)
    if obj.get("not_existing"):
        # Deleted in vCenter: one entry per reporting adapter, its resourceState
        # NOT_EXISTING, the resourceStatus and statusMessage keys ABSENT.
        states = [{"adapterInstanceId": instance, "resourceState": "NOT_EXISTING"}
                  for instance in reporters]
    else:
        states = [{"adapterInstanceId": instance, "resourceState": "STARTED",
                   "resourceStatus": _RESOURCE_STATUS.get(obj["dataStatus"], "NO_DATA_RECEIVING"),
                   "statusMessage": ""}
                  for instance in reporters]
    return {
        "badges": [],
        "creationTime": EPOCH_MS,
        "dtEnabled": False,
        "identifier": obj["identifier"],
        "relatedResources": [],
        "resourceHealth": "GREEN",
        "resourceHealthValue": 1.0,
        "resourceKey": {
            "adapterKindKey": obj["adapterKindKey"],
            "name": obj["name"],
            "resourceIdentifiers": [
                {"identifierType": {"dataType": "STRING", "isPartOfUniqueness": False, "name": entry["name"]},
                 "value": entry["value"]}
                for entry in obj["resourceIdentifiers"]
            ],
            "resourceKindKey": obj["resourceKindKey"],
        },
        "resourceStatusStates": states,
    }


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def make_server(size: str = "small", *, uuid_ids: bool = True,
                legacy: bool = False, version: str = "9.1.2") -> FixtureServer:
    """Return a fixture server for one invented estate: ``small``, ``large`` or ``clustered``."""
    return FixtureServer(size, uuid_ids=uuid_ids, legacy=legacy, version=version)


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
        "size": getattr(world, "size", "small"),
        "objects": len(world.objects),
        "adapter_instances": [
            {"id": row["identifier"], "name": row["name"], "adapter_kind": row["adapterKindKey"]}
            for row in world._adapter_rows
        ],
        "by_kind": by_kind,
        # Only the awkward cases this estate actually holds.
        "quirks": {key: text for key, text in QUIRKS.items() if key in world.by_id},
    }
