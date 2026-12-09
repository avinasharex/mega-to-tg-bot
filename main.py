import os
import sys
import html
import time
import json
import shutil
import asyncio
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv

# Python 3.11+ / Windows par Pyrogram Client init se pehle event loop ensure karein
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client, filters, idle, enums
from pyrogram.errors import (
    FloodWait,
    BadRequest,
    PeerIdInvalid,
    ChannelPrivate,
    ChatWriteForbidden,
    UserNotParticipant,
)
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BotCommand

# .env file load karein
load_dotenv()

API_ID = os.getenv("API_ID")
API_HASH = os.getenv("API_HASH")
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = os.getenv("ADMIN_ID")

if not all([API_ID, API_HASH, BOT_TOKEN, ADMIN_ID]):
    print("❌ Error: .env file me API_ID, API_HASH, BOT_TOKEN, ya ADMIN_ID missing hai!")
    sys.exit(1)

API_ID = int(API_ID)
ADMIN_ID = int(ADMIN_ID)

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "mappings.json"
DOWNLOAD_DIR = BASE_DIR / "temp_downloads"

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}

app = Client(
    str(BASE_DIR / "mega_to_tg_bot"),
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)

user_states = {}
active_tasks = set()
cancelled_tasks = set()
deleted_tasks = set()
running_processes = {}         # task_id -> asyncio.subprocess.Process
running_asyncio_tasks = {}     # task_id -> asyncio.Task
task_live_status = {}          # task_id -> live progress string
active_status_msg_ids = set()  # Live progress message IDs


class TaskCancelledError(Exception):
    pass


def esc(text) -> str:
    return html.escape(str(text))


def normalize_mega_url(url: str) -> str:
    """MEGA link ko compare karne ke liye normalize karta hai (trailing slash / domain difference handle)."""
    u = url.strip()
    if "://" not in u:
        u = "https://" + u
    parsed = urlparse(u)
    host = parsed.netloc.lower().replace("www.", "").replace("mega.co.nz", "mega.nz")
    path = parsed.path.rstrip("/")
    frag = parsed.fragment.strip()
    return f"https://{host}{path}#{frag}" if frag else f"https://{host}{path}"


def format_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


def make_progress_bar(pct: float, length: int = 12) -> str:
    filled = int(length * pct / 100)
    filled = max(0, min(length, filled))
    return "█" * filled + "░" * (length - filled)


def get_task_controls(task_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"❌ Cancel #{task_id}", callback_data=f"cancel_task_{task_id}"),
            InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")
        ]
    ])


def load_data() -> dict:
    if not DATA_FILE.exists():
        return {"global_caption": "{filename}", "tasks": []}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if "global_caption" not in data:
                data["global_caption"] = "{filename}"
            if "tasks" not in data:
                data["tasks"] = []
            return data
    except json.JSONDecodeError:
        return {"global_caption": "{filename}", "tasks": []}


def save_data(data: dict):
    tmp_file = DATA_FILE.with_suffix(".json.tmp")
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_file, DATA_FILE)


def get_global_caption() -> str:
    return load_data().get("global_caption", "{filename}")


def set_global_caption(new_caption: str):
    data = load_data()
    data["global_caption"] = new_caption
    save_data(data)


def update_task_state(task_id: int, status: str = None, uploaded_list: set = None):
    if task_id in deleted_tasks:
        return
    data = load_data()
    for t in data["tasks"]:
        if t["id"] == task_id:
            if status is not None:
                t["status"] = status
            if uploaded_list is not None:
                t["uploaded"] = sorted(list(uploaded_list))
            break
    save_data(data)


async def cleanup_task_dir(task_id: int):
    target = DOWNLOAD_DIR / f"task_{task_id}"
    for _ in range(6):
        if not target.exists():
            return
        shutil.rmtree(target, ignore_errors=True)
        if not target.exists():
            return
        await asyncio.sleep(0.5)


async def safe_edit(msg, text: str, reply_markup=None):
    if not msg:
        return
    try:
        await msg.edit_text(
            text,
            parse_mode=enums.ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=True
        )
    except FloodWait as e:
        await asyncio.sleep(e.value)
        try:
            await msg.edit_text(
                text,
                parse_mode=enums.ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True
            )
        except Exception:
            pass
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e):
            print(f"[Edit Warning] {e}")


async def verify_channel_access(channel_id: int) -> tuple[bool, str]:
    try:
        chat = await app.get_chat(channel_id)
    except (PeerIdInvalid, ChannelPrivate):
        return (
            False,
            f"❌ <b>Channel Access Error (<code>{channel_id}</code>)</b>\n\n"
            f"Bot is channel ko access nahi kar pa raha:\n"
            f"1. Bot ko is channel me <b>Admin</b> banayein (Post Messages permission ke saath).\n"
            f"2. Channel ID check karein (private channel ID <code>-100</code> se shuru hoti hai)."
        )
    except Exception as e:
        return False, f"❌ Channel verify karne me error aaya: <code>{esc(e)}</code>"

    try:
        member = await app.get_chat_member(channel_id, "me")
        if member.status not in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER):
            return (
                False,
                f"⚠️ Bot <b>{esc(chat.title or channel_id)}</b> me member hai lekin <b>Admin</b> nahi hai.\n"
                f"Pehle bot ko Admin banayein."
            )
        if member.privileges and not member.privileges.can_post_messages:
            return (
                False,
                f"⚠️ Bot <b>{esc(chat.title or channel_id)}</b> me Admin hai, lekin <b>Post Messages</b> permission band hai."
            )
    except Exception:
        pass

    return True, chat.title or str(channel_id)


