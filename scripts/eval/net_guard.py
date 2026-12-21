"""Import this FIRST in the eval runner: the real model and nothing else.

The eval set runs the real graph against the real model (OpenRouter). Everything
else the bot would reach is refused the way scripts/no_network.py refuses it:

* No database, Whapi, embedding or alert credentials: those variables are blanked
  before app.config is imported, so even a lost stub holds no URL or token.
* Python sockets to anything but loopback and the OpenRouter host are refused and
  counted; psycopg is refused outright.

A run ends with `net_guard.report()`, which prints what was tried and returns
False if anything but OpenRouter was reached - which fails the run.
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import Any

if "app.config" in sys.modules:
    raise RuntimeError("net_guard must be imported before app.config")

_BLANKED = (
    "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_DB_URL",
    "WHAPI_API_TOKEN", "WHAPI_WEBHOOK_SECRET", "WHAPI_SENDER_PHONE",
    "OPENAI_API_KEY", "EMBEDDING_API_KEY", "TRANSCRIPTION_API_KEY",
    "SUGGEST_SECRET", "ADMIN_PREVIEW_SECRET", "HEALTH_DETAILS_KEY", "BOT_ALLOWED_NUMBERS",
    "INTERNAL_NUMBERS", "MONITOR_API_KEY",
)
for _name in _BLANKED:
    os.environ[_name] = ""
# Nothing the eval does may write the event log or read pricing rules from a table.
os.environ["MONITOR_EVENTS_ENABLED"] = "false"
os.environ["RULES_FROM_DB"] = "false"
os.environ["CALL_CONTEXT_ENABLED"] = "false"

ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost", "openrouter.ai"}
ATTEMPTS: list[str] = []
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _allowed(host: Any) -> bool:
    name = host.decode() if isinstance(host, bytes) else str(host)
    return name in ALLOWED_HOSTS or name.endswith(".openrouter.ai")


def _guard(address: Any) -> None:
    host = address[0] if isinstance(address, tuple) else str(address)
    # A resolved IP is allowed only if getaddrinfo was asked for an allowed name;
    # the resolver below records the names it let through.
    if _allowed(host) or host in _RESOLVED:
        return
    ATTEMPTS.append(str(host))
    raise ConnectionRefusedError(f"net_guard: {host}")


_RESOLVED: set[str] = set()


def _connect(self, address):  # noqa: ANN001
    _guard(address)
    return _real_connect(self, address)


def _connect_ex(self, address):  # noqa: ANN001
    _guard(address)
    return _real_connect_ex(self, address)


def _getaddrinfo(host, *a, **kw):  # noqa: ANN001
    if host is not None and not _allowed(host):
        ATTEMPTS.append(str(host))
        raise socket.gaierror(f"net_guard: {host}")
    result = _real_getaddrinfo(host, *a, **kw)
    for entry in result:
        _RESOLVED.add(str(entry[4][0]))
    return result


socket.socket.connect = _connect  # type: ignore[method-assign]
socket.socket.connect_ex = _connect_ex  # type: ignore[method-assign]
socket.getaddrinfo = _getaddrinfo  # type: ignore[assignment]

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore[assignment]

if psycopg is not None:
    def _no_pg(*a, **kw):  # noqa: ANN001, ANN002, ANN003
        ATTEMPTS.append("postgres")
        raise psycopg.OperationalError("net_guard: postgres")

    async def _no_pg_async(*a, **kw):  # noqa: ANN001, ANN002, ANN003
        _no_pg()

    psycopg.connect = _no_pg  # type: ignore[assignment]
    psycopg.AsyncConnection.connect = _no_pg_async  # type: ignore[method-assign,assignment]

REPO = Path(__file__).resolve().parents[2]


def report() -> bool:
    if ATTEMPTS:
        hosts = sorted(set(ATTEMPTS))
        print(f"FAIL  net_guard: {len(ATTEMPTS)} attempts to reach {hosts}: only OpenRouter is allowed")
        return False
    print("PASS  net_guard: nothing but OpenRouter was reached")
    return True
