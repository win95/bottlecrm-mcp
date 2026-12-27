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



# Title prefix -> agent user email (org profiles created for each bot).
PREFIX_AGENT_EMAIL = {
    "[COACH]": os.environ.get("BOTTLECRM_AGENT_COACH", "coach-agent@localhost"),
    "[RESEARCH]": os.environ.get("BOTTLECRM_AGENT_RESEARCH", "research-agent@localhost"),
    "[MKT]": os.environ.get("BOTTLECRM_AGENT_CONTENT", "content-agent@localhost"),
    "[LIFE]": os.environ.get("BOTTLECRM_AGENT_LIFECYCLE", "lifecycle-agent@localhost"),
    "[PROSPECT]": os.environ.get("BOTTLECRM_AGENT_PROSPECTOR", "prospector-agent@localhost"),
}
AGENT_NAME_EMAIL = {
    "sales coach": "coach-agent@localhost",
    "coach": "coach-agent@localhost",
    "researcher": "research-agent@localhost",
    "research": "research-agent@localhost",
    "content": "content-agent@localhost",
    "lifecycle": "lifecycle-agent@localhost",
    "prospector": "prospector-agent@localhost",
}


def _org_profiles() -> list[dict[str, Any]]:
    """Active org profiles (id + user__email). GET /api/leads/ lists them for any member."""
    data = _get("/api/leads/", {"limit": 1})
    users = data.get("users") if isinstance(data, dict) else None
    return [u for u in (users or []) if isinstance(u, dict)]


def _profile_id_for(value: str) -> str:
    """Resolve a profile UUID, user email, or agent name to a profile UUID."""
    import re

    v = str(value).strip()
    if re.fullmatch(r"[0-9a-fA-F-]{32,36}", v):
        return v
    email = AGENT_NAME_EMAIL.get(v.casefold(), v).casefold()
    for u in _org_profiles():
        if str(u.get("user__email", "")).casefold() == email:
            return str(u["id"])
    raise ValueError(f"No active CRM profile found for assignee {value!r}")


def _resolve_assignees(value: Any) -> list[str]:
    import json

    if isinstance(value, str) and value.strip().startswith("["):
        value = json.loads(value)
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("id") or item.get("email") or ""
        if item:
            out.append(_profile_id_for(str(item)))
    return out


def _prefix_assignee(title: str) -> str | None:
    t = (title or "").strip().upper()
    for prefix, email in PREFIX_AGENT_EMAIL.items():
        if t.startswith(prefix):
            try:
                return _profile_id_for(email)
            except Exception:
                return None
    return None


def _find_created_task(title: str) -> dict[str, Any] | None:
    try:
        data = _get("/api/tasks/", {"limit": 50})
    except Exception:
        return None
    tasks = data.get("tasks") if isinstance(data, dict) else None
    matches = [t for t in (tasks or []) if isinstance(t, dict) and t.get("title") == title]
    if not matches:
        return None
    matches.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
    return matches[0]