def get_mega_command(mega_url: str, target_folder: str) -> list[str]:
    if os.name == "nt":
        local_megatools = BASE_DIR / "megatools.exe"
        local_megadl = BASE_DIR / "megadl.exe"
        if local_megatools.exists():
            return [str(local_megatools), "dl", "--path", target_folder, mega_url]
        if local_megadl.exists():
            return [str(local_megadl), "--path", target_folder, mega_url]

    if shutil.which("megatools"):
        return ["megatools", "dl", "--path", target_folder, mega_url]
    if shutil.which("megadl"):
        return ["megadl", "--path", target_folder, mega_url]

    raise RuntimeError(
        "megatools nahi mila! Windows par megatools.exe project folder me rakhein, ya Linux par 'sudo apt install megatools' chalayein."
    )


def get_folder_stats(folder: str) -> tuple[int, int]:
    total_size = 0
    file_count = 0
    if not os.path.exists(folder):
        return 0, 0
    for root, _, files in os.walk(folder):
        for f in files:
            fp = os.path.join(root, f)
            try:
                total_size += os.path.getsize(fp)
                if not f.startswith(".megatools"):
                    file_count += 1
            except OSError:
                pass
    return file_count, total_size


async def monitor_mega_download(task_id: int, target_folder: str, status_msg, stop_event: asyncio.Event):
    start_time = time.time()
    while not stop_event.is_set():
        await asyncio.sleep(2.5)
        if stop_event.is_set() or task_id in cancelled_tasks or task_id in deleted_tasks:
            break

        f_count, total_bytes = get_folder_stats(target_folder)
        elapsed = max(time.time() - start_time, 0.1)
        speed = total_bytes / elapsed

        task_live_status[task_id] = f"⬇️ Downloading: {f_count} files ({format_bytes(total_bytes)})"

        text = (
            f"⬇️ <b>Task #{task_id} — MEGA Download Chal Raha Hai</b>\n\n"
            f"📁 Files Downloaded: <b>{f_count}</b>\n"
            f"📦 Downloaded Size: <code>{format_bytes(total_bytes)}</code>\n"
            f"⚡ Avg Speed: <code>{format_bytes(speed)}/s</code>"
        )
        await safe_edit(status_msg, text, reply_markup=get_task_controls(task_id))


async def download_from_mega(task_id: int, mega_url: str, target_folder: str, status_msg=None) -> bool:
    if task_id in cancelled_tasks or task_id in deleted_tasks:
        raise TaskCancelledError()

    os.makedirs(target_folder, exist_ok=True)
    cmd = get_mega_command(mega_url, target_folder)

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    running_processes[task_id] = process

    stop_event = asyncio.Event()
    monitor_task = asyncio.create_task(monitor_mega_download(task_id, target_folder, status_msg, stop_event))

    try:
        _, stderr = await process.communicate()
    finally:
        stop_event.set()
        monitor_task.cancel()
        running_processes.pop(task_id, None)

    if task_id in cancelled_tasks or task_id in deleted_tasks:
        raise TaskCancelledError()

    has_existing_files = any(files for _, _, files in os.walk(target_folder))
    if process.returncode != 0 and not has_existing_files:
        print(f"MEGA Download Error: {stderr.decode(errors='ignore')}")
        return False
    return True


def is_allowed_file(filename: str, media_type: str) -> str | None:
    ext = Path(filename).suffix.lower()
    if media_type in ("video", "both") and ext in VIDEO_EXTS:
        return "video"
    if media_type in ("image", "both") and ext in IMAGE_EXTS:
        return "image"
    return None


def build_final_caption(template: str, file_name: str, file_size: int) -> str:
    if template is None:
        template = "{filename}"
    if template == "":
        return ""

    stem = Path(file_name).stem
    result = (
        template
        .replace("{filename}", file_name)
        .replace("{name}", stem)
        .replace("{size}", format_bytes(file_size))
    )
    return result[:1024]


def make_progress_callback(task_id: int, file_idx: int, total_files: int, file_name: str, status_msg):
    last_edit = 0.0
    start_time = time.time()

    async def progress(current: int, total: int):
        nonlocal last_edit
        if task_id in cancelled_tasks or task_id in deleted_tasks:
            raise TaskCancelledError()

        pct = (current / total * 100) if total > 0 else 0.0
        now = time.time()
        elapsed = max(now - start_time, 0.1)
        speed = current / elapsed

        task_live_status[task_id] = f"📤 File {file_idx}/{total_files} — {pct:.1f}% ({format_bytes(speed)}/s)"

        # Chhoti files par rapid FloodWait rokne ke liye sirf >5MB files par 100% edit force karein
        is_final_big = (current >= total and total > 5 * 1024 * 1024)
        if now - last_edit < 2.2 and not is_final_big:
            return
        last_edit = now

        bar = make_progress_bar(pct)
        text = (
            f"📤 <b>Task #{task_id}</b> | File <b>{file_idx}/{total_files}</b>\n"
            f"📄 <code>{esc(file_name)}</code>\n\n"
            f"<code>[{bar}]</code> <b>{pct:.1f}%</b>\n"
            f"📦 <code>{format_bytes(current)}</code> / <code>{format_bytes(total)}</code>\n"
            f"⚡ Speed: <code>{format_bytes(speed)}/s</code>"
        )
        await safe_edit(status_msg, text, reply_markup=get_task_controls(task_id))

    return progress


