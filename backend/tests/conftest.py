import base64
import datetime
import ipaddress
import json
import os
import socket
import ssl
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from flask import Flask
from flask.testing import FlaskClient

SECRET = "INTERNAL-SECRET-BODY"
PUBLIC_IP = "1.1.1.1"
DNS: Dict[str, List[str]] = {
    "public.example": [PUBLIC_IP],
    "other-public.example": ["8.8.8.8"],
    "internal.example": ["10.0.0.5"],
    "loopback.example": ["127.0.0.1"],
    "linklocal.example": ["169.254.169.254"],
    "mixed.example": [PUBLIC_IP, "10.0.0.5"],
    "ipv4-mapped.example": ["::ffff:10.0.0.5"],
    "nat64.example": ["64:ff9b::a00:5"],
    "ula.example": ["fd00:ec2::254"],
    "site-local.example": ["fec0::1"],
    "vasp.local": [PUBLIC_IP],
    "rebind.example": [PUBLIC_IP],
}
# Answers after the first lookup, to model DNS rebinding.
REBOUND_DNS: Dict[str, List[str]] = {"rebind.example": ["10.0.0.5"]}

Reply = Tuple[int, Dict[str, str], str]
Route = Union[Reply, Callable[["Seen"], Reply]]
AddrInfo = Tuple[int, int, int, str, Tuple[str, int]]


@dataclass
class Seen:
    method: str
    host: str
    path: str
    body: str


@dataclass
class Internet:
    """A fake network: every address routes to recording servers on ports 443 and 80.

    If the wallet's guard let a request through to an internal address, the server
    would record it and answer with SECRET, so tests can observe both.
    """

    routes: Dict[Tuple[str, str], Route] = field(default_factory=dict)
    seen: List[Seen] = field(default_factory=list)
    connected_ips: List[str] = field(default_factory=list)
    lookups: List[str] = field(default_factory=list)
    unexpected_dials: List[Tuple[object, ...]] = field(default_factory=list)

    def route(self, method: str, host: str, path: str, reply: Route) -> None:
        self.routes[(method, f"{host}{path}")] = reply

    def hosts_seen(self) -> List[str]:
        return [s.host for s in self.seen]

    def reply(self, seen: Seen) -> Reply:
        self.seen.append(seen)
        route = self.routes.get((seen.method, f"{seen.host}{seen.path.split('?')[0]}"))
        if route is None:
            return 200, {}, SECRET
        return route(seen) if callable(route) else route


def _tls_cert(directory: str) -> Tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    names: List[x509.GeneralName] = [x509.DNSName(host) for host in DNS]
    names.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = os.path.join(directory, "tls.pem")
    key_path = os.path.join(directory, "tls.key")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return cert_path, key_path


@pytest.fixture
def internet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Internet]:
    from vasp.uma_vasp import outbound

    net: Internet = Internet()

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen = Seen(
                method=self.command,
                host=(self.headers.get("Host") or "").split(":")[0],
                path=self.path,
                body=self.rfile.read(length).decode(errors="replace") if length else "",
            )
            status, headers, body = net.reply(seen)
            data = body.encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _handle

        def log_message(self, *args: Any) -> None:
            pass

    cert_path, key_path = _tls_cert(str(tmp_path))
    https_server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    https_server.socket = context.wrap_socket(https_server.socket, server_side=True)
    http_server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    servers: Dict[int, ThreadingHTTPServer] = {443: https_server, 80: http_server}
    local_ports: Dict[int, int] = {k: s.server_port for k, s in servers.items()}
    for server in servers.values():
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()

    real_create_connection: Callable[..., socket.socket] = socket.create_connection

    def fake_getaddrinfo(
        host: str, port: int, *args: object, **kwargs: object
    ) -> List[AddrInfo]:
        if host in DNS:
            answer = DNS[host]
            if host in net.lookups and host in REBOUND_DNS:
                answer = REBOUND_DNS[host]
            net.lookups.append(host)
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in answer
            ]
        # Numeric hosts only, so nothing ever reaches real DNS.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise socket.gaierror(socket.EAI_NONAME, f"unknown host {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]

    def fake_wire(
        address: Tuple[str, int], timeout: Optional[float] = None, *args: object
    ) -> socket.socket:
        ip = fake_getaddrinfo(address[0], address[1])[0][4][0]
        net.connected_ips.append(ip)
        if address[1] not in servers:
            raise ConnectionRefusedError(f"nothing listens on {address}")
        local_port = local_ports[address[1]]
        return real_create_connection(("127.0.0.1", local_port), timeout)

    real_connect: Callable[..., None] = socket.socket.connect
    stub_addresses: Set[Tuple[object, ...]] = {
        ("127.0.0.1", port) for port in local_ports.values()
    }

    def guarded_connect(sock: socket.socket, address: Tuple[object, ...]) -> None:
        # Fail closed: any dial that bypasses the fake wire must not reach a real network.
        if tuple(address[:2]) not in stub_addresses:
            net.unexpected_dials.append(address)
            raise ConnectionRefusedError(f"unexpected dial to {address}")
        real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(outbound, "create_connection", fake_wire)
    monkeypatch.setattr(outbound._session, "verify", cert_path)
    yield net
    for server in servers.values():
        server.shutdown()
        server.server_close()
    assert net.unexpected_dials == []


