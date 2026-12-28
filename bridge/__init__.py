"""Telegram <-> Muse file-queue bridge (v2 rewrite).

Architecture:
  Telegram user -> daemon (long-poll) -> queue/requests/<id>.json
  hook (every ~5s) atomically claims pending requests and wakes a worker
  worker -> queue/replies/<id>.json (atomic rename)
  daemon delivers replies/attachments, typing indicator while pending

The bot token never lives in this repo: it comes from the
TELEGRAM_BOT_TOKEN environment variable or a gitignored config.json,
and may be a Muse credential surrogate (``hsurr:...``) instead of a raw
token. Surrogates are first-class: see bridge.telegram.build_url.
"""

__version__ = "2.1.1"
