import os
import logging
import sqlite3
import json
import random
import string
import base64
from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
)
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    Defaults,
    filters,
)

# ============================================================
# LOAD ENV
# ============================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0")) if os.getenv("ADMIN_ID") else 0
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
FREE_MODE = os.getenv("FREE_MODE", "0") == "1"
DB_PATH = os.getenv("DB_PATH", "study_hero.db")

if not BOT_TOKEN:
    raise RuntimeError("Bạn chưa cấu hình BOT_TOKEN trong .env")

TZ = "Asia/Bangkok"
defaults = Defaults(parse_mode=ParseMode.HTML, tzinfo=ZoneInfo(TZ))

# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("study_hero")

# ============================================================
# DB INIT
# ============================================================


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    # User info + statistics
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            chat_id       INTEGER PRIMARY KEY,
            username      TEXT,
            full_name     TEXT,
            created_at    TEXT,
            last_seen     TEXT,
            total_errors  INTEGER DEFAULT 0,
            total_ok      INTEGER DEFAULT 0,
            solved_count  INTEGER DEFAULT 0,
            license_key   TEXT,
            license_until TEXT
        )
        """
    )

    # Study config / timetable / uniforms
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            chat_id      INTEGER PRIMARY KEY,
            study_time   TEXT,   -- 'HH:MM'
            subjects     TEXT,   -- 'Toán,Lý,Hóa'
            timetable    TEXT,   -- JSON string: {"0":"Toán,Lý", "1":"Văn,Anh"}
            uniform_pe   INTEGER DEFAULT 0,
            uniform_qpan INTEGER DEFAULT 0
        )
        """
    )

    # License system
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS license_keys (
            key           TEXT PRIMARY KEY,
            owner_chat_id INTEGER,
            max_devices   INTEGER DEFAULT 1,
            expires_at    TEXT,    -- ISO datetime
            is_banned     INTEGER DEFAULT 0,
            created_by    INTEGER,
            created_at    TEXT
        )
        """
    )

    # Punish logs
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS punish_logs (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id    INTEGER,
            date       TEXT,
            reason     TEXT,
            created_at TEXT
        )
        """
    )

    # Homework
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS homework (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id    INTEGER,
            title      TEXT,
            subject    TEXT,
            due_date   TEXT,
            created_at TEXT,
            is_done    INTEGER DEFAULT 0
        )
        """
    )

    conn.commit()
    conn.close()


# ============================================================
# UTILS
# ============================================================


def now_str() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def generate_key(length: int = 25) -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "".join(random.choice(alphabet) for _ in range(length))


def get_user(chat_id: int) -> sqlite3.Row:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,))
    row = cur.fetchone()
    if not row:
        cur.execute(
            """
            INSERT INTO users (chat_id, username, full_name, created_at, last_seen)
            VALUES (?, ?, ?, ?, ?)
            """,
            (chat_id, "", "", now_str(), now_str()),
        )
        conn.commit()
        cur.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,))
        row = cur.fetchone()
    conn.close()
    return row


def update_user_seen(chat_id: int, username: str, full_name: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE users
        SET username = ?, full_name = ?, last_seen = ?
        WHERE chat_id = ?
        """,
        (username or "", full_name or "", now_str(), chat_id),
    )
    conn.commit()
    conn.close()


def get_settings(chat_id: int) -> sqlite3.Row:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM settings WHERE chat_id = ?", (chat_id,))
    row = cur.fetchone()
    if not row:
        cur.execute(
            """
            INSERT INTO settings (chat_id, study_time, subjects, timetable, uniform_pe, uniform_qpan)
            VALUES (?, ?, ?, ?, 0, 0)
            """,
            (chat_id, "", "", json.dumps({})),
        )
        conn.commit()
        cur.execute("SELECT * FROM settings WHERE chat_id = ?", (chat_id,))
        row = cur.fetchone()
    conn.close()
    return row


def save_settings(
    chat_id: int,
    study_time: str = None,
    subjects: str = None,
    timetable: dict | None = None,
    uniform_pe: int | None = None,
    uniform_qpan: int | None = None,
):
    settings = get_settings(chat_id)
    conn = get_conn()
    cur = conn.cursor()

    if study_time is None:
        study_time = settings["study_time"] or ""
    if subjects is None:
        subjects = settings["subjects"] or ""
    if timetable is None:
        timetable_str = settings["timetable"] or json.dumps({})
    else:
        timetable_str = json.dumps(timetable, ensure_ascii=False)
    if uniform_pe is None:
        uniform_pe = int(settings["uniform_pe"] or 0)
    if uniform_qpan is None:
        uniform_qpan = int(settings["uniform_qpan"] or 0)

    cur.execute(
        """
        INSERT INTO settings (chat_id, study_time, subjects, timetable, uniform_pe, uniform_qpan)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            study_time = excluded.study_time,
            subjects = excluded.subjects,
            timetable = excluded.timetable,
            uniform_pe = excluded.uniform_pe,
            uniform_qpan = excluded.uniform_qpan
        """,
        (chat_id, study_time, subjects, timetable_str, uniform_pe, uniform_qpan),
    )
    conn.commit()
    conn.close()


