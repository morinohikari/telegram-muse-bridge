#!/usr/bin/env python3
"""Offline tests for inline buttons, reactions, reply/forward handling
and opt-in multi-user. No network, no real token, temp dirs only.

Run: python3 tests/test_features.py   (or python3 -m pytest tests/)
"""
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.pop("TELEGRAM_BOT_TOKEN", None)

from bridge.config import Config, ConfigError, validate
from bridge.daemon import ALLOWED_UPDATES, Daemon
from bridge.interactions import (context_instruction,
                                 extract_forward_context,
                                 extract_reply_context,
                                 normalize_inline_keyboard,
                                 parse_reaction_spec, reaction_diff)
from bridge.queue import atomic_write, load_json
from bridge.telegram import TelegramClient

PASS = 0


def check(name, cond):
    global PASS
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        sys.exit(1)
    PASS += 1


def raises_value(fn):
    try:
        fn()
        return False
    except ValueError:
        return True


def raises_config(fn):
    try:
        fn()
        return False
    except ConfigError:
        return True


TMP = Path(tempfile.mkdtemp(prefix="bridge-v2-features-"))
TOKEN = "123456789:" + "A" * 35
OWNER, GUEST, STRANGER = 111, 222, 999

# --- config: multi-user opt-in, default single-user -----------------------
check("single user default ok",
      validate(Config(allowed_user_ids=[OWNER], bot_token=TOKEN)).owner_id
      == OWNER)
check("second user without opt-in rejected", raises_config(
    lambda: validate(Config(allowed_user_ids=[OWNER, GUEST],
                            bot_token=TOKEN))))
multi = validate(Config(allowed_user_ids=[OWNER, GUEST], multi_user=True,
                        bot_token=TOKEN))
check("multi-user opt-in ok, owner is first",
      multi.is_owner(OWNER) and not multi.is_owner(GUEST)
      and multi.user_allowed(GUEST))
check("explicit owner", validate(Config(
    allowed_user_ids=[OWNER, GUEST], multi_user=True, owner_user_id=GUEST,
    bot_token=TOKEN)).is_owner(GUEST))
check("owner outside allowlist rejected", raises_config(lambda: validate(
    Config(allowed_user_ids=[OWNER], owner_user_id=GUEST, bot_token=TOKEN))))
check("duplicate ids rejected", raises_config(lambda: validate(
    Config(allowed_user_ids=[OWNER, OWNER], multi_user=True,
           bot_token=TOKEN))))
check("multi_user must be bool", raises_config(lambda: validate(
    Config(allowed_user_ids=[OWNER], multi_user="yes", bot_token=TOKEN))))
check("callback_ack_text capped", raises_config(lambda: validate(
    Config(allowed_user_ids=[OWNER], bot_token=TOKEN,
           callback_ack_text="x" * 201))))

# --- inline keyboard validation ---------------------------------------------
kb = normalize_inline_keyboard(
    [["Yes", {"text": "No", "callback_data": "no"}],
     {"text": "Site", "url": "https://example.com"},
     [{"text": "App", "web_app": "https://example.com/app"},
      {"text": "Copy", "copy_text": "hello"}]])
check("keyboard shorthand + url + web_app + copy_text",
      kb["inline_keyboard"][0][0] == {"text": "Yes", "callback_data": "Yes"}
      and kb["inline_keyboard"][1][0]["url"] == "https://example.com"
      and kb["inline_keyboard"][2][0]["web_app"]
      == {"url": "https://example.com/app"})
check("keyboard absent/empty", normalize_inline_keyboard(None) is None
      and normalize_inline_keyboard([]) == {"inline_keyboard": []})
check("callback_data 64-byte cap (utf8)", raises_value(
    lambda: normalize_inline_keyboard([[ {"text": "x",
                                          "callback_data": "🗿" * 17}]])))
check("button needs exactly one action", raises_value(
    lambda: normalize_inline_keyboard(
        [[{"text": "x", "callback_data": "a", "url": "https://e.com"}]]))
    and raises_value(lambda: normalize_inline_keyboard([[{"text": "x"}]])))
check("button url scheme checked", raises_value(
    lambda: normalize_inline_keyboard(
        [[{"text": "x", "url": "javascript:alert(1)"}]])))
