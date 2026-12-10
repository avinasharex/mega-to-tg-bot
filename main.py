import os
import re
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

# Default auto-sync cooldown: 5 ghante (Railway Variables me AUTO_SYNC_HOURS se change kar sakte hain)
try:
    AUTO_SYNC_HOURS = float(os.getenv("AUTO_SYNC_HOURS", "5"))
except ValueError:
    AUTO_SYNC_HOURS = 5.0
AUTO_SYNC_SECONDS = int(AUTO_SYNC_HOURS * 3600)

if not all([API_ID, API_HASH, BOT_TOKEN, ADMIN_ID]):
    print("❌ Error: .env file me API_ID, API_HASH, BOT_TOKEN, ya ADMIN_ID missing hai!")
    sys.exit(1)

API_ID = int(API_ID)
ADMIN_ID = int(ADMIN_ID)

BASE_DIR = Path(__file__).resolve().parent
# Agar Railway par /data volume attached hai toh mappings.json wahan safe rahega
PERSIST_DIR = Path("/data") if Path("/data").exists() and os.access("/data", os.W_OK) else BASE_DIR
DATA_FILE = PERSIST_DIR / "mappings.json"
DOWNLOAD_DIR = BASE_DIR / "temp_downloads"

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}

# ANSI color codes aur megatools --choose-files tree lines parser
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TREE_ITEM_RE = re.compile(
    r"^([|\-+`\\/\s├└─│]*?)(\d+)\.\s+(.+?)(?:\s+\(\d+(?:\.\d+)?\s*(?:B|[KMGT]i?B)\))?\s*$"
)

