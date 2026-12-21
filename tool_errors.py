"""ads-pilot: tell the client why a tool failed, without leaking credentials.

mcp 2.x after 2.0 answers any unexpected exception with a bare "Error executing
tool <name>" and keeps the reason in the server log. The slim dispatchers forward
ordinary ValueErrors ("match_type must be BROAD, PHRASE or EXACT", "X is not
available, use Y instead", an API's own refusal), so the assistant saw a failure
and nothing it could act on. This server has one owner behind a bearer token:
the reason may be shown, credential values may not.
"""

from __future__ import annotations

import os
import re

_MAX_LEN = 800
_WRAPPER = "Error executing tool"
_SECRET_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|API_KEY|_KEY)$")

_SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}"), r"\1 [hidden]"),
    # key=value, key: value, "key": "value" for anything named like a credential
    (re.compile(r"(?i)((?:access_|refresh_|developer[_-]|id_|proxy_|auth_)?token|client_secret|secret|password|"
                r"api[_-]?key|private_key|appsecret_proof)(['\"]?\s*[=:]\s*['\"]?)([^\s'\"&,;}\]]{6,})"),
     r"\1\2[hidden]"),
    (re.compile(r"ya29\.[\w.-]+|1//[\w-]{10,}|GOCSPX-[\w-]+|AIza[\w-]{20,}|EAA[A-Za-z0-9]{20,}|"
                r"sk-[\w-]{16,}|mcp_live_\w+"), "[hidden]"),
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(-----END [^-]*PRIVATE KEY-----|\Z)", re.S), "[hidden]"),
]


def redact(text: str) -> str:
    """Remove credential values: the ones configured here, then anything shaped like one."""
    values = {v.strip() for k, v in os.environ.items() if _SECRET_ENV.search(k) and len(v.strip()) >= 8}
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[hidden]")
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _root(exc: BaseException) -> BaseException:
    """The exception a tool raised, from under the library's own wrappers."""
    for _ in range(10):
        if not (str(exc).startswith(_WRAPPER) and exc.__cause__ is not None):
            break
        exc = exc.__cause__
    return exc


def _text(exc: BaseException) -> str:
    failure = getattr(exc, "failure", None)  # GoogleAdsException: str() is an unreadable tuple
    messages = [str(e.message) for e in getattr(failure, "errors", None) or [] if getattr(e, "message", "")]
    if messages:
        request_id = getattr(exc, "request_id", "")
        return "; ".join(messages) + (f" (request {request_id})" if request_id else "")
    text = str(exc).strip()
    if isinstance(exc, (ValueError, RuntimeError, PermissionError)) and text:
        return text
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def explain(action: str, exc: BaseException) -> str:
    """One readable, credential-free line for a failed action."""
    text = redact(_text(_root(exc)))  # redact before cutting: half a token is still a leak
    if len(text) > _MAX_LEN:
        text = text[:_MAX_LEN] + "..."
    return f"{action} failed: {text}"
