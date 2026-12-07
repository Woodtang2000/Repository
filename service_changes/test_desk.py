"""The driver -> question -> ticket -> ✅ -> readback loop against a fake Slack, with the Claude reading faked."""
import time

import pytest

from . import desk
from .context import Alliant, Customer
from .schema import Action, Category, Change, ParsedMessage



def flat(text, attachments):
    """What a person reads: the text, or a to-do bar's text and status line (todo.py)."""
    if text or not attachments:
        return text
    return "\n".join(b["text"]["text"] if b["type"] == "section" else " ".join(e["text"] for e in b["elements"])
                     for a in attachments for b in a["blocks"] if b["type"] in ("section", "context"))

class FakeSlack:
    """Just enough of Slack: channels, threads, reactions and message metadata."""

    def __init__(self):
        self.msgs = {"C1": [], "D1": []}
        self.clock = time.time() - 3600
        self.users = {"U1": "Mike Driver", "U2": "Sonja Burke", "UBOT": "Service Desk"}

    def _ts(self):
        self.clock += 1
        return f"{self.clock:.6f}"

    def say(self, channel, user, text, thread_ts=None, **extra):
        m = {"ts": self._ts(), "user": user, "text": text, **extra}
        if thread_ts:
            m["thread_ts"] = thread_ts
            parent = self.find(channel, thread_ts)
            parent["thread_ts"] = thread_ts
            parent["reply_count"] = parent.get("reply_count", 0) + 1
            parent["latest_reply"] = m["ts"]
        self.msgs[channel].append(m)
        return m

    def find(self, channel, ts):
        return next(m for m in self.msgs[channel] if m["ts"] == ts)

    def react(self, channel, ts, user, name):
        m = self.find(channel, ts)
        r = next((r for r in m.setdefault("reactions", []) if r["name"] == name), None)
        if r is None:
            m["reactions"].append({"name": name, "users": [user]})
        elif user in r["users"]:
            raise Exception("already_reacted")
        else:
            r["users"].append(user)

    def thread_of(self, channel, ts):
        return [m for m in self.msgs[channel] if m["ts"] == ts or m.get("thread_ts") == ts and m["ts"] != ts]

    # --- Slack Web API surface used by desk.py ---
    def auth_test(self):
        return {"user_id": "UBOT"}

    def conversations_list(self, **kw):
        return {"channels": [{"name": "route-1-test", "id": "C1", "is_member": True},
                             {"name": "service-desk-test", "id": "D1", "is_member": True}]}

    def conversations_history(self, channel, oldest, **kw):
        top = [m for m in self.msgs[channel] if m.get("thread_ts") in (None, m["ts"]) and float(m["ts"]) >= float(oldest)]
        return {"messages": list(reversed(top))}

    def conversations_replies(self, channel, ts, **kw):
        return {"messages": self.thread_of(channel, ts)}

    def users_info(self, user):
        return {"user": {"real_name": self.users[user]}}

    def chat_getPermalink(self, channel, message_ts):
        return {"permalink": f"https://slack/{channel}/{message_ts}"}

    def chat_postMessage(self, channel, text, thread_ts=None, metadata=None, reply_broadcast=False, attachments=None, **kw):
        m = self.say(channel, "UBOT", flat(text, attachments), thread_ts=thread_ts, bot_id="B", metadata=metadata,
                     broadcast=reply_broadcast)
        if attachments:
            m["attachments"] = attachments
        return m

    def chat_update(self, channel, ts, text, metadata=None, attachments=None, **kw):
        m = self.find(channel, ts)
        m["text"] = flat(text, attachments)
        if attachments:
            m["attachments"] = attachments
        if metadata:
            m["metadata"] = metadata

    def reactions_add(self, channel, timestamp, name):
        self.react(channel, timestamp, "UBOT", name)

    def reactions_remove(self, channel, timestamp, name):
        m = self.find(channel, timestamp)
        r = next((r for r in m.get("reactions", []) if r["name"] == name and "UBOT" in r["users"]), None)
        if r is None:
            raise Exception("no_reaction")
        r["users"].remove("UBOT")
        if not r["users"]:
            m["reactions"].remove(r)

    # --- helpers for asserts ---
    def bot_posts(self, channel, kind):
        return [m for m in self.msgs[channel] if desk.meta(m) and desk.meta(m)["kind"] == kind]


ALL_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ALLIANT = Alliant(customers=[Customer("W1", "WENDY'S #4412", "1", ALL_DAYS),
                             Customer("4000-1-01606", "SAFEWAY 1821 (BAKERY)", "1", ALL_DAYS)],
                  items={"W1": {"MAT CHARCOAL HEATHER 3X10": 4}, "4000-1-01606": {"MAT CHARCOAL HEATHER 3X10": 2}})
CALLS = []


def fake_parse(client, text, channel, ts, alliant, author="", office=False, previous=""):
    """Unclear until the thread contains the driver's answer "6"; "thanks" is chatter; "no, 3" is a correction."""
    CALLS.append(text)
    last = text.splitlines()[-1].lower()
    if "thanks" in last:
        return ParsedMessage(category=Category.not_a_request, summary="thanks")
    if "how many" in last or "and shop towels" in last:
        return ParsedMessage(category=Category.lookup, customer_as_written="Wendy's", account_number="W1",
                             summary=text.splitlines()[-1].split(": ", 1)[-1])
    acct = "4000-1-01606" if "safeway" in text.lower() else "W1"
    mats = lambda n: ParsedMessage(category=Category.item_change, customer_as_written="Wendy's", account_number=acct,
                                   summary=f"mats to {n}", changes=[Change(action=Action.set, item="3x10 mats", quantity=n)])
    if "no, 3" in last:
        return mats(3)
    if ": 6" in text:
        return mats(6)
    p = mats(6)
    p.changes[0].quantity = None
    p.questions_for_driver = ["How many 3x10 mats should Wendy's have in total?"]
    return p


def fake_is_reply(client, bot_said, request, message):
    return not message.lower().startswith("new:")


@pytest.fixture
def setup(monkeypatch):
    import service_changes.parser as parser
    monkeypatch.setattr(parser, "parse_message", fake_parse)
    monkeypatch.setattr(parser, "is_reply", fake_is_reply)
    monkeypatch.setattr(desk, "_office_staff", lambda f="office_staff.txt": {"sonja burke"} if f == "office_staff.txt" else {"kirk kosiek"})
    CALLS.clear()
    slack = FakeSlack()
    return slack, desk.Desk(slack, None, ALLIANT, "service-desk-test", ["route-1-test"])


NOTHING = {"asked": 0, "ticket": 0, "read": 0, "readback": 0, "answered": 0}


def test_main_channel_loop(setup):
    slack, d = setup
    post = slack.say("C1", "U1", "more mats at wendys")

    # 1. Unclear: a normal channel message @mentioning the driver; the post gets 👀. A rerun does nothing more.
    assert d.run_once()["asked"] == 1
    [q] = slack.bot_posts("C1", "question")
    assert q["text"].startswith("<@U1> Quick check") and "thread_ts" not in q
    assert desk._seen(slack.find("C1", post["ts"]), "UBOT")
    assert d.run_once() == NOTHING and len(CALLS) == 1

    # 2. The driver answers in the main channel: one ticket, read together with the request and the question.
    slack.say("C1", "U1", "6")
    assert d.run_once()["ticket"] == 1
    assert "Donna (Service Desk) asked:" in CALLS[-1] and "Mike Driver: 6" in CALLS[-1]
    [t] = slack.bot_posts("D1", "ticket")
    assert t["text"].startswith("*W1*  WENDY'S #4412") and "4 → *6*" in t["text"] and "Correction" not in t["text"]
    assert d.run_once() == NOTHING

    # 3. Sonja types "done" in the office channel: readback to the driver in the route channel, ticket marked.
    slack.say("D1", "U2", "done, only had 1 in stock today")
    assert d.run_once()["readback"] == 1
    [rb] = slack.bot_posts("C1", "readback")
    assert "thread_ts" not in rb and rb["text"].startswith("<@U1> ") and "from 4 to 6" in rb["text"]
    assert "entered by Sonja Burke" in rb["text"] and "Office note: only had 1 in stock today" in rb["text"]
    t = slack.find("D1", t["ts"])
    assert desk.meta(t)["kind"] == "done" and ":white_check_mark: Entered · Sonja · " in t["text"]
    assert t["attachments"][0]["color"] == "#2eb67d" and "readback sent" in t["text"]  # green bar
    assert d.run_once() == NOTHING  # never twice

    # 4. "Thanks" after the readback is not a request.
    slack.say("C1", "U1", "thanks")
    assert d.run_once() == {**NOTHING, "read": 1}

    # 5. "No, 3" after the readback is a correction of the same request.
    slack.say("C1", "U1", "no, 3")
    assert d.run_once()["ticket"] == 1
    new = slack.bot_posts("D1", "ticket")[-1]
    assert "Correction" in new["text"] and "4 → *3*" in new["text"]

    # 6. A separate request right after is not tied to the old one.
    slack.say("C1", "U1", "new: wendys mats to 6: 6")
    assert d.run_once()["ticket"] == 1
    assert "Correction" not in slack.bot_posts("D1", "ticket")[-1]["text"]


