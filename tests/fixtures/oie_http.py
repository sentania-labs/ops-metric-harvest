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


def _reference_shape(data, path, shapes):
    """Recast fake-API responses into the reference script's shapes, in place."""
    if path == PROPERTY_LATEST_PATH and 'properties' in shapes:
        values = []
        for row in data.get('values') or []:
            contents = [{'statKey': prop['key'], 'values': prop.get('values', [])}
                        for prop in row.get('property-list') or []]
            values.append({'resourceId': row.get('objectId'),
                           'property-contents': {'property-content': contents}})
        return {'values': values}
    if 'identifiers' in shapes:
        return _recast_identifiers(data)
    return data


def _recast_identifiers(value):
    """``{"name": n, "value": v}`` becomes ``{"identifierType": {"name": n}, "value": v}``."""
    if isinstance(value, list):
        return [_recast_identifiers(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key == 'resourceIdentifiers' and isinstance(item, list):
            out[key] = [
                {'identifierType': {'name': entry['name']}, 'value': entry.get('value')}
                if isinstance(entry, dict) and 'name' in entry else _recast_identifiers(entry)
                for entry in item]
        else:
            out[key] = _recast_identifiers(item)
    return out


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
                data = _reference_shape(data, path, control['shapes'])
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