check("button text required", raises_value(
    lambda: normalize_inline_keyboard([[{"callback_data": "a"}]])))

# --- reaction spec ------------------------------------------------------------
check("reaction emoji", parse_reaction_spec("🗿")
      == {"reaction": [{"type": "emoji", "emoji": "🗿"}], "is_big": False})
check("reaction VS16 variant ok",
      parse_reaction_spec("❤️")["reaction"][0]["emoji"] == "❤️")
check("reaction removal", parse_reaction_spec("")["reaction"] == []
      and parse_reaction_spec({"remove": True})["reaction"] == [])
check("reaction custom + is_big", parse_reaction_spec(
    {"custom_emoji_id": "12345", "is_big": True})
    == {"reaction": [{"type": "custom_emoji", "custom_emoji_id": "12345"}],
        "is_big": True})
check("reaction not in allowed set rejected",
      raises_value(lambda: parse_reaction_spec("🦖")))
check("reaction at most one",
      raises_value(lambda: parse_reaction_spec(["👍", "🔥"])))
check("reaction diff", reaction_diff(
    [{"type": "emoji", "emoji": "👍"}],
    [{"type": "emoji", "emoji": "🔥"},
     {"type": "custom_emoji", "custom_emoji_id": "7"}])
    == {"added": ["🔥", {"custom_emoji_id": "7"}], "removed": ["👍"]})

# --- forward / reply extraction ------------------------------------------------
fwd_channel = {"forward_origin": {
    "type": "channel", "date": 1700000000,
    "chat": {"id": -1001, "type": "channel", "title": "News",
             "username": "news"}, "message_id": 55,
    "author_signature": "admin"}}
fc = extract_forward_context(fwd_channel)
check("forward from channel", fc["type"] == "channel"
      and fc["from_chat"]["username"] == "news" and fc["message_id"] == 55)
check("forward hidden user", extract_forward_context(
    {"forward_origin": {"type": "hidden_user", "date": 1,
                        "sender_user_name": "Secret"}})["from_name"]
    == "Secret")
check("forward legacy fields", extract_forward_context(
    {"forward_from": {"id": 5, "username": "old"}, "forward_date": 9})
    == {"type": "user", "from_user": {"id": 5, "username": "old"},
        "date": 9})
check("not forwarded", extract_forward_context({"text": "hi"}) is None)

reply_msg = {"reply_to_message": {
                 "message_id": 42, "text": "original", "date": 10,
                 "from": {"id": 7, "username": "botty", "is_bot": True},
                 "photo": [{"file_id": "p"}]},
             "quote": {"text": "orig", "position": 0, "is_manual": True}}
rc = extract_reply_context(reply_msg)
check("reply context rich + compat from", rc["message_id"] == 42
      and rc["from"] == "botty" and rc["from_user"]["is_bot"]
      and rc["media_kinds"] == ["photo"] and rc["quote"]["text"] == "orig")
check("external reply", extract_reply_context(
    {"external_reply": {"origin": {"type": "channel", "date": 1,
                                   "chat": {"id": -1, "type": "channel"}},
                        "message_id": 3}})["external"]["message_id"] == 3)
check("no reply context", extract_reply_context({"text": "hi"}) is None)
check("context instruction mentions forward",
      "FORWARDED" in context_instruction(fc, rc))

# --- telegram client payloads (mock transport) ----------------------------------
sent_payloads = []


class FakeResp:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def capture_opener(req, timeout=None):
    body = req.data or b""
    try:
        sent_payloads.append((req.full_url.rsplit("/", 1)[-1],
                              json.loads(body)))
    except Exception:
        sent_payloads.append((req.full_url.rsplit("/", 1)[-1], body))
    return FakeResp({"ok": True, "result": {"message_id": 1}})


client = TelegramClient(TOKEN, opener=capture_opener, sleep=lambda s: None)
client.send_message(OWNER, "pick", reply_markup=kb)
client.set_message_reaction(OWNER, 42, [{"type": "emoji", "emoji": "👍"}],
                            is_big=True)
