import json
from dataclasses import dataclass
from typing import Callable, Dict
from urllib.parse import quote

import pytest
from flask import Flask
from uma import (
    KycStatus,
    create_compliance_payer_data,
    create_counterparty_data_options,
    create_pay_request,
    create_post_transaction_callback,
    create_uma_lnurlp_request_url,
    create_uma_lnurlp_response,
    parse_lnurlp_request,
)
from werkzeug.test import TestResponse

from tests.conftest import (
    PUBLIC_IP,
    SECRET,
    Internet,
    Keys,
    Reply,
    Seen,
    json_reply,
    new_client,
    pubkey_reply,
)

PUBKEY_PATH = "/.well-known/lnurlpubkey"
LNURLP_PATH = "/.well-known/lnurlp/$carol"
REDIRECT_ELSEWHERE = (302, {"Location": "https://other-public.example/secret"}, "")


def call_lnurlp(app: Flask, keys: Keys, domain: str) -> TestResponse:
    new_client(app, "bob")
    url = create_uma_lnurlp_request_url(keys.privkey, "$bob@wallet.test", domain, True)
    return new_client(app).get(url.split("wallet.test", 1)[1])


def call_payreq(app: Flask, keys: Keys, domain: str) -> TestResponse:
    new_client(app, "bob")
    payer = f"$alice@{domain}"
    compliance = create_compliance_payer_data(
        receiver_encryption_pubkey=keys.pubkey,
        signing_private_key=keys.privkey,
        payer_identifier=payer,
        travel_rule_info=None,
        payer_kyc_status=KycStatus.VERIFIED,
        payer_utxos=[],
        payer_node_pubkey="02" + "22" * 32,
        utxo_callback="",
    )
    payreq = create_pay_request(
        receiving_currency_code="SAT",
        amount=1000,
        is_amount_in_receiving_currency=True,
        payer_identifier=payer,
        uma_major_version=1,
        payer_name=None,
        payer_email=None,
        payer_compliance=compliance,
        requested_payee_data=create_counterparty_data_options(
            {"identifier": True, "compliance": True}
        ),
    )
    return new_client(app).post(
        "/api/uma/payreq/bob",
        data=payreq.to_json(),
        content_type="application/json",
    )


def call_utxo_callback(app: Flask, keys: Keys, domain: str) -> TestResponse:
    callback = create_post_transaction_callback([], domain, keys.privkey)
    return new_client(app).post(
        "/api/uma/utxoCallback?txid=1",
        data=callback.to_json(),
        content_type="application/json",
    )


def call_uma_lookup(app: Flask, keys: Keys, domain: str) -> TestResponse:
    client = new_client(app, "alice")
    return client.get(f"/api/umalookup/{quote(f'$carol@{domain}', safe='$@')}")


def call_create_and_send_invoice(app: Flask, keys: Keys, domain: str) -> TestResponse:
    client = new_client(app, "alice")
    return client.post(
        "/api/uma/create_and_send_invoice",
        json={"amount": 1000, "currency_code": "SAT", "sender_uma": f"$dave@{domain}"},
    )


def lnurlp_reply(keys: Keys, callback: str) -> Callable[[Seen], Reply]:
    def reply(seen: Seen) -> Reply:
        request = parse_lnurlp_request(f"https://{seen.host}{seen.path}")
        response = create_uma_lnurlp_response(
            request=request,
            signing_private_key=keys.privkey,
            requires_travel_rule_info=True,
            callback=callback,
            encoded_metadata=json.dumps([["text/plain", "Pay carol"]]),
            min_sendable_sats=1,
            max_sendable_sats=10_000,
            payer_data_options=create_counterparty_data_options(
                {"identifier": True, "compliance": True}
            ),
            currency_options=[],
            receiver_kyc_status=KycStatus.VERIFIED,
        )
        return json_reply(response.to_dict())

    return reply


@dataclass
class EntryPoint:
    call: Callable[[Flask, Keys, str], TestResponse]
    method: str
    path: str


ENTRY_POINTS: Dict[str, EntryPoint] = {
    "lnurlp": EntryPoint(call_lnurlp, "GET", PUBKEY_PATH),
    "payreq": EntryPoint(call_payreq, "GET", PUBKEY_PATH),
    "utxo_callback": EntryPoint(call_utxo_callback, "GET", PUBKEY_PATH),
    "uma_lookup": EntryPoint(call_uma_lookup, "GET", LNURLP_PATH),
    "create_and_send_invoice": EntryPoint(
        call_create_and_send_invoice, "POST", "/api/uma/request_pay_invoice"
    ),
}

