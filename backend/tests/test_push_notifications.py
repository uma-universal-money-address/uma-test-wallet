import base64
import json
import os
from typing import Dict

import pytest
from flask import Flask
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from werkzeug.test import TestResponse

from tests.conftest import Internet, new_client

PUSH_PATH = "/push/abc"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def subscribe_and_send(app: Flask, endpoint: str) -> TestResponse:
    client_key = ec.generate_private_key(ec.SECP256R1()).public_key()
    subscription = {
        "endpoint": endpoint,
        "keys": {
            "p256dh": _b64(
                client_key.public_bytes(
                    serialization.Encoding.X962,
                    serialization.PublicFormat.UncompressedPoint,
                )
            ),
            "auth": _b64(os.urandom(16)),
        },
    }
    client = new_client(app, "alice")
    res = client.post(
        "/api/user/notifications/subscribe",
        json={"subscription_json": json.dumps(subscription)},
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    return client.post(
        "/api/user/notifications/send", json={"title": "hi", "body": "there"}
    )


BAD_ENDPOINTS: Dict[str, str] = {
    "http": f"http://public.example{PUSH_PATH}",
    "fragment": f"https://public.example{PUSH_PATH}#x",
    "userinfo": f"https://user@public.example{PUSH_PATH}",
    "port": f"https://public.example:8443{PUSH_PATH}",
    "loopback": f"https://loopback.example{PUSH_PATH}",
    "private": f"https://internal.example{PUSH_PATH}",
    "link-local": f"https://linklocal.example{PUSH_PATH}",
    "loopback-literal": f"https://127.0.0.1{PUSH_PATH}",
}


@pytest.mark.parametrize("endpoint_case", BAD_ENDPOINTS)
def test_bad_push_endpoint_gets_no_request(
    app: Flask, internet: Internet, endpoint_case: str
) -> None:
    response = subscribe_and_send(app, BAD_ENDPOINTS[endpoint_case])

    assert response.status_code == 200
    assert internet.seen == []


def test_push_endpoint_redirect_is_not_followed(app: Flask, internet: Internet) -> None:
    internet.route(
        "POST",
        "public.example",
        PUSH_PATH,
        (302, {"Location": "https://other-public.example/secret"}, ""),
    )

    response = subscribe_and_send(app, f"https://public.example{PUSH_PATH}")

    assert response.status_code == 200
    assert internet.hosts_seen() == ["public.example"]


def test_push_to_public_endpoint(app: Flask, internet: Internet) -> None:
    internet.route("POST", "public.example", PUSH_PATH, (201, {}, ""))

    response = subscribe_and_send(app, f"https://public.example{PUSH_PATH}")

    assert response.status_code == 200
    assert [(s.method, s.host, s.path) for s in internet.seen] == [
        ("POST", "public.example", PUSH_PATH)
    ]
