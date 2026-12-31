#!/usr/bin/env python3
"""Offline tests: no network, no real token, temp dirs only.

Run: python3 tests/test_bridge.py   (or python3 -m pytest tests/)
"""
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.pop("TELEGRAM_BOT_TOKEN", None)

from bridge.config import Config, ConfigError, load_config, validate
from bridge.daemon import Daemon
from bridge.queue import FileQueue, atomic_write, load_json
from bridge.telegram import TelegramClient, build_file_url, build_url, scrub
from bridge.textutil import rtl_wrap, split_text, truncate_caption, utf16_len

PASS = 0


def check(name, cond):
    global PASS
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        sys.exit(1)
    PASS += 1


def raises(fn):
    try:
        fn()
        return False
    except ConfigError:
        return True


TMP = Path(tempfile.mkdtemp(prefix="bridge-v2-test-"))
TOKEN = "123456789:" + "A" * 35
SURROGATE = "hsurr:example:placeholder"

# --- surrogate URL building (the v1 patch, now first-class) -------------
check("raw token url", build_url(TOKEN, "getMe")
      == f"https://api.telegram.org/bot{TOKEN}/getMe")
check("surrogate url unquoted segment",
      build_url(SURROGATE, "getUpdates")
      == f"https://api.telegram.org/bot{SURROGATE}/getUpdates")
check("surrogate file url",
      build_file_url(SURROGATE, "photos/x.jpg")
      == f"https://api.telegram.org/file/bot{SURROGATE}/photos/x.jpg")
check("scrub surrogate", SURROGATE not in scrub(f"err bot{SURROGATE}/getMe", SURROGATE))
check("scrub raw token", TOKEN not in scrub(f"token={TOKEN}", TOKEN))

# --- config ---------------------------------------------------------------
cfg_file = TMP / "config.json"
cfg_file.write_text(json.dumps({"allowed_user_ids": [111], "bot_token": SURROGATE,
                                "rich_rtl": True}))
cfg = load_config(cfg_file)
check("surrogate config loads", cfg.bot_token == SURROGATE and cfg.rich_rtl)
check("placeholder rejected", raises(
    lambda: validate(Config(allowed_user_ids=[1], bot_token="PUT_YOUR_TOKEN"))))
check("empty allowlist rejected", raises(
    lambda: validate(Config(allowed_user_ids=[], bot_token=TOKEN))))
check("string id rejected", raises(
    lambda: validate(Config(allowed_user_ids=["111"], bot_token=TOKEN))))
check("chat allowlist", cfg.chat_allowed(111) and not cfg.chat_allowed(999)
      and not cfg.chat_allowed("111"))

# --- text splitting / RTL ---------------------------------------------------
check("short text one chunk", split_text("hello") == ["hello"])
long_fa = "سلام دنیا، این یک متن طولانی است. " * 400
chunks = split_text(long_fa)
check("long fa splits within limit",
      len(chunks) > 1 and all(utf16_len(c) <= 3900 for c in chunks))
check("emoji utf16 limit",
      all(utf16_len(c) <= 100 for c in split_text("😀" * 500, limit=100)))
check("no text lost", "".join(split_text("a b " * 3000)).replace(" ", "")
      == ("a b " * 3000).replace(" ", "").replace("\n", ""))
check("caption truncated", utf16_len(truncate_caption("x" * 3000)) <= 1024)
check("rtl wrap fa", rtl_wrap("سلام").startswith("‏"))
check("rtl wrap leaves latin", rtl_wrap("hello") == "hello")

# --- queue: atomic, claims, stale recovery, dedupe state, cancel ------------
q = FileQueue(TMP / "queue")
rid = str(uuid.uuid4())
q.put_request({"id": rid, "chat_id": 111, "text": "hi"})
check("request on disk", load_json(q.request_path(rid))["text"] == "hi")
check("claim once", q.claim(rid, 300) and not q.claim(rid, 300))
# expire the lease -> stale-claim recovery
claim_file = q.dir / "claims" / f"{rid}.claim"
old = time.time() - 1000
os.utime(claim_file, (old, old))
check("stale claim recovered", q.claim(rid, 300))
atomic_write(q.reply_path(rid), {"text": "done"})
os.utime(claim_file, (old, old))
check("no reclaim after reply", not q.claim(rid, 300))
q.save_state(42, [1, 2, 3])
check("state roundtrip", q.load_state() == {"offset": 42, "seen_update_ids": [1, 2, 3]})
rid2 = str(uuid.uuid4())
q.put_request({"id": rid2, "chat_id": 111, "text": "x", "media_pending": True})
check("media-pending skipped by hook claims", rid2 not in q.claim_pending(2, 300))
check("cancel tombstone", q.cancel_all(111) >= 1 and q.is_cancelled(rid2))

