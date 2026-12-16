"""Row formatting, validation and streaming table writers for the OIE CSV files.

Every rule here comes from ``docs/oie-csv-schema-guide.md`` through the lists in
``oie_contract``: column order, enum values, spreadsheet-safe columns. A table writes
rows to disk as they arrive, so memory stays flat however many rows pass through.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, BinaryIO, Dict, List, Mapping, Optional, Tuple

from . import oie_contract as c

#: First characters that make a spreadsheet read a cell as a formula.
FORMULA_LEADERS = ("=", "+", "-", "@", "\t", "\r")

#: A text that is a plain number: optional leading minus, digits, optional
#: ``.digits``, optional exponent. A spreadsheet reads it as a number either
#: way, so the formula guard stands down for it (the live "-1.0" bug).
_PLAIN_NUMBER = re.compile(r"-?\d+(\.\d+)?([eE][+-]?\d+)?", re.ASCII)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", re.ASCII)
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", re.ASCII)
_NUMBER = re.compile(r"-?\d+(\.\d+)?", re.ASCII)
_POSITIVE_INT = re.compile(r"[1-9]\d*", re.ASCII)
_COUNT = re.compile(r"\d+", re.ASCII)
_NEEDS_QUOTES = re.compile(r'[",\r\n]')

FLUSH_BYTES = 1 << 16


# ---------------------------------------------------------------------------
# Value formatting
# ---------------------------------------------------------------------------


def format_timestamp(value: Any) -> str:
    """RFC 3339 UTC with milliseconds and ``Z``.

    Accepts an aware datetime, integer epoch milliseconds, or a string already in the
    file form. A naive datetime is refused because it has no zone to convert from.
    """
    if isinstance(value, bool):
        raise TypeError("timestamp: a boolean is not a time")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("timestamp: a datetime without a time zone cannot be written as UTC")
        moment = value.astimezone(timezone.utc)
    elif isinstance(value, int):
        moment = _EPOCH + timedelta(milliseconds=value)
    elif isinstance(value, str):
        if not _TIMESTAMP.fullmatch(value):
            raise ValueError(f"timestamp: expected RFC 3339 UTC with milliseconds and Z, found {value!r}")
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
        return value
    else:
        raise TypeError(f"timestamp: expected a datetime, epoch milliseconds or a string, found {type(value).__name__}")
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond // 1000:03d}Z"


def format_number(value: Any) -> str:
    """Invariant decimal: ``.`` separator, no grouping, no exponent, full precision."""
    if isinstance(value, bool):
        raise TypeError("number: a boolean is not a number")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("number: NaN and infinity are not values; leave the sample out instead")
        return format(Decimal(repr(value)), "f")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("number: NaN and infinity are not values; leave the sample out instead")
        return format(value, "f")
    raise TypeError(f"number: expected a number, found {type(value).__name__}")


def guard_text(text: str) -> str:
    """Prefix an apostrophe when a spreadsheet would read the text as a formula.

    A text that is a plain number keeps its leading minus: the spreadsheet
    reads ``-1.0`` as the number it is, not as a formula.
    """
    if text and text[0] in FORMULA_LEADERS and not _PLAIN_NUMBER.fullmatch(text):
        return "'" + text
    return text


def encode_field(text: str) -> str:
    """RFC 4180 quoting, plus a quote for a leading or trailing space."""
    if text and (_NEEDS_QUOTES.search(text) or text[0] == " " or text[-1] == " "):
        return '"' + text.replace('"', '""') + '"'
    return text


def compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def classify_property_value(value: Any) -> Tuple[str, str]:
    """Return ``(value_kind, text)``; ``None`` is ``null`` and ``""`` is ``empty``."""
    if value is None:
        return "null", ""
    if isinstance(value, str):
        return ("empty", "") if value == "" else ("text", value)
    if isinstance(value, bool):
        return "json", compact_json(value)
    if isinstance(value, (int, float, Decimal)):
        return "number", format_number(value)
    return "json", compact_json(value)


# ---------------------------------------------------------------------------
# Column specs: one table drives formatting and validation
# ---------------------------------------------------------------------------

# kind, required
Spec = Tuple[str, bool]

COLUMN_SPECS: Dict[str, Dict[str, Spec]] = {
    "metrics.csv": {
        "pass": ("pass", True),
        "object_id": ("uuid", True),
        "stat_key": ("key", True),
        "base_key": ("key", True),
        "instance": ("text", False),
        "timestamp": ("ts", True),
        "value": ("num", True),
        "unit": ("text", False),
        "rollup": ("enum:rollup", True),
        "interval_seconds": ("count", False),
        "conflict": ("flag", False),
    },
    "properties.csv": {
        "pass": ("pass", True),
        "object_id": ("uuid", True),
        "property_key": ("key", True),
        "value": ("property_value", False),
        "value_kind": ("enum:value_kind", True),
        "source_type": ("text", False),
        "observed_at": ("ts", True),
        "source_timestamp": ("ts", False),
    },
    "objects.csv": {
        "object_id": ("uuid", True),
        "name": ("text", False),
        "kind_key": ("key", True),
        "kind_name": ("text", False),
        "adapter_kind_key": ("key", True),
        "source_id": ("text", False),
        "source_name": ("text", False),
        "selected_as": ("enum:selected_as", True),
        "identifiers": ("json", False),
        "data_status": ("text", False),
    },
    "relationships.csv": {
        "parent_id": ("uuid", True),
        "child_id": ("uuid", True),
        "observed_at": ("ts", True),
    },
    "roots.csv": {
        "root_id": ("uuid", True),
        "object_id": ("uuid", True),
        "depth": ("count", True),
        "via_unexported": ("flag", True),
    },
    "coverage.csv": {
        "pass": ("pass", True),
        "object_id": ("uuid", True),
        "field_type": ("enum:field_type", True),
        "field_key": ("key", True),
        "outcome": ("enum:outcome", True),
        "samples": ("count", False),
        "first_timestamp": ("ts", False),
        "last_timestamp": ("ts", False),
        "requested_rollup": ("enum:rollup", False),
        "requested_interval_seconds": ("count", False),
        "actual_interval_seconds": ("count", False),
        "largest_gap_seconds": ("count", False),
        "conflicts": ("count", False),
        "detail": ("text", False),
    },
    "vm-crosswalk.csv": {
        "vcenter_name": ("text", False),
        "cluster_name": ("text", False),
        "host_name": ("text", False),
        "vm_name": ("text", False),
        "vm_resource_id": ("uuid", True),
        "vm_object_id": ("text", False),
        "power_state": ("text", False),
        "is_template": ("flag", True),
        "datastores": ("json", False),
    },
}

_ENUMS: Dict[str, List[str]] = {
    "rollup": c.OIE_ROLLUP_VALUES,
    "value_kind": c.OIE_VALUE_KIND_VALUES,
    "selected_as": c.OIE_SELECTED_AS_VALUES,
    "field_type": c.OIE_FIELD_TYPE_VALUES,
    "outcome": c.OIE_COVERAGE_OUTCOME_VALUES,
}

#: Files this module writes.
WRITABLE_FILES: List[str] = list(COLUMN_SPECS)

#: Coverage outcomes that mean part of the requested export is not in the files.
GAP_OUTCOMES = ("failed", "denied", "cancelled")


def _guarded(file_name: str, column: str) -> bool:
    return column in c.OIE_SPREADSHEET_SAFE_COLUMNS.get(file_name, [])


def _format_cell(file_name: str, column: str, kind: str, value: Any, row: Mapping[str, Any]) -> str:
    """Format one non-missing value for ``column``; the caller handles ``None``."""
    if kind == "pass":
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{file_name} {column}: expected an integer of 1 or more, found {value!r}")
        return str(value)
    if kind == "count":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{file_name} {column}: expected a whole number of 0 or more, found {value!r}")
        return str(value)
    if kind == "flag":
        if value in (0, 1, True, False) and not isinstance(value, str):
            return str(int(value))
        raise ValueError(f"{file_name} {column}: expected 0 or 1, found {value!r}")
    if kind == "uuid":
        if not isinstance(value, str) or not _UUID.fullmatch(value):
            raise ValueError(f"{file_name} {column}: expected a UUID, found {value!r}")
        return value
    if kind == "ts":
        return format_timestamp(value)
    if kind == "num":
        return format_number(value)
    if kind.startswith("enum:"):
        allowed = _ENUMS[kind[5:]]
        if value not in allowed:
            raise ValueError(f"{file_name} {column}: expected one of {'|'.join(allowed)}, found {value!r}")
        return value
    if kind == "json":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                raise ValueError(f"{file_name} {column}: expected JSON, found {value!r}") from None
        text = compact_json(value)
        return guard_text(text) if _guarded(file_name, column) else text
    if kind in ("key", "text"):
        if not isinstance(value, str):
            raise TypeError(f"{file_name} {column}: expected text, found {type(value).__name__}")
        if "\x00" in value:
            raise ValueError(f"{file_name} {column}: text holds a NUL character")
        if kind == "key" and value == "":
            raise ValueError(f"{file_name} {column}: a key cannot be empty")
        if _guarded(file_name, column):
            return guard_text(value)
        if value.startswith(FORMULA_LEADERS) or value.lstrip().startswith(FORMULA_LEADERS):
            raise ValueError(f"{file_name} {column}: cannot export text starting with a spreadsheet formula character")
        return value
    raise AssertionError(f"unhandled column kind {kind}")


def format_row(file_name: str, row: Mapping[str, Any]) -> List[str]:
    """Return the cells of ``row`` in the file's column order, validated and guarded."""
    specs = COLUMN_SPECS[file_name]
    unknown = [key for key in row if key not in specs]
    if unknown:
        raise ValueError(f"{file_name}: columns not in {c.OIE_CSV_SCHEMA}: {', '.join(unknown)}")

    cells: List[str] = []
    if file_name == "properties.csv":
        if "value_kind" in row:
            raise ValueError("properties.csv value_kind: set by the writer from the value, not passed in")
        kind, text = classify_property_value(row.get("value"))
        if "\x00" in text:
            raise ValueError("properties.csv value: text holds a NUL character")
        row = dict(row, value=text, value_kind=kind)
    for column in c.OIE_CSV_COLUMNS[file_name]:
        kind_name, required = specs[column]
        value = row.get(column)
        if value is None:
            if column == "conflict":
                cells.append("0")
                continue
            if column == "conflicts" and file_name == "coverage.csv":
                # A property row leaves every metric-only column empty; the
                # fill applies to metric rows only.
                cells.append("" if row.get("field_type") == "property" else "0")
                continue
            if required:
                raise ValueError(f"{file_name} {column}: required value missing")
            cells.append("")
            continue
        if kind_name == "property_value":
            cells.append("" if value == "" else _property_cell(row, value))
            continue
        cells.append(_format_cell(file_name, column, kind_name, value, row))
    _check_row(file_name, dict(zip(c.OIE_CSV_COLUMNS[file_name], cells)))
    return cells


