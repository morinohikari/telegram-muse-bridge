"""Telegram Bot API client with first-class credential-surrogate support.

The token slot may hold a raw bot token or a Muse credential surrogate
(``hsurr:...``). The runtime substitutes the surrogate when the request
leaves the machine, but only if it appears as one clean URL path segment:
quote it, build the URL, then unquote the whole URL so the surrogate is
not percent-escaped. That is the exact method the live v1 bridge proved
out; here it is the only code path, not a patch.

Retries: exponential backoff with jitter on network errors, 5xx and 429
(honouring ``retry_after``). 409 Conflict (another poller) is returned to
the caller immediately so the daemon can log and wait, not hammer.
"""
from __future__ import annotations

import json
import mimetypes
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API_BASE = "https://api.telegram.org"
MAX_RESPONSE_BYTES = 10 * 1024 * 1024


def build_url(token: str, method: str) -> str:
    """Bot API URL with the token as a single path segment.

    Works identically for raw tokens and hsurr: surrogates."""
    segment = urllib.parse.quote(f"bot{token}", safe="")
    return urllib.parse.unquote(f"{API_BASE}/{segment}/{method}")


def build_file_url(token: str, file_path: str) -> str:
    segment = urllib.parse.quote(f"bot{token}", safe="")
    return urllib.parse.unquote(f"{API_BASE}/file/{segment}/{file_path}")


def scrub(text, token: str = "") -> str:
    """Remove token/secret-shaped strings from anything loggable."""
    t = str(text)
    if token:
        t = t.replace(token, "<redacted>").replace(f"bot{token}", "bot<redacted>")
    t = re.sub(r"bot\d{5,}:[\w-]{20,}", "bot<redacted>", t)
    t = re.sub(r"hsurr:[\w:.-]+", "<redacted>", t)
    t = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", t)
    t = re.sub(r"(?i)\b(token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*|\s+)\S+",
               r"\1\2<redacted>", t)
    t = re.sub(r"(https?://)[^/@\s:]+:[^/@\s]+@", r"\1<redacted>@", t)
    return t


