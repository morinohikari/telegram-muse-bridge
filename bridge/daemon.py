"""Bridge daemon: long-poll Telegram, queue requests, deliver replies.

Reliability rules:
- Offset is persisted only AFTER an update is durably handled (request
  file on disk / command answered); a crash redelivers, never loses.
- Updates are deduped by update_id (persisted), so redelivery after a
  crash never double-answers.
- A poison update is acked after 3 handling failures instead of wedging
  the queue forever.
- Reply delivery tracks attempts in-file with backoff; poison replies are
  parked in queue/failed, cancelled replies are suppressed, and nothing
  is ever sent to a chat outside the allowlist.
- While a request is pending, a typing indicator is refreshed; a
  "thinking" placeholder message is edited away on delivery if sent.
- Approval watchdog: a claimed request still unanswered after
  approval_watchdog_seconds gets ONE Telegram heads-up that it may be
  waiting on a Muse approval card (answerable only in the Muse app;
  the bridge can never approve anything itself).
- Single instance via flock; graceful SIGTERM/SIGINT shutdown.
"""
from __future__ import annotations

import fcntl
import os
import signal
import threading
import time
import uuid
from pathlib import Path

from .config import Config, load_config
from .interactions import (context_instruction,
                           extract_forward_context, extract_reply_context,
                           normalize_inline_keyboard, parse_reaction_spec,
                           reaction_brief, reaction_diff, user_brief)
from .queue import FileQueue, atomic_write, load_json, now_iso
from .telegram import TelegramClient, scrub
from .textutil import rtl_wrap, split_text, truncate_caption
from .tts import VOICE_PRESETS, synthesize, wants_voice_reply
from .voice_prefs import VoicePrefs

MEDIA_KINDS = ("photo", "voice", "audio", "video", "animation",
               "document", "video_note", "sticker")
EXT_BY_KIND = {"photo": ".jpg", "voice": ".ogg", "audio": ".mp3",
               "video": ".mp4", "animation": ".mp4", "video_note": ".mp4",
               "sticker": ".webp", "document": ""}
ALLOWED_UPDATES = ["message", "edited_message", "callback_query",
                   "message_reaction", "message_reaction_count"]
MAX_DELIVERY_ATTEMPTS = 8
WATCHDOG_TEXT = ("این کار یکم طول کشیده؛ ممکنه گیر اپروال میوز کرده باشه. "
                 "اگه کارت اپروال اومده، فقط تو خود اپ میوز می‌شه تأییدش کرد.")
WATCHDOG_BUTTON = {"text": "باز کردن اپروال‌های Muse",
                   "url": "https://muse.ai"}


