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


if __name__ == "__main__":
    unittest.main()
