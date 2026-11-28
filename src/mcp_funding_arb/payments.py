"""x402 pay-per-call gate for the HTTP transport.

The MCP session itself stays free: a client may ``initialize`` and list tools for
nothing. Money is charged per ``tools/call``, which is what the gate intercepts on
the wire before FastMCP sees the request.

Flow (x402 v2, "exact" scheme):

1. ``POST /mcp`` without a payment header -> ``402`` with ``accepts[]``: network,
   asset, atomic amount, ``payTo`` and the EIP-712 domain of the token.
2. The client signs an EIP-3009 ``TransferWithAuthorization`` for that exact
   amount and retries with ``X-PAYMENT: base64(json)``.
3. The gate asks the facilitator to ``/verify`` the signature, lets the tool run,
   then asks the facilitator to ``/settle`` (broadcast) and returns
   ``X-PAYMENT-RESPONSE``.

Nothing here holds a private key or touches the chain directly: verification and
settlement are delegated to a facilitator over HTTPS, so the same code works for
Base Sepolia (free public facilitator) and Base mainnet (any facilitator that
supports ``eip155:845``).
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any

import httpx

DEFAULT_FACILITATOR = "https://x402.org/facilitator"
DEFAULT_NETWORK = "eip155:84532"          # Base Sepolia, the testnet
USDC = {
    "eip155:84532": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",  # test USDC
    "eip155:845": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",    # USDC on Base
}
DECIMALS = 6
SCHEME = "exact"


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def pay_to() -> str:
    """Recipient address; payments are enabled only when this is set."""
    return _env("X402_PAY_TO")


def network() -> str:
    return _env("X402_NETWORK", DEFAULT_NETWORK)


def facilitator_url() -> str:
    return _env("X402_FACILITATOR_URL", DEFAULT_FACILITATOR).rstrip("/")


def asset() -> str:
    return _env("X402_ASSET", USDC.get(network(), ""))


def price_atomic(price_usd: str | None = None) -> str:
    """USD price as an atomic-unit string (0.03 USD -> "30000")."""
    raw = price_usd or _env("X402_PRICE_USD", "0.03")
    whole, _, fraction = raw.partition(".")
    fraction = (fraction + "0" * DECIMALS)[:DECIMALS]
    return str(int(whole or "0") * 10**DECIMALS + int(fraction or "0"))


def enabled() -> bool:
    return bool(pay_to() and asset())


def requirements(resource_url: str, price_usd: str | None = None) -> dict[str, Any]:
    """One ``accepts`` entry describing exactly what has to be paid."""
    return {
        "scheme": SCHEME,
        "network": network(),
        "asset": asset(),
        "amount": price_atomic(price_usd),
        "payTo": pay_to(),
        "maxTimeoutSeconds": int(_env("X402_TIMEOUT_SECONDS", "300")),
        "extra": {"name": _env("X402_ASSET_NAME", "USDC"), "version": _env("X402_ASSET_VERSION", "2")},
    }


def challenge(resource_url: str, price_usd: str | None = None,
              error: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "x402Version": 2,
        "accepts": [requirements(resource_url, price_usd)],
        "resource": {"url": resource_url, "mimeType": "application/json"},
    }
    if error:
        body["error"] = error
    return body


def _payment_payload(header_value: str | None) -> dict[str, Any] | None:
    if not header_value:
        return None
    try:
        return json.loads(base64.b64decode(header_value))
    except Exception:
        return None


async def _read_body(receive) -> bytes:
    chunks = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body"):
            break
    return b"".join(chunks)


def _replay(receive, body: bytes):
    """Give the downstream app the body we already consumed."""
    sent = False

    async def replay():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


def _is_tool_call(body: bytes) -> bool:
    try:
        message = json.loads(body or b"{}")
    except ValueError:
        return False
    for item in message if isinstance(message, list) else [message]:
        if isinstance(item, dict) and item.get("method") == "tools/call":
            return True
    return False


async def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(facilitator_url() + path, json=payload)
        try:
            data = response.json()
        except ValueError:
            data = {"isValid": False, "invalidReason": f"facilitator HTTP {response.status_code}"}
        return data


async def verify(payload: dict[str, Any], required: dict[str, Any]) -> dict[str, Any]:
    return await _post("/verify", {
        "x402Version": 2, "paymentPayload": payload, "paymentRequirements": required,
    })


async def settle(payload: dict[str, Any], required: dict[str, Any]) -> dict[str, Any]:
    return await _post("/settle", {
        "x402Version": 2, "paymentPayload": payload, "paymentRequirements": required,
    })


class PaymentMiddleware:
    """ASGI gate: 402 for unpaid ``tools/call``, everything else passes free.

    ``initialize``, ``tools/list`` and the GET endpoints stay open, so a client can
    connect and browse the catalogue before it pays anything -- only running a
    tool costs money.
    """

    def __init__(self, app, price_usd: str | None = None) -> None:
        self.app = app
        self.price_usd = price_usd

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        body = await _read_body(receive)
        replay = _replay(receive, body)
        if not _is_tool_call(body):
            await self.app(scope, replay, send)
            return

        headers = {key.lower(): value for key, value in (scope.get("headers") or [])}
        host = (headers.get(b"x-forwarded-host") or headers.get(b"host") or b"localhost").decode()
        proto = (headers.get(b"x-forwarded-proto") or b"https").decode()
        path = scope.get("path") or "/"
        resource_url = f"{proto}://{host}{path}"

        required = requirements(resource_url, self.price_usd)
        payload = _payment_payload((headers.get(b"x-payment") or b"").decode() or None)

        if payload is None:
            await self._reject(send, resource_url, "Payment Required")
            return

        verdict = await verify(payload, required)
        if not verdict.get("isValid"):
            reason = verdict.get("invalidReason") or "payment rejected by facilitator"
            await self._reject(send, resource_url, f"Invalid payment: {reason}")
            return

        settled = await settle(payload, required)
        if not settled.get("success"):
            reason = settled.get("errorReason") or "settlement failed"
            await self._reject(send, resource_url, f"Settlement failed: {reason}")
            return

        receipt = base64.b64encode(json.dumps({
            "success": True,
            "transaction": settled.get("transaction"),
            "network": required["network"],
            "payer": settled.get("payer"),
        }).encode()).decode()

        async def send_with_receipt(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                message["headers"].append((b"x-payment-response", receipt.encode()))
            await send(message)

        await self.app(scope, replay, send_with_receipt)

    async def _reject(self, send, resource_url: str, error: str) -> None:
        body = json.dumps(challenge(resource_url, self.price_usd, error)).encode()
        await send({
            "type": "http.response.start",
            "status": 402,
            "headers": [(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


def wrap_app(app, price_usd: str | None = None):
    """Wrap the ASGI app when payments are configured, otherwise return it as is."""
    if not enabled():
        return app
    return PaymentMiddleware(app, price_usd)


def pricing_note() -> str:
    """One line for ``/health`` and the landing page."""
    if not enabled():
        return "free: every tool may be called without payment"
    return (f"{price_atomic()} atomic units of {asset()} ({network()}) "
            f"per tools/call, paid to {pay_to()}")