BAD_DOMAINS: Dict[str, str] = {
    "path": "public.example/evil",
    "fragment": "public.example#.local",
    "userinfo-like": "user:pw@public.example",
    "port": "public.example:8443",
    "loopback": "loopback.example",
    "loopback-literal": "127.0.0.1",
    "private": "internal.example",
    "link-local": "linklocal.example",
    "one-private-answer": "mixed.example",
    "ipv4-mapped-private": "ipv4-mapped.example",
    "nat64-private": "nat64.example",
    "ipv6-unique-local": "ula.example",
    "ipv6-site-local": "site-local.example",
    "unresolvable": "nowhere.example",
}


def assert_refused(response: TestResponse) -> None:
    assert 400 <= response.status_code < 500, response.get_data(as_text=True)
    assert SECRET not in response.get_data(as_text=True)


@pytest.mark.parametrize("entry_name", ENTRY_POINTS)
@pytest.mark.parametrize("domain_case", BAD_DOMAINS)
def test_bad_counterparty_domain_is_refused_without_a_request(
    app: Flask, keys: Keys, internet: Internet, entry_name: str, domain_case: str
) -> None:
    internet.route("GET", "public.example", PUBKEY_PATH, pubkey_reply(keys))

    response = ENTRY_POINTS[entry_name].call(app, keys, BAD_DOMAINS[domain_case])

    assert_refused(response)
    assert internet.seen == []


@pytest.mark.parametrize("entry_name", ENTRY_POINTS)
def test_counterparty_redirect_is_not_followed(
    app: Flask, keys: Keys, internet: Internet, entry_name: str
) -> None:
    entry = ENTRY_POINTS[entry_name]
    internet.route(entry.method, "public.example", entry.path, REDIRECT_ELSEWHERE)

    response = entry.call(app, keys, "public.example")

    assert_refused(response)
    assert internet.hosts_seen() == ["public.example"]


def test_lookup_uses_https_for_local_looking_domains(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "vasp.local", PUBKEY_PATH, pubkey_reply(keys))
    internet.route(
        "GET",
        "vasp.local",
        LNURLP_PATH,
        lnurlp_reply(keys, "https://vasp.local/payreq/carol"),
    )

    response = call_uma_lookup(app, keys, "vasp.local")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert internet.hosts_seen() == ["vasp.local", "vasp.local"]


