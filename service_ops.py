"""The service a client company pays for: its contract, weekly report and fees.

The terms of each client are in one Knowledge base article, "[HỢP ĐỒNG] <name>", one
"Label: value" per line (crm-agent-runtime/templates/HOP_DONG.md). It counts only once
an ADMIN has approved it, which no bot can do. It is kept apart from the profile
"[KHÁCH THUÊ] <name>", because what the client pays us must never reach the bots that
write to the client's customers.

The event bridge calls `events` now and then and `handle` for each event. Everything
here is plain arithmetic on CRM records, without a bot turn; only the weekly search for
new leads starts one. Nothing is sent to a client: reports and fee statements become a
Document and a [HUMAN] task, and a person sends them. Calls are made by people too, from
a list of who may be called, with what to say. The plans have no fee per meeting; where a
contract does have one, a meeting is charged only when a person marked it "Đạt" in the CRM.

    docker exec crm-stack-event-bridge python service_ops.py             every contract
    docker exec crm-stack-event-bridge python service_ops.py check NAME  what is missing before the start
    docker exec crm-stack-event-bridge python service_ops.py report NAME [YYYY-MM-DD]  the week of that day
    docker exec crm-stack-event-bridge python service_ops.py calls NAME  who would be on the next call list
    docker exec crm-stack-event-bridge python service_ops.py fees NAME   the fees of the running period so far
These only print.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import mail_channel
import server

ARTICLE = "[HỢP ĐỒNG]"  # crm_create_kb refuses this title to bots
MIN_MINUTES = 15  # a shorter meeting is not a qualified one, as sell-ai.store says
OBJECTION_DAYS = 2  # "48 giờ làm việc", read as two working days; a contract may say otherwise
ROUND = 20  # the most new leads crm-ai-prospect takes in one turn
MAX_NEW_LEADS = 5 * ROUND  # a week: one round each working day
# Letters to a company that does not answer, the first mail included.
LETTERS = {"Việt Nam": 3, "Malaysia": 2, "Mỹ (California)": 3, "Nhật": 2}
REMIND_BEFORE = timedelta(days=14)
REVIEW_BEFORE = timedelta(days=7)  # the last review, while the client still decides
BOT_LANGUAGES = {"tiếng việt", "vietnamese", "vi", "tiếng anh", "english", "en"}
# The markets the bots can search by themselves: places-api has their companies (of the US
# only California), and the rules for writing to them are in the Knowledge base.
HOME = "Việt Nam"
SEARCHED = {
    HOME: re.compile(r"việt nam|viet ?nam|toàn quốc", re.I),
    "Malaysia": re.compile(r"malaysia", re.I),
    "Mỹ (California)": re.compile(r"(?:mỹ|hoa kỳ|usa?)?[\s(-]*cali\w*\)?|mỹ|hoa kỳ|usa?", re.I),
    "Nhật": re.compile(r"nhật(?: bản)?|japan", re.I),
}
COUNTRY = {HOME: "VN", "Malaysia": "MY", "Mỹ (California)": "US", "Nhật": "JP"}
# Who goes on the daily call list. In Vietnam a sales call without consent is a spam call
# (Decree 91/2020, article 3), so companies that never answered are only called abroad,
# and only when the contract says so.
NO_CALLS, WARM_CALLS, ALL_CALLS = "không", "khách đã phản hồi", "cả khách chưa phản hồi"
CALLS_A_DAY = 10
# Meetings per company written to, by mail alone: average to very good, from published
# benchmarks (GOI_DICH_VU.md). Replace with our own figures once there are some.
MEETING_RATE = (0.003, 0.02)


@dataclass(frozen=True)
class Price:
    setup: int
    monthly: int
    companies: int  # contacted a month


@dataclass(frozen=True)
class Plan:
    """The plans on sell-ai.store since 02/01/2027, without tax. The price follows the
    market where the client wants customers. A contract with other amounts is worth a
    second look and not an error."""

    months: int  # at least
    audiences: int | None
    calls: bool  # a call list is part of it
    abroad: Price  # USD
    vietnam: Price | None  # VND; None: not sold there


PLANS = {
    "Starter": Plan(2, 1, False, Price(333, 789, 100), None),
    "Growth": Plan(3, 2, True, Price(411, 990, 200), Price(9_900_000, 16_986_000, 100)),
    "Partner": Plan(3, None, True, Price(987, 1190, 300), Price(20_690_000, 24_986_000, 200)),
}
MAX_MONTHS = 12


@dataclass
class Contract:
    client: str
    article_id: str
    text: str
    plan: str = ""
    start: date | None = None
    term: str = ""
    currency: str = "VND"
    setup: int = 0
    monthly: int = 0
    meeting: int = 0  # a fee per meeting, in no plan now
    cap: int | None = None  # the most a period's meetings may cost
    audiences: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    markets: str = ""
    new_leads: int = 0
    report_to: str = ""
    report_in: str = "vi"
    calls: str = WARM_CALLS
    days_off: frozenset[date] = frozenset()
    objection_days: int = OBJECTION_DAYS
    problems: list[str] = field(default_factory=list)  # with any of these nothing runs

    def periods(self) -> list[tuple[date, date]]:
        """Billing periods: calendar months from the first day on."""
        days = [add_months(self.start, n) for n in range(int(self.term.split()[0]) + 1)]
        return [(a, b - timedelta(days=1)) for a, b in zip(days, days[1:])]

    @property
    def end(self) -> date:
        return self.periods()[-1][1]

    def runs_on(self, day: date) -> bool:
        return not self.problems and self.start <= day <= self.end


def _market(text: str) -> str:
    return next((name for name, form in SEARCHED.items() if form.fullmatch(text.strip())), "")


def searched(markets: str) -> list[str]:
    """The markets the weekly search runs in; none when a person brings the companies."""
    return list(dict.fromkeys(filter(None, map(_market, re.split("[;,]", markets)))))


def unsearched(markets: str) -> list[str]:
    return [x.strip() for x in re.split("[;,]", markets) if x.strip() and not _market(x)]


def targets(c: Contract) -> dict[str, list[str]]:
    """What to look for in each market. "Malaysia: công ty IT ở Penang" is for that market
    only; an audience without a market in front is for all of them."""
    found: dict[str, list[str]] = {name: [] for name in searched(c.markets)}
    for audience in c.audiences:
        where, _, what = audience.partition(":")
        name = _market(where) if what.strip() else ""
        for market in [name] if name else found:
            found.setdefault(market, []).append(what.strip() if name else audience)
    return found


def add_months(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def add_workdays(day: date, count: int, off: frozenset[date] = frozenset()) -> date:
    while count > 0:
        day += timedelta(days=1)
        if day.weekday() < 5 and day not in off:
            count -= 1
    return day


# --- Reading the contracts -----------------------------------------------------------


def _amount(text: str) -> int:
    """A whole amount such as 1.500.000 or 1,500. Anything that could be read in two
    ways ("1,5 triệu", "9–12 triệu") is refused."""
    number = re.sub(r"\s*(vnđ|vnd|đồng|đ|usd|\$)\s*", "", text.strip(), flags=re.I)
    if not re.fullmatch(r"\d+|\d{1,3}(\.\d{3})+|\d{1,3}(,\d{3})+", number):
        raise ValueError(f"\"{text}\" không phải một số tiền cụ thể, ví dụ 1.500.000")
    return int(re.sub(r"[.,]", "", number))


def _day(text: str) -> date:
    for form in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text.strip(), form).date()
        except ValueError:
            pass
    raise ValueError(f"\"{text}\" không phải một ngày, ví dụ 2027-01-11")


def _several(text: str) -> list[str]:
    return [" ".join(part.split()) for part in text.split(";") if part.strip()]


def read_contract(client: str, article_id: str, text: str) -> Contract:
    c = Contract(client, article_id, text)

    def take(name: str, label: str, parse: Callable[[str], Any], required: bool = True) -> None:
        value = server._client_line(text, label)
        if not value or mail_channel.unfinished(value):
            if required:
                c.problems.append(f"hợp đồng chưa điền \"{label}\"")
            return
        try:
            setattr(c, name, parse(value))
        except ValueError as exc:
            c.problems.append(f"{label}: {exc}")

    def plan(value: str) -> str:
        known = {p.lower(): p for p in PLANS}
        if value.lower() not in known:
            raise ValueError(f"không có gói \"{value}\", chỉ có {', '.join(PLANS)}")
        return known[value.lower()]

    def months(value: str) -> str:
        if not (m := re.fullmatch(r"(\d+) tháng", " ".join(value.lower().split()))) or not 1 <= int(m[1]) <= MAX_MONTHS:
            raise ValueError(f"\"{value}\" không phải số tháng, ví dụ 3 tháng (nhiều nhất {MAX_MONTHS})")
        return m[0]

    def currency(value: str) -> str:
        if value.upper() not in ("VND", "USD"):
            raise ValueError("chỉ nhận VND hoặc USD")
        return value.upper()

    def count(most: int) -> Callable[[str], int]:
        def parse(value: str) -> int:
            if not value.isdigit() or int(value) > most:
                raise ValueError(f"phải là số từ 0 đến {most}")
            return int(value)
        return parse

    def calls(value: str) -> str:
        if value.lower() not in (NO_CALLS, WARM_CALLS, ALL_CALLS):
            raise ValueError(f"chỉ nhận \"{NO_CALLS}\", \"{WARM_CALLS}\" hoặc \"{ALL_CALLS}\"")
        return value.lower()

    def language(value: str) -> str:
        if value.lower() not in ("vi", "en"):
            raise ValueError("chỉ nhận vi hoặc en")
        return value.lower()

    take("plan", "Gói", plan)
    take("start", "Ngày bắt đầu", _day)
    take("term", "Thời hạn", months)
    take("currency", "Tiền tệ", currency)
    take("setup", "Phí triển khai", _amount)
    take("monthly", "Phí duy trì mỗi tháng", _amount)
    take("meeting", "Phí mỗi cuộc hẹn", _amount, required=False)
    take("cap", "Trần phí cuộc hẹn mỗi kỳ", _amount, required=False)
    take("audiences", "Tệp khách hàng", _several)
    take("languages", "Ngôn ngữ", _several)
    take("markets", "Thị trường", str)
    take("new_leads", "Lead mới mỗi tuần", count(MAX_NEW_LEADS))
    take("report_to", "Người nhận báo cáo", str)
    take("report_in", "Ngôn ngữ báo cáo", language, required=False)
    take("calls", "Danh sách gọi", calls, required=False)
    take("days_off", "Ngày nghỉ", lambda v: frozenset(map(_day, _several(v))), required=False)
    take("objection_days", "Số ngày làm việc để từ chối", count(10), required=False)
    where = searched(c.markets)
    if HOME in where and len(where) > 1:
        c.problems.append("Thị trường: Việt Nam không ghi chung với nước khác, vì giá và luật gọi điện khác nhau")
    for market, wanted in targets(c).items():
        if market not in where:
            c.problems.append(f"Tệp khách hàng có nhóm cho {market}, nhưng mục Thị trường không ghi nước này")
        elif not wanted and c.audiences:
            c.problems.append(f"Tệp khách hàng chưa có nhóm nào cho {market}")
    if c.calls == ALL_CALLS and (not where or HOME in where):
        c.problems.append(f"Danh sách gọi \"{ALL_CALLS}\" chỉ dùng cho thị trường ngoài Việt Nam: ở Việt Nam, gọi quảng cáo khi chưa được đồng ý là cuộc gọi rác")
    if c.plan:
        known = PLANS[c.plan]
        if c.term and int(c.term.split()[0]) < known.months:
            c.problems.append(f"gói {c.plan} có thời hạn ít nhất {known.months} tháng, không phải \"{c.term}\"")
        if known.audiences and len(c.audiences) > known.audiences:
            c.problems.append(f"gói {c.plan} có tối đa {known.audiences} tệp khách hàng, hợp đồng ghi {len(c.audiences)}")
        if not known.vietnam and HOME in where:
            c.problems.append(f"gói {c.plan} không bán cho thị trường Việt Nam")
        if not known.calls and not server._client_line(text, "Danh sách gọi"):
            c.calls = NO_CALLS
    return c


def contracts() -> list[Contract]:
    """The approved ones."""
    found: dict[str, Contract] = {}
    for row in server._kb_rows(server._get("/api/cases/solutions/", {"search": ARTICLE, "status": "approved", "limit": 100})):
        title = str(row.get("title") or "").strip()
        if not title.upper().startswith(ARTICLE) or row.get("status") != "approved":
            continue
        name = title[len(ARTICLE):].strip()
        c = read_contract(name, str(row["id"]), row.get("description") or "")
        if row.get("is_published"):
            c.problems.append("bài hợp đồng đang được xuất bản, hãy bỏ xuất bản (Unpublish) vì bài này có phí của khách")
        if other := found.get(server._norm(name)):
            other.problems.append("có hai bài hợp đồng cùng tên khách này, hãy bỏ một bài")
            continue
        found[server._norm(name)] = c
    return list(found.values())


def find(name: str) -> Contract:
    known = contracts()
    for c in known:
        if server._norm(c.client) == server._norm(name):
            return c
    raise SystemExit(f"Không có hợp đồng đã duyệt của \"{name}\". Đang có: {', '.join(c.client for c in known) or 'chưa có hợp đồng nào'}")


def check(c: Contract) -> tuple[list[str], list[str]]:
    """What keeps this client from starting, and what a person should know."""
    problems, notes = list(c.problems), []
    try:
        profile = server._client_profile(c.client)["profile"]
    except ValueError:
        problems.append(f"chưa có đúng một bài \"{server._CLIENT_ARTICLE} {c.client}\" trong Knowledge base")
        profile = None
    if profile is not None:
        for label in ("Tên gửi thư", "Địa chỉ bưu chính"):
            value = server._client_line(profile, label)
            if not value or mail_channel.unfinished(value):
                problems.append(f"hồ sơ khách thuê chưa điền \"{label}\", nên thư đầu tiên không gửi được")
        for part in ("Bán cho ai", "Giá", "Lời mời"):
            if part.lower() not in profile.lower():
                notes.append(f"không thấy mục \"{part}\" trong hồ sơ khách thuê")
    if other := [x for x in c.languages if x.lower() not in BOT_LANGUAGES]:
        notes.append(f"hệ thống chỉ tự viết và trả lời bằng tiếng Việt và tiếng Anh: {', '.join(other)} cần người viết hoặc soát từng thư")
    where = searched(c.markets)
    if other := unsearched(c.markets):
        notes.append(f"hệ thống chỉ tự tìm khách ở {', '.join(SEARCHED)}: thị trường \"{', '.join(other)}\" cần danh sách công ty do người đưa vào")
    if len(where) > 1:
        notes.append(f"các đợt tìm khách đi lần lượt qua {', '.join(where)}; số lead mỗi tuần là tổng của các nước")
        if loose := [a for a in c.audiences if not (a.partition(":")[2].strip() and _market(a.partition(":")[0]))]:
            notes.append(f"nhóm không ghi nước ở đầu được tìm ở mọi nước trong hợp đồng: {'; '.join(loose)}")
    if "Mỹ (California)" in where:
        notes.append("Mỹ: chỉ có danh sách công ty ở bang California; mọi thư đầu cho khách lạnh chờ người duyệt, tối đa 3 thư; người nhận ở California tự kiện được nếu tiêu đề gây hiểu lầm")
    if "Nhật" in where:
        notes.append("Nhật: chỉ được gửi cho công ty tự đăng email trên website và không ghi từ chối thư quảng cáo, nên nhiều công ty sẽ bị bỏ qua; thư viết bằng tiếng Anh, khách trả lời tiếng Nhật thì người trả lời")
    if "Malaysia" in where:
        notes.append("Malaysia: mọi thư đầu cho khách lạnh chờ người duyệt, tối đa 2 thư khi khách không trả lời; luật chống thư rác ở đó chưa rõ ngày hiệu lực, nên hỏi luật sư trước khi gửi nhiều")
    if where and HOME not in where and any(x.lower() not in ("tiếng anh", "english", "en") for x in c.languages):
        notes.append(f"thư sang {', '.join(where)} viết bằng tiếng Anh, hợp đồng ghi ngôn ngữ khác")
    if not c.problems:
        known, home = PLANS[c.plan], HOME in where
        price, unit = (known.vietnam, "VND") if home else (known.abroad, "USD")
        if c.currency != unit:
            notes.append(f"bảng giá cho thị trường này ghi bằng {unit}, hợp đồng dùng {c.currency}: kiểm tra số tiền đã đổi theo tỷ giá ghi trong báo giá")
        else:
            for what, value, listed in (("phí triển khai", c.setup, price.setup), ("phí duy trì", c.monthly, price.monthly)):
                if value != listed:
                    notes.append(f"{what} {money(value, unit)} khác bảng giá gói {c.plan} ({money(listed, unit)})")
        if c.meeting:
            notes.append(f"phí mỗi cuộc hẹn {money(c.meeting, c.currency)}: bảng giá không thu khoản này")
        need = -(-price.companies * 12 // 52)
        if where and c.new_leads < need:
            notes.append(f"gói {c.plan} ghi khoảng {price.companies} công ty mỗi tháng, tức ít nhất {need} lead mỗi tuần; hợp đồng ghi {c.new_leads}")
        if c.plan == "Partner":
            notes.append("gói Partner có CRM và hộp thư riêng do mình cài, phải xong trước ngày bắt đầu; bài này chỉ chạy phần tìm khách trên hệ thống chung")
        letters, room = round(c.new_leads * sum(LETTERS[x] for x in where) / len(where)) if where else c.new_leads * 2, 5 * mail_channel.config().per_day
        if room and letters > room:
            notes.append(f"{c.new_leads} lead mỗi tuần cần tới {letters} thư mỗi tuần, mà hộp thư chỉ gửi {room} thư trong 5 ngày làm việc, chung cho mọi khách (MAIL_MAX_PER_DAY)")
    if c.new_leads and not c.problems:
        leads = c.new_leads * round(((c.end - c.start).days + 1) / 7)
        text = f"{c.new_leads} lead mỗi tuần là khoảng {leads} lead trong cả thời hạn"
        low, high = (leads * rate for rate in MEETING_RATE)
        text += f"; theo mặt bằng thị trường, chỉ gửi thư thì được khoảng {low:.1f}–{high:.1f} cuộc hẹn, đừng hứa với khách nhiều hơn"
        notes.append(text)
    if c.calls == ALL_CALLS:
        notes.append(f"có gọi khách chưa phản hồi ở {c.markets}: chưa tra luật về cuộc gọi quảng cáo ở đó, nên hỏi luật sư trước")
    if not c.new_leads and not c.problems:
        notes.append("\"Lead mới mỗi tuần\" là 0: hệ thống không tự tìm khách mới, người phải nhập lead")
    return problems, notes


# --- Leads and meetings -----------------------------------------------------------------


def prepare(store: Any) -> None:
    store._run("CREATE TABLE IF NOT EXISTS service_lead (lead TEXT PRIMARY KEY)")
    # One row per lead: a client never pays twice for the same company by itself.
    store._run(
        "CREATE TABLE IF NOT EXISTS service_fee (client TEXT NOT NULL, lead TEXT NOT NULL, period TEXT NOT NULL, "
        "company TEXT NOT NULL, met TEXT NOT NULL, minutes INTEGER NOT NULL, PRIMARY KEY (client, lead))")
    store._run("CREATE TABLE IF NOT EXISTS service_call (lead TEXT NOT NULL, why TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY (lead, why))")


def read_leads(store: Any) -> list[dict[str, Any]]:
    """Every lead with a client. The CRM leaves converted leads out of its list, and
    those are the best meetings, so each lead once seen is looked up by its id."""
    rows: dict[str, dict[str, Any]] = {}
    offset = 0
    while True:
        page = server._lead_rows(server._get("/api/leads/", {"limit": 50, "offset": offset}))
        rows.update((r["id"], r) for r in page if server._lead_client(r))
        if not page:
            break
        offset += 50
    known = {r["lead"] for r in store._all("SELECT lead FROM service_lead")}
    for id in rows.keys() - known:
        store._run("INSERT OR IGNORE INTO service_lead VALUES (?)", id)
    for id in known - rows.keys():
        try:
            lead = server._get(f"/api/leads/{id}/")["lead_obj"]
        except RuntimeError as exc:
            if "404" not in str(exc):
                raise  # not knowing is no reason to leave a fee out
            continue
        if server._lead_client(lead):
            rows[id] = lead
    return list(rows.values())


def of_client(leads: list[dict[str, Any]], client: str) -> list[dict[str, Any]]:
    return [x for x in leads if server._norm(server._lead_client(x)) == server._norm(client)
            and "[DEMO]" not in str(x.get("title") or "").upper() and not x.get("is_sample")]


def company(lead: dict[str, Any]) -> str:
    return " ".join(str(lead.get("company_name") or lead.get("title") or lead["id"]).split())


@dataclass
class Meeting:
    lead: str
    company: str
    day: date
    minutes: int | None
    state: str  # upcoming unrecorded no_show rejected short open lapsed unproven qualified
    until: date | None = None  # the client may object up to and including this day
    note: str = ""


def meetings(c: Contract, leads: list[dict[str, Any]], today: date) -> list[Meeting]:
    found = []
    for lead in leads:
        f = lead.get("custom_fields") or {}
        status = f.get("sql_status")
        if status not in server._MEETING or not f.get("sql_meeting_date"):
            continue
        day = date.fromisoformat(str(f["sql_meeting_date"])[:10])
        if not c.start <= day <= c.end:
            continue
        try:
            minutes = int(float(f.get("sql_minutes")))
        except (TypeError, ValueError):
            minutes = None
        m = Meeting(lead["id"], company(lead), day, minutes, status, note=str(f.get("sql_note") or ""))
        long_enough = minutes is not None and minutes >= MIN_MINUTES
        if status == "booked":
            m.state = "upcoming" if day >= today else "unrecorded"
        elif status == "held":
            m.until = add_workdays(day, c.objection_days, c.days_off)
            m.state = "short" if not long_enough else "open" if today <= m.until else "lapsed"
        elif status == "qualified" and not long_enough:
            m.state = "unproven"
        found.append(m)
    return sorted(found, key=lambda m: (m.day, m.company))


def to_settle(found: list[Meeting]) -> list[str]:
    """What only a person can settle, each in one line."""
    say = {
        "unrecorded": "đã qua ngày hẹn mà chưa ghi kết quả",
        "short": f"họp dưới {MIN_MINUTES} phút, chọn Không đạt",
        "lapsed": "khách không từ chối trong hạn, xem lại tiêu chí rồi chọn Đạt hoặc Không đạt",
        "unproven": f"đã chọn Đạt nhưng số phút họp còn trống hoặc dưới {MIN_MINUTES}, chưa tính phí",
    }
    return [f"{m.company} ({m.day:%d/%m}): {say[m.state]}" for m in found if m.state in say]


# --- What the client reads --------------------------------------------------------------


def money(value: int, currency: str = "") -> str:
    return (f"{value:,}" if currency == "USD" else f"{value:,}".replace(",", ".")) + (f" {currency}" if currency else "")


WORDS = {
    "vi": {
        "report": "Báo cáo tuần", "fees": "Đối soát phí", "until": "đến", "results": "Kết quả", "this": "Tuần này", "total": "Từ đầu",
        "new": "Công ty mới trong danh sách", "contacted": "Công ty đã liên hệ", "replied": "Công ty đã phản hồi",
        "met": "Cuộc hẹn đã diễn ra", "qualified": "Trong đó đã chốt đạt chuẩn", "stopped": "Công ty không muốn nhận tin",
        "who": "Công ty phản hồi trong tuần", "meetings": "Cuộc hẹn", "none": "Chưa có.",
        "upcoming": "sắp diễn ra", "unrecorded": "đang xác nhận kết quả", "no_show": "khách không đến{free}",
        "rejected": "không đạt{free}", "short": "không đủ thời lượng{free}",
        "open": "đã họp {minutes} phút, anh/chị phản hồi trước hết ngày {until}", "lapsed": "đã họp {minutes} phút, đang chốt",
        "unproven": "đang xác nhận số phút", "done": "đạt chuẩn", "item": "Khoản", "amount": "Số tiền", "setup": "Phí triển khai (một lần)",
        "monthly": "Phí duy trì kỳ này", "each": "Cuộc hẹn đạt chuẩn: {n} × {fee}", "capped": "Giảm do chạm trần phí cuộc hẹn", "sum": "Tổng, chưa gồm thuế",
        "companies": "Tình trạng từng công ty", "company": "Công ty", "state": "Tình trạng", "s_qualified": "Cuộc hẹn đạt chuẩn", "s_met": "Đã họp, đang chốt",
        "s_booked": "Đã đặt hẹn", "s_closed": "Đã họp hoặc đã hẹn, không đạt", "s_stopped": "Không muốn nhận tin", "s_replied": "Đã phản hồi",
        "s_contacted": "Đã liên hệ, chưa phản hồi", "s_new": "Đang nghiên cứu hoặc chờ liên hệ",
        "list": "Cuộc hẹn được tính phí trong kỳ", "free": "Cuộc hẹn không tính phí",
        "rule": "Cuộc hẹn đạt chuẩn: đúng khách mục tiêu, đúng người có thẩm quyền, có nhu cầu phù hợp và họp từ 15 phút.",
        "no_fee": ", không tính phí", "rule_fee": "Khách không đến thì không tính phí.",
    },
    "en": {
        "report": "Weekly report", "fees": "Fee statement", "until": "to", "results": "Results", "this": "This week", "total": "Since the start",
        "new": "New companies on the list", "contacted": "Companies contacted", "replied": "Companies that replied",
        "met": "Meetings held", "qualified": "Of which confirmed as qualified", "stopped": "Companies that opted out",
        "who": "Companies that replied this week", "meetings": "Meetings", "none": "None yet.",
        "upcoming": "upcoming", "unrecorded": "result being confirmed", "no_show": "no-show{free}",
        "rejected": "not qualified{free}", "short": "too short{free}",
        "open": "held, {minutes} minutes; please respond by the end of {until}", "lapsed": "held, {minutes} minutes; being finalized",
        "unproven": "length being confirmed", "done": "qualified", "item": "Item", "amount": "Amount", "setup": "Setup fee (one-off)",
        "monthly": "Retainer for this period", "each": "Qualified meetings: {n} × {fee}", "capped": "Reduction: meeting fee cap reached", "sum": "Total, excluding tax",
        "companies": "Status of each company", "company": "Company", "state": "Status", "s_qualified": "Qualified meeting", "s_met": "Met, being finalized",
        "s_booked": "Meeting booked", "s_closed": "Met or booked, not qualified", "s_stopped": "Opted out", "s_replied": "Replied",
        "s_contacted": "Contacted, no reply yet", "s_new": "Being researched or waiting for first contact",
        "list": "Meetings charged in this period", "free": "Meetings not charged",
        "rule": "A qualified meeting: the right target company, a person with authority, a matching need, and at least 15 minutes.",
        "no_fee": ", no fee", "rule_fee": "No-shows are free.",
    },
}


def _date(day: date, language: str) -> str:
    return f"{day:%d %b %Y}" if language == "en" else f"{day:%d/%m/%Y}"


def _meeting_line(m: Meeting, c: Contract) -> str:
    w = WORDS[c.report_in]
    said = w["done" if m.state == "qualified" else m.state].format(
        minutes=m.minutes, until=m.until and _date(m.until, c.report_in), free=w["no_fee"] if c.meeting else "")
    return f"- {m.company}, {_date(m.day, c.report_in)}: {said}"


def _rule(c: Contract) -> str:
    w = WORDS[c.report_in]
    return w["rule"] + (f" {w['rule_fee']}" if c.meeting else "")


def _local_day(value: Any) -> date | None:
    return datetime.fromisoformat(str(value)).astimezone(server._TZ).date() if value else None


def title(c: Contract, kind: str, first: date, last: date) -> str:
    w = WORDS[c.report_in]
    return f"{w[kind]} {c.client}, {_date(first, c.report_in)} {w['until']} {_date(last, c.report_in)}"


_STATES = {"qualified": "qualified", "open": "met", "lapsed": "met", "unproven": "met", "upcoming": "booked", "unrecorded": "booked",
           "no_show": "closed", "rejected": "closed", "short": "closed"}
_ORDER = ("qualified", "met", "booked", "replied", "contacted", "new", "closed", "stopped")


def week_report(c: Contract, leads: list[dict[str, Any]], monday: date, today: date) -> str:
    """Names of companies and counts, nothing else: this text goes to the client."""
    w, sunday = WORDS[c.report_in], monday + timedelta(days=6)
    since, last = max(monday, c.start), min(sunday, c.end)
    rows = {k: [0, 0] for k in ("new", "contacted", "replied", "met", "qualified", "stopped")}
    replied, states = [], {}

    def add(name: str, days: list[date]) -> bool:
        """Count a lead once, for each of the two columns."""
        here = any(since <= d <= last for d in days)
        rows[name][0] += here
        rows[name][1] += any(c.start <= d <= last for d in days)
        return here

    for lead in leads:
        days: dict[str, list[date]] = {"inbound": [], "outbound": []}
        for i in server._lead_interactions(lead["id"]):
            days.setdefault(i["direction"], []).append(_local_day(i.get("occurred_at") or i["created_at"]))
        add("new", [max(_local_day(lead["created_at"]), c.start)])
        add("contacted", days["outbound"])
        if add("replied", days["inbound"]):
            replied.append(company(lead))
        if lead.get("marketing_consent") == server._STOPPED and (when := _local_day(lead.get("marketing_consent_at"))):
            add("stopped", [when])
        states[lead["id"]] = ("stopped" if lead.get("marketing_consent") == server._STOPPED else
                              "replied" if any(d <= last for d in days["inbound"]) else
                              "contacted" if any(d <= last for d in days["outbound"]) else "new")
    found = meetings(c, leads, today)
    for m in found:
        if states[m.lead] != "stopped":
            states[m.lead] = _STATES[m.state]
        if m.state in ("open", "lapsed", "short", "unproven", "qualified", "rejected"):
            add("met", [m.day])
        if m.state == "qualified":
            add("qualified", [m.day])
    now = [m for m in found if m.day >= since or m.state in ("open", "lapsed", "unrecorded", "unproven")]
    return "\n".join([
        f"# {title(c, 'report', since, last)}", "",
        f"| {w['results']} | {w['this']} | {w['total']} |", "|---|---|---|",
        *(f"| {w[k]} | {a} | {b} |" for k, (a, b) in rows.items()), "",
        f"## {w['meetings']}", "", *([_meeting_line(m, c) for m in now] or [w["none"]]), "",
        f"## {w['who']}", "", *([f"- {name}" for name in sorted(replied)] or [w["none"]]), "",
        f"## {w['companies']}", "", f"| {w['company']} | {w['state']} |", "|---|---|",
        *(f"| {name} | {w['s_' + state]} |" for _, name, state in sorted(
            (_ORDER.index(states[x["id"]]), company(x), states[x["id"]]) for x in leads if _local_day(x["created_at"]) <= last)), "",
        _rule(c), "",
    ])


def fee_lines(store: Any, c: Contract, leads: list[dict[str, Any]], period: tuple[date, date], today: date, keep: bool) -> list[dict[str, Any]]:
    """The meetings charged in this period: marked "Đạt", held up to its last day, and
    not charged before. So one that is settled late lands in the next statement."""
    if not c.meeting:
        return []
    name, client = period[0].isoformat(), server._norm(c.client)
    rows = store._all("SELECT * FROM service_fee WHERE client=?", client)
    taken = {r["lead"] for r in rows}
    fresh = [
        {"client": client, "lead": m.lead, "period": name, "company": m.company, "met": m.day.isoformat(), "minutes": m.minutes}
        for m in meetings(c, leads, today) if m.state == "qualified" and m.day <= period[1] and m.lead not in taken
    ]
    if keep:
        for r in fresh:
            store._run("INSERT OR IGNORE INTO service_fee VALUES (?,?,?,?,?,?)", *r.values())
    return sorted([r for r in rows if r["period"] == name] + fresh, key=lambda r: (r["met"], r["company"]))


def fee_statement(c: Contract, leads: list[dict[str, Any]], lines: list[dict[str, Any]], period: tuple[date, date], today: date) -> str:
    w, lang = WORDS[c.report_in], c.report_in
    items = [(w["setup"], c.setup)] if period[0] == c.start and c.setup else []
    items.append((w["monthly"], c.monthly))
    meeting_part: list[str] = []
    if c.meeting:
        fees = len(lines) * c.meeting
        items.append((w["each"].format(n=len(lines), fee=money(c.meeting, c.currency)), fees))
        if c.cap is not None and fees > c.cap:
            items.append((w["capped"], c.cap - fees))
        free = [m for m in meetings(c, leads, today) if period[0] <= m.day <= period[1] and m.state in ("no_show", "rejected", "short")]
        meeting_part = [
            f"## {w['list']}", "",
            *([f"- {r['company']}, {_date(date.fromisoformat(r['met']), lang)}, {r['minutes']} {'min' if lang == 'en' else 'phút'}" for r in lines] or [w["none"]]), "",
            *([f"## {w['free']}", "", *(_meeting_line(m, c) for m in free), ""] if free else []),
            _rule(c), "",
        ]
    return "\n".join([
        f"# {title(c, 'fees', *period)}", "",
        f"| {w['item']} | {w['amount']} |", "|---|---:|",
        *(f"| {name} | {money(value, c.currency)} |" for name, value in items),
        f"| **{w['sum']}** | **{money(sum(v for _, v in items), c.currency)}** |", "",
        *meeting_part,
    ])


def taken_back(store: Any, c: Contract, leads: list[dict[str, Any]]) -> list[str]:
    """Charged already, but no longer marked "Đạt"."""
    now = {x["id"]: (x.get("custom_fields") or {}).get("sql_status") for x in leads}
    return [f"{r['company']} đã tính phí ở kỳ bắt đầu {r['period']} nhưng nay không còn là Đạt: cần điều chỉnh"
            for r in store._all("SELECT * FROM service_fee WHERE client=?", server._norm(c.client)) if now.get(r["lead"]) != "qualified"]


# --- Calls ----------------------------------------------------------------------------------


SCRIPT = {
    "vi": ("Chào anh/chị, em là [tên], gọi từ {client}, địa chỉ {address}. Em xin gặp người phụ trách mảng này ạ.",
           "Anh/chị có hai phút không ạ?", "Mời theo mục LỜI MỜI của hồ sơ, đúng nhóm của khách này, rồi hỏi giờ tiện.",
           "Nếu anh/chị không muốn nhận cuộc gọi nữa, em ghi lại và không gọi thêm."),
    "en": ("Hello, this is [your name] calling from {client}, based in {address}. May I speak with the person in charge?",
           "Do you have two minutes?", "Would you be open to a short online call to see whether this fits? What time suits you?",
           "If you would rather not be called again, I will note it and we will not call."),
}


def _part(profile: str, heading: str) -> str:
    """The first line under a heading in capitals, such as "BÁN GÌ". Not for "LỜI MỜI":
    its first line may be meant for another group of customers."""
    m = re.search(rf"^{re.escape(heading)}[ \t]*\n+(.+)$", profile, re.M)
    return m[1].strip() if m else ""


def _questions(research: str) -> list[str]:
    """The numbered discovery questions of a [RESEARCH] task."""
    lines, found = research.splitlines(), []
    start = next((n for n, x in enumerate(lines) if re.search(r"discovery|câu hỏi", x, re.I)), len(lines))
    for line in lines[start + 1:]:
        if not (m := re.match(r"\s*\d+[.)]\s+(.+)", line)):
            if line.strip():
                break
            continue
        found.append(m[1].strip())
    return found[:3]


def to_call(store: Any, c: Contract, leads: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, str]]:
    """(lead, "warm" or "cold", research), each company once per reason. Warm: wrote to us
    or agreed to be contacted. Who opted out or has a meeting already is never here."""
    if c.calls == NO_CALLS:
        return []
    done = {(r["lead"], r["why"]) for r in store._all("SELECT * FROM service_call")}
    found = []
    for lead in leads:
        if not lead.get("phone") or lead.get("marketing_consent") == server._STOPPED or (lead.get("custom_fields") or {}).get("sql_status"):
            continue
        if lead.get("is_active") is False or str(lead.get("status") or "").lower() in ("converted", "recycled", "closed", "dead"):
            continue
        talks = server._lead_interactions(lead["id"])
        if any(mail_channel.opted_out(i.get("body") or "") for i in talks if i["direction"] == "inbound"):
            continue
        warm = bool(lead.get("last_enquiry_at") or lead.get("marketing_consent") == "given" or any(i["direction"] == "inbound" for i in talks))
        abroad = lead.get("country") in {COUNTRY[x] for x in searched(c.markets)} - {"VN"}
        why = "warm" if warm else "cold"
        if (lead["id"], why) in done or not (warm or c.calls == ALL_CALLS and abroad):
            continue
        rows = server._get("/api/tasks/", {"lead": lead["id"], "search": "[RESEARCH]", "limit": 5, "slim": True})["tasks"]
        task = next((t for t in rows if t["title"].strip().upper().startswith("[RESEARCH]")), None)
        if not task and not warm:
            continue  # nobody should call without knowing whom
        text = ""
        if task:
            full = server._get(f"/api/tasks/{task['id']}/")
            text = (full.get("task_obj") or full).get("description") or ""
        found.append((lead, why, text))
    return sorted(found, key=lambda x: x[1] == "cold")[:CALLS_A_DAY]  # who answered comes first


def call_sheet(c: Contract, found: list[tuple[dict[str, Any], str, str]]) -> str:
    """What the caller needs. Every word about the product comes from the client's profile."""
    profile = server._client_profile(c.client)["profile"]
    abroad = bool(where := searched(c.markets)) and HOME not in where
    hello, ask, invite, out = SCRIPT["en" if abroad else "vi"]
    about = (server._client_line(profile, "English") or _part(profile, "TIẾNG ANH")) if abroad else _part(profile, "BÁN GÌ")
    who = {"client": server._client_line(profile, "Tên gửi thư") or c.client, "address": server._client_line(profile, "Địa chỉ bưu chính")}
    if abroad:
        who["address"] = who["address"].split(",")[-1].strip()  # the city
    rules = (["Gọi trong giờ làm việc ở nước đó, mỗi số một cuộc trong ngày.", "Chưa tra luật về cuộc gọi quảng cáo ở nước này."] if abroad else
             ["Chỉ gọi từ 08 đến 17 giờ, mỗi số tối đa một cuộc trong 24 giờ.", "Tra số trong danh sách DoNotCall trước khi gọi để quảng cáo."])
    lines = [
        "Người gọi, hệ thống không tự gọi.", "", "TRƯỚC KHI GỌI", *(f"- {x}" for x in rules),
        "- Không nêu giá, không hứa kết quả. Câu hỏi về hợp đồng, kỹ thuật, tỷ lệ: ghi lại, hẹn trả lời sau.", "",
        "KỊCH BẢN", f"1. {hello.format(**who)}", f"2. {ask}",
        f"3. {about or '[giới thiệu một câu theo hồ sơ khách thuê]'}", "4. Hỏi một câu ở phần của công ty đó bên dưới.",
        f"5. {invite}", f"6. {out}", "",
        "SAU KHI GỌI, ghi trên lead",
        "- Ghi một tương tác (Phone call): gặp ai, họ nói gì.",
        "- Nhận họp: Kết quả lịch hẹn = Đã đặt hẹn, điền Ngày họp.", "- Không muốn nhận tin: Marketing consent = Withdrawn.", "",
    ]
    for lead, why, research in found:
        lines += [
            f"## {company(lead)}", f"Điện thoại: {lead['phone']}", f"Website: {lead.get('website') or '-'}",
            "Lý do gọi: " + ("đã phản hồi hoặc đã đồng ý liên hệ. Đọc thư gần nhất trên lead rồi chốt giờ họp." if why == "warm" else "chưa phản hồi, khách lạnh."),
            *(f"- {q}" for q in _questions(research)), "",
        ]
    return "\n".join(lines)


