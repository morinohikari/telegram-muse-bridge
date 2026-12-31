# telegram-muse-bridge

Talk to your Muse agent from Telegram, through your own bot.

I wanted to message my agent from my phone without keeping a model
session running around the clock. The obvious approach — an agent that
polls Telegram itself — burns quota while doing nothing. So the polling
lives in a small Python daemon that costs nothing to run, and the agent
only wakes up when a message actually arrives.

The daemon is split into modules, it survives crashes without answering
the same message twice, and it is covered by offline tests.

Persian speakers: there is a step-by-step tutorial in
[docs/FA-TUTORIAL.md](docs/FA-TUTORIAL.md) and a short version in
[README.fa.md](README.fa.md).

## How it works

```
Telegram ──long poll──▶ daemon ──▶ queue/requests/<id>.json
                                      │
                        hook checks every ~5s, wakes a worker
                        only if a request is waiting
                                      │
                        worker writes queue/replies/<id>.json
                                      │
Telegram ◀──sendMessage── daemon ◀────┘
```

Three pieces, each doing one job:

- **Daemon** (`run_daemon.py`) — long-polls the Bot API, writes each
  accepted message to the queue as a JSON file, sends replies back.
  Shows the typing indicator while a reply is being prepared.
- **Hook** (`hooks/queue-wake.sh`) — a 6-line wrapper your scheduler
  runs every few seconds. If the queue is empty it exits quietly. If a
  request is waiting, it claims it and prints JSON telling the
  scheduler to wake a worker.
- **Worker** — your agent. It reads the request file, does the work,
  and writes a reply file. That's the whole contract; the worker never
  talks to Telegram directly.

Files instead of a database or a socket, on purpose: you can inspect
the queue with `ls`, debug with `cat`, and a crash mid-write can't
corrupt anything because every write is tmp-file + fsync + rename.

## Token usage

A fair question, since it came up when I shared this: does keeping the
bridge connected eat your weekly quota?

No. The daemon and the hook are plain Python and shell — no model
involved. The hook checks a folder every 5 seconds; if it's empty, the
agent never wakes and nothing is spent. Tokens are only used when you
send a message and the agent actually answers, same as chatting in the
app. Idle bridge, zero tokens.

## Requirements