def _property_cell(row: Mapping[str, Any], text: str) -> str:
    # ``value`` is already text here; a number is exact and never guarded.
    if row.get("value_kind") in c.OIE_SPREADSHEET_UNGUARDED_VALUE_KINDS:
        return text
    return guard_text(text)


def _check_row(file_name: str, cells: Mapping[str, str]) -> None:
    """Rules that span columns."""
    if file_name == "metrics.csv" and cells["rollup"] == "NONE" and cells["interval_seconds"]:
        raise ValueError("metrics.csv interval_seconds: expected empty when rollup is NONE")
    if file_name == "coverage.csv":
        if cells["field_type"] == "property":
            for column in (
                "samples",
                "first_timestamp",
                "last_timestamp",
                "requested_rollup",
                "requested_interval_seconds",
                "actual_interval_seconds",
                "largest_gap_seconds",
                "conflicts",
            ):
                if cells[column]:
                    raise ValueError(f"coverage.csv {column}: expected empty on a property row")
        first, last = cells["first_timestamp"], cells["last_timestamp"]
        if first and last and first > last:
            raise ValueError("coverage.csv: first_timestamp is after last_timestamp")


def encode_row(cells: List[str]) -> str:
    return ",".join(encode_field(cell) for cell in cells) + "\n"


