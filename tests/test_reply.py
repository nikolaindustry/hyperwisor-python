"""Every command replies.

This client answered nothing. A command arrived, the handler ran, and the
platform learned whether the frame had been delivered -- never whether the
machine did the thing. Survivable for a person, who can look at the pump; not
survivable for a rule, and the single reason an AI cannot operate hardware
through this platform.

Contract: Hyperwisor-v4/docs/signals-v1-spec.md section 4.

These drive the dispatcher directly with the frames a relay would deliver, and
capture what would have gone back out. No socket, no relay, no network.
"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hyperwisor.client import Device          # noqa: E402


def make_client():
    """A client with its sends captured instead of written to a socket."""
    tmp = tempfile.mkdtemp()
    c = Device(
        device_id="dev-R",
        key_file=str(Path(tmp) / "k.pem"),
        config_file=str(Path(tmp) / "c.json"),
    )
    sent = []

    async def capture(obj):
        sent.append(obj)

    c._send = capture
    return c, sent


def deliver(client, payload, frm="alice"):
    """Hand the client one inbound frame, the way the relay would."""
    asyncio.run(client._handle(json.dumps({"from": frm, "payload": payload})))


def a_command(name, action="SET_STATE", params=None, rid=None):
    p = {"commands": [{"command": name, "actions": [{"action": action, "params": params or {}}]}]}
    if rid:
        p["id"] = rid
    return p


def replies(sent):
    return [m for m in sent if m.get("payload", {}).get("result")]


class ReplyContract(unittest.TestCase):

    def test_a_command_with_an_id_is_answered(self):
        c, sent = make_client()
        c.command("PUMP")(lambda frm, params: None)
        deliver(c, a_command("PUMP", rid="c_001"))

        r = replies(sent)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["payload"]["id"], "c_001")
        self.assertEqual(r[0]["payload"]["hyperwisor"], "1")
        self.assertEqual(r[0]["targetId"], "alice")

    def test_an_answer_nobody_wrote_is_marked_automatic(self):
        """R1 says silence is impossible. It does not say pretend to confirm.

        An automatic ack attests that the device received the command and did
        not object. That is a different fact from the device reporting its
        state, and a caller must be able to tell them apart."""
        c, sent = make_client()
        c.command("PUMP")(lambda frm, params: None)
        deliver(c, a_command("PUMP", rid="c_002"))

        body = replies(sent)[0]["payload"]
        self.assertEqual(body["result"], "ok")
        self.assertTrue(body["auto"])
        self.assertNotIn("state", body)

    def test_a_handler_that_answers_is_not_overridden(self):
        c, sent = make_client()
        c.command("PUMP")(lambda frm, params: c.reply_ok({"pump": "ON"}))
        deliver(c, a_command("PUMP", params={"state": "ON"}, rid="c_003"))

        r = replies(sent)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["payload"]["state"], {"pump": "ON"})
        self.assertNotIn("auto", r[0]["payload"])

    def test_the_first_answer_wins(self):
        """Two replies to one id is worse than none: the caller resolves on
        the first and the second arrives as an unsolicited frame."""
        c, sent = make_client()

        def handler(frm, params):
            c.reply_ok({"pump": "ON"})
            c.reply_error("too_late", "should never be sent")

        c.command("PUMP")(handler)
        deliver(c, a_command("PUMP", rid="c_004"))

        r = replies(sent)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["payload"]["result"], "ok")

    def test_a_refusal_carries_a_reason_a_person_can_read(self):
        c, sent = make_client()
        c.command("PUMP")(lambda frm, params: c.reply_error("refused", "dry-run lock is set"))
        deliver(c, a_command("PUMP", rid="c_005"))

        body = replies(sent)[0]["payload"]
        self.assertEqual(body["result"], "error")
        self.assertEqual(body["code"], "refused")
        self.assertEqual(body["reason"], "dry-run lock is set")

    def test_work_that_takes_time_says_so(self):
        """Without `accepted` the caller times out, assumes failure and
        retries -- which on a pump means starting it twice."""
        c, sent = make_client()
        c.command("FILL")(lambda frm, params: c.reply_accepted("fill_91c", 900))
        deliver(c, a_command("FILL", rid="c_006"))

        body = replies(sent)[0]["payload"]
        self.assertEqual(body["result"], "accepted")
        self.assertEqual(body["handle"], "fill_91c")
        self.assertEqual(body["eta_s"], 900)

    def test_a_handler_that_raises_says_so_rather_than_going_quiet(self):
        c, sent = make_client()

        def boom(frm, params):
            raise ValueError("the valve is jammed")

        c.command("PUMP")(boom)
        deliver(c, a_command("PUMP", rid="c_007"))

        body = replies(sent)[0]["payload"]
        self.assertEqual(body["result"], "error")
        self.assertEqual(body["code"], "handler_failed")
        self.assertIn("valve is jammed", body["reason"])

    def test_a_command_with_no_id_is_answered_with_nothing(self):
        """Backward compatibility, and it runs both ways: an older caller sets
        no id, so there is nothing to correlate a reply with."""
        c, sent = make_client()
        ran = []
        c.command("PUMP")(lambda frm, params: ran.append(True))
        deliver(c, a_command("PUMP"))

        self.assertEqual(ran, [True])       # it did handle it
        self.assertEqual(replies(sent), [])

    def test_an_unknown_command_is_still_answered(self):
        """Nothing is registered for it, so nothing ran -- but the caller is
        still owed an answer rather than a ten-second wait."""
        c, sent = make_client()
        deliver(c, a_command("NOT_A_COMMAND", rid="c_008"))

        r = replies(sent)
        self.assertEqual(len(r), 1)
        self.assertTrue(r[0]["payload"]["auto"])

    def test_the_id_does_not_reach_the_handler_as_a_command(self):
        c, sent = make_client()
        seen = []
        c.command("PUMP")(lambda frm, params: seen.append(params))
        deliver(c, a_command("PUMP", params={"state": "ON"}, rid="c_009"))

        self.assertEqual(seen, [{"state": "ON"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
