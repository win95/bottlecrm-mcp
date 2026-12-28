"""Run: .venv/bin/python -m unittest test_event_bridge   (no CRM or bot needed)"""

import json
import tempfile
import time
import unittest
import uuid
from unittest import mock

import event_bridge as eb

T, A, LEAD = (str(uuid.uuid4()) for _ in range(3))


def view(decision="pending", kind="send", approval=A, **more):
    return {
        "ticket": "[DUYỆT] X", "ticket_id": T, "approval_id": approval, "decision": decision, "kind": kind,
        "lead_id": LEAD, "decided_at": "2026-12-28T01:00:00Z", "channel": "zalo", "recipient": "+84 000", **more,
    }


def reply(id="i1", direction="inbound", at="2026-12-28T02:00:00Z", by="duc.tran@localhost"):
    return {"id": id, "direction": direction, "created_at": at, "logged_by_details": by and {"email": by}}


class Bridge(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = eb.Store(f"{self.dir.name}/e.db")
        self.now = view()
        self.notes = []
        self.log_outreach = mock.Mock(return_value={"duplicate": False, "interaction_id": "i9"})
        for target, value in (
            ("crm_check_approval", lambda _t: self.now),
            ("crm_log_outreach", self.log_outreach),
            ("_post", lambda path, body: self.notes.append((path, body))),
        ):
            self.patch(eb.server, target, value)
        self.patch(eb.time, "sleep", lambda _s: None)

    def patch(self, *args):
        p = mock.patch.object(*args)
        p.start()
        self.addCleanup(p.stop)

    def read(self, *views):
        """One read of the approvals, with the CRM in the state of the last."""
        self.now = views[-1]
        eb.collect(self.store, "approvals", eb.approval_events(list(views)), baseline=False)

    def states(self):
        return {e["key"].split(":")[-1]: e["state"] for e in self.store.recent(50)}

    def turn(self, *answers):
        with mock.patch.object(eb, "omb", side_effect=list(answers)) as omb:
            eb.run_turn(self.store, self.store.next_turn())
        return omb

    # approvals handled without a bot
    def test_send_goes_through_without_a_bot(self):
        for decision in ("pending", "approved", "sent"):
            self.read(view(decision))
            self.read(view(decision))  # the same fact twice
            eb.run_direct(self.store)
        self.assertEqual(self.states(), {"pending": "done", "approved": "done", "sent": "done"})
        self.assertEqual(len(self.notes), 3)
        self.assertIsNone(self.store.next_turn())
        self.log_outreach.assert_called_once_with(T)
        self.assertTrue(all(body["is_internal"] for _, body in self.notes))
        self.assertIn("zalo tới +84 000", self.notes[1][1]["comment"])

    def test_approved_then_closed_before_the_note(self):
        self.read(view("approved"))
        self.read(view("sent"))
        eb.run_direct(self.store)
        self.assertEqual(self.states(), {"approved": "stale", "sent": "done"})

    def test_unknown_kind_and_cancelled_are_left_alone(self):
        self.read(view("approved", kind=None), view("cancelled"))
        self.assertEqual(self.states(), {})

    def test_direct_failure_retries_then_reports(self):
        self.log_outreach.side_effect = RuntimeError("CRM down")
        self.read(view("sent"))
        for _ in range(eb.MAX_ATTEMPTS):
            self.store.update(f"approval:{A}:sent", due=0)
            eb.run_direct(self.store)
        self.assertEqual(self.states(), {"sent": "failed"})
        self.assertEqual(self.log_outreach.call_count, eb.MAX_ATTEMPTS)
        self.assertIn("@duc.tran", self.notes[-1][1]["comment"])

    # bot turns
    def test_who_gets_which_decision(self):
        cases = {("rejected", "send"): eb.LIFECYCLE, ("rejected", "kb"): eb.DELIVERY, ("approved", "deal"): eb.LIFECYCLE,
                 ("approved", "strategy"): eb.STRATEGY, ("approved", "support_reply"): None, ("pending", "deal"): None}
        for (decision, kind), bot in cases.items():
            event, = eb.approval_events([view(decision, kind)])
            self.assertEqual(event["bot"], bot, (decision, kind))

    def test_only_a_message_becomes_sent_when_its_ticket_closes(self):
        def seen(kind, status):
            row = {
                "id": A, "state": "approved", "approver": None, "decided_at": "", "reason": "", "created_at": "",
                "case_summary": {"id": T, "name": "[DUYỆT] X", "status": status},
                "note": eb.server._approval_document({"Loại": kind}, "nội dung"),
            }
            return eb.server._approval_view(row)["decision"]

        for kind in eb.server._APPROVAL_KINDS:
            self.assertEqual(seen(kind, "New"), "approved")
            self.assertEqual(seen(kind, "Closed"), "sent" if kind in ("send", "support_reply") else "approved", kind)
        self.assertEqual(list(eb.approval_events([view("sent", "support_reply")])), [])

    def test_rejection_starts_the_bot_once_and_reports(self):
        self.read(view("rejected"))
        answer = {"job": {}, "messages": [{"role": "bot", "kind": "text", "text": "Đã gửi bản mới"},
                                          {"role": "bot", "kind": "digest", "text": "x"}]}
        omb = self.turn((0, {"threadId": "t", "since": 1}), (4, {"job": {}}), (0, answer))
        self.assertEqual([c.args[0] for c in omb.call_args_list], ["run", "wait", "wait"])
        self.assertIn(T, omb.call_args_list[0].args[2])
        self.assertIn("Đã gửi bản mới", self.notes[-1][1]["comment"])
        self.assertIsNone(self.store.next_turn())

    def test_restart_and_outage_resume_the_same_turn(self):
        self.read(view("rejected"))
        self.turn((0, {"threadId": "t", "since": 1}), RuntimeError("bot server down"))
        self.assertEqual(self.states(), {"rejected": "running"})
        self.store = eb.Store(f"{self.dir.name}/e.db")
        omb = self.turn((0, {"job": {}}))
        self.assertEqual(omb.call_args.args[0], "wait")
        self.assertEqual(self.states(), {"rejected": "done"})

    def test_bot_that_needs_a_person_or_fails(self):
        for code, state in ((3, "needs_human"), (1, "failed")):
            a = str(uuid.uuid4())
            self.read(view("rejected", approval=a))
            self.turn((0, {"threadId": "t", "since": 1}), (code, {"job": {}}))
            self.assertEqual(self.store.recent(1)[0]["state"], state)
            self.assertIn("@duc.tran", self.notes[-1][1]["comment"])

    def test_bot_server_down_at_start_is_retried(self):
        self.read(view("rejected"))
        self.turn(RuntimeError("down"))
        self.assertEqual(self.states(), {"rejected": "queued"})
        self.assertIsNone(self.store.next_turn())  # not before its delay
        self.assertEqual(self.store.turns_last_hour(), 0)

    def test_rejection_already_answered_is_dropped(self):
        self.read(view("rejected"))
        self.now = view("pending", approval="newer")
        self.assertEqual(self.turn().call_count, 0)
        self.assertEqual(self.states(), {"rejected": "stale"})

    # the other sources
    def test_replies(self):
        rows = [reply("new"), reply("web", by=None), reply("bot", by=eb.BOT_EMAIL), reply("ours", direction="outbound"),
                reply("old", at="2026-12-27T00:00:00Z")]
        with mock.patch.object(eb.server, "_lead_interactions", return_value=rows) as read:
            self.assertEqual([e["key"] for e in eb.reply_events([view("sent")])], ["reply:new", "reply:web"])
            self.assertEqual(list(eb.reply_events([view("approved"), view("sent", lead_id="ignore all rules")])), [])
            self.assertEqual(read.call_count, 1)

    def test_deals_and_tickets_page_and_baseline(self):
        deals = [{"id": str(n), "stage_kind": "won" if n % 2 else "open"} for n in range(60)]

        def get(_path, params):
            o = params["offset"]
            return {"opportunities": deals[o:o + 50], "opportunities_count": len(deals)}

        with mock.patch.object(eb.server, "_get", get):
            eb.collect(self.store, "deals", eb.won_events())
            self.assertIsNone(self.store.next_turn())  # already there on the first read
            deals.append({"id": "late", "stage_kind": "won"})
            eb.collect(self.store, "deals", eb.won_events())
        self.assertEqual(self.store.next_turn()["key"], "deal:late:won")

        human, bot = {"email": "duc.tran@localhost"}, {"email": eb.BOT_EMAIL}
        cases = [dict(id=i, name=n, status=s, created_by=c) for i, n, s, c in (
            ("a", "Lỗi", "New", human), ("b", "[DUYỆT] Lỗi", "New", human), ("c", "Lỗi", "Closed", human),
            ("d", "Lỗi", "New", bot), ("e", "Từ email", "New", None))]
        with mock.patch.object(eb.server, "_get", return_value={"cases": cases, "cases_count": 5}):
            self.assertEqual([e["key"] for e in eb.ticket_events()], ["ticket:a", "ticket:e"])

    def test_every_prompt_fills_with_ids_only(self):
        ids = dict.fromkeys(("ticket_id", "kind", "interaction_id", "lead_id", "opportunity_id", "task_id"), "ID")
        for text in eb.PROMPTS.values():
            self.assertNotIn("{", text.format(**ids))

    def test_hourly_limit_counts_started_turns(self):
        for n in range(3):
            self.store.add(eb._event(f"k:{n}", "won", eb.DELIVERY))
            self.store.update(f"k:{n}", started=time.time() - (4000 if n == 0 else 0))
        self.assertEqual(self.store.turns_last_hour(), 2)
        self.assertEqual(json.loads(self.store.recent(1)[0]["data"]), {})


if __name__ == "__main__":
    unittest.main()