async def _send_with_caption_fallback(send_fn, **kwargs):
    try:
        return await send_fn(parse_mode=enums.ParseMode.HTML, **kwargs)
    except BadRequest as e:
        if "parse" in str(e).lower():
            return await send_fn(parse_mode=None, **kwargs)
        raise


async def upload_media_file(channel_id: int, file_path: str, caption: str, kind: str, progress_cb):
    if kind == "video":
        await _send_with_caption_fallback(
            app.send_video,
            chat_id=channel_id,
            video=file_path,
            caption=caption,
            supports_streaming=True,
            progress=progress_cb
        )
    elif kind == "image":
        try:
            await _send_with_caption_fallback(
                app.send_photo,
                chat_id=channel_id,
                photo=file_path,
                caption=caption,
                progress=progress_cb
            )
        except (TaskCancelledError, asyncio.CancelledError, PeerIdInvalid, ChannelPrivate, ChatWriteForbidden, UserNotParticipant):
            raise
        except Exception:
            await _send_with_caption_fallback(
                app.send_document,
                chat_id=channel_id,
                document=file_path,
                caption=caption,
                progress=progress_cb
            )


async def process_task(task: dict, status_msg=None):
    task_id = task["id"]
    if task_id in active_tasks:
        return

    cancelled_tasks.discard(task_id)
    deleted_tasks.discard(task_id)
    active_tasks.add(task_id)
    running_asyncio_tasks[task_id] = asyncio.current_task()
    if status_msg:
        active_status_msg_ids.add(status_msg.id)

    task_live_status[task_id] = "⏳ Starting..."
    sent_count = 0
    uploaded_list = set()
    task_dir = str(DOWNLOAD_DIR / f"task_{task_id}")

    try:
        data = load_data()
        current_task = next((t for t in data["tasks"] if t["id"] == task_id), task)

        mega_url = current_task["mega_url"]
        channel_id = int(current_task["channel_id"])
        media_type = current_task["media_type"]
        # Cross-platform path normalization (\ -> /)
        uploaded_list = {p.replace("\\", "/") for p in current_task.get("uploaded", [])}

        ok, info = await verify_channel_access(channel_id)
        if not ok:
            update_task_state(task_id, status="failed")
            await safe_edit(status_msg, f"<b>Task #{task_id} Rok Diya Gaya:</b>\n\n{info}")
            return

        update_task_state(task_id, status="running")

        await safe_edit(
            status_msg,
            f"⏳ <b>Task #{task_id}</b>: MEGA se connect ho raha hai...\n"
            f"• Channel: <b>{esc(info)}</b> (<code>{channel_id}</code>)\n"
            f"<i>(Pehle se uploaded: {len(uploaded_list)} files)</i>",
            reply_markup=get_task_controls(task_id)
        )

        success = await download_from_mega(task_id, mega_url, task_dir, status_msg=status_msg)
        if not success:
            update_task_state(task_id, status="failed")
            await safe_edit(
                status_msg,
                f"❌ <b>Task #{task_id}</b>: MEGA download fail ho gaya. Link public hai ya nahi check karein."
            )
            return

        pending_files = []
        for root, _, files in os.walk(task_dir):
            for file_name in files:
                if file_name.startswith(".megatools"):
                    continue
                full_path = os.path.join(root, file_name)
                rel_path = os.path.relpath(full_path, task_dir).replace("\\", "/")
                if rel_path in uploaded_list:
                    continue
                kind = is_allowed_file(file_name, media_type)
                if kind:
                    pending_files.append((rel_path, full_path, file_name, kind))

        pending_files.sort(key=lambda x: x[0])
        total_pending = len(pending_files)

        if total_pending == 0:
            update_task_state(task_id, status="completed", uploaded_list=uploaded_list)
            asyncio.create_task(cleanup_task_dir(task_id))
            await safe_edit(
                status_msg,
                f"✅ <b>Task #{task_id} Up-to-Date!</b>\n"
                f"• Koi nayi matching ({media_type.upper()}) file nahi mili.\n"
                f"• Total uploaded: <b>{len(uploaded_list)}</b>",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
                ])
            )
            return

        for idx, (rel_path, file_path, file_name, kind) in enumerate(pending_files, start=1):
            if task_id in cancelled_tasks or task_id in deleted_tasks:
                raise TaskCancelledError()

            global_cap = get_global_caption()
            file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0
            final_caption = build_final_caption(global_cap, file_name, file_size)
            task_live_status[task_id] = f"📤 File {idx}/{total_pending} — 0.0%"

            progress_cb = make_progress_callback(task_id, idx, total_pending, file_name, status_msg)
            await safe_edit(
                status_msg,
                f"📤 <b>Task #{task_id}</b> | File <b>{idx}/{total_pending}</b>\n"
                f"📄 <code>{esc(file_name)}</code>\n\n"
                f"<code>[{make_progress_bar(0)}]</code> <b>0.0%</b>\n"
                f"📦 <code>0.0 B</code> / <code>{format_bytes(file_size)}</code>",
                reply_markup=get_task_controls(task_id)
            )

            try:
                await upload_media_file(channel_id, file_path, final_caption, kind, progress_cb)
                uploaded_list.add(rel_path)
                update_task_state(task_id, status="running", uploaded_list=uploaded_list)
                sent_count += 1
                await asyncio.sleep(1.5)

            except (TaskCancelledError, asyncio.CancelledError):
                raise TaskCancelledError()
            except (PeerIdInvalid, ChannelPrivate, ChatWriteForbidden, UserNotParticipant) as perm_err:
                update_task_state(task_id, status="failed", uploaded_list=uploaded_list)
                await safe_edit(
                    status_msg,
                    f"❌ <b>Task #{task_id} Upload Failed (Channel Permission Issue)</b>\n"
                    f"• Error: <code>{esc(perm_err)}</code>\n"
                    f"• Channel: <code>{channel_id}</code>\n\n"
                    f"Bot ko is channel me Admin banakar <code>/sync</code> chalayein (downloaded files safe hain)."
                )
                return
            except FloodWait as e:
                await asyncio.sleep(e.value)
                if task_id in cancelled_tasks or task_id in deleted_tasks:
                    raise TaskCancelledError()
                try:
                    await upload_media_file(channel_id, file_path, final_caption, kind, progress_cb)
                    uploaded_list.add(rel_path)
                    update_task_state(task_id, status="running", uploaded_list=uploaded_list)
                    sent_count += 1
                except (TaskCancelledError, asyncio.CancelledError):
                    raise TaskCancelledError()
                except Exception as retry_err:
                    print(f"Retry failed for {file_name}: {retry_err}")
            except Exception as e:
                print(f"Upload failed for {file_name}: {e}")

        if task_id not in deleted_tasks:
            update_task_state(task_id, status="completed", uploaded_list=uploaded_list)
        asyncio.create_task(cleanup_task_dir(task_id))

        await safe_edit(
            status_msg,
            f"✅ <b>Task #{task_id} Complete!</b>\n"
            f"• Channel: <code>{channel_id}</code>\n"
            f"• Is session me uploaded: <b>{sent_count}</b>\n"
            f"• Total uploaded: <b>{len(uploaded_list)}</b>",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
            ])
        )

    except (TaskCancelledError, asyncio.CancelledError):
        if task_id in deleted_tasks:
            asyncio.create_task(cleanup_task_dir(task_id))
            await safe_edit(status_msg, f"🗑️ <b>Task #{task_id}</b> ko rok kar permanently remove kar diya gaya.")
        else:
            update_task_state(task_id, status="cancelled", uploaded_list=uploaded_list)
            await safe_edit(
                status_msg,
                f"🛑 <b>Task #{task_id} Stop Kar Diya Gaya!</b>\n"
                f"• Total saved progress: <b>{len(uploaded_list)}</b> files\n\n"
                f"<i>(Resume ya Remove karne ke liye niche Tasks button dabayein)</i>",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📋 Manage Tasks", callback_data="open_tasks_panel")]
                ])
            )
    finally:
        active_tasks.discard(task_id)
        cancelled_tasks.discard(task_id)
        running_asyncio_tasks.pop(task_id, None)
        task_live_status.pop(task_id, None)
        if status_msg:
            active_status_msg_ids.discard(status_msg.id)
        if task_id in deleted_tasks:
            asyncio.create_task(cleanup_task_dir(task_id))


