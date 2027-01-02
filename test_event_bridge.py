"""Run: .venv/bin/python -m unittest test_event_bridge   (no CRM or bot needed)"""

import json
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta
from unittest import mock

import event_bridge as eb

T, A, LEAD = (str(uuid.uuid4()) for _ in range(3))


def view(decision="pending", kind="send", approval=A, **more):
    return {
        "ticket": "[DUYỆT] X", "ticket_id": T, "approval_id": approval, "decision": decision, "kind": kind,
        "lead_id": LEAD, "decided_at": "2026-12-28T01:00:00Z", "channel": "zalo", "recipient": "+84 000", **more,
    }


def reply(id="i1", direction="inbound", at="2026-12-28T02:00:00Z", by="admin@sell-ai.store"):
    return {"id": id, "direction": direction, "created_at": at, "logged_by_details": by and {"email": by}}


def lead(id, **more):
    return {
        "id": id, "title": "X", "source": "other", "created_by": {"email": eb.BOT_EMAIL}, "status": None, "phone": "+84",
        "email": None, "website": "https://x.vn", "industry": "ADVERTISING", "rating": "WARM", "is_sample": False,
        "last_enquiry_at": None, "custom_fields": {"khach_thue": "Sell AI"}, **more,
    }


REAL_NO_ADDRESS = eb.no_address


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
            ("_get", lambda *_a, **_k: {"lead_obj": {"marketing_consent": ""}}),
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

    def test_contact_form_is_filled_in_by_a_person(self):
        form = {"channel": "form", "recipient": "https://www.a.my/contact"}
        for decision in ("approved", "sent"):
            self.read(view(decision, **form))
            eb.run_direct(self.store)
        self.assertIn("mở https://www.a.my/contact, điền", self.notes[0][1]["comment"])
        self.assertEqual(self.store.meta("form:a.my"), LEAD)  # so that we know who answers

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
        self.assertIn("@admin", self.notes[-1][1]["comment"])

    # the rules, on trial
    def on_trial(self, first=eb.rules.APPROVE):
        self.patch(eb, "AUTO_APPROVE", "shadow")
        self.patch(eb, "case_file", lambda _s, v: eb.rules.CaseFile(v, {}, [], [], [], {"name": "X", "profile": "giá 5 triệu đồng"}, {}, {},
                                                                    frozenset(), ""))
        self.patch(eb.rules, "check", lambda _c: (first, [] if first == eb.rules.APPROVE else [eb.rules.Finding("C5", first, "lý do")]))
        self.now = view(ticket="[DUYỆT] Trả lời — X #e125", content="Chào", subject="Re: x")
        self.read(self.now)
        eb.run_direct(self.store)

    def judged(self, text, *tools):
        tools = [{"role": "bot", "kind": "activity", "tool": {"name": t}} for t in tools or ("bottlecrm.crm_get_lead",)]
        answer = {"job": {}, "messages": [*tools, {"role": "bot", "kind": "text", "text": text}]}
        self.turn((0, {"threadId": "t", "since": 1}), (0, {"job": {}, "messages": answer["messages"][-1:], "hasMore": True}), (0, answer))
        return self.store.verdicts()[0]["verdict"]

    GOOD = "\n".join(f'{q}: ĐẠT | "giá 5 triệu đồng"' for q in eb.rules.ASKED[eb.rules.ANSWER])

    def test_trial_only_writes_internal_notes(self):
        self.on_trial()
        self.assertEqual(self.store.next_turn()["bot"], eb.STRATEGY)
        self.assertEqual(self.judged(self.GOOD), "approve")
        self.assertIn("sẽ DUYỆT", self.notes[-1][1]["comment"])
        self.assertEqual({path for path, _ in self.notes}, {f"/api/cases/{T}/"})
        self.assertTrue(all(body["is_internal"] and set(body) == {"comment", "is_internal"} for _, body in self.notes))
        self.store.person_decided([view("rejected")])
        self.store.person_decided([view("sent")])  # what was decided first stays
        self.assertEqual(self.store.verdicts()[0]["person"], "rejected")

    def test_trial_stopped_by_the_first_layer_starts_no_bot(self):
        self.on_trial(eb.rules.PERSON)
        self.assertIsNone(self.store.next_turn())
        self.assertIn("CHUYỂN NGƯỜI", self.notes[-1][1]["comment"])

    def test_judge_that_writes_or_fails_goes_to_a_person(self):
        self.on_trial()
        self.assertEqual(self.judged(self.GOOD, "bottlecrm.crm_update_lead"), "person")

    def test_judge_that_cannot_start_goes_to_a_person(self):
        self.on_trial()
        for _ in range(eb.MAX_ATTEMPTS):
            self.store.update(f"judge:{A}", due=0)
            self.turn(RuntimeError("down"))
        self.assertEqual(self.store.verdicts()[0]["verdict"], "person")

    def test_judged_also_after_the_person_decided(self):
        self.on_trial()
        self.now = {**self.now, "decision": "sent"}
        self.assertEqual(self.judged(self.GOOD), "approve")

    def test_a_fault_in_the_rules_leaves_the_request_to_the_person(self):
        self.patch(eb, "AUTO_APPROVE", "shadow")
        self.read(view())  # the fake CRM has no client profiles: case_file raises
        eb.run_direct(self.store)
        self.assertEqual(self.states(), {"pending": "done"})
        self.assertEqual(self.store.verdicts()[0]["verdict"], "person")

    def test_off_judges_nothing(self):
        self.read(view())
        eb.run_direct(self.store)
        self.assertEqual(self.store.verdicts(), [])

    # the rules, deciding
    def live(self, first=eb.rules.APPROVE, **post):
        self.post = mock.Mock(**({"return_value": mock.Mock(status_code=200)} | post))
        self.patch(eb.httpx, "post", self.post)
        with open(f"{self.dir.name}/token", "w") as f:
            f.write("secret")
        self.patch(eb, "APPROVER_TOKEN_FILE", f"{self.dir.name}/token")
        self.told = []
        self.patch(eb, "tell", lambda _s, _k, subject, _t: self.told.append(subject))
        self.on_trial(first)
        eb.AUTO_APPROVE = "on"  # on_trial's patch puts it back

    def live_run(self, first=eb.rules.APPROVE, **post):
        self.live(first, **post)
        self.store.add(eb._event("approval:x:pending", "pending", None, ticket_id=T, approval_id=A, kind="send"))
        eb.run_direct(self.store)

    def pressed(self):
        return [c.args[0].rsplit("/", 2)[1] for c in self.post.call_args_list]

    def test_on_approves_what_passed(self):
        self.live_run()
        self.assertEqual(self.pressed(), [])  # not before the Strategy Manager has read it
        self.judged(self.GOOD)
        self.assertEqual(self.pressed(), ["approve"])
        self.assertEqual(self.post.call_args.kwargs["json"], {})
        self.assertEqual(self.store.verdicts()[0]["person"], "auto")
        self.assertIn("Đã tự duyệt", self.told[-1])

    def test_on_returns_with_the_reason_and_leaves_the_rest(self):
        self.live_run(eb.rules.RETURN)
        self.assertEqual(self.pressed(), ["reject"])
        self.assertIn("lý do", self.post.call_args.kwargs["json"]["reason"])

        self.now = view(approval="B", ticket="[DUYỆT] Trả lời — X #e125")
        eb.rules.check = lambda _c: (eb.rules.PERSON, [eb.rules.Finding("C15", eb.rules.PERSON, "hợp đồng")])
        eb.try_rules(self.store, self.now)
        self.assertEqual(self.pressed(), ["reject"])
        self.assertIn("Chờ duyệt", self.told[-1])

    def test_breaker(self):
        self.live_run()
        self.assertTrue(eb.deciding(self.store))
        eb.trip(self.store, "thử")
        self.judged(self.GOOD)
        self.assertEqual(self.pressed(), [])  # tripped while the bot was reading
        self.assertIn("Chờ duyệt", self.told[-1])

    def test_what_trips_the_breaker(self):
        self.live()
        by_rule = view("sent", approver=eb.STRATEGY_EMAIL, ticket_status="Closed")
        self.store.judged(by_rule, "approve", "")
        self.assertEqual(eb.watch_decisions(self.store, [by_rule]), [by_rule])
        self.assertTrue(eb.deciding(self.store))
        eb.watch_decisions(self.store, [{**by_rule, "decision": "approved", "ticket_status": "Rejected"}])
        self.assertFalse(eb.deciding(self.store))
        self.store.set_meta("breaker", "")  # resume: the same ticket does not trip it again
        eb.watch_decisions(self.store, [{**by_rule, "decision": "approved", "ticket_status": "Rejected"}])
        self.assertTrue(eb.deciding(self.store))
        # A bot's account approved something the rules did not.
        for wrong in (view("approved", approval="C", approver=eb.STRATEGY_EMAIL), view("approved", "deal", A, approver=eb.STRATEGY_EMAIL)):
            self.store.set_meta("breaker", "")
            self.store.set_meta("breaker_seen", "[]")
            self.assertEqual(eb.watch_decisions(self.store, [wrong]), [])
            self.assertFalse(eb.deciding(self.store))

    def test_three_failures_trip_it(self):
        self.live(side_effect=RuntimeError("CRM down"))
        for n in range(3):
            self.assertTrue(eb.deciding(self.store))
            eb.tell_verdict(self.store, view(approval=str(n)), "approve", [])
        self.assertFalse(eb.deciding(self.store))
        self.assertIsNone(self.store.verdicts()[0]["person"])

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
            self.assertIn("@admin", self.notes[-1][1]["comment"])

    # a turn that hangs: `now` is the server clock, in ms like `since`
    START = (0, {"threadId": "t", "since": 0})

    @staticmethod
    def said(name, at):
        return {"role": "bot", "kind": "activity", "at": at, "tool": {"name": name}}

    @staticmethod
    def after(seconds, *messages, state="running"):
        return 4, {"job": {"state": state, "now": seconds * 1000}, "messages": list(messages)}

    def hang(self, *tools, action=None):
        """A turn that used these tools, then went silent and was stopped."""
        self.store.add(eb._event("life:t:2026-12-28", action, eb.LIFECYCLE)) if action else self.read(view("rejected"))
        notice = self.said("notice: Grok Build is waiting on its model", 60_000)
        used = [self.said(t, 1000) for t in tools]
        return self.turn(
            self.START, self.after(60, *used, notice), self.after(eb.SILENT_LIMIT + 2, *used, notice), (0, {"taskId": "t"}),
            (1, {"job": {}, "messages": [*used, notice, self.said("stopped: You stopped this.", 1)]}),
        )

    def test_stuck_turn_is_stopped_and_starts_over(self):
        omb = self.hang("bottlecrm-lifecycle.crm_get_lead", "read /data/x/SKILL.md")
        self.assertEqual([c.args[0] for c in omb.call_args_list], ["run", "wait", "wait", "interrupt", "wait"])
        self.assertEqual(self.states(), {"rejected": "queued"})
        self.assertIsNone(self.store.recent(1)[0]["thread"])

    def test_stuck_turn_that_may_have_written_goes_to_a_person(self):
        self.hang("bottlecrm-lifecycle.crm_get_lead", "bottlecrm-lifecycle.crm_create_task")
        self.assertEqual(self.states(), {"rejected": "failed"})
        self.assertIn("bị treo khi đang làm dở", self.notes[-1][1]["comment"])

    def test_stuck_followup_starts_over_whatever_it_did(self):
        self.hang("bottlecrm-lifecycle.crm_create_task", action="followup")
        self.assertEqual(self.states(), {"2026-12-28": "queued"})

    def test_slow_queued_and_working_turns_are_not_stopped(self):
        limit, tool = eb.SILENT_LIMIT, "bottlecrm.crm_get_lead"
        for waits in (
            [self.after(limit - 1)],
            [self.after(limit * 2, state="queued"), self.after(limit * 3 - 1)],
            [self.after(limit * 2, self.said(tool, limit * 1000 + 1)), self.after(limit * 2, self.said(tool, limit * 1500))],
        ):
            self.read(view("rejected", approval=str(uuid.uuid4())))
            omb = self.turn(self.START, *waits, (0, {"job": {}}))
            self.assertNotIn("interrupt", [c.args[0] for c in omb.call_args_list])

    def test_failed_turn_starts_over_only_if_it_wrote_nothing(self):
        lost = self.said("error: Network request failed (session/prompt)", 1)
        for messages, more, state in (
            ([lost], False, "queued"),
            ([lost], True, "failed"),  # older messages not shown
            ([self.said("Bash", 1), lost], False, "failed"),
            ([self.said("stopped: You stopped this.", 1)], False, "failed"),  # a person pressed Stop
        ):
            self.read(view("rejected", approval=str(uuid.uuid4())))
            self.turn(self.START, (1, {"job": {}, "messages": messages, "hasMore": more}))
            self.assertEqual(self.store.recent(1)[0]["state"], state)

    def test_only_known_reading_tools_count_as_reading(self):
        for name, reading in {
            "bottlecrm.crm_list_leads": True, "prospector.prospect_read_website": True, "read /data/a b.md": True,
            "bottlecrm.crm_check_approval": True, "bottlecrm.crm_update_task": False, "bottlecrm.crm_log_outreach": False,
            "Bash": False, "readiness": False, "x.crm_get_lead; crm_update_task": False,
        }.items():
            self.assertEqual(bool(eb.READING.match(name)), reading, name)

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

        human, bot = {"email": "admin@sell-ai.store"}, {"email": eb.BOT_EMAIL}
        cases = [dict(id=i, name=n, status=s, created_by=c) for i, n, s, c in (
            ("a", "Lỗi", "New", human), ("b", "[DUYỆT] Lỗi", "New", human), ("c", "Lỗi", "Closed", human),
            ("d", "Lỗi", "New", bot), ("e", "Từ email", "New", None))]
        with mock.patch.object(eb.server, "_get", return_value={"cases": cases, "cases_count": 5}):
            self.assertEqual([e["key"] for e in eb.ticket_events()], ["ticket:a", "ticket:e"])

    # scheduled work
    def test_morning_report_once_per_working_day_and_never_late(self):
        def at(day, hour, minute=0):
            now = datetime(2026, 12, day, hour, minute, tzinfo=eb.TZ)
            eb.collect(self.store, "schedule", eb.morning_events(now), baseline=False)
            return len(self.store.recent(50))

        self.assertEqual([at(28, 7, 59), at(28, 8), at(28, 8, 5)], [0, 1, 1])  # Monday
        self.assertEqual([at(29, 8, 10), at(29, 11)], [1, 1])  # machine switched on too late
        self.assertEqual(at(27, 8), 1)  # Sunday
        with mock.patch.object(eb, "DAY_START", ""):
            self.assertEqual(at(30, 8), 1)

    def test_morning_report_needs_no_bot(self):
        now = datetime(2026, 12, 28, 8, tzinfo=eb.TZ)
        old, new = "2026-12-20T00:00:00Z", "2026-12-27T00:00:00Z"
        rows = [lead(LEAD, created_at=new, company_name="A", custom_fields={"khach_thue": "Sell AI", "sql_status": "booked", "sql_meeting_date": "2026-12-29"}), lead("b", created_at=old, custom_fields={"khach_thue": "AWING", "sql_status": "booked", "sql_meeting_date": "2026-12-25"}),
                lead("c", created_at=new, custom_fields={}), lead("d", title="X [DEMO]", created_at=new)]
        tasks = [{"id": str(n), "title": t, "due_date": d, "lead": None} for n, (t, d) in enumerate((
            ("[HUMAN] Gọi A", "2026-12-26"), ("[HUMAN] Gọi B", None), ("[HUMAN] Gọi [DEMO]", "2026-12-26"), ("[LIFE] D+3 (A)", "2026-12-28"),
            ("[DELIV] 1. Brief", "2026-12-27"), ("[DELIV] 2. Chạy", "2027-01-10")))]

        def get(path, params):
            if path == "/api/leads/":
                return {"open_leads": {"open_leads": rows[params["offset"]:], "leads_count": len(rows)}}
            if path == "/api/tasks/":
                return {"tasks": [t for t in tasks if params.get("search", "") in t["title"]][params["offset"]:], "tasks_count": 0}
            deals = [{"name": "Deal cũ"}] if params.get("rotten") else [{"name": "Deal cũ"}, {"name": "Deal mới"}]
            return {"opportunities": deals[params["offset"]:], "opportunities_count": len(deals)}

        self.patch(eb.server, "_get", get)
        self.patch(eb.server, "crm_list_goals", lambda: {"goals": []})
        self.patch(eb, "approvals", lambda: [
            view(ticket="[DUYỆT] Gửi D+0 — A"), view("sent", decided_at=new), view(ticket="[DUYỆT] [DEMO]"),
            view("approved", ticket="[DUYỆT] Gửi D+0 — B", lead_id="b"), view("approved", ticket="[DUYỆT] Bản cũ", decided_at=old), view("approved", kind="deal", ticket="[DUYỆT] Deal")])
        self.store.add(eb._event("task:x", "research", "Content"), "failed")
        self.store._run("UPDATE event SET updated=?", now.timestamp() - 60)
        self.store.set_meta("leads", json.dumps({"address": {"AWING": 3}}))
        self.assertNotIn("Email 7 ngày", eb.morning_report(self.store, now))
        self.patch(self.store, "mail_week", lambda: (40, 2, 1))
        text = eb.morning_report(self.store, now)
        for part in ("Email 7 ngày qua: 40 thư gửi khách, 2 bị trả lại, 1 khách xin dừng. Trả lại từ 3%", "Địa chỉ bưu chính trong hồ sơ khách thuê, có rồi bot mới viết thư đầu: AWING (3 lead đang chờ)", "1. Chuẩn bị 1 cuộc hẹn sắp tới: A (29/12)\n", "2. Duyệt 1 yêu cầu: Gửi D+0 — A\n", "3. Gửi tay rồi đóng, hoặc hủy 1 tin đã duyệt mà chưa gửi: Gửi D+0 — B\n", "KHÔNG gửi lại: Bản cũ", "VIỆC KHÁC\n- Làm 1 việc đến hạn: Gọi A (trễ từ 26/12)\n",
                     "Ghi kết quả 1 cuộc hẹn đã qua ngày (đã họp, khách không tới): X (25/12)", "Xử lý 1 việc triển khai hoặc hỗ trợ đến hạn: [DELIV] 1. Brief (từ 27/12)", "\n- Điền dòng Địa chỉ", "\n- Kiểm tra 1 bước bị dừng: Content task:x", "1 deal đứng yên lâu: Deal cũ", "chưa có hạn: Gọi B", "cho 1 lead; để trống",
                     "- 1 mốc nhắc khác", "- AWING: 1 lead (0 mới), đã gửi thư cho 0", "- Sell AI: 1 lead (1 mới), đã gửi thư cho 1 (1 mới)",
                     "Deal đang mở: 2", "Chưa đặt mục tiêu"):
            self.assertIn(part, text)
        self.assertNotIn("DEMO", text)
        self.assertLess(len(text), 3000)  # a notice is cut there

        eb.collect(self.store, "schedule", eb.morning_events(now), baseline=False)
        self.assertIsNone(self.store.next_turn())
        with mock.patch.object(eb, "tell") as tell:
            eb.run_direct(self.store)
        self.assertIn("VIỆC CẦN LÀM", tell.call_args.args[3])
        self.assertEqual(self.store.event("morning:2026-12-28")["state"], "done")

    def test_review_is_mailed_to_the_person(self):
        self.store.add(eb._event("service:x:review:2027-02-03", "review", eb.STRATEGY, client="A", when="giữa kỳ", plan="Pilot",
                                 start="04/01/2027", end="04/03/2027", ask="nên đổi gì?"))
        with mock.patch.object(eb, "tell") as tell:
            omb = self.turn(self.START, (0, {"job": {}, "messages": [{"role": "bot", "kind": "text", "text": "Kết luận"}]}))
        self.assertIn("khách thuê A, chạy từ 04/01/2027", omb.call_args_list[0].args[2])
        self.assertIn("giữa kỳ: A", tell.call_args.args[2])
        self.assertNotIn("tối đa 5 dòng", omb.call_args_list[0].args[2])

    def test_lifecycle_has_nothing_to_do_once_content_made_the_chain(self):
        for title, state in (("[LIFE] D+0 — X", "stale"), ("X [LIFE]", "done")):
            self.store.add(eb._event(f"task:{state}", "mkt", eb.LIFECYCLE, task_id="t", lead_id="l"))
            self.patch(eb.server, "_get", lambda _p, q, title=title: {"tasks": [{"title": title}][q["offset"]:], "tasks_count": 1})
            self.turn(*(() if state == "stale" else (self.START, (0, {"job": {}}))))
            self.assertEqual(self.store.event(f"task:{state}")["state"], state)

    def test_followup_waits_for_the_step_before_it(self):
        now = datetime(2026, 12, 30, 9, tzinfo=eb.TZ)
        tasks = [{"id": d, "lead": {"id": LEAD}, "due_date": due, "title": f"[LIFE] {d}"}
                 for d, due in (("D+7", "2027-01-03"), ("D+3", "2026-12-30"))]

        def due(*history, views=(), now=now, tasks=tasks, meeting=None):
            with mock.patch.object(eb.server, "_get", return_value={
                    "tasks": tasks, "tasks_count": len(tasks), "lead_obj": {"custom_fields": {"sql_status": meeting}}}), \
                    mock.patch.object(eb.server, "_lead_interactions", return_value=list(history)):
                return [e["key"] for e in eb.followup_events(list(views), now)]

        sent = reply("s", "outbound", "2026-12-27T03:00:00Z")
        self.assertEqual(due(sent), ["life:D+3:2026-12-30"])
        self.assertEqual(due(), [])  # nothing sent yet
        self.assertEqual(due({**sent, "subject": "Form — X"}), [])  # a contact form is not followed up
        self.assertEqual(due(sent, reply()), [])  # the customer answered
        asked = reply(at="2026-12-26T03:00:00Z")
        self.assertEqual(due(asked, sent), ["life:D+3:2026-12-30"])  # wrote first, then left our answer unanswered
        self.assertEqual(due(sent, now=now.replace(hour=7)), [])
        self.assertEqual(due(sent, now=now - timedelta(days=1)), [])
        late = reply("s", "outbound", "2026-12-28T03:00:00Z")  # D+0 went out a day late
        self.assertEqual(due(late), [])
        self.assertEqual(due(late, now=now + timedelta(days=1)), ["life:D+3:2026-12-30"])
        self.assertEqual(due(sent, views=[view("pending")]), [])
        self.assertEqual(due(sent, views=[view("sent")]), ["life:D+3:2026-12-30"])
        self.assertEqual(due(sent, tasks=tasks[:1]), [])  # D+3 done, D+7 not due
        self.assertEqual(due(sent, meeting="booked"), [])
        self.assertEqual(due(sent, meeting="no_show"), ["life:D+3:2026-12-30"])

        # "Not now": the day to ask again takes the place of the steps, and that answer itself does not stop it.
        later = [{**tasks[1], "id": "again", "title": "[LIFE] Hẹn lại — X", "created_at": "2026-12-28T05:00:00Z"}]
        self.assertEqual(due(sent, reply(), tasks=tasks + later), ["life:again:2026-12-30"])
        self.assertEqual(due(reply(), tasks=later), ["life:again:2026-12-30"])
        self.assertEqual(due(sent, reply(at="2026-12-29T02:00:00Z"), tasks=later), [])  # wrote again since
        self.assertEqual(due(sent, reply(), tasks=tasks + [{**later[0], "due_date": "2027-03-01"}]), [])

    def test_customer_we_answered_is_nudged_when_silent(self):
        made, moved, tasks = [], [], []
        self.patch(eb.server, "crm_create_task", lambda title, text, due_date, lead: made.append((title, due_date)))
        self.patch(eb.server, "crm_update_task", lambda id, due_date: moved.append((id, due_date)))
        self.patch(eb.server, "_get", lambda path, params=None: {"lead_obj": {"id": LEAD, "title": "X", **state}} if "/leads/" in path else
                   {"tasks": tasks[params["offset"]:], "tasks_count": len(tasks)})
        state = {}

        def sent(ticket="[DUYỆT] Trả lời — X #ab12", day=4):
            made.clear(), moved.clear()
            with mock.patch.object(eb, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2027, 1, day, 9, tzinfo=eb.TZ)
                return eb.keep_up(view("sent", ticket=ticket))

        self.assertEqual(sent(), 2)  # Monday
        self.assertEqual([(t[:10], d) for t, d in made], [("[LIFE] D+3", "2027-01-07"), ("[LIFE] D+7", "2027-01-11")])
        sent(day=6)
        self.assertEqual([d for _, d in made], ["2027-01-11", "2027-01-13"])  # not on a Saturday
        sent(day=29)
        self.assertEqual([d for _, d in made], ["2027-02-01", "2027-02-15"])  # not in Tết
        self.assertEqual(sent("[DUYỆT] Gửi D+0 — X"), 0)
        self.assertEqual(sent("[DUYỆT] Tóm tắt buổi gặp — X"), 0)

        # Steps still open are moved on, never back and never doubled.
        tasks[:] = [{"id": "a", "title": "[LIFE] D+3 — Nhắc", "due_date": "2027-01-05"}, {"id": "b", "title": "[LIFE] D+7 — Cuối", "due_date": "2027-01-20"}]
        sent()
        self.assertEqual((made, moved), ([], [("a", "2027-01-07")]))
        tasks.append({"id": "c", "title": "[LIFE] Hẹn lại — X", "due_date": "2027-03-01"})
        self.assertEqual(sent(), 0)
        tasks.clear()
        for state in ({"marketing_consent": "withdrawn"}, {"status": "converted"}):
            self.assertEqual((sent(), made), (0, []))

    def test_answer_that_went_out_plans_the_nudges(self):
        with mock.patch.object(eb, "keep_up", return_value=2) as keep_up:
            self.read(view("sent", ticket="[DUYỆT] Trả lời — X #ab12"))
            eb.run_direct(self.store)
        self.assertEqual(keep_up.call_args.args[0]["lead_id"], LEAD)
        self.assertEqual(self.states(), {"sent": "done"})

    def test_meetings(self):
        def events(status, day, now, **more):
            row = lead(LEAD, custom_fields={"sql_status": status, "sql_meeting_date": day}, **more)
            return [e["action"] for e in eb.meeting_events([row], datetime(2027, 1, now, 9, tzinfo=eb.TZ))]

        self.assertEqual([events("booked", "2027-01-11", d) for d in (7, 8, 10, 11)], [[], ["remind"], ["remind"], []])  # a Monday
        self.assertEqual([events("no_show", "2027-01-11", d) for d in (11, 18, 19)], [["no_show"], ["no_show"], []])
        for other in (events("held", "2027-01-11", 8), events("booked", None, 8), events("booked", "mai", 8),
                      events("booked", "2027-01-11", 8, title="[DEMO] X"), events("booked", "2027-01-11", 8, marketing_consent="withdrawn")):
            self.assertEqual(other, [])
        self.assertEqual(list(eb.meeting_events([lead(LEAD)], datetime(2027, 1, 8, 7, tzinfo=eb.TZ))), [])

    def test_scheduled_turn_that_failed_starts_over(self):
        self.store.add(eb._event("life:t:2026-12-28", "followup", eb.LIFECYCLE, task_id="t", lead_id="l"))
        omb = self.turn((0, {"threadId": "t", "since": 1}), (1, {"job": {}}))
        self.assertEqual(self.states(), {"2026-12-28": "queued"})
        self.store.update("life:t:2026-12-28", due=0)
        self.turn((0, {"threadId": "t2", "since": 1}), (0, {"job": {}}))
        self.assertEqual(self.states(), {"2026-12-28": "done"})

    # leads
    def crm(self, leads, tasks=()):
        """A CRM that hands out 50 rows at a time."""
        def get(path, params):
            o = params["offset"]
            if path == "/api/leads/":
                return {"open_leads": {"open_leads": leads[o:o + 50], "leads_count": len(leads)}}
            rows = [t for t in tasks if params["search"] in t["title"]]
            return {"tasks": rows[o:o + 50], "tasks_count": len(rows)}

        self.patch(eb.server, "_get", get)
        self.patch(eb, "no_address", lambda client: False)

    def test_grades(self):
        for changes, want in (
            ({}, ("fit", 2)), ({"email": "a@b.vn"}, ("fit", 4)), ({"rating": "HOT", "industry": None}, ("fit", 2)),
            ({"website": None}, ("thin", 0)), ({"phone": None}, ("fit", 2)), ({"phone": None, "website": None}, ("thin", 0)), ({"rating": "COLD"}, ("thin", 0)),
            ({"source": "web form", "created_by": None, "website": None}, ("hot", 0)),
            ({"last_enquiry_at": "2026-12-30T00:00:00Z"}, ("hot", 0)),
            ({"source": "web form", "created_by": None, "phone": None}, ("thin", 0)),
            ({"source": "web form"}, ("fit", 2)),  # a bot says so, that is not a customer
            ({"source": "email"}, ("skip", 0)), ({"title": "X [demo]"}, ("skip", 0)), ({"is_sample": True}, ("skip", 0)),
            ({"custom_fields": {}}, ("unset", 0)), ({"custom_fields": None, "email": "a@b.vn"}, ("unset", 0)),
            ({"custom_fields": {}, "last_enquiry_at": "2026-12-30T00:00:00Z"}, ("hot", 0)),
            ({"status": "in process"}, ("skip", 0)), ({"status": "assigned"}, ("fit", 2)),
        ):
            self.assertEqual(eb.grade(lead("a", **changes)), want, changes)

    def test_plan_reads_every_lead_and_gives_each_its_next_step(self):
        leads = [lead(f"l{n}") for n in range(120)] + [lead("thin", website=None)]
        self.crm(leads, [{"id": f"{i}{p}", "title": f"{p} X", "lead": {"id": i}} for i, p in (
            ("l0", "[RESEARCH]"), ("l1", "[RESEARCH]"), ("l1", "[MKT]"),
            ("l2", "[RESEARCH]"), ("l2", "[MKT]"), ("l2", "[LIFE]"))])
        events, counts = eb.lead_plan()
        self.assertEqual(counts, {"hot": 0, "fit": 117, "thin": 1, "unset": 0, "address": {}})
        self.assertEqual([(e["action"], e["bot"]) for e in events[:3]],
                         [("research", "Content"), ("mkt", eb.LIFECYCLE), ("lead", "Researcher")])
        self.assertEqual(len(events), 119)
        for e in events:
            eb.prompt(e["action"], e["data"])

    def test_no_first_mail_without_the_postal_address(self):
        rows = [lead("r"), lead("m"), lead("new"), lead("hot", last_enquiry_at="2026-12-30T00:00:00Z"),
                lead("b", custom_fields={"khach_thue": "Công ty B"})]
        self.crm(rows, [{"id": f"t-{i}", "title": f"{p} X", "lead": {"id": i}} for i, p in (
            ("r", "[RESEARCH]"), ("m", "[MKT]"), ("hot", "[RESEARCH]"), ("b", "[RESEARCH]"))])
        house = eb.server._lead_client(rows[0]) or eb.server._HOUSE
        lines = {house: "[cần điền số nhà, đường, phường, thành phố]", "Công ty B": "1 Lê Lợi, Hà Nội"}
        self.patch(eb, "no_address", REAL_NO_ADDRESS)
        self.patch(eb.server, "_client_profile", lambda name: {"name": name, "profile": f"CHỮ KÝ\nĐịa chỉ bưu chính: {lines[name]}\n"})
        events, counts = eb.lead_plan()
        self.assertEqual([e["key"] for e in events], ["lead:new", "task:t-hot", "task:t-b"])
        self.assertEqual(counts["address"], {house: 2})
        lines[house] = ""
        self.assertEqual(eb.lead_plan()[1]["address"], {house: 2})
        lines[house] = "12 Trần Phú, Đà Nẵng"  # filled in: they go on
        events, counts = eb.lead_plan()
        self.assertEqual((len(events), counts["address"]), (5, {}))

    def pick(self, waiting=0, handoff=True):
        self.store.set_meta("waiting", waiting)
        with mock.patch.object(eb, "HANDOFF", handoff):
            event = self.store.next_turn(eb.may_start(self.store))
        return event and event["key"].split(":")[1]

    def test_most_urgent_first(self):
        for key, action, data in (
            ("cold", "lead", {"score": 1}), ("best", "lead", {"score": 4}), ("begun", "research", {"score": 0}),
            ("draft", "mkt", {}), ("hot", "lead", {"hot": True}), ("day", "followup", {}), ("deal", "won", {}),
            ("fix", "rejected", {}), ("ask", "order", {}), ("answer", "reply", {}), ("answer2", "mail", {}),
        ):
            self.store.add(eb._event(f"k:{key}", action, "Bot", **data))
        order = []
        while key := self.pick():
            order.append(key)
            self.store.update(f"k:{key}", state="done")
        self.assertEqual(order, ["answer", "answer2", "ask", "fix", "deal", "day", "hot", "draft", "begun", "best", "cold"])

    def test_what_holds_leads_back(self):
        self.store.add(eb._event("k:cold", "lead", "Researcher"))
        self.assertEqual(self.pick(), "cold")
        self.assertIsNone(self.pick(handoff=False))
        self.assertIsNone(self.pick(waiting=eb.MAX_WAITING))
        self.store.add(eb._event("k:draft", "mkt", eb.LIFECYCLE))
        self.assertEqual(self.pick(waiting=eb.MAX_WAITING), "draft")  # begun, so finish it
        for n in range(eb.MAX_TURNS - eb.RESERVED):
            self.store.add(eb._event(f"x:{n}", "lead", "Researcher"), "done")
            self.store.update(f"x:{n}", started=time.time())
        self.assertIsNone(self.pick())  # the last turns of the hour are not for cold leads
        self.store.add(eb._event("k:hot", "lead", "Researcher", hot=True))
        self.assertEqual(self.pick(waiting=eb.MAX_WAITING), "hot")
        self.store.add(eb._event("k:answer", "reply", eb.LIFECYCLE))
        self.assertEqual(self.pick(waiting=eb.MAX_WAITING, handoff=False), "answer")

    def test_waiting_counts_what_a_person_must_do(self):
        views = [view(d, k) for d, k in (("pending", "deal"), ("approved", "send"), ("approved", "deal"),
                                         ("sent", "send"), ("rejected", "send"), ("cancelled", "send"))]
        self.assertEqual(eb.waiting_for_person(views), 2)

    def test_queued_leads_follow_the_crm(self):
        rows, tasks = [lead("a"), lead("b"), lead("old")], []
        self.crm(rows, tasks)
        self.patch(eb, "HANDOFF", True)
        self.patch(eb, "approvals", lambda: [])
        for name in ("morning_events", "reply_events", "followup_events", "won_events", "ticket_events"):
            self.patch(eb, name, lambda *_: iter(()))

        def poll():
            self.store.set_meta("leads_read", 0)
            eb.poll_once(self.store, slow=True)
            return {e["key"]: json.loads(e["data"])["score"] for e in self.store._all("SELECT * FROM event WHERE state='queued'")}

        self.assertEqual(poll(), {})  # what is there on the first read is only remembered
        rows.append(lead("nobody", custom_fields={}))
        self.assertEqual(poll(), {})
        rows[-1]["custom_fields"] = {"khach_thue": "Công ty B"}  # a person fills it in: go
        self.assertEqual(poll(), {"lead:nobody": 2})
        rows.pop()
        rows += [lead("c"), lead("d", website=None)]
        self.assertEqual(poll(), {"lead:c": 2})
        rows[3]["email"], rows[4]["website"] = "a@b.vn", "https://d.vn"
        self.assertEqual(poll(), {"lead:c": 4, "lead:d": 2})
        rows[4]["status"] = "closed"
        tasks.append({"id": "t", "title": "[RESEARCH] C", "lead": {"id": "c"}})
        self.assertEqual(poll(), {"task:t": 4})

    def test_every_prompt_fills_with_ids_only(self):
        ids = dict.fromkeys(("ticket_id", "kind", "interaction_id", "lead_id", "opportunity_id", "task_id", "short", "day", "tasks", "questions"), "ID")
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