def test_lookup_with_local_opt_in_reaches_local_domain_with_port(
    app: Flask, keys: Keys, internet: Internet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOW_LOCAL_COUNTERPARTIES", "true")
    internet.route("GET", "vasp.local", PUBKEY_PATH, pubkey_reply(keys))
    internet.route(
        "GET",
        "vasp.local",
        LNURLP_PATH,
        lnurlp_reply(keys, "http://vasp.local:80/payreq/carol"),
    )

    response = call_uma_lookup(app, keys, "vasp.local:80")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert internet.hosts_seen() == ["vasp.local", "vasp.local"]


def test_malformed_version_negotiation_is_refused(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "public.example", LNURLP_PATH, (412, {}, SECRET))

    response = call_uma_lookup(app, keys, "public.example")

    assert response.status_code == 424
    assert SECRET not in response.get_data(as_text=True)


def test_undecodable_redirect_is_refused(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    location = "https://other-public.example/\u00ff"
    internet.route(
        "POST",
        "public.example",
        "/api/uma/request_pay_invoice",
        (302, {"Location": location}, SECRET),
    )

    response = call_create_and_send_invoice(app, keys, "public.example")

    assert_refused(response)
    assert internet.hosts_seen() == ["public.example"]


def test_connects_only_to_the_checked_address(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "rebind.example", PUBKEY_PATH, pubkey_reply(keys))

    response = call_utxo_callback(app, keys, "rebind.example")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert internet.connected_ips == [PUBLIC_IP]


@pytest.mark.parametrize(
    "entry",
    [ENTRY_POINTS["uma_lookup"], ENTRY_POINTS["create_and_send_invoice"]],
    ids=["uma_lookup", "create_and_send_invoice"],
)
def test_counterparty_error_body_is_not_returned(
    app: Flask, keys: Keys, internet: Internet, entry: EntryPoint
) -> None:
    internet.route(entry.method, "public.example", entry.path, (500, {}, SECRET))

    response = entry.call(app, keys, "public.example")

    assert response.status_code == 424
    assert SECRET not in response.get_data(as_text=True)
    assert internet.hosts_seen() == ["public.example"]


def test_lnurlp_with_public_counterparty(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "public.example", PUBKEY_PATH, pubkey_reply(keys))

    response = call_lnurlp(app, keys, "public.example")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.json["callback"] == "https://wallet.test/api/uma/payreq/bob"
    assert [(s.host, s.path) for s in internet.seen] == [
        ("public.example", PUBKEY_PATH)
    ]


def test_payreq_with_public_counterparty(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "public.example", PUBKEY_PATH, pubkey_reply(keys))

    response = call_payreq(app, keys, "public.example")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.json["pr"] == "lnbc1fake"
    assert internet.hosts_seen() == ["public.example"]


def test_utxo_callback_with_public_counterparty(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "public.example", PUBKEY_PATH, pubkey_reply(keys))

    response = call_utxo_callback(app, keys, "public.example")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_data(as_text=True) == "OK"
    assert internet.hosts_seen() == ["public.example"]


def test_uma_lookup_with_public_counterparty(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "public.example", PUBKEY_PATH, pubkey_reply(keys))
    internet.route(
        "GET",
        "public.example",
        LNURLP_PATH,
        lnurlp_reply(keys, "https://public.example/payreq/carol"),
    )

    response = call_uma_lookup(app, keys, "public.example")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.json["callbackUuid"]
    assert [s.path.split("?")[0] for s in internet.seen] == [
        LNURLP_PATH,
        PUBKEY_PATH,
    ]


def test_create_and_send_invoice_with_public_counterparty(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route(
        "POST", "public.example", "/api/uma/request_pay_invoice", (200, {}, "")
    )

    response = call_create_and_send_invoice(app, keys, "public.example")

    assert response.status_code == 200, response.get_data(as_text=True)
    assert [(s.method, s.host) for s in internet.seen] == [("POST", "public.example")]
    assert json.loads(internet.seen[0].body)["invoice"].startswith("uma1")


BAD_CALLBACKS: Dict[str, str] = {
    "fragment": "https://public.example/payreq/carol#x",
    "http": "http://public.example/payreq/carol",
    "userinfo": "https://user@public.example/payreq/carol",
    "loopback": "https://loopback.example/payreq/carol",
    "private": "https://internal.example/payreq/carol",
    "link-local": "https://linklocal.example/payreq/carol",
}


@pytest.mark.parametrize("callback_case", BAD_CALLBACKS)
def test_bad_payreq_callback_from_counterparty_is_refused(
    app: Flask, keys: Keys, internet: Internet, callback_case: str
) -> None:
    callback = BAD_CALLBACKS[callback_case]
    internet.route("GET", "public.example", PUBKEY_PATH, pubkey_reply(keys))
    internet.route("GET", "public.example", LNURLP_PATH, lnurlp_reply(keys, callback))
    client = new_client(app, "alice")
    lookup = client.get("/api/umalookup/$carol@public.example")
    assert lookup.status_code == 200, lookup.get_data(as_text=True)

    response = client.get(
        f"/api/umapayreq/{lookup.json['callbackUuid']}?amount=100&receivingCurrencyCode=SAT"
    )

    assert_refused(response)
    assert internet.hosts_seen() == ["public.example", "public.example"]


def test_payreq_callback_redirect_is_not_followed(
    app: Flask, keys: Keys, internet: Internet
) -> None:
    internet.route("GET", "public.example", PUBKEY_PATH, pubkey_reply(keys))
    internet.route(
        "GET",
        "public.example",
        LNURLP_PATH,
        lnurlp_reply(keys, "https://public.example/payreq/carol"),
    )
    internet.route("POST", "public.example", "/payreq/carol", REDIRECT_ELSEWHERE)
    client = new_client(app, "alice")
    lookup = client.get("/api/umalookup/$carol@public.example")
    assert lookup.status_code == 200, lookup.get_data(as_text=True)

    response = client.get(
        f"/api/umapayreq/{lookup.json['callbackUuid']}?amount=100&receivingCurrencyCode=SAT"
    )

    assert_refused(response)
    assert internet.hosts_seen() == [
        "public.example",
        "public.example",
        "public.example",
    ]
