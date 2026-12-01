"""One VCF Operations session: log in once, hold it, report who/where/version, log out.

Credentials and the token live in memory only. Sign-in is user name, password and
authentication source; VCF single sign-on is unsupported.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from ops_metric_harvest.client import OpsAuthError, OpsClient, SessionExpiredError



@dataclass(frozen=True)
class SessionInfo:
    """What the session strip shows. Holds no secret."""
    server: str
    username: str
    auth_source: str
    role: str
    roles: List[str]
    release: str
    version: str
    build: Optional[str]
    trust: str
    acquired_at: float
    expires_at: Optional[float]


@dataclass
class Session:
    """Holds a logged-in client. State is one of: closed, open, expired."""
    server: str
    ca_bundle: Optional[str] = None
    trusted_certificate: Optional[str] = field(default=None, repr=False)
    verify: bool = True
    timeout: int = 120
    retries: int = 3
    client_factory: Callable[..., OpsClient] = OpsClient
    clock: Callable[[], float] = time.time
    client: Optional[OpsClient] = field(default=None, init=False, repr=False)
    state: str = field(default="closed", init=False)
    expired_at: Optional[float] = field(default=None, init=False)
    _listeners: List[Callable[[SessionExpiredError], None]] = field(default_factory=list, init=False, repr=False)
    _info: Optional[SessionInfo] = field(default=None, init=False, repr=False)

    def _new_client(self) -> OpsClient:
        client = self.client_factory(self.server, verify=self.verify, timeout=self.timeout,
                                     retries=self.retries, ca_bundle=self.ca_bundle)
        if self.trusted_certificate:
            import ssl
            client.ctx.load_verify_locations(cadata=self.trusted_certificate)
            client.ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
            client.trust = "certificate trusted until log out"
        client._clock = self.clock
        return client

    def auth_sources(self) -> List[str]:
        """Sources offered on the log in form. The call needs no token."""
        return self._new_client().list_auth_sources(password_only=True)

    def login(self, username: str, password: str, auth_source: Optional[str] = None, progress: Callable = lambda stage: None) -> SessionInfo:
        if self.state == "open":
            self.logout()
        client = self._new_client()
        client.on_session_expired = self._on_expired
        acquired = self.clock()
        try:
            progress('Acquire token')
            client.login(username, password, auth_source)
            progress('Version')
            version = client.server_version()
            progress('Permissions')
            user = client.current_user()
        except Exception:
            client.release_token()
            raise
        self.client = client
        self.state = "open"
        self.expired_at = None
        self._info = SessionInfo(
            server=client.server, username=user["username"] or username,
            auth_source=auth_source or "Local", role=user["role"], roles=list(client.roles),
            release=version["release"], version=version["version"], build=version["build"],
            trust=client.trust, acquired_at=acquired, expires_at=client.token_expires_at)
        return self._info

    @property
    def info(self) -> Optional[SessionInfo]:
        """Current who, where and version, with the expiry as last slid."""
        if self._info is None or self.client is None:
            return self._info
        return SessionInfo(**{**self._info.__dict__, "expires_at": self.client.token_expires_at})

    @property
    def expires_at(self) -> Optional[float]:
        return self.client.token_expires_at if self.client else None

    def is_open(self) -> bool:
        """True while a token is held and its sliding expiry is ahead."""
        if self.state == "open" and self.expires_at is not None and self.clock() >= self.expires_at:
            self._mark_expired(SessionExpiredError("token expired", self.server, self.clock()))
        return self.state == "open"

    def on_expired(self, callback: Callable[[SessionExpiredError], None]) -> None:
        """Register a listener for the expired-session signal (HTTP 401 on a held token)."""
        self._listeners.append(callback)

    def _on_expired(self, err: SessionExpiredError) -> None:
        self._mark_expired(err)

    def _mark_expired(self, err: SessionExpiredError) -> None:
        if self.state != "open":
            return
        self.state = "expired"
        self.expired_at = err.at
        for callback in list(self._listeners):
            callback(err)

    def logout(self) -> bool:
        """Release the token on the server and drop it locally. True when the server confirmed."""
        client, self.client = self.client, None
        self._info = None
        self.trusted_certificate = None
        self.state = "closed"
        if client is None:
            return False
        client.on_session_expired = None
        return client.release_token()


__all__ = ["Session", "SessionInfo", "SessionExpiredError", "OpsAuthError"]
