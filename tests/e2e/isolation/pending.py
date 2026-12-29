"""
Every route and MCP tool not yet classified by an area module.

Each entry here answers whatever any signed-in caller asks, whoever owns the
data -- the state of the whole application before it knew more than one user.
An area made per-user deletes its entries here and adds its cases to a module
of its own beside this one; the harness fails on an entry naming something
the app no longer serves, so this list can only shrink. Grouped by the module
defining the endpoint.
"""

from __future__ import annotations

# api/unlock.py. Each acts on the caller's own ways in, or is the operator's;
# tests/pg/test_unlock_pg.py and test_unlock_people_pg.py hold them to that
# with real devices, which the world of this harness does not have yet.
PENDING_ROUTES: frozenset[str] = frozenset({
    "DELETE /api/unlock/agent-keys/{key_id}",
    "DELETE /api/unlock/approvals/{approval_id}",
    "DELETE /api/unlock/devices/{opener_id}",
    "GET /api/admin/unlock",
    "GET /api/unlock/agent-keys",
    "GET /api/unlock/approvals",
    "GET /api/unlock/approvals/{approval_id}",
    "GET /api/unlock/devices",
    "GET /api/unlock/history",
    "GET /api/unlock/start-over",
    "GET /api/unlock/state",
    "GET /api/unlock/transport",
    "PATCH /api/unlock/devices/{opener_id}",
    "POST /api/admin/users/{user_id}/custody",
    "POST /api/unlock",
    "POST /api/unlock/agent-keys",
    "POST /api/unlock/approvals",
    "POST /api/unlock/approvals/{approval_id}/approve",
    "POST /api/unlock/approvals/{approval_id}/refuse",
    "POST /api/unlock/devices",
    "POST /api/unlock/locks/change",
    "POST /api/unlock/mail-key",
    "POST /api/unlock/mail-key/prove",
    "POST /api/unlock/parked/{parked_id}/open",
    "POST /api/unlock/proof",
    "POST /api/unlock/setup",
    "POST /api/unlock/sign-out",
    "POST /api/unlock/start-over",
})

PENDING_TOOLS: frozenset[str] = frozenset()