class TelegramClient:
    def __init__(self, token: str, *, max_retries: int = 4,
                 backoff_base: float = 1.0, sleep=time.sleep,
                 opener=None, log=lambda msg: None):
        self.token = token
        self._surrogate_cache: tuple[float, str] | None = None
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._sleep = sleep
        self._opener = opener or urllib.request.urlopen
        self._log = log

    def _current_token(self) -> str:
        """Resolve a fresh Muse surrogate per call (60s cache).

        Local install adaptation: config holds the marker
        ``hsurr:custom.telegram``; the real surrogate is short-lived, so
        it is fetched from authd through dynamic_credentials instead of
        being stored. Raw tokens and plain surrogates pass through."""
        if not self.token.startswith("hsurr:custom."):
            return self.token
        now = time.time()
        if self._surrogate_cache and now - self._surrogate_cache[0] < 60:
            return self._surrogate_cache[1]
        import sys
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import dynamic_credential_entry
        surrogate = dynamic_credential_entry(self.token[len("hsurr:"):])["surrogate"]
        self._surrogate_cache = (now, surrogate)
        return surrogate

    # -- transport ------------------------------------------------------
    def _once(self, method: str, payload: dict | None, timeout: float,
              multipart: tuple[bytes, str] | None) -> dict:
        url = build_url(self._current_token(), method)
        if multipart:
            data, ctype = multipart
            req = urllib.request.Request(url, data=data,
                                         headers={"Content-Type": ctype})
        else:
            req = urllib.request.Request(
                url, data=json.dumps(payload or {}).encode(),
                headers={"Content-Type": "application/json"})
        try:
            with self._opener(req, timeout=timeout) as r:
                body = r.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                return {"ok": False, "description": "telegram response too large"}
            return json.loads(body.decode())
        except urllib.error.HTTPError as e:
            try:
                out = json.loads(e.read(MAX_RESPONSE_BYTES + 1).decode())
                if isinstance(out, dict):
                    out.setdefault("error_code", e.code)
                    if out.get("description"):
                        out["description"] = scrub(out["description"], self.token)[:300]
                    return out
            except Exception:
                pass
            return {"ok": False, "description": f"HTTP {e.code}", "error_code": e.code}
        except Exception as e:  # network, timeout, bad JSON...
            return {"ok": False, "description": scrub(str(e), self.token)[:200],
                    "network_error": True}

    def call(self, method: str, payload: dict | None = None, *,
             timeout: float = 35, multipart=None, retries: int | None = None) -> dict:
        """Call the Bot API with bounded retries. Never raises for API or
        network failures; returns the Telegram-shaped dict."""
        attempts = self.max_retries if retries is None else retries
        result: dict = {"ok": False, "description": "not attempted"}
        for i in range(attempts + 1):
            result = self._once(method, payload, timeout, multipart)
            if result.get("ok"):
                return result
            code = result.get("error_code")
            if code == 409:
                return result  # another poller: caller decides the wait
            retryable = (result.get("network_error") or code == 429
                         or (isinstance(code, int) and code >= 500))
            if not retryable or i >= attempts:
                return result
            retry_after = (result.get("parameters") or {}).get("retry_after")
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                wait = min(float(retry_after) + 0.5, 120.0)
            else:
                wait = min(self.backoff_base * (2 ** i), 60.0)
                wait += random.uniform(0, wait * 0.25)  # jitter
            self._log(f"api {method} retry {i + 1}/{attempts} in {wait:.1f}s: "
                      f"{result.get('description')}")
            self._sleep(wait)
        return result

    # -- convenience ----------------------------------------------------
    def send_message(self, chat_id: int, text: str, *, thread=None,
                     reply_to=None, parse_mode=None, reply_markup=None) -> dict:
        payload: dict = {"chat_id": chat_id, "text": text}
        if thread:
            payload["message_thread_id"] = thread
        if reply_to:
            payload["reply_parameters"] = {"message_id": reply_to,
                                           "allow_sending_without_reply": True}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload, timeout=20)

    def answer_callback_query(self, callback_query_id: str, *,
                              text: str | None = None,
                              show_alert: bool = False) -> dict:
        payload: dict = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
            payload["show_alert"] = bool(show_alert)
        return self.call("answerCallbackQuery", payload, timeout=10, retries=0)

    def set_message_reaction(self, chat_id: int, message_id: int,
                             reaction: list, *, is_big: bool = False) -> dict:
        """reaction: [] removes the bot's reaction; otherwise a list with
        one ReactionType (see bridge.interactions.parse_reaction_spec)."""
        payload: dict = {"chat_id": chat_id, "message_id": message_id,
                         "reaction": reaction}
        if is_big:
            payload["is_big"] = True
        return self.call("setMessageReaction", payload, timeout=10, retries=0)

    def edit_message_text(self, chat_id: int, message_id: int, text: str,
                          *, reply_markup=None, parse_mode=None) -> dict:
        payload: dict = {"chat_id": chat_id, "message_id": message_id,
                         "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return self.call("editMessageText", payload, timeout=20)

    def edit_message_reply_markup(self, chat_id: int, message_id: int,
                                  reply_markup=None) -> dict:
        """reply_markup=None/empty removes the inline keyboard."""
        return self.call("editMessageReplyMarkup",
                         {"chat_id": chat_id, "message_id": message_id,
                          "reply_markup": reply_markup
                          or {"inline_keyboard": []}},
                         timeout=10, retries=0)

    def send_chat_action(self, chat_id: int, action: str = "typing",
                         thread=None) -> dict:
        payload: dict = {"chat_id": chat_id, "action": action}
        if thread:
            payload["message_thread_id"] = thread
        return self.call("sendChatAction", payload, timeout=10, retries=0)

    def send_file(self, chat_id: int, kind: str, path: Path, *,
                  caption: str | None = None, thread=None,
                  reply_markup=None) -> dict:
        """kind: photo | voice | audio | video | document | animation."""
        method = {"photo": "sendPhoto", "voice": "sendVoice",
                  "audio": "sendAudio", "video": "sendVideo",
                  "animation": "sendAnimation"}.get(kind, "sendDocument")
        field = kind if kind in ("photo", "voice", "audio", "video",
                                 "animation") else "document"
        boundary = "----bridge" + uuid.uuid4().hex
        parts: list[bytes] = []

        def add(name: str, value) -> None:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="{name}"\r\n\r\n{value}\r\n'.encode())

        add("chat_id", chat_id)
        if thread:
            add("message_thread_id", thread)
        if caption:
            add("caption", caption)
        if reply_markup is not None:
            add("reply_markup", json.dumps(reply_markup))
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{field}"; filename="{path.name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode()
            + path.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        return self.call(method, None, timeout=120,
                         multipart=(b"".join(parts),
                                    f"multipart/form-data; boundary={boundary}"))

    def download_file(self, file_id: str, dest: Path, max_bytes: int) -> dict:
        """getFile + bounded download. Returns {ok, path|description}."""
        info = self.call("getFile", {"file_id": file_id}, timeout=20)
        if not info.get("ok"):
            return {"ok": False, "description": info.get("description", "getFile failed")}
        result = info.get("result") or {}
        size = result.get("file_size") or 0
        if size and size > max_bytes:
            return {"ok": False, "description": f"file too large ({size} bytes)"}
        url = build_file_url(self._current_token(), result.get("file_path", ""))
        try:
            with self._opener(urllib.request.Request(url), timeout=60) as r:
                data = r.read(max_bytes + 1)
        except Exception as e:
            return {"ok": False, "description": scrub(str(e), self.token)[:200]}
        if len(data) > max_bytes:
            return {"ok": False, "description": "file too large (downloaded)"}
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_bytes(data)
        tmp.replace(dest)
        return {"ok": True, "path": str(dest), "bytes": len(data)}