def test_thread_answers_still_work(setup):
    slack, d = setup
    post = slack.say("C1", "U1", "more mats at wendys")
    d.run_once()
    slack.say("C1", "U2", "I can call him", thread_ts=post["ts"])  # office chatter in the thread is not an answer
    assert d.run_once() == NOTHING
    slack.say("C1", "U1", "6", thread_ts=post["ts"])
    assert d.run_once()["ticket"] == 1


def test_checkmark_and_which_ticket(setup):
    slack, d = setup
    slack.say("C1", "U1", "wendys mats to 6: 6")
    slack.say("C1", "U1", "new: wendys mats 6 again: 6")
    d.run_once()
    t1, t2 = slack.bot_posts("D1", "ticket")
    # Two open tickets and a bare "done": the bot asks which one and sends nothing.
    slack.say("D1", "U2", "done")
    assert d.run_once()["readback"] == 0
    assert slack.bot_posts("D1", "which")
    # ✅ on a ticket is never ambiguous.
    slack.react("D1", t2["ts"], "U2", "white_check_mark")
    assert d.run_once()["readback"] == 1
    # Now only one is open, so a bare "done" means that one.
    slack.say("D1", "U2", "Done.")
    assert d.run_once()["readback"] == 1
    assert len(slack.bot_posts("C1", "readback")) == 2


def test_done_with_account_number(setup):
    slack, d = setup
    slack.say("C1", "U1", "wendys mats to 6: 6")
    slack.say("C1", "U1", "new: safeway bakery mats to 6: 6")
    d.run_once()
    slack.say("D1", "U2", "4000-1-01606 done, only had 4 today")
    assert d.run_once()["readback"] == 1
    [rb] = slack.bot_posts("C1", "readback")
    assert "Office note: only had 4 today" in rb["text"]
    assert [desk.meta(t)["kind"] for t in slack.msgs["D1"] if desk.meta(t) and desk.meta(t).get("account")] == ["ticket", "done"]


def test_gives_up_asking_after_two_questions(setup):
    slack, d = setup
    slack.say("C1", "U1", "more mats at wendys")
    d.run_once()
    slack.say("C1", "U1", "the usual ones")
    d.run_once()
    assert len(slack.bot_posts("C1", "question")) == 2
    slack.say("C1", "U1", "you know")
    assert d.run_once()["ticket"] == 1
    assert "Please call them" in slack.bot_posts("D1", "ticket")[0]["text"]


def test_change_before_office_finishes_replaces_the_open_ticket(setup):
    slack, d = setup
    q = slack.say("C1", "U1", "more mats at wendys")
    d.run_once()
    slack.say("C1", "U1", "6")
    d.run_once()
    [old] = slack.bot_posts("D1", "ticket")
    slack.say("C1", "U1", "no, 3")  # changed their mind before the office got to it
    assert d.run_once()["ticket"] == 1
    old = slack.find("D1", old["ts"])
    assert desk.meta(old)["kind"] == "replaced" and "🚫 *Replaced by a newer ticket" in old["text"]
    assert old["attachments"][0]["color"] == "#9aa5a8"  # grey bar
    assert desk.meta(slack.bot_posts("D1", "ticket")[-1])["src_ts"] == q["ts"]
    slack.react("D1", old["ts"], "U2", "white_check_mark")  # ✅ on the replaced ticket does nothing
    assert d.run_once()["readback"] == 0


def test_office_person_who_posted_can_answer(setup):
    slack, d = setup
    slack.say("C1", "U2", "more mats at wendys")  # Sonja posts a call-in
    assert d.run_once()["asked"] == 1
    slack.say("C1", "U2", "6")
    assert d.run_once()["ticket"] == 1


def test_real_route_channels_need_the_live_setting(monkeypatch):
    monkeypatch.setattr("sys.argv", ["desk", "--routes", "route-12,route-3-test"])
    monkeypatch.delenv("SERVICE_DESK_LIVE", raising=False)
    with pytest.raises(SystemExit, match="#route-12 are real route channels"):
        desk.main()


def test_hourglass_is_swapped_for_eyes(setup):
    slack, d = setup
    post = slack.say("C1", "U1", "wendys mats to 6: 6")
    slack.react("C1", post["ts"], "UBOT", desk.WORKING)  # what the listener does on arrival
    d.run_once(only={"C1"})
    names = [r["name"] for r in slack.find("C1", post["ts"])["reactions"]]
    assert names == ["eyes"]


def test_short_answer_skips_the_reply_check(setup, monkeypatch):
    import service_changes.parser as parser
    slack, d = setup
    calls = []
    monkeypatch.setattr(parser, "is_reply", lambda *a: calls.append(a) or True)
    slack.say("C1", "U1", "more mats at wendys")
    d.run_once()
    slack.say("C1", "U1", "6")
    assert d.run_once()["ticket"] == 1 and calls == []


def test_driver_question_is_answered_from_alliant(setup, monkeypatch):
    import service_changes.parser as parser
    from .parser import Answer
    slack, d = setup
    asked = []

    def fake_answer(client, question, facts):
        asked.append((question, facts))
        found = "towels" not in question
        return Answer(answer="4 3x10 charcoal mats per delivery" if found else "No shop towels on this account.", found=found)

    monkeypatch.setattr(parser, "answer_lookup", fake_answer)
    slack.say("C1", "U1", "how many mats does wendys get?")
    assert d.run_once()["answered"] == 1
    [a] = slack.bot_posts("C1", "answer")
    assert a["text"].startswith("<@U1> *WENDY'S #4412*: 4 3x10 charcoal mats per delivery")
    assert "MAT CHARCOAL HEATHER 3X10: 4 per delivery" in asked[0][1]
    assert not slack.bot_posts("D1", "ticket")  # nothing for the office to do...
    [log] = slack.bot_posts("D1", "lookup_log")  # ...but they see what was asked and answered
    assert "*Mike Driver* asked about *W1* WENDY'S #4412" in log["text"] and "4 3x10 charcoal mats" in log["text"]

    # A follow-up in the channel is read with the first question; one the data can't answer goes to the office.
    slack.say("C1", "U1", "and shop towels?")
    assert d.run_once()["answered"] == 1
    assert "Donna (Service Desk) answered:" in CALLS[-1]
    assert "I've asked the office" in slack.bot_posts("C1", "answer")[-1]["text"]
    [t] = slack.bot_posts("D1", "ticket")
    assert "Driver question I couldn't answer" in t["text"]


def test_too_many_lookups_in_a_day_are_held_and_flagged(setup, monkeypatch):
    import service_changes.parser as parser
    from .parser import Answer
    slack, d = setup
    monkeypatch.setattr(desk, "MAX_LOOKUPS_PER_DAY", 2)
    monkeypatch.setattr(parser, "answer_lookup", lambda c, q, f, **kw: Answer(answer="4 mats", found=True))
    import time
    slack.clock = max(slack.clock, time.time())  # "today" in Alaska: right after midnight an hour ago is yesterday
    for i in range(3):
        slack.say("C1", "U1", f"new: how many mats does wendys get {i}?")
        d.run_once()
    answers = slack.bot_posts("C1", "answer")
    assert len(answers) == 3 and "passed this one to the office" in answers[-1]["text"]
    assert len(slack.bot_posts("D1", "lookup_log")) == 2
    [flag] = slack.bot_posts("D1", "lookup_limit")
    assert "*Mike Driver* has asked about accounts 2 times today" in flag["text"]


def test_lookup_about_another_route_goes_to_the_office(setup, monkeypatch):
    import service_changes.parser as parser
    slack, d = setup
    called = []
    monkeypatch.setattr(parser, "answer_lookup", lambda *a: called.append(a))
    monkeypatch.setattr(d.alliant, "customers", d.alliant.customers + [Customer("R9", "OTHER ROUTE CAFE", "9", ALL_DAYS)])
    monkeypatch.setattr(parser, "parse_message", lambda *a, **k: ParsedMessage(
        category=Category.lookup, customer_as_written="Other Route Cafe", account_number="R9", summary="how many mats"))
    slack.say("C1", "U1", "how many mats does other route cafe get?")
    d.run_once()
    assert not called
    assert "isn't on route 1" in slack.bot_posts("C1", "answer")[0]["text"]
    [flag] = slack.bot_posts("D1", "lookup_off_route")
    assert "which is on route 9" in flag["text"]


def test_at_most_three_questions_at_once(setup, monkeypatch):
    import service_changes.parser as parser
    slack, d = setup

    def many(*a, **k):
        p = fake_parse(*a, **k)
        p.questions_for_driver = [f"Question {i}?" for i in range(1, 6)]
        return p
    monkeypatch.setattr(parser, "parse_message", many)
    slack.say("C1", "U1", "more mats at wendys")
    assert d.run_once()["asked"] == 1
    [q] = slack.bot_posts("C1", "question")
    assert q["text"].count("•") == 3 and "Question 3?" in q["text"] and "Question 4?" not in q["text"]


def test_checkmark_from_the_event_before_history_shows_it(setup):
    slack, d = setup
    slack.say("C1", "U1", "wendys mats to 6: 6")
    d.run_once()
    [t] = slack.bot_posts("D1", "ticket")
    d.done_events[t["ts"]] = "U2"  # Slack's reaction_added event arrived; history has no ✅ yet
    assert d.run_once()["readback"] == 1
    assert d.done_events == {} and d.run_once()["readback"] == 0