app = Client(
    str(PERSIST_DIR / "mega_to_tg_bot"),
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


class Quota509Error(Exception):
    pass


def esc(text) -> str:
    return html.escape(str(text))


def is_mega_quota_error(text: str) -> bool:
    low = text.lower()
    return any(sig in low for sig in (
        "returned 509",
        "error 509",
        "http 509",
        "509 bandwidth",
        "bandwidth limit",
        "over quota",
    ))


def is_folder_link(mega_url: str) -> bool:
    low = mega_url.lower()
    return "/folder/" in low or "#f!" in low


def normalize_mega_url(url: str) -> str:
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


def format_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    hrs, rem = divmod(secs, 3600)
    mins, _ = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m"
    return f"{max(1, mins)}m"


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
    PERSIST_DIR.mkdir(parents=True, exist_ok=True)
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


def update_task_state(
    task_id: int,
    status: str = None,
    uploaded_list: set = None,
    resume_at: float | None = None,
    clear_resume: bool = False
):
    if task_id in deleted_tasks:
        return
    data = load_data()
    for t in data["tasks"]:
        if t["id"] == task_id:
            if status is not None:
                t["status"] = status
            if uploaded_list is not None:
                t["uploaded"] = sorted(list(uploaded_list))
            if clear_resume:
                t.pop("resume_at", None)
            elif resume_at is not None:
                t["resume_at"] = resume_at
            break
    save_data(data)


def schedule_auto_sync(task_id: int, uploaded_list: set = None) -> float:
    resume_ts = time.time() + AUTO_SYNC_SECONDS
    update_task_state(
        task_id,
        status="quota_paused",
        uploaded_list=uploaded_list,
        resume_at=resume_ts
    )
    return resume_ts


async def cleanup_dir_async(target: Path):
    for _ in range(6):
        if not target.exists():
            return
        shutil.rmtree(target, ignore_errors=True)
        if not target.exists():
            return
        await asyncio.sleep(0.4)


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


def get_megatools_base_cmd() -> list[str]:
    if os.name == "nt":
        local_megatools = BASE_DIR / "megatools.exe"
        local_megadl = BASE_DIR / "megadl.exe"
        if local_megatools.exists():
            return [str(local_megatools), "dl"]
        if local_megadl.exists():
            return [str(local_megadl)]

    if shutil.which("megatools"):
        return ["megatools", "dl"]
    if shutil.which("megadl"):
        return ["megadl"]

    raise RuntimeError(
        "megatools nahi mila! Windows par megatools.exe project folder me rakhein, ya Linux par 'apt install megatools' chalayein."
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
                if not f.startswith(".megatools") and not f.startswith(".megatmp") and not f.endswith(".thumb.jpg"):
                    file_count += 1
            except OSError:
                pass
    return file_count, total_size


def kill_process_safe(proc):
    if proc and proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass


def parse_choose_files_tree(raw_output: str) -> list[tuple[int, str]]:
    items: list[tuple[int, str]] = []
    dir_stack: list[tuple[int, str]] = []

    for raw_line in raw_output.splitlines():
        clean_line = ANSI_ESCAPE_RE.sub("", raw_line).rstrip("\r\n")
        m = TREE_ITEM_RE.match(clean_line)
        if not m:
            continue

        prefix, num_str, item_name = m.group(1), m.group(2), m.group(3).strip()
        choice_idx = int(num_str)
        depth = len(prefix)

        while dir_stack and dir_stack[-1][0] >= depth:
            dir_stack.pop()

        if item_name.endswith("/"):
            folder_name = item_name.rstrip("/")
            if folder_name:
                dir_stack.append((depth, folder_name))
            continue

        parent_parts = [d[1] for d in dir_stack]
        rel_path = "/".join(parent_parts + [item_name]).replace("\\", "/")
        items.append((choice_idx, rel_path))

    return items


async def list_mega_items(task_id: int, mega_url: str) -> list[tuple[int | None, str]]:
    if task_id in cancelled_tasks or task_id in deleted_tasks:
        raise TaskCancelledError()

    if not is_folder_link(mega_url):
        return [(None, "__single_file__")]

    scan_dir = DOWNLOAD_DIR / f"scan_{task_id}"
    await cleanup_dir_async(scan_dir)
    os.makedirs(scan_dir, exist_ok=True)

    cmd = get_megatools_base_cmd() + ["--choose-files", "--no-progress", "--path", str(scan_dir), mega_url]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    running_processes[task_id] = proc

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(input=b"0\n"),
            timeout=120
        )
    except asyncio.TimeoutError:
        kill_process_safe(proc)
        try:
            await proc.wait()
        except Exception:
            pass
        raise RuntimeError("MEGA folder scan timeout (120s). Internet ya MEGA link check karein.")
    finally:
        running_processes.pop(task_id, None)
        await cleanup_dir_async(scan_dir)

    if task_id in cancelled_tasks or task_id in deleted_tasks:
        raise TaskCancelledError()

    out_text = stdout_bytes.decode(errors="ignore")
    err_text = stderr_bytes.decode(errors="ignore")
    combined_text = out_text + "\n" + err_text

    items = parse_choose_files_tree(combined_text)
    if items:
        return items

    clean_err = ANSI_ESCAPE_RE.sub("", err_text).strip()
    clean_out = ANSI_ESCAPE_RE.sub("", out_text).strip()

    if is_mega_quota_error(clean_err):
        raise Quota509Error(f"MEGA Server Error: {clean_err[:160]}")

    err_msg = clean_err or clean_out or "Folder khali hai ya link invalid/private hai"
    raise RuntimeError(err_msg[:300])


async def download_single_file(
    task_id: int,
    mega_url: str,
    choice_num: int | None,
    target_dir: str,
    file_label: str,
    file_idx: int,
    total_files: int,
    status_msg=None
) -> str:
    if task_id in cancelled_tasks or task_id in deleted_tasks:
        raise TaskCancelledError()

    os.makedirs(target_dir, exist_ok=True)
    cmd = get_megatools_base_cmd()
    if choice_num is not None:
        cmd.append("--choose-files")
    cmd.extend(["--path", target_dir, mega_url])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if choice_num is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    running_processes[task_id] = proc

    if choice_num is not None and proc.stdin:
        try:
            proc.stdin.write(f"{choice_num}\n".encode())
            await proc.stdin.drain()
        except Exception:
            pass

    stop_event = asyncio.Event()
    hit_509 = False
    quota_reason = ""
    stalled = False
    stderr_lines = []

    async def watch_stream(stream, collect_err: bool = False):
        nonlocal hit_509, quota_reason
        while not stop_event.is_set():
            try:
                line = await stream.readline()
            except Exception:
                break
            if not line:
                break
            decoded = ANSI_ESCAPE_RE.sub("", line.decode(errors="ignore")).strip()
            if decoded:
                if collect_err:
                    stderr_lines.append(decoded)
                if is_mega_quota_error(decoded):
                    hit_509 = True
                    quota_reason = decoded[:160]
                    kill_process_safe(proc)
                    break

    async def monitor_single_dl():
        nonlocal stalled
        start_t = time.time()
        last_bytes = -1
        last_growth = time.time()

        while not stop_event.is_set():
            await asyncio.sleep(2.5)
            if stop_event.is_set() or task_id in cancelled_tasks or task_id in deleted_tasks:
                break

            _, cur_bytes = get_folder_stats(target_dir)
            now = time.time()

            if cur_bytes > last_bytes:
                last_bytes = cur_bytes
                last_growth = now
            else:
                stall_limit = 120 if cur_bytes == 0 else 60
                if (now - last_growth) >= stall_limit:
                    stalled = True
                    kill_process_safe(proc)
                    break

            speed = cur_bytes / max(now - start_t, 0.1)
            task_live_status[task_id] = f"⬇️ File {file_idx}/{total_files} ({format_bytes(cur_bytes)})"

            status_note = (
                "<i>(Connecting & decrypting MEGA link...)</i>"
                if cur_bytes == 0
                else f"⚡ Speed: <code>{format_bytes(speed)}/s</code>"
            )
            text = (
                f"⬇️ <b>Task #{task_id}</b> | Downloading <b>{file_idx}/{total_files}</b>\n"
                f"📄 <code>{esc(file_label)}</code>\n\n"
                f"📦 Downloaded: <code>{format_bytes(cur_bytes)}</code>\n"
                f"{status_note}"
            )
            await safe_edit(status_msg, text, reply_markup=get_task_controls(task_id))

    t_out = asyncio.create_task(watch_stream(proc.stdout, collect_err=False))
    t_err = asyncio.create_task(watch_stream(proc.stderr, collect_err=True))
    t_mon = asyncio.create_task(monitor_single_dl())

    try:
        await proc.wait()
    finally:
        stop_event.set()
        t_out.cancel()
        t_err.cancel()
        t_mon.cancel()
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except Exception:
                pass
        running_processes.pop(task_id, None)

    if task_id in cancelled_tasks or task_id in deleted_tasks:
        raise TaskCancelledError()

    for root, _, files in os.walk(target_dir):
        for f in files:
            if not f.startswith(".megatools") and not f.startswith(".megatmp") and not f.endswith(".thumb.jpg"):
                return os.path.join(root, f)

    if hit_509:
        raise Quota509Error(f"MEGA Server Error: {quota_reason}")

    if stalled:
        raise Quota509Error("Download stall ho gaya (60s+ se koi naya byte nahi aaya).")

    err_msg = " | ".join(stderr_lines[-2:]) if stderr_lines else "File download failed"
    raise RuntimeError(err_msg[:250])


def is_real_image_header(file_path: str) -> bool:
    try:
        with open(file_path, "rb") as f:
            header = f.read(32)
        if header.startswith(b"\xff\xd8\xff"):
            return True
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            return True
        if header.startswith((b"GIF87a", b"GIF89a")):
            return True
        if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return True
        if header.startswith(b"BM"):
            return True
    except OSError:
        pass
    return False


def filter_ext_by_media_type(filename: str, media_type: str) -> str | None:
    ext = Path(filename).suffix.lower()
    mt = (media_type or "").strip().lower()
    if mt == "video":
        return "video" if ext in VIDEO_EXTS else None
    if mt == "image":
        return "image" if ext in IMAGE_EXTS else None
    if mt == "both":
        if ext in VIDEO_EXTS:
            return "video"
        if ext in IMAGE_EXTS:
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


async def extract_video_metadata_and_thumb(video_path: str) -> tuple[int, int, int, str | None]:
    """
    ffprobe aur ffmpeg se video ki asli duration, width, height, aur 320px JPEG thumbnail
    nikalta hai taaki Telegram par 0:00 ya black thumbnail na dikhe.
    """
    duration = 0
    width = 0
    height = 0
    thumb_path = None

    if shutil.which("ffprobe"):
        try:
            probe_cmd = [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,duration:format=duration",
                "-of", "json",
                video_path
            ]
            proc = await asyncio.create_subprocess_exec(
                *probe_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            info = json.loads(stdout.decode(errors="ignore"))
            streams = info.get("streams") or []
            fmt = info.get("format") or {}

            if streams:
                width = int(streams[0].get("width") or 0)
                height = int(streams[0].get("height") or 0)
                raw_dur = streams[0].get("duration") or fmt.get("duration") or 0
            else:
                raw_dur = fmt.get("duration") or 0

            try:
                duration = int(float(raw_dur))
            except (ValueError, TypeError):
                duration = 0
        except Exception as e:
            print(f"[ffprobe warning] {e}")

    if shutil.which("ffmpeg"):
        try:
            candidate_thumb = f"{video_path}.thumb.jpg"
            seek_sec = min(3, max(1, duration // 5)) if duration >= 4 else 0
            thumb_cmd = [
                "ffmpeg",
                "-y",
                "-ss", str(seek_sec),
                "-i", video_path,
                "-vframes", "1",
                "-vf", "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease",
                "-q:v", "5",
                candidate_thumb
            ]
            proc = await asyncio.create_subprocess_exec(
                *thumb_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            await asyncio.wait_for(proc.communicate(), timeout=25)
            if os.path.exists(candidate_thumb) and os.path.getsize(candidate_thumb) > 0:
                thumb_path = candidate_thumb
        except Exception as e:
            print(f"[ffmpeg thumb warning] {e}")

    return duration, width, height, thumb_path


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

        is_final_big = (current >= total and total > 5 * 1024 * 1024)
        if now - last_edit < 2.2 and not is_final_big:
            return
        last_edit = now

        bar = make_progress_bar(pct)
        text = (
            f"📤 <b>Task #{task_id}</b> | Uploading <b>{file_idx}/{total_files}</b>\n"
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
        duration, width, height, thumb_path = await extract_video_metadata_and_thumb(file_path)
        video_kwargs = {
            "chat_id": channel_id,
            "video": file_path,
            "caption": caption,
            "supports_streaming": True,
            "progress": progress_cb,
        }
        if duration > 0:
            video_kwargs["duration"] = duration
        if width > 0 and height > 0:
            video_kwargs["width"] = width
            video_kwargs["height"] = height
        if thumb_path:
            video_kwargs["thumb"] = thumb_path

        try:
            await _send_with_caption_fallback(app.send_video, **video_kwargs)
        finally:
            if thumb_path and os.path.exists(thumb_path):
                try:
                    os.remove(thumb_path)
                except OSError:
                    pass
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

    task_live_status[task_id] = "🔍 Scanning MEGA folder..."
    sent_count = 0
    uploaded_list = set()
    task_root_dir = DOWNLOAD_DIR / f"task_{task_id}"

    try:
        data = load_data()
        current_task = next((t for t in data["tasks"] if t["id"] == task_id), task)

        mega_url = current_task["mega_url"]
        channel_id = int(current_task["channel_id"])
        media_type = current_task["media_type"]
        uploaded_list = {p.replace("\\", "/") for p in current_task.get("uploaded", [])}

        ok, info = await verify_channel_access(channel_id)
        if not ok:
            update_task_state(task_id, status="failed", clear_resume=True)
            await safe_edit(status_msg, f"<b>Task #{task_id} Rok Diya Gaya:</b>\n\n{info}")
            return

        update_task_state(task_id, status="running", clear_resume=True)

        await safe_edit(
            status_msg,
            f"🔍 <b>Task #{task_id}</b>: MEGA folder scan ho raha hai (0 MB bandwidth)...\n"
            f"• Channel: <b>{esc(info)}</b> (<code>{channel_id}</code>)\n"
            f"• Filter: <b>{media_type.upper()}</b>",
            reply_markup=get_task_controls(task_id)
        )

        # Step 1: Bina download kiye folder ke andar ki saari files ke index numbers aur paths nikalein
        all_items = await list_mega_items(task_id, mega_url)

        pending_items = []
        for choice_num, rel_path in all_items:
            if rel_path in uploaded_list:
                continue
            if rel_path == "__single_file__":
                pending_items.append((None, rel_path, None))
                continue
            kind = filter_ext_by_media_type(rel_path, media_type)
            if kind:
                pending_items.append((choice_num, rel_path, kind))

        pending_items.sort(key=lambda x: x[1])
        total_pending = len(pending_items)

        if total_pending == 0:
            update_task_state(task_id, status="completed", uploaded_list=uploaded_list, clear_resume=True)
            await cleanup_dir_async(task_root_dir)
            await safe_edit(
                status_msg,
                f"✅ <b>Task #{task_id} Complete!</b>\n"
                f"• Total files scanned: <b>{len(all_items)}</b>\n"
                f"• Upload karne ke liye koi nayi <b>{media_type.upper()}</b> file nahi bachi.\n"
                f"• Total uploaded: <b>{len(uploaded_list)}</b>",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
                ])
            )
            return

        await safe_edit(
            status_msg,
            f"✅ <b>Scan Complete!</b>\n"
            f"• Folder me total files: <b>{len(all_items)}</b>\n"
            f"• Matching <b>{media_type.upper()}</b> pending: <b>{total_pending}</b>\n\n"
            f"File 1/{total_pending} download shuru kar raha hoon...",
            reply_markup=get_task_controls(task_id)
        )

        # Step 2: 1-by-1 Download -> Upload -> Delete Loop
        for idx, (choice_num, rel_path, kind) in enumerate(pending_items, start=1):
            if task_id in cancelled_tasks or task_id in deleted_tasks:
                raise TaskCancelledError()

            display_name = "MEGA File" if rel_path == "__single_file__" else Path(rel_path).name
            item_dir = task_root_dir / f"item_{idx}"
            await cleanup_dir_async(item_dir)

            try:
                downloaded_path = await download_single_file(
                    task_id=task_id,
                    mega_url=mega_url,
                    choice_num=choice_num,
                    target_dir=str(item_dir),
                    file_label=display_name,
                    file_idx=idx,
                    total_files=total_pending,
                    status_msg=status_msg
                )

                file_name = Path(downloaded_path).name
                actual_kind = kind or filter_ext_by_media_type(file_name, media_type)

                # Non-matching file ya fake .mp4 image header skip karein
                if not actual_kind or (media_type == "video" and is_real_image_header(downloaded_path)):
                    uploaded_list.add(rel_path)
                    update_task_state(task_id, status="running", uploaded_list=uploaded_list)
                    await cleanup_dir_async(item_dir)
                    continue

                global_cap = get_global_caption()
                file_size = os.path.getsize(downloaded_path)
                final_caption = build_final_caption(global_cap, file_name, file_size)
                task_live_status[task_id] = f"📤 File {idx}/{total_pending} — 0.0%"

                progress_cb = make_progress_callback(task_id, idx, total_pending, file_name, status_msg)
                await safe_edit(
                    status_msg,
                    f"📤 <b>Task #{task_id}</b> | Uploading <b>{idx}/{total_pending}</b>\n"
                    f"📄 <code>{esc(file_name)}</code>\n\n"
                    f"<code>[{make_progress_bar(0)}]</code> <b>0.0%</b>\n"
                    f"📦 <code>0.0 B</code> / <code>{format_bytes(file_size)}</code>",
                    reply_markup=get_task_controls(task_id)
                )

                try:
                    await upload_media_file(channel_id, downloaded_path, final_caption, actual_kind, progress_cb)
                except FloodWait as e:
                    await asyncio.sleep(e.value)
                    if task_id in cancelled_tasks or task_id in deleted_tasks:
                        raise TaskCancelledError()
                    await upload_media_file(channel_id, downloaded_path, final_caption, actual_kind, progress_cb)

                uploaded_list.add(rel_path)
                update_task_state(task_id, status="running", uploaded_list=uploaded_list)
                sent_count += 1

                # Upload hote hi local disk se file turant delete karein
                await cleanup_dir_async(item_dir)
                await asyncio.sleep(1.5)

            except (TaskCancelledError, asyncio.CancelledError):
                raise TaskCancelledError()
            except Quota509Error as q_err:
                await cleanup_dir_async(item_dir)
                resume_ts = schedule_auto_sync(task_id, uploaded_list=uploaded_list)
                wait_str = format_duration(resume_ts - time.time())
                remaining_after = total_pending - (idx - 1)
                await safe_edit(
                    status_msg,
                    f"⏸️ <b>Task #{task_id} — Auto-Sync Scheduled</b>\n\n"
                    f"• <b>Reason:</b> <code>{esc(q_err)}</code>\n"
                    f"• Is batch me uploaded: <b>{sent_count}</b> files\n"
                    f"• Total uploaded so far: <b>{len(uploaded_list)}</b> files\n"
                    f"• Baaki pending: <b>{remaining_after}</b> files\n\n"
                    f"🤖 <b>Auto-Sync Active:</b> Bot khud <b>{wait_str}</b> baad yahin se resume karega.\n"
                    f"<i>(Live countdown dekhne ke liye niche 'All Tasks' dabayein)</i>",
                    reply_markup=InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("▶️ Sync Now", callback_data=f"resume_task_{task_id}"),
                            InlineKeyboardButton("⏹️ Off Auto-Sync", callback_data=f"stop_autosync_{task_id}")
                        ],
                        [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
                    ])
                )
                return
            except (PeerIdInvalid, ChannelPrivate, ChatWriteForbidden, UserNotParticipant) as perm_err:
                update_task_state(task_id, status="failed", uploaded_list=uploaded_list, clear_resume=True)
                await cleanup_dir_async(item_dir)
                await safe_edit(
                    status_msg,
                    f"❌ <b>Task #{task_id} Channel Permission Error:</b>\n<code>{esc(perm_err)}</code>\n\n"
                    f"Bot ko channel me Admin banakar <code>/sync</code> chalayein."
                )
                return
            except Exception as file_err:
                print(f"Skipping file {display_name} due to error: {file_err}")
                await cleanup_dir_async(item_dir)

        if task_id not in deleted_tasks:
            update_task_state(task_id, status="completed", uploaded_list=uploaded_list, clear_resume=True)
        await cleanup_dir_async(task_root_dir)

        await safe_edit(
            status_msg,
            f"✅ <b>Task #{task_id} Poora Complete Ho Gaya!</b>\n"
            f"• Channel: <code>{channel_id}</code>\n"
            f"• Is session me uploaded: <b>{sent_count}</b>\n"
            f"• Total uploaded: <b>{len(uploaded_list)}</b>",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
            ])
        )

    except (TaskCancelledError, asyncio.CancelledError):
        if task_id in deleted_tasks:
            await cleanup_dir_async(task_root_dir)
            await safe_edit(status_msg, f"🗑️ <b>Task #{task_id}</b> ko rok kar permanently remove kar diya gaya.")
        else:
            update_task_state(task_id, status="cancelled", uploaded_list=uploaded_list, clear_resume=True)
            await safe_edit(
                status_msg,
                f"🛑 <b>Task #{task_id} Stop Kar Diya Gaya!</b>\n"
                f"• Total saved progress: <b>{len(uploaded_list)}</b> files",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📋 Manage Tasks", callback_data="open_tasks_panel")]
                ])
            )
    except Quota509Error as q_err:
        resume_ts = schedule_auto_sync(task_id, uploaded_list=uploaded_list)
        wait_str = format_duration(resume_ts - time.time())
        await safe_edit(
            status_msg,
            f"⏸️ <b>Task #{task_id} — Auto-Sync Scheduled</b>\n\n"
            f"• <b>Reason:</b> <code>{esc(q_err)}</code>\n"
            f"🤖 Bot khud <b>{wait_str}</b> baad dobara try karega.\n"
            f"<i>(Live countdown dekhne ke liye 'All Tasks' dabayein)</i>",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("▶️ Sync Now", callback_data=f"resume_task_{task_id}"),
                    InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")
                ]
            ])
        )
    except Exception as fatal_err:
        update_task_state(task_id, status="failed", uploaded_list=uploaded_list, clear_resume=True)
        await safe_edit(
            status_msg,
            f"❌ <b>Task #{task_id} Error:</b>\n<code>{esc(fatal_err)}</code>",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 All Tasks", callback_data="open_tasks_panel")]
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
            await cleanup_dir_async(task_root_dir)


def trigger_cancel(task_id: int) -> bool:
    if task_id not in active_tasks:
        return False
    cancelled_tasks.add(task_id)
    kill_process_safe(running_processes.get(task_id))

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
    asyncio.create_task(cleanup_dir_async(DOWNLOAD_DIR / f"task_{task_id}"))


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
    now = time.time()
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
        raw_status = t.get("status", "idle").lower()
        resume_at = t.get("resume_at")

        if is_stopping:
            status_label = "🟡 STOPPING..."
        elif is_running:
            status_label = "🟢 RUNNING"
        elif raw_status == "quota_paused":
            rem = format_duration(resume_at - now) if resume_at else f"{AUTO_SYNC_HOURS:g}h"
            status_label = f"⏳ AUTO-SYNC IN {rem}"
        else:
            status_label = f"⚪ {raw_status.upper()}"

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
        elif raw_status == "quota_paused":
            buttons.append([
                InlineKeyboardButton(f"▶️ Sync Now #{tid}", callback_data=f"resume_task_{tid}"),
                InlineKeyboardButton(f"⏹️ Off Auto #{tid}", callback_data=f"stop_autosync_{tid}"),
                InlineKeyboardButton(f"🗑️ Del #{tid}", callback_data=f"remove_task_{tid}")
            ])
        else:
            buttons.append([
                InlineKeyboardButton(f"▶️ Run / Sync #{tid}", callback_data=f"resume_task_{tid}"),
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


# --- UI HELPERS ---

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
        f"• Variables: <code>{{filename}}</code>, <code>{{name}}</code>, <code>{{size}}</code>",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=kb
    )


async def trigger_sync_all(reply_target, force_reset: bool = True):
    data = load_data()
    if not data["tasks"]:
        await reply_target.reply_text(
            "⚠️ Abhi koi task saved nahi hai.\nPehle <code>/add</code> bhej kar apna MEGA link aur channel add karein.",
            parse_mode=enums.ParseMode.HTML
        )
        return

    started = 0
    for task in data["tasks"]:
        tid = task["id"]
        if force_reset and tid in active_tasks:
            trigger_cancel(tid)
            active_tasks.discard(tid)
            await asyncio.sleep(0.3)

        if tid not in active_tasks:
            t_msg = await reply_target.reply_text(
                f"⏳ <b>Task #{tid}</b> start ho raha hai...",
                parse_mode=enums.ParseMode.HTML,
                reply_markup=get_task_controls(tid)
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
            InlineKeyboardButton("🔄 Sync All Now", callback_data="run_sync_btn")
        ]
    ])
    await message.reply_text(
        f"<b>MEGA to Telegram Auto-Uploader (Auto-Sync Mode)</b>\n\n"
        f"📝 <b>Global Caption:</b> <code>{esc(global_cap)}</code>\n"
        f"🤖 <b>Auto-Sync Cooldown:</b> Every <b>{AUTO_SYNC_HOURS:g} hours</b> on 5 GB limit\n\n"
        f"• <code>/add</code> — Naya MEGA link aur target channel add karein\n"
        f"• <code>/tasks</code> — Live progress aur Auto-Sync countdown dekhein\n"
        f"• <code>/sync</code> — Abhi turant pending files check/resume karein\n"
        f"• <code>/caption</code> — Global Caption set/edit karein",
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
    await query.answer("Refreshing...")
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


@app.on_callback_query(filters.regex(r"^stop_autosync_(\d+)$") & filters.user(ADMIN_ID))
async def stop_autosync_cb(_, query):
    task_id = int(query.data.split("_")[-1])
    update_task_state(task_id, status="cancelled", clear_resume=True)
    await query.answer(f"⏹️ Task #{task_id} ka Auto-Sync band kar diya gaya.")
    if query.message and query.message.id not in active_status_msg_ids:
        text, kb = build_tasks_panel()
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
    await send_caption_prompt(message.from_user.id, message)


@app.on_callback_query(filters.regex("^open_caption_menu$") & filters.user(ADMIN_ID))
async def open_caption_menu_cb(_, query):
    await query.answer()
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
        f"• New Caption: <code>{esc(label)}</code>",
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
                + "\n\nKya aap purane upload ko <b>Sync</b> karna chahte hain ya naye channel me add karna hai?",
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

    elif step == "editing_global_caption":
        raw_text = (message.text or message.caption or "").strip()
        if not raw_text:
            await message.reply_text("⚠️ Caption text likh kar bhejein ya niche button dabayein.")
            return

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
            f"✅ <b>Global Caption Save Ho Gaya!</b>\n\n"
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
        f"Scanning shuru ho rahi hai...",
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
        await query.answer("Task nahi mila (redeploy ke baad /add se dobara add karein).", show_alert=True)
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
    await trigger_sync_all(query.message, force_reset=True)


@app.on_message(filters.command("sync") & filters.user(ADMIN_ID))
async def sync_cmd(_, message):
    user_states.pop(message.from_user.id, None)
    await trigger_sync_all(message, force_reset=True)


async def start_keepalive_http_server():
    port = int(os.getenv("PORT", "8080"))

    async def handle_client(reader, writer):
        try:
            await reader.read(1024)
            body = f"OK | Active Tasks: {len(active_tasks)}".encode()
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(resp)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    try:
        server = await asyncio.start_server(handle_client, "0.0.0.0", port)
        print(f"🌐 Keep-alive HTTP server listening on port {port}")
        asyncio.create_task(server.serve_forever())
    except Exception as e:
        print(f"[HTTP Keep-Alive Warning] {e}")


async def auto_sync_scheduler():
    await asyncio.sleep(5)
    while True:
        try:
            now = time.time()
            data = load_data()
            for task in data.get("tasks", []):
                tid = task["id"]
                if tid in active_tasks or tid in deleted_tasks:
                    continue
                if task.get("status") != "quota_paused":
                    continue

                resume_at = task.get("resume_at")
                if not resume_at:
                    schedule_auto_sync(tid)
                    continue

                if now >= float(resume_at):
                    status_msg = await app.send_message(
                        ADMIN_ID,
                        f"🤖 <b>Auto-Sync Triggered!</b>\n"
                        f"Cooldown poora ho gaya hai — <b>Task #{tid}</b> ko wahi se resume kar raha hoon...",
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=get_task_controls(tid)
                    )
                    asyncio.create_task(process_task(task, status_msg=status_msg))
                    await asyncio.sleep(2)
        except Exception as e:
            print(f"[Auto-Sync Scheduler Warning] {e}")

        await asyncio.sleep(30)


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

    try:
        await app.get_users(ADMIN_ID)
    except Exception:
        pass

    await app.set_bot_commands([
        BotCommand("start", "Bot dashboard aur quick buttons kholein"),
        BotCommand("add", "Naya MEGA link aur target channel add karein"),
        BotCommand("tasks", "Saare running/auto-sync tasks dekhein aur manage karein"),
        BotCommand("sync", "Sabhi pending tasks ko abhi turant run/resume karein"),
        BotCommand("caption", "Sabhi tasks ke liye Global Caption set karein"),
        BotCommand("cancel", "Chalte hue task ko turant stop karein"),
        BotCommand("delete", "Task aur cache permanently hatayein"),
    ])

    await start_keepalive_http_server()
    print(f"✅ Bot chalu ho gaya hai (Auto-Thumbnail + Real Duration + 1-by-1 Streaming)...")
    asyncio.create_task(resume_interrupted_tasks())
    asyncio.create_task(auto_sync_scheduler())
    await idle()
    await app.stop()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())