client.answer_callback_query("cb1", text="ok")
client.edit_message_text(OWNER, 42, "edited", reply_markup=kb)
client.edit_message_reply_markup(OWNER, 42)
check("client sendMessage carries keyboard",
      sent_payloads[0][1]["reply_markup"] == kb)
check("client setMessageReaction payload",
      sent_payloads[1][0] == "setMessageReaction"
      and sent_payloads[1][1]["is_big"] is True)
check("client answerCallbackQuery payload",
      sent_payloads[2][1] == {"callback_query_id": "cb1", "text": "ok",
                              "show_alert": False})
check("client edit payloads",
      sent_payloads[3][0] == "editMessageText"
      and sent_payloads[4][1]["reply_markup"] == {"inline_keyboard": []})
check("allowed_updates include reactions",
      "message_reaction" in ALLOWED_UPDATES
      and "callback_query" in ALLOWED_UPDATES)

# --- daemon with mock client -----------------------------------------------------
sent = []


class MockClient:
    def call(self, method, payload=None, timeout=35, multipart=None,
             retries=None):
        sent.append((method, payload))
        return {"ok": True, "result": {"message_id": 7}}

    def send_message(self, chat_id, text, thread=None, reply_to=None,
                     parse_mode=None, reply_markup=None):
        sent.append(("sendMessage", {"chat_id": chat_id, "text": text,
                                     "reply_to": reply_to,
                                     "reply_markup": reply_markup}))
        return {"ok": True, "result": {"message_id": 7}}

    def send_chat_action(self, chat_id, action="typing", thread=None):
        sent.append(("sendChatAction", {"chat_id": chat_id}))
        return {"ok": True}

    def send_file(self, chat_id, kind, path, caption=None, thread=None,
                  reply_markup=None):
        sent.append(("sendFile", {"chat_id": chat_id, "kind": kind,
                                  "reply_markup": reply_markup}))
        return {"ok": True, "result": {"message_id": 8}}

    def answer_callback_query(self, callback_id, text=None, show_alert=False):
        sent.append(("answerCallbackQuery",
                     {"callback_query_id": callback_id, "text": text}))
        return {"ok": True}

    def set_message_reaction(self, chat_id, message_id, reaction,
                             is_big=False):
        sent.append(("setMessageReaction",
                     {"chat_id": chat_id, "message_id": message_id,
                      "reaction": reaction}))
        return {"ok": True}

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None,
                          parse_mode=None):
        sent.append(("editMessageText",
                     {"chat_id": chat_id, "message_id": message_id,
                      "text": text, "reply_markup": reply_markup}))
        return {"ok": True, "result": {"message_id": message_id}}

    def edit_message_reply_markup(self, chat_id, message_id,
                                  reply_markup=None):
        sent.append(("editMessageReplyMarkup",
                     {"chat_id": chat_id, "message_id": message_id,
                      "reply_markup": reply_markup}))
        return {"ok": True}


def make_daemon(name, **over):
    cfg = Config(allowed_user_ids=[OWNER], bot_token=TOKEN, base_dir=TMP,
                 queue_dir=f"./{name}", attachment_root="outbox",
                 thinking_text="", **over)
    return Daemon(cfg, client=MockClient())


def queued(daemon):
    return [load_json(p) for p in daemon.queue.pending_requests()]


d = make_daemon("q1", callback_ack_text="got it")
# reply-to + forward context land on the request
d.handle_message({"chat": {"id": OWNER, "type": "private"},
                  "from": {"id": OWNER, "username": "mori"},
                  "message_id": 10, "text": "look at this",
                  **fwd_channel, **reply_msg})
req = queued(d)[0]
check("request forward+reply context", req["is_forwarded"]
      and req["forward"]["from_chat"]["username"] == "news"
      and req["reply_to"]["message_id"] == 42 and req["is_owner"]
      and "FORWARDED" in req["instruction"])
# forwarded command is queued, never executed
sent.clear()
d.handle_message({"chat": {"id": OWNER}, "from": {"id": OWNER},
                  "message_id": 11, "text": "/status", **fwd_channel})
check("forwarded /status not executed",
      len(queued(d)) == 2
      and not any("Bridge OK" in str(p) for _, p in sent))