def test_office_can_ask_in_the_office_channel(setup, monkeypatch):
    import service_changes.parser as parser
    from .parser import Answer
    slack, d = setup
    monkeypatch.setattr(parser, "answer_lookup", lambda c, q, f, **kw: Answer(answer="4 3x10 mats weekly", found=True))
    q = slack.say("D1", "U2", "how many mats does wendys get?")
    assert d.run_once()["answered"] == 1
    [a] = slack.bot_posts("D1", "answer")
    assert "thread_ts" not in a and a["text"].startswith("<@U2> *W1* WENDY'S #4412: 4 3x10 mats weekly")
    assert not slack.bot_posts("D1", "lookup_log") and desk._seen(slack.find("D1", q["ts"]), "UBOT")
    assert d.run_once()["answered"] == 0  # read once


def test_office_answers_which_customer_in_the_channel(setup, monkeypatch):
    import service_changes.parser as parser
    from .parser import Answer
    slack, d = setup
    seen = []

    def office_parse(client, text, channel, ts, alliant, author="", office=False, previous=""):
        seen.append(text)
        known = "fairbanks" in text.lower()
        return ParsedMessage(category=Category.lookup, customer_as_written="Midas", summary="shop towels at Midas",
                             account_number="W1" if known else None,
                             questions_for_driver=[] if known else ["Which Midas store?"])
    monkeypatch.setattr(parser, "parse_message", office_parse)
    monkeypatch.setattr(parser, "answer_lookup", lambda c, q, f, **kw: Answer(answer="200 shop towels weekly", found=True))
    slack.say("D1", "U2", "how many shop towels does midas get")
    d.run_once()
    [ask] = slack.bot_posts("D1", "office_ask")
    assert ask["text"] == "<@U2> Which Midas store?" and "thread_ts" not in ask
    slack.say("D1", "U2", "Fairbanks")
    assert d.run_once()["answered"] == 1
    assert "how many shop towels does midas get" in seen[-1] and "Answer: Fairbanks" in seen[-1]
    [a] = slack.bot_posts("D1", "answer")
    assert a["text"].startswith("<@U2> *W1*") and "200 shop towels weekly" in a["text"]


def test_checkmark_on_a_customer_text_ticket_texts_the_readback(setup, monkeypatch):
    import service_changes.sms as sms
    slack, d = setup
    sent = []
    monkeypatch.setattr(sms, "send_sms", lambda to, body: sent.append((to, body)))
    t = d.post("D1", "*W1* WENDY'S #4412\n➕ *Add 200* shop towels", {
        "kind": "ticket", "src_channel": "sms", "src_ts": "SM1", "readback": "✅ W1 WENDY'S #4412 – 200 shop towels added",
        "driver": "Jane", "driver_id": "", "account": "W1", "msgs": [], "sms_to": "+19075551234"})
    slack.react("D1", t["ts"], "U2", "white_check_mark")
    assert d.run_once()["readback"] == 1
    assert sent == [("+19075551234", "Snow White Linen: All done! W1 WENDY'S #4412 – 200 shop towels added. "
                                      "Sonja entered it for you.\nThanks so much!")]
    assert desk.customer_readback("✅ 5045-1-00000 HOMER GOLF COURSE – 50 bar mops added – from 100 to 150", "Ana Faamita",
                                  []) == ("All done! 50 bar mops added – from 100 to 150 (Homer Golf Course). "
                                          "Ana entered it for you.\nThanks so much!")
    assert "sms" not in slack.msgs  # nothing posted to Slack for it


def test_driver_can_ask_to_add_a_texting_number(setup, monkeypatch):
    import service_changes.parser as parser
    from .parser import Identified
    slack, d = setup
    monkeypatch.setattr(parser, "identify_customer", lambda c, text, customers: Identified(accounts=["W1"]))
    slack.say("C1", "U1", "add 907-555-1234 to wendys")
    slack.say("D1", "U2", "add 907-555-9999 to W1")  # office command: left for sms.py, not read as a question
    d.run_once()
    [card] = slack.bot_posts("D1", "sms_signup")
    assert "*Mike Driver in #route-1-test* asks to set up (907) 555-1234" in card["text"] and "Best match: *W1*" in card["text"]
    assert not slack.bot_posts("D1", "ticket") and not slack.bot_posts("C1", "question")
    assert "sent that to the office" in slack.bot_posts("C1", "answer")[0]["text"]
    assert not slack.bot_posts("D1", "answer") and len(CALLS) == 0


def test_stale_alliant_data_warns_the_office_once_then_daily(setup):
    from datetime import datetime, timedelta, timezone
    slack, d = setup
    now = datetime.now(timezone.utc)
    d.alliant.exported_at = now - timedelta(hours=40)
    try:
        d.run_once()
        [w] = slack.bot_posts("D1", "stale_data")
        assert "Alliant data is 40 hours old" in w["text"] and "Mac" in w["text"]
        d.run_once()
        assert len(slack.bot_posts("D1", "stale_data")) == 1  # not every pass
        d.check_stale(now.timestamp() + 86401)
        assert len(slack.bot_posts("D1", "stale_data")) == 2  # a reminder a day later
        d.alliant.exported_at = now - timedelta(hours=2)  # the feed came back
        d.run_once()
        assert slack.bot_posts("D1", "stale_data")[-1]["text"] == "✅ Alliant data is current again."
        d.run_once()
        assert len(slack.bot_posts("D1", "stale_data")) == 3
        # A restart forgets, but the office channel remembers: no second warning the same day.
        d.alliant.exported_at = now - timedelta(hours=40)
        d.run_once()
        assert len(slack.bot_posts("D1", "stale_data")) == 4
        d2 = desk.Desk(slack, None, ALLIANT, "service-desk-test", ["route-1-test"])
        d2.alliant = d.alliant
        d2.run_once()
        assert len(slack.bot_posts("D1", "stale_data")) == 4
    finally:
        d.alliant.exported_at = None


def test_routes_are_handled_in_parallel_and_each_message_once(monkeypatch):
    import queue
    import threading
    import service_changes.parser as parser

    class TwoRoutes(FakeSlack):
        def __init__(self):
            super().__init__()
            self.msgs["C2"] = []
            self.lock = threading.RLock()

        def say(self, *a, **k):
            with self.lock:
                return super().say(*a, **k)

        def conversations_list(self, **kw):
            r = super().conversations_list()
            r["channels"].append({"name": "route-2-test", "id": "C2", "is_member": True})
            return r

    def slow_parse(*a, **k):  # Claude takes a while to read each message
        time.sleep(0.6)
        return fake_parse(*a, **k)
    monkeypatch.setattr(parser, "parse_message", slow_parse)
    monkeypatch.setattr(parser, "is_reply", fake_is_reply)
    monkeypatch.setattr(desk, "_office_staff", lambda f="office_staff.txt": {"sonja burke"} if f == "office_staff.txt" else {"kirk kosiek"})
    slack = TwoRoutes()
    d = desk.Desk(slack, None, ALLIANT, "service-desk-test", ["route-1-test", "route-2-test"])
    d.listening = True
    slack.say("C1", "U1", "more mats at wendys")
    slack.say("C2", "U1", "more mats at wendys")
    todo, stop = queue.Queue(), threading.Event()
    for item in [("C1", None, 1), ("C2", None, 1), ("C1", None, 1)]:  # C1 announced twice
        todo.put(item)
    t0 = time.time()
    th = threading.Thread(target=d.serve, args=(todo, 4320, 10**9, lambda: None), kwargs={"stop": stop})
    th.start()
    while time.time() - t0 < 5 and not (slack.bot_posts("C1", "question") and slack.bot_posts("C2", "question")):
        time.sleep(0.05)
    took = time.time() - t0
    time.sleep(1)  # let the queued second C1 pass finish
    stop.set()
    th.join(5)
    assert len(slack.bot_posts("C1", "question")) == 1 and len(slack.bot_posts("C2", "question")) == 1
    assert took < 1.1  # both routes read at the same time, not one after the other (2 x 0.6 s)


def test_a_new_request_after_an_answer_is_its_own_request(setup, monkeypatch):
    import service_changes.parser as parser
    from .parser import Answer
    slack, d = setup
    monkeypatch.setattr(parser, "answer_lookup", lambda c, q, f, **kw: Answer(answer="4 3x10 mats", found=True))
    monkeypatch.setattr(parser, "is_reply", lambda *a: pytest.fail("no reply check needed after an answer"))
    slack.say("C1", "U1", "how many mats does wendys get?")
    d.run_once()
    slack.say("C1", "U1", "wendys mats to 6: 6")
    assert d.run_once()["ticket"] == 1
    [t] = slack.bot_posts("D1", "ticket")
    assert "wendys mats to 6" in t["text"] and "how many mats" not in t["text"]  # quotes the new message
    assert "(NEW message, read this one): wendys mats to 6" in CALLS[-1]