@dataclass
class Keys:
    privkey: bytes
    pubkey: bytes
    cert_chain: str


@pytest.fixture(scope="session")
def keys() -> Keys:
    from vasp.utils import cert_gen

    key = ec.generate_private_key(ec.SECP256K1())
    return Keys(
        privkey=key.private_numbers().private_value.to_bytes(32, "big"),
        pubkey=key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        ),
        cert_chain=cert_gen(key, "test@wallet.test"),
    )


class FakeLightsparkClient:
    def __init__(self, **kwargs: Any) -> None:
        pass

    def get_entity(self, entity_id: str, entity_class: object) -> SimpleNamespace:
        return SimpleNamespace(
            public_key="02" + "11" * 32,
            uma_prescreening_utxos=[],
            typename="LightsparkNodeWithRemoteSigning",
        )

    def create_uma_invoice(self, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            data=SimpleNamespace(encoded_payment_request="lnbc1fake")
        )

    def get_decoded_payment_request(self, encoded: str) -> SimpleNamespace:
        return SimpleNamespace(
            payment_hash="ab" * 32,
            amount=SimpleNamespace(),
            expires_at=datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=1),
        )


def _vapid_private_key() -> str:
    value = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
    return base64.urlsafe_b64encode(value.to_bytes(32, "big")).decode().rstrip("=")


@pytest.fixture
def app(tmp_path: Path, keys: Keys, monkeypatch: pytest.MonkeyPatch) -> Flask:
    config_path = tmp_path / "flask_config.py"
    config_path.write_text(
        f"DATABASE_URI = {('sqlite+pysqlite:///' + str(tmp_path / 'vasp.sqlite'))!r}\n"
        "VASP_DOMAIN = 'wallet.test'\n"
        "FRONTEND_DOMAIN = 'wallet.test'\n"
        "COOKIE_DOMAIN = 'wallet.test'\n"
        "SERVER_NAME = 'wallet.test'\n"
        "PREFERRED_URL_SCHEME = 'https'\n"
    )
    env = {
        "FLASK_CONFIG": str(config_path),
        "FLASK_SECRET_KEY": "test",
        "LIGHTSPARK_API_TOKEN_CLIENT_ID": "test",
        "LIGHTSPARK_API_TOKEN_CLIENT_SECRET": "test",
        "LIGHTSPARK_WEBHOOK_SIGNING_KEY": "test",
        "LIGHTSPARK_NODE_ID": "node",
        "BITCOIN_NETWORK": "REGTEST",
        "LIGHTSPARK_OSK_NODE_SIGNING_KEY_PASSWORD": "test",
        "LIGHTSPARK_UMA_ENCRYPTION_PUBKEY": keys.pubkey.hex(),
        "LIGHTSPARK_UMA_ENCRYPTION_PRIVKEY": keys.privkey.hex(),
        "LIGHTSPARK_UMA_SIGNING_PUBKEY": keys.pubkey.hex(),
        "LIGHTSPARK_UMA_SIGNING_PRIVKEY": keys.privkey.hex(),
        "LIGHTSPARK_UMA_ENCRYPTION_CERT_CHAIN": keys.cert_chain,
        "LIGHTSPARK_UMA_SIGNING_CERT_CHAIN": keys.cert_chain,
        "VAPID_PUBLIC_KEY": "test",
        "VAPID_PRIVATE_KEY": _vapid_private_key(),
        "VAPID_CLAIM_EMAIL": "test@wallet.test",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("ALLOW_LOCAL_COUNTERPARTIES", raising=False)

    import vasp
    from vasp.db import db
    from vasp.models.Base import Base
    from vasp.uma_vasp.demo.demo_currency_service import DemoCurrencyService

    monkeypatch.setattr(vasp, "LightsparkClient", FakeLightsparkClient)
    monkeypatch.setattr(DemoCurrencyService, "get_conversion_rates", lambda self: {})
    flask_app = vasp.create_app()
    Base.metadata.create_all(db.engine)
    return flask_app


def new_client(app: Flask, uma_user_name: Optional[str] = None) -> FlaskClient:
    client = app.test_client()
    if uma_user_name:
        res = client.post("/api/uma", json={"uma_user_name": uma_user_name})
        assert res.status_code == 200, res.get_data(as_text=True)
    return client


def pubkey_reply(keys: Keys) -> Reply:
    from uma import create_pubkey_response

    body = create_pubkey_response(keys.cert_chain, keys.cert_chain).to_json()
    return 200, {"Content-Type": "application/json"}, body


def json_reply(payload: object) -> Reply:
    return 200, {"Content-Type": "application/json"}, json.dumps(payload)