# ---------------------------------------------------------------------------
# Streaming table writer
# ---------------------------------------------------------------------------


class TableWriter:
    """Append rows to one CSV on disk, counting rows and hashing the bytes as it goes."""

    def __init__(self, file_name: str, path: str):
        if file_name not in COLUMN_SPECS:
            raise ValueError(f"{file_name}: not a file this writer produces")
        self.file_name = file_name
        self.path = path
        self.rows = 0
        self._sha = hashlib.sha256()
        self._buffer: List[bytes] = []
        self._buffered = 0
        self._handle: Optional[BinaryIO] = open(path, "wb")
        self._emit(encode_row(c.OIE_CSV_COLUMNS[file_name]))

    def write(self, **row: Any) -> Dict[str, str]:
        """Validate and write one row; returns the written cells by column."""
        cells = format_row(self.file_name, row)
        self._emit(encode_row(cells))
        self.rows += 1
        return dict(zip(c.OIE_CSV_COLUMNS[self.file_name], cells))

    def append_table(self, path: str, rows: int, sha256: str, check=lambda: None) -> None:
        """Copy a closed TableWriter fragment without reformatting guarded text.

        A changed or truncated fragment aborts publication; memory is bounded
        by the copy buffer. The producer supplies its row count and digest.
        """
        if self._handle is None:
            raise RuntimeError("the table is closed")
        self._flush()
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            header = source.readline()
            if header != encode_row(c.OIE_CSV_COLUMNS[self.file_name]).encode("utf-8"):
                raise ValueError("Fragment header does not match the output table")
            digest.update(header)
            while data := source.read(1 << 16):
                check()
                digest.update(data)
                self._handle.write(data)
                self._sha.update(data)
        if digest.hexdigest() != sha256:
            raise ValueError("Export fragment changed; export NOT FINISHED")
        self.rows += rows

    def _emit(self, line: str) -> None:
        data = line.encode("utf-8")
        self._buffer.append(data)
        self._buffered += len(data)
        if self._buffered >= FLUSH_BYTES:
            self._flush()

    def _flush(self) -> None:
        if self._buffer and self._handle is not None:
            data = b"".join(self._buffer)
            self._handle.write(data)
            self._sha.update(data)
            self._buffer = []
            self._buffered = 0

    def close(self) -> str:
        """Flush and close; returns the SHA-256 of the file.

        The handle closes even when the flush raises: cleanup must always be
        able to delete the file, which Windows forbids while a handle is open.
        """
        if self._handle is not None:
            try:
                self._flush()
            finally:
                self._handle.close()
                self._handle = None
        return self._sha.hexdigest()


