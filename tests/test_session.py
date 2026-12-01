"""Session and client: log in once, hold, who/where/version, log out, sliding expiry, expired signal."""

import io
import json
import ssl
import urllib.error
from unittest.mock import patch

import pytest

from ops_metric_harvest.client import OpsAuthError, OpsClient, SessionExpiredError
from ops_metric_harvest.session import Session
from tests.conftest import MockHTTPResponse

TOKEN = "tok-0000-invented"
PASSWORD = "pw-invented-123"


class FakeServer:
    """Invented server. Records each request; rejects the token once revoked is set."""

    def __init__(self):
        self.calls, self.revoked = [], False
        self.headers_seen = []

    def __call__(self, req, **kw):
        path = req.full_url.split("/suite-api/api")[1].split("?")[0]
        self.calls.append((req.get_method(), path))
        self.headers_seen.append(dict(req.header_items()))
        body = json.loads(req.data) if req.data else {}
        if path == "/auth/sources":
            return MockHTTPResponse({"sources": [{"name": "Local", "sourceType": {"key": "LOCAL"}},
                                                 {"name": "corp-sso", "sourceType": {"key": "SSO"}},
                                                 {"name": "harbor.example", "sourceType": {"key": "ACTIVE_DIRECTORY"}}]})
        if path == "/auth/token/acquire":
            if body.get("password") != PASSWORD:
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(
                    json.dumps({"message": "bad", "echo": body.get("password")}).encode()))
            return MockHTTPResponse({"token": TOKEN, "validity": (1000 + 1800) * 1000, "expiresAt": "Thu Jan 01 00:46:40 UTC 1970", "roles": ["Administrator"]})
        if self.revoked or req.get_header("Authorization") != f"OpsToken {TOKEN}":
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))
        if path == "/versions/current":
            return MockHTTPResponse({"releaseName": "VCF Operations 9.0", "major": 9, "minor": 0, "minorMinor": 1, "patch": 0, "buildNumber": 24000123})
        if path == "/auth/currentuser":
            return MockHTTPResponse({"username": "ops-reader"})
        if path == "/auth/currentuser/permissions":
            return MockHTTPResponse({"role": "ReadOnly"})
        if path == "/auth/token/release":
            self.revoked = True
            return MockHTTPResponse({"uuid": "u-1"})
        return MockHTTPResponse({})


@pytest.fixture
def server():
    srv = FakeServer()
    with patch("urllib.request.urlopen", side_effect=srv):
        yield srv


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(clock=None):
    return Session("ops.harbor.example", clock=clock or Clock())


def test_login_shows_who_where_version(server):
    s = make()
    info = s.login("ops-reader", PASSWORD, "harbor.example")
    assert (info.username, info.role, info.server) == ("ops-reader", "ReadOnly", "https://ops.harbor.example")
    assert (info.release, info.version, info.build) == ("VCF Operations 9.0", "9.0.1.0", "24000123")
    assert info.auth_source == "harbor.example" and info.roles == ["Administrator"]
    assert info.trust == "system trust store"
    assert s.is_open()


def test_log_in_once_holds_the_token(server):
    s = make()
    s.login("ops-reader", PASSWORD, "Local")
    s.client._request("GET", "/resources")
    s.client._request("GET", "/resources")
    assert [c for c in server.calls if c[1] == "/auth/token/acquire"] == [("POST", "/auth/token/acquire")]


def test_no_unsupported_header(server):
    s = make()
    s.login("ops-reader", PASSWORD, "Local")
    s.client._request("GET", "/resources")
    for headers in server.headers_seen:
        assert not any("unsupported" in k.lower() for k in headers)


def test_logout_releases_and_clears(server):
    s = make()
    s.login("ops-reader", PASSWORD, "Local")
    assert s.logout() is True
    assert ("POST", "/auth/token/release") in server.calls
    assert s.client is None and s.info is None and s.state == "closed"
    assert s.logout() is False


def test_logout_drops_token_when_release_fails(server):
    s = make()
    s.login("ops-reader", PASSWORD, "Local")
    server.revoked = True
    client = s.client
    assert s.logout() is False
    assert client.token is None and "Authorization" not in client.headers


