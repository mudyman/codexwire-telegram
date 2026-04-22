import os
import json
import asyncio
import logging
import tempfile
from collections import defaultdict

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters,
)

load_dotenv()

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

ALLOWED_IDS = set()
_raw = os.environ.get("ALLOWED_USER_IDS", "")
if _raw:
    ALLOWED_IDS = {int(x.strip()) for x in _raw.split(",") if x.strip()}

DEFAULT_WORK_DIR = os.environ.get("WORK_DIR", "/home/monero")
IMAGE_DIR = os.path.join(tempfile.gettempdir(), "tg_codex_images")
os.makedirs(IMAGE_DIR, exist_ok=True)

CY_PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Multi-bot config ────────────────────────────────────────────────────────
BOT_CONFIGS: dict[str, dict] = {}

def load_bot_configs():
    global BOT_CONFIGS
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bots.json")
    env_json = os.environ.get("BOTS_JSON")

    if env_json:
        try:
            BOT_CONFIGS = json.loads(env_json)
        except json.JSONDecodeError:
            log.error("Failed to parse BOTS_JSON env var")
            BOT_CONFIGS = {}
    elif os.path.exists(config_path):
        try:
            with open(config_path) as f:
                BOT_CONFIGS = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log.error("Failed to load bots.json: %s", e)
            BOT_CONFIGS = {}

    if not BOT_CONFIGS:
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        if token:
            BOT_CONFIGS = {
                "default": {
                    "token": token,
                    "name": "Codex Bot",
                    "description": "Codex CLI 助手",
                }
            }

load_bot_configs()

# ── Per-user state ──────────────────────────────────────────────────────────

class UserState:
    def __init__(self, bot_name: str = "default"):
        self.session_id: str | None = None
        self.work_dir: str = DEFAULT_WORK_DIR
        self.model: str | None = None
        self.sandbox: str | None = None
        self.bot_name: str = bot_name
        self.last_cost: dict | None = None

        cfg = BOT_CONFIGS.get(bot_name, {})
        if cfg.get("model"):
            self.model = cfg["model"]
        if cfg.get("work_dir"):
            self.work_dir = cfg["work_dir"]
        if cfg.get("sandbox"):
            self.sandbox = cfg["sandbox"]

states: dict[tuple[str, int], UserState] = {}


def get_state(uid: int, bot_name: str = "default") -> UserState:
    key = (bot_name, uid)
    if key not in states:
        states[key] = UserState(bot_name)
    return states[key]


def check_user(user_id: int) -> bool:
    if not ALLOWED_IDS:
        return True
    return user_id in ALLOWED_IDS


# ── Image download ──────────────────────────────────────────────────────────

async def download_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str | None:
    if not update.message or not update.message.photo:
        return None
    photo = update.message.photo[-1]
    file = await photo.get_file()
    filename = f"{photo.file_unique_id}.jpg"
    filepath = os.path.join(IMAGE_DIR, filename)
    await file.download_to_drive(filepath)
    log.info("Downloaded photo to %s", filepath)
    return filepath


# ── Codex CLI runner ────────────────────────────────────────────────────────

async def run_codex(prompt: str, state: UserState, image_path: str | None = None) -> dict:
    """Run codex exec and parse JSONL output."""
    cmd = ["codex", "exec", "--json", "--skip-git-repo-check"]

    cmd.append("--dangerously-bypass-approvals-and-sandbox")

    cmd.extend(["-C", state.work_dir])

    if state.model:
        cmd.extend(["-m", state.model])
    if state.sandbox:
        cmd.extend(["-s", state.sandbox])
    if image_path:
        cmd.extend(["-i", image_path])

    cmd.append(prompt)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=state.work_dir,
    )
    stdout, stderr = await proc.communicate()

    if proc.returncode != 0:
        err = stderr.decode(errors="replace").strip()
        log.error("Codex error: %s", err)
        return {"error": err or f"exit code {proc.returncode}"}

    # Parse JSONL output
    result_text = ""
    thread_id = None
    usage = None

    for line in stdout.decode(errors="replace").strip().split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            etype = event.get("type", "")

            if etype == "thread.started":
                thread_id = event.get("thread_id")

            elif etype == "item.completed":
                item = event.get("item", {})
                if item.get("type") == "agent_message":
                    result_text = item.get("text", "")

            elif etype == "turn.completed":
                usage = event.get("usage")

        except json.JSONDecodeError:
            continue

    if usage:
        state.last_cost = {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "model": state.model or "default",
        }

    return {
        "result": result_text or "(无输出)",
        "session_id": thread_id,
    }


