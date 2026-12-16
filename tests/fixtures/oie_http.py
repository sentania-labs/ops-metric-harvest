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

#: Recast hooks for the old guessed shapes, kept as extra test cases only:
#: 'properties' - objectId/property-list with dict samples; 'identifiers' - flat
#: name/value identifier pairs; 'rows' - top-level name and adapterInstanceId with
#: {dataState, inventoryState} status states; 'bulk' - DESCENDANT rows naming the
#: immediate parent instead of the requested root.
_LEGACY_DATASTATE = {'DATA_RECEIVING': 'Data receiving', 'NO_DATA_RECEIVING': 'No data received'}


def _legacy_shape(data, path, shapes, fixture):
    """Recast the fixture's real-shape answers into the old guessed shapes, in place."""
    if 'properties' in shapes and path == PROPERTY_LATEST_PATH:
        return _legacy_properties(data)
    if 'bulk' in shapes and path == BULK_PATH:
        _legacy_bulk(data, fixture)
    if shapes & {'identifiers', 'rows'}:
        _legacy_rows(data, full='rows' in shapes)
    return data


def _legacy_properties(data):
    """``resourceId`` + ``property-contents`` becomes ``objectId`` + ``property-list``."""
    values = []
    for row in data.get('values') or []:
        contents = [{'key': content.get('statKey'),
                     'values': [{'timestamps': content.get('timestamps') or [],
                                 'values': content.get('values')}]}
                    for content in (row.get('property-contents') or {}).get('property-content') or []]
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
def serve_fixture(size='small', delay=0, ssl_context=None):
    fixture = make_server(size)
    calls = []
    control = {'delay': delay, 'failure': None, 'shapes': set(), 'override': None,
               'stall': None}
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
            # Record methods and paths only: never credentials or tokens.
            calls.append((self.command, path))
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
                failure = control['failure']
                if failure and (failure[0](self.command, path, body) if callable(failure[0])
                                else path == failure[0]):
                    raise FixtureError(*failure[1:])
                data = fixture.handle(self.command, path, query, body)
            except FixtureError as exc:
                status, headers, data = exc.status, exc.headers, {'message': exc.reason}
            override = control['override']
            if override and override[0](self.command, path, body):
                data = override[1]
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
