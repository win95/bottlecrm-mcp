"""BottleCRM MCP server — stdio tools for agents (OpenMausBot, Claude, etc.)."""

from __future__ import annotations

import functools
import json
import os
import re
import unicodedata
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP

BASE = os.environ.get("BOTTLECRM_URL", "").rstrip("/")
TOKEN = os.environ.get("BOTTLECRM_TOKEN", "")
MAX_LIMIT = int(os.environ.get("BOTTLECRM_MAX_LIMIT", "50"))
_TZ = ZoneInfo(os.environ.get("BOTTLECRM_TZ", "Asia/Ho_Chi_Minh"))  # what "today" means

mcp = FastMCP(
    "bottlecrm",
    instructions=(
        "BottleCRM tools. Prefer list/get and create_task. "
        "Do not invent record ids. Keep limit small. "
        "Prefix marketing follow-up task titles with [MKT] when useful."
    ),
)


# --- What a bot reads ------------------------------------------------------------
# The CRM answers with everything its web page needs: form choices, every user, 246
# countries. A bot pays for each of these again on every later step of its turn, so
# tool() leaves out what says nothing about the record. Python callers of the same
# functions, such as the event bridge, still get the whole answer.

_NOTE = {"_": "empty fields are left out"}
# At the top of an answer: the page's own needs.
_PAGE = {
    "users", "users_excluding_team", "users_mention", "teams", "custom_field_definitions", "accounts_list",
    "contacts_list", "contact_obj_list", "comment_permission", "can_edit", "can_delete", "can_merge", "can_bill",
    "scoring", "per_page",
}
# These are records in some answers and form choices in others.
_CHOICES = {"crm_list_leads": {"contacts"}, "crm_list_accounts": {"contacts", "leads"}}
# In any record.
_INTERNAL = {
    "org", "profile_pic", "last_login", "has_marketing_access", "has_sales_access", "kanban_order", "phone_e164",
    "is_sample", "created_on_arrow", "stage_kind", "milestone_50_notified", "milestone_90_notified",
    "milestone_100_notified",
}
# Long texts are cut in these lists; the tool named here reads one in full. Not in
# crm_list_kb: the bots read the articles from that list and do not open each one.
_FULL_TEXT = {
    "crm_list_leads": "crm_get_lead", "crm_list_tickets": "crm_get_ticket",
    "crm_list_opportunities": "crm_get_opportunity", "crm_list_accounts": "crm_get_account",
    "crm_list_projects": "crm_get_project",
}
_CUT = 1000  # the bots often work from the list alone
_MICROSECONDS = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.\d+(Z|[+-]\d\d:\d\d)")


def _is_choices(value: Any) -> bool:
    """A form's [["GB", "United Kingdom"], ...]."""
    return isinstance(value, list) and bool(value) and all(
        isinstance(v, (list, tuple)) and len(v) == 2 and not isinstance(v[1], (dict, list)) for v in value
    )


def _slim(value: Any, full: str | None = None) -> Any:
    if isinstance(value, dict):
        if isinstance(who := value.get("user_details"), dict):  # a member: tools take the email as well as the id
            return {"id": value.get("id"), "name": who.get("name"), "email": who.get("email")}
        if "users" in value and "name" in value:  # a team, with every member
            return value["name"]
        out = {}
        for key, item in value.items():
            if key in _INTERNAL:
                continue
            item = _slim(item, full)
            if full and key == "description" and isinstance(item, str) and len(item) > _CUT:
                item = f"{item[:_CUT]}… [cut, {len(item)} characters: read it with {full}]"
            if item is not None and item != "" and item != [] and item != {}:
                out[key] = item
        return out
    if isinstance(value, list):
        return [_slim(v, full) for v in value]
    if isinstance(value, str) and (m := _MICROSECONDS.fullmatch(value)):
        return m[1] + m[2]
    return value


def _for_bot(name: str, answer: Any) -> str:
    """A tool's answer as the bot gets it: the records, as JSON without spaces."""
    if isinstance(answer, str):
        return answer
    if isinstance(answer, dict):
        drop = _PAGE | _CHOICES.get(name, set())
        answer = {k: v for k, v in answer.items() if k not in drop and not _is_choices(v)}
        answer = {**_slim(answer, _FULL_TEXT.get(name)), **_NOTE}
    else:
        answer = _slim(answer)
    return json.dumps(answer, ensure_ascii=False, separators=(",", ":"), default=str)


