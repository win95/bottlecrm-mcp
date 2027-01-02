import uuid
import ast
import asyncio
import json
import pathlib
import unicodedata
import unittest
from unittest import mock

import httpx

import server

LEADS = {"open_leads": {"open_leads": [
    {"title": "A", "city": "Đà Nẵng"}, {"title": "B", "city": "Ho Chi Minh City"},
    {"title": "C", "city": None, "address_line": "1 Lê Lợi, TP. Hồ Chí Minh"}, {"title": "D", "city": None},
]}, "close_leads": {"close_leads": [{"title": "E", "city": "Thành phố Đà Nẵng"}]}}


class City(unittest.TestCase):
    def find(self, city):
        with mock.patch.object(server, "_get", return_value=LEADS):
            r = server.crm_list_leads(city=city)
        self.assertEqual((r["count"], r["without_city"]), (len(r["leads"]), 1))
        return [x["title"] for x in r["leads"]]

    def test_any_spelling_finds_the_same_leads(self):
        for city in ("Đà Nẵng", "da nang", "Da Nang City", "TP. Đà Nẵng"):
            self.assertEqual(self.find(city), ["A", "E"], city)
        for city in ("TP.HCM", "Hồ Chí Minh", "Sài Gòn", "ho chi minh city"):
            self.assertEqual(self.find(city), ["B", "C"], city)
        self.assertEqual(self.find("Hà Nội"), [])

    def test_without_city_the_answer_is_unchanged(self):
        with mock.patch.object(server, "_get", return_value=LEADS):
            self.assertIs(server.crm_list_leads(), LEADS)
            with self.assertRaises(ValueError):
                server.crm_list_leads(city="TP")


MEMBER = {"id": "p1", "role": "USER", "user_details": {"email": "a@x.vn", "name": "An", "last_login": "2026-12-01"}}


class Wiring(unittest.TestCase):
    def test_a_wrong_argument_name_is_an_error(self):
        sent = {}
        call = lambda **a: asyncio.run(server.mcp.call_tool("crm_create_task", {"title": "[MKT] x", "assigned_to": str(uuid.uuid4()), **a}))
        with mock.patch.object(server, "_post", lambda _p, b: (sent.update(b), {})[1]), \
                mock.patch.object(server, "_find_created_task", lambda _t: None):
            with self.assertRaises(Exception):
                call(leadid="L")
            self.assertEqual(sent, {})
            call(lead_id="L")
        self.assertEqual(sent["lead"], "L")

    def test_no_function_is_defined_twice(self):
        """A second "def _client" once replaced the one that opens the connection."""
        for module in ("server.py", "event_bridge.py", "mail_channel.py"):
            tree = ast.parse((pathlib.Path(__file__).parent / module).read_text(encoding="utf-8"))
            names = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))]
            self.assertEqual(sorted(names), sorted(set(names)), module)

    def test_a_call_reaches_the_crm(self):
        seen = []

        def answer(request):
            seen.append((request.method, request.url.path))
            return httpx.Response(200, json={"ok": True})

        real = httpx.Client
        with mock.patch.object(server, "BASE", "http://crm"), mock.patch.object(server, "TOKEN", "t"), \
                mock.patch.object(httpx, "Client", lambda **k: real(**{**k, "transport": httpx.MockTransport(answer)})):
            self.assertEqual(server._get("/api/leads/"), {"ok": True})
        self.assertEqual(seen, [("GET", "/api/leads/")])