def get_timetable_dict(settings_row: sqlite3.Row) -> dict:
    raw = settings_row["timetable"] or "{}"
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def weekday_name(idx: int) -> str:
    names = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "Chủ nhật"]
    return names[idx] if 0 <= idx < len(names) else f"Ngày {idx}"


def is_admin(chat_id: int) -> bool:
    return ADMIN_ID != 0 and chat_id == ADMIN_ID


# ============================================================
# LICENSE SYSTEM
# ============================================================


def get_valid_license(chat_id: int) -> sqlite3.Row | None:
    user = get_user(chat_id)
    if not user["license_key"] or not user["license_until"]:
        return None
    try:
        until = datetime.fromisoformat(user["license_until"])
    except Exception:
        return None
    if until < datetime.utcnow():
        return None
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM license_keys WHERE key = ?",
        (user["license_key"],),
    )
    key_row = cur.fetchone()
    conn.close()
    if not key_row or key_row["is_banned"]:
        return None
    return key_row


def link_key_to_user(chat_id: int, key_str: str) -> str:
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("SELECT * FROM license_keys WHERE key = ?", (key_str,))
    key_row = cur.fetchone()
    if not key_row:
        conn.close()
        return "❌ Key không tồn tại."

    if key_row["is_banned"]:
        conn.close()
        return "❌ Key này đã bị khóa bởi admin."

    if key_row["owner_chat_id"] not in (None, 0, chat_id):
        conn.close()
        return "❌ Key này đã được gắn cho tài khoản khác."

    # 30 ngày mặc định
    if not key_row["expires_at"]:
        expires_at = datetime.utcnow() + timedelta(days=30)
    else:
        expires_at = datetime.fromisoformat(key_row["expires_at"])

    cur.execute(
        """
        UPDATE license_keys
        SET owner_chat_id = ?, expires_at = ?
        WHERE key = ?
        """,
        (chat_id, expires_at.isoformat(timespec="seconds"), key_str),
    )

    cur.execute(
        """
        UPDATE users
        SET license_key = ?, license_until = ?
        WHERE chat_id = ?
        """,
        (key_str, expires_at.isoformat(timespec="seconds"), chat_id),
    )

    conn.commit()
    conn.close()
    return f"✅ Gắn key thành công!\nKey: <code>{key_str}</code>\nHạn dùng: <b>{expires_at.date()}</b>"


