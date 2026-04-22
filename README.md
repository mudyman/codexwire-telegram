# CodexWire - Telegram Bot for OpenAI Codex CLI

Telegram bot wrapping OpenAI Codex CLI (`codex exec`), providing chat interface with session management, model switching, and image recognition.

## Quick Start

```bash
git clone <repo-url> codexwire-telegram
cd codexwire-telegram
./deploy.sh
```

## Manual Setup

```bash
cp .env.example .env
cp bots.json.example bots.json
# Edit with your tokens
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./run.sh
```

## Configuration

### .env

| Variable | Description |
|----------|-------------|
| `TELEGRAM_BOT_TOKEN` | Bot token (fallback if no bots.json) |
| `ALLOWED_USER_IDS` | Comma-separated Telegram user IDs |
| `WORK_DIR` | Default working directory |

### bots.json (Multi-Bot)

```json
{
  "default": {
    "token": "BOT_TOKEN",
    "name": "Codex Bot",
    "description": "Codex CLI 助手"
  },
  "coder": {
    "token": "BOT_TOKEN_2",
    "name": "Coder Bot",
    "model": "o3",
    "sandbox": "workspace-write"
  }
}
```

Bot-level defaults: `model`, `sandbox`, `work_dir`

## Commands

| Command | Description |
|---------|-------------|
| `/menu` | Open interactive menu |
| `/clear` | Start new conversation |
| `/model <name>` | Switch model (gpt-5.4/o3/o4-mini) |
| `/sandbox <mode>` | Set sandbox mode |
| `/cd <path>` | Change working directory |
| `/session` | View current session |
| `/continue` | Continue last session |
| `/config` | View all settings |
| `/cost` | View last call token usage |
| `/reset` | Reset all settings |

## Differences from ClaudeWire

- Uses `codex exec --json` instead of `claude -p --output-format json`
- JSONL output parsing (thread.started, item.completed, turn.completed)
- Session resume via `codex exec resume <session_id>`
- Sandbox modes instead of permission modes
- Token usage tracking (input/output/cached tokens)

## Prerequisites

- Python 3.10+
- OpenAI Codex CLI (`npm install -g @openai/codex`)
- Codex authenticated (`codex login`)
- Telegram Bot Token (from @BotFather)

## Systemd Service

```bash
./install-service.sh
```