"""Loopback HTTP transport for the existing invented fixture server. No live access."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
import json
import time

from ops_metric_harvest.oie_fixtures import make_server, FixtureError

#: Response keys the reference PowerShell script reads instead of the fake API's.
PROPERTY_LATEST_PATH = '/resources/properties/latest/query'
BULK_PATH = '/resources/bulk/relationships'

#: The captured expired-token message: a 401 on a held token, key for key as
#: the real server sends it, with the 401's apiErrorCode of 1512.
EXPIRED_TOKEN_MESSAGE = ('The provided token for auth scheme "OpsToken" is either '
                         'invalid or has expired.')

#: Recast hooks for the old guessed shapes, kept as extra test cases only:
#: 'properties' - objectId/property-list with dict samples; 'identifiers' - flat
#: name/value identifier pairs; 'rows' - top-level name and adapterInstanceId with
#: {dataState, inventoryState} status states; 'bulk' - DESCENDANT rows naming the
#: immediate parent instead of the requested root; 'statkeys' - a dictionary keyed
#: by stat key instead of the "stat-key" wrapper; 'stats' - a flat intervalUnit
#: string plus a top-level intervalQuantifier counting that unit; 'getprops' - a
#: bare property list instead of the {"property": ..., "resourceId": ...} envelope.
_LEGACY_DATASTATE = {'DATA_RECEIVING': 'Data receiving', 'NO_DATA_RECEIVING': 'No data received'}


def _legacy_shape(data, path, shapes, fixture):
    """Recast the fixture's real-shape answers into the old guessed shapes, in place."""
    if 'properties' in shapes and path == PROPERTY_LATEST_PATH:
        return _legacy_properties(data)
    if 'bulk' in shapes and path == BULK_PATH:
        _legacy_bulk(data, fixture)
    if 'statkeys' in shapes and path.startswith('/resources/') and path.endswith('/statkeys'):
        return _legacy_statkeys(data)
    if 'stats' in shapes and path in {'/resources/stats', '/resources/stats/query'}:
        _legacy_stats(data)
    if 'getprops' in shapes and path.startswith('/resources/') and path.endswith('/properties'):
        return _legacy_getprops(data)
    if shapes & {'identifiers', 'rows'}:
        _legacy_rows(data, full='rows' in shapes)
    return data


def _legacy_statkeys(data):
    """``{"stat-key": [{"key"}]}`` becomes a dictionary keyed by the stat key."""
    return {entry['key']: [dict(entry)] for entry in data.get('stat-key') or []}


def _legacy_stats(data):
    """The nested intervalUnit becomes a flat unit string plus intervalQuantifier
    counting that unit, the older shape's own convention."""
    for row in data.get('values') or []:
        for stat in (row.get('stat-list') or {}).get('stat') or []:
            unit = stat.get('intervalUnit')
            if not isinstance(unit, dict):
                continue
            stat['intervalUnit'] = unit.get('intervalType')
            if stat.get('rollUpType') != 'NONE':
                stat['intervalQuantifier'] = int(unit.get('quantifier') or 1)
    return data


def _legacy_getprops(data):
    """``{"property": [...], "resourceId"}`` becomes the bare property list."""
    return list(data.get('property') or [])


def _legacy_properties(data):
    """``resourceId`` + ``property-contents`` becomes ``objectId`` + ``property-list``."""
    values = []
    for row in data.get('values') or []:
        contents = []
        for content in (row.get('property-contents') or {}).get('property-content') or []:
            sample = {'timestamps': content.get('timestamps') or []}
            for key in ('values', 'data'):
                if content.get(key) is not None:
                    sample[key] = content[key]
            contents.append({'key': content.get('statKey'), 'values': [sample]})
        values.append({'objectId': row.get('resourceId'), 'property-list': contents})
    return {'values': values}


def _legacy_bulk(data, fixture):
    """DESCENDANT rows name the immediate parent again, from the fixture's own graph."""
    for row in data.get('resourcesRelations') or []:
        child = fixture._internal_ids.get((row.get('resource') or {}).get('identifier'),
                                          (row.get('resource') or {}).get('identifier'))
        parents = fixture.world.parents.get(child) or []
        if parents:
            row['relatedResources'] = [parents[0]]