# --- telegram client retry/backoff (mock transport) --------------------------
calls = {"n": 0}


class FakeResp:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def flaky_opener(req, timeout=None):
    calls["n"] += 1
    if calls["n"] < 3:
        raise ConnectionError("boom")
    return FakeResp({"ok": True, "result": {"id": 1}})


sleeps = []
client = TelegramClient(SURROGATE, opener=flaky_opener, sleep=sleeps.append,
                        backoff_base=0.01)
r = client.call("getMe", {})
check("retry then success", r.get("ok") and calls["n"] == 3 and len(sleeps) == 2)


def conflict_opener(req, timeout=None):
    return FakeResp({"ok": False, "error_code": 409, "description": "Conflict"})


client2 = TelegramClient(TOKEN, opener=conflict_opener, sleep=sleeps.append)
check("409 returned immediately",
      client2.call("getUpdates", {}).get("error_code") == 409)


def rate_opener(req, timeout=None):
    rate_opener.n += 1
    if rate_opener.n == 1:
        return FakeResp({"ok": False, "error_code": 429,
                         "parameters": {"retry_after": 2}})
    return FakeResp({"ok": True, "result": True})


rate_opener.n = 0
sleeps.clear()
client3 = TelegramClient(TOKEN, opener=rate_opener, sleep=sleeps.append)
check("429 honours retry_after",
      client3.call("sendMessage", {}).get("ok") and sleeps and sleeps[0] >= 2)

# --- daemon with mock client: queue, dedupe shape, delivery, allowlist -------
sent = []


class MockClient:
    def call(self, method, payload=None, timeout=35, multipart=None, retries=None):
        sent.append((method, payload))
        return {"ok": True, "result": {"message_id": 7}}

    def send_message(self, chat_id, text, thread=None, reply_to=None,
                     parse_mode=None, reply_markup=None):
        sent.append(("sendMessage", {"chat_id": chat_id, "text": text,
                                     "reply_markup": reply_markup}))
        return {"ok": True, "result": {"message_id": 7}}

    def send_chat_action(self, chat_id, action="typing", thread=None):
        sent.append(("sendChatAction", {"chat_id": chat_id}))
        return {"ok": True}

    def send_file(self, chat_id, kind, path, caption=None, thread=None):
        sent.append(("sendFile", {"chat_id": chat_id, "kind": kind}))
        return {"ok": True, "result": {"message_id": 8}}


dcfg = Config(allowed_user_ids=[111], bot_token=SURROGATE, rich_rtl=True,
              base_dir=TMP, queue_dir="./queue2", attachment_root="outbox")
daemon = Daemon(dcfg, client=MockClient())
daemon.handle_message({"chat": {"id": 111}, "from": {"id": 111},
                       "message_id": 1, "text": "سلام ایتاچی"})
pending = daemon.queue.pending_requests()
check("message queued", len(pending) == 1)
req = load_json(pending[0])
check("request shape", req["text"] == "سلام ایتاچی" and req["chat_id"] == 111)
check("typing sent", any(m == "sendChatAction" for m, _ in sent))
daemon.handle_message({"chat": {"id": 999}, "from": {"id": 999},
                       "message_id": 2, "text": "spam"})
check("stranger ignored", len(daemon.queue.pending_requests()) == 1)
# reply delivery + cleanup
atomic_write(daemon.queue.reply_path(req["id"]), {"text": "سلام موری 🗿"})
daemon.deliver_file(daemon.queue.reply_path(req["id"]), is_reply=True)
check("reply delivered + cleaned",
      not daemon.queue.reply_path(req["id"]).exists()
      and not daemon.queue.request_path(req["id"]).exists()
      and any(m == "sendMessage" and "سلام موری" in p["text"] for m, p in sent))