def _lead_rows(payload: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        for key in ("open_leads", "close_leads"):
            block = payload.get(key)
            if isinstance(block, dict):
                rows.extend(x for x in (block.get(key) or []) if isinstance(x, dict))
            elif isinstance(block, list):
                rows.extend(x for x in block if isinstance(x, dict))
        if isinstance(payload.get("leads"), list):
            rows.extend(x for x in payload["leads"] if isinstance(x, dict))
    elif isinstance(payload, list):
        rows.extend(x for x in payload if isinstance(x, dict))
    return rows


def _norm(value: Any) -> str:
    return str(value or "").strip().casefold()


def _find_duplicate_lead(email: str | None, company_name: str | None, title: str | None):
    """Return (matched_by, lead) for an existing visible lead, else None."""
    if email and email.strip():
        rows = _lead_rows(_get("/api/leads/", {"search": email.strip(), "limit": 20}))
        for row in rows:
            if _norm(row.get("email")) == _norm(email):
                return "email", row
        return None
    if company_name and company_name.strip():
        field, term = "company_name", company_name.strip()
    elif title and title.strip():
        field, term = "title", title.strip()
    else:
        return None
    rows = _lead_rows(_get("/api/leads/", {"search": term, "limit": 20}))
    for row in rows:
        if _norm(row.get(field)) == _norm(term):
            return field, row
    if field == "title":
        # BottleCRM search covers name/company/email but not title: scan visible leads.
        for row in _lead_rows(_get("/api/leads/", {"limit": 1000})):
            if _norm(row.get("title")) == _norm(term):
                return "title", row
    return None


def _lead_sources() -> list[dict[str, Any]]:
    try:
        data = _get("/api/leads/sources/")
    except Exception:
        return []
    srcs = data.get("sources") if isinstance(data, dict) else data
    return [x for x in (srcs or []) if isinstance(x, dict) and x.get("is_active", True)]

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
    assigned_to: str | list[str] | None = None,
    account: str | None = None,
    opportunity: str | None = None,
    lead: str | None = None,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a task. Use title prefix [MKT] or [COACH] when useful.

    status: New | In Progress | Completed (default New).
    priority: Low | Medium | High (default Medium).

    due_date: ISO date if your CRM accepts it on this field name.
    assigned_to: profile UUID, agent email (e.g. coach-agent@localhost) or agent
        name (e.g. "Sales Coach"); a list of those is accepted too. When omitted,
        the assignee is chosen from the title prefix: [COACH] -> coach-agent,
        [RESEARCH] -> research-agent, [MKT] -> content-agent, [LIFE] -> lifecycle-agent,
        [PROSPECT] -> prospector-agent (@localhost).
    account / opportunity / lead: UUID of the parent record. BottleCRM links a
        task to at most ONE parent, so pass only one of them.
    extra_json: optional JSON object merged into the body (assignee, links, etc.).
    Field names vary by BottleCRM version — check /schema/ if create returns 400.

    Returns the CRM response plus "task" (the created task, found by title) when
    it can be located, because POST /api/tasks/ only answers with a message.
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
    for key, value in (("account", account), ("opportunity", opportunity), ("lead", lead)):
        if value:
            body[key] = value
    if extra_json:
        body.update(_extra(extra_json))
    if assigned_to:
        body["assigned_to"] = assigned_to
    notes: list[str] = []
    if body.get("assigned_to"):
        body["assigned_to"] = _resolve_assignees(body["assigned_to"])
    else:
        auto = _prefix_assignee(title)
        if auto:
            body["assigned_to"] = [auto]
            notes.append("assigned_to set automatically from the title prefix")
    parents = [k for k in ("account", "opportunity", "case", "lead", "project") if body.get(k)]
    if len(parents) > 1:
        raise ValueError(
            "A BottleCRM task links to at most one parent; pass only one of " + ", ".join(parents)
        )
    result = _post("/api/tasks/", body)
    if isinstance(result, dict):
        result = dict(result)
        task = _find_created_task(title)
        if task:
            result["task"] = task
            result["id"] = task.get("id")
        if notes:
            result["notes"] = notes
    return result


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


@mcp.tool()
def crm_create_lead(
    title: str,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    company_name: str | None = None,
    website: str | None = None,
    industry: str | None = None,
    source: str | None = None,
    status: str | None = None,
    rating: str | None = None,
    description: str | None = None,
    dedupe: bool = True,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a lead in BottleCRM, skipping duplicates by default.

    title: required lead title (e.g. "Le Hoang Nam - The Coffee House [DEMO]").
    industry: BottleCRM choice, e.g. FOOD & BEVERAGE (case-insensitive).
    source: an org lead-source key or label (e.g. "other", "Google ads"). A free
        text source such as "Google Maps" is stored as source "other" and the
        original text goes to source_detail.
    status: assigned | in process | recycled | closed (avoid "converted").
    rating: HOT | WARM | COLD.
    dedupe: True (default) = if a visible lead already has the same email
        (case-insensitive), or, when no email is given, the same company_name
        (or the same title when no company_name), nothing is created and the
        tool returns {"duplicate": true, "matched_by": ..., "lead": <existing>}.
    extra_json: optional JSON object merged into the body (city, job_title,
        source_detail, source_ref, ...).

    On success returns {"duplicate": false, "id": ..., "lead": <created lead>}.
    The new lead is created by the MCP token's user, so it is visible to it.
    """
    if not title or not title.strip():
        raise ValueError("title is required")
    if dedupe:
        hit = _find_duplicate_lead(email, company_name, title)
        if hit:
            matched_by, existing = hit
            return {"duplicate": True, "matched_by": matched_by, "lead": existing}

    body: dict[str, Any] = {"title": title.strip()}
    for key, value in (
        ("first_name", first_name),
        ("last_name", last_name),
        ("email", email),
        ("phone", phone),
        ("company_name", company_name),
        ("website", website),
        ("description", description),
    ):
        if value is not None and str(value).strip() != "":
            body[key] = str(value).strip()
    if industry and industry.strip():
        body["industry"] = industry.strip().upper()
    if rating and rating.strip():
        body["rating"] = rating.strip().upper()
    if status and status.strip():
        body["status"] = status.strip().lower()
    notes: list[str] = []
    if source and source.strip():
        wanted = source.strip()
        sources = _lead_sources()
        key = None
        for src in sources:
            if _norm(src.get("key")) == _norm(wanted) or _norm(src.get("label")) == _norm(wanted):
                key = src.get("key")
                break
        if key is None and sources:
            key = "other"
            body.setdefault("source_detail", wanted[:100])
            notes.append(
                "source " + repr(wanted) + " is not a CRM lead source; stored source=other, source_detail=" + repr(wanted)
            )
        body["source"] = key or wanted
    if extra_json:
        body.update(_extra(extra_json))

    try:
        created = _post("/api/leads/", body)
    except RuntimeError as exc:
        msg = str(exc)
        if dedupe and "email" in msg.lower() and "already" in msg.lower():
            hit = _find_duplicate_lead(email, None, None) if email else None
            return {
                "duplicate": True,
                "matched_by": "email",
                "lead": hit[1] if hit else None,
                "detail": "BottleCRM refused: a lead with this email already exists in the organisation.",
            }
        raise
    lead_id = created.get("id") if isinstance(created, dict) else None
    lead: Any = created
    if lead_id:
        try:
            detail = _get(f"/api/leads/{lead_id}/")
            lead = detail.get("lead_obj", detail) if isinstance(detail, dict) else detail
        except Exception:
            lead = created
    out: dict[str, Any] = {"duplicate": False, "id": lead_id, "lead": lead}
    if notes:
        out["notes"] = notes
    return out


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