def trigger_cancel(task_id: int) -> bool:
    if task_id not in active_tasks:
        return False
    cancelled_tasks.add(task_id)

    proc = running_processes.get(task_id)
    if proc and proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass

    aio_task = running_asyncio_tasks.get(task_id)
    if aio_task and not aio_task.done():
        aio_task.cancel()

    return True


def remove_task_completely(task_id: int):
    deleted_tasks.add(task_id)
    trigger_cancel(task_id)

    active_tasks.discard(task_id)
    cancelled_tasks.discard(task_id)
    task_live_status.pop(task_id, None)

    data = load_data()
    data["tasks"] = [t for t in data["tasks"] if t["id"] != task_id]
    save_data(data)
    asyncio.create_task(cleanup_task_dir(task_id))


def format_caption_preview(cap: str) -> str:
    if cap == "":
        return "No Caption"
    if cap is None or cap == "{filename}":
        return "Default ({filename})"
    return cap if len(cap) <= 45 else cap[:42] + "..."


def build_tasks_panel() -> tuple[str, InlineKeyboardMarkup]:
    data = load_data()
    tasks = data.get("tasks", [])
    global_cap = format_caption_preview(data.get("global_caption", "{filename}"))

    if not tasks:
        text = (
            f"📋 <b>Tasks Dashboard (0)</b>\n"
            f"📝 Global Caption: <code>{esc(global_cap)}</code>\n\n"
            f"Abhi koi task save nahi hai."
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("➕ Add MEGA Link", callback_data="start_add_flow"),
                InlineKeyboardButton("✏️ Global Caption", callback_data="open_caption_menu")
            ]
        ])
        return text, kb

    running_count = sum(1 for t in tasks if t["id"] in active_tasks)
    lines = [
        "📋 <b>Tasks Dashboard</b>",
        f"⚡ Running: <b>{running_count}</b> | Total Saved: <b>{len(tasks)}</b>",
        f"📝 Global Caption: <code>{esc(global_cap)}</code>\n"
    ]
    buttons = []

    for t in tasks:
        tid = t["id"]
        is_running = tid in active_tasks
        is_stopping = tid in cancelled_tasks

        if is_stopping:
            status_label = "🟡 STOPPING..."
        elif is_running:
            status_label = "🟢 RUNNING"
        else:
            status_label = f"⚪ {t.get('status', 'idle').upper()}"

        live_info = task_live_status.get(tid, f"Sent: {len(t.get('uploaded', []))} files")

        lines.append(
            f"<b>#{tid}</b> [{status_label}] | Channel: <code>{t['channel_id']}</code> | <code>{t['media_type'].upper()}</code>\n"
            f"• Progress: <b>{esc(live_info)}</b>\n"
        )

        if is_running:
            buttons.append([
                InlineKeyboardButton(f"🛑 Stop #{tid}", callback_data=f"cancel_task_{tid}"),
                InlineKeyboardButton(f"🗑️ Remove #{tid}", callback_data=f"remove_task_{tid}")
            ])
        else:
            buttons.append([
                InlineKeyboardButton(f"▶️ Run #{tid}", callback_data=f"resume_task_{tid}"),
                InlineKeyboardButton(f"🗑️ Remove #{tid}", callback_data=f"remove_task_{tid}")
            ])

    buttons.append([
        InlineKeyboardButton("🔄 Refresh", callback_data="open_tasks_panel"),
        InlineKeyboardButton("✏️ Global Caption", callback_data="open_caption_menu"),
        InlineKeyboardButton("➕ Add New", callback_data="start_add_flow")
    ])

    full_text = "\n".join(lines)
    if len(full_text) > 3900:
        full_text = full_text[:3890] + "\n..."

    return full_text, InlineKeyboardMarkup(buttons)


