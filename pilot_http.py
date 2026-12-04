"""ads-pilot HTTP entry point: the slim MCP surface behind a bearer token.

Why not `server.py serve --transport http`? Upstream mounts the MCP app inside
FastAPI, which does not run the MCP app's lifespan, so every request fails with
"Task group is not initialized" (HTTP 500). Here the MCP Starlette app *is* the
ASGI app, wrapped by a tiny middleware that

* answers GET /healthz without auth (used by deploy/update.sh; only ok/commit),
* serves staged media under /media/ without auth (ad platforms fetch it),
* requires `Authorization: Bearer $MCP_PROXY_TOKEN` on everything else,
* sets the self-host principal's role from MCP_ADS_ROLE (viewer|editor|admin).

Environment (normally /etc/ads-mcp/mcp-ads.env):
    MCP_PROXY_TOKEN   required; the connector sends it as a bearer token
    MCP_BIND          default 127.0.0.1 (0.0.0.0 to serve the LAN / tunnel)
    MCP_PORT          default 8000
    MCP_ADS_ROLE      default admin; viewer makes every write action refuse
    ALLOWED_HOSTS     extra Host headers accepted (comma separated)
    plus the usual GOOGLE_* credentials, see .env.example
"""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))


def _commit() -> str:
    try:
        return subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", ROOT, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
    except Exception:
        return "unknown"


def _json_response(status: int, payload: dict):
    body = json.dumps(payload).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]

    async def respond(send):
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    return respond


def build_app():
    token = os.environ.get("MCP_PROXY_TOKEN", "").strip()
    if not token:
        raise SystemExit("MCP_PROXY_TOKEN is empty: refusing to serve live ad accounts without auth.")

    role = os.environ.get("MCP_ADS_ROLE", "admin").strip().lower() or "admin"
    if role not in ("viewer", "editor", "admin"):
        raise SystemExit(f"MCP_ADS_ROLE must be viewer, editor or admin, got {role!r}")

    # Loopback with any port (local checks, a reverse proxy on the same box);
    # must be set before mcp_instance is imported.
    extra = [h for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()]
    for host in ("127.0.0.1:*", "localhost:*"):
        if host not in extra:
            extra.append(host)
    os.environ["ALLOWED_HOSTS"] = ",".join(extra)

    import credentials_env

    type(credentials_env.PRINCIPAL).role = role

    from mcp_instance import build_http_app
    from slim_mcp import slim_mcp

    inner = build_http_app(slim_mcp)

    import mcp_server  # noqa: F401  - registers every tool on the full instance
    from mcp_instance import mcp
    from pilot_registry import PILOT_ACTIONS

    registered = mcp._tool_manager._tools
    pilot_ok = all(n in registered for n in PILOT_ACTIONS)
    health = {"ok": True, "commit": _commit(), "pilot_ok": pilot_ok}

    media_app = None
    media_dir = os.path.join(os.environ.get("MCP_ADS_HOME") or os.path.expanduser("~/.mcp-ads"), "media")
    if os.path.isdir(media_dir):
        from starlette.staticfiles import StaticFiles

        media_app = StaticFiles(directory=media_dir)

    async def app(scope, receive, send):
        kind = scope["type"]
        if kind == "lifespan":
            return await inner(scope, receive, send)
        if kind != "http":  # no websockets or anything else
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        path = scope.get("path", "")
        if path in ("/healthz", "/healthz/"):
            return await _json_response(200, health)(send)
        if media_app is not None and path.startswith("/media/") and scope.get("method") in ("GET", "HEAD"):
            sub = dict(scope, path=path[len("/media"):], root_path=scope.get("root_path", "") + "/media")
            return await media_app(sub, receive, send)
        auth = b""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                auth = value
                break
        scheme, _, presented = auth.partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(presented.strip(), token.encode()):
            return await _json_response(401, {"error": "unauthorized"})(send)
        return await inner(scope, receive, send)

    return app


def main() -> int:
    sys.path.insert(0, ROOT)
    from dotenv import load_dotenv

    load_dotenv(os.path.join(ROOT, ".env"), override=False)
    import uvicorn

    app = build_app()
    uvicorn.run(
        app,
        host=os.environ.get("MCP_BIND", "127.0.0.1"),
        port=int(os.environ.get("MCP_PORT", "8000")),
        log_level=os.environ.get("MCP_LOG_LEVEL", "info"),
        proxy_headers=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