# ---------------------------------------------------------------------------
# Validation of a written file against the guide
# ---------------------------------------------------------------------------


def _check_cell(file_name: str, column: str, kind: str, text: str, cells: Mapping[str, str]) -> Optional[str]:
    if text == "":
        return None
    if kind == "pass":
        return None if _POSITIVE_INT.fullmatch(text) else "expected an integer of 1 or more"
    if kind == "count":
        return None if _COUNT.fullmatch(text) else "expected a whole number of 0 or more"
    if kind == "flag":
        return None if text in c.OIE_FLAG_VALUES else "expected 0 or 1"
    if kind == "uuid":
        return None if _UUID.fullmatch(text) else "expected a UUID"
    if kind == "ts":
        if not _TIMESTAMP.fullmatch(text):
            return "expected RFC 3339 UTC with milliseconds and Z"
        try:
            datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            return "not a real date and time"
        return None
    if kind == "num":
        return None if _NUMBER.fullmatch(text) else "expected an invariant decimal"
    if kind.startswith("enum:"):
        allowed = _ENUMS[kind[5:]]
        return None if text in allowed else f"expected one of {'|'.join(allowed)}"
    if kind == "json":
        stripped = text[1:] if text.startswith("'") else text
        try:
            json.loads(stripped)
        except ValueError:
            return "expected JSON"
        return None
    if kind == "property_value":
        value_kind = cells.get("value_kind", "")
        if value_kind in ("empty", "null"):
            return "expected empty for this value_kind"
        if value_kind == "number":
            return None if _NUMBER.fullmatch(text) else "expected an invariant decimal for value_kind number"
        if value_kind == "json":
            try:
                json.loads(text)
            except ValueError:
                return "expected JSON for value_kind json"
            return None
    if kind in ("key", "text") and not _guarded(file_name, column):
        if text.startswith(FORMULA_LEADERS) or text.lstrip().startswith(FORMULA_LEADERS):
            return "cannot export text starting with a spreadsheet formula character"
    if _guarded(file_name, column) and text[0] in FORMULA_LEADERS:
        # A plain number keeps its leading minus; anything else needs the guard.
        if not _PLAIN_NUMBER.fullmatch(text):
            return "starts with a formula character and has no leading apostrophe"
    return None


def validate_csv_file(path: str, file_name: Optional[str] = None) -> int:
    """Check a written file against the schema guide. Returns the data row count.

    Raises ``ValueError`` naming the first problem found, with its line number.
    """
    import os

    name = file_name or os.path.basename(path)
    if name not in COLUMN_SPECS:
        raise ValueError(f"{name}: not a file this validator knows")
    specs = COLUMN_SPECS[name]
    columns = c.OIE_CSV_COLUMNS[name]
    with open(path, "rb") as raw:
        head = raw.read(3)
    if head == b"\xef\xbb\xbf":
        raise ValueError(f"{name}: starts with a byte-order mark")
    # A long property value writes fine but the csv module's default field
    # limit (128KiB) refuses to read it back. Raise the limit for this read
    # only - 4,000,000 characters at the widest four UTF-8 bytes each - and
    # restore the process default afterwards.
    limit = csv.field_size_limit()
    if limit < 16_000_000:
        csv.field_size_limit(16_000_000)
    rows = 0
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle, strict=True)
            header = next(reader, None)
            if header != columns:
                raise ValueError(f"{name}: header is {header}, expected {columns}")
            for cells in reader:
                line = reader.line_num
                if len(cells) != len(columns):
                    raise ValueError(f"{name} line {line}: {len(cells)} cells, expected {len(columns)}")
                by_column = dict(zip(columns, cells))
                for column, (kind, required) in specs.items():
                    text = by_column[column]
                    if text == "" and required:
                        raise ValueError(f"{name} line {line} {column}: required value missing")
                    problem = _check_cell(name, column, kind, text, by_column)
                    if problem:
                        raise ValueError(f"{name} line {line} {column}: {problem}")
                try:
                    _check_row(name, by_column)
                except ValueError as error:
                    raise ValueError(f"line {line}: {error}") from None
                rows += 1
    finally:
        csv.field_size_limit(limit)
    return rows

