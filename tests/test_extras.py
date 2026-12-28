#!/usr/bin/env python3
"""Offline tests for transcribe / status_panel / install.sh.

No network, no real token/key, temp dirs only.
Run: python3 tests/test_extras.py
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
for var in ("TELEGRAM_BOT_TOKEN", "GROQ_API_KEY", "OPENAI_API_KEY",
            "BRIDGE_TRANSCRIBE_API_KEY", "BRIDGE_TRANSCRIBE_CMD",
            "BRIDGE_TRANSCRIBE_BACKEND"):
    os.environ.pop(var, None)

from bridge import transcribe as tr
from bridge.queue import atomic_write, load_json
from bridge.status_panel import assert_loopback, collect_status, render_html, serve

PASS = 0


def check(name, cond):
    global PASS
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        sys.exit(1)
    PASS += 1


TMP = Path(tempfile.mkdtemp(prefix="bridge-extras-test-"))


def set_env(**kw):
    for k in list(os.environ):
        if k.startswith("BRIDGE_TRANSCRIBE") or k in (
                "GROQ_API_KEY", "OPENAI_API_KEY"):
            del os.environ[k]
    os.environ.update({k: v for k, v in kw.items() if v is not None})


# --- transcription: command backend (the universal local hook) -------------
audio = TMP / "voice.ogg"
audio.write_bytes(b"fake-ogg-bytes")
fake_cmd = TMP / "fake_transcribe.py"
fake_cmd.write_text(
    "import sys; print('سلام دنیا' if sys.argv[-1].endswith('.ogg')"
    " else 'wrong file')\n")
set_env(BRIDGE_TRANSCRIBE_CMD=f"{sys.executable} {fake_cmd} {{file}}")
check("command backend detected", tr.available_backend()[0] == "command")
result = tr.transcribe_file(audio)
check("command backend transcribes",
      result.text == "سلام دنیا" and result.backend == "command")

fake_json = TMP / "fake_json.py"
fake_json.write_text(
    "import json; print(json.dumps({'text': 'hello', 'language': 'en'}))\n")
set_env(BRIDGE_TRANSCRIBE_CMD=f"{sys.executable} {fake_json}")
result = tr.transcribe_file(audio)  # no {file}: path appended
check("command JSON output + appended path",
      result.text == "hello" and result.language == "en")

# --- transcription: honest unavailable, API never auto-selected ------------
set_env(BRIDGE_TRANSCRIBE_BACKEND="off")
check("off means unavailable", tr.available_backend()[0] is None)
try:
    tr.transcribe_file(audio)
    check("unavailable raises", False)
except tr.TranscriptionUnavailable:
    check("unavailable raises", True)

set_env(GROQ_API_KEY="test-key-not-real")  # auto must NOT pick api
check("api not auto-selected with key present",
      tr.available_backend()[0] != "api")
set_env(BRIDGE_TRANSCRIBE_BACKEND="api", GROQ_API_KEY="test-key-not-real")
backend, detail = tr.available_backend()
check("api explicit opt-in", backend == "api"
      and "test-key-not-real" not in detail)

seen = {}


class FakeResp:
    def read(self):
        return json.dumps({"text": "transcribed via api"}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_opener(req, timeout=None):
    seen["auth"] = req.headers.get("Authorization")
    seen["body"] = req.data
    seen["url"] = req.full_url
    return FakeResp()


result = tr.transcribe_file(audio, opener=fake_opener)
check("api backend transcribes (mocked)",
      result.text == "transcribed via api" and result.backend == "api")
check("api sends auth + file, key not in body",
      seen["auth"] == "Bearer test-key-not-real"
      and b"voice.ogg" in seen["body"]
      and b"test-key-not-real" not in seen["body"])

# --- request enrichment ------------------------------------------------------
queue_dir = TMP / "queue"
for sub in ("requests", "replies", "claims", "outbound", "failed", "media"):
    (queue_dir / sub).mkdir(parents=True)
media_file = queue_dir / "media" / "r1-voice.ogg"
media_file.write_bytes(b"fake-ogg")
req = {"id": "r1", "text": "caption here",
       "media": {"kind": "voice", "path": str(media_file)}}
set_env(BRIDGE_TRANSCRIBE_CMD=f"{sys.executable} {fake_cmd} {{file}}")
check("enrich changes request", tr.enrich_request(req, media_root=queue_dir / "media"))
check("transcript fields set",
      req["transcript_status"] == "done" and req["transcript"] == "سلام دنیا"
      and req["media"]["transcript"] == "سلام دنیا")
check("caption kept, transcript merged into text",
      req["text"].startswith("caption here")
      and "[voice transcript] سلام دنیا" in req["text"])
check("enrich idempotent", not tr.enrich_request(
    req, media_root=queue_dir / "media")
    and req["text"].count("[voice transcript]") == 1)

req2 = {"id": "r2", "text": "", "media": {"kind": "voice",
                                           "path": str(media_file)}}
set_env(BRIDGE_TRANSCRIBE_BACKEND="off")
check("unavailable recorded, text untouched",
      tr.enrich_request(req2, media_root=queue_dir / "media")
      and req2["transcript_status"] == "unavailable" and req2["text"] == "")

outside = TMP / "outside.ogg"
outside.write_bytes(b"x")
req3 = {"id": "r3", "text": "", "media": {"kind": "voice",
                                           "path": str(outside)}}
set_env(BRIDGE_TRANSCRIBE_CMD=f"{sys.executable} {fake_cmd} {{file}}")
check("media path outside queue/media refused",
      tr.enrich_request(req3, media_root=queue_dir / "media")
      and req3["transcript_status"] == "failed")

check("non-voice untouched", not tr.enrich_request(
    {"id": "r4", "text": "hi", "media": {"kind": "photo",
                                         "path": str(media_file)}},
    media_root=queue_dir / "media"))
check("media-pending untouched", not tr.enrich_request(
    {"id": "r5", "text": "", "media_pending": True,
     "media": {"kind": "voice", "path": str(media_file)}},
    media_root=queue_dir / "media"))

# --- watcher (--once semantics) ----------------------------------------------
rid = str(uuid.uuid4())
voice_media = queue_dir / "media" / f"{rid}-voice.ogg"
voice_media.write_bytes(b"fake-ogg")
atomic_write(queue_dir / "requests" / f"{rid}.json",
             {"id": rid, "text": "",
              "media": {"kind": "voice", "path": str(voice_media)}})
rid_done = str(uuid.uuid4())
atomic_write(queue_dir / "requests" / f"{rid_done}.json",
             {"id": rid_done, "text": "",
              "media": {"kind": "voice", "path": str(voice_media)}})
atomic_write(queue_dir / "replies" / f"{rid_done}.json", {"text": "done"})
updated = tr.watch(queue_dir, once=True)
on_disk = load_json(queue_dir / "requests" / f"{rid}.json")
check("watch enriches voice request once",
      updated == 1 and on_disk["transcript_status"] == "done"
      and "سلام دنیا" in on_disk["text"])
check("watch writes transcript sidecar",
      (queue_dir / "media" / f"{rid}.transcript.txt")
      .read_text(encoding="utf-8").strip() == "سلام دنیا")
check("watch skips request with reply",
      "transcript_status" not in load_json(
          queue_dir / "requests" / f"{rid_done}.json"))
check("watch second pass is a no-op", tr.watch(queue_dir, once=True) == 0)

# --- status panel: counts only, no content ------------------------------------
base = TMP / "panel"
(base / "queue" / "requests").mkdir(parents=True)
for sub in ("replies", "claims", "outbound", "failed", "media"):
    (base / "queue" / sub).mkdir(parents=True)
secret = "SECRET-MESSAGE-TEXT-xyz"
atomic_write(base / "queue" / "requests" / "abc.json",
             {"id": "abc", "chat_id": 424242, "text": secret})
atomic_write(base / "queue" / "failed" / "bad.json", {"text": secret})
(base / "queue" / "claims" / "abc.claim").touch()
(base / "heartbeat").write_text("0")
(base / "config.json").write_text(json.dumps(
    {"bot_token": "111:SECRETTOKEN", "queue_dir": "./queue"}))
set_env()
status = collect_status(base)
blob = json.dumps(status) + render_html(status)
check("panel counts queue", status["queue"]["pending_requests"] == 1
      and status["queue"]["failed_parked"] == 1
      and status["queue"]["active_claims"] == 1)
check("panel leaks no content/ids/token",
      secret not in blob and "424242" not in blob
      and "SECRETTOKEN" not in blob and "abc" not in blob)
check("panel daemon down reported", status["ok"] is False
      and status["daemon_alive"] is False)

try:
    assert_loopback("0.0.0.0")
    check("non-loopback bind refused", False)
except SystemExit:
    check("non-loopback bind refused", True)
check("loopback allowed", assert_loopback("127.0.0.1") == "127.0.0.1")

server = serve("127.0.0.1", 0, base=base)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status.json",
                                timeout=5) as resp:
        data = json.loads(resp.read())
        check("panel json endpoint", data["queue"]["pending_requests"] == 1
              and resp.headers.get("Cache-Control") == "no-store")
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
        page = resp.read().decode()
        check("panel html endpoint", "Pending requests" in page
              and secret not in page)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5)
        check("healthz 503 when daemon down", False)
    except urllib.error.HTTPError as e:
        check("healthz 503 when daemon down", e.code == 503)
    try:
        req_post = urllib.request.Request(
            f"http://127.0.0.1:{port}/", data=b"x", method="POST")
        urllib.request.urlopen(req_post, timeout=5)
        check("panel is read-only", False)
    except urllib.error.HTTPError as e:
        check("panel is read-only", e.code == 405)
finally:
    server.shutdown()
    server.server_close()

# --- install.sh ----------------------------------------------------------------
install_copy = TMP / "install-copy"
shutil.copytree(ROOT, install_copy, ignore=shutil.ignore_patterns(
    ".git", "queue", "outbox", "config.json", "daemon.log", "daemon.pid",
    "daemon.instance.lock", "heartbeat", "state.json", "cancelled.json",
    "__pycache__", "*.pyc", "telegram-muse-bridge.service.example"))
env = dict(os.environ, TELEGRAM_BOT_TOKEN="123456789:" + "A" * 35)
env.pop("BRIDGE_USER_ID", None)
proc = subprocess.run(
    ["bash", "install.sh", "--dir", str(install_copy),
     "--user-id", "111222333", "--skip-tests"],
    cwd=install_copy, env=env, capture_output=True, text=True, timeout=60)
check("installer runs", proc.returncode == 0)
cfg_path = install_copy / "config.json"
cfg = json.loads(cfg_path.read_text())
check("installer config correct",
      cfg["allowed_user_ids"] == [111222333]
      and cfg["bot_token"] == "123456789:" + "A" * 35)
check("installer config mode 0600",
      stat.S_IMODE(cfg_path.stat().st_mode) == 0o600)
check("installer queue dirs", (install_copy / "queue" / "requests").is_dir()
      and (install_copy / "outbox").is_dir())
check("installer token not printed",
      "123456789:" not in proc.stdout + proc.stderr)

proc2 = subprocess.run(
    ["bash", "install.sh", "--dir", str(install_copy),
     "--user-id", "999", "--skip-tests"],
    cwd=install_copy, env=env, capture_output=True, text=True, timeout=60)
cfg2 = json.loads(cfg_path.read_text())
check("installer never overwrites config without --force",
      proc2.returncode == 0 and cfg2["allowed_user_ids"] == [111222333])

proc3 = subprocess.run(["bash", "install.sh", "--help"],
                       cwd=install_copy, capture_output=True, text=True,
                       timeout=30)
check("installer --help", proc3.returncode == 0
      and "--user-id" in proc3.stdout)

fresh = TMP / "install-fresh"
proc4 = subprocess.run(
    ["bash", str(install_copy / "install.sh"), "--dir", str(fresh),
     "--user-id", "555", "--no-token", "--skip-tests"],
    cwd=TMP, env={k: v for k, v in env.items()
                  if k != "TELEGRAM_BOT_TOKEN"},
    capture_output=True, text=True, timeout=60)
cfg4 = json.loads((fresh / "config.json").read_text()) \
    if (fresh / "config.json").exists() else {}
check("installer copies to fresh dir, placeholder token",
      proc4.returncode == 0 and cfg4.get("allowed_user_ids") == [555]
      and "PUT_YOUR_BOT_TOKEN" in cfg4.get("bot_token", "")
      and (fresh / "bridge" / "daemon.py").exists()
      and not (fresh / "queue" / "requests" / "abc.json").exists())

print(f"ALL PASS ({PASS} checks)")