# --- Events -------------------------------------------------------------------------------


def orders(leads: Iterator[dict[str, Any]]) -> Iterator[tuple[str, str, None, dict[str, Any]]]:
    """Somebody sent the form on our site. Only the CRM's own intake dates an enquiry, so
    each time a person writes again is a new fact."""
    for lead in leads:
        if lead.get("last_enquiry_at") and "[DEMO]" not in str(lead.get("title") or "").upper() and not lead.get("is_sample"):
            yield f"service:order:{lead['id']}:{lead['last_enquiry_at']}", "service", None, {"step": "order", "lead_id": lead["id"]}


def take_order(data: dict[str, Any], tell: Callable[[str, str, str], None], today: date) -> str:
    """The site says that we call back, so a person gets the number at once. The bots
    research the company meanwhile."""
    lead = server._get(f"/api/leads/{data['lead_id']}/")["lead_obj"]
    said = [i for i in server._lead_interactions(lead["id"]) if i["direction"] == "inbound"]
    words = (said and max(said, key=lambda i: i["created_at"]).get("body")) or lead.get("description") or "-"
    name = " ".join(f"{lead.get('first_name') or ''} {lead.get('last_name') or ''}".split())
    text = (f"Gọi lại trong ngày làm việc.\n\nCông ty: {company(lead)}\nNgười liên hệ: {name or '-'}\nĐiện thoại: {lead.get('phone') or '-'}\n"
            f"Email: {lead.get('email') or '-'}\nWebsite: {lead.get('website') or '-'}\n\nKhách viết:\n{words[:1500]}")
    title = f"[HUMAN] Gọi lại khách đăng ký — {company(lead)[:120]} ({today:%d/%m})"
    if not server._find_created_task(title):
        server.crm_create_task(title, text, priority="High", due_date=today.isoformat(), lead=lead["id"])
    tell(f"order:{lead['id']}:{lead.get('last_enquiry_at')}", f"Khách đăng ký từ website: {company(lead)}", text)
    return "a person was told"


