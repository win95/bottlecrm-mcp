"""Run: .venv/bin/python -m unittest test_service_ops   (no CRM or bot needed)"""

import tempfile
import unittest
from datetime import date, datetime
from unittest import mock

import event_bridge as eb
import service_ops as so

TERMS = """
Gói: Growth
Ngày bắt đầu: 2027-01-11
Thời hạn: 3 tháng
Tiền tệ: VND
Phí triển khai: 9.900.000
Phí duy trì mỗi tháng: 16.986.000
Tệp khách hàng: Công ty logistics ở TP.HCM
Ngôn ngữ: Tiếng Việt
Thị trường: Việt Nam
Lead mới mỗi tuần: 10
Người nhận báo cáo: Chị Lan, lan@a.vn
"""
PER_MEETING = {"Phí mỗi cuộc hẹn": "1.500.000"}  # in no plan now, still possible in a contract
ABROAD = {"Thị trường": "Malaysia", "Ngôn ngữ": "Tiếng Anh", "Tiền tệ": "USD", "Phí triển khai": "411", "Phí duy trì mỗi tháng": "990", "Lead mới mỗi tuần": "50"}
PROFILE = "Bán cho ai: logistics\nGiá: liên hệ\nLời mời: gọi 15 phút\nTên gửi thư: Lan, Công ty A\nĐịa chỉ bưu chính: 1 Lê Lợi, TP.HCM"


def terms(**changes):
    """TERMS with some lines changed; None takes a line out."""
    lines = []
    for line in TERMS.strip().splitlines():
        label = line.partition(":")[0]
        value = changes.pop(label, line.partition(": ")[2])
        if value is not None:
            lines.append(f"{label}: {value}")
    return "\n".join([*lines, *(f"{k}: {v}" for k, v in changes.items())])


def contract(**changes):
    return so.read_contract("Công ty A", "k1", terms(**changes))


def lead(id, status=None, day=None, minutes=None, client="Công ty A", **more):
    return {
        "id": id, "title": id, "company_name": f"Cty {id}", "created_at": "2027-01-12T03:00:00Z", "marketing_consent": "",
        "custom_fields": {"khach_thue": client, "sql_status": status, "sql_meeting_date": day, "sql_minutes": minutes}, **more,
    }


class Terms(unittest.TestCase):
    def test_good_contract(self):
        c = contract()
        self.assertEqual(c.problems, [])
        self.assertEqual((c.plan, c.setup, c.monthly, c.meeting), ("Growth", 9_900_000, 16_986_000, 0))
        self.assertEqual(c.periods(), [(date(2027, 1, 11), date(2027, 2, 10)), (date(2027, 2, 11), date(2027, 3, 10)), (date(2027, 3, 11), date(2027, 4, 10))])
        self.assertEqual(len(contract(**{"Thời hạn": "12 tháng"}).periods()), 12)

    def test_plans_add_up_to_the_price_list(self):
        for name, usd, vnd in (("Starter", 1911, None), ("Growth", 3381, 60_858_000), ("Partner", 4557, 95_648_000)):
            p = so.PLANS[name]
            self.assertEqual([x and x.setup + p.months * x.monthly for x in (p.abroad, p.vietnam)], [usd, vnd])

    def test_starter(self):
        starter = {**ABROAD, "Gói": "starter", "Thời hạn": "2 tháng", "Phí triển khai": "333", "Phí duy trì mỗi tháng": "789", "Lead mới mỗi tuần": "25"}
        c = contract(**starter)
        self.assertEqual((c.plan, c.problems, c.calls), ("Starter", [], so.NO_CALLS))  # the plan has no call list
        self.assertEqual(contract(**starter, **{"Danh sách gọi": "khách đã phản hồi"}).calls, so.WARM_CALLS)
        for changes in ({"Thị trường": "Việt Nam"}, {"Thời hạn": "1 tháng"}, {"Tệp khách hàng": "Logistics; Kho bãi"}):
            self.assertEqual(len(contract(**{**starter, **changes}).problems), 1, changes)

    def test_months(self):
        c = contract(**{"Ngày bắt đầu": "31/01/2027", "Thời hạn": "3 tháng"})
        self.assertEqual(c.problems, [])
        self.assertEqual([p[0] for p in c.periods()], [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)])
        self.assertEqual(c.end, date(2027, 4, 29))
        for (_, a), (b, _) in zip(c.periods(), c.periods()[1:]):
            self.assertEqual((b - a).days, 1)

    def test_unclear_terms_stop_everything(self):
        for changes in (
            {"Phí mỗi cuộc hẹn": "1,2–1,8 triệu"}, {"Phí mỗi cuộc hẹn": "1,5 triệu"}, {"Phí duy trì mỗi tháng": None},
            {"Phí triển khai": "[số tiền]"}, {"Gói": "Pilot"}, {"Thời hạn": "2 tháng"}, {"Thời hạn": "60 ngày"}, {"Thời hạn": "13 tháng"}, {"Ngày bắt đầu": "tuần sau"},
            {"Tệp khách hàng": "Logistics; Kho bãi; Cảng"}, {"Lead mới mỗi tuần": "101"}, {"Tiền tệ": "EUR"},
        ):
            self.assertEqual(len(contract(**changes).problems), 1, changes)

    def test_amounts(self):
        for text, value in (("1.500.000", 1_500_000), ("1,500 USD", 1500), ("150", 150), ("6.000.000 VNĐ", 6_000_000)):
            self.assertEqual(so._amount(text), value)
        for text in ("1.5", "1,5 triệu", "9-12", "1.500.00", ""):
            self.assertRaises(ValueError, so._amount, text)

    def test_workdays_skip_weekends_and_days_off(self):
        self.assertEqual(so.add_workdays(date(2027, 1, 15), 2), date(2027, 1, 19))  # Friday -> Tuesday
        self.assertEqual(so.add_workdays(date(2027, 1, 15), 2, frozenset({date(2027, 1, 18)})), date(2027, 1, 20))