# --- REUSABLE UI HELPERS ---

async def send_caption_prompt(user_id: int, reply_target):
    user_states[user_id] = {"step": "editing_global_caption"}
    current_cap = get_global_caption()
    preview = format_caption_preview(current_cap)

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📄 Default (File Name)", callback_data="set_global_cap_default"),
            InlineKeyboardButton("🚫 No Caption", callback_data="set_global_cap_none")
        ],
        [InlineKeyboardButton("📋 Back to Tasks", callback_data="open_tasks_panel")]
    ])
    await reply_target.reply_text(
        f"✏️ <b>Global Caption Settings</b>\n"
        f"<i>(Ye caption sabhi tasks aur channels par ek saath apply hoga)</i>\n\n"
        f"• Abhi set hai: <code>{esc(preview)}</code>\n\n"
        f"Naya Global Caption likh kar bhejein:\n"
        f"• Variables: <code>{{filename}}</code>, <code>{{name}}</code>, <code>{{size}}</code>\n"
        f"• Example: <code>🎬 {{name}} | {{size}}\n📢 @YourChannel</code>",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=kb
    )


async def trigger_sync_all(reply_target):
    data = load_data()
    if not data["tasks"]:
        await reply_target.reply_text("Sync karne ke liye koi task nahi hai.")
        return

    started = 0
    for task in data["tasks"]:
        if task["id"] not in active_tasks:
            t_msg = await reply_target.reply_text(
                f"⏳ <b>Task #{task['id']}</b> start ho raha hai...",
                parse_mode=enums.ParseMode.HTML,
                reply_markup=get_task_controls(task["id"])
            )
            asyncio.create_task(process_task(task, status_msg=t_msg))
            started += 1

    await reply_target.reply_text(
        f"🚀 <b>{started}</b> task(s) background me start ho gaye hain!",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 View Live Tasks", callback_data="open_tasks_panel")]
        ])
    )


# --- BOT COMMANDS & CALLBACKS ---

@app.on_message(filters.command("start") & filters.user(ADMIN_ID))
async def start_cmd(_, message):
    user_states.pop(message.from_user.id, None)
    global_cap = format_caption_preview(get_global_caption())
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add MEGA Link", callback_data="start_add_flow"),
            InlineKeyboardButton(f"📋 All Tasks ({len(active_tasks)} Running)", callback_data="open_tasks_panel")
        ],
        [
            InlineKeyboardButton("✏️ Global Caption", callback_data="open_caption_menu"),
            InlineKeyboardButton("🔄 Sync All", callback_data="run_sync_btn")
        ]
    ])
    await message.reply_text(
        f"<b>MEGA to Telegram Auto-Uploader</b>\n\n"
        f"📝 <b>Current Global Caption:</b> <code>{esc(global_cap)}</code>\n\n"
        f"• <code>/add</code> — Naya MEGA link aur target channel add karein\n"
        f"• <code>/tasks</code> — Saare running/saved tasks dekhein aur remove karein\n"
        f"• <code>/caption</code> — Sabhi uploads ke liye ek Global Caption set karein\n"
        f"• <code>/sync</code> — Sabhi pending tasks ko ek saath chalayein",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=kb
    )


@app.on_message(filters.command(["tasks", "list"]) & filters.user(ADMIN_ID))
async def tasks_cmd(_, message):
    user_states.pop(message.from_user.id, None)
    text, kb = build_tasks_panel()
    await message.reply_text(text, parse_mode=enums.ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex("^open_tasks_panel$") & filters.user(ADMIN_ID))