def _flatten_identifiers(value):
    """``{"identifierType": {"name": n, ...}, "value": v}`` becomes ``{"name": n, "value": v}``."""
    if isinstance(value, list):
        return [_flatten_identifiers(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key == 'resourceIdentifiers' and isinstance(item, list):
            out[key] = [
                {'name': (entry.get('identifierType') or {}).get('name'), 'value': entry.get('value'),
                 'encoded': False}
                if isinstance(entry, dict) and 'identifierType' in entry else _flatten_identifiers(entry)
                for entry in item]
        else:
            out[key] = _flatten_identifiers(item)
    return out


def _legacy_rows(data, full):
    """Real-shape resource rows become the guessed ones, in place, wherever they sit."""
    if isinstance(data, dict):
        for key in ('resourceList', 'resourcesRelations'):
            for row in data.get(key) or []:
                _legacy_rows(row, full)
        resource = data.get('resource')
        if isinstance(resource, dict) and 'resourceStatusStates' in resource:
            _legacy_rows(resource, full)
        if 'resourceStatusStates' in data and 'resourceKey' in data and 'resourceIdentifiers' not in data:
            key = data['resourceKey']
            key['resourceIdentifiers'] = _flatten_identifiers(key.get('resourceIdentifiers') or [])
            if full:
                _legacy_row(data)
    return data


def _legacy_row(row):
    states = row.get('resourceStatusStates') or [{}]
    key = row.get('resourceKey') or {}
    row['resourceKey'] = {'name': key.get('name'), 'adapterKindKey': key.get('adapterKindKey'),
                          'resourceKindKey': key.get('resourceKindKey'),
                          'resourceIdentifiers': key.get('resourceIdentifiers') or []}
    row['resourceStatusStates'] = [
        {'dataState': _LEGACY_DATASTATE.get(state.get('resourceStatus'), 'Data receiving'),
         'inventoryState': 'UNKNOWN'} for state in states[:1]]
    row['adapterInstanceId'] = states[0].get('adapterInstanceId')
    row['name'] = key.get('name')
    for extra in ('badges', 'dtEnabled', 'relatedResources', 'resourceHealth',
                  'resourceHealthValue'):
        row.pop(extra, None)


@contextmanager
def serve_fixture(size='small', delay=0, ssl_context=None, version="9.1.2"):
    fixture = make_server(size, version=version)
    calls = []
    control = {'delay': delay, 'failure': None, 'shapes': set(), 'override': None,
               'stall': None, 'bodies': None, 'case_mangle': None,
               # 'expire_after': N answers the first N token-holding requests
               # made after the option is set and then kills the held token -
               # the (N+1)th request gets the captured 401 expired-token body,
               # the dead token is refused from then on, and only a sign-in,
               # which issues a NEW token, is served again. 'refuse_sign_in':
               # the next POST /auth/token/acquire is refused with a 401, once.
               # 'tokens' / 'auth_log': opt-in lists that record the tokens
               # the fake issues and the token each served request carried.
               # Tests reset 'expire_after' (and the internal counters below)
               # when they are done.
               'expire_after': None, 'expire_served': 0, 'expire_done': False,
               'refuse_sign_in': False, 'tokens': None, 'auth_log': None}
    # The fake issues a NEW token on every sign-in, and every earlier token
    # it issued is refused with the expired answer - the real server's
    # behavior. A token the fake never issued passes as it always did.
    tokens = {'issued': 0, 'current': None, 'dead': set(), 'seen': set()}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            url = urlsplit(self.path)
            path = url.path.removeprefix('/suite-api/api')
            query = {key: values if len(values) > 1 else values[0] for key, values in parse_qs(url.query).items()}
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or '{}')
            # Record methods and paths only: never credentials or tokens. The opt-in
            # 'bodies' list copies stats-query bodies, which carry no credentials.
            calls.append((self.command, path))
            if control['bodies'] is not None and path == '/resources/stats/query':
                control['bodies'].append(dict(body))
            if control.get('prop_bodies') is not None and path == '/resources/properties/latest/query':
                # Property keys are asked, never credentials; a test opts in to
                # see which property POSTs a run made.
                control['prop_bodies'].append(dict(body))
            delay = control['delay']
            time.sleep(delay(self.command, path, body) if callable(delay) else delay)
            stall = control['stall']
            if stall and stall[0](self.command, path, body):
                # 403 headers with a body that never finishes: the client's
                # read of an error body must survive the timeout cleanly.
                self.send_response(403)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', '200')
                self.end_headers()
                try:
                    self.wfile.write(b'{"message": "stalled')
                    self.wfile.flush()
                except OSError:
                    pass
                time.sleep(stall[1])
                self.close_connection = True
                return
            status, headers = 200, {}
            try:
                if control['refuse_sign_in'] and path == '/auth/token/acquire':
                    # The refusal is for the NEXT sign-in only: it is spent.
                    control['refuse_sign_in'] = False
                    raise FixtureError(401, 'Invalid credentials')
                presented = self.headers.get('Authorization')
                if presented and path != '/auth/token/acquire':
                    carried = presented.split()[-1]
                    if carried in tokens['dead'] or \
                            (carried in tokens['seen'] and carried != tokens['current']):
                        # A token the fake issued once and no longer holds:
                        # refused with the captured expired-token answer.
                        raise FixtureError(401, EXPIRED_TOKEN_MESSAGE,
                                           body_extra={'apiErrorCode': 1512})
                    if control['auth_log'] is not None:
                        # The opt-in log names the path and the token the
                        # request carried, so a test can prove which token a
                        # replay wore. The tokens are the fake's own.
                        control['auth_log'].append((path, carried))
                expiry = control['expire_after']
                if expiry is not None and self.headers.get('Authorization') \
                        and not control['expire_done']:
                    # Only a request holding a token counts; the sign-in
                    # itself never does.
                    control['expire_served'] += 1
                    if control['expire_served'] > expiry:
                        # The held token dies: it is refused from here on,
                        # and only a sign-in - which issues a NEW token -
                        # is served again.
                        control['expire_done'] = True
                        if tokens['current']:
                            tokens['dead'].add(tokens['current'])
                        raise FixtureError(401, EXPIRED_TOKEN_MESSAGE,
                                           body_extra={'apiErrorCode': 1512})
                failure = control['failure']
                if failure and (failure[0](self.command, path, body) if callable(failure[0])
                                else path == failure[0]):
                    # (matcher, status, reason[, extra body keys]); no caller
                    # sets response headers through the hook.
                    raise FixtureError(failure[1], failure[2],
                                       body_extra=failure[3] if len(failure) > 3 else None)
                data = fixture.handle(self.command, path, query, body)
                if path == '/auth/token/acquire' and isinstance(data, dict) and 'token' in data:
                    # Every sign-in issues a NEW token; the one before it is
                    # dead. The first token is the fixture's own, so tests
                    # that sign in once still hold FIXTURE_TOKEN.
                    tokens['issued'] += 1
                    tokens['current'] = f'oie-fixture-token-{tokens["issued"]}'
                    tokens['seen'].add(tokens['current'])
                    data['token'] = tokens['current']
                    if control['tokens'] is not None:
                        control['tokens'].append(tokens['current'])
            except FixtureError as exc:
                status, headers = exc.status, exc.headers
                # Both captured error bodies repeat the status, and every 9.1.2
                # error body carries the type; the 8.18.7 one does not. A raised
                # error may carry extra captured keys, like 422's moreInformation
                # or the 401's apiErrorCode of 1512.
                data = {'message': exc.reason, 'httpStatusCode': exc.status,
                        'apiErrorCode': exc.status}
                data.update(exc.body_extra)
                if fixture.version != '8.18.7':
                    data['type'] = 'Error'
            override = control['override']
            if override and override[0](self.command, path, body):
                # The answer may be a callable of the request body, so a test
                # can echo identifiers back into the answer.
                data = override[1](body) if callable(override[1]) else override[1]
            # A real server sometimes answers a statKey in a different letter
            # case than was asked; the opt-in mangle reproduces that.
            if status == 200 and control['case_mangle'] and path == '/resources/properties/latest/query':
                for row in (data or {}).get('values') or []:
                    for entry in (row.get('property-contents') or {}).get('property-content') or []:
                        stat_key = entry.get('statKey')
                        if stat_key:
                            entry['statKey'] = control['case_mangle'](stat_key)
            if (status == 200 and control['case_mangle'] and path.startswith('/resources/')
                    and path.endswith('/properties')):
                # The per-object properties answer can answer a name in a
                # different letter case than the estate's own spelling.
                for row in (data or {}).get('property') or []:
                    name = row.get('name')
                    if name:
                        row['name'] = control['case_mangle'](name)
            if status == 200 and control['shapes']:
                data = _legacy_shape(data, path, control['shapes'], fixture)
            data = json.dumps(data).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    if ssl_context:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'{"https" if ssl_context else "http"}://127.0.0.1:{server.server_port}', fixture, calls, control
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
