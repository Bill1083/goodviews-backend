import logging
import threading

import httpx
from flask import current_app
from supabase import Client, create_client

logger = logging.getLogger(__name__)

# Under the browser's 15s, so a stuck query is answered instead of abandoned.
_TIMEOUT = httpx.Timeout(12.0, connect=4.0)
# Idle connections are dropped well before nginx closes its end (65-75s).
_LIMITS = httpx.Limits(max_connections=50, max_keepalive_connections=20, keepalive_expiry=30.0)

_supabase_client: Client | None = None
_create_lock = threading.Lock()


class _RetryingTransport(httpx.HTTPTransport):
    """Sends a read again if its connection died under it. Writes are only
    retried when the connection was never made (httpx's own `retries`), since
    a write that got through must not run twice."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return super().handle_request(request)
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            if request.method not in ("GET", "HEAD"):
                raise
            logger.warning("Supabase connection dropped; retrying %s %s", request.method, request.url.path)
            return super().handle_request(request)


def _http_client(**kwargs) -> httpx.Client:
    return httpx.Client(
        transport=_RetryingTransport(retries=1, limits=_LIMITS),
        timeout=_TIMEOUT,
        follow_redirects=True,
        **kwargs,
    )


def _use_steady_connections(client: Client) -> Client:
    """Replaces the library's HTTP/2 connections with pools of HTTP/1.1 ones.

    The library sends every query down one shared HTTP/2 connection. nginx
    closes it after 1000 requests, which fails whatever is on it, and it breaks
    outright when several threads use it at once: in testing, 3 queries in 100
    failed with eight threads, and none did this way. Members saw that as
    random errors, missing films and being told their session had expired."""
    postgrest = client.postgrest
    shared = postgrest.session
    postgrest.session = _http_client(base_url=shared.base_url, headers=shared.headers)
    shared.close()

    auth = client.auth
    shared_auth = auth._http_client
    auth._http_client = auth.admin._http_client = _http_client()
    shared_auth.close()
    return client


def get_supabase() -> Client:
    global _supabase_client
    if _supabase_client is None:
        with _create_lock:
            if _supabase_client is None:
                _supabase_client = _use_steady_connections(
                    create_client(
                        current_app.config["SUPABASE_URL"],
                        current_app.config["SUPABASE_SERVICE_ROLE_KEY"],
                    )
                )
    return _supabase_client
