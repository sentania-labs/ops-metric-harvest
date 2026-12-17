"""VCF Operations Suite API client with robust authentication, pagination, and retry logic."""

from __future__ import annotations

import json
import logging
import math
import random
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

import truststore

logger = logging.getLogger("ops_metric_harvest.client")

SESSION_WINDOW_S = 6 * 3600.0


def safe_float(val: Any) -> Optional[float]:
    """Safely convert value to float, returning None for blanks, nulls, or invalid data."""
    if val is None:
        return None
    try:
        if isinstance(val, (int, float)):
            f = float(val)
        else:
            s = str(val).strip()
            if not s or s.lower() in ("n/a", "null", "none", "nan", "inf", "-inf", "infinity", "-infinity"):
                return None
            f = float(s)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (ValueError, TypeError):
        return None


class OpsClientError(Exception):
    """Base exception for OpsClient errors."""


class RequestCancelledError(OpsClientError):
    """A read was cancelled before dispatch or during backoff."""


class OpsAuthError(OpsClientError):
    """Authentication or authorization failure."""


class SessionExpiredError(OpsAuthError):
    """The server rejected the held token (HTTP 401). The caller pauses and asks for a new log in."""

    def __init__(self, message: str, server: str = "", at: Optional[float] = None):
        super().__init__(message)
        self.server = server
        self.at = at if at is not None else time.time()


def normalize_server(server: str) -> str:
    """The canonical form of a --server argument: stripped, no trailing
    slash, no /suite-api/api suffix, https:// scheme added when none is
    given. The client and the resume's plan comparison share it, so the
    same command line always matches."""
    server_clean = server.strip().rstrip("/")
    if server_clean.endswith("/suite-api/api"):
        server_clean = server_clean[:-len("/suite-api/api")].rstrip("/")
    if not server_clean.startswith(("http://", "https://")):
        server_clean = "https://" + server_clean
    return server_clean


def _make_ssl_context(verify: bool, ca_bundle: Optional[str]) -> ssl.SSLContext:
    """Native trust store (truststore), plus an optional CA file."""
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx: ssl.SSLContext = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if ca_bundle:
        ctx.load_verify_locations(cafile=ca_bundle)
    return ctx


