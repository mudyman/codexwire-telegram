#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "=== CodexWire Telegram Bot Deploy ==="
echo

# 1. Check codex CLI
if ! command -v codex &>/dev/null; then
    echo "ERROR: codex CLI not found. Install OpenAI Codex CLI first."
    exit 1
fi
echo "[OK] codex CLI: $(codex --version 2>/dev/null || echo 'installed')"

# 2. Check Python
if ! command -v python3 &>/dev/null; then
    echo "ERROR: python3 not found."
    exit 1
fi
echo "[OK] python3: $(python3 --version)"

# 3. Setup .env if not exists
if [ ! -f .env ]; then
    echo
    echo "--- Configuration ---"
    read -rp "Telegram Bot Token: " BOT_TOKEN
    read -rp "Allowed User IDs (comma-separated, empty=allow all): " USER_IDS
    read -rp "Default Work Dir [$HOME]: " WORK_DIR
    WORK_DIR="${WORK_DIR:-$HOME}"

    cat > .env <<EOF
TELEGRAM_BOT_TOKEN=${BOT_TOKEN}
ALLOWED_USER_IDS=${USER_IDS}
WORK_DIR=${WORK_DIR}
EOF
    echo "[OK] .env created"
else
    echo "[OK] .env already exists"
fi

# 4. Setup bots.json
if [ ! -f bots.json ]; then
    cp bots.json.example bots.json
    TOKEN=$(grep "^TELEGRAM_BOT_TOKEN=" .env 2>/dev/null | cut -d= -f2- || true)
    if [ -n "$TOKEN" ]; then
        python3 -c "
import json
with open('bots.json') as f:
    data = json.load(f)
data['default']['token'] = '$TOKEN'
with open('bots.json', 'w') as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
"
        echo "[OK] bots.json created from example with token"
    else
        echo "[OK] bots.json created from example - edit token manually"
    fi
elif grep -q "YOUR_BOT_TOKEN_HERE" bots.json 2>/dev/null; then
    TOKEN=$(grep "^TELEGRAM_BOT_TOKEN=" .env 2>/dev/null | cut -d= -f2- || true)
    if [ -n "$TOKEN" ]; then
        python3 -c "
import json
with open('bots.json') as f:
    data = json.load(f)
data['default']['token'] = '$TOKEN'
with open('bots.json', 'w') as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
"
        echo "[OK] bots.json updated with token from .env"
    else
        echo "[WARN] bots.json still has placeholder token. Edit it manually."
    fi
else
    echo "[OK] bots.json already configured"
fi

# 5. Create venv and install dependencies
if [ ! -d .venv ]; then
    python3 -m venv .venv
    echo "[OK] Virtual environment created"
fi

source .venv/bin/activate
pip install -q -r requirements.txt
echo "[OK] Dependencies installed"

# 6. Verify codex auth
echo
echo "--- Codex Auth Check ---"
if codex auth status 2>/dev/null | grep -qi "authenticated\|logged in"; then
    echo "[OK] Codex CLI is authenticated"
else
    echo "[WARN] Codex CLI may not be authenticated. Run: codex auth login"
fi

echo
echo "=== Deploy Complete ==="
echo
echo "To start the bot:"
echo "  ./run.sh"
echo
echo "To install as systemd service (auto-start on boot):"
echo "  ./install-service.sh"