def _key(c: Contract) -> str:
    return hashlib.sha256(server._norm(c.client).encode()).hexdigest()[:12]


def events(store: Any, now: datetime) -> Iterator[tuple[str, str, str | None, dict[str, Any]]]:
    """(key, action, bot, data) for the bridge. A key names the week or the period, so a
    day on which the machine was off only makes it later."""
    today, monday = now.date(), now.date() - timedelta(days=now.weekday())
    known = contracts()
    if known:
        read_leads(store)  # remember them before they are converted
    for c in known:
        problems, notes = check(c)
        seen = hashlib.sha256(json.dumps([c.text, problems], ensure_ascii=False).encode()).hexdigest()[:12]
        data = {"client": c.client, "step": "ready", "problems": problems, "notes": notes}
        yield f"service:{_key(c)}:ready:{seen}", "service", None, data
        if c.problems:
            continue
        last = monday - timedelta(days=7)
        if last + timedelta(days=6) >= c.start and last <= c.end:
            yield f"service:{_key(c)}:week:{last}", "service", None, {"client": c.client, "step": "week", "monday": last.isoformat()}
        for first, end in c.periods():
            # Not before the client's time to object to the last day's meeting is over.
            due = add_workdays(end, c.objection_days, c.days_off)
            if due < today <= due + timedelta(days=31):
                yield f"service:{_key(c)}:fees:{first}", "service", None, {"client": c.client, "step": "fees", "period": first.isoformat()}
        if c.end - REMIND_BEFORE <= today <= c.end:
            yield f"service:{_key(c)}:end:{c.end}", "service", None, {"client": c.client, "step": "end"}
        for when, first, ask in (
            ("giữa kỳ", c.start + (c.end - c.start) // 2, "nên đổi gì trong nửa còn lại."),
            ("cuối kỳ", c.end - REVIEW_BEFORE, "nên gia hạn, đổi gói hay dừng, vì sao."),
        ):
            if first <= today < first + timedelta(days=7) and now.weekday() < 5:
                yield f"service:{_key(c)}:review:{first}", "review", "Strategy Manager", {
                    "client": c.client, "when": when, "plan": c.plan, "start": f"{c.start:%d/%m/%Y}", "end": f"{c.end:%d/%m/%Y}", "ask": ask}
        if c.runs_on(today) and not problems and c.calls != NO_CALLS and now.weekday() < 5 and today not in c.days_off:
            yield f"service:{_key(c)}:calls:{today}", "service", None, {"client": c.client, "step": "calls"}
        if c.runs_on(today) and not problems and c.new_leads and now.weekday() < 5 and (wanted := list(targets(c).items())):
            # A round a day from Monday on, so the research and the letters spread over the week.
            rounds, week = -(-c.new_leads // ROUND), (monday - c.start).days // 7
            for n in range(min(rounds, now.weekday() + 1)):
                turn = week * rounds + n  # since the start: the markets in turn, then the audiences of each
                market, audiences = wanted[turn % len(wanted)]
                yield f"campaign:{_key(c)}:{monday}" + (f":{n + 1}" if n else ""), "campaign", "Prospector", {
                    "client": c.client, "count": min(ROUND, c.new_leads - n * ROUND), "audience": audiences[turn // len(wanted) % len(audiences)],
                    "country": market, "round": f"{n + 1}/{rounds}"}


def _person(name: str, text: str, due: date) -> None:
    """One [HUMAN] task, also when this step is tried again."""
    if not server._find_created_task(name):
        server.crm_create_task(name, text, due_date=due.isoformat())


def _no_amounts(text: str) -> str:
    """Bots can read a task, and what a client pays us is none of their business."""
    return "\n".join(
        "- Một điểm về phí: xem trong email hoặc bài hợp đồng" if re.search(r"phí", line, re.I) and re.search(r"\d", line) else line
        for line in text.splitlines())


def _bullets(lines: list[str]) -> str:
    return "\n".join(f"- {x}" for x in lines)


def handle(store: Any, data: dict[str, Any], tell: Callable[[str, str, str], None], today: date | None = None) -> str:
    """Do one event. tell(key, subject, text) mails the people who run this."""
    today = today or datetime.now(server._TZ).date()
    if data["step"] == "order":
        return take_order(data, tell, today)
    c = next((x for x in contracts() if server._norm(x.client) == server._norm(data["client"])), None)
    if not c:
        return "the contract is gone"
    step = data["step"]
    if step == "ready":
        problems, notes = check(c)
        head = (f"{c.client} CHƯA chạy được, còn thiếu:\n{_bullets(problems)}" if problems else
                f"{c.client} đủ điều kiện chạy gói {c.plan}, từ {c.start:%d/%m/%Y} đến hết {c.end:%d/%m/%Y}.")
        text = head + (f"\n\nCần biết:\n{_bullets(notes)}" if notes else "")
        if problems:
            _person(f"[HUMAN] Bổ sung để chạy — {c.client} ({today:%d/%m})", _no_amounts(text), today)
        tell(f"service:{_key(c)}:ready:{hashlib.sha256(text.encode()).hexdigest()[:12]}", f"Hợp đồng {c.client}: {'còn thiếu' if problems else 'đủ điều kiện'}", text)
        return f"{len(problems)} problems, {len(notes)} notes"
    if c.problems:
        raise RuntimeError(f"contract of {c.client}: {'; '.join(c.problems)}")
    if step == "end":
        text = (f"Gói {c.plan} của {c.client} hết hạn {c.end:%d/%m/%Y}. Hỏi khách gia hạn, đổi gói hay dừng. "
                "Gia hạn hoặc đổi gói: ký phụ lục rồi sửa bài hợp đồng. Dừng: để nguyên, hệ thống tự ngừng tìm khách mới sau ngày đó.")
        _person(f"[HUMAN] Sắp hết hạn {c.end:%d/%m/%Y} — {c.client}", text, today)
        tell(f"service:{_key(c)}:end:{c.end}", f"{c.client} sắp hết hạn", text)
        return f"ends {c.end}"
    leads = of_client(read_leads(store), c.client)
    if step == "calls":
        name = f"[HUMAN] Gọi khách — {c.client} ({today:%d/%m/%Y})"
        if not (found := to_call(store, c, leads)):
            return "nobody to call"
        _person(name, call_sheet(c, found), today)
        for lead, why, _ in found:
            store._run("INSERT OR IGNORE INTO service_call VALUES (?,?,?)", lead["id"], why, today.isoformat())
        tell(f"service:{_key(c)}:calls:{today}", f"{len(found)} khách cần gọi hôm nay: {c.client}",
             f"Kịch bản và số điện thoại ở task \"{name}\" trong CRM.\n\n" + _bullets([company(x) for x, *_ in found]))
        return f"{len(found)} to call"
    asks = to_settle(meetings(c, leads, today)) + taken_back(store, c, leads)
    if step == "week":
        monday = date.fromisoformat(data["monday"])
        name, text = title(c, "report", max(monday, c.start), min(monday + timedelta(days=6), c.end)), week_report(c, leads, monday, today)
        verb = "Gửi báo cáo tuần"
    else:
        period = next(p for p in c.periods() if p[0].isoformat() == data["period"])
        lines = fee_lines(store, c, leads, period, today, keep=True)
        name, text = title(c, "fees", *period), fee_statement(c, leads, lines, period, today)
        verb = "Kiểm tra và gửi đối soát phí"
    made = server.crm_create_document(name, text, shared_to="Duc Tran")
    inside = (f"Người nhận: {c.report_to}\nTài liệu trong CRM (Documents): {name}\n"
              + (f"\nXem trước khi gửi, KHÔNG gửi phần này cho khách:\n{_bullets(asks)}\n" if asks else ""))
    _person(f"[HUMAN] {verb} — {name}", inside, today)
    # A notice is cut at 3000 characters, and half a report must not be passed on.
    shown = f"{inside}\n--- NỘI DUNG GỬI KHÁCH ---\n{text}"
    tell(f"service:{_key(c)}:{step}:{data.get('monday') or data.get('period')}", f"{verb}: {c.client}", shown if len(shown) < 3000 else inside[:2900])
    return f"document {made.get('id')}{' (was there)' if made.get('duplicate') else ''}, {len(asks)} things to settle"


# --- By hand ---------------------------------------------------------------------------------


def main(args: list[str]) -> int:
    import event_bridge

    store, today = event_bridge.Store(event_bridge.DB), datetime.now(server._TZ).date()
    prepare(store)
    if not args:
        for c in contracts():
            problems, _ = check(c)
            when = f"{c.start:%d/%m/%Y}–{c.end:%d/%m/%Y}" if not c.problems else "-"
            print(f"{c.client}: {c.plan or '?'}, {when}, {'còn thiếu ' + str(len(problems)) + ' mục' if problems else 'đủ điều kiện'}")
        return 0
    if args[0] not in ("check", "report", "calls", "fees") or len(args) < 2:
        print(__doc__)
        return 2
    c = find(args[1])
    if args[0] == "check" or c.problems:
        problems, notes = check(c)
        print(f"Còn thiếu:\n{_bullets(problems)}" if problems else "Đủ điều kiện.")
        print(f"Cần biết:\n{_bullets(notes)}" if notes else "")
        return 1 if problems else 0
    leads = of_client(read_leads(store), c.client)
    if args[0] == "calls":
        found = to_call(store, c, leads)
        print(call_sheet(c, found) if found else "Chưa có ai để gọi.")
        return 0
    if args[0] == "report":
        day = date.fromisoformat(args[2]) if len(args) > 2 else today
        print(week_report(c, leads, day - timedelta(days=day.weekday()), today))
    else:
        period = next((p for p in c.periods() if p[0] <= today <= p[1]), c.periods()[0 if today < c.start else -1])
        print(fee_statement(c, leads, fee_lines(store, c, leads, period, today, keep=False), period, today))
    for line in to_settle(meetings(c, leads, today)) + taken_back(store, c, leads):
        print(f"[NỘI BỘ] {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