class OpsClient:
    """HTTP client for VMware Cloud Foundation Operations (formerly Aria Operations / vROps)."""

    def __init__(
        self,
        server: str,
        token: Optional[str] = None,
        verify: bool = True,
        timeout: int = 120,
        retries: int = 3,
        token_prefix: str = "OpsToken",
        ca_bundle: Optional[str] = None,
    ):
        if not server:
            raise ValueError("Server FQDN or IP is required")

        server_clean = normalize_server(server)
        self.server = server_clean
        self.base_url = server_clean.rstrip("/") + "/suite-api/api"
        self.verify = verify
        self.timeout = timeout
        self.retries = retries
        self.token_prefix = token_prefix
        self.token = token
        self.roles: List[str] = []

        # Statistics
        self._stats_lock = threading.Lock()
        self.api_call_count = 0
        self.timed_calls = 0
        self.timed_seconds = 0.0
        self.retry_count = 0

        # Session state. window_s is how far each successful call pushes the expiry out.
        self.window_s: float = SESSION_WINDOW_S
        self.token_expires_at: Optional[float] = None
        self.on_session_expired: Optional[Callable[[SessionExpiredError], None]] = None
        self._clock: Callable[[], float] = time.time
        self._secrets: List[str] = []
        # Every token this client has held, retired ones included: a second
        # sign-in must not stop the redaction from covering the first.
        self._retired_tokens: List[str] = []

        # SSL context
        self.trust = "not verified" if not verify else ("system trust store and CA file" if ca_bundle else "system trust store")
        if self.server.startswith("http://"):
            self.trust = "HTTP (no TLS)"
        self.ctx = _make_ssl_context(verify, ca_bundle)
        if not verify:
            sys.stderr.write("WARNING: TLS certificate verification is disabled. Connection is insecure.\n")
            sys.stderr.flush()

        self.headers: Dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if token:
            self.set_token(token)

    def set_token(self, token: str) -> None:
        """Set or update the authorization token.

        The token being replaced is retired, not forgotten: the redaction
        keeps covering every token this client has ever held, so exception
        text from after a re-sign-in cannot echo the earlier one.
        """
        token = token.strip()
        old = self.token
        if old and old != token and old not in self._retired_tokens:
            self._retired_tokens.append(old)
        self.token = token
        self.headers["Authorization"] = f"{self.token_prefix} {self.token}"

    def _redact(self, text: str) -> str:
        """Redact tokens, passwords, and sensitive headers from strings.

        Every token the client has ever held - the current one and every
        retired one - is redacted, as are the secrets from the sign-in.
        """
        if not text:
            return ""
        redacted = text
        for held in [self.token] + self._retired_tokens:
            if held:
                redacted = redacted.replace(held, "[REDACTED_TOKEN]")
        for secret in self._secrets:
            if secret:
                redacted = redacted.replace(secret, "[REDACTED]")
        # Redact password patterns
        redacted = re.sub(r'(["\']?password["\']?\s*[:=]\s*["\'])([^"\']+)(["\'])', r'\1[REDACTED]\3', redacted, flags=re.IGNORECASE)
        redacted = re.sub(r'(Authorization:\s*(?:OpsToken|vRealizeOpsToken|Bearer|Basic)\s+)([^\r\n]+)', r'\1[REDACTED]', redacted, flags=re.IGNORECASE)
        return redacted

    @staticmethod
    def _annotate_failure(exc, code, method, path):
        """Name the failed request on the error.

        Callers that must never echo a response body report the status and the
        query instead, and can take both from these attributes.
        """
        exc.status = code
        exc.method = method
        exc.path = path
        return exc

    @staticmethod
    def _read_error_body(e, limit: int):
        """The error body, or None when the read cannot finish - a stalled
        body must not raise an uncaught timeout out of the error handler."""
        try:
            return e.read().decode("utf-8", "replace")[:limit]
        except (TimeoutError, OSError):
            return None

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Any] = None,
        *,
        stop: Callable[[], bool] = lambda: False,
        attempts: Optional[int] = None,
        max_backoff: float = 30.0,
    ) -> Any:
        """Perform an HTTP request with retry logic and error sanitization."""
        url = f"{self.base_url}{path}"
        if params:
            query = urllib.parse.urlencode(params, doseq=True)
            url = f"{url}?{query}"

        data = json.dumps(body).encode("utf-8") if body is not None else None

        attempts = self.retries if attempts is None else attempts
        if not 1 <= attempts <= 10 or not 0 <= max_backoff <= 30:
            raise ValueError("Attempts must be 1 to 10; backoff must be 0 to 30 seconds")

        def wait(seconds):
            remaining = min(seconds, max_backoff)
            while remaining > 0:
                if stop():
                    raise RequestCancelledError()
                delay = min(remaining, 0.1)
                time.sleep(delay)
                remaining -= delay

        for attempt in range(1, attempts + 1):
            if stop():
                raise RequestCancelledError()
            with self._stats_lock:
                self.api_call_count += 1
            req = urllib.request.Request(url, data=data, headers=self.headers, method=method)
            started = time.monotonic()
            try:
                kw: Dict[str, Any] = {"timeout": self.timeout}
                if url.startswith("https://"):
                    kw["context"] = self.ctx

                with urllib.request.urlopen(req, **kw) as response:
                    charset = response.headers.get_content_charset() or "utf-8"
                    resp_bytes = response.read()
                    with self._stats_lock:
                        self.timed_calls += 1
                        self.timed_seconds += time.monotonic() - started
                    self._slide()
                    if not resp_bytes:
                        return {}
                    return json.loads(resp_bytes.decode(charset))

            except urllib.error.HTTPError as e:
                # Do not retry 401 or 403 auth errors
                if e.code in (401, 403):
                    if e.code == 401 and self.token and path != "/auth/token/acquire":
                        e.close()
                        self._expire()
                        err = SessionExpiredError(
                            f"HTTP 401 on {method} {path}: token rejected by {self.server}", self.server, self._clock())
                        self._annotate_failure(err, e.code, method, path)
                        if self.on_session_expired:
                            self.on_session_expired(err)
                        raise err from None
                    msg = "Unauthorized: Invalid credentials" if e.code == 401 else "Forbidden: Access denied"
                    if path == "/auth/token/acquire":
                        # A sign-in error never carries the response body: a
                        # server echoing credentials must not have them spread.
                        e.close()
                        raise self._annotate_failure(
                            OpsAuthError(f"HTTP {e.code} on {method} {path}: {msg}"),
                            e.code, method, path) from None
                    raw = self._read_error_body(e, 300)
                    if raw is None:
                        raise OpsClientError(
                            f"Timeout reading the error response from {self.server} on {method} {path}") from None
                    clean = self._redact(raw)
                    raise self._annotate_failure(
                        OpsAuthError(f"HTTP {e.code} on {method} {path}: {msg}. Details: {clean}"),
                        e.code, method, path) from None

                # Retry on 429 (rate limiting) or 5xx server errors
                if e.code in (429, 500, 502, 503, 504) and attempt < attempts:
                    with self._stats_lock:
                        self.retry_count += 1
                    retry_after = e.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        sleep_time = min(float(retry_after), 30.0)
                    else:
                        sleep_time = (2.0 ** attempt) + random.uniform(0.1, 0.5)
                    e.close()
                    wait(sleep_time)
                    continue

                raw = self._read_error_body(e, 400)
                if raw is None:
                    raise OpsClientError(
                        f"Timeout reading the error response from {self.server} on {method} {path}") from None
                clean = self._redact(raw)
                raise self._annotate_failure(
                    OpsClientError(f"HTTP {e.code} on {method} {path}: {clean}"),
                    e.code, method, path) from None

            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError) as e:
                if isinstance(e, ssl.SSLCertVerificationError) or "certificate verify failed" in str(e):
                    raise OpsClientError(f"TLS certificate verification failed connecting to {self.server}. "
                                         "Pass --ca-bundle FILE to trust your CA file, or --insecure "
                                         "to skip certificate checks.") from None

                if attempt == attempts:
                    clean = self._redact(str(e))
                    raise OpsClientError(f"Network error on {method} {path} after {attempts} attempts: {clean}") from None

                with self._stats_lock:
                    self.retry_count += 1
                wait((2.0 ** attempt) + random.uniform(0.1, 0.5))

        raise OpsClientError(f"Request failed on {method} {path}")

    def _slide(self) -> None:
        """Each successful call with a held token pushes the expiry out by the granted validity."""
        if self.token:
            self.token_expires_at = self._clock() + self.window_s

    def _expire(self) -> None:
        self.token = None
        self.token_expires_at = None
        self.headers.pop("Authorization", None)

    def login(self, username: str, password: str, auth_source: Optional[str] = None) -> str:
        """Authenticate with user name, password and authentication source; returns the token."""
        if not username or not password:
            raise ValueError("User name and password are required")

        body: Dict[str, Any] = {"username": username, "password": password}
        if auth_source:
            body["authSource"] = auth_source

        self._secrets = [password]
        self._expire()
        try:
            data = self._request("POST", "/auth/token/acquire", body=body)
        finally:
            self._secrets = []
        token = data.get("token")
        if not token:
            raise OpsAuthError("Server response did not contain an authentication token")

        self.set_token(token)
        validity = data.get("validity")
        remaining = validity / 1000.0 - self._clock() if isinstance(validity, (int, float)) else 0.0
        if remaining > 0:
            self.window_s = remaining
            self.token_expires_at = validity / 1000.0
        else:
            self.window_s = SESSION_WINDOW_S
            self._slide()
        self.roles = list(data.get("roles") or [])
        return token

    def release_token(self) -> bool:
        """End the session on the server. The local token is dropped whatever the server answers."""
        if not self.token:
            return False
        try:
            self._request("POST", "/auth/token/release")
            released = True
        except OpsClientError:
            released = False
        self._expire()
        return released

    def server_version(self) -> Dict[str, Any]:
        """Release name and build from GET /versions/current."""
        data = self._request("GET", "/versions/current")
        parts = [str(data[k]) for k in ("major", "minor", "minorMinor", "patch") if data.get(k) is not None]
        return {"release": data.get("releaseName") or ".".join(parts), "version": ".".join(parts),
                "build": str(data["buildNumber"]) if data.get("buildNumber") else None}

    def current_user(self) -> Dict[str, Any]:
        data = self._request("GET", "/auth/currentuser")
        perms = self._request("GET", "/auth/currentuser/permissions")
        return {"username": data.get("username") or "", "role": perms.get("role") or ""}

    def test_connection(self) -> Dict[str, Any]:
        """Test API connectivity and authentication status."""
        try:
            data = self._request("GET", "/versions")
            return {"status": "ok", "version_info": data}
        except OpsAuthError:
            raise
        except Exception:
            # Fallback to checking resources endpoint
            data = self._request("GET", "/resources", params={"pageSize": 1, "_no_links": "true"})
            return {"status": "ok", "sample_resources": data}

    def list_auth_sources(self, password_only: bool = False) -> List[str]:
        """Discover login source names; the endpoint does not require authentication.

        password_only drops sources that sign in through a browser (single sign-on)."""
        data = self._request("GET", "/auth/sources")
        out = []
        for source in data.get("sources", []):
            if not source.get("name"):
                continue
            kind = str((source.get("sourceType") or {}).get("key") or "").upper()
            if password_only and kind in ("SSO", "SAML", "VIDM_SSO", "OAUTH", "OIDC"):
                continue
            out.append(source["name"])
        return out

    def list_adapter_kinds(self):
        data = self._request("GET", "/adapterkinds", params={"_no_links": "true"})
        return sorted(item["key"] for item in data.get("adapter-kind", []) if item.get("key"))

    def list_adapter_instances(self):
        data = self._request("GET", "/adapters", params={"_no_links": "true"})
        return {item["id"]: (item.get("resourceKey") or {}).get("name") or item["id"]
                for item in data.get("adapterInstancesInfoDto", []) if item.get("id")}

    def list_adapter_instance_kinds(self):
        """Adapter instance id to its adapter kind key, from GET /adapters."""
        data = self._request("GET", "/adapters", params={"_no_links": "true"})
        return {item["id"]: (item.get("resourceKey") or {}).get("adapterKindKey") or ""
                for item in data.get("adapterInstancesInfoDto", []) if item.get("id")}

    def list_resource_kinds(self, adapter_kind):
        adapter_kind = self._require_adapter(adapter_kind)
        path = f"/adapterkinds/{urllib.parse.quote(adapter_kind, safe='')}/resourcekinds"
        data = self._request("GET", path, params={"_no_links": "true"})
        return sorted(item.get("resourceKindKey") or item["key"]
                      for item in data.get("resourceKind", []) if item.get("resourceKindKey") or item.get("key"))

    @staticmethod
    def _require_adapter(adapter_kind):
        if not adapter_kind:
            raise ValueError("Adapter kind is required")
        return adapter_kind

    @staticmethod
    def _resource_page(data, page, page_size):
        resources = []
        for res in data.get("resourceList", []) or []:
            key = res.get("resourceKey", {})
            if res.get("identifier"):
                resources.append({"resourceId": res["identifier"], "name": key.get("name") or res["identifier"],
                                  "adapterKind": key.get("adapterKindKey"), "resourceKind": key.get("resourceKindKey")})
        info = data.get("pageInfo", {})
        total = info.get("totalCount")
        total = total if isinstance(total, int) and total >= 0 else None
        size = info.get("pageSize") or page_size
        return {"resources": resources, "page": page, "page_size": size, "total": total,
                "has_next": bool(resources) and ((page + 1) * size < total if total is not None else len(resources) >= size)}

    def resource_page(self, resource_kind, adapter_kind, name_query=None, page=0, page_size=50,
                      resource_ids=None):
        """One server page. Counts refer to the server filter, never a local subset."""
        adapter_kind = self._require_adapter(adapter_kind)
        params = {"resourceKind": resource_kind, "adapterKind": adapter_kind,
                  "page": page, "pageSize": page_size, "_no_links": "true"}
        if name_query:
            params["regex"] = "(?iu).*" + re.escape(name_query) + ".*"
        if resource_ids:
            params["resourceId"] = resource_ids
        return self._resource_page(self._request("GET", "/resources", params=params), page, page_size)

    def relationship_page(self, resource_id, relationship, page=0, page_size=50):
        if relationship not in ("PARENT", "CHILD"):
            raise ValueError("Relationship must be PARENT or CHILD")
        path = f"/resources/{urllib.parse.quote(resource_id, safe='')}/relationships"
        data = self._request("GET", path, params={"relationshipType": relationship, "page": page,
                                                 "pageSize": page_size, "_no_links": "true"})
        return self._resource_page(data, page, page_size)

    def bulk_relationship_page(self, resource_ids, relationship, page=0, page_size=1000, max_depth=10):
        """One page of the frozen bulk relationship call, preserving edge attribution."""
        if relationship not in ("CHILD", "PARENT", "DESCENDANT", "ANCESTOR"):
            raise ValueError("Unsupported relationship type")
        body = {"resourceIds": list(resource_ids), "relationshipType": relationship}
        if relationship in ("DESCENDANT", "ANCESTOR"):
            body["hierarchyDepth"] = max_depth
        data = self._request("POST", "/resources/bulk/relationships",
                             params={"page": page, "pageSize": page_size}, body=body)
        rows = data.get("resourcesRelations")
        if not isinstance(rows, list):
            # A response without the expected list is an error, never an
            # empty result that would silently erase the walk.
            raise OpsClientError(
                "Unrecognized bulk relationship response: no resourcesRelations list")
        info = data.get("pageInfo", {})
        size = info.get("pageSize") or page_size
        total = info.get("totalCount")
        has_next = bool(rows) and ((page + 1) * size < total
                                   if isinstance(total, int) else len(rows) >= size)
        return {"relations": rows, "has_next": has_next}

    def search_resources(self, resource_kind, name_query=None, page_size=1000, max_resources=None,
                         adapter_kind=None, resource_ids=None, should_stop=None):
        adapter_kind = self._require_adapter(adapter_kind)
        resources = []
        page = 0
        while not should_stop or not should_stop():
            result = self.resource_page(resource_kind, adapter_kind, name_query, page,
                                        min(page_size, max_resources) if max_resources else page_size, resource_ids)
            resources.extend(result["resources"])
            if max_resources and len(resources) >= max_resources:
                return resources[:max_resources]
            if not result["has_next"]:
                break
            page += 1
        return resources

    def get_property_keys(self, adapter_kind, resource_kind):
        path = (f"/adapterkinds/{urllib.parse.quote(adapter_kind, safe='')}"
                f"/resourcekinds/{urllib.parse.quote(resource_kind, safe='')}/properties")
        data = self._request("GET", path, params={"_no_links": "true"})
        return {item["key"]: {"name": item.get("name") or item["key"], "unit": item.get("unit") or "",
                              "description": item.get("description") or "", "data_type": item.get("dataType") or ""}
                for item in data.get("resourceTypeAttributes", []) if item.get("key")}

    def get_resource_properties(self, resource_id):
        """Latest string values. This endpoint supplies no source timestamp."""
        path = f"/resources/{urllib.parse.quote(resource_id, safe='')}/properties"
        data = self._request("GET", path, params={"_no_links": "true"})
        return {item["name"]: item.get("value") for item in data.get("property", []) if item.get("name")}

    def get_stat_keys(self, adapter_kind: str, resource_kind: str) -> Dict[str, Dict[str, str]]:
        """Retrieve metric catalogue for an adapter and resource kind."""
        path = (
            f"/adapterkinds/{urllib.parse.quote(adapter_kind, safe='')}"
            f"/resourcekinds/{urllib.parse.quote(resource_kind, safe='')}/statkeys"
        )
        try:
            data = self._request("GET", path, params={"_no_links": "true"})
        except Exception as e:
            logger.warning("Could not load stat keys for %s/%s: %s", adapter_kind, resource_kind, e)
            return {}

        catalogue: Dict[str, Dict[str, str]] = {}
        for attr in data.get("resourceTypeAttributes", []) or []:
            key = attr.get("key")
            if key:
                catalogue[key] = {
                    "name": attr.get("name") or key,
                    "unit": attr.get("unit") or "",
                    "description": attr.get("description") or "",
                }
        return catalogue

    def get_resources_stats(
        self,
        resource_ids: List[str],
        stat_keys: List[str],
        begin_ms: int,
        end_ms: int,
        interval_type: str = "MINUTES",
        rollup_type: str = "AVG",
        chunk_size: int = 50,
    ) -> Dict[str, Dict[str, Dict[int, Optional[float]]]]:
        """Retrieve historical batched metrics for multiple resources.

        Returns:
            Dict[resource_id, Dict[stat_key, Dict[timestamp_ms, value]]]
        """
        if not resource_ids or not stat_keys:
            return {}

        results: Dict[str, Dict[str, Dict[int, Optional[float]]]] = {rid: {} for rid in resource_ids}

        # Chunk resource IDs to avoid HTTP 414 URL length limits
        for i in range(0, len(resource_ids), chunk_size):
            chunk_rids = resource_ids[i : i + chunk_size]
            params: Dict[str, Any] = {
                "begin": begin_ms,
                "end": end_ms,
                "intervalType": interval_type.upper(),
                "rollUpType": rollup_type.upper(),
                "resourceId": chunk_rids,
                "statKey": stat_keys,
                "_no_links": "true",
            }

            try:
                data = self._request("GET", "/resources/stats", params=params)
                self._parse_stats_response(data, results)
            except Exception as e:
                logger.warning(
                    "Batched stats failed for chunk of %d resources (%s). Falling back to per-resource queries.",
                    len(chunk_rids),
                    e,
                )
                failed_rids: List[str] = []
                last_err = e
                # Fallback to single-resource queries for this chunk
                for single_rid in chunk_rids:
                    single_params: Dict[str, Any] = {
                        "begin": begin_ms,
                        "end": end_ms,
                        "intervalType": interval_type.upper(),
                        "rollUpType": rollup_type.upper(),
                        "resourceId": [single_rid],
                        "statKey": stat_keys,
                        "_no_links": "true",
                    }
                    try:
                        s_data = self._request("GET", "/resources/stats", params=single_params)
                        self._parse_stats_response(s_data, results)
                    except Exception as s_err:
                        logger.error("Failed to retrieve stats for single resource %s: %s", single_rid, s_err)
                        failed_rids.append(single_rid)
                        last_err = s_err

                if len(failed_rids) == len(chunk_rids):
                    raise OpsClientError(
                        f"Failed to retrieve stats for all {len(chunk_rids)} resources in chunk: {last_err}"
                    ) from last_err

        return results

    def get_resources_stats_latest(
        self,
        resource_ids: List[str],
        stat_keys: List[str],
        max_samples: int = 288,
        chunk_size: int = 50,
    ) -> Dict[str, Dict[str, Dict[int, Optional[float]]]]:
        """Retrieve latest N samples for multiple resources using /resources/stats/latest."""
        if not resource_ids or not stat_keys:
            return {}

        results: Dict[str, Dict[str, Dict[int, Optional[float]]]] = {rid: {} for rid in resource_ids}

        for i in range(0, len(resource_ids), chunk_size):
            chunk_rids = resource_ids[i : i + chunk_size]
            params: Dict[str, Any] = {
                "resourceId": chunk_rids,
                "statKey": stat_keys,
                "maxSamples": max_samples,
                "_no_links": "true",
            }

            try:
                data = self._request("GET", "/resources/stats/latest", params=params)
                self._parse_stats_response(data, results)
            except Exception as e:
                logger.warning("Batched stats/latest failed (%s), falling back to single resource requests.", e)
                failed_rids = []
                last_err = e
                for single_rid in chunk_rids:
                    s_params: Dict[str, Any] = {
                        "resourceId": [single_rid],
                        "statKey": stat_keys,
                        "maxSamples": max_samples,
                        "_no_links": "true",
                    }
                    try:
                        s_data = self._request("GET", "/resources/stats/latest", params=s_params)
                        self._parse_stats_response(s_data, results)
                    except Exception as s_err:
                        logger.error("Failed to retrieve latest stats for %s: %s", single_rid, s_err)
                        failed_rids.append(single_rid)
                        last_err = s_err

                if len(failed_rids) == len(chunk_rids):
                    raise OpsClientError(
                        f"Failed to retrieve latest stats for all {len(chunk_rids)} resources in chunk: {last_err}"
                    ) from last_err

        return results

    def _parse_stats_response(
        self,
        data: Dict[str, Any],
        results: Dict[str, Dict[str, Dict[int, Optional[float]]]],
    ) -> None:
        """Parse stats response into results mapping."""
        values = data.get("values", []) or []
        for val_entry in values:
            rid = val_entry.get("resourceId")
            if not rid:
                continue
            if rid not in results:
                results[rid] = {}

            stat_list = val_entry.get("stat-list", {}).get("stat", []) or []
            for st in stat_list:
                stat_key = st.get("statKey", {}).get("key")
                if not stat_key:
                    continue

                timestamps = st.get("timestamps", []) or []
                data_points = st.get("data", []) or []

                if stat_key not in results[rid]:
                    results[rid][stat_key] = {}

                for ts, val in zip(timestamps, data_points):
                    try:
                        results[rid][stat_key][int(ts)] = safe_float(val)
                    except (ValueError, TypeError):
                        results[rid][stat_key][int(ts)] = None
