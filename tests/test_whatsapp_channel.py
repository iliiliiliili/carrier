"""WhatsApp channel tests: ask/answer flow, inbound routing, send, status.

Uses a fake worker supervisor (records RPC calls) so no Node/Baileys process
is needed.
"""

from __future__ import annotations

import asyncio

import pytest

from carrier.channels.whatsapp import WhatsAppChannel


class FakeWorkers:
    def __init__(self, status=None):
        self.calls = []
        self._status = status or {"logged_in": True, "me": "123@s.whatsapp.net"}

    async def call_async(self, kind, method, params=None, **kw):
        self.calls.append((kind, method, params))
        if method == "status":
            return self._status
        if method == "send":
            return {"sent": True, "to": params.get("to")}
        if method == "login":
            return {"note": "qr printed", "qr": "FAKEQR"}
        if method == "logout":
            return {"logged_out": True}
        if method == "read":
            return {"read": True, "jid": params.get("jid"),
                    "msg_id": params.get("msg_id")}
        raise AssertionError(f"unexpected method {method}")


def test_send_uses_target():
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")
    asyncio.run(ch.send("hello"))
def test_send_routes_to_current_sender_when_set():
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")
    ch.current_sender = "+491609998887"
    asyncio.run(ch.send("hello"))
    # routes to the active sender, not the owner's target
    assert ("whatsapp", "send", {"to": "+491609998887", "text": "hello"}) in w.calls


def test_send_falls_back_to_target_when_no_current_sender():
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")
    ch.current_sender = ""
    asyncio.run(ch.send("hello"))
    assert ("whatsapp", "send", {"to": "+15551234567", "text": "hello"}) in w.calls
    assert ("whatsapp", "send", {"to": "+15551234567", "text": "hello"}) in w.calls


def test_mark_read_calls_worker():
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")
    asyncio.run(ch.mark_read("491609998887@s.whatsapp.net", "MSGID123"))
    assert ("whatsapp", "read",
            {"jid": "491609998887@s.whatsapp.net", "msg_id": "MSGID123"}) in w.calls


def test_mark_read_noop_when_missing():
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")
    # missing jid or msg_id -> no RPC at all (best-effort, never errors)
    asyncio.run(ch.mark_read("", "MSGID"))
    asyncio.run(ch.mark_read("jid", ""))
    assert not any(m == "read" for _, m, _ in w.calls)


def test_send_requires_target():
    ch = WhatsAppChannel(FakeWorkers(), target="")
    with pytest.raises(RuntimeError):
        asyncio.run(ch.send("hello"))


def test_ask_blocks_until_inbound_reply():
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")

    async def scenario():
        q = {"header": "confirm", "action": "run rm -rf", "options": ["Yes", "No"]}
        task = asyncio.create_task(ch.ask(q, "q1"))
        # the question was sent to the phone
        await asyncio.sleep(0)
        assert any(m == "send" for _, m, _ in w.calls)
        # user replies "Yes" -> resolves the pending question
        handled, _, _ = ch.route_inbound("Yes", {})
        assert handled is True
        return await task

    assert asyncio.run(scenario()) == "Yes"


def test_ask_number_reply_maps_to_option():
    """A WhatsApp reply of '1'/'2' (or yes/no) must resolve to the option it
    refers to, not be treated as free text routed to the model."""
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")
    opts = ["Yes — allow this once", "No — refuse", "Always allow this scope"]

    async def scenario(reply, expected):
        q = {"header": "permission check", "action": "run", "options": opts}
        task = asyncio.create_task(ch.ask(q, "q1"))
        await asyncio.sleep(0)
        handled, _, _ = ch.route_inbound(reply, {})
        assert handled is True
        return await task

    assert asyncio.run(scenario("1", None)) == opts[0]
    assert asyncio.run(scenario("2", None)) == opts[1]
    assert asyncio.run(scenario("3", None)) == opts[2]
    assert asyncio.run(scenario("yes", None)) == opts[0]
    assert asyncio.run(scenario("no", None)) == opts[1]
    # free text that is not a number/yes/no passes through verbatim
    assert asyncio.run(scenario("please explain first", None)) == "please explain first"


def test_route_inbound_fresh_task_when_no_question():
    ch = WhatsAppChannel(FakeWorkers(), target="+15551234567")
    # no pending question -> this is a fresh task (caller starts a run)
    handled, _, task_text = ch.route_inbound("do the thing", {})
    assert handled is False
    assert task_text == "do the thing"


def test_status_and_login():
    w = FakeWorkers(status={"logged_in": False, "me": None})
    ch = WhatsAppChannel(w, target="+15551234567")
    st = asyncio.run(ch.status())
    assert st["logged_in"] is False
    lg = asyncio.run(ch.login())
    assert lg["qr"] == "FAKEQR"


def test_logout():
    w = FakeWorkers()
    ch = WhatsAppChannel(w, target="+15551234567")
    out = asyncio.run(ch.logout())
    assert out == {"logged_out": True}


# -- access-password gate ----------------------------------------------------

def test_password_gate_unknown_sender_rejected():
    ch = WhatsAppChannel(FakeWorkers(), target="+15551234567", password="sesame")
    # unknown sender, no password -> rejected, caller should send the reply
    handled, reply, _ = ch.route_inbound("hello", {}, sender="+491601234567")
    assert handled is True
    assert "not authorized" in reply


def test_password_gate_unknown_sender_with_password_authorized():
    ch = WhatsAppChannel(FakeWorkers(), target="+15551234567", password="sesame")
    # first message carries the password -> authorized, password stripped
    handled, reply, task_text = ch.route_inbound("sesame, do the thing", {}, sender="+491601234567")
    assert handled is False  # fresh task, not a gate reply
    assert "sesame" not in task_text
    # subsequent message from same sender goes through without password
    handled2, _, _ = ch.route_inbound("do more", {}, sender="+491601234567")
    assert handled2 is False


def test_password_gate_owner_always_authorized():
    ch = WhatsAppChannel(FakeWorkers(), target="+15551234567", password="sesame")
    # the owner's own number is pre-authorized (no password needed)
    handled, _, _ = ch.route_inbound("hello", {}, sender="+15551234567")
    assert handled is False


def test_password_gate_disabled_when_no_password():
    ch = WhatsAppChannel(FakeWorkers(), target="+15551234567")
    # no password configured -> open channel, anyone authorized
    handled, _, _ = ch.route_inbound("hello", {}, sender="+491601234567")
    assert handled is False


def test_norm_sender_variants():
    ch = WhatsAppChannel(FakeWorkers(), target="+15551234567", password="sesame")
    assert ch._norm_sender("+15551234567") == "15551234567"
    assert ch._norm_sender("15551234567@s.whatsapp.net") == "15551234567"
    assert ch._norm_sender("+1 555 123 4567") == "15551234567"