async def tasks_panel_cb(_, query):
    user_states.pop(query.from_user.id, None)
    await query.answer("Refreshing tasks...")
    text, kb = build_tasks_panel()

    if query.message and query.message.id in active_status_msg_ids:
        await query.message.reply_text(
            text,
            parse_mode=enums.ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True
        )
    else:
        await safe_edit(query.message, text, reply_markup=kb)


@app.on_callback_query(filters.regex("^start_add_flow$") & filters.user(ADMIN_ID))
async def start_add_cb(_, query):
    await query.answer()
    user_states[query.from_user.id] = {"step": "awaiting_mega"}
    await query.message.reply_text(
        "🔗 <b>Step 1/3:</b> Apna <b>MEGA link</b> (file ya folder) bhejein:",
        parse_mode=enums.ParseMode.HTML
    )


@app.on_message(filters.command("add") & filters.user(ADMIN_ID))
async def add_cmd(_, message):
    user_states[message.from_user.id] = {"step": "awaiting_mega"}
    await message.reply_text(
        "🔗 <b>Step 1/3:</b> Apna <b>MEGA link</b> (file ya folder) bhejein:",
        parse_mode=enums.ParseMode.HTML
    )


@app.on_message(filters.command("caption") & filters.user(ADMIN_ID))
async def caption_cmd(_, message):
    # Admin ki asli user_id pass karein
    await send_caption_prompt(message.from_user.id, message)


@app.on_callback_query(filters.regex("^open_caption_menu$") & filters.user(ADMIN_ID))
async def open_caption_menu_cb(_, query):
    await query.answer()
    # Yahan pehle query.message.from_user.id (bot ID) ja raha tha — ab query.from_user.id (Admin ID) jayega!
    await send_caption_prompt(query.from_user.id, query.message)


@app.on_callback_query(filters.regex(r"^set_global_cap_(default|none)$") & filters.user(ADMIN_ID))
async def set_global_cap_preset_cb(_, query):
    mode = query.data.split("_")[-1]
    user_states.pop(query.from_user.id, None)

    new_cap = "{filename}" if mode == "default" else ""
    set_global_caption(new_cap)
    label = "Default ({filename})" if mode == "default" else "No Caption"

    await query.answer(f"Global Caption: {label}")
    await safe_edit(
        query.message,
        f"✅ <b>Global Caption Update Ho Gaya!</b>\n"
        f"• New Caption: <code>{esc(label)}</code>\n"
        f"• Ab sabhi uploads me yahi caption lagega.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
        ])
    )


@app.on_callback_query(filters.regex("^dup_add_anyway$") & filters.user(ADMIN_ID))
async def dup_add_anyway_cb(_, query):
    uid = query.from_user.id
    if uid not in user_states or user_states[uid].get("step") != "duplicate_confirm":
        await query.answer("Session expire ho gaya, /add dobara chalayein.", show_alert=True)
        return

    await query.answer()
    user_states[uid]["step"] = "awaiting_channel"
    await safe_edit(
        query.message,
        "📢 <b>Step 2/3:</b> Target <b>Telegram Channel ID</b> bhejein (jaise <code>-1001234567890</code>)\n"
        "<i>Ya apne channel ka koi bhi message yahan forward kar dein:</i>"
    )


@app.on_callback_query(filters.regex("^cancel_add_flow$") & filters.user(ADMIN_ID))
async def cancel_add_flow_cb(_, query):
    user_states.pop(query.from_user.id, None)
    await query.answer("Cancelled")
    await safe_edit(
        query.message,
        "❌ Naya link add karna cancel kar diya gaya.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
        ])
    )


