"""BottleCRM MCP server — stdio tools for agents (OpenMausBot, Claude, etc.)."""

from __future__ import annotations

import os
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

BASE = os.environ.get("BOTTLECRM_URL", "").rstrip("/")
TOKEN = os.environ.get("BOTTLECRM_TOKEN", "")
MAX_LIMIT = int(os.environ.get("BOTTLECRM_MAX_LIMIT", "50"))

mcp = FastMCP(
    "bottlecrm",
    instructions=(
        "BottleCRM tools. Prefer list/get and create_task. "
        "Do not invent record ids. Keep limit small. "
        "Prefix marketing follow-up task titles with [MKT] when useful."
    ),
)


def _client() -> httpx.Client:
    if not BASE or not TOKEN:
        raise RuntimeError(
            "Set BOTTLECRM_URL and BOTTLECRM_TOKEN in the environment."
        )
    return httpx.Client(
        base_url=BASE,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        timeout=30.0,
    )


def _clean(params: dict[str, Any] | None) -> dict[str, Any]:
    if not params:
        return {}
    out: dict[str, Any] = {}
    for k, v in params.items():
        if v is None or v == "":
            continue
        if isinstance(v, bool):
            out[k] = str(v).lower()
        else:
            out[k] = v
    return out


def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    with _client() as client:
        r = client.get(path, params=_clean(params))
        _check(r)
        return r.json()


def _patch(path: str, body: dict[str, Any]) -> Any:
    with _client() as client:
        r = client.patch(path, json=body)
        _check(r)
        return r.json()


def _post(path: str, body: dict[str, Any]) -> Any:
    with _client() as client:
        r = client.post(path, json=body)
        _check(r)
        return r.json()



def _check(r: httpx.Response) -> None:
    """Raise with the CRM's own error body so the caller can fix the request."""
    if r.is_error:
        raise RuntimeError(f"BottleCRM HTTP {r.status_code} for {r.request.method} {r.request.url.path}: {r.text[:800]}")


def _extra(extra_json: Any) -> dict[str, Any]:
    """Accept extra_json as a JSON string or as an already-parsed object."""
    import json

    if isinstance(extra_json, str):
        extra_json = json.loads(extra_json)
    if not isinstance(extra_json, dict):
        raise ValueError("extra_json must be a JSON object")
    return extra_json

def _cap(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


@mcp.tool()
def crm_health() -> str:
    """Check BottleCRM URL + token (GET /api/leads/?limit=1)."""
    _get("/api/leads/", {"limit": 1})
    return f"ok base={BASE}"


@mcp.tool()
def crm_list_leads(
    search: str | None = None,
    status: str | None = None,
    limit: int = 20,
) -> Any:
    """List leads. Optional search and status filters."""
    return _get(
        "/api/leads/",
        {"search": search, "status": status, "limit": _cap(limit)},
    )


@mcp.tool()
def crm_get_lead(lead_id: str) -> Any:
    """Get one lead by UUID/id."""
    return _get(f"/api/leads/{lead_id}/")


@mcp.tool()
def crm_update_lead(lead_id: str, fields_json: str) -> Any:
    """PATCH a lead. fields_json is a JSON object of fields to update (e.g. status, title)."""
    import json

    body = json.loads(fields_json)
    if not isinstance(body, dict):
        raise ValueError("fields_json must be a JSON object")
    return _patch(f"/api/leads/{lead_id}/", body)


@mcp.tool()
def crm_list_opportunities(
    open_only: bool | None = True,
    rotten: bool | None = None,
    pipeline: str | None = None,
    search: str | None = None,
    limit: int = 20,
) -> Any:
    """List deals/opportunities. open_only=true excludes won/lost; rotten=true = stalled."""
    params: dict[str, Any] = {
        "limit": _cap(limit),
        "pipeline": pipeline,
        "search": search,
    }
    if open_only is not None:
        params["open"] = open_only
    if rotten is not None:
        params["rotten"] = rotten
    return _get("/api/opportunities/", params)


@mcp.tool()
def crm_get_opportunity(opportunity_id: str) -> Any:
    """Get one opportunity (deal) by id."""
    return _get(f"/api/opportunities/{opportunity_id}/")


@mcp.tool()
def crm_list_tasks(
    status: str | None = None,
    limit: int = 20,
) -> Any:
    """List tasks (follow-ups, work items)."""
    return _get(
        "/api/tasks/",
        {"status": status, "limit": _cap(limit)},
    )


@mcp.tool()
def crm_create_task(
    title: str,
    description: str = "",
    status: str | None = None,
    priority: str | None = None,
    due_date: str | None = None,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a task. Use title prefix [MKT] or [COACH] when useful.

    status: New | In Progress | Completed (default New).
    priority: Low | Medium | High (default Medium).

    due_date: ISO date if your CRM accepts it on this field name.
    extra_json: optional JSON object merged into the body (assignee, links, etc.).
    Field names vary by BottleCRM version — check /schema/ if create returns 400.
    """
    import json

    # BottleCRM requires status and priority on create; default them when omitted.
    body: dict[str, Any] = {
        "title": title,
        "description": description,
        "status": status or "New",
        "priority": priority or "Medium",
    }
    if due_date:
        body["due_date"] = due_date
    if extra_json:
        body.update(_extra(extra_json))
    return _post("/api/tasks/", body)


@mcp.tool()
def crm_update_task(
    task_id: str,
    status: str | None = None,
    description: str | None = None,
    title: str | None = None,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """PATCH a task (status, description, title, or extra fields via extra_json)."""
    import json

    body: dict[str, Any] = {}
    if status is not None:
        body["status"] = status
    if description is not None:
        body["description"] = description
    if title is not None:
        body["title"] = title
    if extra_json:
        body.update(_extra(extra_json))
    if not body:
        raise ValueError("Provide at least one field to update")
    return _patch(f"/api/tasks/{task_id}/", body)


@mcp.tool()
def crm_list_accounts(
    search: str | None = None,
    limit: int = 20,
) -> Any:
    """List accounts/companies."""
    return _get(
        "/api/accounts/",
        {"search": search, "limit": _cap(limit)},
    )


@mcp.tool()
def crm_get_account(account_id: str) -> Any:
    """Get one account (often includes related contacts/opportunities)."""
    return _get(f"/api/accounts/{account_id}/")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
