import ipaddress
import os
import re
import socket
from typing import Any, Optional
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.util.connection import create_connection
from uma import ErrorCode, IPublicKeyCache, PubkeyResponse, is_domain_local

from vasp.uma_vasp.uma_exception import abort_with_error

# Counterparty domains and URLs come from unauthenticated callers, so every request to
# them goes through this module.

_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
_HOSTNAME: re.Pattern[str] = re.compile(
    rf"{_LABEL}(?:\.{_LABEL})*\.?", re.IGNORECASE | re.ASCII
)
_PORT: re.Pattern[str] = re.compile(r"[0-9]{1,5}", re.ASCII)


def allows_local_counterparties() -> bool:
    return os.environ.get("ALLOW_LOCAL_COUNTERPARTIES", "").lower() == "true"


def _is_vasp_domain(domain: str) -> bool:
    host, has_port, port = domain.partition(":")
    if len(host) > 253 or not _HOSTNAME.fullmatch(host):
        return False
    if has_port:
        return allows_local_counterparties() and bool(_PORT.fullmatch(port))
    return True


def checked_vasp_domain(domain: str, error_code: ErrorCode) -> str:
    if not _is_vasp_domain(domain):
        abort_with_error(error_code, "Invalid counterparty VASP domain.")
    return domain


def _scheme(domain: str) -> str:
    use_http = allows_local_counterparties() and is_domain_local(domain)
    return "http" if use_http else "https"


def vasp_url(domain: str, path: str, error_code: ErrorCode) -> str:
    checked_vasp_domain(domain, error_code)
    return f"{_scheme(domain)}://{domain}{path}"


def with_counterparty_scheme(url: str) -> str:
    """Replaces the scheme the UMA SDK picked, which uses http for any .local or .internal host."""
    parts = urlsplit(url)
    return parts._replace(scheme=_scheme(parts.netloc)).geturl()


def _is_allowed_url(url: str) -> bool:
    if not url.isprintable() or any(c.isspace() or c in "\\#" for c in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    schemes = ("https", "http") if allows_local_counterparties() else ("https",)
    return parts.scheme in schemes and _is_vasp_domain(parts.netloc)


_NAT64: ipaddress.IPv6Network = ipaddress.IPv6Network("64:ff9b::/96")


def _is_global(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    elif ip in _NAT64:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    # Python 3.11 still counts deprecated site-local fec0::/10 as global.
    site_local = isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or site_local)


class RefusedAddressError(OSError):
    pass


def _connect_to_checked_address(conn: HTTPConnection) -> socket.socket:
    # Resolve once and connect to exactly what was checked, so a second DNS answer
    # cannot swap the target.
    host, port = conn.host, conn.port
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [info[4][0] for info in infos]
    if not addresses or not (
        allows_local_counterparties() or all(_is_global(a) for a in addresses)
    ):
        raise RefusedAddressError(f"Refusing to connect to {host}")
    last_error: Optional[OSError] = None
    for address in addresses:
        try:
            return create_connection(
                (address, port), conn.timeout, conn.source_address, conn.socket_options
            )
        except OSError as e:
            last_error = e
    raise last_error or OSError(f"Could not connect to {host}")


class _GuardedHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_to_checked_address(self)


# urllib3 swaps HTTPSConnection for DummyConnection when ssl is missing, so pyre cannot
# tell it is an HTTPConnection.
class _GuardedHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_to_checked_address(self)  # pyre-ignore[6]


class _GuardedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection


class _GuardedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection  # pyre-ignore[15]


class _GuardedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _GuardedHTTPConnectionPool,
            "https": _GuardedHTTPSConnectionPool,
        }


def _new_session() -> requests.Session:
    session = requests.Session()
    # Ignore proxy and netrc settings from the environment.
    session.trust_env = False
    session.mount("http://", _GuardedAdapter())
    session.mount("https://", _GuardedAdapter())
    return session


_session: requests.Session = _new_session()


def send(
    method: str, url: str, error_code: ErrorCode, timeout: float = 20, **kwargs: Any
) -> requests.Response:
    """Sends a request to a counterparty. Never echo the response body to our caller."""
    if not _is_allowed_url(url):
        abort_with_error(error_code, "Counterparty URL is not allowed.")
    response: requests.Response
    try:
        response = _session.request(
            method, url, timeout=timeout, allow_redirects=False, **kwargs
        )
    # ValueError covers undecodable redirect headers, which requests parses even with
    # redirects off.
    except (requests.RequestException, ValueError) as e:
        print(f"Request to counterparty {urlsplit(url).netloc} failed: {e!r}")
        abort_with_error(error_code, "Could not reach the counterparty.")
    if response.is_redirect or 300 <= response.status_code < 400:
        abort_with_error(error_code, "Counterparty responded with a redirect.")
    return response


class PushSession:
    """Lets pywebpush deliver to caller-supplied push endpoints through the guard."""

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return send("POST", url, ErrorCode.INTERNAL_ERROR, **kwargs)


def fetch_public_key(vasp_domain: str, cache: IPublicKeyCache) -> PubkeyResponse:
    error_code = ErrorCode.COUNTERPARTY_PUBKEY_FETCH_ERROR
    url = vasp_url(vasp_domain, "/.well-known/lnurlpubkey", error_code)
    cached = cache.fetch_public_key_for_vasp(vasp_domain)
    if cached:
        return cached
    response = send("GET", url, error_code, timeout=10)
    if not response.ok:
        abort_with_error(
            error_code, f"Counterparty returned status {response.status_code}."
        )
    public_key: PubkeyResponse
    try:
        public_key = PubkeyResponse.from_json(response.text)
    except Exception:
        abort_with_error(error_code, "Counterparty returned an invalid public key.")
    cache.add_public_key_for_vasp(vasp_domain, public_key)
    return public_key