class Service(unittest.TestCase):
    def setUp(self):
        dir = tempfile.TemporaryDirectory()
        self.addCleanup(dir.cleanup)
        self.store = eb.Store(f"{dir.name}/e.db")
        so.prepare(self.store)
        self.articles = [{"id": "k1", "title": "[HỢP ĐỒNG] Công ty A", "status": "approved", "is_published": False, "description": TERMS}]
        self.profiles = [{"id": "k2", "title": "[KHÁCH THUÊ] Công ty A", "description": PROFILE}]
        self.leads, self.converted, self.talks = [], [], {}
        self.docs, self.tasks, self.mails, self.research = [], [], [], {}
        for target, value in (
            ("_get", self.get),
            ("crm_create_document", lambda title, content, shared_to: self.docs.append((title, content)) or {"id": "d1"}),
            ("crm_create_task", lambda title, text, **_more: self.tasks.append((title, text))),
            ("_find_created_task", lambda title: next((t for t in self.tasks if t[0] == title), None)),
        ):
            p = mock.patch.object(so.server, target, value)
            p.start()
            self.addCleanup(p.stop)

    def get(self, path, params=None):
        params = params or {}
        if path == "/api/cases/solutions/":
            return {"results": self.articles if params["search"] == so.ARTICLE else self.profiles}
        if path == "/api/leads/":
            at = params["offset"]
            return {"open_leads": {"open_leads": self.leads[at:at + 50]}, "close_leads": {"close_leads": []}}
        if path == "/api/tasks/":
            return {"tasks": [{"id": "r-" + params["lead"], "title": "[RESEARCH] x"}] if params["lead"] in self.research else []}
        if path.startswith("/api/tasks/r-"):
            return {"task_obj": {"description": self.research[path.split("r-")[1].strip("/")]}}
        if path == "/api/interactions/":
            return {"interactions": self.talks.get(params["lead"], [])}
        for x in self.leads + self.converted:
            if path == f"/api/leads/{x['id']}/":
                return {"lead_obj": x}
        raise RuntimeError("404 not found")

    def events(self, *when):
        return {k.split(":", 2)[-1] if a == "service" else a: (a, b, d)
                for k, a, b, d in so.events(self.store, datetime(*when, tzinfo=so.server._TZ))}

    def do(self, today, **data):
        return so.handle(self.store, {"client": "Công ty A", **data}, lambda *m: self.mails.append(m), today)

    def fees(self, period, today):
        self.docs.clear()
        self.do(today, step="fees", period=period)
        return self.docs[0][1]

    def test_only_an_approved_unpublished_contract_counts(self):
        self.articles[0]["status"] = "reviewed"
        self.assertEqual(so.contracts(), [])
        self.articles[0].update(status="approved", is_published=True)
        self.assertEqual(len(so.contracts()[0].problems), 1)
        self.articles[0]["is_published"] = False
        self.articles.append(dict(self.articles[0], title="[hợp đồng] công ty a"))
        self.assertEqual(len(so.contracts()[0].problems), 1)
        self.assertEqual(so.ARTICLE, so.server._CONTRACT_ARTICLE)
        self.assertRaises(ValueError, so.server.crm_create_kb, "[HỢP ĐỒNG] Công ty A", "x")

    def test_check_names_what_is_missing(self):
        self.assertEqual(so.check(contract())[0], [])
        self.assertTrue(any("0.4–2.6 cuộc hẹn" in n for n in so.check(contract())[1]), so.check(contract())[1])
        self.profiles[0]["description"] = PROFILE.replace("1 Lê Lợi, TP.HCM", "[địa chỉ]")
        self.assertIn("Địa chỉ bưu chính", so.check(contract())[0][0])
        self.profiles.clear()
        self.assertEqual(len(so.check(contract())[0]), 1)
        notes = so.check(contract(**{"Ngôn ngữ": "Tiếng Nhật", "Thị trường": "Singapore"}))[1]
        self.assertEqual([any(w in n for n in notes) for w in ("Tiếng Nhật", "Singapore", "ghi bằng USD")], [True] * 3)

    def test_check_compares_with_the_price_list(self):
        notes = lambda **t: " / ".join(so.check(contract(**t))[1])
        for text in ("bảng giá", "MAIL_MAX_PER_DAY"):
            self.assertNotIn(text, notes(**{"Lead mới mỗi tuần": "24"}))
        self.assertNotIn("bảng giá", notes(**ABROAD))
        self.assertIn("khác bảng giá gói Growth (16.986.000 VND)", notes(**{"Phí duy trì mỗi tháng": "15.000.000"}))
        self.assertIn("khác bảng giá gói Growth (411 USD)", notes(**{**ABROAD, "Phí triển khai": "0"}))
        self.assertIn("không thu khoản này", notes(**PER_MEETING))
        self.assertIn("ít nhất 24 lead mỗi tuần; hợp đồng ghi 10", notes())
        self.assertIn("phải xong trước ngày bắt đầu", notes(**{"Gói": "Partner"}))
        with mock.patch.object(so.mail_channel, "config", lambda: mock.Mock(per_day=20)):
            self.assertNotIn("MAIL_MAX_PER_DAY", notes(**ABROAD))  # 2 letters to a silent company in Malaysia
            self.assertIn("75 lead mỗi tuần cần tới 150 thư mỗi tuần, mà hộp thư chỉ gửi 100 thư", notes(**{**ABROAD, "Lead mới mỗi tuần": "75"}))
            self.assertIn("cần tới 150 thư", notes(**{"Lead mới mỗi tuần": "50"}))  # 3 in Vietnam

    def test_no_fee_reaches_a_task(self):
        self.articles[0]["description"] = self.articles[0]["description"].replace("Lead mới mỗi tuần: 10", "Lead mới mỗi tuần: 999")
        with mock.patch.object(so, "check", lambda c: (["Lead mới mỗi tuần: phải là số từ 0 đến 20", "phí duy trì 7.000.000 quá thấp"], ["PHÍ 9 triệu"])):
            self.do(date(2027, 1, 11), step="ready")
        task, mail = self.tasks[0][1], self.mails[0][2]
        self.assertIn("từ 0 đến 20", task)
        self.assertEqual([x in task for x in ("7.000.000", "9 triệu")], [False, False])
        self.assertEqual([x in mail for x in ("7.000.000", "9 triệu")], [True, True])

    def test_two_reviews_in_a_contract(self):
        c = so.contracts()[0]
        found = {}
        for n in range((c.end - c.start).days + 20):
            day = c.start + so.timedelta(days=n)
            for k, a, b, d in so.events(self.store, datetime(day.year, day.month, day.day, 9, tzinfo=so.server._TZ)):
                if a == "review":
                    found.setdefault(k, (day, b, d["when"]))
        (mid, *first), (last, *second) = found.values()
        self.assertEqual((first, second), (["Strategy Manager", "giữa kỳ"], ["Strategy Manager", "cuối kỳ"]))
        self.assertLessEqual(abs((mid - c.start).days * 2 - (c.end - c.start).days), 5)
        self.assertTrue(4 <= (c.end - last).days <= 7 and mid.weekday() < 5 and last.weekday() < 5)

    def test_events_follow_the_calendar(self):
        self.assertEqual(set(self.events(2027, 1, 8, 9)) - {"campaign"}, {k for k in self.events(2027, 1, 8, 9) if k.startswith("ready")})
        self.assertNotIn("campaign", self.events(2027, 1, 8, 9))  # not started yet
        first = self.events(2027, 1, 11, 9)
        self.assertEqual(first["campaign"][1:], ("Prospector", {"client": "Công ty A", "count": 10, "audience": "Công ty logistics ở TP.HCM", "country": "Việt Nam", "round": "1/1"}))
        self.assertFalse([k for k in first if k.startswith("week")])
        self.assertIn("week:2027-01-11", self.events(2027, 1, 20, 9))  # Monday was missed
        self.assertNotIn("fees:2027-01-11", self.events(2027, 2, 12, 9))  # the client may still object
        self.assertIn("fees:2027-01-11", self.events(2027, 2, 13, 9))
        self.assertIn("end:2027-04-10", self.events(2027, 3, 30, 9))
        after = self.events(2027, 4, 14, 9)
        self.assertNotIn("campaign", after)
        self.assertIn("fees:2027-03-11", after)
        self.assertIn("week:2027-04-05", after)

    def test_a_large_week_is_split_in_rounds(self):
        self.articles[0]["description"] = terms(**{**ABROAD, "Tệp khách hàng": "A; B"})
        rounds = lambda *day: {k.split(":", 2)[2]: (d["count"], d["audience"], d["round"]) for k, a, _, d in
                               so.events(self.store, datetime(*day, 9, tzinfo=so.server._TZ)) if a == "campaign"}
        monday = {"2027-01-11": (20, "A", "1/3")}
        self.assertEqual(rounds(2027, 1, 11), monday)
        week = {**monday, "2027-01-11:2": (20, "B", "2/3"), "2027-01-11:3": (10, "A", "3/3")}
        for day in (13, 15):  # also when the machine was off in between
            self.assertEqual(rounds(2027, 1, day), week)
        self.assertEqual(rounds(2027, 1, 18), {"2027-01-18": (20, "B", "1/3")})

    def test_several_markets_take_turns(self):
        self.articles[0]["description"] = terms(**{
            **ABROAD, "Gói": "Partner", "Lead mới mỗi tuần": "75", "Thị trường": "Malaysia, Japan, US Califolia",
            "Tệp khách hàng": "Malaysia: IT ở Penang; Malaysia: Agency ở Selangor; Mỹ: Phần mềm ở Los Angeles County; Nhật: Phần mềm ở Tokyo"})
        c = so.contracts()[0]
        self.assertEqual((c.problems, so.searched(c.markets)), ([], ["Malaysia", "Nhật", "Mỹ (California)"]))
        friday = lambda day: [(d["country"], d["audience"]) for _, a, _, d in so.events(self.store, datetime(2027, 1, day, 9, tzinfo=so.server._TZ)) if a == "campaign"]
        my, my2, jp, us = ("Malaysia", "IT ở Penang"), ("Malaysia", "Agency ở Selangor"), ("Nhật", "Phần mềm ở Tokyo"), ("Mỹ (California)", "Phần mềm ở Los Angeles County")
        self.assertEqual((friday(15), friday(22)), ([my, jp, us, my2], [jp, us, my, jp]))
        notes = " / ".join(so.check(c)[1])
        for text in ("Malaysia: mọi thư đầu", "Nhật: chỉ được gửi", "chỉ có danh sách công ty ở bang California"):
            self.assertIn(text, notes)
        self.assertNotIn("do người đưa vào", notes)

    def test_markets_and_audiences_must_fit(self):
        for market in ("California", "Mỹ", "US", "USA (California)", "mỹ (california)", "US California"):
            self.assertEqual(so.searched(market), ["Mỹ (California)"], market)
        self.assertEqual((so.searched("Úc; Singapore"), so.unsearched("Malaysia; Singapore")), ([], ["Singapore"]))
        two = {**ABROAD, "Thị trường": "Malaysia; Nhật"}
        self.assertEqual(so.targets(contract(**{**two, "Tệp khách hàng": "Phần mềm"})), {"Malaysia": ["Phần mềm"], "Nhật": ["Phần mềm"]})
        for audience in ("Malaysia: IT", "Malaysia: IT; Nhật: IT; Mỹ: IT"):
            self.assertEqual(len(contract(**{**two, "Gói": "Partner", "Tệp khách hàng": audience}).problems), 1, audience)
        self.assertEqual(len(contract(**{"Thị trường": "Việt Nam; Mỹ"}).problems), 1)

    def test_the_search_also_runs_in_malaysia(self):
        self.articles[0]["description"] = terms(**ABROAD)
        self.assertEqual(self.events(2027, 1, 11, 9)["campaign"][2]["country"], "Malaysia")
        problems, notes = so.check(so.contracts()[0])
        self.assertEqual(problems, [])
        self.assertTrue(any("chờ người duyệt" in n for n in notes))
        self.assertFalse([n for n in notes if "ngôn ngữ khác" in n or "danh sách công ty" in n])

    def test_no_search_while_something_is_missing_or_abroad(self):
        self.profiles.clear()
        self.assertNotIn("campaign", self.events(2027, 1, 11, 9))
        self.profiles.append({"id": "k2", "title": "[KHÁCH THUÊ] Công ty A", "description": PROFILE})
        self.articles[0]["description"] = terms(**{"Thị trường": "Việt Nam; Mỹ"})
        self.assertNotIn("campaign", self.events(2027, 1, 11, 9))
        self.articles[0]["description"] = terms(**{"Thị trường": "Singapore"})
        self.assertNotIn("campaign", self.events(2027, 1, 11, 9))
        self.articles[0]["description"] = terms(**{"Gói": None})
        self.assertTrue(all(k.startswith("ready") for k in self.events(2027, 1, 20, 9)))

    def test_meeting_states(self):
        c, today = contract(), date(2027, 1, 20)  # a Wednesday
        for status, day, minutes, state in (
            ("booked", "2027-01-20", None, "upcoming"), ("booked", "2027-01-19", None, "unrecorded"), ("no_show", "2027-01-19", None, "no_show"),
            ("held", "2027-01-18", 30, "open"), ("held", "2027-01-15", 30, "lapsed"), ("held", "2027-01-18", 14, "short"),
            ("qualified", "2027-01-18", 15, "qualified"), ("qualified", "2027-01-18", None, "unproven"), ("rejected", "2027-01-18", 30, "rejected"),
        ):
            self.assertEqual([m.state for m in so.meetings(c, [lead("x", status, day, minutes)], today)], [state], (status, day, minutes))
        self.assertEqual(so.meetings(c, [lead("x", "qualified", "2027-01-10", 30), lead("y")], today), [])

    def test_statement_without_a_fee_per_meeting(self):
        self.leads = [lead("a", "qualified", "2027-01-20", 30), lead("b", "no_show", "2027-01-21")]
        text = self.fees("2027-01-11", date(2027, 2, 15))
        self.assertIn("**26.886.000 VND**", text)  # 9.9 + 16.986
        for other in ("Cty a", "Cty b", "cuộc hẹn", "Cuộc hẹn", "không tính phí"):
            self.assertNotIn(other, text)
        self.assertEqual(self.store._all("SELECT * FROM service_fee"), [])
        self.assertIn("**16.986.000 VND**", self.fees("2027-02-11", date(2027, 3, 15)))
        report = so.week_report(contract(), self.leads, date(2027, 1, 18), date(2027, 1, 25))
        self.assertIn("Cty b, 21/01/2027: khách không đến\n", report)
        self.assertNotIn("tính phí", report)
        self.leads[0]["custom_fields"]["sql_status"] = "rejected"
        self.assertEqual(so.taken_back(self.store, contract(), self.leads), [])

    def test_fees(self):
        self.articles[0]["description"] = terms(**PER_MEETING)
        self.leads = [
            lead("a", "qualified", "2027-01-20", 30), lead("b", "no_show", "2027-01-21"), lead("c", "held", "2027-02-10", 40),
            lead("d", "qualified", "2027-02-12", 30), lead("e", "qualified", "2027-01-22", 30, client="Công ty B"),
            lead("f", "qualified", "2027-01-22", 30, title="[DEMO] f"),
        ]
        text = self.fees("2027-01-11", date(2027, 2, 15))
        self.assertIn("1 × 1.500.000 VND | 1.500.000 VND", text)
        self.assertIn("**28.386.000 VND**", text)  # 9.9 + 16.986 + 1.5
        self.assertIn("Cty b", text)
        for other in ("Cty c", "Cty d", "Cty e", "Cty f"):
            self.assertNotIn(other, text)
        self.assertEqual(self.fees("2027-01-11", date(2027, 2, 15)), text)  # the same when tried again
        self.assertEqual(len(self.tasks), 1)
        # Settled late: charged in the next statement, and only there.
        self.leads[2]["custom_fields"]["sql_status"] = "qualified"
        text = self.fees("2027-02-11", date(2027, 3, 15))
        self.assertIn("**19.986.000 VND**", text)  # 16.986 + 2 × 1.5, no setup fee again
        self.assertNotIn("Cty a", text)
        # Taken back after it was charged: a person is told, the client's text is not touched.
        self.leads[0]["custom_fields"]["sql_status"] = "rejected"
        self.do(date(2027, 3, 15), step="week", monday="2027-03-08")
        self.assertIn("Cty a đã tính phí", self.tasks[-1][1])
        self.assertNotIn("đã tính phí", self.docs[-1][1])

    def test_converted_lead_is_still_charged(self):
        self.articles[0]["description"] = terms(**PER_MEETING)
        self.leads = [lead("a", "qualified", "2027-01-20", 30)]
        self.events(2027, 1, 20, 9)
        self.leads, self.converted = [], self.leads
        self.assertIn("**28.386.000 VND**", self.fees("2027-01-11", date(2027, 2, 15)))
        with mock.patch.object(so.server, "_get", side_effect=RuntimeError("500")):
            self.assertRaises(RuntimeError, so.read_leads, self.store)

    def test_looking_charges_nothing(self):
        c, rows = contract(**PER_MEETING), [lead("a", "qualified", "2027-01-20", 30)]
        self.assertEqual(len(so.fee_lines(self.store, c, rows, c.periods()[0], date(2027, 2, 1), keep=False)), 1)
        self.assertEqual(self.store._all("SELECT * FROM service_fee"), [])

    def test_cap(self):
        self.articles[0]["description"] = terms(**PER_MEETING, **{"Trần phí cuộc hẹn mỗi kỳ": "2.000.000"})
        self.leads = [lead("a", "qualified", "2027-01-20", 30), lead("b", "qualified", "2027-01-20", 30)]
        self.assertIn("**28.886.000 VND**", self.fees("2027-01-11", date(2027, 2, 15)))  # 9.9 + 16.986 + 2

    def test_week_report(self):
        self.leads = [lead("a", "held", "2027-01-15", 30, title="bí mật nội bộ"), lead("b", created_at="2027-01-18T20:00:00Z")]
        self.talks = {"a": [{"direction": d, "created_at": f"2027-01-{n}T03:00:00Z"} for d, n in (("outbound", 12), ("outbound", 13), ("inbound", 14))]}
        self.do(date(2027, 1, 18), step="week", monday="2027-01-11")
        name, text = self.docs[0]
        self.assertEqual(name, "Báo cáo tuần Công ty A, 11/01/2027 đến 17/01/2027")
        for row in ("Công ty mới trong danh sách | 1 | 1", "Công ty đã liên hệ | 1 | 1", "Công ty đã phản hồi | 1 | 1", "Cuộc hẹn đã diễn ra | 1 | 1"):
            self.assertIn(row, text)
        self.assertIn("Cty a, 15/01/2027: đã họp 30 phút, anh/chị phản hồi trước hết ngày 19/01/2027", text)
        self.assertNotIn("bí mật", text)
        self.assertIn("lan@a.vn", self.tasks[0][1])
        self.assertIn(text, self.mails[0][2])

    def test_report_has_every_company_once(self):
        self.leads = [lead("a", "qualified", "2027-01-15", 30), lead("b"), lead("c"), lead("d"), lead("e", marketing_consent="withdrawn"),
                      lead("f", "no_show", "2027-01-15"), lead("late", created_at="2027-01-19T03:00:00Z")]
        self.talks = {k: [{"direction": d, "created_at": "2027-01-13T03:00:00Z"} for d in way]
                      for k, way in {"b": ["outbound", "inbound"], "c": ["outbound"], "e": ["outbound"]}.items()}
        text = so.week_report(contract(), self.leads, date(2027, 1, 11), date(2027, 1, 19)).partition("## Tình trạng từng công ty")[2]
        for row in ("Cty a | Cuộc hẹn đạt chuẩn", "Cty b | Đã phản hồi", "Cty c | Đã liên hệ, chưa phản hồi",
                    "Cty d | Đang nghiên cứu hoặc chờ liên hệ", "Cty e | Không muốn nhận tin", "Cty f | Đã họp hoặc đã hẹn, không đạt"):
            self.assertIn(row, text)
        self.assertEqual(text.count("| Cty"), 6)

    def test_who_may_be_called(self):
        phone = {"phone": "+60 3-1234", "country": "MY"}
        self.leads = [
            lead("cold", **phone), lead("vn", **{**phone, "country": "VN"}), lead("unknown", **{**phone, "country": None}), lead("unread", **phone),
            lead("wrote", **phone), lead("agreed", **{**phone, "marketing_consent": "given"}), lead("gone", **{**phone, "marketing_consent": "withdrawn"}),
            lead("stop", **phone), lead("meets", "booked", "2027-01-15", **phone), lead("dead", **phone, status="closed"), lead("nophone", country="MY"),
        ]
        self.talks = {"wrote": [{"direction": "inbound", "created_at": "x", "body": "Tell me more"}], "stop": [{"direction": "inbound", "created_at": "x", "body": "please stop emailing"}]}
        self.research = {x["id"]: "" for x in self.leads if x["id"] != "unread"}
        names = lambda **t: [x["id"] for x, *_ in so.to_call(self.store, contract(**t), self.leads)]
        abroad = {"Thị trường": "Malaysia", "Ngôn ngữ": "Tiếng Anh"}
        self.assertEqual(names(), ["wrote", "agreed"])
        self.assertEqual(names(**abroad), ["wrote", "agreed"])
        self.assertEqual(names(**abroad, **{"Danh sách gọi": "cả khách chưa phản hồi"}), ["wrote", "agreed", "cold"])
        self.assertEqual(names(**{"Danh sách gọi": "không"}), [])
        for market, count in (("Việt Nam", 1), ("Việt Nam; Mỹ", 2)):  # never a cold call in Vietnam
            self.assertEqual(len(contract(**{"Thị trường": market, "Danh sách gọi": "cả khách chưa phản hồi"}).problems), count)
        self.assertEqual(len(contract(**{"Danh sách gọi": "tất cả"}).problems), 1)

    def test_call_list(self):
        self.profiles[0]["description"] = PROFILE + "\nEnglish: Company A moves goods.\n\nLỜI MỜI\n- Nhóm A: xem demo."
        self.articles[0]["description"] = terms(**{"Thị trường": "Malaysia", "Ngôn ngữ": "Tiếng Anh", "Danh sách gọi": "cả khách chưa phản hồi"})
        self.assertIn("calls:2027-01-12", self.events(2027, 1, 12, 9))
        self.assertNotIn("calls:2027-01-16", self.events(2027, 1, 16, 9))  # Saturday
        self.assertEqual(self.do(date(2027, 1, 12), step="calls"), "nobody to call")
        self.assertEqual(self.tasks, [])
        self.leads = [lead("a", phone="+60 3-1234", country="MY")]
        self.research = {"a": "- 3 câu discovery:\n  1. How many venues?\n  2. Who owns Wi-Fi?\n- Đầu mối: bí mật"}
        self.do(date(2027, 1, 12), step="calls")
        text = self.tasks[0][1]
        for part in ("Hello, this is [your name] calling from Lan, Công ty A, based in TP.HCM.", "short online call", "Company A moves goods.", "+60 3-1234", "- How many venues?", "- Who owns Wi-Fi?"):
            self.assertIn(part, text)
        for part in ("bí mật", "1.500.000", "xem demo"):
            self.assertNotIn(part, text)
        self.assertEqual(self.do(date(2027, 1, 13), step="calls"), "nobody to call")  # once per company
        self.talks["a"] = [{"direction": "inbound", "created_at": "x", "body": "Yes"}]
        self.assertEqual(self.do(date(2027, 1, 14), step="calls"), "1 to call")  # answered since: worth a second call

    def test_report_in_english(self):
        self.articles[0]["description"] = terms(**PER_MEETING, **{"Ngôn ngữ báo cáo": "en"})
        self.leads = [lead("a", "no_show", "2027-01-15")]
        self.do(date(2027, 1, 18), step="week", monday="2027-01-11")
        self.assertIn("no-show, no fee", self.docs[0][1])
        self.assertNotRegex(self.docs[0][1].replace("Công ty A", ""), r"[ăâđêôơưạảấầẩậắằặẹẻếềểệỉịọỏốồổộớờởợụủứừửựỳỵ]")
        self.assertEqual(so.WORDS["vi"].keys(), so.WORDS["en"].keys())

    def test_a_long_report_is_not_mailed_in_part(self):
        self.leads = [lead(f"n{n}", "no_show", "2027-01-15") for n in range(80)]
        self.do(date(2027, 1, 18), step="week", monday="2027-01-11")
        self.assertNotIn("NỘI DUNG GỬI KHÁCH", self.mails[0][2])
        self.assertEqual(self.docs[0][1].count("Cty n"), 160)  # a meeting and a status each

    def test_ready_tells_the_person(self):
        self.do(date(2027, 1, 8), step="ready")
        self.assertEqual(self.tasks, [])
        self.assertIn("đủ điều kiện", self.mails[0][1])
        self.profiles.clear()
        self.do(date(2027, 1, 8), step="ready")
        self.assertIn("[HUMAN] Bổ sung để chạy", self.tasks[0][0])

    def test_order_from_the_site_reaches_a_person(self):
        asked = {"last_enquiry_at": "2027-01-04T02:00:00Z", "phone": "0901 234 567", "first_name": "Lan", "last_name": "Trần"}
        self.leads = [lead("a", client="", **asked), lead("b", client=""), lead("c", client="", **{**asked, "title": "[DEMO] c"})]
        found = [(k, d) for k, _, _, d in so.orders(self.leads)]
        self.assertEqual([k for k, _ in found], ["service:order:a:2027-01-04T02:00:00Z"])
        self.talks["a"] = [{"direction": "inbound", "created_at": "2027-01-04T02:00:00Z", "body": "Nhu cầu: Gói Growth"}]
        for _ in range(2):  # tried again: still one task
            so.handle(self.store, found[0][1], lambda *m: self.mails.append(m), date(2027, 1, 4))
        self.assertEqual(len(self.tasks), 1)
        for part in ("Lan Trần", "0901 234 567", "Gói Growth"):
            self.assertIn(part, self.tasks[0][1])
        self.assertIn("Cty a", self.mails[0][1])
        self.leads[0]["last_enquiry_at"] = "2027-01-09T02:00:00Z"  # writes again
        self.assertNotEqual([k for k, *_ in so.orders(self.leads)][0], found[0][0])

    # in the bridge
    def test_bridge_runs_it_once_and_survives_a_bad_contract(self):
        now = datetime(2027, 1, 11, 9, tzinfo=so.server._TZ)
        clock = mock.Mock(wraps=datetime)
        clock.now.return_value = now
        quiet = {n: lambda *_a: iter(()) for n in ("reply_events", "followup_events", "won_events", "ticket_events", "morning_events")}
        with mock.patch.multiple(eb, datetime=clock, approvals=lambda: [], lead_plan=lambda: ([], {}), open_leads=lambda: iter(self.leads), **quiet):
            eb.poll_once(self.store, True)
            self.store.set_meta("service_read", 0)
            eb.poll_once(self.store, True)
            self.assertEqual(sorted(e["action"] for e in self.store.recent(9)), ["campaign", "service", "service"])
            self.store.set_meta("service_read", 0)
            with mock.patch.object(so, "contracts", side_effect=RuntimeError("x")):
                eb.poll_once(self.store, True)
        eb.run_direct(self.store)
        self.assertEqual({e["action"]: e["state"] for e in self.store.recent(9)}, {"service": "done", "campaign": "queued"})

    def test_campaign_waits_for_the_person_and_names_the_client(self):
        self.store.add(eb._event("campaign:x:1", "campaign", "Prospector", client="Công ty A", count=10, audience="Logistics", country="Malaysia"))
        self.store.set_meta("waiting", eb.MAX_WAITING)
        self.assertIsNone(self.store.next_turn(eb.may_start(self.store)))
        self.store.set_meta("waiting", 0)
        event = self.store.next_turn(eb.may_start(self.store))
        text = eb.prompt("campaign", eb.json.loads(event["data"]))
        self.assertIn('tối đa 10 lead, client="Công ty A"', text)
        self.assertIn("Nước: Malaysia", text)


if __name__ == "__main__":
    unittest.main()
