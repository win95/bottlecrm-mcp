import asyncio
import json
import unittest
from unittest import mock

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
        self.assertEqual(len(tools), 41)
        self.assertIn("lead_id", tools["crm_get_lead"].inputSchema["properties"])
        for name in {*server._FULL_TEXT, *server._FULL_TEXT.values(), *server._CHOICES}:
            self.assertIn(name, tools)


if __name__ == "__main__":
    unittest.main()