@app.on_message(filters.user(ADMIN_ID) & ~filters.command(["start", "add", "tasks", "list", "caption", "sync", "cancel", "delete"]))
async def handle_steps(_, message):
    uid = message.from_user.id
    if uid not in user_states:
        return

    state = user_states[uid]
    step = state["step"]

    # Step 1: MEGA Link + Duplicate Detection Warning
    if step == "awaiting_mega":
        text = (message.text or "").strip()
        if "mega.nz" not in text and "mega.co.nz" not in text:
            await message.reply_text("⚠️ Valid MEGA link bhejein (jisme <code>mega.nz</code> ho).", parse_mode=enums.ParseMode.HTML)
            return

        norm_input = normalize_mega_url(text)
        data = load_data()
        existing_matches = [
            t for t in data.get("tasks", [])
            if normalize_mega_url(t.get("mega_url", "")) == norm_input
        ]

        if existing_matches:
            state["mega_url"] = text
            state["step"] = "duplicate_confirm"

            match_lines = []
            buttons = []
            for m in existing_matches:
                tid = m["id"]
                sent_cnt = len(m.get("uploaded", []))
                st = "🟢 RUNNING" if tid in active_tasks else m.get("status", "idle").upper()
                match_lines.append(
                    f"• <b>Task #{tid}</b> [{st}] → Channel: <code>{m['channel_id']}</code> | Uploaded: <b>{sent_cnt}</b> files"
                )
                buttons.append([
                    InlineKeyboardButton(f"🔄 Sync Previous Task #{tid}", callback_data=f"resume_task_{tid}")
                ])

            buttons.append([
                InlineKeyboardButton("➕ Add Anyway (New Channel)", callback_data="dup_add_anyway"),
                InlineKeyboardButton("❌ Cancel", callback_data="cancel_add_flow")
            ])

            await message.reply_text(
                "⚠️ <b>Warning: Ye MEGA Link Pehle Se Added Hai!</b>\n\n"
                + "\n".join(match_lines)
                + "\n\nKya aap purane upload ko <b>Sync</b> karna chahte hain ya kisi naye channel ke liye add karna hai?",
                parse_mode=enums.ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(buttons)
            )
            return

        state["mega_url"] = text
        state["step"] = "awaiting_channel"
        await message.reply_text(
            "📢 <b>Step 2/3:</b> Target <b>Telegram Channel ID</b> bhejein (jaise <code>-1001234567890</code>)\n"
            "<i>Ya apne channel ka koi bhi message yahan forward kar dein:</i>",
            parse_mode=enums.ParseMode.HTML
        )

    # Step 2: Channel ID + Instant Peer/Admin Verification
    elif step == "awaiting_channel":
        channel_id = None
        if message.forward_from_chat and message.forward_from_chat.type in (enums.ChatType.CHANNEL, enums.ChatType.SUPERGROUP):
            channel_id = message.forward_from_chat.id
        else:
            text = (message.text or "").strip()
            try:
                channel_id = int(text)
            except ValueError:
                await message.reply_text(
                    "⚠️ Sahi numeric Channel ID bhejein (jaise <code>-1001234567890</code>) ya channel se koi post forward karein.",
                    parse_mode=enums.ParseMode.HTML
                )
                return

        ok, info = await verify_channel_access(channel_id)
        if not ok:
            await message.reply_text(info, parse_mode=enums.ParseMode.HTML)
            return

        state["channel_id"] = channel_id
        state["channel_title"] = info
        state["step"] = "awaiting_type"

        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎬 Sirf Videos", callback_data="mtype_video")],
            [InlineKeyboardButton("🖼️ Sirf Images", callback_data="mtype_image")],
            [InlineKeyboardButton("📁 Dono (Videos + Images)", callback_data="mtype_both")]
        ])
        await message.reply_text(
            f"✅ Channel Verified: <b>{esc(info)}</b> (<code>{channel_id}</code>)\n\n"
            f"🎯 <b>Step 3/3:</b> Is MEGA link se kya upload karna hai?",
            parse_mode=enums.ParseMode.HTML,
            reply_markup=buttons
        )

    # Global Caption Text Input
    elif step == "editing_global_caption":
        raw_text = (message.text or message.caption or "").strip()
        if not raw_text:
            await message.reply_text("⚠️ Caption text likh kar bhejein ya niche button dabayein.")
            return

        # Agar user ne khud HTML tags (<b...>) nahi likhe aur Telegram UI se bold/link format kiya hai toh .html preserve karein
        if "<" in raw_text and ">" in raw_text:
            custom_caption = raw_text
        elif message.entities:
            custom_caption = message.text.html
        elif message.caption_entities:
            custom_caption = message.caption.html
        else:
            custom_caption = raw_text

        user_states.pop(uid, None)
        set_global_caption(custom_caption)
        await message.reply_text(
            f"✅ <b>Global Caption Save Ho Gaya!</b>\n"
            f"<i>(Ab sabhi chalte hue aur naye uploads par yahi caption lagega)</i>\n\n"
            f"Saved Template:\n<code>{esc(custom_caption)}</code>",
            parse_mode=enums.ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
            ])
        )


@app.on_callback_query(filters.regex("^mtype_") & filters.user(ADMIN_ID))
async def select_media_type(_, query):
    uid = query.from_user.id
    if uid not in user_states or user_states[uid].get("step") != "awaiting_type":
        await query.answer("Session expire ho gaya, /add dobara chalayein.", show_alert=True)
        return

    media_type = query.data.split("_")[1]
    state = user_states.pop(uid)

    data = load_data()
    new_id = max([t["id"] for t in data["tasks"]], default=0) + 1
    new_task = {
        "id": new_id,
        "mega_url": state["mega_url"],
        "channel_id": state["channel_id"],
        "media_type": media_type,
        "status": "running",
        "uploaded": []
    }
    data["tasks"].append(new_task)
    save_data(data)

    global_cap = format_caption_preview(data.get("global_caption", "{filename}"))
    await safe_edit(
        query.message,
        f"✅ <b>Task #{new_id} Save Ho Gaya!</b>\n"
        f"• <b>Channel:</b> <b>{esc(state.get('channel_title', ''))}</b> (<code>{state['channel_id']}</code>)\n"
        f"• <b>Filter:</b> <code>{media_type.upper()}</code>\n"
        f"• <b>Global Caption:</b> <code>{esc(global_cap)}</code>\n\n"
        f"Upload start kar raha hoon...",
        reply_markup=get_task_controls(new_id)
    )
    asyncio.create_task(process_task(new_task, status_msg=query.message))


@app.on_callback_query(filters.regex(r"^cancel_task_(\d+)$") & filters.user(ADMIN_ID))
async def cancel_button_cb(_, query):
    task_id = int(query.data.split("_")[-1])
    if trigger_cancel(task_id):
        await query.answer(f"🛑 Task #{task_id} ko turant stop kiya ja raha hai...")
        if query.message and query.message.id not in active_status_msg_ids:
            text, kb = build_tasks_panel()
            await safe_edit(query.message, text, reply_markup=kb)
    else:
        await query.answer("Ye task abhi active nahi hai.", show_alert=True)


