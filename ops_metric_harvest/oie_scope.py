"""Resolve scope from live API relationships, without assuming resource hierarchies.

The walk queries each ID once, in level order. Membership is then computed on the
observed graph separately for each root. Output filters never prune the walk.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from .client import OpsClientError, SessionExpiredError
from .oie_contract import OIE_RECIPE_EXPAND_DIRECTIONS
from .oie_csv import format_timestamp


@dataclass(frozen=True)
class RelationshipFailure:
    object_id: str
    relationship: str
    detail: str


def failure_line(exc):
    """One line naming a failed query - status, method and path - never its body.

    Errors that carry the request they failed, from the client's HTTP error
    paths, are reduced to that line; anything else falls back to its message.
    """
    status = getattr(exc, 'status', None)
    if status is not None:
        return f"HTTP {status} on {getattr(exc, 'method', '?')} {getattr(exc, 'path', '?')}"
    return str(exc)


@dataclass(frozen=True)
class Membership:
    root_id: str
    object_id: str
    depth: int
    via_unexported: bool


@dataclass(frozen=True)
class CrossCheck:
    root_id: str
    walked_count: int
    independent_count: Optional[int]
    only_walked: frozenset[str] = frozenset()
    only_independent: frozenset[str] = frozenset()
    #: False when the deep answer named no structure - every row related to the
    #: requested root alone. Then an object under an end point cannot be told
    #: from one the walk missed, and only a walked ghost fails the check.
    structured: bool = True
    #: Per differing side, the count per kind - "Adapter/kind" to count - so
    #: details name what differs at a glance, never a list of every ID.
    only_walked_kinds: dict = field(default_factory=dict)
    only_independent_kinds: dict = field(default_factory=dict)

    @property
    def matches(self):
        if self.independent_count is None or self.only_walked:
            return False
        # A root-only answer carries no structure: an object under an end point
        # cannot be told from one the walk missed, so only a ghost fails it.
        return not (self.only_independent and self.structured)


@dataclass(frozen=True)
class OmittedKind:
    adapter_kind: str
    resource_kind: str
    depth: int
    count: int


@dataclass
class ScopeResult:
    objects: dict[str, dict] = field(default_factory=dict)
    relationships: dict[tuple[str, str], str] = field(default_factory=dict)
    memberships: list[Membership] = field(default_factory=list)
    failures: list[RelationshipFailure] = field(default_factory=list)
    cross_checks: list[CrossCheck] = field(default_factory=list)
    traversed_count: int = 0
    omitted_kinds: list[OmittedKind] = field(default_factory=list)
    cancelled: bool = False
    #: Full resource payloads of the objects the walk discovered, by resource ID.
    #: Roots are the caller's own; add their payloads when a caller needs them.
    raw: dict[str, dict] = field(default_factory=dict)

    @property
    def complete(self):
        return not self.cancelled and not self.failures and all(c.matches for c in self.cross_checks)

    @property
    def shared_ids(self):
        seen, shared = set(), set()
        for membership in self.memberships:
            if membership.object_id in seen:
                shared.add(membership.object_id)
            seen.add(membership.object_id)
        return shared

    def write_csv(self, writer):
        """Write to an ExportWriter configured with relationships.csv and roots.csv.

        The caller writes objects.csv and presents failures and count differences
        in scope review before collecting data. Export status retains scope gaps.
        """
        details = [f"Relationship query failed: {f.object_id} ({f.relationship}, {f.detail})"
                   for f in self.failures]
        details.extend(cross_check_lines(self.cross_checks))
        status = 'CANCELLED' if self.cancelled else ('COMPLETE' if self.complete else 'PARTIAL')
        omitted = [f"{o.adapter_kind}/{o.resource_kind} at depth {o.depth}: {o.count}"
                   for o in self.omitted_kinds]
        writer.scope(status, details, omitted)
        for (parent, child), observed_at in self.relationships.items():
            writer.relationship(parent_id=parent, child_id=child, observed_at=observed_at)
        for row in self.memberships:
            writer.root(root_id=row.root_id, object_id=row.object_id,
                        depth=row.depth, via_unexported=row.via_unexported)


class _Cancelled(Exception):
    pass


def _resource(row):
    """Use the same resource shape as OpsClient.resource_page."""
    key = row['resourceKey']
    return {'resourceId': row['identifier'], 'name': key.get('name') or row['identifier'],
            'adapterKind': key['adapterKindKey'], 'resourceKind': key['resourceKindKey']}


def _pruned_descendants(root, rows, endpoints, kept=None):
    """Descendant IDs from deep-relation rows, never through an end-point object.

    ``rows`` are the response rows of one deep relationship query; each names the
    child and its immediate related resource. An end point is a member, but the
    walk never follows what sits under it, so the comparison set must not either.
    Returns ``(ids, structured, kinds)``: ``structured`` is False when no row
    names a related resource other than the requested root - a root-only answer
    carries no structure to prune with, so ``kept`` (the (adapter, kind) pairs
    the caller's walk exports) narrows the comparison to the kinds that matter;
    ``kinds`` maps every row's resource ID to its (adapter, kind) pair.
    """
    children: dict[str, set] = {}
    kinds: dict[str, tuple] = {}
    structured = not rows
    for row in rows:
        obj = _resource(row['resource'])
        kinds[obj['resourceId']] = (obj['adapterKind'], obj['resourceKind'])
        related = row['relatedResources']
        if any(parent != root for parent in related):
            structured = True
        for parent in related:
            children.setdefault(parent, set()).add(obj['resourceId'])
    seen: set = set()
    queue = deque([root])
    while queue:
        current = queue.popleft()
        for child in children.get(current, ()):
            if child not in seen:
                seen.add(child)
                if kinds.get(child) not in endpoints:
                    queue.append(child)
    if kept is not None:
        seen = {obj for obj in seen if kinds.get(obj) in kept}
    return seen - {root}, structured, kinds


def _kind_tally(ids, kind_of):
    tally: dict = {}
    for object_id in ids:
        label = kind_of(object_id)
        tally[label] = tally.get(label, 0) + 1
    return tally


def _difference_side(ids, kinds):
    """One side of a difference: the count, the count per kind, and at most the
    first five IDs - never one long string of every ID."""
    if not ids:
        return 'none'
    counts = ', '.join(f'{kind} x{count}' for kind, count in sorted(kinds.items()))
    preview = ', '.join(sorted(ids)[:5])
    more = f' (+{len(ids) - 5} more)' if len(ids) > 5 else ''
    counted = str(len(ids)) + (f' ({counts})' if counts else '')
    return f'{counted}: {preview}{more}'


def cross_check_lines(checks):
    """One line per cross-check that still differs, naming what differed."""
    lines = []
    for check in checks:
        if check.matches:
            continue
        lines.append(f"Scope cross-check: {check.root_id} (walked {check.walked_count}, "
                     f"independent {check.independent_count}; only walked: "
                     f"{_difference_side(check.only_walked, check.only_walked_kinds)}; "
                     f"only independent: "
                     f"{_difference_side(check.only_independent, check.only_independent_kinds)})")
    return lines


def _distances(root, graph, max_depth, allowed=None):
    if allowed is not None and root not in allowed:
        return {}
    distances = {root: 0}
    queue = deque([root])
    while queue:
        current = queue.popleft()
        if distances[current] >= max_depth:
            continue
        for other in graph.get(current, ()):
            if other not in distances and (allowed is None or other in allowed):
                distances[other] = distances[current] + 1
                queue.append(other)
    return distances


def resolve_scope(client, roots, *, direction: str, max_depth: int,
                  export_kinds=None, left_out_objects=(), batch_size: int = 100,
                  page_size: int = 1000, should_stop: Optional[Callable[[], bool]] = None,
                  on_level=None, root_payloads=None, end_kinds=None,
                  crosscheck_kinds=None) -> ScopeResult:
    """Resolve normalized client resources in ``roots`` up to zero to ten levels.

    ``export_kinds`` is None for all kinds, or an iterable of (adapter, kind)
    pairs. An empty iterable exports no kinds. ``left_out_objects`` also affects
    output only. Depth zero returns selected objects without relationship calls.
    ``end_kinds`` is an iterable of (adapter, kind) pairs whose objects are end
    points of the walk: discovered, but their relationships are never queried and
    the cross-check counts descendants only up to them. ``crosscheck_kinds``, when
    given, narrows BOTH sides of the CHILD-vs-DESCENDANT comparison to those
    (adapter, kind) pairs: a root-only DESCENDANT answer carries no structure, and
    a foreign-kind object under the root is no candidate for the difference.
    ``on_level(depth,
    discovered_count)`` supports a worker's progress signal. Cancellation returns
    an explicitly incomplete result; session expiry propagates to the session
    owner. Failed bulk batches are split to isolate each failed ID.
    ``root_payloads`` maps root resource IDs to their full resource payloads, which
    join the walk's own in ``ScopeResult.raw``.
    """
    if direction not in OIE_RECIPE_EXPAND_DIRECTIONS:
        raise ValueError('direction: expected down or up')
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or not 0 <= max_depth <= 10:
        raise ValueError('max_depth: expected an integer from 0 to 10')
    for name, value in [('batch_size', batch_size), ('page_size', page_size)]:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f'{name}: expected a positive integer')
    root_objects = {r['resourceId']: dict(r) for r in roots}
    if not root_objects:
        raise ValueError('roots: select at least one object')
    kinds = None if export_kinds is None else set(map(tuple, export_kinds))
    endpoints = set(map(tuple, end_kinds or ()))
    crosscheck = None if crosscheck_kinds is None else set(map(tuple, crosscheck_kinds))
    omitted = set(left_out_objects)

    def included(obj):
        return obj['resourceId'] not in omitted and (kinds is None or
            (obj['adapterKind'], obj['resourceKind']) in kinds)

    result = ScopeResult()
    objects = dict(root_objects)
    raw = dict(root_payloads or ())
    graph, edges = {}, {}
    levels = dict.fromkeys(root_objects, 0)
    relation = 'CHILD' if direction == 'down' else 'PARENT'
    deep_relation = 'DESCENDANT' if direction == 'down' else 'ANCESTOR'

    def check_stop():
        if should_stop and should_stop():
            raise _Cancelled()

    def read(ids, relationship):
        rows, page = [], 0
        while True:
            check_stop()
            data = client.bulk_relationship_page(ids, relationship, page=page,
                                                 page_size=page_size, max_depth=max_depth)
            rows.extend(data['relations'])
            if not data['has_next']:
                return rows
            page += 1

    def fetch(ids):
        try:
            return read(ids, relation)
        except SessionExpiredError:
            raise
        except OpsClientError as exc:
            if len(ids) > 1:
                # A failed batch must not hide successful neighbours.
                middle = len(ids) // 2
                return fetch(ids[:middle]) + fetch(ids[middle:])
            result.failures.append(RelationshipFailure(ids[0], relation, failure_line(exc)))
            return []

    frontier = list(root_objects)
    try:
        for depth in range(max_depth):
            if not frontier:
                break
            nxt = []
            for start in range(0, len(frontier), batch_size):
                batch = frontier[start:start + batch_size]
                rows = fetch(batch)
                observed_at = format_timestamp(datetime.now(timezone.utc))
                for row in rows:
                    obj = _resource(row['resource'])
                    other = obj['resourceId']
                    raw.setdefault(other, row['resource'])
                    if other not in objects:
                        objects[other] = obj
                        levels[other] = depth + 1
                        # End points are discovered but never queried for children.
                        if (obj['adapterKind'], obj['resourceKind']) not in endpoints:
                            nxt.append(other)
                    for source in row['relatedResources']:
                        if source not in batch:
                            raise OpsClientError('Relationship response refers to an unrequested object')
                        graph.setdefault(source, set()).add(other)
                        edge = (source, other) if direction == 'down' else (other, source)
                        edges.setdefault(edge, observed_at)
            frontier = nxt
            if on_level:
                on_level(depth + 1, len(objects))
        for root in root_objects:
            check_stop()
            walked = set(_distances(root, graph, max_depth)) - {root}
            if crosscheck is not None:
                # Both sides of the comparison hold the kinds the walk exports
                # only: a foreign-kind object hanging under the root - a vSAN
                # diagnostic under a host, a supervisor kind between the cluster
                # and its Pods - is no candidate for the difference.
                walked = {object_id for object_id in walked
                          if (objects[object_id]['adapterKind'],
                              objects[object_id]['resourceKind']) in crosscheck}
            try:
                deep_rows = read([root], deep_relation) if max_depth else []
                independent, structured, deep_kinds = _pruned_descendants(
                    root, deep_rows, endpoints, crosscheck)
                only_walked = walked - independent
                only_independent = independent - walked
                result.cross_checks.append(CrossCheck(
                    root, len(walked), len(independent),
                    frozenset(only_walked), frozenset(only_independent), structured,
                    _kind_tally(only_walked, lambda oid:
                                f"{objects[oid]['adapterKind']}/{objects[oid]['resourceKind']}"),
                    _kind_tally(only_independent, lambda oid:
                                f"{deep_kinds[oid][0]}/{deep_kinds[oid][1]}")))
            except SessionExpiredError:
                raise
            except OpsClientError as exc:
                result.failures.append(RelationshipFailure(root, deep_relation, failure_line(exc)))
                result.cross_checks.append(CrossCheck(root, len(walked), None))
    except _Cancelled:
        result.cancelled = True
    result.traversed_count = len(objects)
    result.raw = raw
    result.objects = {key: obj for key, obj in objects.items() if included(obj)}
    tally = {}
    for key, obj in objects.items():
        if key not in result.objects:
            kind = (obj['adapterKind'], obj['resourceKind'], levels[key])
            tally[kind] = tally.get(kind, 0) + 1
    result.omitted_kinds = [OmittedKind(*kind, count) for kind, count in sorted(tally.items())]
    result.relationships = {edge: at for edge, at in edges.items()
                            if all(key in result.objects for key in edge)}
    for root in root_objects:
        distances = _distances(root, graph, max_depth)
        visible = _distances(root, graph, max_depth, result.objects)
        for obj, depth in distances.items():
            if obj in result.objects:
                result.memberships.append(Membership(root, obj, depth, obj not in visible))
    return result