# non-allowlist outbound parked, never sent
sent.clear()
bad = daemon.queue.dir / "outbound" / f"{uuid.uuid4()}.json"
atomic_write(bad, {"chat_id": 999, "text": "spam"})
daemon.deliver_file(bad, is_reply=False)
check("non-allowlist parked", not bad.exists()
      and (daemon.queue.dir / "failed" / bad.name).exists() and not sent)
# attachment guard
outbox = TMP / "outbox"
outbox.mkdir(exist_ok=True)
(outbox / "ok.txt").write_text("hi")
check("attachment in outbox ok",
      daemon.validate_attachment(str(outbox / "ok.txt"))[1] is None)
check("config attachment blocked",
      daemon.validate_attachment(str(TMP / "config.json"))[0] is None)
# /status + /ping commands answer directly, never queue
sent.clear()
daemon.handle_message({"chat": {"id": 111}, "from": {"id": 111},
                       "message_id": 3, "text": "/status"})
check("status answered", any("Bridge OK" in p.get("text", "") for _, p in sent)
      and len(daemon.queue.pending_requests()) == 0)

# --- approval watchdog: once, after threshold, never after reply -----------
check("watchdog default 240", Config().approval_watchdog_seconds == 240)
check("watchdog negative rejected", raises(lambda: validate(Config(
    allowed_user_ids=[1], bot_token=SURROGATE,
    approval_watchdog_seconds=-1))))
wcfg = Config(allowed_user_ids=[111], bot_token=SURROGATE, base_dir=TMP,
              queue_dir="./queue3", attachment_root="outbox",
              approval_watchdog_seconds=240)
wdaemon = Daemon(wcfg, client=MockClient())
wrid = str(uuid.uuid4())
wdaemon.queue.put_request({"id": wrid, "kind": "message", "chat_id": 111,
                           "user_id": 111, "text": "long task"})
t0 = 1_000_000.0
sent.clear()
wdaemon.check_watchdog(now=t0)  # unclaimed: timer must not start
wdaemon.check_watchdog(now=t0 + 10000)
check("watchdog silent while unclaimed", not sent)
check("watchdog claim", wdaemon.queue.claim(wrid, 300))
wdaemon.check_watchdog(now=t0)  # first sight of the claim: timer starts
wdaemon.check_watchdog(now=t0 + 239)
check("watchdog silent before threshold", not sent)
wdaemon.check_watchdog(now=t0 + 240)
wd = [p for m, p in sent if m == "sendMessage"]
check("watchdog fires once at threshold", len(wd) == 1
      and wd[0]["chat_id"] == 111 and "ممکنه" in wd[0]["text"]
      and wd[0]["reply_markup"]["inline_keyboard"][0][0]["url"]
      == "https://muse.ai")
wdaemon.check_watchdog(now=t0 + 10000)
check("watchdog never repeats", len(
    [1 for m, _ in sent if m == "sendMessage"]) == 1)
# reply lands -> forgotten; a fresh request answered in time stays silent
atomic_write(wdaemon.queue.reply_path(wrid), {"text": "done"})
wdaemon.check_watchdog(now=t0 + 20000)
check("watchdog forgotten after reply", wrid not in wdaemon._watchdog)
wrid2 = str(uuid.uuid4())
wdaemon.queue.put_request({"id": wrid2, "kind": "message", "chat_id": 111,
                           "user_id": 111, "text": "quick task"})
wdaemon.queue.claim(wrid2, 300)
sent.clear()
wdaemon.check_watchdog(now=t0)
atomic_write(wdaemon.queue.reply_path(wrid2), {"text": "done"})
wdaemon.check_watchdog(now=t0 + 10000)
check("watchdog silent when reply beats threshold", not sent)
# disabled at 0
wcfg.approval_watchdog_seconds = 0
wrid3 = str(uuid.uuid4())
wdaemon.queue.put_request({"id": wrid3, "kind": "message", "chat_id": 111,
                           "user_id": 111, "text": "disabled"})
wdaemon.queue.claim(wrid3, 300)
wdaemon.check_watchdog(now=t0)
wdaemon.check_watchdog(now=t0 + 10000)
check("watchdog disabled at 0", not sent)

print(f"ALL PASS ({PASS} checks)")