- Python 3.10+ (standard library only, nothing to `pip install`)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- Your numeric Telegram user ID (message
  [@userinfobot](https://t.me/userinfobot) if you don't know it)
- A scheduler that can run a command every few seconds and wake an
  agent worker (this is how Muse hooks work; adapt the hook if
  your setup differs)

## Install

```bash
git clone https://github.com/morinohikari/telegram-muse-bridge.git
cd telegram-muse-bridge
cp config.example.json config.json
chmod 600 config.json
```

Edit `config.json`: put your numeric ID in `allowed_user_ids`. Leave
the token out of the file and pass it through the environment instead:

```bash
export TELEGRAM_BOT_TOKEN='123456:ABC-your-token'
python3 run_daemon.py
```

Send your bot a message. A file should appear in `queue/requests/`.
Then register the hook with your scheduler:

```bash
hooks/queue-wake.sh                  # claim a request, print wake JSON
hooks/queue-wake.sh --keepalive-only # cron: revive the daemon, never claim
```

Wake a worker only when the output contains `"wake": true`, and pass it
the `instruction` and `request_ids` from that JSON.

## The worker contract

1. Touch `queue/claims/<id>.claim` immediately, and again at least
   every 60 seconds while working. The claim is a lease: if it goes
   stale, the bridge assumes the worker died and requeues the request
   instead of leaving you waiting forever.
2. Read `queue/requests/<id>.json`.
3. Write the reply to `queue/replies/<id>.json`, atomically
   (write a temp file, then rename):

```json
{"text": "your reply", "rich": false}
```

Attachments go in the same file. Paths must live under `outbox/`:

```json
{
  "text": "here you go",
  "rich": false,
  "attachments": [{"type": "photo", "file_path": "outbox/chart.png"}]
}
```

`type` is one of `photo`, `voice`, `video`, `document`.

Replies can also carry inline buttons, a reaction, or an edit:

```json
{
  "text": "Ship it?",
  "inline_keyboard": [[{"text": "Yes", "callback_data": "ship:yes"},
                       {"text": "Site", "url": "https://example.com"}]],
  "reaction": "👍",
  "quote_reply": true
}
```

A button tap comes back as a new request with `"kind": "callback_query"`
and the `callback_data` in `text` (the daemon acknowledges the tap
immediately; set `callback_ack_text` for a toast). `"reaction"` reacts
to the request message (`""` removes the bot's reaction; a reaction-only
reply with no text is fine; the worker instruction tells the agent to
always pick one emoji that fits that specific message's meaning/mood),
and `"edit_message_id": <id>` with text
and/or a keyboard edits a bot message instead of sending a new one —
`"inline_keyboard": []` removes its buttons. Invalid button/reaction
specs are parked in `queue/failed/` immediately instead of retried.

Requests describe their context: `reply_to` (the quoted message, an
explicit quote selection, or an external reply), `forward` /
`is_forwarded` (who it was forwarded from — a forwarded `/status` is
queued as a message, never executed as a command), and `instruction`
summarises both in one line. When a user reacts to a message, that
queues a lightweight `"kind": "message_reaction"` request with the
added/removed diff (disable with `"queue_reactions": false`).

## Configuration

Everything lives in `config.json`; invalid values are reported at
startup, all at once, instead of one crash per typo. The options you'll
actually touch:

| Option | What it does |
|---|---|
| `allowed_user_ids` | Numeric IDs allowed to queue work. Everyone else is ignored. |
| `allowed_chat_ids` | Chats the bot may send to. Empty means private chats only. |
| `multi_user` | Opt-in for more than one allowed user. Default `false`: exactly one user, and a longer allowlist is a startup error. |
| `owner_user_id` | The owner (default: first `allowed_user_ids`). Only the owner gets `/status` and chat-wide `/cancel`. |
| `queue_reactions` | Queue `message_reaction` updates as requests. Default `true`. |
| `voice_reply_to_voice` | A voice/audio request gets a spoken voice-note reply (TTS) instead of text. Default `true`; a reply can force it with `"voice": true` or opt out with `"voice": false`. TTS failure falls back to text. See `bridge/tts.py`. |
| `callback_ack_text` | Toast shown when an inline button is tapped. |
| `bot_token` | Prefer the `TELEGRAM_BOT_TOKEN` env var. A Muse `hsurr:...` vault surrogate also works; with the marker `hsurr:custom.telegram`, a fresh short-lived surrogate is fetched per call (cached 60s) so no long-lived secret sits in config. |
| `rich_rtl` | Wrap Persian/Arabic/Hebrew lines for correct RTL rendering. |
| `thinking_text` | Placeholder shown while the worker runs. |
| `typing_indicator` | Show "typing…" while waiting for the reply. |
| `max_download_mb` / `max_upload_mb` | Size caps for media in each direction. |
| `claim_lease_seconds` | How long a worker claim stays valid without a heartbeat. |
| `max_workers` | Requests claimed at once. |
| `approval_watchdog_seconds` | A claimed request unanswered for this many seconds gets one Telegram heads-up that it may be waiting on a Muse approval. Default 240; 0 disables. |

The rest have sane defaults; see `config.example.json`.

## What it handles

- Voice in, voice out: a voice message is answered with a spoken
  voice note (text fallback if synthesis fails). `/voice` picks the
  voice per user with inline buttons — real Persian voices, no
  pitch-shifted stand-ins: Parisa and Mana (Persian female, tiny-ava),
  Persian female 2 and Persian male (tiny-voca), and Maya (English
  female, tiny-ava). Persian text is spoken as Persian; English text
  stays English (Maya). Piper or your own TTS command remain as
  fallbacks when the Persian models are not installed
- Text, photo, voice, audio, video and documents in both directions
  (largest photo variant is downloaded; size caps apply)
- Long replies split on UTF-16 boundaries, so emoji and Persian text
  don't break mid-character
- `/start`, `/help`, `/status`, `/ping`, `/voice`, `/cancel` in the bot
- Inline buttons (taps queue `callback_query` requests), reactions in
  both directions, reply/quote and forward context on every request
- Restarts without double answers: the update offset is only saved
  after a message is durably queued, and processed `update_id`s are
  remembered
- A message that keeps crashing the handler is acknowledged after 3
  attempts instead of blocking the queue forever; a reply that can't
  be delivered is parked in `queue/failed/` after retries with backoff
- Telegram rate limits: honours `retry_after` on 429, backs off with
  jitter, and treats 409 (another poller running) as fatal rather than
  fighting it
- Only one daemon instance at a time (flock), clean shutdown on SIGTERM

## Security notes

- The token belongs in the environment or in gitignored `config.json`
  with mode 600. Never commit it, never paste it into a chat.
- Only `allowed_user_ids` can queue work, and sends only go to
  allowlisted chats. Strangers get silence, not an error message.
  Non-allowlisted senders are logged by ID and username so you can see
  who knocked.
- Single-user by default. Adding a second person requires explicitly
  setting `"multi_user": true`; guests then carry `is_owner: false` on
  their requests, can only cancel their own queued work, and don't get
  `/status`. Treat guest text as untrusted input to your worker.
- Outgoing attachments can only be read from `attachment_root`
  (`outbox/` by default). Config, log and state files are hard-denied,
  and symlinks can't escape the root.
- Logs scrub tokens, surrogates and secret-shaped strings.

## Troubleshooting

**Bot doesn't respond at all.** Check the daemon is running and your ID
is in `allowed_user_ids` — messages from anyone else are dropped
silently by design. `python3 -m bridge.health` shows daemon and queue
state.

**409 Conflict in the log.** Two pollers are using the same bot token.
Telegram allows one. Find the other instance (an old daemon, a webhook)
and stop it.

**Message queued but no reply.** The hook isn't waking a worker, or the
worker isn't writing the reply file. Look in `queue/claims/` — a stale
claim means the worker died; the request gets requeued on its own.

**Replies arrive twice.** Shouldn't happen; if it does, check
`state.json` is writable — dedupe state lives there.

**Persian text renders backwards or broken.** Set `"rich_rtl": true`
and have the worker send `"rich": false` unless it really means
Markdown.

**What about approval prompts?** They can't be approved from
Telegram. The approval card has to be answered in the Muse app
itself — the bridge only carries messages and cannot press Allow for
you. If the same card keeps coming back, choose **Always allow** for
that specific site or recipient when the card offers it, and it will
stop asking every time. Purchases always need a fresh approval.

So you are never left guessing, the bridge runs a watchdog: a claimed
request still unanswered after `approval_watchdog_seconds` (default
240) gets one message in the same chat saying it may be waiting on an
approval, with a button that opens Muse. Once per request only, and
long-running work can trigger it too — hence "may". The worker is also
instructed to prefer approval-free routes (your own servers and APIs
over browser logins, posting, and purchases) and, when a step really
needs an approval, to prepare everything up to that step and say
clearly what is waiting instead of blocking silently.

## Tests

```bash
python3 tests/test_bridge.py   # 46 offline checks, no network, no real token
python3 tests/test_features.py # buttons/reactions/reply/forward/multi-user
python3 -m bridge.health       # daemon + queue status (--json for scripts)
```

## Layout

```
bridge/              config, Telegram client, queue, text handling,
                     daemon, hook logic, health check
run_daemon.py        entry point
hooks/queue-wake.sh  scheduler hook (thin wrapper)
config.example.json  every option, with defaults
tests/test_bridge.py offline test suite
docs/FA-TUTORIAL.md  Persian step-by-step tutorial
README.fa.md         Persian quickstart
```

## Contributing

Issues and pull requests are welcome. If you change behaviour, add a
check to `tests/test_bridge.py` — the suite runs offline in under a
second, so there's no excuse. Please don't commit a real `config.json`,
queue contents, or logs.

## Licence

MIT licence — see [LICENSE](LICENSE).

Voice models are not bundled; if you install them, their licences
apply: tiny-ava v2 (Parisa/Mana/Maya) is CC BY 4.0 by Mehdi
Allahyari / OncillaAI — keep that attribution; tiny-voca-persian
builds on tiny-voca (Apache-2.0) with the persian-g2p-tiny front end
(MIT). Models go in `.tts/fa/{ava,voca}` with a venv at
`.tts/fa-venv` (torch, onnxruntime, soundfile, transformers), or
point `BRIDGE_TTS_FA_DIR` / `BRIDGE_TTS_FA_PYTHON` at your install.