def license_required(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        if FREE_MODE:
            return await func(update, context)

        key_row = get_valid_license(chat_id)
        if not key_row:
            text = (
                "🔐 Bot đang ở chế độ yêu cầu key.\n"
                "Bạn cần nhập key để dùng đầy đủ chức năng.\n"
                "➡ Dùng lệnh: <code>/unlock KEY_CỦA_BẠN</code>\n"
                "Nếu chưa có key, liên hệ admin."
            )
            if update.message:
                await update.message.reply_text(text)
            elif update.callback_query:
                await update.callback_query.message.reply_text(text)
            return
        return await func(update, context)

    return wrapper


# ============================================================
# PUNISH / RANK
# ============================================================


def add_punish_log(chat_id: int, reason: str):
    today_str = datetime.utcnow().date().isoformat()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO punish_logs (chat_id, date, reason, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (chat_id, today_str, reason, now_str()),
    )
    cur.execute(
        "UPDATE users SET total_errors = total_errors + 1 WHERE chat_id = ?",
        (chat_id,),
    )
    conn.commit()
    conn.close()


def add_ok_log(chat_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET total_ok = total_ok + 1 WHERE chat_id = ?",
        (chat_id,),
    )
    conn.commit()
    conn.close()


def get_user_stats(chat_id: int) -> tuple[int, int]:
    user = get_user(chat_id)
    return int(user["total_errors"] or 0), int(user["total_ok"] or 0)


def get_rank_list(limit: int = 10) -> list[sqlite3.Row]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT chat_id, username, full_name, total_errors, total_ok
        FROM users
        ORDER BY total_errors DESC, total_ok DESC
        LIMIT ?
        """,
        (limit,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def get_badge_for_user(chat_id: int) -> str:
    errors, ok_count = get_user_stats(chat_id)

    if errors == 0 and ok_count > 0:
        return "🏅 Học sinh siêu chăm"
    if errors <= 3:
        return "🥈 Học sinh chăm chỉ"
    if errors <= 7:
        return "🥉 Học sinh cần cố gắng"
    if errors <= 15:
        return "⚠️ Lười học có kiểm soát (?)"
    return "💀 Trùm trốn học"


# ============================================================
# HOMEWORK
# ============================================================


def add_homework(
    chat_id: int, title: str, subject: str, due_date: str | None
) -> None:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO homework (chat_id, title, subject, due_date, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (chat_id, title, subject, due_date or "", now_str()),
    )
    conn.commit()
    conn.close()


def list_homework(chat_id: int, only_today: bool = False) -> list[sqlite3.Row]:
    conn = get_conn()
    cur = conn.cursor()
    if only_today:
        today = datetime.utcnow().date().isoformat()
        cur.execute(
            """
            SELECT * FROM homework
            WHERE chat_id = ? AND is_done = 0 AND (due_date = ? OR due_date = '')
            ORDER BY created_at ASC
            """,
            (chat_id, today),
        )
    else:
        cur.execute(
            """
            SELECT * FROM homework
            WHERE chat_id = ? AND is_done = 0
            ORDER BY due_date ASC, created_at ASC
            """,
            (chat_id,),
        )
    rows = cur.fetchall()
    conn.close()
    return rows


def mark_homework_done(chat_id: int, hw_id: int) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE homework SET is_done = 1 WHERE chat_id = ? AND id = ?",
        (chat_id, hw_id),
    )
    changed = cur.rowcount > 0
    conn.commit()
    conn.close()
    return changed


# ============================================================
# AI (GPT + OCR)
# ============================================================


def call_openai_chat(messages: list[dict]) -> str:
    if not OPENAI_API_KEY:
        return "❌ OPENAI_API_KEY chưa được cấu hình, liên hệ admin."

    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "gpt-4o-mini",
        "messages": messages,
        "temperature": 0.3,
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        logger.exception("OpenAI API error")
        return f"❌ Lỗi gọi OpenAI: {e}"


async def ai_text_solve(question: str) -> str:
    system = (
        "Bạn là gia sư giải bài tập cho học sinh phổ thông Việt Nam. "
        "Giải từng bước, trình bày gọn, dễ hiểu, không nói lan man."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]
    return call_openai_chat(messages)


async def ai_image_solve(img_bytes: bytes) -> str:
    if not OPENAI_API_KEY:
        return "❌ OPENAI_API_KEY chưa được cấu hình, không thể dùng AI với ảnh."

    b64 = base64.b64encode(img_bytes).decode("utf-8")
    img_url = f"data:image/jpeg;base64,{b64}"

    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY}",
        "Content-Type": "application/json",
    }
    messages = [
        {
            "role": "system",
            "content": (
                "Bạn là gia sư giải bài tập. Hãy đọc đề trong ảnh, "
                "chuyển thành text và giải chi tiết từng bước."
            ),
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Giải bài trong ảnh, trình bày rõ ràng."},
                {"type": "image_url", "image_url": {"url": img_url}},
            ],
        },
    ]
    payload = {
        "model": "gpt-4o-mini",
        "messages": messages,
        "temperature": 0.2,
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=120)
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        logger.exception("OpenAI vision error")
        return f"❌ Lỗi AI khi đọc ảnh: {e}"


# ============================================================
# KEYBOARD / MENU
# ============================================================

BTN_STUDY = "📚 Học tập"
BTN_HOMEWORK = "📝 Bài tập"
BTN_STATS = "📊 Lỗi & Rank"
BTN_CONFIG = "⚙️ Cấu hình"
BTN_KEY = "🔑 Key"
BTN_AI = "🤖 Hỏi AI"


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    kb = [
        [KeyboardButton(BTN_STUDY), KeyboardButton(BTN_HOMEWORK)],
        [KeyboardButton(BTN_STATS), KeyboardButton(BTN_CONFIG)],
        [KeyboardButton(BTN_KEY), KeyboardButton(BTN_AI)],
    ]
    return ReplyKeyboardMarkup(kb, resize_keyboard=True)


# ============================================================
# COMMAND HANDLERS
# ============================================================


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user_tg = update.effective_user
    chat_id = chat.id

    _user = get_user(chat_id)
    update_user_seen(chat_id, user_tg.username, user_tg.full_name)

    text = (
        "👋 Xin chào, mình là <b>Study Hero Bot</b>!\n\n"
        "Mình giúp bạn:\n"
        "• Nhắc giờ học, môn học, thời khóa biểu\n"
        "• Ghi lại lỗi chưa học, xếp hạng, huy hiệu\n"
        "• Ghi bài tập, nhắc bài tập\n"
        "• Quản lý key để bán bot cho người khác\n"
        "• Hỏi AI giải bài (cả chữ & ảnh)\n\n"
        "Dùng menu bên dưới hoặc gõ <code>/menu</code> để mở lại."
    )

    await update.message.reply_text(text, reply_markup=main_menu_keyboard())


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("📋 Menu chính:", reply_markup=main_menu_keyboard())


# ---------- CONFIG / TODAY ----------


@license_required
async def config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    settings = get_settings(chat_id)
    timetable = get_timetable_dict(settings)

    study_time = settings["study_time"] or "Chưa cài"
    subjects = settings["subjects"] or "Chưa cài"
    uniform_pe = "Có" if settings["uniform_pe"] else "Không"
    uniform_qp = "Có" if settings["uniform_qpan"] else "Không"

    lines = [
        "⚙️ <b>Cấu hình hiện tại</b>",
        "",
        f"⏰ Giờ học: <b>{study_time}</b>",
        f"📚 Môn ưu tiên: <b>{subjects}</b>",
        f"🏃‍♂️ Đồng phục Thể dục: <b>{uniform_pe}</b>",
        f"🪖 Đồng phục QPAN: <b>{uniform_qp}</b>",
        "",
        "📅 <b>Thời khóa biểu:</b>",
    ]

    if not timetable:
        lines.append("  Chưa cài TKB (dùng /setday).")
    else:
        for k, v in timetable.items():
            try:
                d = int(k)
            except Exception:
                continue
            lines.append(f" • {weekday_name(d)}: {v}")

    # License info
    if FREE_MODE:
        lines.append("")
        lines.append("🔓 Chế độ FREE_MODE: <b>Bật</b> (không cần key).")
    else:
        lic = get_valid_license(chat_id)
        if not lic:
            lines.append("")
            lines.append("🔒 Chưa liên kết key hoặc key hết hạn.")
        else:
            user = get_user(chat_id)
            lines.append("")
            lines.append(
                f"🔑 Key: <code>{user['license_key']}</code>\n"
                f"Hạn: <b>{user['license_until']}</b>"
            )

    await update.message.reply_text("\n".join(lines))


@license_required
async def today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    settings = get_settings(chat_id)
    timetable = get_timetable_dict(settings)

    now = datetime.now(ZoneInfo(TZ))
    today_idx = (now.weekday())  # 0=Monday
    tomorrow_idx = (today_idx + 1) % 7

    today_subjects = timetable.get(str(today_idx), "")
    tomorrow_subjects = timetable.get(str(tomorrow_idx), "")

    study_time = settings["study_time"] or "Chưa cài"

    msg = [
        "📅 <b>Nhắc học hôm nay</b>",
        "",
        f"⏰ Giờ học: <b>{study_time}</b>",
        f"📚 Hôm nay (<b>{weekday_name(today_idx)}</b>): {today_subjects or 'Chưa cài'}",
        f"📚 Ngày mai (<b>{weekday_name(tomorrow_idx)}</b>): {tomorrow_subjects or 'Chưa cài'}",
    ]

    # Uniform reminder for tomorrow
    if tomorrow_idx in (1, 3) and settings["uniform_pe"]:
        msg.append("🏃‍♂️ Ngày mai có <b>Thể dục</b>, nhớ đồng phục nhé!")
    if tomorrow_idx in (2, 4) and settings["uniform_qpan"]:
        msg.append("🪖 Ngày mai có <b>QPAN</b>, nhớ đồng phục nhé!")

    # Homework today
    today_hw = list_homework(chat_id, only_today=True)
    if today_hw:
        msg.append("")
        msg.append("📝 <b>Bài tập hôm nay:</b>")
        for hw in today_hw:
            line = f" • [{hw['id']}] {hw['title']}"
            if hw["subject"]:
                line += f" ({hw['subject']})"
            msg.append(line)

    await update.message.reply_text("\n".join(msg))


# ---------- STUDY CONFIG ----------


@license_required
async def set_studytime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = context.args

    if not args:
        await update.message.reply_text(
            "⏰ Dùng: <code>/setstudytime HH:MM</code>\nVí dụ: <code>/setstudytime 20:30</code>"
        )
        return

    time_str = args[0]
    try:
        h, m = time_str.split(":")
        h = int(h)
        m = int(m)
        assert 0 <= h < 24 and 0 <= m < 60
    except Exception:
        await update.message.reply_text("❌ Sai định dạng. Dùng: <code>HH:MM</code>")
        return

    save_settings(chat_id, study_time=time_str)

    # Schedule reminder if job_queue available
    if context.application.job_queue:
        job_name = f"study_{chat_id}"
        for job in context.application.job_queue.get_jobs_by_name(job_name):
            job.schedule_removal()

        reminder_time = time(hour=h, minute=m, tzinfo=ZoneInfo(TZ))
        context.application.job_queue.run_daily(
            study_reminder_job,
            reminder_time,
            name=job_name,
            data={"chat_id": chat_id},
        )

    await update.message.reply_text(f"✅ Đã cài giờ học: <b>{time_str}</b>")


@license_required
async def set_subjects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not context.args:
        await update.message.reply_text(
            "📚 Dùng: <code>/setsubjects Toán,Lý,Hóa</code>\n"
            "Ghi các môn bạn muốn ưu tiên, cách nhau bởi dấu phẩy."
        )
        return
    subjects = " ".join(context.args).strip()
    save_settings(chat_id, subjects=subjects)
    await update.message.reply_text(f"✅ Đã cài môn ưu tiên: <b>{subjects}</b>")


@license_required
async def set_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if len(context.args) < 2:
        await update.message.reply_text(
            "📅 Dùng: <code>/setday 2 Toán,Lý,Hóa</code>\n"
            "Trong đó 2 = Thứ 2, 3 = Thứ 3, ..., 7 = Chủ nhật."
        )
        return

    try:
        day_idx = int(context.args[0]) - 2  # 2->0, 3->1 ...
        if not 0 <= day_idx <= 6:
            raise ValueError
    except Exception:
        await update.message.reply_text(
            "❌ Ngày không hợp lệ. Dùng số từ 2 đến 8 (Thứ 2 -> Chủ nhật)."
        )
        return

    subjects = " ".join(context.args[1:]).strip()
    settings = get_settings(chat_id)
    timetable = get_timetable_dict(settings)
    timetable[str(day_idx)] = subjects
    save_settings(
        chat_id,
        study_time=None,
        subjects=None,
        timetable=timetable,
        uniform_pe=None,
        uniform_qpan=None,
    )
    await update.message.reply_text(
        f"✅ Đã cài TKB cho <b>{weekday_name(day_idx)}</b>: {subjects}"
    )


# ---------- ERROR / RANK ----------


@license_required
async def cmd_error(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    reason = " ".join(context.args).strip() or "Không ghi rõ lý do"
    add_punish_log(chat_id, reason)
    errors, ok_count = get_user_stats(chat_id)
    await update.message.reply_text(
        "⚠️ Đã ghi lại 1 lỗi cho hôm nay.\n"
        f"Lỗi tích lũy: <b>{errors}</b>, số lần báo xong: <b>{ok_count}</b>.\n"
        "Cố lên, mai làm tốt hơn nhé!"
    )


@license_required
async def cmd_ok(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    add_ok_log(chat_id)
    errors, ok_count = get_user_stats(chat_id)
    await update.message.reply_text(
        "✅ Ghi nhận bạn đã hoàn thành mục tiêu hôm nay!\n"
        f"Lỗi tích lũy: <b>{errors}</b>, số lần báo xong: <b>{ok_count}</b>."
    )


@license_required
async def cmd_errors(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    errors, ok_count = get_user_stats(chat_id)
    await update.message.reply_text(
        "📊 <b>Thống kê của bạn</b>\n"
        f"• Lỗi tích lũy: <b>{errors}</b>\n"
        f"• Số lần báo xong: <b>{ok_count}</b>\n"
        f"• Huy hiệu: {get_badge_for_user(chat_id)}"
    )


@license_required
async def cmd_rank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = get_rank_list(limit=10)
    if not rows:
        await update.message.reply_text("📊 Chưa có dữ liệu xếp hạng.")
        return
    lines = ["🏆 <b>Bảng xếp hạng lười học</b> (lỗi nhiều ở trên):", ""]
    for idx, row in enumerate(rows, start=1):
        name = row["full_name"] or row["username"] or row["chat_id"]
        lines.append(
            f"{idx}. <b>{name}</b> - lỗi: {row['total_errors']} | ok: {row['total_ok']}"
        )
    await update.message.reply_text("\n".join(lines))


@license_required
async def cmd_badge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"🎖 Huy hiệu hiện tại: {get_badge_for_user(chat_id)}")


# ---------- HOMEWORK COMMANDS ----------


@license_required
async def homework_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📝 <b>Cách dùng hệ thống bài tập</b>\n\n"
        "• Thêm bài tập: <code>/homework_add Môn | Tên bài | YYYY-MM-DD</code>\n"
        "  Ví dụ: <code>/homework_add Toán | 20 bài trang 35 | 2025-12-30</code>\n\n"
        "• Xem bài tập hôm nay: <code>/homework_today</code>\n"
        "• Xem tất cả bài chưa làm: <code>/homework_list</code>\n"
        "• Đánh dấu đã xong: <code>/homework_done ID</code> (ID lấy trong danh sách)."
    )
    await update.message.reply_text(text)


@license_required
async def homework_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = " ".join(context.args).strip()
    if not text:
        await update.message.reply_text(
            "📝 Dùng: <code>/homework_add Môn | Tên bài | YYYY-MM-DD</code>\n"
            "Ngày có thể để trống: <code>/homework_add Toán | 10 câu phần 1</code>."
        )
        return

    parts = [p.strip() for p in text.split("|")]
    subject = parts[0] if len(parts) >= 1 else ""
    title = parts[1] if len(parts) >= 2 else subject
    due_date = parts[2] if len(parts) >= 3 else ""

    add_homework(chat_id, title, subject, due_date)
    await update.message.reply_text(
        "✅ Đã thêm bài tập:\n"
        f"• Môn: <b>{subject}</b>\n"
        f"• Tên: <b>{title}</b>\n"
        f"• Hạn: <b>{due_date or 'Không ghi'}</b>"
    )


@license_required
async def homework_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    rows = list_homework(chat_id, only_today=True)
    if not rows:
        await update.message.reply_text("📝 Hôm nay không có bài tập (hoặc bạn chưa nhập).")
        return
    lines = ["📝 <b>Bài tập hôm nay:</b>"]
    for hw in rows:
        line = f"[{hw['id']}] {hw['title']}"
        if hw["subject"]:
            line += f" ({hw['subject']})"
        if hw["due_date"]:
            line += f" - hạn: {hw['due_date']}"
        lines.append("• " + line)
    await update.message.reply_text("\n".join(lines))


@license_required
async def homework_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    rows = list_homework(chat_id, only_today=False)
    if not rows:
        await update.message.reply_text("📝 Không có bài tập nào đang mở.")
        return
    lines = ["📝 <b>Tất cả bài tập chưa làm:</b>"]
    for hw in rows:
        line = f"[{hw['id']}] {hw['title']}"
        if hw["subject"]:
            line += f" ({hw['subject']})"
        if hw["due_date"]:
            line += f" - hạn: {hw['due_date']}"
        lines.append("• " + line)
    await update.message.reply_text("\n".join(lines))


@license_required
async def homework_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not context.args:
        await update.message.reply_text(
            "✅ Dùng: <code>/homework_done ID</code> (ID lấy trong /homework_list)."
        )
        return
    try:
        hw_id = int(context.args[0])
    except Exception:
        await update.message.reply_text("❌ ID không hợp lệ.")
        return

    if mark_homework_done(chat_id, hw_id):
        await update.message.reply_text(f"✅ Đã đánh dấu hoàn thành bài tập ID <b>{hw_id}</b>.")
    else:
        await update.message.reply_text("❌ Không tìm thấy bài tập hoặc đã hoàn thành trước đó.")


# ---------- LICENSE / KEY COMMANDS ----------


async def unlock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if FREE_MODE:
        await update.message.reply_text(
            "🔓 Bot đang ở chế độ FREE_MODE. Không cần key để dùng các chức năng."
        )
        return

    if not context.args:
        await update.message.reply_text(
            "🔑 Dùng: <code>/unlock KEY_CỦA_BẠN</code>\n"
            "Ví dụ: <code>/unlock ABCD-XYZ-123</code>"
        )
        return

    key_str = context.args[0].strip().upper()
    msg = link_key_to_user(chat_id, key_str)
    await update.message.reply_text(msg)


async def mykey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if FREE_MODE:
        await update.message.reply_text("🔓 FREE_MODE: Không dùng key.")
        return

    user = get_user(chat_id)
    if not user["license_key"]:
        await update.message.reply_text("❌ Bạn chưa có key gắn với tài khoản này.")
        return

    await update.message.reply_text(
        f"🔑 Key của bạn: <code>{user['license_key']}</code>\n"
        f"Hạn dùng: <b>{user['license_until']}</b>"
    )


async def adm_genkey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return

    days = 30
    if context.args:
        try:
            days = int(context.args[0])
        except Exception:
            pass

    key_str = generate_key(25)
    expires_at = datetime.utcnow() + timedelta(days=days)

    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO license_keys (key, max_devices, expires_at, is_banned, created_by, created_at)
        VALUES (?, ?, ?, 0, ?, ?)
        """,
        (
            key_str,
            1,
            expires_at.isoformat(timespec="seconds"),
            chat_id,
            now_str(),
        ),
    )
    conn.commit()
    conn.close()

    await update.message.reply_text(
        "✅ Đã tạo key mới:\n"
        f"Key: <code>{key_str}</code>\n"
        f"Hạn dùng: <b>{expires_at.date()}</b>"
    )


