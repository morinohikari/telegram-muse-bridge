#!/usr/bin/env bash
# One-click install for telegram-muse-bridge.
#
#   bash install.sh                 # in a clone, or standalone (clones)
#   bash install.sh --user-id 123456789
#   TELEGRAM_BOT_TOKEN=... bash install.sh --user-id 123456789
#
# The bot token is taken from TELEGRAM_BOT_TOKEN if set, else asked with
# a hidden prompt on YOUR terminal, else left as a placeholder
# (--no-token). It is written only to config.json (mode 0600, gitignored)
# -- never printed, never sent anywhere. Do not paste it in chat/issues.
#
# Flags:
#   --dir DIR       install target (default: this repo, else
#                   ./telegram-muse-bridge)
#   --repo URL      clone source when standalone
#                   (default https://github.com/morinohikari/telegram-muse-bridge)
#   --user-id ID    your numeric Telegram user id (or BRIDGE_USER_ID)
#   --no-token      write placeholder token; fill config.json yourself
#   --force         overwrite existing config.json (backs it up first)
#   --skip-tests    skip the offline test suite
#   --systemd       install + enable a systemd --user service (Linux)
#   --start         start the daemon now (background, daemon.log)
#   -h, --help      this text
set -euo pipefail
umask 077

REPO_URL="${BRIDGE_REPO_URL:-https://github.com/morinohikari/telegram-muse-bridge}"
TARGET_DIR=""
USER_ID="${BRIDGE_USER_ID:-}"
NO_TOKEN=0
FORCE=0
SKIP_TESTS=0
USE_SYSTEMD=0
START=0

usage() { sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) TARGET_DIR="$2"; shift 2 ;;
    --repo) REPO_URL="$2"; shift 2 ;;
    --user-id) USER_ID="$2"; shift 2 ;;
    --no-token) NO_TOKEN=1; shift ;;
    --force) FORCE=1; shift ;;
    --skip-tests) SKIP_TESTS=1; shift ;;
    --systemd) USE_SYSTEMD=1; shift ;;
    --start) START=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown flag: $1 (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# --- prerequisites ---------------------------------------------------------
command -v python3 >/dev/null 2>&1 || die "python3 not found (need 3.10+)"
python3 - <<'PY' || die "python3 3.10+ required"
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY
case "$(uname -s)" in
  Linux|Darwin) ;;
  *) say "warning: untested OS $(uname -s); the daemon uses flock//proc (Linux/macOS). On Windows use WSL." ;;
esac

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_IS_REPO=0
[ -f "$SCRIPT_DIR/bridge/daemon.py" ] && SCRIPT_IS_REPO=1

if [ -z "$TARGET_DIR" ]; then
  if [ "$SCRIPT_IS_REPO" = 1 ]; then TARGET_DIR="$SCRIPT_DIR"
  else TARGET_DIR="$PWD/telegram-muse-bridge"; fi
fi
mkdir -p "$TARGET_DIR"
TARGET_DIR="$(cd "$TARGET_DIR" && pwd)"

# --- get the code ------------------------------------------------------------
if [ -f "$TARGET_DIR/bridge/daemon.py" ]; then
  say "using existing bridge in $TARGET_DIR"
elif [ "$SCRIPT_IS_REPO" = 1 ]; then
  say "copying bridge to $TARGET_DIR"
  python3 - "$SCRIPT_DIR" "$TARGET_DIR" <<'PY'
import shutil, sys
from pathlib import Path
src, dst = Path(sys.argv[1]), Path(sys.argv[2])
ignore = shutil.ignore_patterns(
    ".git", "queue", "outbox", "config.json", "daemon.log", "daemon.pid",
    "daemon.instance.lock", "heartbeat", "state.json", "cancelled.json",
    "__pycache__", "*.pyc")
shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)
PY
else
  command -v git >/dev/null 2>&1 || die "git not found (needed to clone $REPO_URL)"
  say "cloning $REPO_URL -> $TARGET_DIR"
  git clone --depth 1 "$REPO_URL" "$TARGET_DIR"
fi
cd "$TARGET_DIR"

# --- who may talk to the bot -------------------------------------------------
if [ -z "$USER_ID" ]; then
  if [ -t 0 ]; then
    printf 'Your numeric Telegram user id (message @userinfobot to get it): '
    read -r USER_ID
  else
    die "no user id: pass --user-id <id> or set BRIDGE_USER_ID"
  fi
