import os
import sys
import re
import json
import shlex
import zipfile
import shutil
import signal
import asyncio
import nest_asyncio
import psutil
import subprocess
import traceback
from pathlib import Path
from datetime import datetime, timedelta

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ==================== CONFIG ====================
BOT_TOKEN = "7482601603:AAGiqhkKD52F-zZQr4_eIo6QsyINWBOyMdI"   # <-- set your bot token
OWNER_ID = 5521384459               # <-- set your Telegram UID (int)
# track current working directory per runtime
SCRIPTS_PATH = "/sdcard/Download"
CURRENT_PATH = SCRIPTS_PATH  # must come after
SESSIONS_META_FILE = os.path.join(SCRIPTS_PATH, "sessions_meta.json")
REPO_PATH = os.path.join(SCRIPTS_PATH, "repos")
ANIM_PATH = os.path.join(SCRIPTS_PATH, "anim")
os.makedirs(REPO_PATH, exist_ok=True)
os.makedirs(ANIM_PATH, exist_ok=True)
COADMIN_FILE = os.path.join(SCRIPTS_PATH, "coadmins.json")
BAN_FILE = os.path.join(SCRIPTS_PATH, "banned.json")
HOSTED_JSON = os.path.join(SCRIPTS_PATH, "hosted_bots.json")
SESSION_READ_TIMEOUT = 0.1
MAX_MESSAGE_CHARS = 3900
# ================================================
BOT_VERSION = "v2.0.0"
UPDATE_URL = "https://raw.githubusercontent.com/yourusername/yourrepo/main/termux_tele.py"
VERSION_URL = "https://raw.githubusercontent.com/yourusername/yourrepo/main/version.txt"
# Global state
SESSIONS = {}   # name -> asyncio subprocess
SESSIONS_META = {}  # name -> {created, history}
nest_asyncio.apply()  # allow nested loops in Termux environment

HOSTED_BOTS = {}  # filename -> pid (persisted)
os.makedirs(SCRIPTS_PATH, exist_ok=True)

# Ensure storage files exist
if not os.path.exists(COADMIN_FILE):
    with open(COADMIN_FILE, "w") as f:
        json.dump({"coadmins": []}, f)
if not os.path.exists(BAN_FILE):
    with open(BAN_FILE, "w") as f:
        json.dump({}, f)
if not os.path.exists(HOSTED_JSON):
    with open(HOSTED_JSON, "w") as f:
        json.dump({}, f)

# load persisted hosted bots
try:
    with open(HOSTED_JSON, "r") as f:
        HOSTED_BOTS = json.load(f)
except Exception:
    HOSTED_BOTS = {}


# ------------------ Utilities ------------------
def load_coadmins():
    try:
        with open(COADMIN_FILE, "r") as f:
            data = json.load(f)
            return data.get("coadmins", [])
    except Exception:
        return []


def save_coadmins(coadmins):
    with open(COADMIN_FILE, "w") as f:
        json.dump({"coadmins": coadmins}, f, indent=2)


