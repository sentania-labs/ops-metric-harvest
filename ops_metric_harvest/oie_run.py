"""Bounded exports of an already reviewed set of object/field pairs.

The scope resolver owns selection. This module never expands it. A local SQLite
journal holds the frozen plan and coverage; closed CSV fragments hold observations.
Only a bounded number of pairs and one window per worker are resident. Resuming
fetches missing pairs over the original range in a new pass, retaining earlier data.
No credentials or response error bodies are persisted.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
from threading import Event
import time
from urllib.parse import quote
import zipfile

from .client import RequestCancelledError, SessionExpiredError
from .engine import Cancelled, ExportPlan, history, object_name, properties, split_key
from .oie_contract import OIE_ROLLUP_VALUES
from .oie_csv import TableWriter, classify_property_value, format_row
from .oie_export import ExportResult, ExportWriter

MISSING = ('failed', 'denied', 'cancelled')


@dataclass(frozen=True)
class RunSettings:
    concurrency: int = 4
    window_seconds: int = 86400
    attempts: int = 3
    max_backoff: float = 30

    def __post_init__(self):
        for name, low, high in [('concurrency', 1, 16), ('window_seconds', 1, 604800), ('attempts', 1, 10)]:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f'{name}: expected {low} to {high}')
        if not 0 <= self.max_backoff <= 30:
            raise ValueError('max_backoff: expected 0 to 30 seconds')


@dataclass(frozen=True)
class RunProgress:
    completed: int
    total: int
    samples: int
    retries: int
    failed: int
    empty: int
    elapsed: float
    key: str = ''
    completed_at_start: int = 0
    phase: str = 'fetch'

    @property
    def pairs_per_second(self):
        return (self.completed - self.completed_at_start) / self.elapsed if self.elapsed else 0

    @property
    def seconds_remaining(self):
        return (self.total - self.completed) / self.pairs_per_second if self.pairs_per_second and self.phase == 'fetch' else None


def estimate(plans, settings=RunSettings(), seconds_per_request=None):
    """Estimate from selected full keys and observed cadence; unknown stays unknown."""
    objects, series, props, requests, rows, unknown = set(), 0, 0, 0, 0, 0
    seen = set()
    for plan in plans:
        objects.add(plan.obj['identifier'])
        for metric in plan.metrics:
            for key in metric['keys']:
                pair = (plan.obj['identifier'], 'metric', key)
                if pair in seen:
                    continue
                seen.add(pair)
                series += 1
                requests += 1 + math.ceil((plan.end - plan.begin) / (settings.window_seconds * 1000))
                latest = metric.get('latest', {}).get(key, [])
                cadence = plan.interval * 1000 if plan.rollup != 'NONE' and plan.interval else None
                if cadence is None and len(latest) >= 2:
                    cadence = latest[-1]['timestamp'] - latest[-2]['timestamp']
                if cadence and cadence > 0:
                    rows += math.ceil((plan.end - plan.begin) / cadence)
                else:
                    unknown += 1
        for prop in plan.props:
            pair = (plan.obj['identifier'], 'property', prop['key'])
            if pair not in seen:
                seen.add(pair)
                props += 1
                requests += 1
    return {'objects': len(objects), 'series': series, 'properties': props,
            'rows': None if unknown else rows, 'known_rows': rows, 'unknown_series': unknown,
            'requests': requests,
            'seconds': requests * seconds_per_request / max(1, min(settings.concurrency, series + props))
            if seconds_per_request else None}


class _Reads:
    def __init__(self, client, settings, stop):
        self.client, self.settings, self.stop = client, settings, stop

    def _request(self, *args, **kwargs):
        return self.client._request(*args, **kwargs, stop=self.stop,
                                    attempts=self.settings.attempts, max_backoff=self.settings.max_backoff)


class ScaleRun:
    """Local run journal. Use create once; reopen the journal to resume after login.

    Each input is an ExportPlan for one object, with explicit full metric keys.
    Repeated identical pairs are deduplicated; conflicting plans are refused.
    The caller supplies a connected client for the same server on every run.
    One process may drive a journal at a time (SQLite exclusive transaction lock).
    """
    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(self.path / 'run.sqlite', timeout=0)
        self.db.row_factory = sqlite3.Row
        self.meta = json.loads(self.db.execute('SELECT value FROM meta').fetchone()[0])
        self.settings = RunSettings(**self.meta['settings'])

    @classmethod
    def create(cls, client, plans, settings=RunSettings()):
        plans = iter(plans)
        first = next(plans, None)
        if first is None:
            raise ValueError('Select at least one object and field pair.')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._ -]*', first.stem):
            raise ValueError('Invalid export name')
        for suffix in ('.zip', '-PARTIAL.zip', '-CANCELLED.zip'):
            target = Path(first.directory) / (first.stem + suffix)
            if target.exists():
                raise FileExistsError(f'{target} exists: choose another export name')
        path = Path(first.directory) / (first.stem + '.run.incomplete')
        path.mkdir(parents=True, exist_ok=False)
        try:
            return cls._build(path, client, first, plans, settings)
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise

    @classmethod
    def _build(cls, path, client, first, plans, settings):
        (path / 'README.txt').write_text('NOT FINISHED\n' + recovery_note(path) + '\n', encoding='utf-8')
        db = sqlite3.connect(path / 'run.sqlite')
        try:
            db.executescript('''
                CREATE TABLE meta(value TEXT NOT NULL);
                CREATE TABLE objects(id TEXT PRIMARY KEY, plan TEXT NOT NULL);
                CREATE TABLE pairs(id INTEGER PRIMARY KEY, object_id TEXT, type TEXT, key TEXT, field TEXT,
                    outcome TEXT DEFAULT 'failed', UNIQUE(object_id,type,key));
                CREATE TABLE passes(number INTEGER PRIMARY KEY);
                CREATE TABLE publications(number INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE results(pair INTEGER, pass INTEGER, coverage TEXT, fragment TEXT, rows INTEGER,
                    sha TEXT, PRIMARY KEY(pair,pass));
            ''')
            meta = {'server': client.server, 'directory': str(Path(first.directory).absolute()), 'stem': first.stem,
                    'settings': asdict(settings), 'manifest': first.manifest, 'objects': first.objects,
                    'begin': first.begin, 'end': first.end, 'rollup': first.rollup, 'interval': first.interval}
            db.execute('INSERT INTO meta VALUES (?)', (json.dumps(meta),))
            def add(plan):
                if (plan.directory, plan.stem, plan.manifest, plan.objects) != (first.directory, first.stem, first.manifest, first.objects):
                    raise ValueError('All plans must share the output options')
                if (plan.begin, plan.end, plan.rollup, plan.interval) != (first.begin, first.end, first.rollup, first.interval):
                    raise ValueError('All plans must share the frozen time range and rollup')
                if plan.metrics and (plan.begin >= plan.end or plan.rollup not in OIE_ROLLUP_VALUES or
                                     (plan.rollup != 'NONE' and (not plan.interval or plan.interval < 1))):
                    raise ValueError('Invalid time range or rollup')
                # Store only the explicit object metadata used in the CSV and frozen range.
                rk = plan.obj['resourceKey']
                obj = {'identifier': plan.obj['identifier'], 'resourceKey': {
                    'name': object_name(plan.obj), 'resourceKindKey': rk['resourceKindKey'],
                    'adapterKindKey': rk['adapterKindKey'], 'resourceIdentifiers': rk.get('resourceIdentifiers', [])},
                    'adapterInstanceId': plan.obj.get('adapterInstanceId', ''),
                    'resourceStatusStates': plan.obj.get('resourceStatusStates', []),
                    'selected_as': plan.obj.get('selected_as', 'picked')}
                saved = asdict(plan)
                saved.update(obj=obj, metrics=[], props=[])
                encoded = json.dumps(saved, sort_keys=True)
                previous = db.execute('SELECT plan FROM objects WHERE id=?', (obj['identifier'],)).fetchone()
                if previous and previous[0] != encoded:
                    raise ValueError('Conflicting object plans')
                db.execute('INSERT OR IGNORE INTO objects VALUES (?,?)', (obj['identifier'], encoded))
                for kind, key, field in [('metric', k, {'unit': m.get('unit', '')}) for m in plan.metrics for k in m['keys']] + [
                        ('property', p['key'], {'source_type': p.get('source_type', '')}) for p in plan.props]:
                    # Validate IDs and unguarded keys before querying or writing any data.
                    format_row('coverage.csv', {'pass': 1, 'object_id': obj['identifier'],
                                               'field_type': kind, 'field_key': key, 'outcome': 'failed'})
                    field_json = json.dumps(field, sort_keys=True)
                    old = db.execute('SELECT field FROM pairs WHERE object_id=? AND type=? AND key=?',
                                     (obj['identifier'], kind, key)).fetchone()
                    if old and old[0] != field_json:
                        raise ValueError('Conflicting field plans')
                    db.execute('INSERT OR IGNORE INTO pairs(object_id,type,key,field) VALUES (?,?,?,?)',
                               (obj['identifier'], kind, key, field_json))
            add(first)
            for plan in plans:
                add(plan)
            if not db.execute('SELECT count(*) FROM pairs').fetchone()[0]:
                raise ValueError('Select at least one metric or property.')
            if (not first.manifest and not first.objects and
                    db.execute('SELECT count(*) FROM objects').fetchone()[0] == 1 and
                    not db.execute("SELECT 1 FROM pairs WHERE type <> 'metric'").fetchone() and
                    (Path(first.directory) / 'metrics.csv').exists()):
                raise FileExistsError(f'{Path(first.directory) / "metrics.csv"} exists: choose another output folder')
            db.commit()
        finally:
            db.close()
        return cls(path)

    def close(self):
        self.db.close()

    def coverage(self, latest=False):
        query = 'SELECT r.coverage FROM results r'
        if latest:
            query += ' WHERE r.pass=(SELECT max(s.pass) FROM results s WHERE s.pair=r.pair)'
        query += ' ORDER BY r.pass,r.pair'
        for row in self.db.execute(query):
            yield json.loads(row[0])

    def _pair(self, client, pair, number, stop, expired):
        plan = ExportPlan(**json.loads(pair['plan']))
        field = json.loads(pair['field'])
        kind, key = pair['type'], pair['key']
        filename = 'metrics.csv' if kind == 'metric' else 'properties.csv'
        fragment = f'{number}-{pair["id"]}.csv'
        writer = TableWriter(filename, str(self.path / fragment))
        row = {'pass': number, 'object_id': pair['object_id'], 'field_type': kind, 'field_key': key}
        if kind == 'metric':
            row.update(requested_rollup=plan.rollup, requested_interval_seconds=plan.interval)
        reads = _Reads(client, self.settings, lambda: stop() or expired.is_set())
        try:
            if kind == 'metric':
                self._metric(reads, plan, key, field, writer, row)
            else:
                values = properties(reads, plan.obj, [key])
                if key not in values:
                    row['outcome'] = 'unsupported'
                else:
                    value, stamp = values[key]
                    value_kind, _ = classify_property_value(value)
                    writer.write(**{'pass': number}, object_id=pair['object_id'], property_key=key,
                                 value=value, source_type=field['source_type'],
                                 observed_at=datetime.now(timezone.utc), source_timestamp=stamp)
                    row['outcome'] = 'empty' if value_kind in ('null', 'empty') else 'returned'
        except SessionExpiredError:
            expired.set()
            row.update(outcome='failed', detail='session expired')
        except RequestCancelledError:
            row.update(outcome='failed' if expired.is_set() else 'cancelled',
                       detail='session expired' if expired.is_set() else 'Export cancelled')
        except Exception as exc:
            code = re.search(r'HTTP (\d{3})', str(exc))
            detail = ('Invalid stats response' if kind == 'metric' else 'Invalid property response')
            if not isinstance(exc, (ValueError, TypeError, KeyError)):
                detail = 'Export write failed' if isinstance(exc, OSError) else 'Request failed'
            row.update(outcome='denied' if code and code[1] == '403' else 'failed',
                       detail=f'HTTP {code[1]}' if code else detail)
        finally:
            sha = writer.close()
        return row, fragment, writer.rows, sha

    def _metric(self, reads, plan, key, field, writer, row):
        available = reads._request('GET', '/resources/' + quote(plan.obj['identifier'], safe='') + '/statkeys')
        if key not in available:
            row['outcome'] = 'unsupported'
            return
        base, instance = split_key(key)
        pending = {}
        first = last = None
        conflicts = 0
        # A disk histogram preserves exact modal cadence for arbitrarily irregular
        # series. Only the current window's distinct spacings are held in memory.
        cadence = sqlite3.connect('')
        cadence.execute('CREATE TABLE gaps(seconds INTEGER PRIMARY KEY, count INTEGER)')
        spacings = Counter()

        def flush_cadence():
            cadence.executemany('INSERT INTO gaps VALUES (?,?) ON CONFLICT(seconds) DO UPDATE SET count=count+excluded.count',
                                spacings.items())
            spacings.clear()

        def emit(stamp, values):
            nonlocal first, last, conflicts
            conflict = int(len(values) > 1)
            for value, stat in values.items():
                rollup = stat.get('rollUpType')
                if rollup not in OIE_ROLLUP_VALUES:
                    raise ValueError('History response omitted a supported rollUpType')
                seconds = None
                if rollup != 'NONE':
                    units = {'SECONDS': 1, 'MINUTES': 60, 'HOURS': 3600, 'DAYS': 86400}
                    quantifier = stat.get('intervalQuantifier')
                    seconds = quantifier * units[stat['intervalUnit']] if quantifier is not None else None
                writer.write(**{'pass': row['pass']}, object_id=plan.obj['identifier'], stat_key=key,
                             base_key=base, instance=instance, timestamp=stamp, value=value,
                             unit=field['unit'], rollup=rollup, interval_seconds=seconds, conflict=conflict)
                conflicts += conflict
                if last is not None and stamp > last:
                    spacings[(stamp - last) // 1000] += 1
                    if len(spacings) >= 1024:
                        flush_cadence()
                if first is None:
                    first = stamp
                last = stamp
        try:
            for begin in range(plan.begin, plan.end, self.settings.window_seconds * 1000):
                end = min(begin + self.settings.window_seconds * 1000, plan.end)
                # Read the edge even from an API whose end is exclusive.
                query_end = end + 1 if end < plan.end else end
                stats = history(reads, plan.obj, key, begin, query_end, plan.rollup, plan.interval)
                for stat in stats:
                    if len(stat.get('timestamps', [])) != len(stat.get('data', [])):
                        raise ValueError('History response has unequal timestamp and value counts')
                samples = pending
                pending = {}
                for stat in stats:
                    stamps, values = stat.get('timestamps', []), stat.get('data', [])
                    metadata = {k: stat[k] for k in ('rollUpType', 'intervalUnit', 'intervalQuantifier') if k in stat}
                    for stamp, value in zip(stamps, values):
                        if begin <= stamp <= end and stamp < plan.end and value is not None:
                            samples.setdefault(stamp, {})[value] = metadata
                for stamp in sorted(samples):
                    if stamp == end:
                        pending[stamp] = samples[stamp]
                    else:
                        emit(stamp, samples[stamp])
                flush_cadence()
            row['outcome'] = 'returned' if writer.rows else 'empty'
        except Exception:
            # Keep an already returned edge if the next window failed or stopped.
            for stamp in sorted(pending):
                emit(stamp, pending[stamp])
            raise
        finally:
            flush_cadence()
            modal = cadence.execute('SELECT seconds FROM gaps ORDER BY count DESC,seconds LIMIT 1').fetchone()
            largest = cadence.execute('SELECT max(seconds) FROM gaps').fetchone()[0]
            cadence.close()
            row.update(samples=writer.rows, first_timestamp=first if writer.rows else None,
                       last_timestamp=last if writer.rows else None, conflicts=conflicts,
                       actual_interval_seconds=modal[0] if modal else None, largest_gap_seconds=largest)

    def run(self, client, stop=lambda: False, progress=lambda value: None):
        if client.server != self.meta['server']:
            raise ValueError('Resume requires the original VCF Operations server')
        # Hold a separate SQLite lock for the whole run, including packaging.
        lock = sqlite3.connect(self.path / 'lock.sqlite', timeout=0)
        try:
            lock.execute('BEGIN EXCLUSIVE')
            result = self._run(client, stop, progress)
        finally:
            lock.close()
        if result.status == 'COMPLETE':
            self._remove_recovery(result)
        else:
            result.recovery_path = str(self.path.absolute())
        return result

    @staticmethod
    def _verify_published(result):
        def verify(source, expected):
            digest = hashlib.sha256()
            while chunk := source.read(1 << 16):
                digest.update(chunk)
            if digest.hexdigest() != expected:
                raise ValueError('Published export checksum does not match; recovery files kept')
        if result.packaged:
            with zipfile.ZipFile(result.path) as archive:
                for name, info in result.files.items():
                    with archive.open(name) as source:
                        verify(source, info['sha256'])
                if not archive.read('README.txt').splitlines()[0].endswith(b' COMPLETE'):
                    raise ValueError('Published export is not marked COMPLETE; recovery files kept')
                if 'manifest.json' in archive.namelist():
                    manifest = json.loads(archive.read('manifest.json'))
                    if manifest['status'] != 'COMPLETE' or manifest['files'] != result.files:
                        raise ValueError('Published manifest does not match; recovery files kept')
        else:
            with open(result.path, 'rb') as source:
                verify(source, result.files['metrics.csv']['sha256'])

    def _remove_recovery(self, result):
        # Keep only metadata for callers iterating coverage after run(). Observations
        # never enter memory. Close both Windows file handles before removing files.
        metadata = sqlite3.connect(':memory:')
        metadata.row_factory = sqlite3.Row
        self.db.backup(metadata)
        self.db.close()
        self.db = metadata
        try:
            shutil.rmtree(self.path)
        except OSError:
            # The verified deliverable is still usable if a filesystem denies cleanup.
            result.recovery_path = str(self.path.absolute())

    def _run(self, client, stop, progress):
        missing = self.db.execute("SELECT count(*) FROM pairs WHERE outcome IN ('failed','denied','cancelled')").fetchone()[0]
        if not missing:
            number = self.db.execute('SELECT max(number) FROM passes').fetchone()[0]
            if self.db.execute('SELECT 1 FROM publications WHERE number=?', (number,)).fetchone():
                raise ValueError('No missing pairs to resume')
            total = self.db.execute('SELECT count(*) FROM pairs').fetchone()[0]
            progress(RunProgress(total, total, 0, 0, 0, 0, 0, phase='package'))
            return self._publish(number, 'COMPLETE', False, stop)
        number = self.db.execute('SELECT coalesce(max(number),0)+1 FROM passes').fetchone()[0]
        self.db.execute('INSERT INTO passes VALUES (?)', (number,))
        self.db.commit()
        (self.path / 'README.txt').write_text('NOT FINISHED\nExport running; coverage is provisional.\n' + recovery_note(self.path) + '\n', encoding='utf-8')
        total = self.db.execute('SELECT count(*) FROM pairs').fetchone()[0]
        completed, failures, empty = total - missing, 0, 0
        samples = self.db.execute('SELECT coalesce(sum(rows),0) FROM results').fetchone()[0]
        start, retry_start = time.monotonic(), client.retry_count
        expired = Event()
        # Freeze the queue in SQLite before updating pair outcomes while iterating.
        self.db.execute('CREATE TEMP TABLE IF NOT EXISTS queue AS SELECT id FROM pairs WHERE 0')
        self.db.execute('DELETE FROM queue')
        self.db.execute("INSERT INTO queue SELECT id FROM pairs WHERE outcome IN ('failed','denied','cancelled')")
        self.db.commit()
        for pair in self.db.execute('''SELECT p.*,o.plan FROM queue q JOIN pairs p ON p.id=q.id
                JOIN objects o ON p.object_id=o.id'''):
            plan = json.loads(pair['plan'])
            row = {'pass': number, 'object_id': pair['object_id'], 'field_type': pair['type'],
                   'field_key': pair['key'], 'outcome': 'failed', 'detail': 'NOT FINISHED'}
            if pair['type'] == 'metric':
                row.update(requested_rollup=plan['rollup'], requested_interval_seconds=plan['interval'])
            self.db.execute('INSERT INTO results VALUES (?,?,?,?,?,?)',
                            (pair['id'], number, json.dumps(row), None, 0, None))
        self.db.commit()
        jobs = iter(self.db.execute('''SELECT p.*,o.plan FROM queue q JOIN pairs p ON p.id=q.id
            JOIN objects o ON p.object_id=o.id ORDER BY p.id'''))
        with ThreadPoolExecutor(max_workers=self.settings.concurrency) as executor:
            active = {}
            exhausted = False
            while active or not exhausted:
                while len(active) < self.settings.concurrency and not exhausted:
                    if stop() or expired.is_set():
                        exhausted = True
                        break
                    pair = next(jobs, None)
                    if pair is None:
                        exhausted = True
                        break
                    active[executor.submit(self._pair, client, pair, number, stop, expired)] = pair
                if not active:
                    break
                ready, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in ready:
                    pair = active.pop(future)
                    row, fragment, count, sha = future.result()
                    self._record(pair['id'], number, row, fragment, count, sha)
                    completed += 1
                    samples += count
                    failures += row['outcome'] in ('failed', 'denied')
                    empty += row['outcome'] == 'empty'
                    progress(RunProgress(completed, total, samples, client.retry_count - retry_start,
                                         failures, empty, time.monotonic() - start, pair['key'], total - missing))
        # Every unattempted pair gets an outcome, including session-ended pauses.
        for pair in self.db.execute('''SELECT p.*,o.plan FROM queue q JOIN pairs p ON p.id=q.id
                JOIN objects o ON o.id=p.object_id
                WHERE EXISTS(SELECT 1 FROM results r WHERE r.pair=p.id AND r.pass=? AND r.fragment IS NULL)''', (number,)):
            plan = json.loads(pair['plan'])
            row = {'pass': number, 'object_id': pair['object_id'], 'field_type': pair['type'], 'field_key': pair['key'],
                   'outcome': 'failed' if expired.is_set() else 'cancelled',
                   'detail': 'session expired' if expired.is_set() else 'Export cancelled'}
            if pair['type'] == 'metric':
                row.update(requested_rollup=plan['rollup'], requested_interval_seconds=plan['interval'])
            self._record(pair['id'], number, row, None, 0, None)
        outcomes = dict(self.db.execute('SELECT outcome,count(*) FROM pairs GROUP BY outcome'))
        status = 'CANCELLED' if outcomes.get('cancelled') else 'PARTIAL' if any(outcomes.get(s) for s in MISSING) else 'COMPLETE'
        progress(RunProgress(completed, total, samples, client.retry_count - retry_start,
                             failures, empty, time.monotonic() - start, phase='package'))
        return self._publish(number, status, expired.is_set(), stop)

    def _publish(self, number, status, expired, stop):
        def check():
            # A cancelled collection still saves its partial package. A later
            # cancellation while saving a completed collection leaves recovery
            # material and must never publish COMPLETE.
            if status == 'COMPLETE' and stop():
                raise Cancelled()
        try:
            result = self._package(number, status, expired, check)
        except Cancelled:
            (self.path / 'README.txt').write_text('NOT FINISHED\nSaving cancelled. Resume to save the export.\n' + recovery_note(self.path) + '\n', encoding='utf-8')
            outcomes = dict(self.db.execute('SELECT outcome,count(*) FROM pairs GROUP BY outcome'))
            return ExportResult('CANCELLED', str(self.path), {}, outcomes, False)
        if status == 'COMPLETE':
            self._verify_published(result)
        self.db.execute('INSERT INTO publications VALUES (?,?)', (number, result.path))
        self.db.commit()
        (self.path / 'README.txt').write_text(
            ('COMPLETE' if status == 'COMPLETE' else 'NOT FINISHED · ' + status) + '\n' + result.path + '\n' + recovery_note(self.path, status == 'COMPLETE') + '\n', encoding='utf-8')
        return result

    def _record(self, pair, number, row, fragment, count, sha):
        self.db.execute('INSERT OR REPLACE INTO results VALUES (?,?,?,?,?,?)', (pair, number, json.dumps(row), fragment, count, sha))
        self.db.execute('UPDATE pairs SET outcome=? WHERE id=?', (row['outcome'], pair))
        self.db.commit()

    def _package(self, number, status, expired, check=lambda: None):
        types = {row[0] for row in self.db.execute('SELECT DISTINCT type FROM pairs')}
        files = (['metrics.csv'] if 'metric' in types else []) + (['properties.csv'] if 'property' in types else [])
        if self.meta['objects']:
            files.append('objects.csv')
        stem = self.meta['stem'] + (f'-pass-{number}' if number > 1 else '')
        original_stem, recovery = stem, 0
        while any((Path(self.meta['directory']) / (stem + suffix)).exists()
                  for suffix in ('.incomplete', '.zip', '-PARTIAL.zip', '-CANCELLED.zip')) or (self.path / (stem + '.incomplete')).exists() or (
                      not recovery and (Path(self.meta['directory']) / 'metrics.csv').exists()):
            recovery += 1
            stem = original_stem + f'-recovery-{recovery}'
        with ExportWriter(self.meta['directory'], stem, files=files, manifest=self.meta['manifest'],
                          work_parent=str(self.path),
                          expanded=number > 1 or recovery > 0 or self.db.execute('SELECT count(*) FROM objects').fetchone()[0] > 1,
                          run_info={'resume_pass': number, 'begin': self.meta['begin'], 'end': self.meta['end'],
                                    'requested_rollup': self.meta['rollup'],
                                    'requested_interval_seconds': self.meta['interval'],
                                    **({'recovery_directory': str(self.path.absolute())} if status != 'COMPLETE' else {})}) as writer:
            for saved, in self.db.execute('SELECT plan FROM objects ORDER BY id'):
                plan = json.loads(saved)
                obj = plan['obj']
                rk = obj['resourceKey']
                if self.meta['objects']:
                    writer.object(object_id=obj['identifier'], name=object_name(obj), kind_key=rk['resourceKindKey'],
                                  kind_name=plan['kind_name'], adapter_kind_key=rk['adapterKindKey'],
                                  source_id=obj.get('adapterInstanceId', ''), source_name=plan['source_name'],
                                  selected_as=obj.get('selected_as', 'picked'), identifiers=rk.get('resourceIdentifiers', []),
                                  data_status=', '.join(s.get('dataState', '') for s in obj.get('resourceStatusStates', [])))
            # Coverage is complete even when saving is cancelled during a large CSV copy.
            for row in self.coverage():
                writer.coverage(**row)
            for row in self.db.execute('SELECT r.*,p.type FROM results r JOIN pairs p ON r.pair=p.id ORDER BY pass,pair'):
                if row['fragment']:
                    name = 'metrics.csv' if row['type'] == 'metric' else 'properties.csv'
                    writer.append_table(name, str(self.path / row['fragment']), row['rows'], row['sha'], check)
            return writer.finish(status, 'the session expired' if expired else '', check=check)


def recovery_note(path, complete=False):
    purpose = ("The export was verified. These working files can be removed." if complete else
               "Keep these files to resume. They can be removed when you no longer need to resume.")
    return f"Working files: {Path(path).absolute()}\n{purpose}"


class RunExportError(RuntimeError):
    """A failed worker that successfully opened its own recovery journal."""
    def __init__(self, error, recovery_path):
        super().__init__(str(error))
        self.recovery_path = str(Path(recovery_path).absolute())


def export_object(client, plan, stop=lambda: False, progress=lambda value: None, settings=None, resume=False):
    """Small window adapter; bulk callers consume ScaleRun.coverage as an iterator."""
    settings = settings or RunSettings(attempts=client.retries)
    run = ScaleRun(Path(plan.directory) / (plan.stem + '.run.incomplete')) if resume else ScaleRun.create(client, [plan], settings)
    try:
        result = run.run(client, stop, progress)
        details = []
        for row in run.coverage(latest=True):
            detail = row.get('detail', '')
            display_detail = 'HTTP 401 · session expired' if detail == 'session expired' else detail
            details.append({**row, 'expired': detail == 'session expired',
                            'reason': f'{object_name(plan.obj)} · {row["field_key"]}: {display_detail}' if detail else ''})
        return result, details
    except Exception as exc:
        raise RunExportError(exc, run.path) from exc
    finally:
        run.close()