def test_logout_with_server_expired_token_does_not_signal_expiry(server):
    s = make()
    seen = []
    s.on_expired(seen.append)
    s.login("ops-reader", PASSWORD, "Local")
    server.revoked = True
    assert s.logout() is False
    assert seen == [] and s.state == "closed" and s.expired_at is None


def test_login_reads_validity_as_absolute_epoch_ms(server):
    s = make(Clock(1000.0))
    s.login("ops-reader", PASSWORD, "Local")
    assert s.expires_at == pytest.approx(2800.0)


def test_login_with_validity_already_past_assumes_six_hour_window(server):
    clock = Clock(2_000_000_000.0)
    s = make(clock)
    s.login("ops-reader", PASSWORD, "Local")
    assert s.expires_at == pytest.approx(clock.t + 6 * 3600)
    clock.t += 600
    s.client._request("GET", "/resources")
    assert s.expires_at == pytest.approx(clock.t + 6 * 3600)


def test_sliding_expiry_moves_forward_on_use(server):
    clock = Clock(1000.0)
    s = make(clock)
    s.login("ops-reader", PASSWORD, "Local")
    first = s.expires_at
    clock.t += 600
    s.client._request("GET", "/resources")
    assert s.expires_at == pytest.approx(first + 600)
    clock.t += 1799
    assert s.is_open()
    clock.t += 2
    assert not s.is_open() and s.state == "expired"


def test_expired_signal_on_401(server):
    s = make()
    seen = []
    s.on_expired(seen.append)
    s.login("ops-reader", PASSWORD, "Local")
    server.revoked = True
    with pytest.raises(SessionExpiredError) as exc:
        s.client._request("GET", "/resources")
    assert s.state == "expired" and s.expired_at == 1000.0
    assert seen == [exc.value] and "token rejected by https://ops.harbor.example" in str(exc.value)
    assert isinstance(exc.value, OpsAuthError)
    assert s.client.token is None


def test_bad_password_is_not_an_expired_session_and_is_redacted(server):
    c = OpsClient("ops.harbor.example")
    with pytest.raises(OpsAuthError) as exc:
        c.login("ops-reader", "wrong-secret-9", "Local")
    assert not isinstance(exc.value, SessionExpiredError)
    assert "wrong-secret-9" not in str(exc.value)
    assert "Invalid credentials" in str(exc.value)


def test_failed_login_leaves_no_session(server):
    s = make()
    with pytest.raises(OpsAuthError):
        s.login("ops-reader", "nope", "Local")
    assert s.state == "closed" and s.client is None


def test_auth_sources_exclude_sso(server):
    assert make().auth_sources() == ["Local", "harbor.example"]


def test_token_and_password_not_logged(server, caplog):
    caplog.set_level("DEBUG")
    s = make()
    s.login("ops-reader", PASSWORD, "Local")
    assert TOKEN not in caplog.text and PASSWORD not in caplog.text
    assert TOKEN not in repr(s) and PASSWORD not in repr(s)


def test_no_vmware_default():
    c = OpsClient("ops.harbor.example", token="t")
    with pytest.raises(ValueError):
        c.resource_page("VirtualMachine", None)
    with pytest.raises(ValueError):
        c.search_resources("VirtualMachine")
    with pytest.raises(ValueError):
        c.list_resource_kinds("")


def test_native_trust_store_context():
    ctx = OpsClient("ops.harbor.example").ctx
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert type(ctx).__module__.startswith("truststore")


def test_ca_file_loaded_with_native_store(tmp_path):
    missing = tmp_path / "missing.pem"
    with pytest.raises(OSError):
        OpsClient("ops.harbor.example", ca_bundle=str(missing))
    c = OpsClient("ops.harbor.example", ca_bundle=_selfsigned(tmp_path))
    assert c.trust == "system trust store and CA file"


def test_insecure_trust_label():
    assert OpsClient("ops.harbor.example", verify=False).trust == "not verified"


def _selfsigned(tmp_path):
    import subprocess
    pem = tmp_path / "ca.pem"
    key = tmp_path / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(pem),
                    "-days", "1", "-subj", "/CN=ca.harbor.example"], check=True, capture_output=True)
    return str(pem)
