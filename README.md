# telegram-muse-bridge v2

Connect a Telegram bot to your Muse agent. You message the bot; a small
daemon queues the message as a file; a hook wakes an agent worker only
when work exists (idle cost: zero agent tokens); the worker writes a
reply file; the daemon delivers it — with typing indicator, media both
ways, and Persian/RTL support.

Rewrite of [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge)
(MIT), restructured into tested modules. Queue file format is compatible
with v1, so the worker contract is unchanged.

📖 **آموزش صفر تا صد فارسی قدم‌به‌قدم:** [docs/FA-TUTORIAL.md](docs/FA-TUTORIAL.md)
— از ساخت ربات با BotFather تا تست اول، بدون تجربه‌ی فنی.

## What's better than v1

- **Clean modules** instead of one 1,568-line daemon + 397-line bash hook:
  `bridge/config.py`, `bridge/telegram.py`, `bridge/queue.py`,
  `bridge/textutil.py`, `bridge/daemon.py`, `bridge/hook.py`,
  `bridge/health.py`. The bash hook is now a 6-line wrapper.
- **Credential surrogates first-class**: `bot_token` may be a raw token or
  a Muse `hsurr:...` surrogate; URL building handles both in one code
  path (quote segment → build → unquote), no local string patches. With
  the marker `hsurr:custom.telegram` (your vault connection name), a
  fresh short-lived surrogate is fetched per call (60s cache) instead of
  storing one in config.
- **Typed, validated config** (dataclass): every problem listed at startup.
- **Reliability**: atomic queue writes (tmp+fsync+rename, 0600), offset
  persisted only after durable handling, persisted update_id dedupe (no
  double answers after a crash), poison-update ack after 3 failures,
  claim leases with stale-claim recovery, cancelled-reply tombstones,
  in-file delivery attempts with backoff, poison replies parked in
  `queue/failed/`, single-instance flock, graceful SIGTERM shutdown.
- **Telegram client**: retry with exponential backoff + jitter, honours
  `retry_after` (429), returns 409 immediately, secret scrubbing in logs.
- **Features**: typing indicator while the worker thinks, thinking
  placeholder, photo/voice/audio/video/document both directions
  (largest photo variant, size caps, attachment allowlist root),
  long-message splitting (UTF-16 aware), RTL line wrapping for
  Persian/Arabic/Hebrew, `/start /help /status /ping /cancel`,
  allowlist for users and chats (empty chat list = private chats only).
- **Health CLI**: `python3 -m bridge.health [--json]`.
- **Tests**: 36 offline checks, no network, no real token.

## Quickstart

```bash
cp config.example.json config.json   # edit: your numeric user id
chmod 600 config.json
export TELEGRAM_BOT_TOKEN='123456:ABC...'   # preferred over config file
python3 run_daemon.py
```

Register the wake hook with your agent scheduler every ~5 seconds:

```bash
hooks/queue-wake.sh                  # claim + print {"wake": ...} JSON
hooks/queue-wake.sh --keepalive-only # cron: revive daemon, never claim
```

Wake a worker only when the JSON has `"wake": true`, passing it the
`instruction` + `request_ids`. The worker touches
`queue/claims/<id>.claim` immediately and every ≤60s, reads
`queue/requests/<id>.json`, and writes `queue/replies/<id>.json`
atomically as `{"text": "...", "rich": false}` (optional
`"attachments": [{"type": "photo|voice|video|document",
"file_path": "<path under outbox/>"}]`).

## Security

- The token lives only in the environment or gitignored `config.json`
  (0600). Never commit it, never paste it in chat.
- Only `allowed_user_ids` can queue work; only allowlisted chats can
  receive sends. Strangers are ignored silently.
- Attachments can only be read from `attachment_root` (`outbox/` by
  default); config/log/state files are hard-denied, symlinks can't escape.
- Logs scrub tokens, surrogates and secret-shaped strings.

## Tests

```bash
python3 tests/test_bridge.py
```

## Layout

```
bridge/            config, telegram client, queue, text, daemon, hook, health
run_daemon.py      entry point
hooks/queue-wake.sh
config.example.json
tests/test_bridge.py
README.fa.md       Persian quickstart
```
## Token usage

Oh, and don't worry about tokens 🙂 This bridge doesn't keep your agent awake 24/7 burning through them like some setups do. The hook just takes a quick peek at a small queue file every 5 seconds; your agent only wakes up when a Telegram message actually arrives, and when there's nothing to do, it sleeps — no tokens used at all.

