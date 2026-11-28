"""HTTP hosting glue shared by every entry point of this server.

An MCP server speaks stdio by default, which is useless on a host: the platform
starts the process, expects it to bind a port, and probes it over HTTP. Three
things are missing from the SDK defaults and are added here:

* **The port.** Render (and every container platform) injects ``PORT`` and
  considers the service dead if nobody listens on it. FastMCP reads host/port
  from ``FASTMCP_HOST``/``FASTMCP_PORT`` only, so ``$PORT`` is applied here.
* **A health check.** ``GET /health`` answers ``200`` with a tiny JSON body, so
  the platform's probe -- and a human with curl -- gets a definite answer.
* **A landing page.** ``GET /`` lists the tools in plain HTML. An MCP endpoint
  cannot be opened in a browser (it wants a JSON-RPC POST with a specific
  ``Accept`` header), so without this page a working server looks broken.

The transport stays stdio for local use; nothing here changes that path.
"""

import html
import os
from typing import Any, Mapping
from urllib.parse import urlsplit

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

DEFAULT_PORT = 8000
HTTP_TRANSPORTS = ("sse", "streamable-http")
# Variables that describe the public hostname of an instance. Render sets
# ``RENDER_EXTERNAL_HOSTNAME``, Hugging Face Spaces sets ``SPACE_HOST`` and
# Vercel sets ``VERCEL_URL`` / ``VERCEL_PROJECT_PRODUCTION_URL``, so all three
# hosts work with no configuration of ours.
PUBLIC_HOST_VARS = (
    "MCP_PUBLIC_HOST",
    "MCP_ALLOWED_HOSTS",
    "SPACE_HOST",
    "RENDER_EXTERNAL_HOSTNAME",
    "RENDER_EXTERNAL_URL",
    "VERCEL_URL",
    "VERCEL_PROJECT_PRODUCTION_URL",
    "VERCEL_BRANCH_URL",
)
# Hosts that are always legitimate: the platform's own probe and local use.
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")

