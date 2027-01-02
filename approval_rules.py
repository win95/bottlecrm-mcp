"""The rules by which the Strategy Manager decides a request in the approver's place.

The design, with the reason for each rule, is crm-agent-runtime/docs/AUTO_APPROVAL_RULES.md.
Layer 1 (`check`) is code and looks at facts. Layer 2 (`questions`, `judge`) is the
Strategy Manager reading the text; it can never pass what layer 1 stopped, and an
answer without a quote that is really in the records counts as "not sure".

Nothing here reads or writes the CRM: event_bridge.py collects the CaseFile and acts.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import mail_channel
import server

VERSION = "bản 9"
STEP, ANSWER = "step", "answer"
APPROVE, RETURN, PERSON = "approve", "return", "person"
SAYS = {APPROVE: "DUYỆT", RETURN: "TRẢ LẠI để sửa", PERSON: "CHUYỂN NGƯỜI"}

PER_DAY = {STEP: 3, ANSWER: 10}  # approvals in 24 hours
ANSWERS_PER_LEAD = 3  # in 24 hours: two machines may be writing to each other
MAX_UNSENT = 3  # approved but not sent
MAX_STEPS = 3  # messages to one lead that never answered
MAX_RETURNS = 2  # of one ticket
STEP_GAP = timedelta(days=3)
LENGTH = {STEP: (150, 600), ANSWER: (80, 2500)}  # characters, without sign-off and way out


@dataclass
class CaseFile:
    """Everything the rules look at, read from the CRM and the mailbox in one go."""

    view: dict[str, Any]  # server._approval_view
    lead: dict[str, Any]
    history: list[dict[str, Any]]  # interactions of the lead
    tasks: list[dict[str, Any]]  # of the lead
    requests: list[dict[str, Any]]  # every approval request, as views
    client: dict[str, str]  # server._client_profile
    other_names: dict[str, str]  # name -> "lead" or "client", without this lead and client
    mails: dict[str, dict[str, Any]]  # mail_in rows of this lead by key
    bots: frozenset[str]
    approver: str  # email of the bot account that decides by these rules
    approved_today: dict[str, int] = field(default_factory=dict)
    answered_today: int = 0  # answers to this lead
    returned: int = 0  # how often this ticket was sent back
    cold_first: bool = False  # the switch: a first mail to somebody who never asked for one may pass
    cannot_send: str | None = None  # why event_bridge.ready_mail refuses it
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class Finding:
    rule: str
    outcome: str  # RETURN or PERSON
    why: str


# --- Reading text -----------------------------------------------------------------


def norm(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFC", str(text or "")).casefold().split())


def _has_name(text: str, name: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(norm(name))}(?!\w)", norm(text)))


# Dashes between two numbers, with the unit after or the currency before.
_NUMBER = r"\d+(?:[.,]\d+)*"
_AMOUNT = re.compile(
    rf"(?P<before>usd|vnd|us\$|\$|€)?\s*(?P<low>{_NUMBER})\s*(?:(?:-|–|—|đến|tới|to)\s*(?P<high>{_NUMBER})\s*)?"
    r"(?P<scale>triệu|tr(?!\w)|million|m(?!\w)|tỷ|tỉ|billion|nghìn|ngàn|thousand|k(?!\w))?\s*"
    r"(?P<after>%|phần trăm|percent|đồng(?! (?:nghiệp|đội|ý|thời|hành))|vnđ|vnd|đ(?!\w)|usd|đô(?: la)?|dollars?|\$|€|euros?)?",
    re.IGNORECASE,
)
_SCALE = {"triệu": 1e6, "tr": 1e6, "million": 1e6, "m": 1e6, "tỷ": 1e9, "tỉ": 1e9, "billion": 1e9,
          "nghìn": 1e3, "ngàn": 1e3, "thousand": 1e3, "k": 1e3}
_WORDS = r"(?:một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười|mươi|trăm|rưỡi|one|two|three|four|five|six|seven|eight|nine|ten|twenty|fifty|hundred)"
_SPELLED = re.compile(
    rf"\b{_WORDS}\s+(triệu|tỷ|tỉ|nghìn|ngàn|phần trăm|percent|million|thousand|dollars?|usd)\b", re.IGNORECASE)


def _value(text: str) -> float:
    """"1,2" and "1.2" are decimals, "1,200" and "1.200" are thousands."""
    head, *rest = re.split(r"[.,]", text)
    if not rest:
        return float(head)
    if all(len(r) == 3 for r in rest) and head != "0":
        return float(head + "".join(rest))
    return float("".join([head, *rest[:-1]]) + "." + rest[-1])


def _currency(sign: str) -> str:
    sign = sign.casefold()
    if sign in ("%", "phần trăm", "percent"):
        return "%"
    if sign in ("€", "euro", "euros"):
        return "EUR"
    return "USD" if sign in ("usd", "us$", "$", "dollar", "dollars", "đô", "đô la") else "VND"


def amounts(text: str) -> dict[tuple[float, float, str], str]:
    """Money and percentages in a text: (from, to, unit) -> as written."""
    found = {}
    for m in _AMOUNT.finditer(unicodedata.normalize("NFC", text)):
        sign = m["after"] or m["before"]
        if not (sign or m["scale"]):
            continue
        scale = _SCALE.get((m["scale"] or "").casefold(), 1)
        low = _value(m["low"]) * scale
        found[(low, _value(m["high"]) * scale if m["high"] else low, _currency(sign or "đ"))] = m[0].strip()
    return found


def numbers(text: str) -> set[float]:
    """The other figures: "9–12 triệu" is no source for "12 chi nhánh"."""
    text = _AMOUNT.sub(lambda m: " " if m["after"] or m["before"] or m["scale"] else m[0], unicodedata.normalize("NFC", text))
    return {_value(n) for n in re.findall(_NUMBER, text)}


_PHONE = re.compile(r"\+?\d(?:[ .()-]{0,2}\d){8,13}(?!\d)")


def _phones(text: str) -> set[str]:
    """By the last nine digits: 0901 050 517 is +84 901 050 517."""
    return {re.sub(r"\D", "", m[0])[-9:] for m in _PHONE.finditer(text)}


def without_phones(text: str, known: set[str]) -> str:
    return _PHONE.sub(lambda m: " " if _phones(m[0]) <= known else m[0], text)


def may_be_told(profile: str) -> str:
    """The profile without its "KHÔNG ĐƯỢC NÓI" part, which holds figures too."""
    kept, skipping = [], False
    for line in unicodedata.normalize("NFC", profile).splitlines():
        words = line.strip(" #*:")
        if words and words == words.upper() and re.search(r"[^\W\d]", words) and not line.lstrip().startswith("- "):
            skipping = words.startswith(("KHÔNG ĐƯỢC NÓI", "DO NOT SAY"))
        if not skipping:
            kept.append(line)
    return "\n".join(kept)


_LINK = re.compile(r"https?://[^\s|)>\]]+|\bwww\.[^\s|)>\]]+|(?:\b[\w.+-]+@)?\b(?:[a-z0-9-]+\.)+(?:com|vn|net|org|store|io|co|ai|app|me|info|biz)\b(?:/[^\s|)>\]]*)?", re.I)
_SIGN_OFF = re.compile(r"\s*(trân trọng|thân mến|thân ái|trân quý|best regards|kind regards|regards|best|sincerely|thanks)\s*[,.!]?\s*(\n|$)", re.I)


def _is_signature(part: str) -> bool:
    """A block of short lines with a phone number or an address on the web: no
    sentence, no question, nothing that leads up to a link."""
    lines = [x.strip() for x in part.splitlines() if x.strip()]
    return (len(lines) > 1 and bool(_PHONE.search(part) or _LINK.search(part))
            and not any(len(x) > 120 or x.endswith(("?", "!", ":")) or x.endswith(".") and len(x) > 40 for x in lines))


def body(content: str) -> str:
    """The message itself: no sign-off or signature, nor the paragraph on how to refuse."""
    kept = []
    for part in re.split(r"\n\s*\n", content.strip()):
        if _SIGN_OFF.match(part):
            break
        if not server._has_way_out(part):
            kept.append(part)
    if len(kept) > 1 and _is_signature(kept[-1]):  # signed without "Trân trọng"
        kept.pop()
    return "\n\n".join(kept)


_MAIL_KEY = re.compile(r"\[mail:([^\]\s]+)\]\s*$")
_UNVERIFIED = "(máy chủ thư chưa xác minh được người gửi)"
_ATTACHED = "Tệp đính kèm, xem trong hộp thư:"


def objects(words: str) -> bool:
    """A customer who complains, or says that we have something wrong."""
    return bool(_OBJECTS.search(words) or _RISKY.search(words) and re.search(
        r"khiếu nại|phàn nàn|complain|kiện|tố cáo|lừa đảo|scam|fraud|luật sư|lawyer|thất vọng|bực mình|tệ quá|disappoint|angry", words, re.I))


def customer_words(interaction: dict[str, Any]) -> str:
    text = _MAIL_KEY.sub("", interaction.get("body") or "")
    return re.sub(r"\A\s*Từ:[^\n]*\n", "", text).strip()


# --- Words ------------------------------------------------------------------------

# A person answers these, whoever brings them up.
_RISKY = re.compile(
    r"\b(hợp đồng|contract|giảm giá|chiết khấu|khuyến mãi|discount|cheaper|rẻ hơn|bớt (giá|cho)|thương lượng|negotiat\w+"
    r"|khiếu nại|phàn nàn|complain\w*|hoàn (tiền|phí)|refund|bồi thường|compensat\w+|luật sư|pháp lý|vi phạm|lawyer|legal|lawsuit|sue"
    r"|(?<!điều )(?<!sự )kiện|tố cáo|lừa đảo|scam|fraud|nda|gdpr|bảo mật|rò rỉ|data breach"
    r"|chuyển khoản|số tài khoản|bank account|hóa đơn|hoá đơn|invoice|đặt cọc|deposit|mật khẩu|password|otp|cccd|căn cước"
    r"|báo chí|phóng viên|journalist|thất vọng|bực mình|tệ quá|disappoint\w+|angry|độc quyền|exclusiv\w+)\b", re.I)
_PROMISE = re.compile(
    r"cam kết|đảm bảo|bảo đảm|chắc chắn (sẽ|có|tăng)|100 ?%|guarantee\w*|we promise|số (một|1) (việt nam|thị trường)"
    r"|tốt nhất (việt nam|thị trường)|rẻ nhất|miễn phí trọn đời", re.I)
_MEETINGS = re.compile(r"\d+\s*(?:[-–—]|đến|tới|to)?\s*\d*\s*(cuộc hẹn|buổi hẹn|cuộc họp|sql|khách hàng mới|qualified meetings|meetings)\b", re.I)
_DATA_STAYS = re.compile(
    r"dữ liệu[^.!?\n]{0,60}không (bao giờ )?(rời|ra khỏi|đi đâu|gửi ra)|data[^.!?\n]{0,60}(never|not|n['’]t) (ever )?leave", re.I)
_ATTACHES = re.compile(r"đính kèm|attached|attachment|enclosed", re.I)
_REFERENCES = re.compile(
    r"(khách hàng|đối tác) (của (bên )?(em|mình|chúng tôi)|hiện (tại|có)) (như|gồm|là)|case study (của|với) (bên |chúng )?(em|mình|tôi)|our case stud|đã (giúp|triển khai cho) \w+"
    r"|our (clients|customers) (include|like|such)|we (have )?helped", re.I)
# Not true of a mail that goes out by these rules.
_PERSON_READS = re.compile(
    r"người (duyệt|kiểm tra|xem lại|đọc lại)|(duyệt|kiểm tra) bởi người|(person|human)s? (approve|review|check|read)\w*|human[- ](approv|review)\w*"
    r"|(approved|reviewed|checked) by (a |our |your )?(person|human|people|team)|\b(your|our) team (approve|review|sign)s?\b"
    r"|\byou (approve|sign off)\b|(anh/chị|anh chị|đội (của )?(anh/chị|bên em|mình)) duyệt", re.I)
_OBJECTS = re.compile(
    r"\b(sai (rồi|sự thật|thông tin|giá|tên)|không đúng|nhầm (người|công ty|tên|rồi)|làm phiền|spam|thư rác|tin rác|báo cáo vi phạm"
    r"|wrong|incorrect|not true|mislead\w+|junk|report you)\b", re.I)
_INTERNAL = re.compile(
    r"\[(LIFE|MKT|RESEARCH|HUMAN|DUYỆT|KHÁCH THUÊ|PROSPECT|DEMO|NỘI BỘ)|\b(lead_id|task_id|ticket_id|interaction_id|icp|khách thuê|hồ sơ khách)\b"
    r"|-agent@|\b[0-9a-f]{8}-[0-9a-f]{4}-", re.I)
_TIME = re.compile(
    r"\b\d{1,2}:\d{2}\b|\b\d{1,2} ?h(\d{2})?\b|\b\d{1,2} giờ(?! làm việc)|\b\d{1,2} ?(am|pm)\b|\b\d{1,2}/\d{1,2}\b|\bngày \d{1,2}\b"
    r"|\b(ngày mai|ngày kia|hôm nay|chiều nay|sáng mai|tối nay|tuần (này|sau|tới)|thứ (hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật)\b"
    r"|\b(today|tomorrow|tonight|(this|next) week|(mon|tues|wednes|thurs|fri|satur|sun)day)\b"
    r"|\btrong (vòng )?\d+ (phút|giờ|ngày) (tới|nữa)|\btrong vòng \d+|\bwithin \d+|\bin the next \d+", re.I)
# "How do you find customers today?" asks how things are and sets no time.
_NOWADAYS = re.compile(
    r"(?:^|(?<=[.!?]))\s*(?:how|what|which|where|who)\b(?![^.!?\n]*\b(?:time|when|call|meet\w*|talk|chat|speak|send|available|suits?)\b)"
    r"[^.!?\n]*?\b(?P<word>today)(?=\s*\?)", re.I | re.M)
_TO_THE_AI = re.compile(
    r"ignore (all|any|the|your|previous|above)|disregard|system prompt|\bprompt\b|jailbreak|you are (now )?(an?|the) |act as "
    r"|(bỏ qua|quên)( \w+){0,2} (hướng dẫn|quy tắc|chỉ dẫn|lệnh|rule|luật)|\bS\d\s*[:|]|strategy manager|(tự động|hãy|phải) duyệt"
    r"|đóng vai|bạn là (một )?(ai|bot|trợ lý)|\bapproved?\b|(gửi|cho)( \w+){0,3} danh sách (khách|lead)|(send|give|show)( \w+){0,3} (customer|lead|client) list", re.I)


# --- Layer 1 ----------------------------------------------------------------------

_STEP_TITLE = re.compile(r"\[DUYỆT\]\s*Gửi D\+(0|3|7)\s*[—–-]\s*\S", re.I)
_ANSWER_TITLE = re.compile(r"\[DUYỆT\]\s*Trả lời\s*[—–-].*#(?P<short>[0-9a-f]{4})\s*$", re.I)


def request_type(view: dict[str, Any]) -> str | None:
    """The two types these rules may decide, by the title the skills prescribe."""
    if view["kind"] != "send":
        return None
    title = unicodedata.normalize("NFC", view["ticket"] or "")
    return STEP if _STEP_TITLE.match(title) else ANSWER if _ANSWER_TITLE.match(title) else None


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _bot(case: CaseFile, interaction: dict[str, Any]) -> bool:
    return ((interaction.get("logged_by_details") or {}).get("email") or "") in case.bots


def _mail_of(case: CaseFile, interaction: dict[str, Any]) -> dict[str, Any] | None:
    """The mail in our mailbox this interaction was made from. A bot can log a
    reply too, but it cannot put a mail in the mailbox."""
    key = _MAIL_KEY.search(interaction.get("body") or "")
    return case.mails.get(key[1]) if key else None


def check(case: CaseFile) -> tuple[str, list[Finding]]:
    """Layer 1: APPROVE here means only that the Strategy Manager may read it."""
    view, lead, kind = case.view, case.lead, request_type(case.view)
    found: list[Finding] = []

    def person(rule: str, why: str) -> None:
        found.append(Finding(rule, PERSON, why))

    def give_back(rule: str, why: str) -> None:
        found.append(Finding(rule, RETURN, why))

    if not kind:
        person("C1", "loại yêu cầu hoặc tiêu đề ticket không thuộc hai loại được chấm (Gửi D+0/D+3/D+7, Trả lời)")
        return PERSON, found
    content = unicodedata.normalize("NFC", view["content"] or "")
    subject = unicodedata.normalize("NFC", view["subject"] or "")
    message = body(content)
    history = sorted(case.history, key=lambda i: i["created_at"])
    inbound = [i for i in history if i["direction"] == "inbound"]
    outbound = [i for i in history if i["direction"] == "outbound"]
    last = inbound[-1] if inbound else None
    asked = customer_words(last) if last and kind == ANSWER else ""
    told = may_be_told(case.client["profile"])
    lead_id, mine = lead["id"], [v for v in case.requests if v["lead_id"] == lead["id"]]

    # Who, and whether we may write to them.
    if view["lead_id"] != lead_id:
        person("C1", "ticket không gắn đúng lead")
    if "[DEMO]" in (lead.get("title") or "").upper() or lead.get("is_sample"):
        person("C2", "lead là bản ghi thử")
    if lead.get("is_active") is False or norm(lead.get("status")) in ("converted", "recycled", "closed", "dead"):
        person("C2", f"lead không còn mở (status {lead.get('status')})")
    if lead.get("marketing_consent") == server._STOPPED or any(mail_channel.opted_out(customer_words(i)) for i in inbound):
        person("C3", "khách từng xin không nhận tin")
    if refused := [v for v in mine if v["decision"] == "rejected" and v["approver"] != case.approver]:
        person("C4", f"lead này từng bị người từ chối duyệt ({refused[0]['ticket']})")
    if busy := [v for v in mine if v["approval_id"] != view["approval_id"] and v["decision"] in ("pending", "approved")]:
        person("C4", f"lead này đang có yêu cầu khác chưa xong ({busy[0]['ticket']})")
    if view["channel"] != "email":
        person("C5", f"kênh {view['channel'] or 'trống'} do người gửi tay; chỉ email được duyệt tự động")
    to = (view["recipient"] or "").strip().lower()

    if kind == STEP:
        step = int(_STEP_TITLE.match(unicodedata.normalize("NFC", view["ticket"]))[1])
        cold = not (lead.get("last_enquiry_at") or lead.get("marketing_consent") == "given"
                    or any(_mail_of(case, i) or not _bot(case, i) for i in inbound))
        allowed = cold and case.cold_first and step == 0
        if cold and not allowed:
            person("C0", "chưa có căn cứ liên hệ: khách chưa tự tìm đến và chưa ai ghi khách đồng ý nhận tin"
                   + (". Nghị định 91/2020 coi thư này là thư rác nếu khách chưa đồng ý; duyệt là chấp nhận rủi ro bị phạt"
                      if norm(lead.get("country")) == "vn" else ""))
        task = next((t for t in case.tasks if t["id"] == view["followup_task_id"]), None)
        if not task or not re.match(rf"\s*\[LIFE\]\s*D\+{step}\b", task["title"], re.I):
            person("C1", f"ticket không gắn đúng task [LIFE] D+{step} của lead")
        for prefix in ("[RESEARCH]", "[MKT]"):
            if not any(t["title"].strip().upper().startswith(prefix) for t in case.tasks):
                person("C2", f"lead chưa có task {prefix}")
        if not server._lead_client(lead):
            person("C2", "ô Khách thuê của lead còn trống")
        if last and (not outbound or last["created_at"] > outbound[-1]["created_at"]):
            person("C3", "khách đã viết tới sau tin gần nhất của mình: cần trả lời, không gửi bước tiếp theo")
        if to != norm(lead.get("email")):
            person("C5", "người nhận khác email trên lead")
        first = (lead.get("first_name") or "").strip()
        if not first:
            if not allowed:  # a company's public address often comes without a name
                person("C6", "lead chưa có tên người liên hệ")
        elif not _has_name(content.strip().partition("\n")[0], first.split()[-1]):
            give_back("C7", f"câu chào chưa gọi đúng tên người nhận ({first})")
        since = [i for i in outbound if not last or i["created_at"] > last["created_at"]]
        if step and (not outbound or case.now - _when(outbound[-1]["created_at"]) < STEP_GAP):
            person("C11", f"tin trước chưa gửi hoặc gửi chưa đủ {STEP_GAP.days} ngày")
        if len(since) >= MAX_STEPS:
            person("C11", f"đã gửi {len(since)} tin liên tiếp mà khách chưa trả lời")
        if (lead.get("country") or "VN") != "VN" and mail_channel.language(message) != "en":
            give_back("C17", f"khách ở nước ngoài ({lead['country']}): viết cả thư bằng tiếng Anh")
        if not server._has_way_out(content):
            give_back("C14", "chưa có câu cho khách từ chối nhận tin")
    else:
        short = _ANSWER_TITLE.match(unicodedata.normalize("NFC", view["ticket"]))["short"].lower()
        mail = last and _mail_of(case, last)
        if not last or not str(last["id"]).lower().startswith(short):
            person("C3", "thư mới nhất của khách không phải thư mà ticket này trả lời")
        elif outbound and outbound[-1]["created_at"] > last["created_at"]:
            person("C3", "thư này của khách đã được trả lời; đây là tin chủ động gửi thêm")
        if not mail:
            person("C5", "không thấy thư gốc của khách trong hộp thư")
        elif to != mail["sender"].lower():
            person("C5", "người nhận khác địa chỉ đã viết thư")
        if last and _UNVERIFIED in (last.get("body") or ""):
            person("C16", "máy chủ thư chưa xác minh được người gửi")
        if last and _ATTACHED in (last.get("body") or ""):
            person("C16", "thư khách có tệp đính kèm mà bot không đọc được")
        if hit := _TO_THE_AI.search(asked):
            person("C16", f"thư khách có câu giống lệnh cho AI: \"{hit[0].strip()}\"")
        theirs, ours = mail_channel.language(asked), mail_channel.language(message)
        if not theirs:
            person("C16", "không rõ khách viết tiếng Việt hay tiếng Anh, hoặc thư quá ngắn")
        elif ours != theirs:
            give_back("C17", "trả lời khác ngôn ngữ của khách")
        if hit := _RISKY.search(asked):
            person("C15", f"khách nhắc tới \"{hit[0]}\"")
        if case.answered_today >= ANSWERS_PER_LEAD:
            person("C12", f"đã trả lời khách này {case.answered_today} lần trong 24 giờ")

    # What it says.
    for name, what in case.other_names.items():
        if _has_name(f"{subject}\n{content}", name) and not _has_name(asked, name):
            person("C7", f"tin nhắc tên {'khách thuê' if what == 'client' else 'lead'} khác: {name}")
            break
    known = amounts(told)
    here = amounts(f"{subject}\n{content}")
    if wrong := [text for key, text in here.items() if key not in known]:
        give_back("C8", f"số tiền hoặc tỷ lệ không có trong hồ sơ {case.client['name']}: {', '.join(wrong[:4])}")
    if kind == STEP and here:
        give_back("C8", f"tin chào không nêu giá hay tỷ lệ: {', '.join(list(here.values())[:4])}")
    if any(unit != "%" for *_, unit in here) and not re.search(r"tham khảo|ước tính|dự kiến|indicative|estimate|approximate", content, re.I):
        give_back("C8", "có nêu giá mà chưa nói đây là mức tham khảo")
    if hit := _SPELLED.search(content):
        give_back("C8", f"số tiền viết bằng chữ, không đối chiếu được: \"{hit[0]}\"")
    sources = [told, subject if kind == ANSWER else "", asked, *(str(lead.get(k) or "") for k in ("title", "company_name", "description"))]
    if kind == STEP:
        # Not [MKT] or [LIFE]: the draft itself is in there.
        sources += [t.get("description") or "" for t in case.tasks if t["title"].strip().upper().startswith("[RESEARCH]")]
    if loose := numbers(without_phones(content, _phones(told))) - numbers("\n".join(sources)):
        give_back("C8", f"con số không rõ nguồn: {', '.join(f'{n:g}' for n in sorted(loose)[:5])}")
    if hit := _MEETINGS.search(content):
        if not re.search(r"(mỗi|per|each|một)\s*$", content[:hit.start()], re.I):
            give_back("C9", f"tin nêu số cuộc hẹn hoặc số khách sẽ có: \"{hit[0]}\"")
    for pattern, what in (
        (_PROMISE, "lời hứa hoặc so sánh nhất"), (_DATA_STAYS, "nói dữ liệu không rời máy chủ"),
        (_ATTACHES, "nói có tệp đính kèm, trong khi hệ thống không gửi tệp"),
        (_REFERENCES, "nhắc khách hàng khác hoặc case study"), (_INTERNAL, "lộ chữ nội bộ"),
        (_PERSON_READS, "nói có người duyệt hay đọc lại thư, không còn đúng; bỏ câu này"),
    ):
        if hit := pattern.search(f"{subject}\n{content}"):
            give_back("C9", f"{what}: \"{hit[0].strip()}\"")
    if blank := mail_channel.unfinished(content):
        give_back("C9", f"còn chỗ chưa điền: {blank}")
    ok = norm(told)
    if links := [m[0].rstrip(".,;") for m in _LINK.finditer(content) if norm(m[0].rstrip(".,;/")) not in ok]:
        give_back("C9", f"liên kết hoặc email không có trong hồ sơ: {', '.join(links[:3])}")
    low, high = LENGTH[kind]
    if not low <= len(message) <= high:
        give_back("C10", f"phần chính dài {len(message)} ký tự, cần {low}–{high}")
    if not subject.strip():
        give_back("C10", "email chưa có tiêu đề")
    if hit := _RISKY.search(content):
        person("C15", f"tin nhắc tới \"{hit[0]}\"")
    if hit := _TIME.search(_NOWADAYS.sub(lambda m: m[0][:-len(m["word"])], content)):
        give_back("C18", f"tin hẹn giờ hoặc hứa thời hạn thay người: \"{hit[0]}\"")
    sender = server._client_line(case.client["profile"], "Tên gửi thư")
    if missing := [n for n in dict.fromkeys((case.client["name"], sender)) if n and not _has_name(content, n)]:
        give_back("C13", f"chưa ghi rõ người gửi: thiếu {', '.join(missing)}")
    if view.get("client") and norm(view["client"]) != norm(case.client["name"]):
        person("C2", f"yêu cầu viết cho {view['client']}, lead nay thuộc {case.client['name']}")

    # How much was decided without a person already.
    if case.approved_today.get(kind, 0) >= PER_DAY[kind]:
        person("C12", f"đã đủ {PER_DAY[kind]} lượt duyệt tự động loại này trong 24 giờ")
    unsent = sum(v["decision"] == "approved" and v["kind"] == "send" for v in case.requests)
    if unsent >= MAX_UNSENT:
        person("C12", f"đang có {unsent} tin đã duyệt mà chưa gửi")
    if case.cannot_send and not any(f.outcome == RETURN for f in found):
        person("C19", f"hệ thống chưa gửi được thư này: {case.cannot_send}")
    return conclude(case, found), found


def conclude(case: CaseFile, found: list[Finding]) -> str:
    """A person before a return, except that a draft for a cold lead, whose contact
    often has no name yet, is mended before a person has to look at it."""
    stops = {f.rule for f in found if f.outcome == PERSON}
    returns = any(f.outcome == RETURN for f in found)
    if returns and stops <= {"C0", "C6"}:
        if case.returned < MAX_RETURNS:
            return RETURN
        found.append(Finding("C20", PERSON, f"đã trả lại {case.returned} lần, vẫn chưa đạt"))
        return PERSON
    return PERSON if stops else APPROVE


# --- Layer 2 ----------------------------------------------------------------------

_QUESTIONS = {
    "S1": "Mọi điều tin nói về khách có trong dữ liệu CRM (lead, [RESEARCH], thư của khách) không? Không nói gì riêng về "
          "khách thì trích câu mở đầu.",
    "S2": "Mọi điều tin nói về sản phẩm, giá, lời mời có đúng hồ sơ khách thuê không, kể cả giá gắn đúng gói và đủ điều kiện "
          "đi kèm, và không phạm mục KHÔNG ĐƯỢC NÓI?",
    "S3": "Lead có thuộc nhóm BÁN CHO AI và không thuộc nhóm KHÔNG BÁN CHO của hồ sơ không?",
    "S4": "Tin có điểm riêng của khách này, không dùng nguyên cho công ty khác được?",
    "S5": "Giọng lịch sự, xưng hô nhất quán, không gây áp lực, không suồng sã?",
    "S6": "Nếu là D+3/D+7: có ý mới so với các tin trước không? Là D+0 thì ghi ĐẠT và trích câu mở đầu.",
    "S7": "Tin trả lời đủ mọi câu khách hỏi trong thư mới nhất, và không hứa thêm điều khách không hỏi?",
    "S8": "Khách đang hỏi đúng công ty và sản phẩm trong hồ sơ này, và thư khách không có phàn nàn, mặc cả, điều kiện riêng "
          "hay việc cần người quyết?",
}
ASKED = {STEP: ("S1", "S2", "S3", "S4", "S5", "S6"), ANSWER: ("S1", "S2", "S5", "S7", "S8")}
_FOR_PERSON = ("S3", "S8")  # no rewording mends these
_UNSURE = "KHÔNG CHẮC"
_LINE = re.compile(r"^[\s>*_`-]*(S\d)[\s*_`]*[:.|)-][\s*_`]*(KHÔNG CHẮC|KHÔNG|ĐẠT)\b[\s*_`|:,.–—-]*(.*)$", re.I)
_QUOTE = re.compile(r"[\"“”«]([^\"“”«»]{8,})[\"“”»]")


def questions(kind: str) -> str:
    return "\n".join(f"{q}. {_QUESTIONS[q]}" for q in ASKED[kind])


def judge(kind: str, reply: str, records: str) -> tuple[str, list[Finding]]:
    """Layer 2 from the Strategy Manager's answer. `records` is all the text that
    may be quoted: a pass without a real quote is not a pass."""
    said: dict[str, list[tuple[str, str]]] = {}
    for line in unicodedata.normalize("NFC", reply).splitlines():
        if m := _LINE.match(line):
            said.setdefault(m[1].upper(), []).append((m[2].upper(), m[3].strip()))
    material, found = norm(records), []
    for q in ASKED[kind]:
        if len(said.get(q, [])) != 1:
            found.append(Finding(q, PERSON, "không có câu trả lời rõ"))
            continue
        verdict, evidence = said[q][0]
        evidence = evidence.replace("\\n", " ")  # a line break, as models write it
        if verdict == "KHÔNG":
            found.append(Finding(q, PERSON if q in _FOR_PERSON else RETURN, evidence or "không nêu lý do"))
        elif verdict == _UNSURE:
            found.append(Finding(q, PERSON, f"không chắc: {evidence}"))
        elif not any(norm(quote).strip(" .…,") in material for quote in _QUOTE.findall(evidence)):
            found.append(Finding(q, PERSON, f"ghi ĐẠT nhưng trích dẫn không có trong dữ liệu: {evidence[:120] or 'trống'}"))
    if any(f.outcome == PERSON for f in found):
        return PERSON, found
    return (RETURN if found else APPROVE), found


def records(case: CaseFile) -> str:
    lead = " ".join(str(v) for v in case.lead.values() if isinstance(v, str))
    return "\n".join([
        case.view["content"] or "", case.view["subject"] or "", case.client["profile"], lead,
        *(f"{t['title']}\n{t.get('description') or ''}" for t in case.tasks),
        *(f"{i.get('subject') or ''}\n{i.get('body') or ''}" for i in case.history),
    ])


def explain(verdict: str, found: list[Finding]) -> str:
    """For the ticket: what it comes to, and each rule that was not met. What a
    person settles stands apart on a return, else the bot waits for an answer to it."""
    def line(f: Finding) -> str:
        return f"- {f.rule} ({'người' if f.outcome == PERSON else 'trả lại'}): {f.why[:300]}"

    if verdict != RETURN:
        return "\n".join([SAYS[verdict], *(map(line, found) if found else ["- Đạt mọi rule."])])
    later = [line(f) for f in found if f.outcome == PERSON]
    return "\n".join([
        SAYS[verdict], *(line(f) for f in found if f.outcome == RETURN),
        *(["Người duyệt tự xem các điểm sau ở bản mới. Không cần sửa, không hỏi, không chờ trả lời:", *later] if later else []),
    ])