class Daemon:
    def __init__(self, cfg: Config, client: TelegramClient | None = None):
        self.cfg = cfg
        self.queue = FileQueue(cfg.queue_path)
        self.voice_prefs = VoicePrefs(cfg.queue_path.parent / "voice_prefs.json")
        self.base = cfg.base_dir
        self.log_path = self.base / "daemon.log"
        self.heartbeat_path = self.base / "heartbeat"
        self._log_lock = threading.Lock()
        self._stop = threading.Event()
        self.client = client or TelegramClient(cfg.bot_token, log=self.log)
        self._thinking: dict[str, dict] = {}   # rid -> {chat_id, message_id}
        self._typing_chats: dict[int, float] = {}
        # rid -> {since, notified, attempts} for the approval watchdog.
        # In-memory only: a daemon restart just restarts the timer.
        self._watchdog: dict[str, dict] = {}
        self._media_sem = threading.Semaphore(2)
        self.started_at = time.time()

    # -- logging / heartbeat ---------------------------------------------
    def log(self, msg: str) -> None:
        line = f"{now_iso()} {scrub(msg, self.cfg.bot_token)}"
        print(line, flush=True)
        try:
            with self._log_lock:
                fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                if self.log_path.stat().st_size > 2 * 1024 * 1024:
                    tail = self.log_path.read_bytes()[-512 * 1024:]
                    fd = os.open(self.log_path, os.O_WRONLY | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(tail[tail.find(b"\n") + 1:])
        except Exception:
            pass

    def heartbeat(self) -> None:
        try:
            self.heartbeat_path.write_text(str(int(time.time())), encoding="utf-8")
        except OSError:
            pass

    # -- sending -----------------------------------------------------------
    def send_text(self, chat_id: int, text: str, thread=None, reply_to=None,
                  reply_markup=None) -> int | None:
        """Send (split if long); inline keyboard rides the LAST chunk,
        quote-reply the first. Returns the last message_id, None on
        failure (truthy/falsy like the old bool)."""
        if self.cfg.rich_rtl:
            text = rtl_wrap(text)
        chunks = split_text(text)
        last_id = None
        for i, chunk in enumerate(chunks):
            kwargs = {}
            if reply_markup is not None and i == len(chunks) - 1:
                kwargs["reply_markup"] = reply_markup
            r = self.client.send_message(
                chat_id, chunk, thread=thread,
                reply_to=reply_to if i == 0 else None, **kwargs)
            if not r.get("ok"):
                self.log(f"sendMessage failed chat={chat_id}: {r.get('description')}")
                return None
            last_id = (r.get("result") or {}).get("message_id") or last_id
        return last_id or True  # sent, even if a client omitted the id

    def validate_attachment(self, file_path) -> tuple[Path | None, str | None]:
        """Attachments may only come from attachment_root; config/log/queue
        files are hard-denied even inside it; symlinks cannot escape."""
        if not file_path or not isinstance(file_path, str):
            return None, "missing file_path"
        root = self.cfg.attachment_path
        try:
            p = Path(file_path).expanduser()
            if not p.is_absolute():
                p = root / p
            p = p.resolve()
        except Exception as e:
            return None, str(e)
        if root not in p.parents and p != root:
            return None, "outside attachment_root"
        if p.name in ("config.json", "daemon.log", "state.json",
                      "cancelled.json", "history.jsonl") or p.suffix == ".claim":
            return None, "protected file"
        if not p.is_file():
            return None, "not a file"
        if p.stat().st_size > self.cfg.max_upload_mb * 1024 * 1024:
            return None, "file too large"
        return p, None

    # -- thinking / typing ---------------------------------------------------
    def send_thinking(self, rid: str, chat_id: int, thread=None) -> None:
        if self.cfg.typing_indicator:
            self._typing_chats[chat_id] = time.time()
            self.client.send_chat_action(chat_id, "typing", thread)
        if self.cfg.thinking_text:
            r = self.client.send_message(chat_id, self.cfg.thinking_text,
                                         thread=thread)
            if r.get("ok"):
                self._thinking[rid] = {
                    "chat_id": chat_id,
                    "message_id": (r.get("result") or {}).get("message_id")}

    def clear_thinking(self, rid: str) -> None:
        info = self._thinking.pop(rid, None)
        if info and info.get("message_id"):
            self.client.call("deleteMessage", info, timeout=10, retries=0)

    def _typing_loop(self) -> None:
        """Refresh typing every 4s for chats with pending requests."""
        while not self._stop.wait(4):
            if not self.cfg.typing_indicator:
                continue
            pending_chats = set()
            for path in self.queue.pending_requests():
                req = load_json(path, {})
                if isinstance(req, dict) and isinstance(req.get("chat_id"), int):
                    pending_chats.add(req["chat_id"])
            for chat_id in pending_chats:
                self.client.send_chat_action(chat_id, "typing")

    # -- approval watchdog ---------------------------------------------------
    def check_watchdog(self, now: float | None = None) -> None:
        """One watchdog pass. A claimed message/callback request with no
        reply after approval_watchdog_seconds gets ONE heads-up in its
        originating chat (allowlist-checked like every send). The timer
        starts when the daemon first sees the claim; requests that get a
        reply, finish, or are cancelled are forgotten, so nothing is
        sent after the answer lands."""
        threshold = self.cfg.approval_watchdog_seconds
        if not threshold:
            self._watchdog.clear()
            return
        now = time.time() if now is None else now
        live: set[str] = set()
        for path in self.queue.pending_requests():
            req = load_json(path, {})
            if not isinstance(req, dict):
                continue
            rid = req.get("id") or path.stem
            if req.get("kind") not in ("message", "callback_query"):
                continue
            if req.get("media_pending") or self.queue.is_cancelled(rid):
                continue
            if not (self.queue.dir / "claims" / f"{rid}.claim").exists():
                continue  # not claimed yet: worker hasn't started
            if self.queue.reply_path(rid).exists():
                continue  # answered; delivery is the reply loop's job
            live.add(rid)
            st = self._watchdog.setdefault(
                rid, {"since": now, "notified": False, "attempts": 0})
            if st["notified"] or st["attempts"] >= 3:
                continue
            if now - st["since"] < threshold:
                continue
            chat_id = req.get("chat_id")
            if not self.cfg.chat_allowed(chat_id):
                st["notified"] = True  # never send outside the allowlist
                continue
            st["attempts"] += 1
            sent = self.send_text(
                chat_id, WATCHDOG_TEXT, req.get("message_thread_id"),
                reply_markup={"inline_keyboard": [[WATCHDOG_BUTTON]]})
            if sent:
                st["notified"] = True
                self.log(f"approval watchdog notified {rid} chat={chat_id}")
        for rid in list(self._watchdog):
            if rid not in live:
                del self._watchdog[rid]

    def _watchdog_loop(self) -> None:
        while not self._stop.wait(15):
            try:
                self.check_watchdog()
            except Exception as e:
                self.log(f"watchdog error: "
                         f"{scrub(str(e), self.cfg.bot_token)[:160]}")

    # -- inbound -------------------------------------------------------------
    def handle_update(self, upd: dict) -> None:
        if upd.get("message"):
            self.handle_message(upd["message"])
        elif upd.get("edited_message"):
            self.log("ignored edited message (edits do not retrigger)")
        elif upd.get("callback_query"):
            self.handle_callback(upd["callback_query"])
        elif upd.get("message_reaction"):
            self.handle_reaction(upd["message_reaction"])
        elif upd.get("message_reaction_count"):
            # Anonymous aggregate (channels): no user to allowlist-check,
            # so it can never queue work. Log only.
            rc = upd["message_reaction_count"]
            self.log(f"reaction count chat={(rc.get('chat') or {}).get('id')} "
                     f"msg={rc.get('message_id')} (anonymous, not queued)")

    def _chat_gate(self, user_id, chat_id) -> bool:
        """Allowlisted user, in their private chat or an allowed chat.
        chat_id None (inline-mode callback) passes on user alone."""
        if not self.cfg.user_allowed(user_id):
            return False
        return chat_id is None or chat_id == user_id \
            or chat_id in set(self.cfg.allowed_chat_ids)

    def handle_callback(self, cq: dict) -> None:
        """Inline-button tap: ack immediately (stops the spinner; the
        worker's real answer follows as a normal reply/edit), then queue
        an enriched request. Strangers get a silent ack, never work."""
        sender = cq.get("from") or {}
        m = cq.get("message") or {}
        chat_id = (m.get("chat") or {}).get("id")
        if not self._chat_gate(sender.get("id"), chat_id):
            self.log(f"ignored callback from non-allowlisted user "
                     f"id={sender.get('id')} username=@{sender.get('username')}")
            self._answer_callback(cq.get("id"))
            return
        data = cq.get("data") or ""
        if data.startswith("voice:"):
            preset = data.split(":", 1)[1]
            if self.voice_prefs.set(sender.get("id"), preset):
                label = VOICE_PRESETS[preset][0]
                self._answer_callback(cq.get("id"), f"صدا: {label} ✅")
                if chat_id is not None:
                    self.send_text(chat_id, f"صدای جواب ویس شد: {label} 🎙️",
                                   m.get("message_thread_id"))
                    sample = {"id": "voice-sample", "user_id": sender.get("id")}
                    self._deliver_voice(chat_id, "سلام موری، این صدای جدید منه",
                                        m.get("message_thread_id"), sample, None)
            else:
                self._answer_callback(cq.get("id"))
            return
        self._answer_callback(cq.get("id"), self.cfg.callback_ack_text)
        callback = {"id": cq.get("id"), "data": data,
                    "inline_message_id": cq.get("inline_message_id"),
                    "message_id": m.get("message_id"),
                    "message_text": (m.get("text") or m.get("caption")
                                     or "")[:600]}
        self._queue_generic(
            "callback_query", sender.get("id"), chat_id,
            m.get("message_thread_id"), data, cq, m.get("message_id"),
            extra={"callback": callback, "username": sender.get("username"),
                   "instruction": f"Inline button pressed: "
                                  f"callback_data={data!r} on message "
                                  f"{m.get('message_id')}."})

    def _answer_callback(self, callback_id, text: str = "") -> None:
        if not callback_id:
            return
        answer = getattr(self.client, "answer_callback_query", None)
        if answer is not None:
            answer(callback_id, text=text or None)
        else:  # minimal custom client
            payload = {"callback_query_id": callback_id}
            if text:
                payload["text"] = text[:200]
            self.client.call("answerCallbackQuery", payload,
                             timeout=10, retries=0)

    def handle_reaction(self, mr: dict) -> None:
        """A user changed their reaction. Queued lightweight (no typing
        or thinking placeholder) unless queue_reactions=false. Anonymous
        actor_chat reactions cannot be allowlist-verified: ignored."""
        sender = mr.get("user") or {}
        chat_id = (mr.get("chat") or {}).get("id")
        if not sender.get("id"):
            self.log("ignored anonymous reaction (no user to allowlist)")
            return
        if not self._chat_gate(sender.get("id"), chat_id):
            self.log(f"ignored reaction from non-allowlisted user "
                     f"id={sender.get('id')} username=@{sender.get('username')}")
            return
        diff = reaction_diff(mr.get("old_reaction"), mr.get("new_reaction"))
        if not self.cfg.queue_reactions:
            self.log(f"reaction (not queued) chat={chat_id} "
                     f"msg={mr.get('message_id')} {diff}")
            return
        added = [r for r in diff["added"] if isinstance(r, str)]
        removed = [r for r in diff["removed"] if isinstance(r, str)]
        text = (" ".join(added) if added
                else f"removed {' '.join(removed)}".strip())
        reaction = {"message_id": mr.get("message_id"), "date": mr.get("date"),
                    "old": reaction_brief(mr.get("old_reaction")),
                    "new": reaction_brief(mr.get("new_reaction")), **diff}
        self._queue_generic(
            "message_reaction", sender.get("id"), chat_id, None, text, mr,
            mr.get("message_id"), thinking=False,
            extra={"reaction": reaction, "username": sender.get("username"),
                   "instruction": f"User reacted to message "
                                  f"{mr.get('message_id')}: added "
                                  f"{diff['added']}, removed "
                                  f"{diff['removed']}."})

    def handle_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_id, user_id = chat.get("id"), sender.get("id")
        if not self.cfg.user_allowed(user_id):
            self.log(f"ignored message from non-allowlisted user "
                     f"id={user_id} username=@{sender.get('username')}")
            return
        if chat_id != user_id and chat_id not in set(self.cfg.allowed_chat_ids):
            return
        thread = msg.get("message_thread_id")
        text = (msg.get("text") or msg.get("caption") or "").strip()
        # A forwarded "/status" is someone else's text, not a command:
        # it queues as a normal (forward-labelled) message instead.
        forwarded = extract_forward_context(msg) is not None
        cmd = (text.split()[0].split("@")[0].lower()
               if text.startswith("/") and not forwarded else "")
        if cmd == "/cancel":
            # Owner cancels the whole chat; anyone else only their own
            # requests (multi-user chats: no cancelling each other).
            scope = None if self.cfg.is_owner(user_id) else user_id
            n = self.queue.cancel_all(chat_id, user_id=scope)
            self.send_text(chat_id, f"Cancelled {n} queued request(s)." if n
                           else "Queue is empty.", thread, msg.get("message_id"))
            return
        if cmd in ("/start", "/help"):
            self.send_text(chat_id,
                           "Hi 👋 Send a message, photo, voice, video or file.\n"
                           "/status bridge status\n/ping ping\n/voice choose voice\n"
                           "/cancel cancel the queue", thread)
            return
        if cmd == "/voice":
            self.send_voice_menu(chat_id, user_id, thread)
            return
        if cmd == "/ping":
            self.send_text(chat_id, "pong 🗿", thread, msg.get("message_id"))
            return
        if cmd == "/status":
            if not self.cfg.is_owner(user_id):
                self.send_text(chat_id, "Bridge status is owner-only.",
                               thread, msg.get("message_id"))
                return
            self.send_text(chat_id, self.status_text(), thread)
            return
        rid = str(uuid.uuid4())
        has_media = any(k in msg for k in MEDIA_KINDS)
        if has_media:
            # Durable placeholder first (offset acked only after this),
            # bounded download thread fills it in; hook skips pending.
            if self._queue_request(msg, rid, {"kind": "pending", "downloading": True},
                                   extra={"media_pending": True}):
                threading.Thread(target=self._fill_media, args=(msg, rid),
                                 daemon=True).start()
            return
        self._queue_request(msg, rid, None)

    def send_voice_menu(self, chat_id, user_id, thread=None) -> None:
        current = self.voice_prefs.get(user_id)
        rows, row = [], []
        for key, (fa, en, *_rest) in VOICE_PRESETS.items():
            mark = "✅ " if key == current else ""
            row.append({"text": f"{mark}{fa} · {en}",
                        "callback_data": f"voice:{key}"})
            if len(row) == 2:
                rows.append(row); row = []
        if row:
            rows.append(row)
        self.send_text(chat_id, "صدای جواب ویس رو انتخاب کن 🎙️",
                       thread, reply_markup={"inline_keyboard": rows})

    def status_text(self) -> str:
        q = len(self.queue.pending_requests())
        r = len(self.queue.pending_replies())
        up = int(time.time() - self.started_at)
        mode = (f"multi-user ({len(self.cfg.allowed_user_ids)} users)"
                if self.cfg.multi_user else "single-user")
        return (f"Bridge OK ({mode}). Queued: {q}, replies pending: {r}, "
                f"active claims: {self.queue.active_claims(self.cfg.claim_lease_seconds)}, "
                f"uptime: {up // 3600}h {(up % 3600) // 60}m.")

    def _queue_generic(self, kind, user_id, chat_id, thread, text, raw,
                       message_id=None, extra=None, thinking=True) -> bool:
        if not self.cfg.user_allowed(user_id):
            return False
        if chat_id is not None and not self.cfg.chat_allowed(chat_id):
            self.log(f"ignored {kind} from non-allowlisted chat {chat_id}")
            return False
        rid = str(uuid.uuid4())
        req = {"id": rid, "kind": kind, "chat_id": chat_id, "user_id": user_id,
               "is_owner": self.cfg.is_owner(user_id),
               "message_id": message_id, "message_thread_id": thread,
               "text": text or "", "history": [], "instruction": "",
               "media": None, "input_kinds": [kind], "raw": raw,
               "created_at": now_iso(), **(extra or {})}
        self.queue.put_request(req)
        if thinking and chat_id is not None:
            self.send_thinking(rid, chat_id, thread)
        self.log(f"queued {kind} {rid}")
        return True

    def _queue_request(self, msg, rid, media, extra=None) -> bool:
        if self.queue.is_cancelled(rid):
            return False
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        reply_ctx = extract_reply_context(msg)
        forward_ctx = extract_forward_context(msg)
        kinds = [k for k in MEDIA_KINDS + ("location", "contact", "poll", "dice")
                 if k in msg]
        req = {"id": rid, "kind": "message", "chat_id": chat.get("id"),
               "chat_type": chat.get("type"),
               "user_id": sender.get("id"),
               "username": sender.get("username"),
               "from_user": user_brief(sender),
               "is_owner": self.cfg.is_owner(sender.get("id")),
               "message_id": msg.get("message_id"),
               "message_thread_id": msg.get("message_thread_id"),
               "text": (msg.get("text") or msg.get("caption") or "").strip(),
               "history": [],
               "instruction": context_instruction(forward_ctx, reply_ctx),
               "media": media,
               "reply_to": reply_ctx, "forward": forward_ctx,
               "is_forwarded": forward_ctx is not None,
               "via_bot": user_brief(msg.get("via_bot")),
               "input_kinds": kinds,
               "media_group_id": msg.get("media_group_id"),
               "location": msg.get("location"), "contact": msg.get("contact"),
               "poll": msg.get("poll"), "raw": msg,
               "created_at": now_iso(), **(extra or {})}
        self.queue.put_request(req)
        self.send_thinking(rid, chat.get("id"), msg.get("message_thread_id"))
        self.log(f"queued {rid} chat={chat.get('id')}")
        return True

    def _fill_media(self, msg, rid) -> None:
        with self._media_sem:
            if self.queue.is_cancelled(rid):
                return
            media = self.download_media(msg, rid)
        path = self.queue.request_path(rid)
        if self.queue.is_cancelled(rid) or not path.exists():
            self.log(f"media update dropped (cancelled/gone) {rid}")
            return
        req = load_json(path)
        if not isinstance(req, dict):
            return
        req["media"] = media
        req["media_pending"] = False
        atomic_write(path, req)
        self.log(f"media ready {rid}: {media.get('kind')}")

    def download_media(self, msg, rid) -> dict:
        """Download the largest/best variant of photo/voice/video/file."""
        kind = next((k for k in MEDIA_KINDS if k in msg), None)
        if not kind:
            return {"kind": "none"}
        obj = msg[kind]
        if kind == "photo" and isinstance(obj, list) and obj:
            obj = max(obj, key=lambda p: p.get("file_size") or 0)
        if not isinstance(obj, dict) or not obj.get("file_id"):
            return {"kind": kind, "error": "no file_id"}
        ext = EXT_BY_KIND.get(kind, "")
        if kind == "document" and obj.get("file_name"):
            ext = Path(obj["file_name"]).suffix[:10] or ext
        dest = self.queue.dir / "media" / f"{rid}-{kind}{ext}"
        r = self.client.download_file(
            obj["file_id"], dest, self.cfg.max_download_mb * 1024 * 1024)
        if not r.get("ok"):
            return {"kind": kind, "error": r.get("description", "download failed"),
                    "file_id": obj["file_id"]}
        return {"kind": kind, "path": r["path"], "bytes": r["bytes"],
                "file_id": obj["file_id"],
                "mime_type": obj.get("mime_type"),
                "duration": obj.get("duration"),
                "file_name": obj.get("file_name")}

    # -- outbound delivery ---------------------------------------------------
    def deliver_file(self, path: Path, *, is_reply: bool) -> None:
        data = load_json(path)
        rid = path.stem
        if not isinstance(data, dict):
            self.queue.park_failed(path)
            self.log(f"parked non-object {'reply' if is_reply else 'outbound'} {rid}")
            return
        if is_reply and self.queue.is_cancelled(rid):
            path.unlink(missing_ok=True)
            self.clear_thinking(rid)
            self.log(f"cancelled reply suppressed {rid}")
            return
        req = load_json(self.queue.request_path(rid), {}) if is_reply else {}
        if not isinstance(req, dict):
            req = {}
        chat_id = data.get("chat_id")
        if chat_id is None and is_reply:
            chat_id = req.get("chat_id")
        if not self.cfg.chat_allowed(chat_id):
            self.queue.park_failed(path)
            self.log(f"parked delivery to non-allowlisted chat {chat_id} ({rid})")
            return
        st = data.setdefault("_delivery", {"attempts": 0, "next_try": 0})
        if time.time() < st.get("next_try", 0):
            return
        try:
            self._deliver_payload(chat_id, data, req)
        except ValueError as e:
            # Deterministic payload problem (bad keyboard/reaction/
            # attachment): retrying can never fix it, park immediately.
            self.queue.park_failed(path)
            if is_reply:
                self.clear_thinking(rid)
            self.log(f"parked {rid} invalid payload: "
                     f"{scrub(str(e), self.cfg.bot_token)[:160]}")
            return
        except Exception as e:
            st["attempts"] = st.get("attempts", 0) + 1
            if st["attempts"] >= MAX_DELIVERY_ATTEMPTS:
                self.queue.park_failed(path)
                self.log(f"parked {rid} after {st['attempts']} attempts: "
                         f"{scrub(str(e), self.cfg.bot_token)[:160]}")
            else:
                st["next_try"] = time.time() + min(2 ** st["attempts"], 300)
                atomic_write(path, data)
                self.log(f"delivery retry {rid} attempt {st['attempts']}: "
                         f"{scrub(str(e), self.cfg.bot_token)[:160]}")
            return
        path.unlink(missing_ok=True)
        if is_reply:
            self.queue.request_path(rid).unlink(missing_ok=True)
            self.queue.release_claim(rid)
            self.clear_thinking(rid)
        self.log(f"delivered {'reply' if is_reply else 'outbound'} {rid}")

    def _deliver_payload(self, chat_id: int, data: dict,
                         req: dict | None = None) -> None:
        """Reply/outbound payload (all fields optional, at least one
        action required):
          text, attachments/file_path   as before
          inline_keyboard | buttons     inline buttons on the text (last
                                        chunk) or first attachment
          reaction                      emoji on the request message
                                        (or reaction_message_id); ""
                                        removes the bot's reaction
          edit_message_id               edit that message instead of
                                        sending (text and/or keyboard;
                                        [] keyboard removes buttons)
          reply_to_message_id           quote-reply target
          quote_reply: true             quote-reply the request message
        Invalid specs raise ValueError (parked, never retried)."""
        req = req or {}
        thread = data.get("message_thread_id") or req.get("message_thread_id")
        text = data.get("text")
        if text is not None and not isinstance(text, str):
            raise ValueError("text must be a string")
        markup = normalize_inline_keyboard(
            data.get("inline_keyboard", data.get("buttons")))
        reaction = parse_reaction_spec(data["reaction"]) \
            if "reaction" in data else None
        edit_id = data.get("edit_message_id")
        if edit_id is not None and (not isinstance(edit_id, int)
                                    or isinstance(edit_id, bool)):
            raise ValueError("edit_message_id must be an integer")
        attachments = data.get("attachments") or []
        if data.get("file_path"):
            attachments = [{"type": data.get("type", "document"),
                            "file_path": data["file_path"]}] + list(attachments)
        if edit_id is not None and attachments:
            raise ValueError("edit_message_id cannot combine with attachments")
        if markup is not None and not text and not attachments \
                and edit_id is None:
            raise ValueError("inline_keyboard needs text, an attachment, "
                             "or edit_message_id")
        if not text and not attachments and reaction is None \
                and edit_id is None:
            raise ValueError("empty delivery (no text, attachments, "
                             "reaction or edit)")

        if edit_id is not None:
            self._deliver_edit(chat_id, edit_id, text, markup)
        elif text and wants_voice_reply(req, data,
                                        self.cfg.voice_reply_to_voice) \
                and not any(a.get("type") == "voice"
                            for a in attachments if isinstance(a, dict)):
            if self._deliver_voice(chat_id, text, thread, req, markup):
                markup = None  # consumed by the voice message
            else:  # TTS/send failed: honest text fallback
                reply_to = data.get("reply_to_message_id") or (
                    req.get("message_id") if data.get("quote_reply") else None)
                if not self.send_text(chat_id, text, thread, reply_to,
                                      reply_markup=markup or None):
                    raise RuntimeError("sendMessage failed")
                markup = None
        elif text:
            reply_to = data.get("reply_to_message_id") or (
                req.get("message_id") if data.get("quote_reply") else None)
            if not self.send_text(chat_id, text, thread, reply_to,
                                  reply_markup=markup or None):
                raise RuntimeError("sendMessage failed")
            markup = None  # consumed by the text message
        for att in attachments:
            if not isinstance(att, dict):
                raise ValueError("attachment must be an object")
            if att.get("file_id"):
                method = {"photo": "sendPhoto", "voice": "sendVoice",
                          "video": "sendVideo", "audio": "sendAudio"}.get(
                              att.get("type"), "sendDocument")
                field = att.get("type") if att.get("type") in (
                    "photo", "voice", "video", "audio") else "document"
                payload = {"chat_id": chat_id, field: att["file_id"]}
                if att.get("caption"):
                    payload["caption"] = truncate_caption(att["caption"])
                if thread:
                    payload["message_thread_id"] = thread
                if markup is not None:
                    payload["reply_markup"] = markup
                    markup = None
                r = self.client.call(method, payload, timeout=30)
            else:
                p, err = self.validate_attachment(
                    att.get("file_path") or att.get("path"))
                if err:
                    raise ValueError(f"attachment blocked: {err}")
                kwargs = {}
                if markup is not None:
                    kwargs["reply_markup"] = markup
                    markup = None
                r = self.client.send_file(
                    chat_id, att.get("type", "document"), p,
                    caption=truncate_caption(att.get("caption")),
                    thread=thread, **kwargs)
            if not r.get("ok"):
                raise RuntimeError(f"attachment send failed: {r.get('description')}")
        if reaction is not None:
            target = (data.get("reaction_message_id")
                      or data.get("reply_to_message_id")
                      or edit_id or req.get("message_id"))
            if not isinstance(target, int) or isinstance(target, bool):
                raise ValueError("reaction needs a target message "
                                 "(reaction_message_id or a request message)")
            self._deliver_reaction(chat_id, target, reaction)

    def _deliver_voice(self, chat_id, text, thread, req, markup) -> bool:
        """Speak the reply as a voice note. False -> caller sends text."""
        rid = req.get("id") or "outbound"
        dest = self.cfg.attachment_path / f"voice-{rid}.ogg"
        res = synthesize(text, dest, preset=self.voice_prefs.get(req.get("user_id")))
        if not res.ok:
            self.log(f"voice reply TTS unavailable ({res.backend}: "
                     f"{res.detail}); sending text")
            return False
        kwargs = {}
        if markup is not None:
            kwargs["reply_markup"] = markup
        r = self.client.send_file(chat_id, "voice", res.path,
                                  thread=thread, **kwargs)
        dest.unlink(missing_ok=True)
        if not r.get("ok"):
            self.log(f"sendVoice failed: {r.get('description')}; "
                     "sending text")
            return False
        self.log(f"voice reply sent via {res.backend}")
        return True

    def _deliver_edit(self, chat_id: int, edit_id: int, text, markup) -> None:
        if text:
            if self.cfg.rich_rtl:
                text = rtl_wrap(text)
            r = self.client.edit_message_text(chat_id, edit_id, text,
                                              reply_markup=markup)
        elif markup is not None:
            r = self.client.edit_message_reply_markup(chat_id, edit_id, markup)
        else:
            raise ValueError("edit_message_id needs text or inline_keyboard")
        if not r.get("ok") and "not modified" not in \
                str(r.get("description", "")).lower():
            raise RuntimeError(f"edit failed: {r.get('description')}")

    def _deliver_reaction(self, chat_id: int, message_id: int,
                          reaction: dict) -> None:
        r = self.client.set_message_reaction(
            chat_id, message_id, reaction["reaction"],
            is_big=reaction["is_big"])
        if not r.get("ok") and "not_modified" not in \
                str(r.get("description", "")).lower() and "not modified" \
                not in str(r.get("description", "")).lower():
            raise RuntimeError(f"setMessageReaction failed: "
                               f"{r.get('description')}")

    def _reply_loop(self) -> None:
        while not self._stop.wait(0.5):
            for path in self.queue.pending_replies():
                try:
                    self.deliver_file(path, is_reply=True)
                except Exception as e:
                    self.log(f"reply loop error {path.name}: "
                             f"{scrub(str(e), self.cfg.bot_token)[:160]}")
            for path in self.queue.pending_outbound():
                try:
                    self.deliver_file(path, is_reply=False)
                except Exception as e:
                    self.log(f"outbound loop error {path.name}: "
                             f"{scrub(str(e), self.cfg.bot_token)[:160]}")

    # -- main loop -------------------------------------------------------------
    def run(self) -> int:
        lock_f = open(self.base / "daemon.instance.lock", "w")
        try:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.log("another daemon instance running in this directory; exiting")
            return 0
        (self.base / "daemon.pid").write_text(str(os.getpid()), encoding="utf-8")
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self._stop.set())

        me = self.client.call("getMe", {}, timeout=15, retries=1)
        if me.get("ok"):
            self.log(f"bot identity ok: @{(me.get('result') or {}).get('username')}")
        elif me.get("error_code") in (401, 404):
            raise SystemExit("FATAL: Telegram rejected the bot token (getMe "
                             f"{me.get('error_code')}). Check TELEGRAM_BOT_TOKEN/config.")
        else:
            self.log(f"getMe inconclusive: {me.get('description')}; continuing")
        if self.cfg.bot_commands:
            self.client.call("setMyCommands",
                             {"commands": self.cfg.bot_commands},
                             timeout=15, retries=0)

        state = self.queue.load_state()
        offset, seen = state["offset"], list(state["seen_update_ids"])
        if not isinstance(offset, int):
            r = self.client.call("getUpdates", {"offset": -1, "timeout": 0},
                                 timeout=15, retries=0)
            result = r.get("result") or []
            offset = (result[-1].get("update_id", 0) + 1) if result else 0
            self.queue.save_state(offset, seen)
            self.log(f"new state, backlog skipped offset={offset}")

        threading.Thread(target=self._reply_loop, daemon=True).start()
        threading.Thread(target=self._typing_loop, daemon=True).start()
        threading.Thread(target=self._watchdog_loop, daemon=True).start()
        self.log(f"daemon start offset={offset}")
        failures: dict[int, int] = {}
        while not self._stop.is_set():
            self.heartbeat()
            r = self.client.call(
                "getUpdates",
                {"offset": offset, "timeout": self.cfg.poll_timeout_seconds,
                 "allowed_updates": ALLOWED_UPDATES},
                timeout=self.cfg.poll_timeout_seconds + 10, retries=0)
            if not r.get("ok"):
                if r.get("error_code") == 409:
                    self.log("getUpdates 409 Conflict: another process polls "
                             "with the SAME bot token. Stop the other instance; "
                             "retrying in 30s.")
                    self._stop.wait(30)
                    continue
                wait = min(max(2, ((r.get("parameters") or {}).get("retry_after") or 0) + 1), 60)
                self.log(f"getUpdates error {r.get('description')}; wait {wait}s")
                self._stop.wait(wait)
                continue
            for upd in r.get("result", []):
                uid = upd.get("update_id")
                if isinstance(uid, int) and uid in seen:
                    offset = max(offset, uid + 1)
                    continue  # redelivery: already handled, never twice
                try:
                    self.handle_update(upd)
                except Exception as e:
                    n = failures.get(uid, 0) + 1
                    failures[uid] = n
                    self.log(f"handle error update={uid} failure {n}: "
                             f"{scrub(str(e), self.cfg.bot_token)[:200]}")
                    if n < 3:
                        self._stop.wait(1)
                        break  # do not ack; Telegram redelivers
                    self.log(f"poison update {uid} acked after 3 failures")
                failures.pop(uid, None)
                if isinstance(uid, int):
                    seen.append(uid)
                    offset = max(offset, uid + 1)
                    self.queue.save_state(offset, seen)
        self.log("daemon stopping (signal)")
        return 0


def main() -> int:
    cfg = load_config()
    try:
        cfg_path = cfg.base_dir / "config.json"
        if cfg_path.exists():
            os.chmod(cfg_path, 0o600)  # may contain the bot token
    except OSError:
        pass
    return Daemon(cfg).run()


if __name__ == "__main__":
    raise SystemExit(main())