fi
case "$USER_ID" in
  ''|*[!0-9-]*) die "user id must be numeric, got: $USER_ID" ;;
esac

# --- config.json (0600, never overwritten without --force) -------------------
TOKEN=""
if [ "$NO_TOKEN" = 0 ]; then
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
    TOKEN="$TELEGRAM_BOT_TOKEN"
  elif [ -t 0 ]; then
    printf 'Bot token from @BotFather (hidden input, blank = fill later): '
    read -rs TOKEN; printf '\n'
  fi
fi

if [ -f config.json ] && [ "$FORCE" = 0 ]; then
  say "config.json already exists -- keeping it (use --force to replace, with backup)"
else
  if [ -f config.json ]; then
    cp config.json "config.json.bak.$(date +%Y%m%d%H%M%S)"
    say "backed up old config.json"
  fi
  # Token/user id go through the environment, not argv (visible in ps).
  BRIDGE_INSTALL_USER_ID="$USER_ID" BRIDGE_INSTALL_TOKEN="$TOKEN" python3 - <<'PY'
import json, os
from pathlib import Path
example = Path("config.example.json")
cfg = json.loads(example.read_text(encoding="utf-8")) if example.exists() else {}
cfg["allowed_user_ids"] = [int(os.environ["BRIDGE_INSTALL_USER_ID"])]
token = os.environ.get("BRIDGE_INSTALL_TOKEN") or ""
if token:
    cfg["bot_token"] = token
fd = os.open("config.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=4)
    f.write("\n")
os.chmod("config.json", 0o600)
print("wrote config.json (0600)" + ("" if token else
      " -- token placeholder: edit bot_token or set TELEGRAM_BOT_TOKEN"))
PY
fi
unset TOKEN TELEGRAM_BOT_TOKEN || true

mkdir -p queue/requests queue/replies queue/claims queue/outbound \
         queue/failed queue/media outbox
chmod +x hooks/queue-wake.sh run_daemon.py 2>/dev/null || true

# --- verify ------------------------------------------------------------------
if [ "$SKIP_TESTS" = 0 ]; then
  say "running offline tests..."
  if python3 tests/test_bridge.py >/dev/null; then
    say "tests/test_bridge.py: PASS"
  else
    die "tests/test_bridge.py FAILED -- not a healthy install; run it directly to see why"
  fi
  if [ -f tests/test_extras.py ]; then
    if python3 tests/test_extras.py >/dev/null; then
      say "tests/test_extras.py: PASS"
    else
      die "tests/test_extras.py FAILED -- run it directly to see why"
    fi
  fi
fi

# --- optional systemd user service -------------------------------------------
cat > telegram-muse-bridge.service.example <<EOF
[Unit]
Description=telegram-muse-bridge daemon
After=network-online.target

[Service]
WorkingDirectory=$TARGET_DIR
ExecStart=$(command -v python3) -u $TARGET_DIR/run_daemon.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
if [ "$USE_SYSTEMD" = 1 ]; then
  command -v systemctl >/dev/null 2>&1 || die "systemctl not found"
  mkdir -p "$HOME/.config/systemd/user"
  cp telegram-muse-bridge.service.example \
     "$HOME/.config/systemd/user/telegram-muse-bridge.service"
  systemctl --user daemon-reload
  systemctl --user enable --now telegram-muse-bridge.service
  say "systemd user service enabled (systemctl --user status telegram-muse-bridge)"
fi

if [ "$START" = 1 ] && [ "$USE_SYSTEMD" = 0 ]; then
  if grep -q 'PUT_YOUR_BOT_TOKEN' config.json; then
    say "not starting: config.json still has the placeholder token"
  else
    nohup python3 -u run_daemon.py >>daemon.log 2>&1 &
    say "daemon started in background (pid $!, log: daemon.log)"
  fi
fi

say ""
say "Done. Next steps:"
say "  1. Start the daemon:        cd $TARGET_DIR && python3 run_daemon.py"
say "     (or re-run with --start, or --systemd on Linux)"
say "  2. Register the wake hook with your agent scheduler, every ~5s:"
say "       $TARGET_DIR/hooks/queue-wake.sh"
say "     Wake a worker only when its JSON has \"wake\": true."
say "  3. Message your bot on Telegram, then check health:"
say "       python3 -m bridge.health"
say "       python3 -m bridge.status_panel   # local-only panel, 127.0.0.1:8765"
say "  Voice transcription (optional): python3 -m bridge.transcribe --check"