async def run_codex_resume(prompt: str, state: UserState) -> dict:
    """Resume a codex session."""
    if not state.session_id:
        return await run_codex(prompt, state)

    cmd = [
        "codex", "exec", "resume",
        state.session_id,
        prompt,
        "--json",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
    ]

    if state.model:
        cmd.extend(["-m", state.model])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=state.work_dir,
    )
    stdout, stderr = await proc.communicate()

    if proc.returncode != 0:
        err = stderr.decode(errors="replace").strip()
        log.error("Codex resume error: %s", err)
        return {"error": err or f"exit code {proc.returncode}"}

    result_text = ""
    thread_id = state.session_id
    usage = None

    for line in stdout.decode(errors="replace").strip().split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            etype = event.get("type", "")
            if etype == "thread.started":
                thread_id = event.get("thread_id", thread_id)
            elif etype == "item.completed":
                item = event.get("item", {})
                if item.get("type") == "agent_message":
                    result_text = item.get("text", "")
            elif etype == "turn.completed":
                usage = event.get("usage")
        except json.JSONDecodeError:
            continue

    if usage:
        state.last_cost = {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "model": state.model or "default",
        }

    return {
        "result": result_text or "(无输出)",
        "session_id": thread_id,
    }


async def run_codex_simple(args: list[str], cwd: str | None = None) -> str:
    cmd = ["codex"] + args
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd or DEFAULT_WORK_DIR,
    )
    stdout, stderr = await proc.communicate()
    out = stdout.decode(errors="replace").strip()
    err = stderr.decode(errors="replace").strip()
    if proc.returncode != 0 and not out:
        return f"Error: {err or f'exit code {proc.returncode}'}"
    return out or err or "(no output)"


# ── InlineKeyboard menus ─────────────────────────────────────────────────────

def build_main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 新对话", callback_data="session:clear"),
            InlineKeyboardButton("📋 会话管理", callback_data="menu:sessions"),
        ],
        [
            InlineKeyboardButton("🧠 模型切换", callback_data="menu:models"),
            InlineKeyboardButton("⚙️ 运行配置", callback_data="menu:config"),
        ],
        [
            InlineKeyboardButton("📁 工作目录", callback_data="menu:workdir"),
            InlineKeyboardButton("🔧 系统管理", callback_data="menu:system"),
        ],
    ])


def build_sessions_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📌 当前会话", callback_data="session:info"),
            InlineKeyboardButton("▶️ 继续对话", callback_data="session:continue"),
        ],
        [
            InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:main"),
        ],
    ])


def build_models_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("gpt-5.4", callback_data="model:gpt-5.4"),
            InlineKeyboardButton("o3", callback_data="model:o3"),
        ],
        [
            InlineKeyboardButton("o4-mini", callback_data="model:o4-mini"),
            InlineKeyboardButton("🔄 重置默认", callback_data="model:reset"),
        ],
        [
            InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:main"),
        ],
    ])


def build_config_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🛡 沙箱模式", callback_data="menu:sandbox"),
            InlineKeyboardButton("📊 查看配置", callback_data="sys:config"),
        ],
        [
            InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:main"),
        ],
    ])


def build_sandbox_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("read-only", callback_data="sandbox:read-only"),
            InlineKeyboardButton("workspace-write", callback_data="sandbox:workspace-write"),
        ],
        [
            InlineKeyboardButton("danger-full-access", callback_data="sandbox:danger-full-access"),
            InlineKeyboardButton("🔄 重置", callback_data="sandbox:reset"),
        ],
        [
            InlineKeyboardButton("🔙 返回", callback_data="menu:config"),
        ],
    ])


def build_workdir_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📂 当前目录", callback_data="workdir:info"),
            InlineKeyboardButton("🔄 重置目录", callback_data="workdir:reset"),
        ],
        [
            InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:main"),
        ],
    ])


def build_system_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📦 版本信息", callback_data="sys:version"),
            InlineKeyboardButton("💵 上次花费", callback_data="sys:cost"),
        ],
        [
            InlineKeyboardButton("🧹 重置所有", callback_data="sys:reset"),
            InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:main"),
        ],
    ])


