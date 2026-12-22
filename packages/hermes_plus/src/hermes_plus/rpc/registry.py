"""Method table and dispatch for the newline-delimited JSON-RPC 2.0 surface."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Callable
from typing import Any

from hermes_plus.rpc.context import RpcContext, UpstreamRpcError
from hermes_plus.rpc.errors import (
    INTERNAL,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    RpcFault,
)

log = logging.getLogger(__name__)

NAMESPACES = (
    "fork.bot.identity", "fork.memory", "fork.onboarding", "fork.approvals", "fork.routines",
    "fork.browser", "fork.computer",
    "bots_team", "bots_mailbox", "mcp_apps",
)
# Upstream owns these namespaces; plus may add individual methods there, but the
# multiplexer must keep routing every other name in them to the stock gateway.
SHARED_NAMESPACES = ("session", "bot_relay", "delegation", "profiles")

Handler = Callable[[RpcContext, dict[str, Any]], Any]
_handlers: dict[str, Handler] = {}


def method(name: str) -> Callable[[Handler], Handler]:
    if not name.startswith(tuple(f"{ns}." for ns in NAMESPACES + SHARED_NAMESPACES)):
        raise ValueError(f"{name} is outside the plus RPC surface")

    def register(fn: Handler) -> Handler:
        if name in _handlers:
            raise ValueError(f"{name} is registered twice")
        _handlers[name] = fn
        return fn

    return register


def methods() -> tuple[str, ...]:
    return tuple(sorted(_handlers))


# Plugins/extensions register their own methods here through
# `register_plugin_method` at register(ctx) time — the sanctioned door that keeps
# a plugin's RPC surface in the plugin, out of core handler modules, and off the
# contracted import-time surface that `methods()` pins.
PLUGIN_METHOD_PREFIX = "plugin."


def register_plugin_method(name: str, handler: Handler) -> None:
    """Register one plugin method, `plugin.<plugin_id>.<action>`.

    Handlers get the same (ctx, params) contract as core handlers and the same
    dispatch (param dicts, JSON-safe results, RpcFault errors); `owns()` claims
    a plugin method only once it is actually registered, so an unregistered
    plugin's namespace keeps flowing upstream.
    """
    if not name.startswith(PLUGIN_METHOD_PREFIX) or name.count(".") < 2:
        raise ValueError(f"{name} is not a plugin method name (plugin.<plugin_id>.<action>)")
    if name in _handlers:
        raise ValueError(f"{name} is registered twice")
    _handlers[name] = handler


def unregister_plugin_methods(prefix: str) -> int:
    """Drop every method under one `plugin.<plugin_id>.` prefix (plugin unload /
    re-register). Returns how many were removed."""
    stale = [name for name in _handlers if name.startswith(prefix)]
    for name in stale:
        del _handlers[name]
    return len(stale)


def owns(name: str, capabilities: Any = None) -> bool:
    """Whether the plus gateway claims this method name or namespace."""
    if any(name.startswith(f"{namespace}.") for namespace in NAMESPACES):
        return True
    known = capabilities is None or getattr(capabilities, "known", True)
    if any(name.startswith(f"{namespace}.") for namespace in SHARED_NAMESPACES):
        # A registered shared-namespace handler intentionally wraps or extends
        # stock (e.g. profiles.list adds fields upstream main dropped). Claim it
        # only on a KNOWN upstream: when the capability probe failed we never
        # saw what stock owns, and answering `session.*` ourselves would shadow
        # a live stock method.
        return name in _handlers and known
    if capabilities is not None:
        methods = getattr(capabilities, "methods", capabilities)
        if isinstance(methods, (set, list, tuple, dict)) and name in methods:
            return False
    return name in _handlers


def _reply(rid: Any, *, result: Any = None, fault: RpcFault | None = None) -> str:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
    if fault is not None:
        body["error"] = fault.to_error()
    else:
        body["result"] = result
    try:
        return json.dumps(body, ensure_ascii=False)
    except (TypeError, ValueError):
        log.exception("rpc reply for id %r is not serialisable", rid)
        return json.dumps({"jsonrpc": "2.0", "id": rid, "error": RpcFault(INTERNAL, "internal error").to_error()})


async def _dispatch(ctx: RpcContext, message: Any) -> str | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        rid = message.get("id") if isinstance(message, dict) else None
        return _reply(rid, fault=RpcFault(INVALID_REQUEST, "invalid request"))

    rid = message.get("id")
    notification = "id" not in message
    name = message["method"]
    try:
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RpcFault(INVALID_PARAMS, "params must be an object")
        handler = _handlers.get(name)
        if handler is None:
            # Forward unknown methods to upstream if available, like the multiplexer does.
            if ctx.upstream is not None:
                result = await ctx.upstream.call(name, params)
            else:
                raise RpcFault(METHOD_NOT_FOUND, f"unknown method {name}")
        else:
            if inspect.iscoroutinefunction(handler):
                result = await handler(ctx, params)
            else:
                result = await asyncio.to_thread(handler, ctx, params)
    except RpcFault as fault:
        failure: RpcFault | None = fault
    except UpstreamRpcError as err:
        failure = RpcFault(err.code, err.message, err.data)
    except Exception:
        log.exception("rpc method %s failed", name)
        failure = RpcFault(INTERNAL, "internal error")
    else:
        return None if notification else _reply(rid, result=result)
    return None if notification else _reply(rid, fault=failure)


async def dispatch(ctx: RpcContext, request: dict[str, Any]) -> dict[str, Any] | None:
    """Dispatch one parsed JSON-RPC request and return its response object."""
    serialized = await _dispatch(ctx, request)
    return json.loads(serialized) if serialized is not None else None


async def handle_text(ctx: RpcContext, text: str) -> str | None:
    try:
        payload = json.loads(text)
    except ValueError:
        return _reply(None, fault=RpcFault(PARSE_ERROR, "parse error"))
    if isinstance(payload, list):
        if not payload:
            return _reply(None, fault=RpcFault(INVALID_REQUEST, "empty batch"))
        replies = [reply for reply in [await _dispatch(ctx, item) for item in payload] if reply is not None]
        return f"[{','.join(replies)}]" if replies else None
    return await _dispatch(ctx, payload)