# inline keyboard on reply delivery (last chunk), quote-reply
sent.clear()
atomic_write(d.queue.reply_path(req["id"]),
             {"text": "pick one", "quote_reply": True,
              "inline_keyboard": [[{"text": "Yes", "callback_data": "yes"}]]})
d.deliver_file(d.queue.reply_path(req["id"]), is_reply=True)
msg = [p for m, p in sent if m == "sendMessage"][0]
check("reply carries keyboard + quote",
      msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "yes"
      and msg["reply_to"] == 10)
# reaction-only reply targets the request message
req2 = queued(d)[0]
sent.clear()
atomic_write(d.queue.reply_path(req2["id"]), {"reaction": "👍"})
d.deliver_file(d.queue.reply_path(req2["id"]), is_reply=True)
check("reaction-only reply delivered",
      ("setMessageReaction",
       {"chat_id": OWNER, "message_id": 11,
        "reaction": [{"type": "emoji", "emoji": "👍"}]}) in sent
      and not d.queue.request_path(req2["id"]).exists())
# invalid keyboard parked immediately, not retried
bad = d.queue.dir / "outbound" / f"{uuid.uuid4()}.json"
atomic_write(bad, {"chat_id": OWNER, "text": "x",
                   "inline_keyboard": [[{"text": "x", "url": "ftp://no"}]]})
d.deliver_file(bad, is_reply=False)
check("invalid keyboard parked at once",
      (d.queue.dir / "failed" / bad.name).exists())
# edit delivery (button flow: replace text + drop keyboard)
sent.clear()
edit = d.queue.dir / "outbound" / f"{uuid.uuid4()}.json"
atomic_write(edit, {"chat_id": OWNER, "edit_message_id": 7,
                    "text": "done ✅", "inline_keyboard": []})
d.deliver_file(edit, is_reply=False)
check("edit delivery", sent[0][0] == "editMessageText"
      and sent[0][1]["reply_markup"] == {"inline_keyboard": []})
# callback tap: ack with configured text, enriched request queued
sent.clear()
d.handle_update({"update_id": 1, "callback_query": {
    "id": "cb9", "from": {"id": OWNER, "username": "mori"}, "data": "yes",
    "message": {"message_id": 7, "text": "pick one",
                "chat": {"id": OWNER}}}})
cb_req = queued(d)[-1]
check("callback acked + queued enriched",
      ("answerCallbackQuery",
       {"callback_query_id": "cb9", "text": "got it"}) in sent
      and cb_req["kind"] == "callback_query" and cb_req["text"] == "yes"
      and cb_req["callback"]["message_text"] == "pick one")
# stranger callback: silent ack, no work queued
n_before = len(queued(d))
d.handle_update({"update_id": 2, "callback_query": {
    "id": "cbX", "from": {"id": STRANGER}, "data": "yes",
    "message": {"message_id": 7, "chat": {"id": STRANGER}}}})
