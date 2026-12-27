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
    "[STRATEGY]": os.environ.get("BOTTLECRM_AGENT_STRATEGY", "strategy-agent@localhost"),
    "[STRAT]": os.environ.get("BOTTLECRM_AGENT_STRATEGY", "strategy-agent@localhost"),
    # Human approval queue -> Duc Tran (personal ADMIN profile, co-director).
    # Phase 2 SERVE: post-sale delivery & support -> Delivery & Support.
    "[DELIVERY]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@localhost"),
    "[DELIV]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@localhost"),
    "[SUPPORT]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@localhost"),
    "[SUP]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@localhost"),
    "[APPROVE]": os.environ.get("BOTTLECRM_HUMAN_APPROVER", "duc.tran@localhost"),
    "[HUMAN]": os.environ.get("BOTTLECRM_HUMAN_APPROVER", "duc.tran@localhost"),
}
AGENT_NAME_EMAIL = {
    "sales coach": "coach-agent@localhost",
    "coach": "coach-agent@localhost",
    "researcher": "research-agent@localhost",
    "research": "research-agent@localhost",
    "content": "content-agent@localhost",
    "lifecycle": "lifecycle-agent@localhost",
    "prospector": "prospector-agent@localhost",
    "strategy manager": "strategy-agent@localhost",
    "strategy": "strategy-agent@localhost",
    "delivery & support": "delivery-agent@localhost",
    "delivery and support": "delivery-agent@localhost",
    "delivery": "delivery-agent@localhost",
    "support": "delivery-agent@localhost",
    "delivery-agent@localhost": "delivery-agent@localhost",
    "duc tran": "duc.tran@localhost",
    "duc": "duc.tran@localhost",
    "duc.tran@localhost": "duc.tran@localhost",
    "human": "duc.tran@localhost",
    "owner": "duc.tran@localhost",
    "approver": "duc.tran@localhost",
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
        [PROSPECT] -> prospector-agent, [STRAT] / [STRATEGY] -> strategy-agent,
        [DELIV] / [DELIVERY] / [SUP] / [SUPPORT] -> delivery-agent
        (@localhost); [APPROVE] / [HUMAN] -> Duc Tran (duc.tran@localhost, the
        human approver). Delivery aliases for assigned_to: "Delivery & Support",
        "delivery", "support", "delivery-agent@localhost". Human aliases for assigned_to: "Duc Tran", "duc",
        "duc.tran@localhost", "human", "owner", "approver".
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



# ---------------------------------------------------------------------------
# Phase 1 (SELL + Knowledge base): Contacts, Accounts, Opportunities, Goals, KB
# ---------------------------------------------------------------------------

def _uuid_like(value: Any) -> bool:
    import re

    return bool(re.fullmatch(r"[0-9a-fA-F-]{32,36}", str(value or "").strip()))


def _contact_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        for key in ("results", "contact_obj_list", "contacts"):
            if isinstance(payload.get(key), list):
                return [x for x in payload[key] if isinstance(x, dict)]
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


def _account_rows(payload: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        for key in ("active_accounts", "inactive_accounts", "closed_accounts"):
            block = payload.get(key)
            if isinstance(block, dict):
                for k2, v2 in block.items():
                    if isinstance(v2, list):
                        rows.extend(x for x in v2 if isinstance(x, dict))
            elif isinstance(block, list):
                rows.extend(x for x in block if isinstance(x, dict))
        for key in ("results", "accounts"):
            if isinstance(payload.get(key), list):
                rows.extend(x for x in payload[key] if isinstance(x, dict))
    elif isinstance(payload, list):
        rows.extend(x for x in payload if isinstance(x, dict))
    return rows


def _digits(value: Any) -> str:
    import re

    return re.sub(r"\D", "", str(value or ""))


def _resolve_account(value: str) -> str:
    """Account UUID, or an account name resolved case-insensitively."""
    v = str(value or "").strip()
    if not v or _uuid_like(v):
        return v
    rows = _account_rows(_get("/api/accounts/", {"search": v, "limit": 50}))
    hits = [r for r in rows if _norm(r.get("name")) == _norm(v)]
    if not hits:
        rows = _account_rows(_get("/api/accounts/", {"limit": 1000}))
        hits = [r for r in rows if _norm(r.get("name")) == _norm(v)]
    if not hits:
        raise ValueError(f"No account named {v!r}; create it first with crm_create_account or pass its UUID")
    return str(hits[0]["id"])


def _find_duplicate_contact(first_name: str, last_name: str, email: str, phone: str):
    """(matched_by, contact) for an existing contact, else None.

    Email matches case-insensitively. When email is blank, match
    first_name + last_name (+ phone digits when a phone is given).
    """
    if email and email.strip():
        for row in _contact_rows(_get("/api/contacts/", {"search": email.strip(), "limit": 50})):
            if _norm(row.get("email")) == _norm(email):
                return "email", row
        for row in _contact_rows(_get("/api/contacts/", {"limit": 1000})):
            if _norm(row.get("email")) == _norm(email):
                return "email", row
        return None
    if not (first_name or "").strip():
        return None
    rows = _contact_rows(_get("/api/contacts/", {"search": first_name.strip(), "limit": 50}))
    rows += _contact_rows(_get("/api/contacts/", {"limit": 1000}))
    want_phone = _digits(phone)
    for row in rows:
        if _norm(row.get("first_name")) != _norm(first_name):
            continue
        if _norm(row.get("last_name")) != _norm(last_name):
            continue
        if want_phone and _digits(row.get("phone")) != want_phone:
            continue
        return ("name+phone" if want_phone else "name"), row
    return None


@mcp.tool()
def crm_list_contacts(search: str = "", limit: int = 20) -> Any:
    """List contacts (people). Optional search over first/last name, email, phone."""
    return _get("/api/contacts/", {"search": search, "limit": _cap(limit)})


@mcp.tool()
def crm_create_contact(
    first_name: str,
    last_name: str = "",
    email: str = "",
    phone: str = "",
    title: str = "",
    account: str = "",
    description: str = "",
    dedupe: bool = True,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a contact (person) in BottleCRM.

    account: account UUID or account name (resolved case-insensitively).
    dedupe: when true, skip creation if a contact with the same email exists
        (case-insensitive); when email is blank, match first_name + last_name
        (+ phone when given). Returns {"duplicate": true, "id", "contact"}.
    extra_json: optional JSON object merged into the body (e.g. organization,
        linkedin_url, source, source_detail).
    """
    if not (first_name or "").strip():
        raise ValueError("first_name is required")
    if dedupe:
        hit = _find_duplicate_contact(first_name, last_name, email, phone)
        if hit:
            return {
                "duplicate": True,
                "matched_by": hit[0],
                "id": hit[1].get("id"),
                "contact": hit[1],
                "detail": "Contact already exists; nothing was created.",
            }
    body: dict[str, Any] = {"first_name": first_name.strip(), "last_name": (last_name or "").strip()}
    for key, value in (("email", email), ("phone", phone), ("title", title), ("description", description)):
        if value and str(value).strip():
            body[key] = str(value).strip()
    if account and str(account).strip():
        body["account"] = _resolve_account(account)
    if extra_json:
        body.update(_extra(extra_json))
    try:
        created = _post("/api/contacts/", body)
    except RuntimeError as exc:
        if dedupe and "already exists" in str(exc).lower():
            hit = _find_duplicate_contact(first_name, last_name, email, phone)
            return {
                "duplicate": True,
                "matched_by": "email",
                "id": hit[1].get("id") if hit else None,
                "contact": hit[1] if hit else None,
                "detail": "BottleCRM refused: a contact with this email already exists.",
            }
        raise
    cid = created.get("id") if isinstance(created, dict) else None
    out: dict[str, Any] = {"duplicate": False, "id": cid, "result": created}
    if cid:
        try:
            detail = _get(f"/api/contacts/{cid}/")
            out["contact"] = detail.get("contact_obj", detail) if isinstance(detail, dict) else detail
        except Exception:
            pass
    return out


@mcp.tool()
def crm_create_account(
    name: str,
    website: str = "",
    phone: str = "",
    email: str = "",
    industry: str = "",
    description: str = "",
    dedupe: bool = True,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create an account (company). dedupe=true skips creation when an account
    with the same name exists (case-insensitive). industry is a BottleCRM
    industry code (e.g. ADVERTISING, SOFTWARE); extra_json merges extra fields.
    """
    if not (name or "").strip():
        raise ValueError("name is required")
    if dedupe:
        rows = _account_rows(_get("/api/accounts/", {"search": name.strip(), "limit": 50}))
        rows += _account_rows(_get("/api/accounts/", {"limit": 1000}))
        for row in rows:
            if _norm(row.get("name")) == _norm(name):
                return {
                    "duplicate": True,
                    "matched_by": "name",
                    "id": row.get("id"),
                    "account": row,
                    "detail": "Account already exists; nothing was created.",
                }
    body: dict[str, Any] = {"name": name.strip()}
    for key, value in (("website", website), ("phone", phone), ("email", email), ("description", description)):
        if value and str(value).strip():
            body[key] = str(value).strip()
    if industry and industry.strip():
        body["industry"] = industry.strip().upper()
    if extra_json:
        body.update(_extra(extra_json))
    try:
        created = _post("/api/accounts/", body)
    except RuntimeError as exc:
        if dedupe and "already exists" in str(exc).lower():
            return {"duplicate": True, "matched_by": "name", "detail": str(exc)[:400]}
        raise
    aid = created.get("id") if isinstance(created, dict) else None
    out: dict[str, Any] = {"duplicate": False, "id": aid, "result": created}
    if aid:
        try:
            detail = _get(f"/api/accounts/{aid}/")
            out["account"] = detail.get("account_obj", detail) if isinstance(detail, dict) else detail
        except Exception:
            pass
    return out


_STAGE_ALIASES = {
    "prospecting": "PROSPECTING",
    "qualification": "QUALIFICATION",
    "proposal": "PROPOSAL",
    "negotiation": "NEGOTIATION",
    "closed won": "CLOSED_WON",
    "won": "CLOSED_WON",
    "closed lost": "CLOSED_LOST",
    "lost": "CLOSED_LOST",
}


def _stage_code(stage: str) -> str:
    s = str(stage or "").strip()
    return _STAGE_ALIASES.get(s.casefold().replace("_", " "), s.upper().replace(" ", "_"))


def _opportunity_detail(oid: str) -> Any:
    detail = _get(f"/api/opportunities/{oid}/")
    if isinstance(detail, dict):
        for key in ("opportunity_obj", "opportunity"):
            if isinstance(detail.get(key), dict):
                return detail[key]
    return detail


@mcp.tool()
def crm_create_opportunity(
    name: str,
    account: str = "",
    stage: str = "",
    amount: float | None = None,
    currency: str = "USD",
    closed_on: str = "",
    probability: int | None = None,
    description: str = "",
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a deal/opportunity in the Pipeline.

    account: account UUID or account name. stage: PROSPECTING | QUALIFICATION |
        PROPOSAL | NEGOTIATION | CLOSED_WON | CLOSED_LOST (labels accepted);
        empty = first open stage of the default pipeline.
    closed_on: expected close date YYYY-MM-DD. probability: 0-100.
    extra_json: optional JSON object merged into the body (pipeline, opportunity_type, ...).
    """
    if not (name or "").strip():
        raise ValueError("name is required")
    body: dict[str, Any] = {"name": name.strip()}
    if account and str(account).strip():
        body["account"] = _resolve_account(account)
    if stage and stage.strip():
        body["stage"] = _stage_code(stage)
    if amount is not None:
        body["amount"] = amount
    if currency and currency.strip():
        body["currency"] = currency.strip().upper()
    if closed_on and str(closed_on).strip():
        body["closed_on"] = str(closed_on).strip()
    if probability is not None:
        body["probability"] = int(probability)
    if description and description.strip():
        body["description"] = description.strip()
    if extra_json:
        body.update(_extra(extra_json))
    created = _post("/api/opportunities/", body)
    oid = created.get("id") if isinstance(created, dict) else None
    out: dict[str, Any] = {"id": oid, "result": created}
    if oid:
        try:
            out["opportunity"] = _opportunity_detail(oid)
        except Exception:
            pass
    return out


@mcp.tool()
def crm_update_opportunity(
    opportunity_id: str,
    stage: str | None = None,
    amount: float | None = None,
    closed_on: str | None = None,
    probability: int | None = None,
    description: str | None = None,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """PATCH a deal/opportunity (move stage, change amount, close date, probability, notes).

    stage: PROSPECTING | QUALIFICATION | PROPOSAL | NEGOTIATION | CLOSED_WON | CLOSED_LOST.
    Only move a deal after the user confirms.
    """
    body: dict[str, Any] = {}
    if stage is not None and str(stage).strip():
        body["stage"] = _stage_code(stage)
    if amount is not None:
        body["amount"] = amount
    if closed_on is not None and str(closed_on).strip():
        body["closed_on"] = str(closed_on).strip()
    if probability is not None:
        body["probability"] = int(probability)
    if description is not None:
        body["description"] = description
    if extra_json:
        body.update(_extra(extra_json))
    if not body:
        raise ValueError("Provide at least one field to update")
    result = _patch(f"/api/opportunities/{opportunity_id}/", body)
    out: dict[str, Any] = {"id": opportunity_id, "result": result}
    try:
        out["opportunity"] = _opportunity_detail(opportunity_id)
    except Exception:
        pass
    return out


@mcp.tool()
def crm_list_goals(limit: int = 20) -> Any:
    """List sales goals (GET /api/opportunities/goals/) with target, progress_value,
    progress_percent and status. Non-admin tokens only see goals assigned to them
    or to their teams. Creating/editing goals is admin-only in BottleCRM.
    """
    return _get("/api/opportunities/goals/", {"limit": _cap(limit)})


def _kb_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        return [x for x in payload["results"] if isinstance(x, dict)]
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


@mcp.tool()
def crm_list_kb(search: str = "", limit: int = 20) -> Any:
    """List Knowledge base articles (BottleCRM Solutions, GET /api/cases/solutions/).
    Optional search in title and description. Use crm_get_kb(article_id) for one article.
    """
    return _get("/api/cases/solutions/", {"search": search, "limit": _cap(limit)})


@mcp.tool()
def crm_get_kb(article_id: str) -> Any:
    """Get one Knowledge base article by id (full description/body)."""
    return _get(f"/api/cases/solutions/{article_id}/")


@mcp.tool()
def crm_create_kb(
    title: str,
    body: str,
    status: str = "draft",
    dedupe: bool = True,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a Knowledge base article (Solution). body -> BottleCRM "description".

    status: draft | reviewed (approved/published is admin-only). dedupe=true skips
    creation when an article with the same title exists (case-insensitive).
    """
    if not (title or "").strip():
        raise ValueError("title is required")
    if dedupe:
        for row in _kb_rows(_get("/api/cases/solutions/", {"search": title.strip(), "limit": 50})):
            if _norm(row.get("title")) == _norm(title):
                return {"duplicate": True, "id": row.get("id"), "article": row,
                        "detail": "Article with this title already exists; nothing was created."}
    payload: dict[str, Any] = {"title": title.strip(), "description": body or "", "status": status or "draft"}
    if extra_json:
        payload.update(_extra(extra_json))
    created = _post("/api/cases/solutions/", payload)
    return {"duplicate": False, "id": created.get("id") if isinstance(created, dict) else None, "article": created}




# ---------------------------------------------------------------------------
# Phase 2 (SERVE): Projects, Tickets (Cases), Documents
# ---------------------------------------------------------------------------


def _project_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and isinstance(payload.get("projects"), list):
        return [x for x in payload["projects"] if isinstance(x, dict)]
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


def _all_projects() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    for _ in range(20):
        data = _get("/api/projects/", {"limit": 200, "offset": offset})
        page = _project_rows(data)
        rows.extend(page)
        if len(page) < 200:
            break
        offset += 200
    return rows


def _find_project_by_name(name: str) -> dict[str, Any] | None:
    rows = _project_rows(_get("/api/projects/", {"search": name.strip(), "limit": 200}))
    for row in rows:
        if _norm(row.get("name")) == _norm(name):
            return row
    for row in _all_projects():
        if _norm(row.get("name")) == _norm(name):
            return row
    return None


_PROJECT_STATUS = {
    "active": "active",
    "on hold": "on_hold",
    "on_hold": "on_hold",
    "completed": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}


def _project_status(value: str) -> str:
    v = str(value or "").strip().casefold()
    if v not in _PROJECT_STATUS:
        raise ValueError("status must be one of: active, on_hold, completed, cancelled")
    return _PROJECT_STATUS[v]


@mcp.tool()
def crm_list_projects(
    search: str = "",
    status: str | None = None,
    account: str | None = None,
    limit: int = 20,
) -> Any:
    """List delivery Projects (GET /api/projects/). search matches the project name.

    status: active | on_hold | completed | cancelled. account: UUID or account name.
    Note: the MCP token belongs to a USER profile, so only projects it created or
    is assigned to are visible (admins see all). Returns {"projects": [...], "count": n}.
    """
    params: dict[str, Any] = {"search": search, "limit": _cap(limit)}
    if status:
        params["status"] = _project_status(status)
    if account:
        params["account"] = _resolve_account(account)
    return _get("/api/projects/", params)


@mcp.tool()
def crm_get_project(project_id: str) -> Any:
    """Get one Project by id (GET /api/projects/<id>/)."""
    return _get(f"/api/projects/{project_id}/")


@mcp.tool()
def crm_create_project(
    name: str,
    account: str,
    description: str = "",
    status: str = "active",
    deal: str | None = None,
    start_date: str | None = None,
    due_date: str | None = None,
    assigned_to: str | list[str] | None = None,
    dedupe: bool = True,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a delivery Project (POST /api/projects/).

    account (required by BottleCRM): account UUID or account name.
    status: active | on_hold | completed | cancelled (default active).
    deal: optional Opportunity UUID. start_date / due_date: YYYY-MM-DD.
    assigned_to: profile UUID, agent email or agent name (e.g. "Delivery & Support").
    dedupe=true skips creation when a visible project with the same name exists
    (case-insensitive). Only create an onboarding project after Duc Tran (ADMIN)
    has approved / closed the deal as Closed Won, or when explicitly asked.
    """
    if not (name or "").strip():
        raise ValueError("name is required")
    if not (account or "").strip():
        raise ValueError("account is required (BottleCRM projects must belong to an account)")
    if dedupe:
        dup = _find_project_by_name(name)
        if dup:
            return {"duplicate": True, "matched_by": "name", "id": dup.get("id"), "project": dup,
                    "detail": "Project with this name already exists; nothing was created."}
    body: dict[str, Any] = {
        "name": name.strip(),
        "account": _resolve_account(account),
        "status": _project_status(status or "active"),
    }
    if description:
        body["description"] = description
    for key, value in (("deal", deal), ("start_date", start_date), ("due_date", due_date)):
        if value:
            body[key] = value
    if extra_json:
        body.update(_extra(extra_json))
    if assigned_to:
        body["assigned_to"] = _resolve_assignees(assigned_to)
    created = _post("/api/projects/", body)
    pid = created.get("id") if isinstance(created, dict) else None
    return {"duplicate": False, "id": pid, "project": created.get("project") if isinstance(created, dict) else created}


@mcp.tool()
def crm_update_project(
    project_id: str,
    name: str | None = None,
    description: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    due_date: str | None = None,
    assigned_to: str | list[str] | None = None,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """PATCH a Project (status, name, description, dates, assignees).

    status: active | on_hold | completed | cancelled. Marking a project
    completed (final handover / nghiem thu) needs Duc Tran's approval first:
    queue an [APPROVE] task instead of completing it yourself.
    """
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if description is not None:
        body["description"] = description
    if status is not None:
        body["status"] = _project_status(status)
    if start_date is not None:
        body["start_date"] = start_date
    if due_date is not None:
        body["due_date"] = due_date
    if extra_json:
        body.update(_extra(extra_json))
    if assigned_to:
        body["assigned_to"] = _resolve_assignees(assigned_to)
    if not body:
        raise ValueError("Nothing to update")
    return _patch(f"/api/projects/{project_id}/", body)


def _ticket_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        for key in ("cases", "results"):
            if isinstance(payload.get(key), list):
                return [x for x in payload[key] if isinstance(x, dict)]
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


_TICKET_STATUS = {v.casefold(): v for v in ("New", "Assigned", "Pending", "Closed", "Rejected", "Duplicate")}
_TICKET_PRIORITY = {v.casefold(): v for v in ("Low", "Normal", "High", "Urgent")}
_TICKET_PRIORITY.update({"medium": "Normal"})
_TICKET_TYPE = {v.casefold(): v for v in ("Question", "Incident", "Problem")}


def _ticket_choice(value: str, table: dict[str, str], label: str) -> str:
    v = str(value or "").strip().casefold()
    if v not in table:
        raise ValueError(f"{label} must be one of: " + ", ".join(sorted(set(table.values()))))
    return table[v]


def _find_ticket_by_name(name: str) -> dict[str, Any] | None:
    for row in _ticket_rows(_get("/api/cases/", {"search": name.strip(), "limit": 50})):
        if _norm(row.get("name")) == _norm(name):
            return row
    for row in _ticket_rows(_get("/api/cases/", {"limit": 1000})):
        if _norm(row.get("name")) == _norm(name):
            return row
    return None


@mcp.tool()
def crm_list_tickets(
    search: str = "",
    status: str | None = None,
    priority: str | None = None,
    limit: int = 20,
) -> Any:
    """List support Tickets (BottleCRM Cases, GET /api/cases/).

    search matches ticket name or description. status: New | Assigned | Pending |
    Closed | Rejected. priority: Low | Normal | High | Urgent.
    Note: the MCP token belongs to a USER profile, so only tickets it created,
    is assigned to, or watches are visible. Returns {"cases": [...], ...}.
    """
    params: dict[str, Any] = {"search": search, "limit": _cap(limit)}
    if status:
        params["status"] = _ticket_choice(status, _TICKET_STATUS, "status")
    if priority:
        params["priority"] = _ticket_choice(priority, _TICKET_PRIORITY, "priority")
    return _get("/api/cases/", params)


@mcp.tool()
def crm_get_ticket(ticket_id: str) -> Any:
    """Get one Ticket (Case) by id (GET /api/cases/<id>/), including comments."""
    return _get(f"/api/cases/{ticket_id}/")


@mcp.tool()
def crm_create_ticket(
    name: str,
    description: str = "",
    status: str = "New",
    priority: str = "Normal",
    case_type: str | None = None,
    account: str | None = None,
    assigned_to: str | list[str] | None = None,
    dedupe: bool = True,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """Create a support Ticket (POST /api/cases/).

    name: max 64 characters (BottleCRM limit). status: New | Assigned | Pending |
    Closed | Rejected (default New). priority: Low | Normal | High | Urgent
    (default Normal). case_type: Question | Incident | Problem.
    account: optional account UUID or name. assigned_to: profile UUID, agent
    email or agent name (e.g. "Delivery & Support").
    dedupe=true skips creation when a visible ticket with the same name exists
    (case-insensitive).
    """
    if not (name or "").strip():
        raise ValueError("name is required")
    if len(name.strip()) > 64:
        raise ValueError(f"Ticket name is {len(name.strip())} characters; BottleCRM allows at most 64")
    if dedupe:
        dup = _find_ticket_by_name(name)
        if dup:
            return {"duplicate": True, "matched_by": "name", "id": dup.get("id"), "ticket": dup,
                    "detail": "Ticket with this name already exists; nothing was created."}
    body: dict[str, Any] = {
        "name": name.strip(),
        "status": _ticket_choice(status or "New", _TICKET_STATUS, "status"),
        "priority": _ticket_choice(priority or "Normal", _TICKET_PRIORITY, "priority"),
    }
    if description:
        body["description"] = description
    if case_type:
        body["case_type"] = _ticket_choice(case_type, _TICKET_TYPE, "case_type")
    if account:
        body["account"] = _resolve_account(account)
    if extra_json:
        body.update(_extra(extra_json))
    if assigned_to:
        body["assigned_to"] = _resolve_assignees(assigned_to)
    created = _post("/api/cases/", body)
    tid = created.get("id") if isinstance(created, dict) else None
    return {"duplicate": False, "id": tid, "ticket": created.get("cases_obj") if isinstance(created, dict) else created}


@mcp.tool()
def crm_update_ticket(
    ticket_id: str,
    name: str | None = None,
    description: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    case_type: str | None = None,
    assigned_to: str | list[str] | None = None,
    extra_json: str | dict[str, Any] | None = None,
) -> Any:
    """PATCH a Ticket (PATCH /api/cases/<id>/): status, priority, name, description.

    status: New | Assigned | Pending | Closed | Rejected | Duplicate.
    priority: Low | Normal | High | Urgent. Closing a ticket that involved a
    customer reply still requires Duc Tran's approval of that reply ([APPROVE]).
    """
    body: dict[str, Any] = {}
    if name is not None:
        if len(name.strip()) > 64:
            raise ValueError("Ticket name allows at most 64 characters")
        body["name"] = name
    if description is not None:
        body["description"] = description
    if status is not None:
        body["status"] = _ticket_choice(status, _TICKET_STATUS, "status")
    if priority is not None:
        body["priority"] = _ticket_choice(priority, _TICKET_PRIORITY, "priority")
    if case_type is not None:
        body["case_type"] = _ticket_choice(case_type, _TICKET_TYPE, "case_type")
    if extra_json:
        body.update(_extra(extra_json))
    if assigned_to:
        body["assigned_to"] = _resolve_assignees(assigned_to)
    if not body:
        raise ValueError("Nothing to update")
    result = _patch(f"/api/cases/{ticket_id}/", body)
    out: dict[str, Any] = {"result": result}
    try:
        out["ticket"] = crm_get_ticket(ticket_id)
    except Exception:
        pass
    return out


def _document_rows(payload: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        for key in ("documents_active", "documents_inactive"):
            block = payload.get(key)
            if isinstance(block, dict) and isinstance(block.get(key), list):
                rows.extend(x for x in block[key] if isinstance(x, dict))
        for key in ("documents", "results"):
            if isinstance(payload.get(key), list):
                rows.extend(x for x in payload[key] if isinstance(x, dict))
    elif isinstance(payload, list):
        rows.extend(x for x in payload if isinstance(x, dict))
    return rows


def _find_document_by_title(title: str) -> dict[str, Any] | None:
    for row in _document_rows(_get("/api/documents/", {"title": title.strip(), "limit": 100})):
        if _norm(row.get("title")) == _norm(title):
            return row
    for row in _document_rows(_get("/api/documents/", {"limit": 1000})):
        if _norm(row.get("title")) == _norm(title):
            return row
    return None


@mcp.tool()
def crm_list_documents(search: str = "", limit: int = 20) -> Any:
    """List Documents (GET /api/documents/). search matches the document title.

    Note: the MCP token belongs to a USER profile, so only documents it created
    or that are shared with it are visible. Returns active and inactive documents.
    """
    return _get("/api/documents/", {"title": search, "limit": _cap(limit)})


@mcp.tool()
def crm_create_document(
    title: str,
    content: str,
    filename: str | None = None,
    shared_to: str | list[str] | None = None,
    dedupe: bool = True,
) -> Any:
    """Create a Document (POST /api/documents/, multipart) holding text content.

    BottleCRM documents are files, so content is uploaded as a UTF-8 .md file
    (filename defaults to a slug of the title + ".md"; use ".txt" for plain text).
    shared_to: optional profile UUID / agent email / name (or list) to share with,
    e.g. "Duc Tran". dedupe=true skips creation when a visible document with the
    same title exists (BottleCRM also rejects duplicate titles case-insensitively).
    """
    import json
    import re

    if not (title or "").strip():
        raise ValueError("title is required")
    if dedupe:
        dup = _find_document_by_title(title)
        if dup:
            return {"duplicate": True, "matched_by": "title", "id": dup.get("id"), "document": dup,
                    "detail": "Document with this title already exists; nothing was created."}
    fname = (filename or "").strip()
    if not fname:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", title.strip()).strip("-") or "document"
        fname = slug[:80] + ".md"
    if not fname.lower().endswith((".md", ".txt")):
        raise ValueError("filename must end with .md or .txt")
    mime = "text/markdown" if fname.lower().endswith(".md") else "text/plain"
    data: dict[str, Any] = {"title": title.strip(), "status": "active"}
    if shared_to:
        data["shared_to"] = json.dumps(_resolve_assignees(shared_to))
    if not BASE or not TOKEN:
        raise RuntimeError("Set BOTTLECRM_URL and BOTTLECRM_TOKEN in the environment.")
    with httpx.Client(
        base_url=BASE,
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"},
        timeout=30.0,
    ) as client:
        r = client.post(
            "/api/documents/",
            data=data,
            files={"document_file": (fname, (content or "").encode("utf-8"), mime)},
        )
        if r.is_error and dedupe and "already exists" in r.text.lower():
            return {"duplicate": True, "matched_by": "title", "detail": r.text[:400]}
        _check(r)
        result = r.json()
    doc = _find_document_by_title(title)
    return {"duplicate": False, "id": doc.get("id") if doc else None, "document": doc,
            "filename": fname, "result": result}



def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