def test_combined_lookup_across_a_customers_locations(setup, monkeypatch):
    import service_changes.parser as parser
    from .parser import Answer
    slack, d = setup
    d.alliant = Alliant(customers=[Customer("7192-1-00005", "COSTCO 1342 DELI 63", "1", ALL_DAYS),
                                   Customer("7192-1-00006", "COSTCO 1342 BAKERY 62", "1", ALL_DAYS),
                                   Customer("W1", "WENDY'S #4412", "1", ALL_DAYS)],
                        items={"7192-1-00005": {"TOWEL BAR MOP": 800}, "7192-1-00006": {"TOWEL BAR MOP": 760}})
    seen = {}
    monkeypatch.setattr(parser, "parse_message", lambda *a, **k: ParsedMessage(
        category=Category.lookup, customer_as_written="costco", summary="bar mops at Costco, all departments"))
    monkeypatch.setattr(parser, "answer_lookup", lambda c, q, facts, **kw: (seen.update(facts=facts), Answer(answer="1,560 bar mops", found=True))[1])
    slack.say("C1", "U1", "how many bar mops does costco get, all of them combined")
    assert d.run_once()["answered"] == 1
    assert "COSTCO 1342 DELI 63" in seen["facts"] and "COSTCO 1342 BAKERY 62" in seen["facts"] and "WENDY" not in seen["facts"]
    [a] = slack.bot_posts("C1", "answer")
    assert "*COSTCO (2 accounts)*: 1,560 bar mops" in a["text"] and not slack.bot_posts("D1", "ticket")


def test_one_message_for_two_accounts_makes_two_tickets(setup, monkeypatch):
    import service_changes.parser as parser
    slack, d = setup
    monkeypatch.setattr(parser, "parse_message", lambda *a, **k: ParsedMessage(
        category=Category.item_change, customer_as_written="wendys and safeway", summary="mats at two stores",
        changes=[Change(action=Action.set, item="3x10 mats", quantity=6, account_number="W1"),
                 Change(action=Action.set, item="3x10 mats", quantity=3, account_number="4000-1-01606")]))
    slack.say("C1", "U1", "wendys mats to 6 and safeway bakery mats to 3")
    assert d.run_once()["ticket"] == 1
    t1, t2 = slack.bot_posts("D1", "ticket")
    assert t1["text"].startswith("*W1*") and "4 → *6*" in t1["text"]
    assert t2["text"].startswith("*4000-1-01606*") and "2 → *3*" in t2["text"]
    # Each ✅ sends its own readback.
    slack.react("D1", t2["ts"], "U2", "white_check_mark")
    d.run_once()
    [rb] = slack.bot_posts("C1", "readback")
    assert "4000-1-01606 SAFEWAY 1821 (BAKERY)" in rb["text"] and "W1" not in rb["text"]
    assert d.run_once()["ticket"] == 0  # the request isn't read again


def test_split_by_account_keeps_single_account_messages_whole():
    from .checks import split_by_account
    one = ParsedMessage(category=Category.item_change, account_number="W1", summary="",
                        changes=[Change(action=Action.add, item="mats", quantity=1)])
    assert split_by_account(one) == [one]
    named = ParsedMessage(category=Category.item_change, summary="",
                          changes=[Change(action=Action.add, item="mats", quantity=1, account_number="W1")])
    assert [p.account_number for p in split_by_account(named)] == ["W1"]


def test_going_live_does_not_answer_old_posts(setup, tmp_path, monkeypatch):
    slack, d = setup
    slack.say("C1", "U1", "more mats at wendys")  # posted before the desk watched this channel
    path = str(tmp_path / "first_watched.json")
    later = float(slack.msgs["C1"][-1]["ts"]) + 1
    monkeypatch.setattr(desk.time, "time", lambda: later)
    d.start_from(path)
    assert d.run_once() == NOTHING
    d.first_watched = {}
    d.start_from(path)  # a restart keeps the first time, not the restart time
    assert d.first_watched["C1"] == later


def test_office_is_told_when_claude_cant_be_reached(setup):
    import anthropic
    import httpx
    slack, d = setup
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.BadRequestError("Your credit balance is too low", response=httpx.Response(400, request=req), body=None)
    d.api_trouble(err)
    d.api_trouble(err)  # once, not on every retry
    [w] = slack.bot_posts("D1", "api_trouble")
    assert "out of credit" in w["text"]
    d.api_trouble(ValueError("slack hiccup"))
    assert len(slack.bot_posts("D1", "api_trouble")) == 1


def test_entry_check_flags_tickets_alliant_doesnt_match(setup, monkeypatch):
    import dataclasses
    from datetime import datetime, timedelta, timezone
    slack, d = setup
    monkeypatch.setattr(desk, "VERIFY_HOUR", 0)
    slack.say("C1", "U1", "more mats at wendys")
    d.run_once()
    slack.say("C1", "U1", "6")
    d.run_once()
    [t] = slack.bot_posts("D1", "ticket")
    assert desk.meta(t)["expect"] == [{"item": "MAT CHARCOAL HEATHER 3X10", "matched": True, "wearer": "", "total": 6,
                                       "inventory": False, "say": "MAT CHARCOAL HEATHER 3X10"}]
    slack.say("D1", "U2", "done")
    d.run_once()
    assert desk.meta(slack.find("D1", t["ts"]))["entered_by"] == "Sonja Burke"

    # Next morning's export still shows 4: flagged once, on the ticket and in one summary.
    later = datetime.now(timezone.utc) + timedelta(minutes=1)
    d.alliant = dataclasses.replace(ALLIANT, exported_at=later)
    d.run_once()
    [c] = slack.bot_posts("D1", "entry_check")
    assert "1 ticket" in c["text"] and "W1 WENDY'S #4412" in c["text"] and "entered by Sonja Burke" in c["text"]
    assert "MAT CHARCOAL HEATHER 3X10: expected 6, Alliant shows 4 (inventory)" in c["text"]
    t = slack.find("D1", t["ts"])
    assert desk.meta(t)["verified"] == "flagged" and "Doesn't match Alliant" in t["text"]
    d.verified_feed = None
    d.run_once()
    assert len(slack.bot_posts("D1", "entry_check")) == 1  # each ticket is checked once


def test_entry_check_passes_what_was_entered():
    from .verify import problems
    a = Alliant(items={"W1": {"MAT CHARCOAL HEATHER 3X10": 12, "TOWEL SHOP": 0}},
                autocount={"W1": {"MAT CHARCOAL HEATHER 3X10": 6, "TOWEL SHOP": 0}}, garments={("W1", "7"): {"SHIRT XL": 11}})
    ok = [{"item": "MAT CHARCOAL HEATHER 3X10", "matched": True, "wearer": "", "total": 6, "say": "mats"},
          {"item": "TOWEL SHOP", "matched": True, "wearer": "", "total": 0, "say": "shop towels"},
          {"item": "SHIRT XL", "matched": True, "wearer": "7", "total": 11, "say": "shirts"}]
    assert problems(a, "W1", ok) == []
    bad = [{"item": "bar mops", "matched": False, "wearer": "", "total": 20, "say": "bar mops"},
           {"item": "MAT CHARCOAL HEATHER 3X10", "matched": True, "wearer": "", "total": 0, "say": "mats"},
           {"new_wearer": "Joey Smith", "say": "new wearer Joey Smith"}]
    assert problems(a, "W1", bad) == ["bar mops: not on the account in Alliant (expected 20)",
                                      "MAT CHARCOAL HEATHER 3X10: should be stopped, Alliant still shows 6 (autocount)",
                                      "New wearer Joey Smith isn't on the account in Alliant"]


def test_drivers_ask_about_their_route_and_the_handheld(setup, monkeypatch):
    import service_changes.parser as parser
    from types import SimpleNamespace
    from .parser import Answer
    slack, d = setup
    asked = []

    def parse(client, text, channel, ts, alliant, author="", office=False, previous=""):
        cat = Category.route_lookup if "stops" in text.splitlines()[-1] else Category.howto
        return ParsedMessage(category=cat, summary=text)
    monkeypatch.setattr(parser, "parse_message", parse)
    monkeypatch.setattr(parser, "answer_lookup", lambda c, q, f, **kw: (asked.append((q, f)), Answer(answer="1. Wendy's", found=True))[1])
    d.helper = SimpleNamespace(answer=lambda turns, user: ('Tap "Start Route"', False))
    slack.say("C1", "U1", "what are my stops today?")
    d.run_once()
    [a] = slack.bot_posts("C1", "answer")
    assert a["text"].startswith("<@U1> 1. Wendy's")
    q, facts = asked[0]
    assert q.startswith("(Today is ") and "route 1: 2 customers" in facts
    post = slack.say("C1", "U1", "new: how do I start my route on the handheld?")
    d.run_once()
    howto = slack.bot_posts("C1", "answer")[-1]
    assert howto["text"] == 'Tap "Start Route"' and howto["thread_ts"] == post["ts"]
    assert not slack.bot_posts("D1", "ticket")


def test_account_number_groups_and_totals():
    from types import SimpleNamespace
    from .context import Alliant, Customer, group_facts
    a = Alliant(customers=[Customer("4000-1-00800", "SAFEWAY 1807AS", "2", ["Mon"]),
                           Customer("4000-1-01606", "SAFEWAY 1817", "3", ["Tue"]),
                           Customer("1205-1-00007", "MIDAS 7", "4", ["Thu"])],
                items={"4000-1-00800": {"MAT CONFETTI GREY 3X10": 5, "MAT CHARCOAL HEATHER 4X6": 2, "TOWEL BAR MOP": 100},
                       "4000-1-01606": {"MAT CONFETTI GREY 3X10": 3}},
                autocount={"4000-1-00800": {"MAT CONFETTI GREY 3X10": 5, "MAT CHARCOAL HEATHER 4X6": 2},
                           "4000-1-01606": {"MAT CONFETTI GREY 3X10": 3}},
                sku={("4000-1-00800", "MAT CONFETTI GREY 3X10"): "10-10-02", ("4000-1-01606", "MAT CONFETTI GREY 3X10"): "10-10-02"})
    d = SimpleNamespace(alliant=a)
    group = lambda text, acct=None: desk.Desk.office_group(d, text, SimpleNamespace(account_number=acct, customer_as_written=""))
    assert group("how many mats does account 4000 have on inventory?") == ["4000-1-00800", "4000-1-01606"]
    assert group("how many mats does 4000 have", "4000-1-00800") == ["4000-1-00800", "4000-1-01606"]
    assert group("mats at 4000-1-00800") == []                       # one location
    assert group("mats at Safeway 1807", "4000-1-00800") == []        # a store number, not an account
    facts = group_facts(a, ["4000-1-00800", "4000-1-01606"], "how many mats in all of 4000")
    assert "ALL MAT ITEMS combined: 10 per delivery, inventory 10, 2 different items, at 2 of 2 locations" in facts
    assert "MAT CONFETTI GREY 3X10 (10-10-02): 8 per delivery, inventory 8, at 2 locations" in facts