def build_chat_actions() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("▶️ 继续", callback_data="session:continue"),
            InlineKeyboardButton("🧹 新对话", callback_data="session:clear"),
        ],
    ])


# ── Helpers ─────────────────────────────────────────────────────────────────

async def send_long(reply_text: str, reply_func, max_len: int = 4000):
    if len(reply_text) <= max_len:
        await reply_func(reply_text)
    else:
        for i in range(0, len(reply_text), max_len):
            await reply_func(reply_text[i : i + max_len])


def get_bot_name(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.bot_data.get("bot_name", "default")


def _build_cost_footer(state: UserState) -> str:
    if not state.last_cost:
        return ""
    c = state.last_cost
    parts = []
    if c.get("input_tokens") is not None:
        parts.append(f"in:{c['input_tokens']}")
    if c.get("output_tokens") is not None:
        parts.append(f"out:{c['output_tokens']}")
    if c.get("model"):
        parts.append(c['model'])
    if parts:
        return f"\n\n_{' | '.join(parts)}_"
    return ""


# ── Callback query handler ───────────────────────────────────────────────────

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    uid = query.from_user.id
    if not check_user(uid):
        return

    bot_name = get_bot_name(context)
    state = get_state(uid, bot_name)
    data = query.data

    # Menu navigation
    if data == "menu:main":
        await query.edit_message_reply_markup(reply_markup=build_main_menu())
        return
    if data == "menu:sessions":
        await query.edit_message_reply_markup(reply_markup=build_sessions_menu())
        return
    if data == "menu:models":
        current = state.model or "默认"
        await query.edit_message_text(f"🧠 当前模型: {current}\n\n选择模型:", reply_markup=build_models_menu())
        return
    if data == "menu:config":
        await query.edit_message_reply_markup(reply_markup=build_config_menu())
        return
    if data == "menu:sandbox":
        current = state.sandbox or "默认(danger-full-access)"
        await query.edit_message_text(f"🛡 当前沙箱: {current}\n\n选择模式:", reply_markup=build_sandbox_menu())
        return
    if data == "menu:workdir":
        await query.edit_message_text(f"📁 工作目录: `{state.work_dir}`", parse_mode="Markdown", reply_markup=build_workdir_menu())
        return
    if data == "menu:system":
        await query.edit_message_reply_markup(reply_markup=build_system_menu())
        return

    # Model switching
    if data.startswith("model:"):
        val = data.split(":", 1)[1]
        if val == "reset":
            state.model = None
            await query.edit_message_text("✅ 模型已重置为默认。", reply_markup=build_main_menu())
        else:
            state.model = val
            await query.edit_message_text(f"✅ 模型已设置为: {val}", reply_markup=build_main_menu())
        return

    # Sandbox
    if data.startswith("sandbox:"):
        val = data.split(":", 1)[1]
        if val == "reset":
            state.sandbox = None
            await query.edit_message_text("✅ 沙箱已重置为默认。", reply_markup=build_config_menu())
        else:
            state.sandbox = val
            await query.edit_message_text(f"✅ 沙箱已设置为: {val}", reply_markup=build_config_menu())
        return

    # Session operations
    if data.startswith("session:"):
        action = data.split(":", 1)[1]

        if action == "clear":
            state.session_id = None
            await query.edit_message_text("✅ 已清除会话，下次消息将开始新对话。", reply_markup=build_main_menu())

        elif action == "info":
            sid = state.session_id
            text = f"📌 当前会话: `{sid}`" if sid else "暂无活跃会话，发消息即可开始。"
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=build_sessions_menu())

        elif action == "continue":
            if not state.session_id:
                await query.edit_message_text("❌ 当前没有活跃会话。", reply_markup=build_sessions_menu())
                return
            await query.edit_message_text("⏳ 正在继续对话...")
            result = await run_codex_resume("继续", state)
            new_sid = result.get("session_id")
            if new_sid:
                state.session_id = new_sid
            if "error" in result:
                await query.edit_message_text(f"❌ 错误: {result['error'][:3500]}", reply_markup=build_chat_actions())
                return
            reply = result.get("result", "(无输出)")
            footer = _build_cost_footer(state)
            full_reply = (reply + footer)[:3900]
            try:
                await query.edit_message_text(full_reply, parse_mode="Markdown", reply_markup=build_chat_actions())
            except Exception:
                await query.edit_message_text(full_reply, reply_markup=build_chat_actions())
        return

    # Workdir
    if data.startswith("workdir:"):
        action = data.split(":", 1)[1]
        if action == "info":
            await query.edit_message_text(f"📁 当前目录: `{state.work_dir}`", parse_mode="Markdown", reply_markup=build_workdir_menu())
        elif action == "reset":
            state.work_dir = DEFAULT_WORK_DIR
            await query.edit_message_text(f"✅ 工作目录已重置为: `{DEFAULT_WORK_DIR}`", parse_mode="Markdown", reply_markup=build_workdir_menu())
        return

    # System commands
    if data.startswith("sys:"):
        action = data.split(":", 1)[1]

        if action == "version":
            output = await run_codex_simple(["--version"])
            await query.edit_message_text(f"📦 Codex CLI 版本: {output}", reply_markup=build_system_menu())

        elif action == "cost":
            if state.last_cost:
                c = state.last_cost
                lines = []
                if c.get("input_tokens") is not None:
                    lines.append(f"📥 输入: {c['input_tokens']} tokens")
                if c.get("cached_input_tokens") is not None:
                    lines.append(f"💾 缓存: {c['cached_input_tokens']} tokens")
                if c.get("output_tokens") is not None:
                    lines.append(f"📤 输出: {c['output_tokens']} tokens")
                if c.get("model"):
                    lines.append(f"🧠 模型: {c['model']}")
                await query.edit_message_text("\n".join(lines), reply_markup=build_system_menu())
            else:
                await query.edit_message_text("暂无花费记录。", reply_markup=build_system_menu())

        elif action == "config":
            config = {
                "bot": state.bot_name,
                "session_id": state.session_id or "(无)",
                "work_dir": state.work_dir,
                "model": state.model or "(默认)",
                "sandbox": state.sandbox or "(默认)",
            }
            text = "⚙️ 当前配置:\n\n"
            for k, v in config.items():
                text += f"  {k}: {v}\n"
            await query.edit_message_text(text, reply_markup=build_config_menu())

        elif action == "reset":
            states[(bot_name, uid)] = UserState(bot_name)
            await query.edit_message_text("✅ 所有配置已重置为默认值。", reply_markup=build_main_menu())
        return