_LANDING = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>{name}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body {{ font: 16px/1.5 -apple-system, Segoe UI, Roboto, sans-serif;
         margin: 0 auto; max-width: 46rem; padding: 2rem 1.25rem; color: #1c1c1e; }}
  code, pre {{ background: #f4f4f5; border-radius: 6px; }}
  code {{ padding: .1rem .35rem; }}
  pre {{ padding: .85rem 1rem; overflow-x: auto; }}
  .ok {{ color: #0a7d33; font-weight: 600; }}
  li {{ margin: .55rem 0; }}
  .d {{ color: #555; display: block; font-size: .92em; }}
  h1 {{ font-size: 1.5rem; margin-bottom: .25rem; }}
  .sub {{ color: #666; margin-top: 0; }}
</style>
<h1>{name}</h1>
<p class="sub"><span class="ok">&#10003; running</span> &middot; MCP over Streamable HTTP</p>
<h2>Connect a client</h2>
<pre>url: {endpoint}&#10;transport: streamable-http</pre>
<p>Endpoint for HTTP clients: <code>POST {path}</code>. Pay-per-call is not
enabled on this instance: every tool is free to call.</p>
<h2>Tools in this server ({count})</h2>
<ul>{tools}</ul>
<p><a href="/health">/health</a> returns the machine-readable status.</p>
</html>
"""


def listen_address(environ: Mapping[str, str] | None = None) -> tuple[str, int]:
    """Host and port to bind, honouring the platform's ``PORT`` convention.

    ``PORT`` wins over ``MCP_PORT`` because that is the variable hosting
    platforms actually set. The default host is ``0.0.0.0``: this function is
    only consulted for HTTP transports, where being reachable from outside the
    container is the point (the Dockerfile and Render both rely on it). Set
    ``MCP_HOST=127.0.0.1`` to keep an HTTP instance on loopback.
    """
    env = os.environ if environ is None else environ

    # A blank variable is not a port: skip it and look at the next one.
    port_text = ""
    for key in ("PORT", "MCP_PORT"):
        candidate = (env.get(key) or "").strip()
        if candidate:
            port_text = candidate
            break
    if not port_text:
        port = DEFAULT_PORT
    else:
        try:
            port = int(port_text)
        except ValueError:
            raise ValueError(f"PORT/MCP_PORT must be an integer, got {port_text!r}") from None
        if not 1 <= port <= 65535:
            raise ValueError(f"PORT/MCP_PORT out of range: {port}")

    host = (env.get("MCP_HOST") or env.get("HOST") or "").strip() or "0.0.0.0"
    return host, port


def allowed_hosts(
    environ: Mapping[str, str] | None = None,
    host: str | None = None,
    port: int | None = None,
) -> list[str]:
    """Host header values the MCP endpoint accepts.

    FastMCP turns on DNS-rebinding protection by default and only allows
    ``localhost``/``127.0.0.1``, so on a real hostname every request would be
    refused with ``421 Misdirected Request`` -- a failure that looks like a
    broken deployment. The public hostname is taken from the environment
    (``RENDER_EXTERNAL_HOSTNAME`` is set by Render), and the trailing ``:*``
    form is the only wildcard the middleware understands, so each name is listed
    both bare and with any port.
    """
    env = os.environ if environ is None else environ
    if host is None or port is None:
        host, port = listen_address(env)

    names: list[str] = []
    for key in PUBLIC_HOST_VARS:
        for piece in (env.get(key) or "").split(","):
            piece = piece.strip()
            if not piece:
                continue
            # Accept a full URL as well as a bare hostname.
            if "//" in piece:
                piece = urlsplit(piece).netloc or piece
            piece = piece.split("/")[0].strip()
            if piece:
                names.append(piece)
    if host and host not in ("0.0.0.0", "::", ""):
        names.append(host)

    out: list[str] = []
    for name in list(LOCAL_HOSTS) + names:
        for value in (name, f"{name}:{port}", f"{name}:*"):
            if value not in out:
                out.append(value)
    return out


def dns_protection_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """``MCP_DNS_PROTECTION=false`` turns the Host check off entirely."""
    env = os.environ if environ is None else environ
    raw = (env.get("MCP_DNS_PROTECTION") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def transport_from_env(environ: Mapping[str, str] | None = None) -> str:
    """Normalised transport name from ``MCP_TRANSPORT`` (default ``stdio``)."""
    env = os.environ if environ is None else environ
    raw = (env.get("MCP_TRANSPORT") or "stdio").strip().lower() or "stdio"
    if raw in ("http", "streamable_http", "streamablehttp"):
        return "streamable-http"
    if raw in ("stdio", "sse", "streamable-http"):
        return raw
    return "stdio"


def _stateless(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    raw = (env.get("MCP_STATELESS") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


async def _tool_rows(server: Any) -> list[dict[str, str]]:
    try:
        tools = await server.list_tools()
    except Exception:  # noqa: BLE001 - a landing page must never fail the process
        return []
    rows = []
    for tool in tools:
        description = (getattr(tool, "description", "") or "").strip().split("\n")[0]
        rows.append({"name": str(getattr(tool, "name", "?")), "description": description})
    return rows


def pricing_note() -> str:
    """What a call costs on this instance; apps with ``payments.py`` own the text."""
    try:
        from . import payments
    except ImportError:
        return "free (no pay-per-call on this host)"
    return payments.pricing_note()


def register_pages(server: Any, name: str) -> None:
    """Add ``/health`` and ``/`` to a FastMCP server.

    Must be called before the HTTP app is built: ``custom_route`` appends to the
    list of routes the app is constructed from.
    """

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        rows = await _tool_rows(server)
        return JSONResponse({
            "status": "ok",
            "server": name,
            "transport": "streamable-http",
            "tools": [row["name"] for row in rows] or None,
            "count": len(rows),
            "endpoint": "/mcp",
            "pricing": pricing_note(),
        })

    @server.custom_route("/", methods=["GET"])
    async def index(request: Request) -> HTMLResponse:
        rows = await _tool_rows(server)
        url = str(request.base_url).rstrip("/") + "/mcp"
        items = "".join(
            "<li><code>{}</code><span class=\"d\">{}</span></li>".format(
                html.escape(row["name"]), html.escape(row["description"])
            )
            for row in rows
        ) or "<li>tool list unavailable</li>"
        return HTMLResponse(_LANDING.format(
            name=html.escape(name),
            endpoint=html.escape(url),
            path="/mcp",
            count=len(rows),
            tools=items,
        ))


def serve(server: Any, transport: str = "stdio", name: str = "mcp-server") -> None:
    """Run ``server`` with the given transport, wired for hosting when needed."""
    if transport not in HTTP_TRANSPORTS:
        server.run("stdio")
        return

    host, port = listen_address()
    server.settings.host = host
    server.settings.port = port
    server.settings.stateless_http = _stateless()
    server.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=dns_protection_enabled(),
        allowed_hosts=allowed_hosts(host=host, port=port),
    )
    register_pages(server, name)

    # An app may ship ``payments.py``. When it does and ``X402_PAY_TO`` is set,
    # every POST (i.e. every tools/call) must carry a valid x402 payment, so the
    # app is served through that gate instead of FastMCP's own runner.
    try:
        from . import payments
    except ImportError:
        payments = None
    if payments is not None and payments.enabled():
        uvicorn.run(payments.wrap_app(server.streamable_http_app()),
                    host=host, port=port, log_level="info")
        return
    server.run(transport)
