"""profiles.list: the upstream roster with the fields the desktop roster expects."""

from __future__ import annotations

from typing import Any

from hermes_plus.adapter.profiles import normalize_profile_row
from hermes_plus.rpc.context import RpcContext, require_upstream
from hermes_plus.rpc.registry import method


@method("profiles.list")
async def profiles_list(ctx: RpcContext, params: dict[str, Any]) -> dict[str, Any]:
    upstream = require_upstream(ctx, "profiles.list")
    reply = await upstream.call("profiles.list", params)
    rows = reply.get("profiles")
    if isinstance(rows, list):
        reply = {**reply, "profiles": [
            normalize_profile_row(row) if isinstance(row, dict) else row for row in rows
        ]}
    return reply