@app.on_callback_query(filters.regex(r"^remove_task_(\d+)$") & filters.user(ADMIN_ID))
async def remove_button_cb(_, query):
    task_id = int(query.data.split("_")[-1])
    remove_task_completely(task_id)
    await query.answer(f"🗑️ Task #{task_id} remove kar diya gaya!", show_alert=False)

    if query.message and query.message.id not in active_status_msg_ids:
        text, kb = build_tasks_panel()
        await safe_edit(query.message, text, reply_markup=kb)
    else:
        await safe_edit(query.message, f"🗑️ <b>Task #{task_id}</b> remove kar diya gaya.")


@app.on_callback_query(filters.regex(r"^resume_task_(\d+)$") & filters.user(ADMIN_ID))
async def resume_button_cb(_, query):
    user_states.pop(query.from_user.id, None)
    task_id = int(query.data.split("_")[-1])
    if task_id in active_tasks:
        await query.answer("Ye task pehle se chal raha hai!", show_alert=True)
        return

    data = load_data()
    task = next((t for t in data["tasks"] if t["id"] == task_id), None)
    if not task:
        await query.answer("Task nahi mila.", show_alert=True)
        return

    await query.answer(f"🔄 Task #{task_id} sync/start ho raha hai...")
    status_msg = await query.message.reply_text(
        f"⏳ <b>Task #{task_id}</b> sync ho raha hai...",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=get_task_controls(task_id)
    )
    asyncio.create_task(process_task(task, status_msg=status_msg))

    await asyncio.sleep(0.3)
    if query.message and query.message.id not in active_status_msg_ids:
        text, kb = build_tasks_panel()
        await safe_edit(query.message, text, reply_markup=kb)


@app.on_message(filters.command("cancel") & filters.user(ADMIN_ID))
async def cancel_cmd(_, message):
    user_states.pop(message.from_user.id, None)
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        if len(active_tasks) == 1:
            only_id = next(iter(active_tasks))
            trigger_cancel(only_id)
            await message.reply_text(f"🛑 Task #{only_id} ko turant stop kiya ja raha hai...")
            return
        await message.reply_text(
            f"Use karein: <code>/cancel &lt;id&gt;</code>\nActive Tasks: <code>{sorted(list(active_tasks)) or 'None'}</code>",
            parse_mode=enums.ParseMode.HTML
        )
        return

    task_id = int(parts[1])
    if trigger_cancel(task_id):
        await message.reply_text(f"🛑 Task #{task_id} ko turant stop kiya ja raha hai...")
    else:
        await message.reply_text(f"⚠️ Task #{task_id} abhi nahi chal raha hai.")


@app.on_message(filters.command("delete") & filters.user(ADMIN_ID))
async def delete_cmd(_, message):
    user_states.pop(message.from_user.id, None)
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.reply_text("Use karein: <code>/delete 1</code>", parse_mode=enums.ParseMode.HTML)
        return

    del_id = int(parts[1])
    remove_task_completely(del_id)
    await message.reply_text(f"🗑️ Task #{del_id} aur uska cache permanently remove kar diya gaya.")


@app.on_callback_query(filters.regex("^run_sync_btn$") & filters.user(ADMIN_ID))
async def run_sync_cb(_, query):
    user_states.pop(query.from_user.id, None)
    await query.answer("Syncing tasks...")
    await trigger_sync_all(query.message)


@app.on_message(filters.command("sync") & filters.user(ADMIN_ID))
async def sync_cmd(_, message):
    user_states.pop(message.from_user.id, None)
    await trigger_sync_all(message)


async def resume_interrupted_tasks():
    await asyncio.sleep(3)
    data = load_data()
    interrupted = [t for t in data["tasks"] if t.get("status") == "running"]
    if not interrupted:
        return

    await app.send_message(
        ADMIN_ID,
        f"🔄 <b>Restart Detected!</b>\n"
        f"{len(interrupted)} adhure task(s) ko wahi se resume kar raha hoon...",
        parse_mode=enums.ParseMode.HTML
    )
    for task in interrupted:
        status_msg = await app.send_message(
            ADMIN_ID,
            f"⏳ <b>Task #{task['id']}</b> resume ho raha hai...",
            parse_mode=enums.ParseMode.HTML,
            reply_markup=get_task_controls(task["id"])
        )
        asyncio.create_task(process_task(task, status_msg=status_msg))


async def main():
    await app.start()

    await app.set_bot_commands([
        BotCommand("start", "Bot dashboard aur quick buttons kholein"),
        BotCommand("add", "Naya MEGA link aur target channel add karein"),
        BotCommand("tasks", "Saare running/saved tasks dekhein aur remove karein"),
        BotCommand("caption", "Sabhi tasks ke liye Global Caption set karein"),
        BotCommand("sync", "Sabhi pending tasks ko run/resume karein"),
        BotCommand("cancel", "Chalte hue task ko turant stop karein"),
        BotCommand("delete", "Task aur cache permanently hatayein"),
    ])

    print("✅ Bot chalu ho gaya hai (Fixed Global Caption + Duplicate Link Warning + Auto-Resume)...")
    asyncio.create_task(resume_interrupted_tasks())
    await idle()
    await app.stop()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())