def test_change_email_to_the_invoice_contact(monkeypatch):
    from types import SimpleNamespace
    from .context import Alliant, Customer
    from . import bird
    sent = []
    monkeypatch.setattr(bird, "send", lambda to, subject, text, in_reply_to="", key="", company="": sent.append((to, subject, text)))
    monkeypatch.delenv("CHANGE_EMAILS", raising=False)
    monkeypatch.setenv("SUB_ACCOUNTS", "")
    d = SimpleNamespace(alliant=Alliant(customers=[Customer("5045-1-00000", "HOMER GOLF COURSE", "5", ["Tue"])],
                                        cards={"5045-1-00000": {"email": "ap@homergolf.com; Owner@HomerGolf.com"}}))
    customer = "All done! bar mops changed from 50 to 60 a week (Homer Golf Course). Donna entered it for you.\nThanks so much!"
    to = desk.Desk.change_email(d, {"src_channel": "text", "account": "5045-1-00000", "src_ts": "S1"}, customer)
    assert to == ["ap@homergolf.com", "owner@homergolf.com"] and len(sent) == 2
    assert "Snow White Linen: a change to your service for Homer Golf Course" == sent[0][1]
    assert "requested by text" in sent[0][2] and "bar mops changed from 50 to 60 a week" in sent[0][2]
    assert "Thanks so much" not in sent[0][2]
    assert desk.Desk.change_email(d, {"src_channel": "C123", "account": "5045-1-00000"}, customer)  # a driver's too
    assert "requested through our team" in sent[-1][2]
    monkeypatch.setenv("STOP_EMAILS_HOLD", "5045")
    assert desk.Desk.change_email(d, {"src_channel": "DS", "account": "5045-1-00000"}, customer) == []  # held
    monkeypatch.delenv("STOP_EMAILS_HOLD")
    monkeypatch.setenv("CHANGE_EMAILS", "customer")
    assert desk.Desk.change_email(d, {"src_channel": "C123", "account": "5045-1-00000"}, customer) == []
    monkeypatch.setenv("CHANGE_EMAILS", "off")
    assert desk.Desk.change_email(d, {"src_channel": "text", "account": "5045-1-00000"}, customer) == []
    monkeypatch.delenv("CHANGE_EMAILS")
    assert desk.Desk.change_email(d, {"src_channel": "email", "account": "5045-1-00000", "email_to": "ap@homergolf.com"},
                                  customer) == ["owner@homergolf.com"]  # the emailer already has the readback


def test_scott_tells_donna_a_change_by_voice(setup, monkeypatch, tmp_path):
    """Any account, by voice: she asks what's unclear, reads it back, and only his "yes" makes the ticket and queues
    it for her workstation; her readback (or her question from the workstation) comes to his private messages."""
    slack, d = setup
    monkeypatch.setenv("DONNA_ALLIANT", "on")
    slack.users["U4KFSQCDQ"] = "Scott Woodland"
    slack.msgs["DS"] = []
    real = slack.chat_postMessage  # a post to a user id lands in their private conversation with the bot (no im:write)
    slack.chat_postMessage = lambda channel, text, **kw: {**real({"U4KFSQCDQ": "DS"}.get(channel, channel), text, **kw),
                                                          "channel": {"U4KFSQCDQ": "DS"}.get(channel, channel)}
    queued = []
    d._jobs = type("J", (), {"add": lambda self, ts, user: queued.append((ts, user))})()
    assert d.voice("more mats at wendys", "c") == "How many 3x10 mats should Wendy's have in total?"
    said = d.voice("6", "c")
    assert "Wendy's #4412: " in said
    assert "from 4 to 6" in said and said.endswith("Want me to put that in?") and not slack.bot_posts("D1", "ticket")
    assert "put it in" not in d.voice("yes", "c") and len(queued) == 1
    [t] = slack.bot_posts("D1", "ticket")
    assert queued == [(t["ts"], "U4KFSQCDQ")] and "Scott, by voice" in t["text"] and "4 → *6*" in t["text"]
    assert desk.meta(t)["src_channel"] == "DS" and desk.meta(t)["driver_id"] == "U4KFSQCDQ"
    assert "You asked me" in slack.msgs["DS"][0]["text"]
    d.send_readback(t, "UBOT", [])  # her workstation entered it
    [rb] = slack.bot_posts("DS", "readback")
    assert "from 4 to 6" in rb["text"]
    # a "no" changes nothing; a question that isn't a change goes on to the usual answers
    d.voice("more mats at wendys: 6", "c2")
    assert d.voice("no", "c2") == "Okay, I won't change anything." and len(queued) == 1
    assert d.owner_change("c3", "how is Bill doing today", None) is None
    # her question from the workstation goes to his private messages, and his typed answer is read with the request
    assert d.ask_requester(t, "6 in total, or 6 more?") == "Scott"
    assert slack.msgs["DS"][-1]["text"] == "Quick check from Donna: 6 in total, or 6 more?"
    reply = d.owner_change("DS", "6", "DS", typed={"ts": "1.0", "user": "U4KFSQCDQ", "channel": "DS"})
    assert reply.endswith("Want me to put that in?") and "Donna asked: 6 in total, or 6 more?" in CALLS[-1]
    assert "MAT CHARCOAL HEATHER 3X10" in CALLS[-1]  # the ticket's exact items come along


def test_bill_by_voice_gets_the_business_not_scotts_briefing(setup, monkeypatch):
    import service_changes.parser as parser
    slack, d = setup
    monkeypatch.setenv("DONNA_ALLIANT", "on")
    slack.users.update({"U4KFSQCDQ": "Scott Woodland", "U9SGPJP0C": "Bill Dubinsky"})
    slack.msgs["DB"] = []
    real = slack.chat_postMessage
    dm = {"U9SGPJP0C": "DB", "U4KFSQCDQ": "DS"}
    slack.msgs["DS"] = []
    slack.chat_postMessage = lambda channel, text, **kw: {**real(dm.get(channel, channel), text, **kw),
                                                          "channel": dm.get(channel, channel)}
    queued, chats = [], []
    d._jobs = type("J", (), {"add": lambda self, ts, user: queued.append((ts, user))})()
    d.pulse = lambda: (_ for _ in ()).throw(AssertionError("Bill never gets the read of Slack and email"))
    d.briefing = lambda: "BRIEF"
    monkeypatch.setattr(parser, "owner_chat", lambda c, turns, about, spoken=False, person="": chats.append(person) or "Sure.")
    assert d.voice("what's the vibe on slack this week", "c", "U9SGPJP0C") == "Sure." and chats == ["Bill Dubinsky"]
    d.voice("more mats at wendys: 6", "c", "U9SGPJP0C")
    d.voice("yes", "c", "U9SGPJP0C")
    [t] = slack.bot_posts("D1", "ticket")
    assert "Bill, by voice" in t["text"] and desk.meta(t)["src_channel"] == "DB" and queued[0][1] == "U9SGPJP0C"
    assert desk.meta(t)["driver_id"] == "U9SGPJP0C"


def test_a_voice_message_is_read_like_a_typed_one(setup, tmp_path):
    """Gloves on: the driver holds the mic in Slack. Donna says what she heard, then it's the usual question and ticket;
    the answer can be a voice message too, and nothing is transcribed twice."""
    slack, d = setup
    d.data_dir = str(tmp_path)
    said = {"F1": "more mats at wendys", "F2": "6"}
    heard = []
    clip = lambda fid: [{"id": fid, "subtype": "slack_audio", "mimetype": "audio/mp4", "url_private_download": "https://x"}]
    slack.say("C1", "U1", "", files=clip("F1"), subtype="file_share")
    d.transcribe_clip = lambda f: None  # ElevenLabs refused (no permission yet): left for the next pass
    assert d.run_once() == NOTHING and not CALLS
    d.transcribe_clip = lambda f: heard.append(f["id"]) or said[f["id"]]
    assert d.run_once()["asked"] == 1
    [h] = slack.bot_posts("C1", "heard")
    assert h["text"] == "<@U1> 🎙️ Heard: _more mats at wendys_" and "more mats at wendys" in CALLS[-1]
    slack.say("C1", "U1", "", files=clip("F2"), subtype="file_share")
    assert d.run_once()["ticket"] == 1 and "Mike Driver: 6" in CALLS[-1]
    assert d.run_once() == NOTHING and heard == ["F1", "F2"]