def tool():
    """mcp.tool(), with the answer cut down to what a bot needs. A wrong argument
    name is an error: the SDK would drop it without a word, and a task made with
    "lead_id" instead of "lead" then hangs on no lead."""

    def register(fn):
        @functools.wraps(fn)
        def for_bot(*args, **kwargs):
            return _for_bot(fn.__name__, fn(*args, **kwargs))

        mcp.tool()(for_bot)
        arguments = mcp._tool_manager.get_tool(fn.__name__).fn_metadata.arg_model
        arguments.model_config["extra"] = "forbid"
        arguments.model_rebuild(force=True)
        return fn

    return register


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
    "[COACH]": os.environ.get("BOTTLECRM_AGENT_COACH", "coach-agent@sell-ai.store"),
    "[RESEARCH]": os.environ.get("BOTTLECRM_AGENT_RESEARCH", "research-agent@sell-ai.store"),
    "[MKT]": os.environ.get("BOTTLECRM_AGENT_CONTENT", "content-agent@sell-ai.store"),
    "[LIFE]": os.environ.get("BOTTLECRM_AGENT_LIFECYCLE", "lifecycle-agent@sell-ai.store"),
    "[PROSPECT]": os.environ.get("BOTTLECRM_AGENT_PROSPECTOR", "prospector-agent@sell-ai.store"),
    "[STRATEGY]": os.environ.get("BOTTLECRM_AGENT_STRATEGY", "strategy-agent@sell-ai.store"),
    "[STRAT]": os.environ.get("BOTTLECRM_AGENT_STRATEGY", "strategy-agent@sell-ai.store"),
    # Human approval queue -> Duc Tran (personal ADMIN profile, co-director).
    # Phase 2 SERVE: post-sale delivery & support -> Delivery & Support.
    "[DELIVERY]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@sell-ai.store"),
    "[DELIV]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@sell-ai.store"),
    "[SUPPORT]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@sell-ai.store"),
    "[SUP]": os.environ.get("BOTTLECRM_AGENT_DELIVERY", "delivery-agent@sell-ai.store"),
    "[APPROVE]": os.environ.get("BOTTLECRM_HUMAN_APPROVER", "admin@sell-ai.store"),
    "[HUMAN]": os.environ.get("BOTTLECRM_HUMAN_APPROVER", "admin@sell-ai.store"),
}
AGENT_NAME_EMAIL = {
    "sales coach": "coach-agent@sell-ai.store",
    "coach": "coach-agent@sell-ai.store",
    "researcher": "research-agent@sell-ai.store",
    "research": "research-agent@sell-ai.store",
    "content": "content-agent@sell-ai.store",
    "lifecycle": "lifecycle-agent@sell-ai.store",
    "prospector": "prospector-agent@sell-ai.store",
    "strategy manager": "strategy-agent@sell-ai.store",
    "strategy": "strategy-agent@sell-ai.store",
    "delivery & support": "delivery-agent@sell-ai.store",
    "delivery and support": "delivery-agent@sell-ai.store",
    "delivery": "delivery-agent@sell-ai.store",
    "support": "delivery-agent@sell-ai.store",
    "delivery-agent@sell-ai.store": "delivery-agent@sell-ai.store",
    "duc tran": "admin@sell-ai.store",
    "duc": "admin@sell-ai.store",
    "admin@sell-ai.store": "admin@sell-ai.store",
    "human": "admin@sell-ai.store",
    "owner": "admin@sell-ai.store",
    "approver": "admin@sell-ai.store",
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
        data = _get("/api/tasks/", {"title": title, "limit": 1000, "slim": True})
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

def _place(*parts: Any) -> str:
    """A place name without accents, "thành phố" and the like: " da nang", "ho chi minh"."""
    text = " ".join(str(p) for p in parts if p).casefold().replace("đ", "d")
    text = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    text = " ".join(re.findall(r"[a-z0-9]+", text))
    text = re.sub(r"\b(tphcm|tp hcm|hcmc|hcm|sai gon|saigon)\b", "ho chi minh", text)
    return " ".join(re.sub(r"\b(thanh pho|tp|tinh|city|province)\b", " ", text).split())


def _cap(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


_TASK_STATUS = {v.casefold(): v for v in ("New", "In Progress", "Completed")}


def _task_statuses(value: str | None) -> list[str]:
    """Status filter values. BottleCRM ignores an unknown status and returns
    every task, so reject it here instead."""
    v = _norm(value)
    if not v:
        return []
    if v == "open":
        return ["New", "In Progress"]
    if v not in _TASK_STATUS:
        raise ValueError("status must be one of: open, New, In Progress, Completed")
    return [_TASK_STATUS[v]]


def _refuse_won_stage(body: dict[str, Any]) -> None:
    """Closing a deal as won is the human approver's decision, not a tool's.

    Reads the stage kind from the CRM because an org can rename or add won stages.
    """
    stage = body.get("stage")
    if not stage:
        return
    won = {"CLOSED_WON"}
    if _stage_code(stage) not in won:
        for pipeline in _get("/api/opportunities/pipelines/")["pipelines"]:
            won.update(s["code"] for s in pipeline["stages"] if s["kind"] == "won")
    if stage in won or _stage_code(stage) in won:
        raise ValueError(
            "Refused: closing a deal as won needs Duc Tran, who does it in the CRM. "
            "Nothing was written. Use crm_request_approval (kind=deal) instead."
        )


def _refuse_completed_project(body: dict[str, Any]) -> None:
    """Final handover (nghiem thu) is the human approver's decision."""
    if _norm(body.get("status")) == "completed":
        raise ValueError(
            "Refused: completing a project needs Duc Tran, who does it in the CRM. "
            "Nothing was written. Use crm_request_approval (kind=handover) instead."
        )


_APPROVAL_TICKET = "[DUYỆT]"
_APPROVAL_RULE = os.environ.get("BOTTLECRM_APPROVAL_RULE", "Duyệt của Duc Tran")
_APPROVAL_KINDS = {
    "send": "Gửi khách",
    "support_reply": "Trả lời ticket hỗ trợ",
    "deal": "Mở / chốt deal",
    "goal": "Goals",
    "kb": "Xuất bản Knowledge base",
    "strategy": "Đổi chiến lược",
    "handover": "Nghiệm thu bàn giao",
    "other": "Khác",
}
# Where a message goes -> how BottleCRM's timeline files it.
_CHANNELS = {
    "email": "email", "whatsapp": "whatsapp", "sms": "sms", "call": "call",
    "zalo": "sms", "linkedin": "sms",
    "form": "sms",  # the contact form on the company's own website; a person fills it in
}
# Kinds whose approved content a person sends to the customer.
_MESSAGE_KINDS = ("send", "support_reply")
_CONTENT_START, _CONTENT_END = "--- NỘI DUNG ---", "--- HẾT ---"


def _is_approval_ticket(name: Any) -> bool:
    return _norm(name).startswith(_norm(_APPROVAL_TICKET))


def _approval_document(fields: dict[str, Any], content: str) -> str:
    """The text the approver reads. It is stored on the approval request too, so
    what was approved stays on record whatever happens to the ticket."""
    head = [f"{k}: {' '.join(str(v).split())}" for k, v in fields.items() if v]
    return "\n".join([*head, _CONTENT_START, content.strip(), _CONTENT_END])


def _read_document(text: str) -> dict[str, str]:
    """The header fields and content of an approval document; {} if not one."""
    head, found, rest = (text or "").partition(_CONTENT_START)
    if not found:
        return {}
    out = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
    out["content"] = rest.rpartition(_CONTENT_END)[0].strip()
    return out


def _approval_rule() -> dict[str, Any]:
    """The rule an admin set up for the bots' requests, with its team."""
    for rule in _get("/api/cases/approval-rules/")["rules"]:
        if rule["is_active"] and _norm(rule["name"]) == _norm(_APPROVAL_RULE) and rule["match_team"]:
            return rule
    raise RuntimeError(
        f"No active approval rule named {_APPROVAL_RULE!r} with a team. An admin "
        "sets it up in Settings > Ticket approvals. Nothing was written."
    )


def _approval_view(row: dict[str, Any], description: str | None = None) -> dict[str, Any]:
    """One approval request as the bots need it.

    The CRM records who decided and refuses the requester, so its state is the
    evidence. It lets a gated ticket close only once approved; for a message, a
    person closes it after sending, which is what "sent" means here. Any other
    kind stays "approved" when its ticket closes: the work may still be to do.
    """
    case = row["case_summary"]
    doc = _read_document(row["note"]) or _read_document(description or "")
    decision = row["state"]
    if decision == "approved" and case["status"] == "Closed" and doc.get("Loại") in _MESSAGE_KINDS:
        decision = "sent"
    return {
        "decision": decision,
        "ticket_id": case["id"],
        "ticket": case["name"],
        "approval_id": row["id"],
        "approver": (row["approver"] or {}).get("email"),
        "decided_at": row["decided_at"],
        "reason": row["reason"],
        "requested_at": row["created_at"],
        "kind": doc.get("Loại"),
        "lead_id": doc.get("Lead"),
        "client": doc.get("Khách thuê"),
        "followup_task_id": doc.get("Task [LIFE]"),
        "recipient": doc.get("Người nhận"),
        "channel": doc.get("Kênh"),
        "subject": doc.get("Tiêu đề"),
        "content": doc.get("content"),
    }


def _ticket_approvals(ticket_id: str) -> list[dict[str, Any]]:
    """A ticket's approval requests, newest first."""
    return _get("/api/cases/approvals/", {"case": ticket_id, "state": "all"})["approvals"]


def _guard_approval_ticket(ticket_id: str, body: dict[str, Any]) -> None:
    """A bot may not touch an approval ticket, except to retire a refused one."""
    ticket = _get(f"/api/cases/{ticket_id}/")["cases_obj"]
    if not _is_approval_ticket(ticket["name"]):
        if _is_approval_ticket(body.get("name")):
            raise ValueError(f"Refused: {_APPROVAL_TICKET} names are made by crm_request_approval")
        return
    rows = _ticket_approvals(ticket_id)
    if body == {"status": "Rejected"} and rows and rows[0]["state"] in ("rejected", "cancelled"):
        return
    raise ValueError(
        "Refused: an approval ticket is closed by the approver, and only after the "
        "message is sent. Nothing was written. After a rejection, use "
        "crm_request_approval with ticket_id for a new version, or set status "
        "Rejected alone to drop it."
    )


def _guard_human_task(task_id: str, body: dict[str, Any]) -> None:
    """[APPROVE] / [HUMAN] tasks belong to the person they are assigned to."""
    if not {"status", "title", "assigned_to"} & set(body):
        return
    title = str(crm_get_task(task_id)["task"].get("title") or "").strip().upper()
    if title.startswith(("[APPROVE]", "[HUMAN]")) and (
        _norm(body.get("status")) == "completed" or "title" in body or "assigned_to" in body
    ):
        raise ValueError(
            "Refused: this task waits for a person, who closes it in the CRM. Nothing was written."
        )


# The CRM's own "Marketing consent" of a lead or contact. It dates every change.
_STOPPED = "withdrawn"
# How a mail tells its reader to end contact, in the bots' two languages.
_WAY_OUT = re.compile(
    r"unsubscribe|opt[ -]?out|\b(prefer|rather|like|want|wish)\b[^.!?\n]{0,30}\bnot\b[^.!?\n]{0,30}\b(hear|receive|contact|e-?mail)"
    r"|(\bnot|n['’]t)\b[^.!?\n]{0,15}\b(want|wish|like)\b[^.!?\n]{0,30}\b(e-?mails?|messages?|hear|contact)"
    r"|\b(reply|let me know|tell me)\b[^.!?\n]{0,60}\b(stop|remove you|won['’]t (write|e-?mail|contact))"
    r"|không (muốn )?nhận|từ chối nhận|ngừng (gửi|nhận)|dừng (gửi|nhận)|không (gửi|liên hệ|làm phiền)[^.!?\n]{0,20}(nữa|thêm)",
    re.IGNORECASE,
)


def web_host(url: str | None) -> str:
    """"https://www.X.com/contact" -> "x.com"; "" when it is not a web address."""
    url = (url or "").strip()
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
        return (parts.hostname or "").lower().removeprefix("www.") if parts.scheme in ("http", "https") else ""
    except ValueError:
        return ""


def is_form_message(interaction: dict[str, Any]) -> bool:
    """Whether crm_log_outreach filed this as sent through a contact form."""
    return interaction["direction"] == "outbound" and bool(re.match(r"form( —|$)", _norm(interaction.get("subject"))))


def _check_form(lead: dict[str, Any], recipient: str | None, content: str, name: str, ticket_id: str | None) -> None:
    """A contact form is for one first message to a company that shows no email
    address, on its own website. No nudges, and not next to another message."""
    page, site = web_host(recipient), web_host(lead.get("website"))
    if not (recipient or "").strip().startswith(("http://", "https://")) or not site or not (
            page == site or page.endswith(f".{site}")):
        raise ValueError("Refused: for channel=form, recipient is the address (https://...) of the contact page "
                         f"on the lead's own website ({site or 'the lead has none'}).")
    if not _has_way_out(content):
        raise ValueError("Refused: the message must tell the reader how to stop us, e.g. \"If you'd rather not "
                         "hear from us, just reply 'stop'.\"")
    if any(i["direction"] in ("inbound", "outbound") for i in _lead_interactions(lead["id"])):
        raise ValueError("Refused: a contact form is only for the first message, and this lead already has messages.")
    for other in crm_list_approvals(lead_id=lead["id"], limit=50)["approvals"]:
        if (other["kind"] == "send" and other["decision"] in ("pending", "approved", "sent")
                and other["ticket_id"] != ticket_id and _norm(other["ticket"]) != _norm(name)):
            raise ValueError(f"Refused: another message to this lead is {other['decision']}: {other['ticket']}")


def _has_way_out(text: str | None) -> bool:
    return bool(_WAY_OUT.search(text or ""))


def _wrote_to_us(interactions: list[dict[str, Any]]) -> bool:
    """Whether the customer ever wrote, called or met: then a mail is an answer in
    a conversation, not a first approach."""
    return any(i["direction"] == "inbound" for i in interactions)


# What became of the meeting a lead agreed to; fields made by
# demo-sim/create_meeting_fields.py. The fee depends on it.
_MEETING = {
    "booked": "Đã đặt hẹn", "no_show": "Khách không tới", "held": "Đã họp",
    "qualified": "Đạt", "rejected": "Không đạt",
}
_MEETING_BY_PERSON = ("qualified", "rejected")
_MEETING_FIELDS = ("sql_status", "sql_meeting_date", "sql_minutes", "sql_note")


def _guard_lead(body: dict[str, Any]) -> None:
    """Consent and the meeting result are evidence, so no free-form write sets them."""
    if "marketing_consent" in body:
        raise ValueError(
            "Refused: consent is entered by a person in the CRM. For a customer who wants no more "
            "messages use crm_stop_contact. Nothing was written."
        )
    fields = body.get("custom_fields")
    if fields is not None and (not isinstance(fields, dict) or set(_MEETING_FIELDS) & set(fields)):
        raise ValueError("Refused: use crm_set_meeting for the meeting fields. Nothing was written.")
    if fields and _CLIENT_FIELD in fields:
        raise ValueError(
            "Refused: a person sets \"Khách thuê\" on the lead in the CRM; for a new lead use the client "
            "argument of crm_create_lead. Nothing was written."
        )


# --- Whom we sell for --------------------------------------------------------------
# Every company we sell for has one Knowledge base article, "[KHÁCH THUÊ] <name>",
# which a person writes, and its leads carry that name in the field "Khách thuê"
# (demo-sim/create_client_field.py). A lead without it belongs to our own company.
_CLIENT_FIELD = "khach_thue"
_CLIENT_ARTICLE = "[KHÁCH THUÊ]"
_CONTRACT_ARTICLE = "[HỢP ĐỒNG]"  # what a client pays us; read by service_ops.py only
_HOUSE = os.environ.get("BOTTLECRM_HOUSE_CLIENT", "Sell AI")


def _is_contract(article: Any) -> bool:
    title = article.get("title") if isinstance(article, dict) else ""
    return unicodedata.normalize("NFC", str(title or "")).strip().upper().startswith(_CONTRACT_ARTICLE)


def _clients() -> dict[str, dict[str, str]]:
    """The profiles by name, spelling and case aside."""
    found: dict[str, dict[str, str]] = {}
    for row in _kb_rows(_get("/api/cases/solutions/", {"search": _CLIENT_ARTICLE, "limit": 100})):
        title = str(row.get("title") or "").strip()
        if not title.upper().startswith(_CLIENT_ARTICLE):
            continue
        name = title[len(_CLIENT_ARTICLE):].strip()
        if _norm(name) in found:
            raise ValueError(f"Two articles are called \"{title}\": a person must remove one")
        found[_norm(name)] = {"name": name, "article_id": row["id"], "profile": row.get("description") or ""}
    return found


def _lead_client(lead: dict[str, Any]) -> str:
    """What the lead's "Khách thuê" says; "" when nobody filled it in."""
    return " ".join(str((lead.get("custom_fields") or {}).get(_CLIENT_FIELD) or "").split())


def _client_profile(name: str) -> dict[str, str]:
    """The profile of this company; of our own when name is empty."""
    known = _clients()
    if hit := known.get(_norm(name or _HOUSE)):
        return hit
    raise ValueError(
        f"No client \"{name or _HOUSE}\": there is no article \"{_CLIENT_ARTICLE} {name or _HOUSE}\". "
        f"Known: {', '.join(c['name'] for c in known.values()) or 'none'}. Do not guess; ask a person."
    )


def _client_line(profile: str, label: str) -> str:
    """The value of a line such as "Tên gửi thư: Công ty A" in a profile."""
    m = re.search(rf"^[ \t*-]*{re.escape(label)}[ \t*]*:[ \t*]*(.*)$", profile, re.I | re.M)
    return m[1].strip() if m else ""


def _lead_interactions(lead_id: str) -> list[dict[str, Any]]:
    return _get("/api/interactions/", {"lead": lead_id, "limit": 200})["interactions"]


def _logged_outreach(interactions: list[dict[str, Any]], approval_id: str) -> dict[str, Any] | None:
    marker = f"[approve:{approval_id}]"
    return next((i for i in interactions if marker in (i.get("body") or "")), None)


@tool()
def crm_health() -> str:
    """Check BottleCRM URL + token (GET /api/leads/?limit=1)."""
    _get("/api/leads/", {"limit": 1})
    return f"ok base={BASE}"


@tool()
def crm_list_leads(
    search: str | None = None,
    status: str | None = None,
    limit: int = 20,
    meeting: str | None = None,
    city: str | None = None,
) -> Any:
    """List leads.

    search: matches ONLY the person's name, the company name and the email. A place, an
        industry or a word from the notes finds nothing here, which does not mean there is
        no such lead: use city, or list without search and read the rows.
    city: leads in this city or province, with or without accents ("Đà Nẵng", "da nang",
        "TP.HCM"). Works together with the other filters. Returns {"city", "count", "leads",
        "without_city"}; without_city counts the leads whose place is unknown.
    meeting: only leads whose meeting is booked | no_show | held | qualified |
        rejected (see crm_set_meeting).
    """
    if meeting is not None and meeting not in _MEETING:
        raise ValueError("meeting must be one of: " + ", ".join(_MEETING))
    params = {"search": search, "status": status, "limit": _cap(limit), "cf_sql_status": meeting}
    if not (city or "").strip():
        return _get("/api/leads/", params)
    want = _place(city)
    if not want:
        raise ValueError("city must name a city or province")
    # BottleCRM compares city letter by letter, so "Da Nang" would miss "Đà Nẵng".
    rows = _lead_rows(_get("/api/leads/", {**params, "limit": 1000}))
    places = [_place(r.get("city"), r.get("state"), r.get("address_line")) for r in rows]
    hits = [r for r, p in zip(rows, places) if f" {want} " in f" {p} "]
    return {
        "city": city.strip(),
        "count": len(hits),
        "leads": hits[: _cap(limit)],
        "without_city": sum(not p for p in places),
    }


@tool()
def crm_get_lead(lead_id: str) -> Any:
    """Get one lead by UUID/id."""
    return _get(f"/api/leads/{lead_id}/")


@tool()
def crm_get_client(lead_id: str | None = None, name: str | None = None) -> Any:
    """Whom we sell for: the profile of one client company ("khách thuê").

    Read it before researching, writing or answering anything for a lead: what is
    sold, to whom, the prices that may be told, the invitation and the signature all
    come from this profile and from nowhere else. Never use one client's facts for
    another client's lead.
    lead_id: the client this lead belongs to. name: the client by its name. Neither:
        our own company. "clients" lists the names of all of them.
    """
    if lead_id and not name:
        name = _lead_client(_get(f"/api/leads/{lead_id}/")["lead_obj"])
    client = _client_profile(name or "")
    return {"client": client["name"], "profile": client["profile"], "clients": [c["name"] for c in _clients().values()]}


@tool()
def crm_update_lead(lead_id: str, fields_json: str) -> Any:
    """PATCH a lead. fields_json is a JSON object of fields to update (e.g. status, title)."""
    import json

    body = json.loads(fields_json)
    if not isinstance(body, dict):
        raise ValueError("fields_json must be a JSON object")
    _guard_lead(body)
    return _patch(f"/api/leads/{lead_id}/", body)


@tool()
def crm_stop_contact(lead_id: str, reason: str) -> Any:
    """The customer asked for no more messages: mark the lead so that nobody writes.

    Sets the lead's marketing consent to "withdrawn" and completes its open [LIFE]
    tasks. From then on crm_request_approval refuses a message to this lead on any
    channel, and the system sends it no email. Only a person can undo it, in the CRM.
    reason: the customer's own words, or where a person said they were heard.
    Calling it twice changes nothing more.
    """
    if not reason.strip():
        raise ValueError("reason must say how the customer refused")
    lead = _get(f"/api/leads/{lead_id}/")["lead_obj"]
    already = lead.get("marketing_consent") == _STOPPED
    if not already:
        _patch(f"/api/leads/{lead_id}/", {"marketing_consent": _STOPPED})
    closed = []
    for task in crm_list_tasks(status="open", search="[LIFE]", lead=lead_id, limit=MAX_LIMIT)["tasks"]:
        if str(task.get("title") or "").strip().upper().startswith("[LIFE]"):
            crm_update_task(
                task["id"], status="Completed",
                append_description=f"Dừng: khách không muốn nhận tin nữa. {' '.join(reason.split())[:300]}",
            )
            closed.append(task["id"])
    return {"lead_id": lead_id, "duplicate": already, "closed_tasks": closed}


@tool()
def crm_set_meeting(
    lead_id: str,
    status: str,
    meeting_date: str,
    minutes: int | None = None,
    note: str | None = None,
) -> Any:
    """Record on the lead what became of its meeting. Replaces the last state.

    status: booked (both sides agreed on a date) | no_show (nobody came) | held
        (it took place).
    held needs minutes, and the meeting or call logged first with crm_log_reply.
    qualified / rejected decide the fee: a person sets them on the lead in the CRM
    ("Kết quả lịch hẹn"), after which this tool changes nothing.
    meeting_date: YYYY-MM-DD, as a person gave it; never guess.
    note: one line, e.g. who came.
    """
    if status in _MEETING_BY_PERSON:
        raise ValueError("Refused: a person sets qualified / rejected on the lead in the CRM. Nothing was written.")
    if status not in _MEETING:
        raise ValueError("status must be one of: booked, no_show, held")
    day = date.fromisoformat(meeting_date)
    today = datetime.now(_TZ).date()
    if status != "booked" and day > today:
        raise ValueError(f"A meeting on {day} cannot be {status} yet: today is {today}")
    if status == "held":
        if not minutes or minutes < 1:
            raise ValueError("held needs minutes: how long the meeting took. Ask, do not guess.")
        if not any(i["direction"] == "inbound" and i["kind"] in ("meeting", "call") for i in _lead_interactions(lead_id)):
            raise ValueError("Log the meeting first with crm_log_reply (kind=meeting or call). Nothing was written.")
    before = _get(f"/api/leads/{lead_id}/")["lead_obj"].get("custom_fields") or {}
    if before.get("sql_status") in _MEETING_BY_PERSON:
        raise ValueError(f"Refused: a person already set {before['sql_status']}. Nothing was written.")
    # An empty value clears what an earlier state left.
    fields = {
        "sql_status": status, "sql_meeting_date": meeting_date,
        "sql_minutes": minutes if status == "held" else None, "sql_note": " ".join((note or "").split())[:500],
    }
    _patch(f"/api/leads/{lead_id}/", {"custom_fields": fields})
    # The CRM drops a field it does not know without a word.
    after = _get(f"/api/leads/{lead_id}/")["lead_obj"].get("custom_fields") or {}
    if after.get("sql_status") != status:
        raise RuntimeError("The CRM has no meeting fields yet: run demo-sim/create_meeting_fields.py")
    return {"lead_id": lead_id, "before": before.get("sql_status"), "meeting": {k: after.get(k) for k in _MEETING_FIELDS}}


@tool()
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


@tool()
def crm_get_opportunity(opportunity_id: str) -> Any:
    """Get one opportunity (deal) by id."""
    return _get(f"/api/opportunities/{opportunity_id}/")


@tool()
def crm_list_tasks(
    status: str | None = None,
    limit: int = 20,
    offset: int = 0,
    search: str | None = None,
    lead: str | None = None,
    opportunity: str | None = None,
    account: str | None = None,
    case: str | None = None,
    project: str | None = None,
    assigned_to: str | None = None,
    due_before: str | None = None,
    due_after: str | None = None,
) -> Any:
    """List tasks (follow-ups, work items). Rows have NO description: read the
    content of a task (a [RESEARCH] result, an [MKT] draft) with crm_get_task.

    Before creating a task, check for an existing one with a filter, e.g.
    lead=<id> plus search="[RESEARCH]". An unfiltered page is not proof that a
    task does not exist: rows are not in date order.

    status: open (New + In Progress) | New | In Progress | Completed.
    search: text in the title, e.g. a prefix such as "[MKT]" or a company name.
    lead / opportunity / account / case / project: UUID of the linked record.
    assigned_to: profile UUID, agent email or agent name (e.g. "Duc Tran").
    due_before / due_after: YYYY-MM-DD, inclusive.
    Returns tasks_count (all matches) and next_offset: while next_offset is not
    null, call again with offset=next_offset and the same filters.
    """
    start = max(0, int(offset))
    data = _get(
        "/api/tasks/",
        {
            "status": _task_statuses(status),
            "limit": _cap(limit),
            "offset": start,
            "search": search,
            "lead": lead,
            "opportunity": opportunity,
            "account": account,
            "case": case,
            "project": project,
            "assigned_to": _profile_id_for(assigned_to) if assigned_to else None,
            "due_date__lte": due_before,
            "due_date__gte": due_after,
            "slim": True,
        },
    )
    end = start + len(data["tasks"])
    return {
        "tasks_count": data["tasks_count"],
        "next_offset": end if data["tasks"] and end < data["tasks_count"] else None,
        "totals": data["totals"],
        "tasks": data["tasks"],
    }


@tool()
def crm_get_task(task_id: str) -> Any:
    """Get one task by id with its full description and comments."""
    data = _get(f"/api/tasks/{task_id}/")
    return {"task": data["task_obj"], "comments": data["comments"]}


@tool()
def crm_request_approval(
    kind: str,
    title: str,
    content: str,
    lead_id: str | None = None,
    channel: str | None = None,
    recipient: str | None = None,
    subject: str | None = None,
    followup_task_id: str | None = None,
    context: str | None = None,
    ticket_id: str | None = None,
) -> Any:
    """Ask Duc Tran to approve something, in the CRM's Tickets > Approvals queue.

    Creates a ticket "[DUYỆT] <title>" and files its approval request. Sends
    nothing to the customer. One request per customer and per message.
    kind: send (message to a lead) | support_reply | deal | goal | kb | strategy |
        handover | other.
    title: short, e.g. "Gửi D+0 — Saigon Digital"; the ticket name allows 64
        characters in all.
    content: exactly what is to be approved; for send, the message word for word.
    send also needs lead_id and channel: email | zalo | linkedin | whatsapp | sms |
        call | form. recipient: only what the CRM holds. form: one first message that a
        person types into the contact form on the lead's website; recipient is that
        page's address. subject: for an email. Refused when
        the customer asked for no more messages. A first email also needs a line
        saying how to stop them, and the sender's postal address.
    followup_task_id: the [LIFE] task this message belongs to.
    context: one line on why, or ids of related records.
    ticket_id: pass it only to submit a NEW version after a rejection.
    An existing ticket of the same name is returned with duplicate=true.
    """
    if kind not in _APPROVAL_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(_APPROVAL_KINDS))
    if kind in _MESSAGE_KINDS:  # the bots end their drafts with this line; it is not for the customer
        content = re.sub(r"(?im)^\W*chờ duyệt trước khi gửi\W*$", "", content)
    if not content.strip():
        raise ValueError("content must hold what is to be approved")
    name = f"{_APPROVAL_TICKET} {' '.join(title.split()).removeprefix(_APPROVAL_TICKET).strip()}"
    if name == f"{_APPROVAL_TICKET} " or len(name) > 64:
        raise ValueError(f"title is empty or too long: the ticket name has {len(name)} of 64 characters")
    if channel is not None and channel not in _CHANNELS:
        raise ValueError("channel must be one of: " + ", ".join(_CHANNELS))
    if channel == "form" and kind != "send":
        raise ValueError("channel=form is only for kind=send")
    client = None  # the person who approves sees for whom the message speaks
    if kind == "send":
        if not lead_id or not channel:
            raise ValueError("kind=send needs lead_id and channel")
        lead = _get(f"/api/leads/{lead_id}/")["lead_obj"]  # a wrong id fails here, before any write
        if lead.get("marketing_consent") == _STOPPED:
            raise ValueError("Refused: this customer asked for no more messages. Nothing was written.")
        if channel == "email" and not _has_way_out(content) and not _wrote_to_us(_lead_interactions(lead_id)):
            raise ValueError(
                "Refused: a first email must tell the reader how to stop them, e.g. \"If you'd rather not "
                "hear from me, just reply 'stop'.\" / \"Nếu không muốn nhận email nữa, anh/chị trả lời 'dừng'.\""
            )
        if channel == "form":
            _check_form({**lead, "id": lead_id}, recipient, content, name, ticket_id)
        client = _client_profile(_lead_client(lead))["name"]
    if followup_task_id:
        step = crm_get_task(followup_task_id)["task"]
        if not str(step.get("title") or "").strip().upper().startswith("[LIFE]"):
            raise ValueError("followup_task_id must be a [LIFE] task")
        if (step.get("lead") or {}).get("id") != lead_id:
            raise ValueError("followup_task_id belongs to another lead")
    document = _approval_document(
        {
            "Loại": kind,
            "Lead": lead_id,
            "Khách thuê": client,
            "Task [LIFE]": followup_task_id,
            "Người nhận": recipient or ("cần bổ sung" if kind == "send" else None),
            "Kênh": channel,
            "Tiêu đề": subject,
            "Bối cảnh": context,
        },
        content,
    )
    if len(document) > 4096:
        raise ValueError(f"content is too long: {len(document)} of 4096 characters")
    rule = _approval_rule()

    if ticket_id:
        ticket = _get(f"/api/cases/{ticket_id}/")["cases_obj"]
        rows = _ticket_approvals(ticket_id)
        if not _is_approval_ticket(ticket["name"]):
            raise ValueError(f"ticket_id must be a {_APPROVAL_TICKET} ticket")
        if ticket["status"] == "Closed" or (rows and rows[0]["state"] in ("pending", "approved")):
            state = rows[0]["state"] if rows else ticket["status"]
            raise ValueError(f"Refused: this request is {state}, so its content cannot change.")
        _patch(f"/api/cases/{ticket_id}/", {"description": document, "status": "New"})
    else:
        existing = _find_ticket_by_name(name)
        if existing:
            rows = _ticket_approvals(existing["id"])
            if rows:
                return {"duplicate": True, **_approval_view(rows[0], existing.get("description"))}
            # A ticket whose request was never filed: finish the job.
            ticket_id = existing["id"]
            _patch(f"/api/cases/{ticket_id}/", {"description": document, "teams": [rule["match_team"]["id"]]})
        else:
            created = _post(
                "/api/cases/",
                {
                    "name": name,
                    "status": "New",
                    "priority": "Normal",
                    "description": document,
                    "teams": [rule["match_team"]["id"]],
                    "assigned_to": _resolve_assignees([PREFIX_AGENT_EMAIL["[HUMAN]"]]),
                },
            )
            ticket_id = created["id"]
    approval = _post(
        f"/api/cases/{ticket_id}/request-approval/", {"rule_id": rule["id"], "note": document}
    )
    return {"duplicate": False, **_approval_view(approval)}


@tool()
def crm_check_approval(ticket_id: str) -> Any:
    """Read the decision on a [DUYỆT] ticket, with the approved content.

    decision, from the CRM's approval record:
      pending   - nobody decided yet: wait.
      approved  - send, support_reply: a person sends it, then closes the ticket.
                  Other kinds: do what was approved, whether or not the ticket is
                  closed, after checking it was not done already.
      sent      - only send, support_reply: approved and the ticket is closed. For
                  kind=send call crm_log_outreach.
      rejected  - do not send; reason says why or what to change.
      cancelled - the request was withdrawn.
      none      - no request was filed on this ticket.
    """
    ticket = _get(f"/api/cases/{ticket_id}/")["cases_obj"]
    rows = _ticket_approvals(ticket_id)
    if not rows:
        return {"decision": "none", "ticket_id": ticket_id, "ticket": ticket["name"]}
    return _approval_view(rows[0], ticket.get("description"))


@tool()
def crm_list_approvals(decision: str = "all", lead_id: str | None = None, limit: int = 20) -> Any:
    """List approval requests, newest first, each ticket's latest request only.

    decision: all | pending | approved | sent | rejected | cancelled; see
    crm_check_approval. A sent message to a lead also carries
    "logged": false means crm_log_outreach still has to be called. counts covers
    every request, whatever the limit. Contents are left out; read one with
    crm_check_approval.
    """
    wanted = ("all", "pending", "approved", "sent", "rejected", "cancelled")
    if decision not in wanted:
        raise ValueError("decision must be one of: " + ", ".join(wanted))
    latest: dict[str, dict[str, Any]] = {}
    for row in _get("/api/cases/approvals/", {"state": "all"})["approvals"]:
        if _is_approval_ticket(row["case_summary"]["name"]):
            latest.setdefault(row["case_summary"]["id"], _approval_view(row))
    views = [v for v in latest.values() if not lead_id or v["lead_id"] == lead_id]
    counts: dict[str, int] = {}
    for v in views:
        counts[v["decision"]] = counts.get(v["decision"], 0) + 1
    chosen = [v for v in views if decision in ("all", v["decision"])][: _cap(limit)]
    timelines: dict[str, list[dict[str, Any]]] = {}
    for v in chosen:
        v.pop("content")
        if v["decision"] == "sent" and v["kind"] == "send" and v["lead_id"]:
            lead = v["lead_id"]
            if lead not in timelines:
                timelines[lead] = _lead_interactions(lead)
            v["logged"] = _logged_outreach(timelines[lead], v["approval_id"]) is not None
    return {"counts": counts, "approvals": chosen}


@tool()
def crm_list_interactions(lead_id: str, limit: int = 20) -> Any:
    """List messages, calls and meetings logged on a lead, newest first."""
    return _get("/api/interactions/", {"lead": lead_id, "limit": _cap(limit)})


_HISTORY_OBJECTS = ("lead", "contact", "account", "deal", "ticket", "task")


@tool()
def crm_get_history(
    object: str, record_id: str, field: str | None = None, offset: int = 0
) -> Any:
    """Read who changed which field of one record, newest first, 20 entries a page.

    object: lead | contact | account | deal (opportunity) | ticket | task.
    field: only changes of this field, by its name, e.g. "status".
    offset: "next_offset" of the page before; null there means no more.
    via: person | bulk | import | api | automation | system. For "api", actor is
    the bot that made the change, e.g. "Lifecycle Agent"; "claude-agent" is the
    event bridge or an operator's script. Up to 2026-12-28 all bots shared
    "claude-agent", so an entry of that time cannot tell which bot it was.
    Creating a record is not an entry, and changes before the CRM upgrade of
    2026-12-28 were not kept: an empty history does not prove nothing changed.
    """
    if object not in _HISTORY_OBJECTS:
        raise ValueError("object must be one of: " + ", ".join(_HISTORY_OBJECTS))
    data = _get(
        f"/api/activities/history/{object}/{record_id}/",
        {"field": field, "offset": offset},
    )
    history = []
    for row in data["results"]:
        entry = {"at": row["created_at"], "actor": row["actor"], "via": row["source"]}
        if row["source_name"]:
            entry["rule"] = row["source_name"]
        entry["changes"] = [
            {k: c[k] for k in ("field", "old", "new")} for c in row["changes"]
        ]
        history.append(entry)
    return {"history": history, "next_offset": data["next"]}


@tool()
def crm_log_outreach(
    ticket_id: str,
    sent_text: str | None = None,
    occurred_at: str | None = None,
) -> Any:
    """Record on the lead a message that a PERSON has already sent. Sends nothing.

    Works only when crm_check_approval says "sent" for this [DUYỆT] ticket. Lead,
    channel, subject and text come from the approved request.
    sent_text: only when the person says they sent different words.
    occurred_at: ISO time of sending, default now.
    Also completes the [LIFE] task named in the request, and moves the lead to
    "in process" when it has no status or is "assigned". Calling it twice does
    not log twice. Problems in those later steps are returned in "warnings"; the
    logged message stands.
    """
    state = crm_check_approval(ticket_id)
    if state["decision"] != "sent":
        raise ValueError(
            f"Refused: decision is {state['decision']}, not sent. Nothing was written. "
            "The approver approves it in Tickets > Approvals, sends it, then closes the ticket."
        )
    lead_id, channel = state["lead_id"], state["channel"]
    if state["kind"] != "send" or not lead_id or channel not in _CHANNELS:
        raise ValueError("This request is not a message to a lead; nothing was written")
    text = (sent_text or state["content"] or "").strip()
    if not text:
        raise ValueError("The request holds no text; pass sent_text")

    logged = _logged_outreach(_lead_interactions(lead_id), state["approval_id"])
    result: dict[str, Any] = {"duplicate": logged is not None, "lead_id": lead_id}
    if logged is None:
        label = channel if _CHANNELS[channel] != channel else ""
        payload = {
            "lead": lead_id,
            "kind": _CHANNELS[channel],
            "direction": "outbound",
            "subject": " — ".join(x for x in (label.capitalize(), state["subject"]) if x)[:200],
            "body": f"{text}\n\n— Duyệt bởi {state['approver']} [approve:{state['approval_id']}]",
        }
        if occurred_at:
            payload["occurred_at"] = occurred_at
        logged = _post("/api/interactions/", payload)
    result["interaction_id"] = logged.get("id")

    # Safe to repeat, so a second call finishes what a failed first one left.
    warnings: list[str] = []
    try:
        lead = _get(f"/api/leads/{lead_id}/")["lead_obj"]
        if _norm(lead.get("status")) in ("", "assigned"):
            _patch(f"/api/leads/{lead_id}/", {"status": "in process"})
            result["lead_status"] = "in process"
    except Exception as exc:
        warnings.append(f"lead status: {exc}")
    if state["followup_task_id"]:
        try:
            _patch(f"/api/tasks/{state['followup_task_id']}/", {"status": "Completed"})
        except Exception as exc:
            warnings.append(f"follow-up task: {exc}")
    if warnings:
        result["warnings"] = warnings
    return result


@tool()
def crm_log_reply(
    lead_id: str,
    kind: str,
    body: str,
    subject: str | None = None,
    occurred_at: str | None = None,
) -> Any:
    """Record on the lead a reply the customer sent. Use only words a person
    gave you in the chat or in a CRM comment; never guess a reply.

    kind: email | whatsapp | sms | call | meeting (Zalo / LinkedIn: use "sms" and
        name the channel in subject). occurred_at: ISO time, default now.
    An identical reply already logged is returned with duplicate=true.
    """
    if kind not in ("email", "whatsapp", "sms", "call", "meeting"):
        raise ValueError("kind must be one of: email, whatsapp, sms, call, meeting")
    if not body.strip():
        raise ValueError("body must hold the customer's reply")
    for i in _lead_interactions(lead_id):
        if i.get("direction") == "inbound" and i.get("kind") == kind and _norm(i.get("body")) == _norm(body):
            return {"duplicate": True, "interaction_id": i.get("id"), "lead_id": lead_id}
    payload = {
        "lead": lead_id,
        "kind": kind,
        "direction": "inbound",
        "subject": (subject or "")[:200],
        "body": body.strip(),
    }
    if occurred_at:
        payload["occurred_at"] = occurred_at
    logged = _post("/api/interactions/", payload)
    return {"duplicate": False, "interaction_id": logged.get("id"), "lead_id": lead_id}


@tool()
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
    lead_id: str | None = None,
) -> Any:
    """Create a task. Use title prefix [MKT] or [COACH] when useful.

    status: New | In Progress | Completed (default New).
    priority: Low | Medium | High (default Medium).

    due_date: ISO date if your CRM accepts it on this field name.
    assigned_to: profile UUID, agent email (e.g. coach-agent@sell-ai.store) or agent
        name (e.g. "Sales Coach"); a list of those is accepted too. When omitted,
        the assignee is chosen from the title prefix: [COACH] -> coach-agent,
        [RESEARCH] -> research-agent, [MKT] -> content-agent, [LIFE] -> lifecycle-agent,
        [PROSPECT] -> prospector-agent, [STRAT] / [STRATEGY] -> strategy-agent,
        [DELIV] / [DELIVERY] / [SUP] / [SUPPORT] -> delivery-agent
        (@sell-ai.store); [HUMAN] -> Duc Tran (admin@sell-ai.store, the
        human approver). Delivery aliases for assigned_to: "Delivery & Support",
        "delivery", "support", "delivery-agent@sell-ai.store". Human aliases for assigned_to: "Duc Tran", "duc",
        "admin@sell-ai.store", "human", "owner", "approver".
    account / opportunity / lead: UUID of the parent record. BottleCRM links a
        task to at most ONE parent, so pass only one of them. lead_id is the same as lead.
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
    for key, value in (("account", account), ("opportunity", opportunity), ("lead", lead or lead_id)):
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
    if not parents and str(body["title"]).strip().upper().startswith(("[RESEARCH]", "[MKT]", "[LIFE]")):
        notes.append("NOT linked to any lead: the next step will not start. If it is about one lead, "
                     "link it now with crm_update_task")
    if str(body["title"]).strip().upper().startswith("[APPROVE]"):
        raise ValueError("Refused: ask for approval with crm_request_approval, not with a task")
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


@tool()
def crm_update_task(
    task_id: str,
    status: str | None = None,
    description: str | None = None,
    title: str | None = None,
    extra_json: str | dict[str, Any] | None = None,
    append_description: str | None = None,
    due_date: str | None = None,
) -> Any:
    """PATCH a task (status, description, title, due_date, or extra fields via extra_json).

    due_date: YYYY-MM-DD.

    append_description adds text below the current description; use it to add
    findings or notes. description REPLACES the whole text, so use it only to
    rewrite the task. Pass one or the other.

    [APPROVE] / [HUMAN] tasks are completed, renamed or reassigned only by people.
    """
    body: dict[str, Any] = {}
    if status is not None:
        body["status"] = status
    if description is not None:
        body["description"] = description
    if title is not None:
        body["title"] = title
    if due_date is not None:
        body["due_date"] = due_date
    if extra_json:
        body.update(_extra(extra_json))
    if append_description and append_description.strip():
        if "description" in body:
            raise ValueError("Pass either description or append_description, not both")
        body["description"] = ""  # filled in below, from the current text
    if not body:
        raise ValueError("Provide at least one field to update")
    _guard_human_task(task_id, body)
    if append_description and append_description.strip():
        text = crm_get_task(task_id)["task"].get("description") or ""
        body["description"] = f"{text.rstrip()}\n\n{append_description.strip()}".strip()
    return _patch(f"/api/tasks/{task_id}/", body)


@tool()
def crm_list_accounts(
    search: str | None = None,
    limit: int = 20,
) -> Any:
    """List accounts/companies."""
    return _get(
        "/api/accounts/",
        {"search": search, "limit": _cap(limit)},
    )


@tool()
def crm_get_account(account_id: str) -> Any:
    """Get one account (often includes related contacts/opportunities)."""
    return _get(f"/api/accounts/{account_id}/")


@tool()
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
    client: str | None = None,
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
        country as two letters, state, source_detail, source_ref, ...). Always give
        country, and state for the US: an email waits for the office hours there.

    client: the company we sell for ("khách thuê"), as crm_get_client names it. Pass it
        only when the person who gave the order named that company; the system then
        works on the lead by itself.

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
    _guard_lead(body)
    if client and client.strip():
        body["custom_fields"] = {**(body.get("custom_fields") or {}), _CLIENT_FIELD: _client_profile(client)["name"]}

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


@tool()
def crm_list_contacts(search: str = "", limit: int = 20) -> Any:
    """List contacts (people). Optional search over first/last name, email, phone."""
    return _get("/api/contacts/", {"search": search, "limit": _cap(limit)})


@tool()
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


@tool()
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


@tool()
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
        PROPOSAL | NEGOTIATION | CLOSED_LOST (labels accepted);
        empty = first open stage of the default pipeline. Won stages are
        refused: only Duc Tran closes a deal as won.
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
    _refuse_won_stage(body)
    created = _post("/api/opportunities/", body)
    oid = created.get("id") if isinstance(created, dict) else None
    out: dict[str, Any] = {"id": oid, "result": created}
    if oid:
        try:
            out["opportunity"] = _opportunity_detail(oid)
        except Exception:
            pass
    return out


@tool()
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

    stage: PROSPECTING | QUALIFICATION | PROPOSAL | NEGOTIATION | CLOSED_LOST.
    Only move a deal after the user confirms. Won stages are refused:
    call crm_request_approval and Duc Tran closes the deal in the CRM.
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
    _refuse_won_stage(body)
    result = _patch(f"/api/opportunities/{opportunity_id}/", body)
    out: dict[str, Any] = {"id": opportunity_id, "result": result}
    try:
        out["opportunity"] = _opportunity_detail(opportunity_id)
    except Exception:
        pass
    return out


@tool()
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


@tool()
def crm_list_kb(search: str = "", limit: int = 20) -> Any:
    """List Knowledge base articles (BottleCRM Solutions, GET /api/cases/solutions/).
    Optional search in title and description. Use crm_get_kb(article_id) for one article.
    """
    answer = _get("/api/cases/solutions/", {"search": search, "limit": _cap(limit)})
    if isinstance(answer, dict) and isinstance(answer.get("results"), list):
        answer = {**answer, "results": [r for r in answer["results"] if not _is_contract(r)]}
    return answer


@tool()
def crm_get_kb(article_id: str) -> Any:
    """Get one Knowledge base article by id (full description/body)."""
    article = _get(f"/api/cases/solutions/{article_id}/")
    if _is_contract(article):
        raise ValueError("Refused: this is a contract with a client's fees, which only people read. Go on without it; ask a person if you need to.")
    return article


@tool()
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
    if title.strip().upper().startswith(_CLIENT_ARTICLE):
        raise ValueError("Refused: a person writes the client profiles. Put a draft in a [HUMAN] task instead.")
    if _is_contract({"title": title}):
        raise ValueError("Refused: a person writes the contracts. Put a draft in a [HUMAN] task instead.")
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


@tool()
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


@tool()
def crm_get_project(project_id: str) -> Any:
    """Get one Project by id (GET /api/projects/<id>/)."""
    return _get(f"/api/projects/{project_id}/")


@tool()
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
    status: active | on_hold | cancelled (default active); completed is refused.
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
    _refuse_completed_project(body)
    created = _post("/api/projects/", body)
    pid = created.get("id") if isinstance(created, dict) else None
    return {"duplicate": False, "id": pid, "project": created.get("project") if isinstance(created, dict) else created}


@tool()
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

    status: active | on_hold | cancelled. completed (final handover / nghiem
    thu) is refused: call crm_request_approval and Duc Tran completes the project
    in the CRM.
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
    _refuse_completed_project(body)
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


@tool()
def crm_list_tickets(
    search: str = "",
    status: str | None = None,
    priority: str | None = None,
    limit: int = 20,
) -> Any:
    """List support Tickets (BottleCRM Cases, GET /api/cases/).

    search matches ticket name or description. status: New | Assigned | Pending |
    Closed | Rejected. priority: Low | Normal | High | Urgent.
    Tickets named "[DUYỆT] ..." are approval requests, not customer support: leave
    them out of support work and counts (open_count includes them).
    Note: the MCP token belongs to a USER profile, so only tickets it created,
    is assigned to, or watches are visible. Returns {"cases": [...], ...}.
    """
    params: dict[str, Any] = {"search": search, "limit": _cap(limit)}
    if status:
        params["status"] = _ticket_choice(status, _TICKET_STATUS, "status")
    if priority:
        params["priority"] = _ticket_choice(priority, _TICKET_PRIORITY, "priority")
    return _get("/api/cases/", params)


@tool()
def crm_get_ticket(ticket_id: str) -> Any:
    """Get one Ticket (Case) by id (GET /api/cases/<id>/), including comments."""
    return _get(f"/api/cases/{ticket_id}/")


@tool()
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
    if _is_approval_ticket(name):
        raise ValueError("Refused: [DUYỆT] tickets are made by crm_request_approval")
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


@tool()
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
    customer reply still requires Duc Tran's approval of that reply
    (crm_request_approval, kind=support_reply). [DUYỆT] tickets are refused here.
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
    _guard_approval_ticket(ticket_id, body)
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


@tool()
def crm_list_documents(search: str = "", limit: int = 20) -> Any:
    """List Documents (GET /api/documents/). search matches the document title.

    Note: the MCP token belongs to a USER profile, so only documents it created
    or that are shared with it are visible. Returns active and inactive documents.
    """
    return _get("/api/documents/", {"title": search, "limit": _cap(limit)})


@tool()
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
