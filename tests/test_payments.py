"""The x402 gate: price conversion, the 402 challenge, and pass-through rules."""

from __future__ import annotations

import base64
import json

import pytest

from mcp_funding_arb import payments

PAY_TO = "0x832e9e0FC60c35A07cf80846A9eD27aa7cb4F637"


@pytest.fixture
def paid(monkeypatch):
    monkeypatch.setenv("X402_PAY_TO", PAY_TO)
    monkeypatch.delenv("X402_NETWORK", raising=False)
    monkeypatch.delenv("X402_PRICE_USD", raising=False)
    return monkeypatch


def test_disabled_without_recipient(monkeypatch):
    monkeypatch.delenv("X402_PAY_TO", raising=False)
    assert payments.enabled() is False
    assert "free" in payments.pricing_note()


def test_enabled_gives_a_paid_note(paid):
    assert payments.enabled() is True
    note = payments.pricing_note()
    assert PAY_TO in note and "eip155:84532" in note


@pytest.mark.parametrize(("usd", "atomic"), [
    ("0.03", "30000"),
    ("0.1", "100000"),
    ("1", "1000000"),
    ("0.000001", "1"),
])
def test_price_conversion(paid, usd, atomic):
    assert payments.price_atomic(usd) == atomic


def test_requirements_carry_the_wallet_and_the_asset(paid):
    required = payments.requirements("https://example.test/mcp", "0.03")
    assert required["scheme"] == "exact"
    assert required["network"] == "eip155:84532"
    assert required["payTo"] == PAY_TO
    assert required["amount"] == "30000"
    assert required["asset"].startswith("0x") and len(required["asset"]) == 42
    assert required["extra"]["version"] == "2"


def test_challenge_is_well_formed(paid):
    body = payments.challenge("https://example.test/mcp", "0.03")
    assert body["x402Version"] == 2
    assert body["resource"]["url"] == "https://example.test/mcp"
    assert body["accepts"][0]["payTo"] == PAY_TO


TOOL_CALL = json.dumps({
    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
    "params": {"name": "list_venues", "arguments": {}},
}).encode()
INITIALIZE = json.dumps({
    "jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {},
}).encode()


async def _call(app, *, method="POST", path="/mcp", headers=(), body=TOOL_CALL):
    messages = []
    scope = {"type": "http", "method": method, "path": path,
             "headers": [(k.encode(), v.encode()) for k, v in headers],
             "query_string": b""}
    sent = {"body": False}

    async def receive():
        if sent["body"]:
            return {"type": "http.disconnect"}
        sent["body"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    start = messages[0]
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    headers = {(k.decode() if isinstance(k, bytes) else k):
               (v.decode() if isinstance(v, bytes) else v)
               for k, v in (start.get("headers") or [])}
    return start["status"], headers, body


class _Inner:
    def __init__(self):
        self.called = 0

    async def __call__(self, scope, receive, send):
        self.called += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _run(coro):
    """The suite has no async plugin, so drive the ASGI calls by hand."""
    import asyncio

    return asyncio.run(coro)


def test_get_is_never_charged(paid):
    inner = _Inner()
    status, _, _ = _run(_call(payments.PaymentMiddleware(inner), method="GET", path="/health"))
    assert status == 200 and inner.called == 1


def test_handshake_stays_free(paid):
    """initialize / tools/list must work before any payment, or no client connects."""
    inner = _Inner()
    status, _, _ = _run(_call(payments.PaymentMiddleware(inner), body=INITIALIZE))
    assert status == 200 and inner.called == 1


def test_unpaid_tool_call_is_rejected_with_a_challenge(paid):
    inner = _Inner()
    status, headers, body = _run(_call(payments.PaymentMiddleware(inner)))
    assert status == 402
    assert inner.called == 0, "the tool must not run before payment"
    payload = json.loads(body)
    assert payload["accepts"][0]["amount"] == "30000"
    assert payload["accepts"][0]["payTo"] == PAY_TO
    assert headers["content-type"] == "application/json"


def test_garbage_payment_header_is_rejected(paid):
    inner = _Inner()
    header = base64.b64encode(b"not-json").decode()
    status, _, body = _run(_call(payments.PaymentMiddleware(inner),
                                 headers=[("X-PAYMENT", header)]))
    assert status == 402
    assert inner.called == 0
    assert "Payment Required" in json.loads(body)["error"]


def test_wrap_app_is_identity_when_disabled(monkeypatch):
    monkeypatch.delenv("X402_PAY_TO", raising=False)
    inner = _Inner()
    assert payments.wrap_app(inner) is inner