async def adm_listkeys(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return

    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT key, owner_chat_id, expires_at, is_banned
        FROM license_keys
        ORDER BY created_at DESC
        LIMIT 30
        """
    )
    rows = cur.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("🗝 Chưa có key nào.")
        return

    lines = ["🗝 <b>Danh sách key (tối đa 30 gần nhất):</b>"]
    for row in rows:
        owner = row["owner_chat_id"] or "Chưa gán"
        ban_txt = " (BANNED)" if row["is_banned"] else ""
        lines.append(
            f"• <code>{row['key']}</code> - user: {owner} - "
            f"hạn: {row['expires_at']}{ban_txt}"
        )
    await update.message.reply_text("\n".join(lines))


async def adm_renew(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "⏳ Dùng: <code>/adm_renew KEY SỐ_NGÀY_TĂNG</code>\n"
            "Ví dụ: <code>/adm_renew ABCD 30</code>"
        )
        return

    key_str = context.args[0].strip().upper()
    try:
        days = int(context.args[1])
    except Exception:
        await update.message.reply_text("❌ Số ngày không hợp lệ.")
        return

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM license_keys WHERE key = ?", (key_str,))
    row = cur.fetchone()
    if not row:
        conn.close()
        await update.message.reply_text("❌ Không tìm thấy key.")
        return

    if row["expires_at"]:
        base_time = datetime.fromisoformat(row["expires_at"])
    else:
        base_time = datetime.utcnow()
    new_expires = base_time + timedelta(days=days)
    cur.execute(
        "UPDATE license_keys SET expires_at = ? WHERE key = ?",
        (new_expires.isoformat(timespec="seconds"), key_str),
    )
    cur.execute(
        "UPDATE users SET license_until = ? WHERE license_key = ?",
        (new_expires.isoformat(timespec="seconds"), key_str),
    )
    conn.commit()
    conn.close()

    await update.message.reply_text(
        f"✅ Đã gia hạn key <code>{key_str}</code> tới <b>{new_expires.date()}</b>."
    )


async def adm_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return

    if not context.args:
        await update.message.reply_text(
            "🚫 Dùng: <code>/adm_ban KEY</code> để khóa key."
        )
        return

    key_str = context.args[0].strip().upper()

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM license_keys WHERE key = ?", (key_str,))
    row = cur.fetchone()
    if not row:
        conn.close()
        await update.message.reply_text("❌ Không tìm thấy key.")
        return

    cur.execute("UPDATE license_keys SET is_banned = 1 WHERE key = ?", (key_str,))
    cur.execute(
        """
        UPDATE users
        SET license_key = NULL, license_until = NULL
        WHERE license_key = ?
        """,
        (key_str,),
    )
    conn.commit()
    conn.close()

    await update.message.reply_text(
        f"🚫 Đã khóa key <code>{key_str}</code> và hủy liên kết với user."
    )


async def adm_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return

    msg = " ".join(context.args).strip()
    if not msg:
        await update.message.reply_text(
            "📢 Dùng: <code>/adm_broadcast Nội dung thông báo</code>"
        )
        return

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT chat_id FROM users")
    rows = cur.fetchall()
    conn.close()

    sent = 0
    for row in rows:
        try:
            await context.bot.send_message(
                chat_id=row["chat_id"], text="📢 <b>Thông báo từ admin:</b>\n" + msg
            )
            sent += 1
        except Exception:
            continue

    await update.message.reply_text(f"✅ Đã gửi thông báo cho {sent} user.")


# ---------- AI COMMAND ----------


@license_required
async def askai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    chat_id = message.chat.id

    # Nếu có ảnh kèm caption /askai
    if message.photo:
        # lấy ảnh lớn nhất
        photo = message.photo[-1]
        file = await message.bot.get_file(photo.file_id)
        img_bytes = await file.download_as_bytearray()
        await message.reply_text("🧠 Đang đọc đề trong ảnh & giải bằng AI, đợi chút...")
        answer = await ai_image_solve(bytes(img_bytes))
        await message.reply_text(answer)
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "UPDATE users SET solved_count = solved_count + 1 WHERE chat_id = ?",
            (chat_id,),
        )
        conn.commit()
        conn.close()
        return

    # Nếu chỉ có text
    text = " ".join(context.args).strip()
    if not text:
        await message.reply_text(
            "🤖 Dùng: <code>/askai Câu hỏi</code>\n"
            "Hoặc gửi ảnh + caption <code>/askai</code> để AI đọc đề & giải."
        )
        return

    await message.reply_text("🧠 Đang hỏi AI giải bài, đợi chút...")
    answer = await ai_text_solve(text)
    await message.reply_text(answer)

    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET solved_count = solved_count + 1 WHERE chat_id = ?",
        (chat_id,),
    )
    conn.commit()
    conn.close()


# ---------- TEXT MENU HANDLER ----------


@license_required
async def handle_menu_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()

    if text == BTN_STUDY:
        await update.message.reply_text(
            "📚 <b>Menu học tập</b>\n"
            "• /today - Nhắc hôm nay\n"
            "• /setstudytime - Cài giờ học\n"
            "• /setsubjects - Cài môn ưu tiên\n"
            "• /setday - Cài thời khóa biểu"
        )
    elif text == BTN_HOMEWORK:
        await homework_config(update, context)
    elif text == BTN_STATS:
        await cmd_errors(update, context)
    elif text == BTN_CONFIG:
        await config(update, context)
    elif text == BTN_KEY:
        await update.message.reply_text(
            "🔑 <b>Key & bản quyền</b>\n"
            "• /unlock KEY - Gắn key vào tài khoản\n"
            "• /mykey - Xem key đang dùng\n\n"
            "👑 Admin:\n"
            "• /adm_genkey [ngày]\n"
            "• /adm_listkeys\n"
            "• /adm_renew KEY ngày\n"
            "• /adm_ban KEY\n"
            "• /adm_broadcast Thông báo"
        )
    elif text == BTN_AI:
        await update.message.reply_text(
            "🤖 <b>AI giải bài</b>\n"
            "• /askai Câu hỏi (dạng text)\n"
            "• Gửi ảnh + caption <code>/askai</code> để AI đọc đề & giải."
        )
    else:
        # nếu text khác thì bỏ qua
        return


# ============================================================
# JOBS
# ============================================================


async def study_reminder_job(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    chat_id = job.data["chat_id"]
    try:
        await context.bot.send_message(
            chat_id,
            "⏰ Đến giờ học rồi đó! Vào /today để xem nhắc nhở chi tiết nhé.",
        )
    except Exception:
        pass


# ============================================================
# STARTUP
# ============================================================


async def on_startup(app):
    # Set bot commands
    commands = [
        BotCommand("start", "Bắt đầu & hiện menu"),
        BotCommand("menu", "Hiện menu"),
        BotCommand("config", "Cấu hình hiện tại"),
        BotCommand("today", "Nhắc hôm nay"),
        BotCommand("setstudytime", "Cài giờ học"),
        BotCommand("setsubjects", "Cài môn ưu tiên"),
        BotCommand("setday", "Cài thời khóa biểu"),
        BotCommand("error", "Báo lỗi hôm nay"),
        BotCommand("ok", "Báo đã làm xong"),
        BotCommand("errors", "Xem lỗi tích lũy"),
        BotCommand("rank", "Bảng xếp hạng"),
        BotCommand("badge", "Xem huy hiệu"),
        BotCommand("homework_config", "Hướng dẫn bài tập"),
        BotCommand("homework_add", "Thêm bài tập"),
        BotCommand("homework_today", "Bài tập hôm nay"),
        BotCommand("homework_list", "Danh sách bài tập"),
        BotCommand("homework_done", "Đánh dấu xong bài"),
        BotCommand("unlock", "Gắn key"),
        BotCommand("mykey", "Key của tôi"),
        BotCommand("askai", "Hỏi AI giải bài"),
    ]
    try:
        await app.bot.set_my_commands(commands)
    except Exception as e:
        logger.warning("Không set được bot commands: %s", e)


# ============================================================
# MAIN
# ============================================================


def main():
    init_db()

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .defaults(defaults)
        .build()
    )

    # Commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))

    app.add_handler(CommandHandler("config", config))
    app.add_handler(CommandHandler("today", today))

    app.add_handler(CommandHandler("setstudytime", set_studytime))
    app.add_handler(CommandHandler("setsubjects", set_subjects))
    app.add_handler(CommandHandler("setday", set_day))

    app.add_handler(CommandHandler("error", cmd_error))
    app.add_handler(CommandHandler("ok", cmd_ok))
    app.add_handler(CommandHandler("errors", cmd_errors))
    app.add_handler(CommandHandler("rank", cmd_rank))
    app.add_handler(CommandHandler("badge", cmd_badge))

    app.add_handler(CommandHandler("homework_config", homework_config))
    app.add_handler(CommandHandler("homework_add", homework_add))
    app.add_handler(CommandHandler("homework_today", homework_today))
    app.add_handler(CommandHandler("homework_list", homework_list))
    app.add_handler(CommandHandler("homework_done", homework_done))

    app.add_handler(CommandHandler("unlock", unlock))
    app.add_handler(CommandHandler("mykey", mykey))

    app.add_handler(CommandHandler("adm_genkey", adm_genkey))
    app.add_handler(CommandHandler("adm_listkeys", adm_listkeys))
    app.add_handler(CommandHandler("adm_renew", adm_renew))
    app.add_handler(CommandHandler("adm_ban", adm_ban))
    app.add_handler(CommandHandler("adm_broadcast", adm_broadcast))

    app.add_handler(CommandHandler("askai", askai))

    # Menu buttons
    app.add_handler(
        MessageHandler(
            filters.TEXT
            & ~filters.COMMAND
            & filters.Regex(
                f"^{BTN_STUDY}|{BTN_HOMEWORK}|{BTN_STATS}|{BTN_CONFIG}|{BTN_KEY}|{BTN_AI}$"
            ),
            handle_menu_buttons,
        )
    )

    # Gán startup callback
    app.post_init = on_startup

    logger.info("Bot đang chạy...")
    app.run_polling()


if __name__ == "__main__":
    main()