# ── Command handlers ────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    bot_name = get_bot_name(context)
    cfg = BOT_CONFIGS.get(bot_name, {})
    desc = cfg.get("description", "Codex CLI 助手")

    help_text = (
        f"🤖 {cfg.get('name', 'Codex Bot')}\n"
        f"_{desc}_\n\n"
        "直接发消息给我，我会通过 Codex CLI 执行。\n"
        "发送图片+文字，我可以识别图片内容。\n\n"
        "👇 点击下方按钮快速操作，或使用 / 命令"
    )
    await update.message.reply_text(help_text, parse_mode="Markdown", reply_markup=build_main_menu())


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    await start(update, context)


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    await update.message.reply_text("👇 选择操作:", reply_markup=build_main_menu())


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    state.session_id = None
    await update.message.reply_text("✅ 已清除会话，下次消息将开始新对话。")


async def session_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    sid = state.session_id
    if sid:
        await update.message.reply_text(f"📌 当前会话: `{sid}`", parse_mode="Markdown")
    else:
        await update.message.reply_text("暂无活跃会话，发消息即可开始。")


async def continue_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    if not state.session_id:
        await update.message.reply_text("❌ 当前没有活跃会话。")
        return
    result = await run_codex_resume("继续", state)
    new_sid = result.get("session_id")
    if new_sid:
        state.session_id = new_sid
    reply = result.get("result", "(无输出)")
    if "error" in result:
        await update.message.reply_text(f"❌ 错误: {result['error'][:4000]}")
        return
    await send_long(reply, update.message.reply_text)


async def model_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    if not context.args:
        current = state.model or "(默认)"
        await update.message.reply_text(
            f"当前模型: {current}\n\n"
            "用法: /model <模型名>\n"
            "常用: gpt-5.4, o3, o4-mini\n"
            "/model reset - 重置为默认"
        )
        return
    val = context.args[0]
    if val.lower() in ("reset", "default", "clear"):
        state.model = None
        await update.message.reply_text("✅ 模型已重置为默认。")
    else:
        state.model = val
        await update.message.reply_text(f"✅ 模型已设置为: `{val}`", parse_mode="Markdown")