def load_bans():
    try:
        with open(BAN_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_bans(bans):
    with open(BAN_FILE, "w") as f:
        json.dump(bans, f, indent=2)


def persist_hosted():
    try:
        with open(HOSTED_JSON, "w") as f:
            json.dump(HOSTED_BOTS, f, indent=2)
    except Exception:
        pass

def persist_sessions():
    """Save all session metadata to JSON file."""
    try:
        with open(SESSIONS_META_FILE, "w") as f:
            json.dump(SESSIONS_META, f, indent=2)
    except Exception:
        pass

def is_owner(uid):
    return int(uid) == int(OWNER_ID)


def is_coadmin(uid):
    coadmins = load_coadmins()
    return any(int(c.get("uid")) == int(uid) for c in coadmins)


def is_allowed(uid):
    return is_owner(uid) or is_coadmin(uid)



def check_banned(uid):
    bans = load_bans()
    ts = bans.get(str(uid))
    if not ts:
        return False
    try:
        expiry = datetime.fromisoformat(ts)
    except Exception:
        return False
    if datetime.now() < expiry:
        return True
    # expired
    bans.pop(str(uid), None)
    save_bans(bans)
    return False

def get_current_path():
    global CURRENT_PATH
    return CURRENT_PATH

def ban_user(uid, hours=24):
    bans = load_bans()
    bans[str(uid)] = (datetime.now() + timedelta(hours=hours)).isoformat()
    save_bans(bans)


def unban_user(uid):
    bans = load_bans()
    bans.pop(str(uid), None)
    save_bans(bans)


def dangerous_text(s: str):
    """
    Block known dangerous substrings. Used before running or hosting scripts.
    This is conservative — expand or contract to taste.
    """
    if not s:
        return False
    s = s.lower()
    bad = [
        "rm -rf", "rm *", "reboot", "shutdown", ":(){:|:&};:", "dd if=", "mkfs", "fdisk", "wipefs",
        "passwd", "userdel", "deluser", ">: /dev", ">/dev/sd", "shred", "nc -l", "netcat -l",
        "curl http", "wget http", "fork bomb", "chmod 777 /", "rm -rf /", "pv /dev", "mkfs.",
    ]
    return any(token in s for token in bad)


def safe_chunks(text, size=MAX_MESSAGE_CHARS):
    if not text:
        return [""]
    return [text[i:i+size] for i in range(0, len(text), size)]


async def run_shell(cmd_args, timeout=180):
    """
    Run command as list (no shell) asynchronously and return combined stdout+stderr decoded.
    cmd_args should be a list, e.g. ["python3", "/path/to/file.py"]
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        out = (stdout or b"") + (stderr or b"")
        return out.decode(errors="ignore") or "(no output)"
    except asyncio.TimeoutError:
        return "⏰ Timeout: command exceeded allowed time"
    except Exception as e:
        return f"⚠️ Error running command: {e}"


async def safe_send(chat, text):
    """
    Send long text in chunks as Markdown code blocks.
    """
    if text is None:
        text = "(no output)"
    for chunk in safe_chunks(text):
        await chat.send_message(f"```\n{chunk}\n```", parse_mode="MarkdownV2")


def escape_md_v2(s: str):
    if not s:
        return ""
    # Escape Telegram MarkdownV2 special symbols
    return re.sub(r'([_*\[\]()~`>#+\-=|{}.!\\])', r'\\\1', s)



# ---------------- Inline Menu ----------------
async def start_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 You are banned for 24 hours.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized. Ask the owner for access.")

    keyboard = [
        [InlineKeyboardButton("📂 Files", callback_data="menu_files"),
         InlineKeyboardButton("⚙️ System", callback_data="menu_system")],
        [InlineKeyboardButton("💻 Sessions", callback_data="menu_sessions"),
         InlineKeyboardButton("🧠 Admin", callback_data="menu_admin")],
        [InlineKeyboardButton("❓ Help", callback_data="menu_help")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "🤖 *Termux Super Remote Bot*\n\n"
        "Manage your Termux system from Telegram.\n\n"
        "If You Use /run Or /hostbot So First Use /reboot.\n\n"
        "Use the menu buttons below to view commands and quick actions."
    )
    await update.message.reply_text(text, reply_markup=reply_markup)


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    uid = query.from_user.id
    if check_banned(uid):
        return await query.edit_message_text("🚫 You are banned for 24 hours.")
    if not is_allowed(uid):
        return await query.edit_message_text("❌ Unauthorized. Ask the owner for access.")

    # (Same concise menus as earlier)
    if data == "menu_files":
        kb = [
            [InlineKeyboardButton("📁 List files (/ls)", callback_data="act_ls"),
             InlineKeyboardButton("▶️ Run file (/run)", callback_data="act_run")],
            [InlineKeyboardButton("📖 Read file (/read)", callback_data="act_read"),
             InlineKeyboardButton("🗑 Delete file (/del)", callback_data="act_del")],
            [InlineKeyboardButton("📦 Zip folder (/zip)", callback_data="act_zip"),
             InlineKeyboardButton("📤 Download file (/download)", callback_data="act_download")],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu_main")]
        ]
        await query.edit_message_text("📂 *File Commands:*", reply_markup=InlineKeyboardMarkup(kb), parse_mode="MarkdownV2")
        return

    if data == "menu_system":
        kb = [
            [InlineKeyboardButton("📊 Sysinfo (/sysinfo)", callback_data="act_sysinfo"),
             InlineKeyboardButton("⏱ Time (/time)", callback_data="act_time")],
            [InlineKeyboardButton("📈 Top (/top)", callback_data="act_top"),
             InlineKeyboardButton("🔋 Battery (/battery)", callback_data="act_battery")],
            [InlineKeyboardButton("♻️ Reboot bot (/rebootbot)", callback_data="act_rebootbot")],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu_main")]
        ]
        await query.edit_message_text("⚙️ *System Commands:*", reply_markup=InlineKeyboardMarkup(kb), parse_mode="MarkdownV2")
        return

    if data == "menu_sessions":
        kb = [
            [InlineKeyboardButton("➕ New session (/new)", callback_data="act_new"),
             InlineKeyboardButton("✉️ Send to session (/send)", callback_data="act_send")],
            [InlineKeyboardButton("⛔ Ctrl (/ctrl)", callback_data="act_ctrl"),
             InlineKeyboardButton("🧹 Exit (/exit)", callback_data="act_exit")],
            [InlineKeyboardButton("📋 Status (/status)", callback_data="act_status")],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu_main")]
        ]
        await query.edit_message_text("💻 *Session Commands:*", reply_markup=InlineKeyboardMarkup(kb), parse_mode="MarkdownV2")
        return

    if data == "menu_admin":
        kb = [
            [InlineKeyboardButton("➕ Promote coadmin (/adco)", callback_data="act_adco"),
             InlineKeyboardButton("➖ Remove coadmin (/delco)", callback_data="act_delco")],
            [InlineKeyboardButton("📜 List admins (/coadmins)", callback_data="act_coadmins"),
             InlineKeyboardButton("🔒 Ban user (/ban)", callback_data="act_ban")],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu_main")]
        ]
        await query.edit_message_text("🧠 *Admin Commands:*", reply_markup=InlineKeyboardMarkup(kb), parse_mode="MarkdownV2")
        return

    if data == "menu_help" or data == "menu_main":
        kb = [
            [InlineKeyboardButton("📂 Files", callback_data="menu_files"),
             InlineKeyboardButton("⚙️ System", callback_data="menu_system")],
            [InlineKeyboardButton("💻 Sessions", callback_data="menu_sessions"),
             InlineKeyboardButton("🧠 Admin", callback_data="menu_admin")]
        ]
        await query.edit_message_text("🏠 *Main Menu:*", reply_markup=InlineKeyboardMarkup(kb), parse_mode="MarkdownV2")
        return

    if data.startswith("act_"):
        action = data[4:]
        instructions = {
            "ls": "Use command: /ls",
            "run": "Use command: /run <filename>",
            "read": "Use command: /read <filename>",
            "del": "Use command: /del <filename>",
            "zip": "Use command: /zip <folder>",
            "download": "Use command: /download <filename>",
            "sysinfo": "Use command: /sysinfo",
            "time": "Use command: /time",
            "top": "Use command: /top",
            "battery": "Use command: /battery",
            "rebootbot": "Use command: /rebootbot",
            "new": "Create session: `/new <session_name>`",
            "send": "Send to session: `/send <session_name> <command>`",
            "ctrl": "Send control: `/ctrl <session> <c|z|d>` (c=SIGINT,z=SIGTSTP,d=EOF)",
            "exit": "Close session: `/exit <session_name>`",
            "status": "View sessions: `/status`",
            "adco": "Promote: `/adco <uid>`",
            "delco": "Remove coadmin: `/delco <uid>`",
            "coadmins": "List coadmins: `/coadmins`",
            "ban": "Usage: `/ban <uid>` (owner only)"
        }
        text = instructions.get(action, "This action requires a command — see help.")
        await query.edit_message_text(text, parse_mode="MarkdownV2")
        return

    await query.edit_message_text("❓ Unknown menu action. Use /start to open menu.")


# ---------------- Commands implementation ----------------

async def cmd_ls(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")

    try:
        # Get current working directory
        current_path = get_current_path()
        files = [f for f in os.listdir(current_path) if not f.startswith(".")]

        if not files:
            return await update.message.reply_text(
                f"📂 Folder empty.\n📍 Path: `{current_path}`",
                parse_mode="MarkdownV2"
            )

        out = f"📍 *Current Path:*\n`{escape_md_v2(current_path)}`\n\n"
        for i, f in enumerate(files, 1):
            out += f"{i}. `{escape_md_v2(f)}`\n"
        out += f"\n📄 *Total:* {len(files)}"

        await safe_send(update.effective_chat, out)

    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")


async def cmd_read(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /read <filename>")
    filename = context.args[0]
    file_path = os.path.join(get_current_path(), filename)
    if not os.path.exists(file_path):
        return await update.message.reply_text("❌ File not found.")
    if os.path.getsize(file_path) > 2_000_000:
        return await update.message.reply_text("⚠️ File too large to read.")
    try:
        with open(file_path, "r", errors="ignore") as f:
            data = f.read()
        await safe_send(update.effective_chat, data)
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /del <filename>")
    filename = context.args[0]
    file_path = os.path.join(get_current_path(), filename)
    if not os.path.exists(file_path):
        return await update.message.reply_text("❌ File not found.")
    try:
        os.remove(file_path)
        await update.message.reply_text(f"🗑 Deleted {escape_md_v2(filename)}", parse_mode="MarkdownV2")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")

async def cmd_cd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global CURRENT_PATH
    uid = update.effective_user.id

    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized access.")

    # no args? show current directory
    if len(context.args) == 0:
        return await update.message.reply_text(f"📂 Current directory:\n{CURRENT_PATH}")

    new_dir = context.args[0]

    # Allow relative or absolute paths
    if not os.path.isabs(new_dir):
        new_dir = os.path.join(CURRENT_PATH, new_dir)

    # Normalize & verify
    new_dir = os.path.abspath(new_dir)

    # Safety: block system-critical areas
    blocked = ["/", "/system", "/proc", "/dev", "/data"]
    if any(new_dir == b or new_dir.startswith(b + "/") for b in blocked):
        return await update.message.reply_text("🚫 Access to system directories is not allowed!")

    if not os.path.exists(new_dir):
        return await update.message.reply_text("❌ Directory not found.")
    if not os.path.isdir(new_dir):
        return await update.message.reply_text("⚠️ Not a directory.")

    CURRENT_PATH = new_dir
    await update.message.reply_text(f"✅ Changed directory:\n{CURRENT_PATH}")

async def cmd_zip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /zip <folder>")
    folder = context.args[0]
    folder_path = os.path.join(SCRIPTS_PATH, folder)
    if not os.path.isdir(folder_path):
        return await update.message.reply_text("❌ Folder not found.")
    zip_path = os.path.join(SCRIPTS_PATH, f"{folder}.zip")
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _, files in os.walk(folder_path):
                for file in files:
                    full = os.path.join(root, file)
                    zf.write(full, os.path.relpath(full, folder_path))
        await update.message.reply_document(InputFile(zip_path))
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)


async def cmd_download(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /download <filename>")
    filename = context.args[0]
    path = os.path.join(get_current_path(), filename)
    if not os.path.exists(path):
        return await update.message.reply_text("❌ Not found.")
    await update.message.reply_document(InputFile(path))


# --------- /run with safety checks ----------
async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /run <filename>")
    filename = context.args[0]
    file_path = os.path.join(get_current_path(), filename)
    if not os.path.exists(file_path):
        return await update.message.reply_text("❌ File not found.")
    # quick scan of file content for dangerous strings
    try:
        with open(file_path, "r", errors="ignore") as f:
            content = f.read(65536)  # read first 64k
            if dangerous_text(content):
                ban_user(uid, hours=24)
                return await update.message.reply_text("🚫 File contains dangerous patterns. You are banned 24h.")
    except Exception:
        # ignore read errors, but still proceed with caution
        pass
    # detect interpreter
    cmd_args = None
    try:
        with open(file_path, "r", errors="ignore") as f:
            first = f.readline().strip()
            if first.startswith("#!"):
                # use interpreter from shebang
                parts = shlex.split(first[2:])
                cmd_args = parts + [file_path]
    except Exception:
        pass
    if not cmd_args:
        ext = os.path.splitext(filename)[1].lower()
        cmd_args = {
            ".py": ["python3", file_path],
            ".sh": ["bash", file_path],
            ".js": ["node", file_path],
            ".php": ["php", file_path],
            ".pl": ["perl", file_path],
        }.get(ext, [file_path])
    out = await run_shell(cmd_args)
    await safe_send(update.effective_chat, f"📜 Output of {escape_md_v2(filename)}:\n\n{out}")


# ------------- Simple session interface (named interactive processes) -------------
async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /new <name>")
    name = context.args[0]
    if name in SESSIONS:
        return await update.message.reply_text("⚠️ Session name already used.")
    # spawn a shell subprocess
    proc = await asyncio.create_subprocess_shell(
        "/bin/sh",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )
    SESSIONS[name] = proc
    SESSIONS_META[name] = {"created": datetime.now().isoformat(), "history": []}
    persist_sessions()
    # start streaming reader
    asyncio.get_event_loop().create_task(_stream_loop(proc, name, context.bot, update.effective_chat.id))
    await update.message.reply_text(f"✅ Session {name} started.")



async def cmd_send(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) < 2:
        return await update.message.reply_text("Usage: /send <session> <command>")
    name = context.args[0]
    if name not in SESSIONS:
        return await update.message.reply_text("⚠️ Session not found.")
    cmd = " ".join(context.args[1:]) + "\n"
    # don't allow dangerous raw commands in sessions either
    if dangerous_text(cmd):
        ban_user(uid, hours=24)
        return await update.message.reply_text("🚫 Dangerous command detected. You are banned 24h.")
    proc = SESSIONS[name]
    try:
        proc.stdin.write(cmd.encode())
        await proc.stdin.drain()
        SESSIONS_META[name]["history"].append({"time": datetime.now().isoformat(), "cmd": cmd.strip()})
        persist_sessions()
        await update.message.reply_text(f"▶️ Sent to {name}: `{escape_md_v2(cmd.strip())}`", parse_mode="MarkdownV2")
    except Exception as e:
        await update.message.reply_text(f"❌ Error sending to session: {e}")


async def cmd_ctrl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) < 2:
        return await update.message.reply_text("Usage: /ctrl <session> <c|z|d>")
    name = context.args[0]
    op = context.args[1].lower()
    if name not in SESSIONS:
        return await update.message.reply_text("⚠️ Session not found.")
    proc = SESSIONS[name]
    try:
        if op == "c":
            proc.send_signal(signal.SIGINT)
            await update.message.reply_text("Sent SIGINT.")
        elif op == "z":
            proc.send_signal(signal.SIGTSTP)
            await update.message.reply_text("Sent SIGTSTP.")
        elif op == "d":
            proc.stdin.write_eof()
            await update.message.reply_text("Sent EOF.")
        else:
            await update.message.reply_text("Unknown control code.")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")


async def cmd_exit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /exit <session>")
    name = context.args[0]
    proc = SESSIONS.get(name)
    if not proc:
        return await update.message.reply_text("⚠️ Session not found.")
    try:
        proc.terminate()
        await proc.wait()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    SESSIONS.pop(name, None)
    SESSIONS_META.pop(name, None)
    persist_sessions()
    await update.message.reply_text(f"🧹 Session {name} closed.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if not SESSIONS:
        return await update.message.reply_text("📭 No active sessions.")
    out = "💻 *Sessions:* \n\n"
    for name, proc in SESSIONS.items():
        alive = (proc.returncode is None)
        out += f"- `{escape_md_v2(name)}` → PID {getattr(proc, 'pid', 'N/A')} " + ("🟢 running\n" if alive else "🔴 stopped\n")
    await update.message.reply_text(out, parse_mode="MarkdownV2")


import re

# Stream reader for sessions (with ANSI filter)
async def _stream_loop(proc, name, bot, chat_id):
    try:
        reader = proc.stdout
        buffer = []
        last_send = asyncio.get_event_loop().time()

        while True:
            line = await reader.readline()
            if not line:
                if proc.returncode is None:
                    await asyncio.sleep(SESSION_READ_TIMEOUT)
                    continue
                else:
                    break

            text = line.decode(errors="ignore").strip()

            # 🔹 Remove ANSI / terminal control codes (like [H [2J)
            text = re.sub(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', text)

            if not text:
                continue

            buffer.append(text)

            now = asyncio.get_event_loop().time()
            # Send in batch after a short delay or if too long
            if (now - last_send > 1.2) or len(buffer) >= 25:
                msg = "\n".join(buffer)
                try:
                    await bot.send_message(chat_id=chat_id, text=f"📤 [{name}]\n{msg}")
                except Exception:
                    pass
                buffer.clear()
                last_send = now

        # Flush remaining output
        if buffer:
            msg = "\n".join(buffer)
            await bot.send_message(chat_id=chat_id, text=f"📤 [{name}]\n{msg}")

        # Session finished message
        await bot.send_message(chat_id=chat_id, text=f"✅ [{name}] session finished.")

    except Exception as e:
        try:
            await bot.send_message(chat_id=chat_id, text=f"❌ Stream error in [{name}]: {e}")
        except Exception:
            pass

import aiohttp

async def cmd_checkupdate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_owner(uid):
        return await update.message.reply_text("❌ Owner only.")
    await update.message.reply_text("🔍 Checking for updates...")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(VERSION_URL) as r:
                latest = (await r.text()).strip()
        if latest == BOT_VERSION:
            await update.message.reply_text(f"✅ Already up to date ({BOT_VERSION})")
        else:
            await update.message.reply_text(f"⬆️ Update available: {latest}\nUse /selfupdate to install.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error checking update: {e}")

async def cmd_selfupdate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_owner(uid):
        return await update.message.reply_text("❌ Owner only.")
    await update.message.reply_text("⚙️ Downloading latest update...")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(UPDATE_URL) as r:
                new_code = await r.text()

        bot_path = Path(__file__).resolve()
        backup_path = bot_path.with_suffix(".bak")

        # Backup old version
        shutil.copy(bot_path, backup_path)

        # Write new version
        with open(bot_path, "w") as f:
            f.write(new_code)

        await update.message.reply_text("✅ Update applied successfully. Restarting bot...")

        # Restart bot
        os.execv(sys.executable, [sys.executable] + sys.argv)

    except Exception as e:
        await update.message.reply_text(f"❌ Update failed: {e}")
# ---------------- Host another bot/script (background detached) ----------------
async def cmd_hostbot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /hostbot <script.py>")

    filename = context.args[0]
    path = os.path.join(get_current_path(), filename)
    if not os.path.exists(path):
        return await update.message.reply_text("❌ File not found.")

    # Initial Telegram feedback
    msg = await update.message.reply_text(
        f"⚙️ Starting `{escape_md_v2(filename)}`...",
        parse_mode="MarkdownV2"
    )

    try:
        # Security scan
        with open(path, "r", errors="ignore") as f:
            sample = f.read(1048576)
            if dangerous_text(sample):
                ban_user(uid, hours=24)
                return await msg.edit_text("🚫 Script contains unsafe patterns. You are banned 24h.")

        # Check if already hosted
        pid = HOSTED_BOTS.get(filename)
        if pid and psutil.pid_exists(pid):
            return await msg.edit_text(f"⚙️ `{escape_md_v2(filename)}` already running (PID {pid}).", parse_mode="MarkdownV2")

        # Small progress animation before hosting
        await _animate_progress(update.effective_chat, initial_text=f"🚀 Launching {filename}", steps=5, delay=0.5)

        # Start process detached from parent
        proc = subprocess.Popen(
            ["nohup", "python3", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=os.setpgrp
        )
        HOSTED_BOTS[filename] = proc.pid
        persist_hosted()

        # Success feedback
        await msg.edit_text(
            f"✅ Hosted `{escape_md_v2(filename)}` successfully!\n🆔 PID → {proc.pid}",
            parse_mode="MarkdownV2"
        )

    except Exception as e:
        await msg.edit_text(f"❌ Error hosting:\n{e}")


async def cmd_stopbot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /stopbot <script.py>")

    filename = context.args[0]
    pid = HOSTED_BOTS.get(filename)

    # start feedback message
    msg = await update.message.reply_text(f"🛑 Stopping `{escape_md_v2(filename)}`...", parse_mode="MarkdownV2")

    # check if bot running
    if not pid or not psutil.pid_exists(pid):
        HOSTED_BOTS.pop(filename, None)
        persist_hosted()
        return await msg.edit_text(f"⚠️ `{escape_md_v2(filename)}` not running or already stopped.", parse_mode="MarkdownV2")

    try:
        # show short animation while stopping
        await _animate_progress(update.effective_chat, initial_text=f"⏳ Terminating {filename}", steps=5, delay=0.5)

        # send kill signal to process group
        os.killpg(os.getpgid(pid), signal.SIGTERM)
        HOSTED_BOTS.pop(filename, None)
        persist_hosted()

        # success response
        await msg.edit_text(
            f"✅ Stopped `{escape_md_v2(filename)}` successfully!\n🆔 PID → {pid}",
            parse_mode="MarkdownV2"
        )
    except Exception as e:
        await msg.edit_text(f"❌ Error stopping `{escape_md_v2(filename)}`:\n{e}")


async def cmd_listbots(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")

    # Telegram feedback start
    msg = await update.message.reply_text("🔍 Checking hosted bots...", parse_mode="MarkdownV2")

    if not HOSTED_BOTS:
        return await msg.edit_text("📭 No hosted bots recorded.", parse_mode="MarkdownV2")

    try:
        # small animation while checking
        await _animate_progress(update.effective_chat, initial_text="🔎 Scanning running bots", steps=5, delay=0.5)

        out = "🤖 *Hosted Bots:*\n\n"
        for name, pid in list(HOSTED_BOTS.items()):
            alive = psutil.pid_exists(pid)
            status = "🟢 running" if alive else "🔴 stopped"
            out += f"- `{escape_md_v2(name)}` → PID {pid} {status}\n"

        # final update
        await msg.edit_text(out, parse_mode="MarkdownV2")
    except Exception as e:
        await msg.edit_text(f"❌ Error checking bots:\n{e}")


# ---------------- Admin: coadmins & bans ----------------
async def cmd_adco(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return await update.message.reply_text("❌ Owner only.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /adco <uid>")
    try:
        uid = int(context.args[0])
    except Exception:
        return await update.message.reply_text("UID must be a number.")
    coadmins = load_coadmins()
    if any(int(c.get("uid")) == uid for c in coadmins):
        return await update.message.reply_text("Already a coadmin.")
    coadmins.append({"uid": uid})
    save_coadmins(coadmins)
    await update.message.reply_text(f"➕ Added coadmin {uid}.")


async def cmd_delco(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return await update.message.reply_text("❌ Owner only.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /delco <uid>")
    try:
        uid = int(context.args[0])
    except Exception:
        return await update.message.reply_text("UID must be a number.")
    coadmins = load_coadmins()
    new = [c for c in coadmins if int(c.get("uid")) != uid]
    save_coadmins(new)
    await update.message.reply_text(f"➖ Removed coadmin {uid}.")


async def cmd_coadmins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return await update.message.reply_text("❌ Unauthorized.")
    coadmins = load_coadmins()
    if not coadmins:
        return await update.message.reply_text("No coadmins.")
    out = "📜 Coadmins:\n"
    for c in coadmins:
        out += f"- {c.get('uid')}\n"
    await update.message.reply_text(out)


async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return await update.message.reply_text("❌ Owner only.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /ban <uid>")
    try:
        uid = int(context.args[0])
    except Exception:
        return await update.message.reply_text("UID must be a number.")
    ban_user(uid, hours=24)
    await update.message.reply_text(f"🔒 Banned {uid} for 24 hours.")


# ---------------- Misc lightweight system commands ----------------
import platform, shutil, psutil, os, subprocess, re

async def cmd_sysinfo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    try:
        # --- CPU Usage (Termux safe) ---
        try:
            # use top but extract only CPU line
            cpu_out = subprocess.check_output("top -n 1 | head -5", shell=True, text=True)
            cpu_line = next((line for line in cpu_out.splitlines() if "CPU" in line or "%cpu" in line or "%Cpu" in line), "")
            cpu_line = re.sub(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', cpu_line)  # strip ANSI codes
            # try to extract numeric percentage
            match = re.search(r"(\d+)%?id", cpu_line)
            if match:
                idle = int(match.group(1))
                cpu_usage = 100 - idle
                cpu_info = f"{cpu_usage}% used"
            else:
                cpu_info = cpu_line.strip() or "N/A"
        except Exception:
            cpu_info = "N/A (restricted)"

        # --- Memory Info ---
        mem = psutil.virtual_memory()
        total_mem = mem.total // (1024**2)
        used_mem = mem.used // (1024**2)

        # --- Disk Info ---
        disk_path = SCRIPTS_PATH if os.path.exists(SCRIPTS_PATH) else "/sdcard"
        disk = shutil.disk_usage(disk_path)
        total_disk = disk.total // (1024**3)
        used_disk = disk.used // (1024**3)
        disk_percent = (used_disk * 100) // total_disk if total_disk else 0

        # --- OS / Python Info ---
        os_name = f"{platform.system()} {platform.release()}"
        py_ver = platform.python_version()

        # --- Output ---
        out = (
            "🧠 *System Info (Pro-Safe)*\n\n"
            f".     📳 *BACKUP PHONE* \n"
            f"🖥️ *CPU Usage:* `{escape_md_v2(cpu_info)}`\n"
            f"💾 *RAM:* `{mem.percent}%` (`{used_mem}MB` / `{total_mem}MB`)\n"
            f"📀 *Disk:* `{disk_percent}%` (`{used_disk}GB` / `{total_disk}GB`)\n"
            f"⚙️ *OS:* `{escape_md_v2(os_name)}`\n"
            f"🐍 *Python:* `{py_ver}`"
        )

        await safe_send(update.effective_chat, out)

    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")


async def cmd_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"⏱️ {datetime.now().isoformat()}")

async def cmd_pipinstall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /pipinstall <package>")
    pkg = context.args[0]
    await _animate_progress(update.effective_chat, initial_text=f"📥 pip installing {pkg}", steps=5, delay=0.6)
    out = await run_shell(["python3", "-m", "pip", "install", pkg], timeout=1200)
    await safe_send(update.effective_chat, f"pip output for {pkg}:\n\n{out}")

async def cmd_updatepkg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    await _animate_progress(update.effective_chat, initial_text="🔁 Updating packages", steps=6, delay=0.8)
    out = await run_shell(["pkg", "update", "-y"], timeout=1800)
    out2 = await run_shell(["pkg", "upgrade", "-y"], timeout=3600)
    await safe_send(update.effective_chat, f"🔁 Update output:\n\n{out}\n\nUpgrade output:\n\n{out2}")

async def cmd_pkg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /pkg install <package>")
    # support: /pkg install <name>  or /pkg <name>
    if context.args[0].lower() == "install" and len(context.args) > 1:
        pkgname = context.args[1]
    else:
        pkgname = context.args[0]
    chat = update.effective_chat
    # animation
    await _animate_progress(chat, initial_text=f"⚙️ Installing {pkgname}", steps=6, delay=0.7)
    # run install (use pkg if available, fallback to apt)
    cmd = ["pkg", "install", "-y", pkgname]
    # fallback if pkg not found
    out = await run_shell(cmd, timeout=1200)
    if "not found" in out.lower() or "command not found" in out.lower():
        out = await run_shell(["apt", "install", "-y", pkgname], timeout=1200)
    await safe_send(update.effective_chat, f"📦 Output for {pkgname}:\n\n{out}")

async def _animate_progress(chat, initial_text="⏳ Processing", steps=10, delay=0.5, done_text="✅ Done!"):
    """
    Improved text-based progress animation for Telegram.
    Shows percent bar with emoji prefix, auto-finishes with 'Done!'.
    """
    try:
        msg = await chat.send_message(f"{initial_text} [0%]")
        for i in range(steps):
            bar = "█" * (i + 1) + "░" * (steps - i - 1)
            perc = int((i + 1) / steps * 100)
            phase = "⚙️" if perc < 50 else ("🧩" if perc < 90 else "🚀")
            text = f"{phase} {initial_text}\n`[{bar}] {perc}%`"
            await msg.edit_text(text, parse_mode="MarkdownV2")
            await asyncio.sleep(delay)
        # final done message
        await msg.edit_text(f"{done_text}", parse_mode="MarkdownV2")
        return msg
    except Exception as e:
        try:
            await chat.send_message(f"⚠️ Animation error: {e}")
        except Exception:
            pass
        return None

async def cmd_gitclone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /gitclone <repo_url> [folder_name]")
    repo_url = context.args[0]
    folder_name = None
    if len(context.args) > 1:
        folder_name = context.args[1]
    # compute target path
    base = REPO_PATH
    if not folder_name:
        # derive folder from repo url
        folder_name = os.path.splitext(os.path.basename(repo_url.rstrip('/')))[0]
        if not folder_name:
            folder_name = datetime.now().strftime("repo_%Y%m%d%H%M%S")
    target = os.path.join(base, folder_name)
    if os.path.exists(target):
        return await update.message.reply_text("⚠️ Target folder already exists.")
    await _animate_progress(update.effective_chat, initial_text=f"🔽 Cloning {folder_name}", steps=6, delay=0.6)
    out = await run_shell(["git", "clone", repo_url, target], timeout=1800)
    await safe_send(update.effective_chat, f"🔎 Clone result for `{escape_md_v2(folder_name)}`:\n\n{out}")
    if os.path.exists(target):
        await update.message.reply_text(f"✅ Cloned to: `{escape_md_v2(target)}`", parse_mode="MarkdownV2")
    else:
        await update.message.reply_text("❌ Clone failed.")

async def cmd_gitpull(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if check_banned(uid):
        return await update.message.reply_text("🚫 Banned.")
    if not is_allowed(uid):
        return await update.message.reply_text("❌ Unauthorized.")
    if len(context.args) == 0:
        return await update.message.reply_text("Usage: /gitpull <repo_folder_name>")
    folder = context.args[0]
    target = os.path.join(REPO_PATH, folder)
    if not os.path.exists(target):
        return await update.message.reply_text("❌ Repo folder not found.")
    await _animate_progress(update.effective_chat, initial_text=f"🔄 Pulling {folder}", steps=5, delay=0.6)
    out = await run_shell(["git", "-C", target, "pull"], timeout=1200)
    await safe_send(update.effective_chat, f"git pull output for {folder}:\n\n{out}")

async def restore_sessions(bot, chat_id):
    if not os.path.exists(SESSIONS_META_FILE):
        return
    try:
        with open(SESSIONS_META_FILE) as f:
            saved = json.load(f)

        for name, meta in saved.items():
            proc = await asyncio.create_subprocess_shell(
                "/bin/sh",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT
            )
            SESSIONS[name] = proc
            SESSIONS_META[name] = meta

            # Restore cwd if exists
            if meta.get("cwd"):
                proc.stdin.write(f"cd {meta['cwd']}\n".encode())
                await proc.stdin.drain()

            # Replay last 3 commands
            for h in meta.get("history", [])[-3:]:
                proc.stdin.write((h["cmd"] + "\n").encode())
                await proc.stdin.drain()

            # Start output stream again
            asyncio.create_task(_stream_loop(proc, name, bot, chat_id))

        print(f"✅ Restored {len(saved)} sessions from metadata.")
    except Exception as e:
        print(f"⚠️ Session restore failed: {e}")

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "Available commands (owner/coadmin):\n"
        "/ls /read /download /zip /del\n"
        "/run <file>\n"
        "/new <name> /send <name> <cmd> /ctrl <name> <c|z|d> /exit <name> /status\n"
        "/hostbot <file> /stopbot <file> /listbots\n"
        "/adco /delco /coadmins /ban\n"
        "/sysinfo /time /help"
    )
    await update.message.reply_text(text)


# ---------------- Handler setup & main ----------------
def main():
    application = ApplicationBuilder().token(BOT_TOKEN).build()

    # ---------------- Command Handlers ----------------
    application.add_handler(CommandHandler("start", start_menu))
    application.add_handler(CallbackQueryHandler(button_handler))

    application.add_handler(CommandHandler("ls", cmd_ls))
    application.add_handler(CommandHandler("cd", cmd_cd))
    application.add_handler(CommandHandler("read", cmd_read))
    application.add_handler(CommandHandler("pkg", cmd_pkg))
    application.add_handler(CommandHandler("gitclone", cmd_gitclone))
    application.add_handler(CommandHandler("update", cmd_updatepkg))
    application.add_handler(CommandHandler("pipinstall", cmd_pipinstall))
    application.add_handler(CommandHandler("gitpull", cmd_gitpull))
    application.add_handler(CommandHandler("download", cmd_download))
    application.add_handler(CommandHandler("zip", cmd_zip))
    application.add_handler(CommandHandler("checkupdate", cmd_checkupdate))
    application.add_handler(CommandHandler("selfupdate", cmd_selfupdate))
    application.add_handler(CommandHandler("del", cmd_del))
    application.add_handler(CommandHandler("run", cmd_run))

    application.add_handler(CommandHandler("new", cmd_new))
    application.add_handler(CommandHandler("send", cmd_send))
    application.add_handler(CommandHandler("ctrl", cmd_ctrl))
    application.add_handler(CommandHandler("exit", cmd_exit))
    application.add_handler(CommandHandler("status", cmd_status))

    application.add_handler(CommandHandler("hostbot", cmd_hostbot))
    application.add_handler(CommandHandler("stopbot", cmd_stopbot))
    application.add_handler(CommandHandler("listbots", cmd_listbots))

    application.add_handler(CommandHandler("adco", cmd_adco))
    application.add_handler(CommandHandler("delco", cmd_delco))
    application.add_handler(CommandHandler("coadmins", cmd_coadmins))
    application.add_handler(CommandHandler("ban", cmd_ban))

    application.add_handler(CommandHandler("sysinfo", cmd_sysinfo))
    application.add_handler(CommandHandler("time", cmd_time))
    application.add_handler(CommandHandler("help", cmd_help))

    # ---------------- File Upload Handler ----------------
    async def upload_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if check_banned(uid):
            return await update.message.reply_text("🚫 Banned.")
        if not is_allowed(uid):
            return await update.message.reply_text("❌ Unauthorized.")
        doc = update.message.document
        if not doc:
            return await update.message.reply_text("Send file as document to upload.")

        save_path = os.path.join(get_current_path(), doc.file_name)
        try:
            file = await doc.get_file()
            await file.download_to_drive(custom_path=save_path)
            await update.message.reply_text(
                f"✅ Saved: {escape_md_v2(doc.file_name)}",
                parse_mode="MarkdownV2"
            )
        except Exception as e:
            await update.message.reply_text(f"❌ Upload error: {e}")

    application.add_handler(MessageHandler(filters.Document.ALL, upload_handler))

    # ---------------- Startup Restore ----------------
    print("Bot starting...")

    async def startup_restore():
        try:
            bot = application.bot
            chat_id = OWNER_ID  # your main admin Telegram ID
            await restore_sessions(bot, chat_id)
            print("♻️ Sessions restored successfully.")
        except Exception as e:
            print(f"⚠️ Session restore failed: {e}")

    # Run restore before polling
    import asyncio
    asyncio.get_event_loop().run_until_complete(startup_restore())

    # ---------------- Run the Bot ----------------
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()