"""Stream an Operations Inventory Explorer export to disk and package it.

Rows go to ``<stem>.incomplete/`` as they arrive. ``finish`` turns that folder into the
deliverable: a plain ``metrics.csv`` when one file is enough, otherwise a ZIP holding the
CSVs and a ``README.txt`` (and ``manifest.json`` when asked for). A run that did not
finish cleanly is never named like one that did: the ZIP is ``<stem>-PARTIAL.zip`` or
``<stem>-CANCELLED.zip``, its read-me and ZIP comment say so on the first line, and
``coverage.csv`` carries the object and field pairs that were not returned.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import oie_contract as c
from .oie_csv import GAP_OUTCOMES, WRITABLE_FILES, TableWriter, format_timestamp
from .version import __version__

INCOMPLETE_SUFFIX = ".incomplete"
_SECRET_WORDS = re.compile(r"password|passwd|token|secret|credential|authorization|api[_-]?key|cookie", re.I)
_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]*")

_FILE_PURPOSE = {
    "metrics.csv": "One row per returned metric sample.",
    "properties.csv": "One row per requested property that the object has.",
    "objects.csv": "One row per exported object.",
    "relationships.csv": "One row per observed parent-to-child link between exported objects.",
    "roots.csv": "One row per root and exported object. Paths through omitted kinds appear only here.",
    "coverage.csv": "One row per requested object and field pair, with its outcome.",
}

_SPELLED = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def count_phrase(count: int, singular: str, plural: Optional[str] = None) -> str:
    """Spell out one to nine and use digits from 10 up, with the noun in agreement."""
    noun = singular if count == 1 else (plural or singular + "s")
    number = _SPELLED[count] if 0 <= count <= 9 else f"{count:,}".replace(",", "")
    return f"{number} {noun}"


@dataclass
class ExportResult:
    status: str
    path: str
    files: Dict[str, Dict[str, Any]]
    outcomes: Dict[str, int]
    packaged: bool
    recovery_path: str = ""


@dataclass
class _Tally:
    passes: Set[int] = field(default_factory=set)
    outcomes: Dict[str, int] = field(default_factory=dict)


def _walk_for_secrets(value: Any, path: str = "run_info") -> None:
    if isinstance(value, dict):
        for key, inner in value.items():
            if _SECRET_WORDS.search(str(key)):
                raise ValueError(f"{path}.{key}: credentials and tokens never go in an export")
            _walk_for_secrets(inner, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, inner in enumerate(value):
            _walk_for_secrets(inner, f"{path}[{index}]")


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


class ExportWriter:
    """Streaming writer for one export.

    ``files`` names the data files this export carries; ``coverage.csv`` is always kept.
    A plain single ``metrics.csv`` results only when ``files`` is just ``metrics.csv``,
    the export is not expanded, not share-safe, has no manifest, and finishes COMPLETE.
    """

    def __init__(
        self,
        directory: str,
        stem: str,
        *,
        files: List[str],
        expanded: bool = False,
        share_safe: bool = False,
        manifest: bool = False,
        run_info: Optional[Dict[str, Any]] = None,
        failed_relationship_queries: Optional[List[str]] = None,
        work_parent: Optional[str] = None,
    ):
        if not _STEM.fullmatch(stem):
            raise ValueError(f"stem {stem!r}: use letters, digits, dot, dash, underscore and space only")
        unknown = [name for name in files if name not in WRITABLE_FILES or name == "coverage.csv"]
        if unknown or not files:
            raise ValueError("files: name one or more supported data CSV files")
        _walk_for_secrets(run_info or {})
        json.dumps(run_info or {}, ensure_ascii=False, allow_nan=False)
        self.directory = directory
        self.stem = stem
        self.share_safe = share_safe
        self.manifest = manifest
        self.expanded = expanded
        self.scope_status = "COMPLETE"
        self.omitted_kinds: List[str] = []
        self.run_info = dict(run_info or {})
        self.failed_relationship_queries = [_one_line(q) for q in (failed_relationship_queries or [])]
        self.started_at = datetime.now(timezone.utc)
        self.work_dir = os.path.join(work_parent or directory, stem + INCOMPLETE_SUFFIX)
        self.simple = list(files) == ["metrics.csv"] and not (expanded or share_safe or manifest)
        self._files = list(dict.fromkeys(list(files) + ["coverage.csv"]))
        self._tally = _Tally()
        self._latest: Dict[Tuple[str, str, str], Tuple[int, str]] = {}
        self._done = False
        self.stopped_because = ""
        os.makedirs(directory, exist_ok=True)
        for status in c.OIE_EXPORT_STATUSES:
            self._refuse_existing(self._final_path(status))
        if os.path.exists(self.work_dir):
            raise FileExistsError(f"{self.work_dir} exists: an earlier export was left unfinished")
        os.mkdir(self.work_dir)
        with open(os.path.join(self.work_dir, "README.txt"), "w", encoding="utf-8") as handle:
            handle.write(f"{c.OIE_CSV_SCHEMA} NOT FINISHED\n")
        self._tables: Dict[str, TableWriter] = {}
        try:
            for name in self._files:
                self._tables[name] = TableWriter(name, os.path.join(self.work_dir, name))
        except BaseException:
            self.close_tables()
            raise

    # -- rows ---------------------------------------------------------------

    def _table(self, name: str) -> TableWriter:
        if self._done:
            raise RuntimeError("the export is finished")
        table = self._tables.get(name)
        if table is None:
            raise ValueError(f"{name} is not part of this export")
        return table

    def metric(self, **row: Any) -> None:
        self._table("metrics.csv").write(**row)
        self._tally.passes.add(int(row["pass"]))

    def property(self, **row: Any) -> None:
        self._table("properties.csv").write(**row)
        self._tally.passes.add(int(row["pass"]))

    def scope(self, status: str, details: List[str], omitted_kinds: Sequence[str] = ()) -> None:
        """Record an incomplete resolution so its output cannot claim COMPLETE, and the
        kinds the walk passed through without exporting."""
        if self._done:
            raise RuntimeError("the export is finished")
        if status not in c.OIE_EXPORT_STATUSES:
            raise ValueError("scope: unsupported status")
        self.scope_status = status
        self.failed_relationship_queries = [_one_line(detail) for detail in details]
        self.omitted_kinds = [_one_line(item) for item in omitted_kinds]

    def relationship(self, **row: Any) -> None:
        self._table("relationships.csv").write(**row)

    def root(self, **row: Any) -> None:
        self._table("roots.csv").write(**row)

    def object(self, **row: Any) -> None:
        if self.share_safe and row.get("identifiers") not in (None, ""):
            raise ValueError("objects.csv identifiers: left out of a share-safe export")
        self._table("objects.csv").write(**row)

    def coverage(self, **row: Any) -> None:
        cells = self._table("coverage.csv").write(**row)
        outcome = cells["outcome"]
        self._tally.outcomes[outcome] = self._tally.outcomes.get(outcome, 0) + 1
        number = int(cells["pass"])
        self._tally.passes.add(number)
        pair = (cells["object_id"], cells["field_type"], cells["field_key"])
        earlier = self._latest.get(pair)
        if earlier is None or number >= earlier[0]:
            self._latest[pair] = (number, outcome)

    def append_table(self, file_name: str, path: str, rows: int, sha256: str, check=lambda: None) -> None:
        """Import a closed, hashed observation fragment from the scale runner."""
        if file_name not in ("metrics.csv", "properties.csv"):
            raise ValueError("Only observation fragments can be imported")
        self._table(file_name).append_table(path, rows, sha256, check)

    def _current_outcomes(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for _, outcome in self._latest.values():
            counts[outcome] = counts.get(outcome, 0) + 1
        return counts

    # -- finishing ----------------------------------------------------------

    def close_tables(self) -> Dict[str, str]:
        return {name: table.close() for name, table in self._tables.items()}

    def __enter__(self) -> "ExportWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        # Leave the .incomplete folder in place: an unfinished run must look unfinished.
        if not self._done:
            self.close_tables()

    def finish(self, status: str, stopped_because: str = "", *, check=lambda: None) -> ExportResult:
        """Close the files and produce the deliverable. ``status`` is one of
        ``COMPLETE``, ``PARTIAL`` or ``CANCELLED``. ``stopped_because`` is a short reason,
        such as ``the session expired``, written to the read-me and manifest."""
        if self._done:
            raise RuntimeError("the export is finished")
        if status not in c.OIE_EXPORT_STATUSES:
            raise ValueError(f"status: expected one of {'|'.join(c.OIE_EXPORT_STATUSES)}, found {status!r}")
        outcomes = self._tally.outcomes
        current = self._current_outcomes()
        gaps = sum(current.get(name, 0) for name in GAP_OUTCOMES)
        if status == "COMPLETE" and self.scope_status != "COMPLETE":
            raise ValueError("COMPLETE: scope resolution is incomplete")
        if self.scope_status == "CANCELLED" and status != "CANCELLED":
            raise ValueError("CANCELLED: scope resolution was cancelled")
        if status == "COMPLETE" and gaps:
            raise ValueError("COMPLETE: a pair in coverage.csv still has outcome failed, denied or cancelled in its latest pass")
        if status == "PARTIAL" and not gaps and self.scope_status == "COMPLETE":
            raise ValueError("PARTIAL: no pair in coverage.csv has outcome failed, denied or cancelled in its latest pass")
        if status == "CANCELLED" and not current.get("cancelled") and self.scope_status != "CANCELLED":
            raise ValueError("CANCELLED: no pair in coverage.csv has outcome cancelled in its latest pass")

        check()
        self.stopped_because = _one_line(stopped_because)
        final = self._final_path(status)
        self._refuse_existing(final)
        hashes = self.close_tables()
        self._done = True
        finished_at = datetime.now(timezone.utc)
        info = {
            name: {"rows": self._tables[name].rows, "sha256": hashes[name]} for name in self._files
        }

        if self.simple and status == "COMPLETE":
            self._publish(os.path.join(self.work_dir, "metrics.csv"), final)
            shutil.rmtree(self.work_dir)
            info = {"metrics.csv": info["metrics.csv"]}
            return ExportResult(status, final, info, dict(outcomes), False)

        staging = os.path.join(self.work_dir, "package.zip")
        readme = self._readme(status, info)
        manifest = self._manifest(status, info, finished_at) if self.manifest else None
        stamp = finished_at.timetuple()[:6]
        try:
            with zipfile.ZipFile(staging, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.comment = f"{c.OIE_CSV_SCHEMA} NOT FINISHED".encode("ascii")
                archive.writestr(zipfile.ZipInfo("README.txt", stamp), readme, zipfile.ZIP_DEFLATED)
                for name in self._files:
                    with open(os.path.join(self.work_dir, name), "rb") as source, archive.open(name, "w", force_zip64=True) as target:
                        while data := source.read(1 << 16):
                            check()
                            target.write(data)
                check()
                if manifest is not None:
                    archive.writestr(zipfile.ZipInfo("manifest.json", stamp), manifest, zipfile.ZIP_DEFLATED)
                archive.comment = f"{c.OIE_CSV_SCHEMA} {status}".encode("ascii")
        except BaseException:
            if os.path.lexists(staging):
                os.remove(staging)
            raise
        self._publish(staging, final)
        shutil.rmtree(self.work_dir)
        return ExportResult(status, final, info, dict(outcomes), True)

    def _final_path(self, status: str) -> str:
        if self.simple and status == "COMPLETE":
            return os.path.join(self.directory, "metrics.csv")
        suffix = "" if status == "COMPLETE" else "-" + status
        return os.path.join(self.directory, f"{self.stem}{suffix}.zip")

    @staticmethod
    def _refuse_existing(path: str) -> None:
        if os.path.lexists(path):
            raise FileExistsError(f"{path} exists; an export never overwrites a file")

    @staticmethod
    def _publish(source: str, final: str) -> None:
        try:
            os.link(source, final)
        except FileExistsError:
            raise
        except OSError:
            part = final + ".part"
            created = False
            try:
                with open(source, "rb") as reader, open(part, "xb") as writer:
                    created = True
                    shutil.copyfileobj(reader, writer)
                # Exclusive create is the atomic refusal: it fails if anything,
                # including a file made since the earlier check, holds the name.
                os.close(os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
                os.replace(part, final)
            except BaseException:
                if created and os.path.lexists(part):
                    os.unlink(part)
                raise
        os.unlink(source)

    # -- read-me and manifest -----------------------------------------------

    def _status_lines(self, status: str) -> List[str]:
        outcomes = self._current_outcomes()
        if status == "COMPLETE":
            return [
                "Every requested object and field pair was fetched.",
                "Complete means complete against the requested export. coverage.csv lists the outcome "
                "of each pair, including pairs that returned no samples or do not exist on the object.",
            ]
        missing = sum(outcomes.get(name, 0) for name in GAP_OUTCOMES)
        if not missing and self.scope_status != "COMPLETE":
            return ["Scope resolution is incomplete. Totals computed from these files are lower bounds."]
        pairs = count_phrase(missing, "object and field pair")
        pairs = pairs[0].upper() + pairs[1:]
        word = "Cancelled export" if status == "CANCELLED" else "Partial export"
        lines = [
            f"{word}. {pairs} {'is' if missing == 1 else 'are'} missing from the files.",
            "Filter coverage.csv on outcome failed, denied or cancelled in the latest pass of each pair to list them. "
            "Totals computed from these files are lower bounds.",
        ]
        if self.stopped_because:
            lines.insert(1, f"Stopped because {self.stopped_because}.")
        return lines

    def _readme(self, status: str, info: Dict[str, Dict[str, Any]]) -> str:
        lines = [f"{c.OIE_CSV_SCHEMA} {status}"]
        if self.failed_relationship_queries:
            lines.append("Not in scope: " + "; ".join(self.failed_relationship_queries))
        lines.append("")
        lines.append("Status")
        lines.extend(self._status_lines(status))
        if status != "COMPLETE" and self.run_info.get("recovery_directory"):
            lines.append("Working files: " + self.run_info["recovery_directory"])
            lines.append("Keep these files to resume. They can be removed when you no longer need to resume.")
        lines.append("")
        lines.append("Files")
        for name in self._files:
            lines.append(f"{name}: {_FILE_PURPOSE[name]} {count_phrase(info[name]['rows'], 'row')}.")
        if self.manifest:
            lines.append("manifest.json: Export details and the SHA-256 of each file.")
        if self.omitted_kinds:
            lines.append("")
            lines.append("Traversed but not exported")
            lines.append("The walk passed through these kinds (kind at depth: objects) and left them out of "
                         "every file. Objects reached only through them have via_unexported 1 in roots.csv.")
            lines.extend(self.omitted_kinds)
        lines.append("")
        lines.append("Joins")
        lines.append("object_id is the join key in every file.")
        if "objects.csv" in self._files:
            lines.append("Join metrics.csv or properties.csv to objects.csv on object_id for name and kind.")
        lines.append("Filter coverage.csv to outcome <> 'returned' in the latest pass of each pair to see what is missing before trusting a total.")
        lines.append("")
        lines.append("Format")
        lines.append("UTF-8, comma separated, one header row, line ends are \\n.")
        lines.append("Timestamps are UTC with milliseconds, for example 2026-11-30T13:55:00.000Z.")
        lines.append("A time range includes its start and excludes its end.")
        lines.append("An empty cell means no value. A missing sample is a missing row, never a zero.")
        lines.append("")
        lines.append("Spreadsheet safety")
        lines.append(
            "A text value set in the source system that starts with =, +, -, @, a tab or a carriage "
            "return is written with a leading apostrophe. Keys, IDs, numbers and timestamps are not changed."
        )
        if self.share_safe:
            lines.append("")
            lines.append("Share-safe")
            lines.append(
                "Object names, source names and source IDs are pseudonyms, the same in every file. "
                "identifiers are left out. Free-text values are not replaced and still need review."
            )
        lines.append("")
        return "\n".join(lines)

    def _manifest(self, status: str, info: Dict[str, Dict[str, Any]], finished_at: datetime) -> str:
        document: Dict[str, Any] = {
            "schema": c.OIE_CSV_SCHEMA,
            "app_version": __version__,
            "status": status,
            "started_at": format_timestamp(self.started_at),
            "finished_at": format_timestamp(finished_at),
            "identifiers": "share_safe" if self.share_safe else "vcf_operations",
            "failed_relationship_queries": self.failed_relationship_queries,
            "passes": sorted(self._tally.passes),
            "coverage_outcomes": dict(sorted(self._tally.outcomes.items())),
            "files": info,
        }
        if self.stopped_because:
            document["stopped_because"] = self.stopped_because
        for key, value in self.run_info.items():
            document.setdefault(key, value)
        return json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


__all__ = ["ExportWriter", "ExportResult", "count_phrase"]