async def sandbox_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    if not context.args:
        current = state.sandbox or "(默认 - danger-full-access)"
        await update.message.reply_text(
            f"当前沙箱模式: {current}\n\n"
            "用法: /sandbox <模式>\n"
            "可选: read-only, workspace-write, danger-full-access\n"
            "/sandbox reset - 重置为默认"
        )
        return
    val = context.args[0]
    valid = {"read-only", "workspace-write", "danger-full-access", "reset", "clear"}
    if val not in valid:
        await update.message.reply_text(f"❌ 无效模式: {val}")
        return
    if val in ("reset", "clear"):
        state.sandbox = None
        await update.message.reply_text("✅ 沙箱已重置为默认。")
    else:
        state.sandbox = val
        await update.message.reply_text(f"✅ 沙箱已设置为: {val}")


async def cd_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    if not context.args:
        await update.message.reply_text(
            f"📁 当前工作目录: `{state.work_dir}`\n\n"
            "用法: /cd <路径>\n/cd reset - 重置为默认"
        )
        return
    val = " ".join(context.args)
    if val.lower() in ("reset", "default"):
        state.work_dir = DEFAULT_WORK_DIR
        await update.message.reply_text(f"✅ 工作目录已重置为: `{DEFAULT_WORK_DIR}`", parse_mode="Markdown")
    else:
        expanded = os.path.expanduser(val)
        if os.path.isdir(expanded):
            state.work_dir = expanded
            await update.message.reply_text(f"✅ 工作目录已切换为: `{expanded}`", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"❌ 目录不存在: {expanded}")


async def config_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    config = {
        "bot": state.bot_name,
        "session_id": state.session_id or "(无)",
        "work_dir": state.work_dir,
        "model": state.model or "(默认)",
        "sandbox": state.sandbox or "(默认)",
    }
    text = "⚙️ 当前配置:\n\n"
    for k, v in config.items():
        text += f"  {k}: {v}\n"
    await update.message.reply_text(text)


async def cost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    state = get_state(uid, get_bot_name(context))
    if state.last_cost:
        c = state.last_cost
        lines = []
        if c.get("input_tokens") is not None:
            lines.append(f"📥 输入: {c['input_tokens']} tokens")
        if c.get("cached_input_tokens") is not None:
            lines.append(f"💾 缓存: {c['cached_input_tokens']} tokens")
        if c.get("output_tokens") is not None:
            lines.append(f"📤 输出: {c['output_tokens']} tokens")
        if c.get("model"):
            lines.append(f"🧠 模型: {c['model']}")
        await update.message.reply_text("\n".join(lines))
    else:
        await update.message.reply_text("暂无花费记录。")


async def version_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    output = await run_codex_simple(["--version"])
    await update.message.reply_text(f"📦 Codex CLI 版本: {output}")


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not check_user(update.effective_user.id):
        return
    uid = update.effective_user.id
    bot_name = get_bot_name(context)
    states[(bot_name, uid)] = UserState(bot_name)
    await update.message.reply_text("✅ 所有配置已重置为默认值。")


# ── Chat handler ────────────────────────────────────────────────────────────

async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    uid = update.effective_user.id
    if not check_user(uid):
        return

    bot_name = get_bot_name(context)
    state = get_state(uid, bot_name)

    user_text = update.message.text or update.message.caption or ""
    image_path = None

    try:
        if update.message.photo:
            image_path = await download_photo(update, context)
            if not user_text:
                user_text = "请描述这张图片的内容"

        if not user_text and not image_path:
            return

        msg = await update.message.reply_text("⏳ Codex 处理中...")

        if state.session_id:
            result = await run_codex_resume(user_text, state)
        else:
            result = await run_codex(user_text, state=state, image_path=image_path)

        if "error" in result:
            await msg.edit_text(f"❌ 错误: {result['error'][:4000]}")
            return

        reply = result.get("result", "(无输出)")
        new_sid = result.get("session_id")

        if new_sid:
            state.session_id = new_sid

        footer = _build_cost_footer(state)
        full_reply = reply + footer
        actions = build_chat_actions()

        if len(full_reply) > 4000:
            await msg.delete()
            chunks = [full_reply[i : i + 4000] for i in range(0, len(full_reply), 4000)]
            for i, chunk in enumerate(chunks):
                if i == len(chunks) - 1:
                    try:
                        await update.message.reply_text(chunk, parse_mode="Markdown", reply_markup=actions)
                    except Exception:
                        await update.message.reply_text(chunk, reply_markup=actions)
                else:
                    try:
                        await update.message.reply_text(chunk, parse_mode="Markdown")
                    except Exception:
                        await update.message.reply_text(chunk)
        else:
            try:
                await msg.edit_text(full_reply, parse_mode="Markdown", reply_markup=actions)
            except Exception:
                await msg.edit_text(full_reply, reply_markup=actions)

    except Exception as e:
        log.error("Error: %s", e, exc_info=True)
        await update.message.reply_text(f"❌ 错误: {e}")


