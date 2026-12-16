"""Temporary certificate trust still enforces TLS identity and expires on log out."""
import shutil
import ssl
import subprocess

import pytest

from ops_metric_harvest.client import OpsClientError
from ops_metric_harvest.gui.certificate import inspect_certificate
from ops_metric_harvest.session import Session
from tests.fixtures.oie_http import serve_fixture


@pytest.fixture
def certificate(tmp_path):
    openssl = shutil.which('openssl')
    if not openssl:
        pytest.skip('Local certificate test requires openssl')
    cert, key = tmp_path/'cert.pem', tmp_path/'key.pem'
    subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
        '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    return cert, context


def test_inspect_trust_and_logout(certificate):
    cert, context = certificate
    with serve_fixture(ssl_context=context) as (url, _, calls, _):
        session = Session(url, retries=1)
        with pytest.raises(OpsClientError, match='TLS certificate verification failed'):
            session.login('reader', 'invented-password', 'Local Users')
        assert calls == [], 'No HTTP credentials cross a failed TLS handshake'
        details = inspect_certificate(url, 5)
        assert details['pem'] == cert.read_text()
        assert details['subject'] == details['issuer'] == 'commonName=127.0.0.1'
        assert len(details['thumbprint'].split(':')) == 32
        assert calls == [], 'Inspection sends no HTTP request'
        session.trusted_certificate = details['pem']
        assert session.auth_sources() == ['Local Users', 'Harbor LDAP']
        info = session.login('reader', 'invented-password', 'Local Users')
        assert info.trust == 'certificate trusted until log out'
        assert session.client.ctx.verify_mode == ssl.CERT_REQUIRED
        assert session.client.ctx.check_hostname
        session.logout()
        assert session.trusted_certificate is None
        with pytest.raises(OpsClientError, match='TLS certificate verification failed'):
            session.auth_sources()


def test_trust_does_not_disable_hostname_validation(certificate):
    cert, context = certificate
    with serve_fixture(ssl_context=context) as (url, _, calls, _):
        session = Session(url.replace('127.0.0.1', 'localhost'), trusted_certificate=cert.read_text(), retries=1)
        with pytest.raises(OpsClientError, match='TLS certificate verification failed'):
            session.login('reader', 'invented-password', 'Local Users')
        assert calls == []


def test_the_cli_tls_error_names_the_two_flags(certificate, tmp_path, capsys, monkeypatch):
    """Step 3: on an untrusted certificate the command line error names
    --ca-bundle and --insecure, never a GUI action."""
    from ops_metric_harvest import cli
    _cert, context = certificate
    monkeypatch.setenv('OMH_TEST_PASSWORD', 'invented-password')
    with serve_fixture(ssl_context=context) as (url, _, calls, _):
        code = cli.main(['clusters', '--server', url, '--user', 'invented-operator',
                         '--password-env', 'OMH_TEST_PASSWORD'])
    assert code == 1
    text = capsys.readouterr().err
    assert '--ca-bundle' in text and '--insecure' in text
