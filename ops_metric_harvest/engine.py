"""Single-object discovery and export, using the session's client and CSV writers."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Callable
from urllib.parse import quote
from uuid import UUID

from .client import OpsAuthError, OpsClientError, SessionExpiredError
from .oie_csv import classify_property_value, format_timestamp
from .oie_export import ExportWriter


EXPIRED_DETAIL = 'session expired'


class Cancelled(Exception):
    """The operator cancelled a query."""


def check_cancel(stop):
    if stop():
        raise Cancelled()


def object_name(obj):
    return obj.get('resourceKey', {}).get('name') or obj['identifier']


def split_key(key):
    """Provisional instance syntax from the frozen API examples (checklist D1)."""
    head, sep, tail = key.partition('|')
    category, colon, instance = head.partition(':')
    return (category + sep + tail, instance) if colon else (key, '')


def decode_stat_keys(answer):
    """The stat keys one object lists, from the real ``{"stat-key": [{"key"}]}`` wrapper.

    Instanced keys come back in full, colon and spaces included. The older shapes
    are also accepted: a flat list of key strings, and the older map whose keys
    are the stat keys. A malformed answer raises ``ValueError``: failed
    discovery, never "unsupported".
    """
    if isinstance(answer, list):
        if not all(isinstance(key, str) for key in answer):
            raise ValueError('A flat statkeys list carries an entry that is not a key string')
        return list(answer)
    if isinstance(answer, dict):
        if 'stat-key' in answer:
            entries = answer['stat-key']
            if not isinstance(entries, list):
                raise ValueError('The "stat-key" wrapper does not hold a list')
            keys = []
            for entry in entries:
                key = entry.get('key') if isinstance(entry, dict) else None
                if not isinstance(key, str):
                    raise ValueError('A statkeys entry carries no key')
                keys.append(key)
            return keys
        # The older map shape: each stat key maps to a list of key entries.
        if all(isinstance(entries, list) for entries in answer.values()):
            return list(answer)
        raise ValueError('Statkeys answer is not a {"stat-key": [...]} wrapper or a key map')
    raise ValueError('Statkeys answer is not a {"stat-key": [...]} wrapper')


def _reporter(obj):
    """The adapter instance that reports on an object.

    The real rows carry no top-level adapterInstanceId: the reporting adapters
    sit in resourceStatusStates, one entry each.
    """
    states = obj.get('resourceStatusStates') or []
    for state in states:
        if state.get('adapterInstanceId'):
            return state['adapterInstanceId']
    return obj.get('adapterInstanceId') or ''


#: Public name for the modules outside the engine.
reporter = _reporter


def stat_interval_seconds(stat):
    """Seconds per sample of a rolled stat, from the real ``intervalUnit`` object.

    ``{"intervalType": "MINUTES", "quantifier": 5}`` is 300 seconds; HOURS/1 is
    3600 and DAYS/1 is 86400. The older flat shape counts its top-level
    ``intervalQuantifier`` in the unit it names, so MINUTES 5 is 300 there too.
    """
    unit = stat.get('intervalUnit')
    units = {'SECONDS': 1, 'MINUTES': 60, 'HOURS': 3600, 'DAYS': 86400}
    if isinstance(unit, dict):
        seconds = units.get(unit.get('intervalType'))
        quantifier = unit.get('quantifier')
        return seconds * int(quantifier) if seconds and quantifier else None
    seconds = units.get(unit)
    quantifier = stat.get('intervalQuantifier')
    return seconds * int(quantifier) if seconds and quantifier else None


def decode_latest_property(prop):
    """``(value, timestamp)`` from one latest-property entry, both wire shapes.

    The real answer carries the entry's ``timestamps`` beside parallel ``values``
    strings or ``data`` floats - a string property has no ``data``, a numeric one
    no ``values``. The older guessed shapes ride along: a plain string sample is
    the value itself, and a dict sample carries its own ``data``/``values``.
    A null sample carries no value.
    """
    stamps = prop.get('timestamps') or []
    stamp = stamps[-1] if stamps else None
    samples = prop.get('values')
    if not samples:
        data = prop.get('data')
        return (data[-1] if data else None), stamp
    sample = samples[-1]
    if isinstance(sample, dict):
        carried = sample.get('data', sample.get('values', [None]))
        sample_stamps = sample.get('timestamps', [])
        return (carried[-1] if carried else None,
                sample_stamps[-1] if sample_stamps else stamp)
    return (sample if isinstance(sample, str) else None), stamp


def properties(client, obj, keys):
    data = client._request('POST', '/resources/properties/latest/query',
                           body={'resourceIds': [obj['identifier']], 'propertyKeys': keys})
    result = {}
    for row in data.get('values', []):
        if row.get('objectId', row.get('resourceId')) != obj['identifier']:
            continue
        entries = [(prop.get('key'), prop) for prop in row.get('property-list', [])]
        entries += [(prop.get('statKey'), prop)
                    for prop in (row.get('property-contents') or {}).get('property-content', [])]
        for key, prop in entries:
            result[key] = decode_latest_property(prop)
    return result


class Inventory:
    def __init__(self, client):
        self.client = client

    def search(self, query='', source='', kind='', stop=lambda: False):
        params = {}
        if query:
            try:
                UUID(query)
                params['resourceId'] = [query]
            except ValueError:
                params['regex'] = '(?iu).*' + re.escape(query) + '.*'
        if source:
            params['adapterInstanceId'] = source
        if kind:
            params['resourceKind'] = kind
        return self.pages('/resources', params, stop)

    def pages(self, path, params, stop):
        rows, page = [], 0
        while True:
            check_cancel(stop)
            data = self.client._request('GET', path, params={**params, 'page': page, 'pageSize': 500})
            check_cancel(stop)
            batch = data.get('resourceList', [])
            rows.extend(batch)
            info = data.get('pageInfo', {})
            total = info.get('totalCount')
            if not batch or (total is not None and len(rows) >= total):
                return rows
            if total is None and len(batch) < info.get('pageSize', 500):
                return rows
            page += 1

    def resource_kinds(self, stop=lambda: False):
        kinds = {}
        for adapter in self.client.list_adapter_kinds():
            check_cancel(stop)
            path = '/adapterkinds/' + quote(adapter, safe='') + '/resourcekinds'
            data = self.client._request('GET', path)
            for kind in data.get('resourceKind', []):
                kinds[kind.get('key') or kind['resourceKindKey']] = kind.get('name') or kind.get('key')
        check_cancel(stop)
        return kinds

    def probe(self):
        self.client._request('GET', '/resources', params={'page': 0, 'pageSize': 1})

    def paths(self, rows, sources, stop=lambda: False):
        """Adapter instance and ancestor names of each object that shares its name with another."""
        names = Counter(object_name(o) for o in rows)
        shared = [o for o in rows if names[object_name(o)] > 1]
        parents = {}
        for start in range(0, len(shared), 100):
            check_cancel(stop)
            ids = [o['identifier'] for o in shared[start:start + 100]]
            page = 0
            while True:
                data = self.client._request('POST', '/resources/bulk/relationships',
                    params={'page': page, 'pageSize': 1000},
                    body={'relationshipType': 'ANCESTOR', 'resourceIds': ids, 'hierarchyDepth': 10})
                for row in data.get('resourcesRelations', []):
                    for child in row.get('relatedResources', []):
                        parents.setdefault(child, []).append((object_name(row['resource']), row['resource']['identifier']))
                info = data.get('pageInfo', {})
                if not data.get('resourcesRelations') or (page + 1) * info.get('pageSize', 1000) >= info.get('totalCount', 0):
                    break
                page += 1
        result = {}
        for obj in shared:
            chain, seen, here = [], {obj['identifier']}, obj['identifier']
            while parents.get(here):
                name, here = parents[here][0]
                if here in seen:
                    break
                seen.add(here)
                chain.append(name)
            source = sources.get(_reporter(obj), 'Unknown')
            result[obj['identifier']] = ' › '.join([source] + chain[::-1])
        return result

    def details(self, obj, stop=lambda: False):
        path = '/resources/' + quote(obj['identifier'], safe='') + '/relationships'
        return {relation: self.pages(path, {'relationshipType': relation}, stop)
                for relation in ('PARENT', 'CHILD')}

    def fields(self, obj, stop=lambda: False):
        rk = obj['resourceKey']
        path = '/adapterkinds/' + quote(rk['adapterKindKey'], safe='') + '/resourcekinds/' + quote(rk['resourceKindKey'], safe='')
        check_cancel(stop)
        metrics = self.client._request('GET', path + '/statkeys').get('resourceTypeAttributes', [])
        check_cancel(stop)
        try:
            keys = decode_stat_keys(self.client._request('GET', '/resources/' + quote(obj['identifier'], safe='') + '/statkeys'))
        except ValueError as error:
            # A malformed answer is failed discovery, never "unsupported".
            return [], [], error
        catalog = {entry['key']: entry for entry in metrics}
        # Full keys are returned by the object, never invented from the catalogue.
        groups = {}
        for key in keys:
            base, instance = split_key(key)
            entry = catalog.get(base, catalog.get(key, {}))
            group_key = base.replace('|', ':*|', 1) if instance else key
            group = groups.setdefault(group_key, {'key': group_key, 'name': entry.get('name', base),
                'unit': entry.get('unit', ''), 'keys': [], 'instances': [], 'latest': {}})
            group['keys'].append(key)
            if instance:
                group['instances'].append(instance)
        check_cancel(stop)
        if keys:
            data = self.client._request('POST', '/resources/stats/latest/query', body={
                'resourceIds': [obj['identifier']], 'statKeys': list(keys), 'maxSamples': 2})
            for row in data.get('values', []):
                if row['objectId'] != obj['identifier']:
                    continue
                for stat in row.get('stat-list', []):
                    base, instance = split_key(stat['key'])
                    group_key = base.replace('|', ':*|', 1) if instance else stat['key']
                    if group_key in groups:
                        groups[group_key]['latest'][stat['key']] = stat.get('values', [])
        check_cancel(stop)
        metrics = sorted(groups.values(), key=lambda m: m['name'])
        try:
            return metrics, self.property_fields(obj, stop), None
        except SessionExpiredError:
            raise
        except (OpsClientError, ValueError) as error:
            # The metric fields stay available for retry; the property table is
            # the part that failed.
            return metrics, [], error

    def property_fields(self, obj, stop=lambda: False):
        rk = obj['resourceKey']
        path = '/adapterkinds/' + quote(rk['adapterKindKey'], safe='') + '/resourcekinds/' + quote(rk['resourceKindKey'], safe='')
        check_cancel(stop)
        props = self.client._request('GET', path + '/properties').get('resourceTypeAttributes', [])
        check_cancel(stop)
        actual = self.client._request('GET', '/resources/' + quote(obj['identifier'], safe='') + '/properties')
        # The real answer is an envelope: {"property": [{"name", "value"}], "resourceId"}.
        # A reply that is neither the envelope nor the older bare list is a
        # field-load error, never a silently emptied table.
        if isinstance(actual, dict):
            rows = actual.get('property')
            if not isinstance(rows, list):
                raise ValueError('Properties answer carries no "property" list')
        elif isinstance(actual, list):
            rows = actual
        else:
            raise ValueError('Properties answer is neither an envelope nor a list')
        available = {p['name'] for p in rows}
        values = properties(self.client, obj, sorted(available)) if available else {}
        catalogue = {p['key']: p for p in props}
        prop_rows = []
        for key in sorted(available):
            entry = catalogue.get(key, {})
            value, stamp = values.get(key, (None, None))
            prop_rows.append({'key': key, 'name': entry.get('name', key), 'value': value,
                              'timestamp': stamp, 'source_type': entry.get('dataType', '')})
        check_cancel(stop)
        return prop_rows

    def preview(self, obj, key, end_ms, stop=lambda: False):
        check_cancel(stop)
        stats = history(self.client, obj, key, end_ms - 21600000, end_ms, 'NONE', None)
        check_cancel(stop)
        return stats


def request_interval(seconds):
    """The ``(intervalType, quantifier)`` pair the real API asks a cadence in.

    300 seconds goes out as ``MINUTES``/5, 3600 as ``HOURS``/1, 86400 as
    ``DAYS``/1 - the largest unit that divides it exactly, ``SECONDS`` as the
    remainder.
    """
    seconds = int(seconds)
    for unit, unit_seconds in (('DAYS', 86400), ('HOURS', 3600), ('MINUTES', 60), ('SECONDS', 1)):
        if seconds % unit_seconds == 0:
            return unit, seconds // unit_seconds
    return 'SECONDS', seconds


def history(client, obj, key, begin, end, rollup, interval):
    body = {'resourceId': [obj['identifier']], 'statKey': [key], 'begin': begin, 'end': end,
            'rollUpType': rollup}
    if rollup != 'NONE':
        unit, quantifier = request_interval(interval)
        body.update(intervalType=unit, intervalQuantifier=quantifier)
    data = client._request('POST', '/resources/stats/query', body=body)
    stats = []
    for row in data.get('values', []):
        if row.get('resourceId') != obj['identifier']:
            continue
        for stat in row.get('stat-list', {}).get('stat', []):
            if stat.get('statKey', {}).get('key') == key:
                stats.append(stat)
    return stats


def metric_samples(stats, begin, end):
    """Deduplicate identical samples, retaining both values when a timestamp conflicts."""
    samples = {}
    for stat in stats:
        times, values = stat.get('timestamps', []), stat.get('data', [])
        if len(times) != len(values):
            raise ValueError('History response has unequal timestamp and value counts')
        for stamp, value in zip(times, values):
            if begin <= stamp < end and value is not None:
                samples.setdefault(stamp, {})[value] = stat
    for stamp in sorted(samples):
        values = samples[stamp]
        for value, stat in values.items():
            yield stamp, value, stat, int(len(values) > 1)


@dataclass(frozen=True)
class ExportPlan:
    obj: dict
    metrics: tuple
    props: tuple
    begin: int
    end: int
    rollup: str
    interval: int | None
    directory: str
    stem: str
    source_name: str = ''
    kind_name: str = ''
    manifest: bool = False
    objects: bool = True


def export_object(client, plan: ExportPlan, stop: Callable = lambda: False, progress: Callable = lambda *a: None):
    """Fetch each requested series once. A property-only plan never calls history."""
    pairs = [('metric', key, m) for m in plan.metrics for key in m['keys']]
    pairs += [('property', p['key'], p) for p in plan.props]
    if not pairs:
        raise ValueError('Select at least one metric or property.')
    if plan.metrics and plan.begin >= plan.end:
        raise ValueError('From must be before To.')
    files = (['metrics.csv'] if plan.metrics else []) + (['properties.csv'] if plan.props else [])
    if plan.objects:
        files.append('objects.csv')
    obj, details = plan.obj, []
    failed, cancelled, expired = False, False, False
    with ExportWriter(plan.directory, plan.stem, files=files, manifest=plan.manifest,
                      run_info={'begin': format_timestamp(plan.begin), 'end': format_timestamp(plan.end),
                                'rollup': plan.rollup, 'objects': 1, 'series': sum(len(m['keys']) for m in plan.metrics)}) as writer:
        if plan.objects:
            rk = obj['resourceKey']
            writer.object(object_id=obj['identifier'], name=object_name(obj), kind_key=rk['resourceKindKey'],
                          kind_name=plan.kind_name, adapter_kind_key=rk['adapterKindKey'],
                          source_id=_reporter(obj), source_name=plan.source_name,
                          selected_as='picked', identifiers=rk.get('resourceIdentifiers', []),
                          data_status=', '.join(s.get('resourceStatus') or s.get('dataState', '')
                                                for s in obj.get('resourceStatusStates', [])))
        for index, (field_type, key, field) in enumerate(pairs):
            row = {'pass': 1, 'object_id': obj['identifier'], 'field_type': field_type, 'field_key': key}
            if field_type == 'metric':
                row.update(requested_rollup=plan.rollup, requested_interval_seconds=plan.interval)
            reason = ''
            if expired:
                row.update(outcome='failed', detail=EXPIRED_DETAIL)
                reason = f'{object_name(obj)} · {key}: session expired before this was requested'
                failed = True
            elif stop():
                row['outcome'] = 'cancelled'
                cancelled = True
            else:
                try:
                    progress(index, len(pairs), key)
                    if field_type == 'metric':
                        stats = history(client, obj, key, plan.begin, plan.end, plan.rollup, plan.interval)
                        stamps, conflicts = [], 0
                        for stamp, value, stat, conflict in metric_samples(stats, plan.begin, plan.end):
                            base, instance = split_key(key)
                            actual_rollup = stat.get('rollUpType')
                            if actual_rollup is None:
                                raise ValueError('History response omitted rollUpType')
                            seconds = stat_interval_seconds(stat) if actual_rollup != 'NONE' else None
                            writer.metric(**{'pass': 1}, object_id=obj['identifier'], stat_key=key,
                                base_key=base, instance=instance, timestamp=stamp, value=value,
                                unit=field['unit'], rollup=actual_rollup, interval_seconds=seconds, conflict=conflict)
                            stamps.append(stamp)
                            conflicts += conflict
                        unique = sorted(set(stamps))
                        gaps = [(b-a)//1000 for a, b in zip(unique, unique[1:])]
                        row.update(outcome='returned' if stamps else 'empty', samples=len(stamps),
                                   first_timestamp=min(stamps) if stamps else None,
                                   last_timestamp=max(stamps) if stamps else None,
                                   actual_interval_seconds=Counter(gaps).most_common(1)[0][0] if gaps else None,
                                   largest_gap_seconds=max(gaps) if gaps else None, conflicts=conflicts)
                    else:
                        values = properties(client, obj, [key])
                        if key not in values:
                            row['outcome'] = 'unsupported'
                        else:
                            value, stamp = values[key]
                            kind, _ = classify_property_value(value)
                            writer.property(**{'pass': 1}, object_id=obj['identifier'], property_key=key,
                                value=value, source_type=field['source_type'],
                                observed_at=datetime.now(timezone.utc), source_timestamp=stamp)
                            row['outcome'] = 'empty' if kind in ('empty', 'null') else 'returned'
                except Exception as exc:
                    # The writer keeps already emitted rows; no error is represented as a complete pair.
                    expired = isinstance(exc, SessionExpiredError)
                    code = re.search(r'HTTP (\d{3})', str(exc))
                    row['outcome'] = 'denied' if isinstance(exc, OpsAuthError) and not expired and code and code[1] == '403' else 'failed'
                    row['detail'] = f'HTTP {code[1]}' if code else type(exc).__name__
                    reason = f'{object_name(obj)} · {key}: {exc}'
                    failed = True
            writer.coverage(**row)
            details.append({**row, 'reason': reason, 'expired': expired})
            progress(index + 1, len(pairs), key)
        result = writer.finish('CANCELLED' if cancelled else 'PARTIAL' if failed else 'COMPLETE',
                               stopped_because='the session expired' if expired else '')
    return result, details