# ── Register handlers ──────────────────────────────────────────────────────

def register_handlers(app, bot_name: str):
    app.bot_data["bot_name"] = bot_name

    app.add_handler(CallbackQueryHandler(callback_handler))

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("clear", clear_cmd))
    app.add_handler(CommandHandler("session", session_cmd))
    app.add_handler(CommandHandler("continue", continue_cmd))
    app.add_handler(CommandHandler("model", model_cmd))
    app.add_handler(CommandHandler("sandbox", sandbox_cmd))
    app.add_handler(CommandHandler("cd", cd_cmd))
    app.add_handler(CommandHandler("config", config_cmd))
    app.add_handler(CommandHandler("cost", cost_cmd))
    app.add_handler(CommandHandler("version", version_cmd))
    app.add_handler(CommandHandler("reset", reset_cmd))

    app.add_handler(MessageHandler(
        (filters.TEXT | filters.PHOTO) & ~filters.COMMAND, chat
    ))


# ── Main ────────────────────────────────────────────────────────────────────

async def post_init(application):
    bot_name = application.bot_data.get("bot_name", "default")
    commands = [
        BotCommand("menu", "打开功能菜单"),
        BotCommand("clear", "开始新对话"),
        BotCommand("session", "查看当前会话"),
        BotCommand("continue", "继续最近对话"),
        BotCommand("model", "查看/切换模型"),
        BotCommand("sandbox", "查看/设置沙箱模式"),
        BotCommand("cd", "查看/切换工作目录"),
        BotCommand("config", "查看当前完整配置"),
        BotCommand("cost", "查看上次调用花费"),
        BotCommand("version", "Codex CLI 版本"),
        BotCommand("reset", "重置所有配置"),
        BotCommand("help", "查看帮助"),
    ]
    try:
        await application.bot.set_my_commands(commands)
        log.info("Set %d commands for bot: %s", len(commands), bot_name)
    except Exception as e:
        log.error("Failed to set commands for bot %s: %s", bot_name, e)


def main():
    if not BOT_CONFIGS:
        log.error("No bot configurations found. Set TELEGRAM_BOT_TOKEN or create bots.json")
        return

    if len(BOT_CONFIGS) == 1:
        bot_name, cfg = next(iter(BOT_CONFIGS.items()))
        token = cfg["token"]
        app = ApplicationBuilder().token(token).post_init(post_init).build()
        register_handlers(app, bot_name)
        log.info("Starting single bot: %s (%s)", bot_name, cfg.get("name", "unnamed"))
        app.run_polling()
    else:
        import telegram.ext as ext

        async def run_all_bots():
            apps = []
            for bot_name, cfg in BOT_CONFIGS.items():
                token = cfg["token"]
                if not token or token.startswith("YOUR_"):
                    log.warning("Skipping bot %s: no valid token", bot_name)
                    continue
                app = ApplicationBuilder().token(token).post_init(post_init).build()
                register_handlers(app, bot_name)
                try:
                    await app.initialize()
                except Exception as e:
                    log.error("Failed to initialize bot %s: %s", bot_name, e)
                    continue
                await app.start()
                if app.updater:
                    await app.updater.start_polling()
                apps.append(app)
                log.info("Started bot: %s (%s)", bot_name, cfg.get("name", "unnamed"))

            if not apps:
                log.error("No bots could be started!")
                return

            log.info("All %d bots started. Press Ctrl+C to stop.", len(apps))
            try:
                while True:
                    await asyncio.sleep(1)
            except (KeyboardInterrupt, SystemExit):
                log.info("Shutting down...")
            finally:
                for app in apps:
                    if app.updater:
                        await app.updater.stop()
                    await app.stop()
                    await app.shutdown()

        asyncio.run(run_all_bots())


if __name__ == "__main__":
    main()