class Clients(unittest.TestCase):
    KB = [{"id": "1", "title": "[KHÁCH THUÊ] Sell AI", "description": "Giá: A"},
          {"id": "2", "title": "[Khách thuê]  Công ty B", "description": "Giá: B\n**Tên gửi thư:** Minh"},
          {"id": "3", "title": "Ghi chú về [KHÁCH THUÊ]", "description": ""}]

    def setUp(self):
        self.field, self.posted = "", []

        def get(path, params=None):
            if path == "/api/cases/solutions/":
                return {"results": self.KB}
            if path == "/api/leads/":
                return LEADS
            return {"lead_obj": {"id": "l", "marketing_consent": "", "custom_fields": {"khach_thue": self.field}}}

        def post(path, body):
            self.posted.append((path, body))
            return {"id": "new"}

        for name, value in (("_get", get), ("_post", post)):
            p = mock.patch.object(server, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_the_lead_decides_whose_facts_count(self):
        for field, name in (("", "Sell AI"), ("công ty b", "Công ty B"), (" Sell  AI", "Sell AI")):
            self.field = field
            r = server.crm_get_client(lead_id="l")
            self.assertEqual((r["client"], r["clients"]), (name, ["Sell AI", "Công ty B"]))
        self.assertEqual(server.crm_get_client(name="Công ty B")["profile"], self.KB[1]["description"])
        self.field = "Công ty C"
        with self.assertRaisesRegex(ValueError, "Known: Sell AI, Công ty B"):
            server.crm_get_client(lead_id="l")

    def test_a_request_names_the_client_and_leaves_our_own_line_out(self):
        rule = {"id": "r", "match_team": {"id": "t"}}
        self.field = "Công ty B"
        with mock.patch.object(server, "_approval_rule", return_value=rule), \
                mock.patch.object(server, "_find_ticket_by_name", return_value=None), \
                mock.patch.object(server, "_resolve_assignees", return_value=[]), \
                mock.patch.object(server, "_approval_view", return_value={}):
            server.crm_request_approval("send", "Trả lời — X", "Chào chị.\nTrân trọng\n\n— **Chờ duyệt trước khi gửi**\n",
                                        lead_id="l", channel="zalo")
        text = self.posted[0][1]["description"]
        self.assertIn("Khách thuê: Công ty B\n", text)
        self.assertEqual(server._read_document(text)["content"], "Chào chị.\nTrân trọng")

    def test_contact_form_is_for_one_first_message(self):
        text = "Hi, we saw X. If you'd rather not hear from us, just reply 'stop'."
        lead = {"id": "l", "website": "https://www.a.my", "marketing_consent": "", "custom_fields": {}}
        history, others = [], []

        def ask(recipient="https://a.my/contact", content=text, kind="send"):
            with mock.patch.object(server, "_get", lambda path, params=None: {"results": self.KB} if "solutions" in path else {"lead_obj": lead}), \
                    mock.patch.object(server, "_lead_interactions", return_value=history), \
                    mock.patch.object(server, "crm_list_approvals", return_value={"approvals": others}), \
                    mock.patch.object(server, "_approval_rule", return_value={"id": "r", "match_team": {"id": "t"}}), \
                    mock.patch.object(server, "_find_ticket_by_name", return_value=None), \
                    mock.patch.object(server, "_resolve_assignees", return_value=[]), \
                    mock.patch.object(server, "_approval_view", return_value={}):
                return server.crm_request_approval(kind, "Gửi D+0 — A", content, lead_id="l", channel="form", recipient=recipient)

        ask()
        ask("https://shop.a.my/contact")
        self.assertIn("Kênh: form\n", self.posted[0][1]["description"])
        done = len(self.posted)
        for bad in ("info@a.my", "a.my/contact", "https://b.my/contact", "https://evil-a.my/", "javascript://a.my/", "", None):
            with self.assertRaisesRegex(ValueError, "contact page", msg=bad):
                ask(bad)
        with self.assertRaisesRegex(ValueError, "how to stop"):
            ask(content="Hi")
        with self.assertRaisesRegex(ValueError, "only for kind=send"):
            ask(kind="support_reply")
        others.append({"kind": "send", "decision": "pending", "ticket_id": "z", "ticket": "[DUYỆT] Gửi D+0 — A"})
        ask()  # the same request again is answered as a duplicate further on
        done = len(self.posted)
        others[0]["ticket"] = "[DUYỆT] Khác"
        with self.assertRaisesRegex(ValueError, "another message"):
            ask()
        others.clear()
        history.append({"direction": "outbound"})
        with self.assertRaisesRegex(ValueError, "first message"):
            ask()
        self.assertEqual(len(self.posted), done)

    def test_what_went_through_a_form_is_told_apart(self):
        for subject, way, want in (("Form — Hi", "outbound", True), ("Form", "outbound", True), ("Form — Hi", "inbound", False),
                                   ("Formal offer", "outbound", False), (None, "outbound", False)):
            self.assertEqual(server.is_form_message({"subject": subject, "direction": way}), want, subject)

    def test_two_profiles_of_one_name_stop_everything(self):
        with mock.patch.object(self, "KB", [self.KB[0], {**self.KB[0], "id": "9"}]), self.assertRaises(ValueError):
            server.crm_get_client()

    def test_lines_of_a_profile(self):
        self.assertEqual(server._client_line(self.KB[1]["description"], "Tên gửi thư"), "Minh")
        self.assertEqual(server._client_line("Tên gửi thư:\nĐịa chỉ bưu chính: X", "Tên gửi thư"), "")

    def test_bots_do_not_read_contracts(self):
        deal = {"id": "c", "title": " [Hợp đồng] Công ty B", "description": "Phí: 1.500.000"}
        deal2 = {**deal, "title": unicodedata.normalize("NFD", "[HỢP ĐỒNG] Công ty B")}
        for row in (deal, deal2):
            with mock.patch.object(server, "_get", lambda path, params=None: {"count": 2, "results": [self.KB[0], row]} if path.endswith("solutions/") else row):
                self.assertEqual([r["id"] for r in server.crm_list_kb("HỢP ĐỒNG")["results"]], ["1"])
                with self.assertRaisesRegex(ValueError, "Refused"):
                    server.crm_get_kb("c")
        with mock.patch.object(server, "_get", lambda path, params=None: self.KB[0]):
            self.assertEqual(server.crm_get_kb("1"), self.KB[0])

    def test_only_a_person_changes_the_client_or_writes_a_profile(self):
        with self.assertRaises(ValueError):
            server.crm_update_lead("l", '{"custom_fields": {"khach_thue": "Công ty B"}}')
        with self.assertRaises(ValueError):
            server.crm_create_kb(title="[khách thuê] Công ty D", body="x")
        with self.assertRaises(ValueError):
            server.crm_create_lead(title="Z", client="Công ty D")
        self.assertEqual(self.posted, [])
        server.crm_create_lead(title="Z", client="công ty b")
        self.assertEqual(self.posted[0][1]["custom_fields"], {"khach_thue": "Công ty B"})


class ForBot(unittest.TestCase):
    """What a bot gets, as opposed to a Python caller."""

    def call(self, tool, args, answer):
        with mock.patch.object(server, "_get", side_effect=answer if callable(answer) else lambda *a, **k: answer):
            r = asyncio.run(server.mcp.call_tool(tool, args))
        text = (r[0] if isinstance(r, tuple) else r)[0].text
        self.assertNotIn("\n", text)
        return json.loads(text)

    def test_the_record_without_the_page_around_it(self):
        lead = {"id": "l1", "title": "ZIP", "email": None, "phone": "", "probability": 0, "is_active": False,
                "tags": [], "org": {"id": "o"}, "assigned_to": [MEMBER], "created_at": "2026-12-30T15:09:10.123456Z",
                "marketing_consent": "withdrawn", "teams": [{"id": "t", "name": "AI", "users": [MEMBER]}],
                "description": "x" * 900}
        page = {"lead_obj": lead, "comments": [], "users": [MEMBER], "teams": [{"name": "AI", "users": [MEMBER]}],
                "countries": [["GB", "United Kingdom"], ["VN", "Vietnam"]], "status": [["assigned", "Assigned"]]}
        r = self.call("crm_get_lead", {"lead_id": "l1"}, page)
        self.assertEqual(set(r), {"lead_obj", "_"})
        self.assertEqual(r["lead_obj"], {
            "id": "l1", "title": "ZIP", "probability": 0, "is_active": False, "marketing_consent": "withdrawn",
            "assigned_to": [{"id": "p1", "name": "An", "email": "a@x.vn"}], "teams": ["AI"],
            "created_at": "2026-12-30T15:09:10Z", "description": "x" * 900,
        })
        with mock.patch.object(server, "_get", return_value=page):
            self.assertIs(server.crm_get_lead("l1"), page)  # Python callers get it all

    def test_long_texts_are_cut_in_lists_and_say_so(self):
        rows = [{"id": "k", "description": "y" * 4000}, {"id": "s", "description": "short"}]
        long, short = self.call("crm_list_tickets", {}, {"cases": rows})["cases"]
        self.assertTrue(long["description"].startswith("y" * server._CUT + "…"))
        self.assertIn("4000 characters: read it with crm_get_ticket", long["description"])
        self.assertEqual(short["description"], "short")
        # the bots work from this list, so it keeps the whole articles
        self.assertEqual(self.call("crm_list_kb", {}, {"results": rows})["results"], rows)

    def test_choices_are_not_mistaken_for_records(self):
        leads = {"open_leads": {"open_leads": [{"id": "a"}]}, "contacts": [{"id": "c"}]}
        self.assertNotIn("contacts", self.call("crm_list_leads", {}, leads))
        account = {"account_obj": {"id": "a"}, "contacts": [{"id": "c"}], "status": ["open", "close"]}
        self.assertEqual(self.call("crm_get_account", {"account_id": "a"}, account)["contacts"], [{"id": "c"}])

    def test_every_tool_goes_through_the_filter(self):
        source = open(server.__file__, encoding="utf-8").read()
        self.assertEqual(source.count("\n@mcp.tool()"), 0)
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        self.assertEqual(len(tools), 42)
        self.assertIn("lead_id", tools["crm_get_lead"].inputSchema["properties"])
        for name in {*server._FULL_TEXT, *server._FULL_TEXT.values(), *server._CHOICES}:
            self.assertIn(name, tools)


if __name__ == "__main__":
    unittest.main()
