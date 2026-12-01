"""Inspect an untrusted certificate without sending HTTP or credentials."""
import hashlib
import socket
import ssl
import tempfile
from pathlib import Path
from urllib.parse import urlsplit


def _name(rdns):
    return ', '.join(f'{key}={value}' for rdn in rdns or () for key, value in rdn)


def inspect_certificate(server, timeout):
    url = urlsplit(server if '://' in server else 'https://' + server)
    if url.scheme != 'https':
        raise ValueError('Certificate inspection requires HTTPS')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((url.hostname, url.port or 443), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=url.hostname) as tls:
            der = tls.getpeercert(binary_form=True)
    pem = ssl.DER_cert_to_PEM_cert(der)
    with tempfile.TemporaryDirectory(prefix='oie-certificate-') as folder:
        path = Path(folder) / 'certificate.pem'
        path.write_text(pem)
        details = ssl._ssl._test_decode_cert(str(path))
    details['subject'], details['issuer'] = _name(details.get('subject')), _name(details.get('issuer'))
    digest = hashlib.sha256(der).hexdigest().upper()
    details['thumbprint'] = ':'.join(digest[i:i+2] for i in range(0, len(digest), 2))
    details['pem'] = pem
    return details
