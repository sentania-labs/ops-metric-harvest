"""Loopback HTTP transport for the existing invented fixture server. No live access."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
import json
import time

from ops_metric_harvest.oie_fixtures import make_server, FixtureError


@contextmanager
def serve_fixture(size='small', delay=0, ssl_context=None):
    fixture = make_server(size)
    calls = []
    control = {'delay': delay, 'failure': None}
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
            time.sleep(control['delay'])
            status, headers = 200, {}
            try:
                if control['failure'] and path == control['failure'][0]:
                    raise FixtureError(*control['failure'][1:])
                data = fixture.handle(self.command, path, query, body)
            except FixtureError as exc:
                status, headers, data = exc.status, exc.headers, {'message': exc.reason}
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