check("stranger callback not queued", len(queued(d)) == n_before)
# reaction inbound: queued lightweight (no typing), diff recorded
sent.clear()
d.handle_update({"update_id": 3, "message_reaction": {
    "chat": {"id": OWNER}, "user": {"id": OWNER, "username": "mori"},
    "date": 5, "message_id": 7,
    "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "❤️"}]}})
r_req = queued(d)[-1]
check("reaction queued with diff, no typing",
      r_req["kind"] == "message_reaction" and r_req["text"] == "❤️"
      and r_req["reaction"]["added"] == ["❤️"]
      and not any(m == "sendChatAction" for m, _ in sent))
# stranger + anonymous reactions ignored; count updates never queue
n_before = len(queued(d))
d.handle_update({"update_id": 4, "message_reaction": {
    "chat": {"id": STRANGER}, "user": {"id": STRANGER}, "message_id": 7,
    "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}]}})
d.handle_update({"update_id": 5, "message_reaction": {
    "chat": {"id": -100}, "actor_chat": {"id": -100}, "message_id": 7,
    "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}]}})
d.handle_update({"update_id": 6, "message_reaction_count": {
    "chat": {"id": -100}, "message_id": 7, "reactions": []}})
check("stranger/anon/count reactions not queued",
      len(queued(d)) == n_before)
# queue_reactions=false: logged only
d2 = make_daemon("q2", queue_reactions=False)
d2.handle_update({"update_id": 1, "message_reaction": {
    "chat": {"id": OWNER}, "user": {"id": OWNER}, "message_id": 7,
    "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}]}})
check("queue_reactions=false queues nothing", queued(d2) == [])

# --- multi-user daemon behaviour --------------------------------------------------
dm = Daemon(Config(allowed_user_ids=[OWNER, GUEST], multi_user=True,
                   allowed_chat_ids=[-100], bot_token=TOKEN, base_dir=TMP,
                   queue_dir="./q3", attachment_root="outbox",
                   thinking_text=""), client=MockClient())
dm.handle_message({"chat": {"id": GUEST, "type": "private"},
                   "from": {"id": GUEST, "username": "guest"},
                   "message_id": 1, "text": "hi from guest"})
g_req = queued(dm)[0]
check("guest private message queued, not owner",
      g_req["user_id"] == GUEST and g_req["is_owner"] is False)
sent.clear()
dm.handle_message({"chat": {"id": GUEST}, "from": {"id": GUEST},
                   "message_id": 2, "text": "/status"})
check("guest /status denied", any("owner-only" in str(p) for _, p in sent)
      and len(queued(dm)) == 1)
# group chat: guest /cancel removes only guest's, owner /cancel clears chat
dm.handle_message({"chat": {"id": -100, "type": "supergroup"},
                   "from": {"id": OWNER}, "message_id": 3, "text": "owner job"})
dm.handle_message({"chat": {"id": -100, "type": "supergroup"},
                   "from": {"id": GUEST}, "message_id": 4, "text": "guest job"})
dm.handle_message({"chat": {"id": -100, "type": "supergroup"},
                   "from": {"id": GUEST}, "message_id": 5, "text": "/cancel"})
texts = [r["text"] for r in queued(dm)]
check("guest cancel scoped to own", "guest job" not in texts
      and "owner job" in texts)
dm.handle_message({"chat": {"id": -100, "type": "supergroup"},
                   "from": {"id": OWNER}, "message_id": 6, "text": "/cancel"})
check("owner cancel clears chat",
      [r["text"] for r in queued(dm)] == ["hi from guest"])
# guest in a non-allowed group is ignored even though user is allowed
dm.handle_message({"chat": {"id": -200, "type": "supergroup"},
                   "from": {"id": GUEST}, "message_id": 7, "text": "spam"})
check("guest in non-allowed chat ignored", len(queued(dm)) == 1)

# --- voice reply to voice -------------------------------------------------
def test_voice_reply():
    from bridge.tts import clean_for_speech, detect_lang, wants_voice_reply
    assert wants_voice_reply({"input_kinds": ["voice"]}, {}, True)
    assert wants_voice_reply({"media": {"kind": "audio"}}, {}, True)
    assert not wants_voice_reply({"input_kinds": ["photo"]}, {}, True)
    assert not wants_voice_reply({"input_kinds": ["voice"]}, {}, False)
    assert not wants_voice_reply({"input_kinds": ["voice"]},
                                 {"voice": False}, True)
    assert wants_voice_reply({"input_kinds": []}, {"voice": True}, False)
    assert clean_for_speech("**سلام** `کد` https://x.y 🗿") == "سلام کد"
    assert detect_lang("سلام") == "fa" and detect_lang("hi") == "en"
    print("voice-reply checks ok")
test_voice_reply()


def test_voice_presets_and_prefs(tmp_path=None):
    from bridge.tts import VOICE_PRESETS
    from bridge.voice_prefs import VoicePrefs
    assert {"male", "female", "cute", "anime", "cinematic",
            "narrator"} <= set(VOICE_PRESETS)
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        prefs = VoicePrefs(Path(d) / "voice_prefs.json")
        assert prefs.get(1) == "male"
        assert prefs.set(1, "anime") and prefs.get(1) == "anime"
        assert not prefs.set(1, "nope") and prefs.get(1) == "anime"
        assert prefs.get(2) == "male"  # per-user isolation

test_voice_presets_and_prefs()
print(f"ALL PASS ({PASS} checks)")