def test_a_driver_asks_about_an_item_itself(setup, monkeypatch):
    """"How much does a bath blanket weigh?" in a route channel: answered from skus.csv (no prices), not "which customer?"."""
    import service_changes.parser as parser
    slack, d = setup
    monkeypatch.setattr(parser, "parse_message", lambda *a, **k: ParsedMessage(category=Category.lookup, summary="weight"))
    monkeypatch.setattr(parser, "answer_lookup", lambda c, q, facts, asker="": parser.Answer(
        answer="A bath blanket weighs 30 oz, about 1.9 lb.", found="30 oz" in facts))
    d.alliant.skus = {"7-00-02": {"description": "BATH BLANKET", "weight_oz": "30"}}
    slack.say("C1", "U1", "how much does a bath blanket weigh")
    assert d.run_once()["answered"] == 1
    [a] = slack.bot_posts("C1", "answer")
    assert a["text"] == "<@U1> A bath blanket weighs 30 oz, about 1.9 lb."
    d.alliant.skus = {}


def test_her_workstation_question_answered_by_voice(setup, monkeypatch):
    """The workstation asks in Scott's private messages; he answers in the Donna app: the answer finishes that request."""
    slack, d = setup
    monkeypatch.setenv("DONNA_ALLIANT", "on")
    slack.users["U4KFSQCDQ"] = "Scott Woodland"
    slack.msgs["DS"] = []
    t = {"ts": "9.1", "metadata": {"event_type": desk.KIND, "event_payload": {"src_channel": "DS", "src_ts": "8.1",
                                                                              "driver_id": "U4KFSQCDQ", "kind": "ticket"}},
         "attachments": [{"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "> more mats at wendys"}}]}]}
    assert d.ask_requester(t, "How many 3x10 mats in total?") == "Scott"
    d._jobs = type("J", (), {"add": lambda self, ts, user: None})()
    said = d.voice("6", "app-convo", "U4KFSQCDQ")  # answered by voice, not in the private messages
    assert said.endswith("Want me to put that in?") and "Donna asked: How many 3x10 mats in total?" in CALLS[-1]



def test_scotts_texted_change_gets_its_readback_by_text(setup, monkeypatch):
    import service_changes.sms as sms
    slack, d = setup
    sent = []
    monkeypatch.setattr(sms, "send_sms", lambda to, body: sent.append((to, body)))
    t = d.post("D1", "*W1* WENDY'S #4412\n➕ *Add 200* shop towels", {
        "kind": "ticket", "src_channel": "DSCOTT", "src_ts": "1.1", "readback": "✅ W1 WENDY'S #4412 – 200 shop towels added",
        "driver": "Scott", "driver_id": "U4KFSQCDQ", "account": "W1", "msgs": [], "owner_sms": "+19072306513"})
    slack.react("D1", t["ts"], "U2", "white_check_mark")
    assert d.run_once()["readback"] == 1
    assert sent and sent[0][0] == "+19072306513" and sent[0][1].startswith("Donna: ✅ W1 WENDY'S #4412 – 200 shop towels added")
    assert "DSCOTT" not in slack.msgs  # by text only, the way he asked


def test_her_question_keeps_the_tickets_exact_items(setup):
    slack, d = setup
    slack.msgs.setdefault("DS", [])
    t = d.post("D1", "*4000-1-00400*  SAFEWAY 1739AS (P)\n:no_entry: *Stop*  MAT CONFETTI GREY 3X10 `10-10-02` · 5 → *0*\n"
                     ":heavy_minus_sign: *Decrease*  MAT CONFETTI GREY 3X5 `10-10-03` · inventory 8 → *4*\n\n"
                     "> On account 4000-1-00400, stop all the mats. Reduce the inventory by half.",
               {"kind": "ticket", "src_channel": "DS", "src_ts": "1.1", "driver_id": "U4KFSQCDQ", "account": "4000-1-00400"})
    d.ask_requester(t, "Inventory to half, or to zero?")
    text = d.changes["DS"]["text"]
    assert text.startswith("On account 4000-1-00400, stop all the mats.")
    assert "The ticket for it: Stop  MAT CONFETTI GREY 3X10 10-10-02 · 5 → 0; Decrease" in text and "MAT CONFETTI GREY 3X5" in text


def test_all_of_the_safeway_customers_is_one_ticket_per_location(setup, monkeypatch):
    import service_changes.parser as parser
    from .schema import Action, Category, Change, ParsedMessage
    slack, d = setup
    d.alliant = Alliant(
        customers=[Customer("4000-1-00400", "SAFEWAY 1739AS (P)", "4", ["Tue"]), Customer("4000-1-00401", "SAFEWAY 1809", "4", ["Wed"]),
                   Customer("4000-1-00402", "SAFEWAY 548 (S)", "2", ["Mon"]), Customer("5045-1-00000", "HOMER GOLF COURSE", "5", ["Tue"])],
        items={"4000-1-00400": {"MAT CONFETTI GREY 3X10": 10, "MAT CONFETTI GREY 3X5": 8},
               "4000-1-00401": {"MAT CHARCOAL HEATHER 3X5": 4}, "4000-1-00402": {"TOWEL BAR MOP": 40}},
        autocount={"4000-1-00400": {"MAT CONFETTI GREY 3X10": 5, "MAT CONFETTI GREY 3X5": 4},
                   "4000-1-00401": {"MAT CHARCOAL HEATHER 3X5": 2}, "4000-1-00402": {"TOWEL BAR MOP": 40}})
    monkeypatch.setattr(parser, "parse_message", lambda *a, **k: ParsedMessage(
        category=Category.item_change, account_number=None, customer_as_written="all of the Safeway customers", summary="s",
        changes=[Change(action=Action.stop, item="all mats"),
                 Change(action=Action.decrease, item="all mats", inventory=True, fraction=0.5)]))
    said = d.owner_change("k", "Stop all of the mats in all of the Safeway customers and cut their inventory in half.", None,
                          user="U4KFSQCDQ")
    p = d.changes["k"]
    assert [x.account_number for x in p["parts"]] == ["4000-1-00400", "4000-1-00401"]  # 548 has no mats: left out
    assert said.endswith("Want me to put that in?") and "safeway 1739as (p)" in said.lower()
    assert "MAT CONFETTI GREY 3X10 inventory decreased – from 10 to 5" in said
    assert [c.alliant_item for c in p["results"][0].changes] == ["MAT CONFETTI GREY 3X10", "MAT CONFETTI GREY 3X5"] * 2
    from .checks import readback
    assert "from 10 to 5" in readback(p["results"][0]) and "from 4 to 2" in readback(p["results"][1])

    # the same by account number: "all the customers inside account 4000"
    d.changes.clear()
    said = d.owner_change("k2", "It's all the mats in account 4000, all the customers inside account 4000. Stop all the mats "
                          "and cut their inventory in half.", None, user="U4KFSQCDQ")
    assert [x.account_number for x in d.changes["k2"]["parts"]] == ["4000-1-00400", "4000-1-00401"]
    assert said.endswith("Want me to put that in?")


def test_a_redate_goes_to_route_redates_and_the_driver_hears_right_away(setup):
    from .checks import Result
    from .schema import Category, ParsedMessage
    slack, d = setup
    d.channels["route-redates"] = "CRED"
    slack.msgs.setdefault("CRED", [])
    post = slack.say("C1", "U1", "Wendys is closed today, redating to Thursday")
    p = ParsedMessage(category=Category.route_or_schedule, account_number="W1", summary="Wendy's closed; redated to Thursday")
    d.post_ticket("route-1-test", "C1", post, "Mike Driver", p, Result(p, []), [], False, [])
    [r] = [m for m in slack.msgs["CRED"] if desk.meta(m) and desk.meta(m)["kind"] == "redate"]
    assert "Incomplete code: *CL Customer Closed*" in str(r) and "Unapproved" in str(r) and "Approved" in str(r)
    assert "Redate* · Mike Driver" in r["text"] and desk.meta(r)["date"]
    assert not [m for m in slack.msgs.get("D1", []) if desk.meta(m) and desk.meta(m).get("kind") == "ticket"]  # not the desk
    assert any("passed to the office in #route-redates" in m["text"] for m in slack.msgs["C1"])


def test_only_bill_or_scott_can_approve_a_redate_for_payroll(setup):
    from .checks import Result
    from .schema import Category, ParsedMessage
    slack, d = setup
    d.channels["route-redates"] = "CRED"
    slack.msgs.setdefault("CRED", [])
    slack.users["U9SGPJP0C"] = "Bill Dubinsky"
    told = []
    slack.chat_postEphemeral = lambda channel, user, text: told.append((user, text))
    post = slack.say("C1", "U1", "Wendys is closed today, redating to Thursday")
    p = ParsedMessage(category=Category.route_or_schedule, account_number="W1", summary="Wendy's closed; redated to Thursday")
    d.post_ticket("route-1-test", "C1", post, "Mike Driver", p, Result(p, []), [], False, [])
    [r] = [m for m in slack.msgs["CRED"] if desk.meta(m) and desk.meta(m)["kind"] == "redate"]
    tap = lambda user: {"user": {"id": user}, "container": {"channel_id": "CRED", "message_ts": r["ts"]},
                        "message": dict(r), "actions": [{"action_id": desk.REDATE_APPROVE}]}
    assert d.approve_redate(tap("U2")) == "ignored: not Bill or Scott"
    assert told and "Only Bill or Scott" in told[0][1] and desk.meta(r)["kind"] == "redate"
    assert d.approve_redate(tap("U9SGPJP0C")).startswith("approved")
    m = desk.meta(r)
    assert m["kind"] == "redate_approved" and m["approved_by"] == "Bill" and m["approved_at"]
    assert "Approved for payroll · Bill" in r["text"]
    [btns] = [b for b in r["attachments"][0]["blocks"] if b.get("block_id") == "redate"]
    assert [e["text"]["text"] for e in btns["elements"]] == ["Change to Unapproved"]  # one button to change it
    unapprove = dict(tap("U9SGPJP0C"), message=dict(r), actions=[{"action_id": desk.REDATE_UNAPPROVE}])
    assert d.approve_redate(unapprove).startswith("unapproved")
    m = desk.meta(r)
    assert m["kind"] == "redate_unapproved" and m["payroll"] == "unapproved" and m["decided_by"] == "Bill"
    assert "approved_by" not in m and "Unapproved for payroll · Bill" in r["text"] and "no bonus" in r["text"]
    assert r["attachments"][0]["color"] == desk.RED


def test_move_redates_copies_past_ones_from_the_desk_with_an_approve_button(setup, monkeypatch):
    slack, d = setup
    monkeypatch.setenv("REDATE_MOVE_PAUSE", "0")
    d.channels["route-redates"] = "CRED"
    slack.msgs.setdefault("CRED", [])
    old = d.post(d.desk_id, "📣 *FYI: route or schedule*\nBurger King closed, no access\n\n> it was locked\n"
                 "<https://x|#route-1-test> · React ✅ when it's handled",
                 {"kind": "ticket", "driver": "Mike Driver", "driver_id": "U1", "account": "B1", "src_ts": "1761000000.0001"},
                 todo="own")
    d.post(d.desk_id, "📣 *FYI: route or schedule*\nAdd a Monday stop\n<https://x|#route-1-test> · React ✅ when it's handled",
           {"kind": "ticket", "driver": "Mike Driver"}, todo="own")  # not a redate
    assert d.move_redates(31).startswith("Moved 1 redate ")
    [r] = slack.msgs["CRED"]
    assert "Redate* · Mike Driver" in r["text"] and "Burger King closed" in r["text"] and "FYI" not in r["text"]
    assert desk.meta(r)["kind"] == "redate" and desk.meta(r)["moved_from"] == old["ts"]
    assert "Moved to #route-redates" in slack.find(d.desk_id, old["ts"])["text"]
    assert d.move_redates(31).startswith("No redates")  # never twice


def test_old_redates_get_both_buttons(setup, monkeypatch):
    slack, d = setup
    monkeypatch.setenv("REDATE_MOVE_PAUSE", "0")
    d.channels["route-redates"] = "CRED"
    slack.msgs.setdefault("CRED", [])
    old = desk.todo_bar.attachment("🗓️ *Redate* · Mike", button=False, extra=[{"type": "actions", "block_id": "redate",
                                   "elements": [{"type": "button", "action_id": desk.REDATE_APPROVE, "value": "approve",
                                                 "text": {"type": "plain_text", "text": "✅ Approve for payroll"}}]}])
    slack.chat_postMessage("CRED", "", attachments=old, metadata={"event_type": desk.KIND, "event_payload": {"kind": "redate"}})
    assert d.refresh_redate_buttons().startswith("Updated 1 ")
    [btns] = [b for b in slack.msgs["CRED"][0]["attachments"][0]["blocks"] if b.get("block_id") == "redate"]
    assert [e["action_id"] for e in btns["elements"]] == [desk.REDATE_APPROVE, desk.REDATE_UNAPPROVE]
    assert d.refresh_redate_buttons().startswith("Updated 0 ")


def test_a_sku_center_task_from_scott_goes_to_her_alliant_queue_and_reports_back_privately(setup, tmp_path):
    slack, d = setup
    d.data_dir = str(tmp_path)
    slack.users["U4KFSQCDQ"] = "Scott Woodland"
    slack.msgs["DSCOTT"] = []
    text = ("Donna, test ONE SKU in the Alliant SKU center: 2-0413WH (Coat Chef White Buttons). Write down the current "
            "values first. Suggested Service Price 0.570 -> 1.201. Then stop and report to me.")
    ev = slack.say("DSCOTT", "U4KFSQCDQ", text)
    assert d.dm(dict(ev, channel="DSCOTT")).startswith("screen task")
    assert "in my Alliant queue" in slack.msgs["DSCOTT"][-1]["text"]
    job = d.jobs().next()
    assert job["kind"] == "screen_task" and "2-0413WH" in job["ticket"] and job["reply_to"] == "DSCOTT"
    assert d.jobs().result(job["id"], "needs_person", "Suggested Service Price shows 0.610, not 0.570. Nothing changed.") \
        == "screen task needs_person"
    said = slack.msgs["DSCOTT"][-1]["text"]
    assert "Stopped" in said and "0.610" in said
    assert not [m for m in slack.msgs["D1"] if "0.610" in m.get("text", "")]  # never in #service-desk


def test_a_sku_center_task_from_office_staff_is_not_queued(setup, tmp_path):
    slack, d = setup
    d.data_dir = str(tmp_path)
    slack.msgs["DSONJA"] = []
    ev = slack.say("DSONJA", "U2", "Donna, in the Alliant SKU center change 2-0413WH Suggested Service Price to 1.201 please")
    d.dm(dict(ev, channel="DSONJA"))
    assert d.jobs().next() is None


def test_a_sku_center_task_pasted_in_the_donna_app_goes_to_her_queue_and_reports_in_slack(setup, tmp_path):
    slack, d = setup
    d.data_dir = str(tmp_path)
    slack.users["U4KFSQCDQ"] = "Scott Woodland"
    slack.msgs["U4KFSQCDQ"] = []
    said = d.voice("Donna, test ONE SKU in the Alliant SKU center: 2-0413WH (Coat Chef White Buttons). Write down the "
                   "current values first, then stop and report to me.", "app")
    assert "Alliant queue" in said and "Slack" in said
    job = d.jobs().next()
    assert job["kind"] == "screen_task" and job["reply_to"] == "U4KFSQCDQ"
    d.jobs().result(job["id"], "entered", "Before: Suggested 0.570. After: 1.201. Saved and read back.")
    assert "0.570" in slack.msgs["U4KFSQCDQ"][-1]["text"]


def test_a_driver_note_with_nothing_to_enter_goes_to_route_notes(setup):
    from .checks import Result
    from .schema import Category, ParsedMessage
    slack, d = setup
    d.channels["route-notes"] = "CRN"
    slack.msgs.setdefault("CRN", [])
    post = slack.say("C1", "U1", "Pulled the mats at Safeway, asked them to put up wet floor signs")
    p = ParsedMessage(category=Category.operational_issue, account_number="W1", summary="Pulled mats; wet floor signs")
    d.post_ticket("route-1-test", "C1", post, "Mike Driver", p, Result(p, []), [], False, [])
    [n] = [m for m in slack.msgs["CRN"] if desk.meta(m) and desk.meta(m)["kind"] == "route_note"]
    assert "wet floor" in str(n) and "Done" in str(n)
    assert not [m for m in slack.msgs["D1"] if desk.meta(m) and desk.meta(m).get("kind") == "ticket"]
    assert any("#route-notes" in m["text"] for m in slack.msgs["C1"])
    # something to enter still goes to #service-desk
    post2 = slack.say("C1", "U1", "Wendys wants to move to Thursdays from now on")
    p2 = ParsedMessage(category=Category.route_or_schedule, account_number="W1", summary="Move service day to Thursday")
    d.post_ticket("route-1-test", "C1", post2, "Mike Driver", p2, Result(p2, []), [], False, [])
    assert [m for m in slack.msgs["D1"] if desk.meta(m) and desk.meta(m).get("kind") == "ticket"]


def test_a_contact_can_be_added_to_every_location_or_the_ones_picked(setup, monkeypatch):
    import json as _json
    from types import SimpleNamespace
    from . import sms
    slack, d = setup
    monkeypatch.setattr(d, "is_office", lambda u: u == "U2")
    sites = [SimpleNamespace(account=a, name=n, route="1") for a, n in
             (("1950-1-00000", "MATSON NAVIGATION (UNIFORMS)"), ("1950-1-00002", "MATSON NAVIGATION (TOWER)"),
              ("1950-1-00003", "MATSON NAVIGATION (WAREHOUSE)"), ("1205-1-00004", "MIDAS"))]
    monkeypatch.setattr(d.alliant, "customers", sites)
    name = lambda a: next((c.name for c in sites if c.account == a), "")
    btns = sms.link_buttons(["1950-1-00000"], [], name, sms.locations(d.alliant, ["1950-1-00000"]))
    ids = [e["action_id"] for e in btns["elements"]]
    assert "link_all" in ids and "link_pick" in ids and "link_sel" in ids
    pick = next(e for e in btns["elements"] if e["action_id"] == "link_pick")
    assert [o["value"] for o in pick["options"]] == ["1950-1-00000", "1950-1-00002", "1950-1-00003"]  # not Midas
    slack.msgs["NC"] = []
    card = slack.chat_postMessage("NC", "", metadata={"event_type": desk.KIND, "event_payload": {
        "kind": "email_signup", "phone": "ancpayables@matson.com", "accounts": ["1950-1-00000"]}}, attachments=[{"blocks": []}])
    slack.conversations_history = lambda channel, **kw: {"messages": [slack.find(channel, card["ts"])]}
    tap = lambda act, state=None: {"user": {"id": "U2"}, "container": {"channel_id": "NC", "message_ts": card["ts"]},
                                   "actions": [act], **({"state": {"values": state}} if state else {})}
    d.link_contact(tap({"action_id": "link_all", "value": _json.dumps({"all": "1950", "m": 0})}))
    assert desk.meta(slack.find("NC", card["ts"]))["accounts"] == ["1950-1-00000", "1950-1-00002", "1950-1-00003"]
    d.link_contact(tap({"action_id": "link_sel", "value": _json.dumps({"sel": 1, "m": 0})},
                       {"link": {"link_pick": {"selected_options": [{"value": "1950-1-00002"}, {"value": "1950-1-00003"}]}}}))
    assert desk.meta(slack.find("NC", card["ts"]))["accounts"] == ["1950-1-00002", "1950-1-00003"]



def test_a_sub_account_is_never_emailed_at_its_billing_company(tmp_path, monkeypatch):
    from .context import Alliant, Customer, customer_emails
    monkeypatch.delenv("SUB_ACCOUNTS", raising=False)  # default: Safeway 4000 and Costco 7192
    a = Alliant(customers=[Customer("7192-1-00001", "COSTCO 1342 DELI", "2", ["Tue"]), Customer("1205-1-00004", "MIDAS", "1", ["Mon"])],
                cards={"7192-1-00001": {"email": "billing@unifirst.com"}, "1205-1-00004": {"email": "bob@midas.com"}})
    assert customer_emails(a, "7192-1-00001", str(tmp_path)) == []  # not UniFirst's billing
    assert customer_emails(a, "1205-1-00004", str(tmp_path)) == ["bob@midas.com"]
    (tmp_path / "customer_emails.csv").write_text("email,accounts,name\ndeli1342@costco.com,7192-1-00001,Deli manager\n")
    assert customer_emails(a, "7192-1-00001", str(tmp_path)) == ["deli1342@costco.com"]  # the department, once linked



def test_linked_contacts_get_service_emails_before_billing(tmp_path):
    from .context import Alliant, Customer, customer_emails
    a = Alliant(customers=[Customer("1205-1-00004", "MIDAS", "1", ["Mon"])], cards={"1205-1-00004": {"email": "ap@midas.com"}})
    assert customer_emails(a, "1205-1-00004", str(tmp_path)) == ["ap@midas.com"]  # nobody linked: billing
    (tmp_path / "customer_emails.csv").write_text("email,accounts,name\nmanager@midas.com,1205-1-00004;1205-1-00008,Bob\n")
    assert customer_emails(a, "1205-1-00004", str(tmp_path)) == ["manager@midas.com"]  # linked: them, not billing


def test_bill_can_pause_and_resume_donna_but_office_staff_cannot(setup, tmp_path):
    slack, d = setup
    d.data_dir = str(tmp_path)
    slack.msgs["DBILL"], slack.msgs["DSONJA"] = [], []
    ev = slack.say("DSONJA", "U2", "Donna pause")
    assert d.dm(dict(ev, channel="DSONJA")) != "alliant pause"
    assert not d.jobs().load().get("paused")
    ev = slack.say("DBILL", "U9SGPJP0C", "Donna pause")
    assert d.dm(dict(ev, channel="DBILL")) == "alliant pause" and d.jobs().load()["paused"]
    ev = slack.say("DBILL", "U9SGPJP0C", "Donna resume")
    assert d.dm(dict(ev, channel="DBILL")) == "alliant resume" and not d.jobs().load()["paused"]
    ev = slack.say("DBILL", "U9SGPJP0C", "Pause")  # the bare word, as Scott typed it (12/7)
    assert d.dm(dict(ev, channel="DBILL")) == "alliant pause" and d.jobs().load()["paused"]
    ev = slack.say("DBILL", "U9SGPJP0C", "Resume")
    assert d.dm(dict(ev, channel="DBILL")) == "alliant resume" and not d.jobs().load()["paused"]
    assert not d.is_owner("U9SGPJP0C")  # pause/resume/retry only, not Scott's owner mode


def test_customer_messages_buttons_approve_the_persons_new_contacts_card(setup, monkeypatch, tmp_path):
    import json as _json
    from types import SimpleNamespace
    from . import sms, comms
    slack, d = setup
    d.data_dir = str(tmp_path)
    monkeypatch.setenv("SERVICE_DESK_DATA", str(tmp_path))
    monkeypatch.setattr(d, "is_office", lambda u: u == "U2")
    monkeypatch.setattr(d.alliant, "customers", [SimpleNamespace(account="1950-1-00000", name="ACME TIRE", route="2")])
    monkeypatch.setattr(sms, "cards_channel", lambda s, f: "NC")
    slack.msgs["NC"], slack.msgs["CM"] = [], []
    slack.chat_postEphemeral = lambda **kw: None
    card = slack.chat_postMessage("NC", "", metadata={"event_type": desk.KIND, "event_payload": {
        "kind": "email_signup", "phone": "jane@acmetire.com", "accounts": ["1950-1-00000"]}}, attachments=[{"blocks": []}])
    line = slack.chat_postMessage("CM", "📧 *jane@acmetire.com* · not linked to an account yet")
    monkeypatch.setattr(sms, "open_card", lambda s, ch, key: slack.find("NC", card["ts"]) if key == "jane@acmetire.com" else None)
    slack.conversations_history = lambda channel, **kw: {"messages": [slack.find(channel, line["ts"])]}
    tap = lambda uid, act: {"user": {"id": uid}, "container": {"channel_id": "CM", "message_ts": line["ts"]}, "actions": [act]}
    act = {"action_id": "msglink_add1", "value": _json.dumps({"a": "1950-1-00000", "m": 0, "k": "jane@acmetire.com"})}
    assert d.msg_link(tap("U9", act)) == "ignored: not office"
    assert d.msg_link(tap("U2", act)) == "msg link jane@acmetire.com -> 1950-1-00000"
    p = desk.meta(slack.find("NC", card["ts"]))
    assert p["accounts"] == ["1950-1-00000"] and p["approved_by"] == "U2"  # the email desk finishes it from here
    # nobody waiting: an approved card is posted for the desk to finish
    monkeypatch.setattr(sms, "open_card", lambda *a: None)
    act2 = {"action_id": "msglink_add1", "value": _json.dumps({"a": "1950-1-00000", "m": 0, "k": "+19075550100"})}
    d.msg_link(tap("U2", act2))
    new = [m for m in slack.msgs["NC"] if (m.get("metadata") or {}).get("event_payload", {}).get("phone") == "+19075550100"]
    assert new and new[0]["metadata"]["event_payload"]["kind"] == "sms_signup" and new[0]["metadata"]["event_payload"]["approved_by"] == "U2"


def test_stockroom_screen_checks_go_to_her_alliant_queue():
    for text in ("Donna, in Stockroom, open Add/Remove Service Code and Service Code Maintenance, and tell me whether you "
                 "can open both and whether SZ, ST and WR are in the code list. Don't change anything.",
                 "Donna, in Alliant open the Garment inquiry for 5251819 and read me its service codes"):
        assert desk.SCREEN_TASK.search(text), text
    assert not desk.SCREEN_TASK.search("Donna, what's the stockroom saying about Chili's?")


def test_a_driver_question_card_sends_no_change_email(setup, monkeypatch):
    # 11/19: Anchorage Tank got "a change to your service... Ana took care of it." for a driver's question
    slack, d = setup
    emailed = []
    monkeypatch.setattr(d, "change_email", lambda p, customer: emailed.append(p.get("readback")) or [])
    for rb in ("", "➕ 50 shop towels added"):
        t = {"ts": f"9.{len(rb)}", "text": "", "attachments": [{"text": "*2022-1-00000*  ANCHORAGE TANK"}],
             "metadata": {"event_type": desk.KIND, "event_payload": {
                 "kind": "ticket", "src_channel": "C123", "src_ts": "1.1", "readback": rb, "account": "2022-1-00000"}}}
        slack.msgs.setdefault("D1", []).append(t)
        slack.msgs.setdefault("C123", [])
        d.send_readback(t, "UANA", [])
    assert emailed == ["➕ 50 shop towels added"]  # only the real change


def test_donna_retry_since_a_date_or_all_reaches_further_back(setup, tmp_path, monkeypatch):
    slack, d = setup
    d.data_dir = str(tmp_path)
    slack.msgs["DBILL"] = []
    seen = []
    monkeypatch.setattr(d.jobs().__class__, "retry_waiting", lambda self, user, days=3: seen.append(days) or "ok")
    monkeypatch.setattr(d, "uniform", lambda: type("U", (), {"retry_failed": lambda self, u, days=7: []})())
    for text in ("Donna retry", "Donna retry since 11/20", "Retry All"):
        ev = slack.say("DBILL", "U9SGPJP0C", text)
        assert d.dm(dict(ev, channel="DBILL")) == "alliant retry"
    assert seen[0] == 3 and seen[2] == 60
    from datetime import datetime
    from .context import ALASKA
    now = datetime.now(ALASKA)
    start = now.replace(month=11, day=20, hour=0, minute=0, second=0)
    start = start if start <= now else start.replace(year=now.year - 1)
    assert abs(seen[1] - (now - start).total_seconds() / 86400) < 0.1
