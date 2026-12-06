import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatMemberStatus
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage

# -------------------- Configuration --------------------
BOT1_TOKEN = os.getenv("BOT1_TOKEN", "").strip()
BOT2_TOKEN = os.getenv("BOT2_TOKEN", "").strip()

ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "5877105332,559766614").split(",")
    if x.strip()
}

def normalize_channel_id(value: str) -> int:
    """Telegram channel IDs are negative in Bot API. Accept a pasted positive ID too."""
    n = int(value.strip())
    return -n if n > 0 else n

PUBLIC_CHANNEL_ID = normalize_channel_id(os.getenv("PUBLIC_CHANNEL_ID", "1005786239452"))
ARCHIVE_CHANNEL_ID = normalize_channel_id(os.getenv("ARCHIVE_CHANNEL_ID", "1005631759447"))
KOJANET_CHANNEL_ID = normalize_channel_id(os.getenv("KOJANET_CHANNEL_ID", "1005981619334"))

PUBLIC_CHANNEL_URL = os.getenv("PUBLIC_CHANNEL_URL", "https://t.me/madarpesari_footfetish2026")
KOJANET_CHANNEL_URL = os.getenv("KOJANET_CHANNEL_URL", "https://t.me/kafinet_kojanet")
BOT2_USERNAME = os.getenv("BOT2_USERNAME", "salifilm2_bot").lstrip("@")
DB_PATH = os.getenv("DB_PATH", "salifilm.sqlite3")

if not BOT1_TOKEN or not BOT2_TOKEN:
    raise RuntimeError("Set BOT1_TOKEN and BOT2_TOKEN in the hosting environment.")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("salifilm")

# -------------------- Database --------------------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row

def init_db():
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        first_seen TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS movies (
        movie_id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        poster_file_id TEXT NOT NULL,
        archive_message_id INTEGER NOT NULL,
        public_message_id INTEGER,
        created_by INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS downloads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        movie_id INTEGER NOT NULL,
        requested_at TEXT NOT NULL,
        sent INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        movie_id INTEGER NOT NULL,
        reason TEXT NOT NULL,
        reported_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'new'
    );
    """)
    db.commit()

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def upsert_user(user):
    db.execute(
        """INSERT INTO users(user_id, username, first_name, first_seen)
           VALUES(?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
           first_name=excluded.first_name""",
        (user.id, user.username, user.first_name, now_iso()),
    )
    db.commit()

def get_movie(movie_id: int):
    return db.execute("SELECT * FROM movies WHERE movie_id=? AND active=1", (movie_id,)).fetchone()

def add_download(user_id: int, movie_id: int, sent: bool):
    db.execute(
        "INSERT INTO downloads(user_id,movie_id,requested_at,sent) VALUES(?,?,?,?)",
        (user_id, movie_id, now_iso(), int(sent)),
    )
    db.commit()

def add_report(user_id: int, movie_id: int, reason: str):
    cur = db.execute(
        "INSERT INTO reports(user_id,movie_id,reason,reported_at) VALUES(?,?,?,?)",
        (user_id, movie_id, reason, now_iso()),
    )
    db.commit()
    return cur.lastrowid

# -------------------- Helpers --------------------
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def movie_link(movie_id: int) -> str:
    return f"https://t.me/{BOT2_USERNAME}?start={movie_id}"

def join_keyboard(movie_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="عضویت در کانال فیلم‌ها", url=PUBLIC_CHANNEL_URL)],
        [InlineKeyboardButton(text="عضویت در کانال کجانت", url=KOJANET_CHANNEL_URL)],
        [InlineKeyboardButton(text="عضو شدم؛ بررسی عضویت", callback_data=f"check:{movie_id}")],
    ])

def report_keyboard(movie_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="گزارش خرابی لینک", callback_data=f"report:{movie_id}")]
    ])

async def member_of(bot: Bot, user_id: int, chat_id: int) -> Optional[bool]:
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER) or (
            member.status == ChatMemberStatus.RESTRICTED and getattr(member, "is_member", False)
        )
    except Exception:
        log.exception("Membership check failed for user=%s chat=%s", user_id, chat_id)
        return None

async def notify_admins(bot: Bot, text: str):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.exception("Could not notify admin %s", admin_id)

# -------------------- Bot 1: Admin / publishing --------------------
class AddMovie(StatesGroup):
    waiting_video = State()
    waiting_poster = State()

dp1 = Dispatcher(storage=MemoryStorage())
dp2 = Dispatcher(storage=MemoryStorage())

@dp1.message(CommandStart())
async def admin_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "پنل مدیریت سالی‌فیلم\n\n"
        "/addmovie - ثبت فیلم جدید\n"
        "/stats - آمار کلی\n"
        "/recentreports - گزارش‌های اخیر خرابی"
    )

@dp1.message(Command("addmovie"))
async def add_movie_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AddMovie.waiting_video)
    await message.answer("ویدیوی فیلم را ارسال کن. فقط فایل ویدیویی یا فایل MP4 پذیرفته می‌شود.")

@dp1.message(AddMovie.waiting_video, F.video | F.document)
async def receive_movie_video(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    if message.document and not (
        message.document.mime_type or ""
    ).startswith("video/"):
        await message.answer("این فایل ویدیویی نیست. لطفاً ویدیو یا فایل ویدیویی ارسال کن.")
        return
    try:
        # Store a single copy in the private archive channel.
        copied = await bot.copy_message(
            chat_id=ARCHIVE_CHANNEL_ID,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
        )
    except Exception as e:
        log.exception("Archive copy failed")
        await message.answer(
            "ارسال فیلم به کانال آرشیو ناموفق بود. دسترسی ادمین ربات اول به آرشیو و شناسه کانال را بررسی کن.\n"
            f"جزئیات: {str(e)[:250]}"
        )
        return
    await state.update_data(archive_message_id=copied.message_id)
    await state.set_state(AddMovie.waiting_poster)
    await message.answer(
        "فیلم در آرشیو ذخیره شد.\n\n"
        "حالا پوستر را به‌صورت عکس بفرست و عنوان و توضیحات را در کپشن همان عکس بنویس:\n\n"
        "خط اول: عنوان فیلم\n"
        "از خط بعد: توضیحات فیلم"
    )

@dp1.message(AddMovie.waiting_video)
async def wrong_video(message: Message):
    if is_admin(message.from_user.id):
        await message.answer("لطفاً خود ویدیو یا فایل ویدیویی را ارسال کن.")

@dp1.message(AddMovie.waiting_poster, F.photo)
async def receive_poster(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    caption = (message.caption or "").strip()
    if "\n" not in caption:
        await message.answer("کپشن کامل نیست. خط اول عنوان و از خط بعد توضیحات را بنویس.")
        return
    title, description = caption.split("\n", 1)
    title, description = title.strip(), description.strip()
    if not title or not description:
        await message.answer("عنوان و توضیحات هر دو باید وارد شوند.")
        return

    data = await state.get_data()
    archive_message_id = data.get("archive_message_id")
    if not archive_message_id:
        await message.answer("شناسه پیام آرشیو پیدا نشد. دوباره /addmovie را اجرا کن.")
        await state.clear()
        return

    cur = db.execute(
        """INSERT INTO movies(title,description,poster_file_id,archive_message_id,
           created_by,created_at) VALUES(?,?,?,?,?,?)""",
        (title, description, message.photo[-1].file_id, archive_message_id,
         message.from_user.id, now_iso()),
    )
    movie_id = cur.lastrowid
    db.commit()

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="دانلود فیلم", url=movie_link(movie_id))]
    ])
    try:
        posted = await bot.send_photo(
            chat_id=PUBLIC_CHANNEL_ID,
            photo=message.photo[-1].file_id,
            caption=f"<b>{title}</b>\n\n{description}",
            reply_markup=keyboard,
        )
        db.execute("UPDATE movies SET public_message_id=? WHERE movie_id=?",
                   (posted.message_id, movie_id))
        db.commit()
        await message.answer(f"فیلم با موفقیت ثبت و منتشر شد.\nشناسه فیلم: <code>{movie_id}</code>")
    except Exception as e:
        log.exception("Public post failed")
        await message.answer(
            f"فیلم در آرشیو ثبت شد اما انتشار در کانال عمومی ناموفق بود.\n"
            f"شناسه فیلم: {movie_id}\nخطا: {str(e)[:250]}"
        )
        await notify_admins(bot, f"⚠️ انتشار فیلم ناموفق بود\nشناسه: {movie_id}\nعنوان: {title}\nخطا: {str(e)[:250]}")
    await state.clear()

@dp1.message(AddMovie.waiting_poster)
async def wrong_poster(message: Message):
    if is_admin(message.from_user.id):
        await message.answer("لطفاً پوستر را به‌صورت عکس همراه با کپشنِ عنوان و توضیحات بفرست.")

@dp1.message(Command("stats"))
async def stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    total_users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    total_movies = db.execute("SELECT COUNT(*) FROM movies WHERE active=1").fetchone()[0]
    total_requests = db.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
    sent_count = db.execute("SELECT COUNT(*) FROM downloads WHERE sent=1").fetchone()[0]
    today = datetime.now(timezone.utc).date().isoformat()
    users_today = db.execute("SELECT COUNT(*) FROM users WHERE substr(first_seen,1,10)=?", (today,)).fetchone()[0]
    downloads_today = db.execute("SELECT COUNT(*) FROM downloads WHERE substr(requested_at,1,10)=?", (today,)).fetchone()[0]
    top = db.execute("""SELECT m.title,COUNT(d.id) c FROM downloads d JOIN movies m
                        ON m.movie_id=d.movie_id GROUP BY m.movie_id ORDER BY c DESC LIMIT 1""").fetchone()
    top_text = f"{top['title']} ({top['c']} درخواست)" if top else "هنوز موردی ثبت نشده"
    await message.answer(
        "📊 <b>آمار سالی‌فیلم</b>\n\n"
        f"کاربران کل: {total_users}\nکاربران جدید امروز (UTC): {users_today}\n"
        f"فیلم‌های فعال: {total_movies}\nکل درخواست دانلود: {total_requests}\n"
        f"ارسال موفق: {sent_count}\nدرخواست‌های امروز (UTC): {downloads_today}\n"
        f"پرمخاطب‌ترین فیلم: {top_text}"
    )

@dp1.message(Command("recentreports"))
async def recent_reports(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = db.execute(
        """SELECT r.*,m.title FROM reports r JOIN movies m ON m.movie_id=r.movie_id
           ORDER BY r.id DESC LIMIT 10"""
    ).fetchall()
    if not rows:
        await message.answer("هنوز گزارشی ثبت نشده است.")
        return
    lines = ["🛠 <b>۱۰ گزارش اخیر</b>"]
    for r in rows:
        lines.append(
            f"\n#{r['id']} | فیلم: {r['title']} (ID {r['movie_id']})\n"
            f"کاربر: <code>{r['user_id']}</code>\n"
            f"علت: {r['reason']}\nوضعیت: {r['status']}"
        )
    await message.answer("\n".join(lines))

# -------------------- Bot 2: User downloads --------------------
@dp2.message(CommandStart())
async def download_start(message: Message, command, bot: Bot):
    upsert_user(message.from_user)
    payload = (command.args or "").strip()
    if not payload.isdigit():
        await message.answer("سلام! برای دانلود، از دکمه دانلود زیر پست هر فیلم استفاده کن.")
        return
    await attempt_download(message, int(payload), bot)

async def attempt_download(message: Message, movie_id: int, bot: Bot):
    movie = get_movie(movie_id)
    if not movie:
        await message.answer("این فیلم پیدا نشد یا در حال حاضر در دسترس نیست.")
        return

    public_member = await member_of(bot, message.from_user.id, PUBLIC_CHANNEL_ID)
    koj_member = await member_of(bot, message.from_user.id, KOJANET_CHANNEL_ID)

    if public_member is None or koj_member is None:
        await message.answer(
            "در بررسی عضویت مشکلی پیش آمد. لطفاً کمی بعد دوباره امتحان کن. "
            "اگر مشکل ادامه داشت، گزارش خرابی لینک را ثبت کن.",
            reply_markup=report_keyboard(movie_id),
        )
        add_download(message.from_user.id, movie_id, False)
        return

    if not public_member or not koj_member:
        missing = []
        if not public_member:
            missing.append("کانال عمومی فیلم‌ها")
        if not koj_member:
            missing.append("کانال کجانت")
        await message.answer(
            "برای دریافت فیلم، ابتدا عضو " + " و ".join(missing) + " شو و بعد دکمه بررسی عضویت را بزن.",
            reply_markup=join_keyboard(movie_id),
        )
        return

    try:
        copied = await bot.copy_message(
            chat_id=message.chat.id,
            from_chat_id=ARCHIVE_CHANNEL_ID,
            message_id=movie["archive_message_id"],
        )
        add_download(message.from_user.id, movie_id, True)
        await message.answer("فیلم ارسال شد. برای نگه‌داشتنش می‌توانی آن را به پیام‌های ذخیره‌شده منتقل کنی.")
        # Telegram bots cannot force-save to a user's Saved Messages.
        await asyncio.sleep(10)
        try:
            await bot.delete_message(chat_id=message.chat.id, message_id=copied.message_id)
        except Exception:
            log.exception("Could not delete sent media message")
    except Exception as e:
        log.exception("Delivery failed")
        add_download(message.from_user.id, movie_id, False)
        await message.answer(
            "ارسال فیلم ناموفق بود. اگر مشکل ادامه دارد، از گزینه زیر خرابی لینک را گزارش کن.",
            reply_markup=report_keyboard(movie_id),
        )

@dp2.callback_query(F.data.startswith("check:"))
async def recheck_membership(callback: CallbackQuery, bot: Bot):
    movie_id = int(callback.data.split(":", 1)[1])
    await callback.answer("در حال بررسی عضویت...")
    movie = get_movie(movie_id)
    if not movie:
        await callback.message.answer("این فیلم دیگر در دسترس نیست.")
        return
    public_member = await member_of(bot, callback.from_user.id, PUBLIC_CHANNEL_ID)
    koj_member = await member_of(bot, callback.from_user.id, KOJANET_CHANNEL_ID)
    if public_member is None or koj_member is None:
        await callback.message.answer(
            "بررسی عضویت با خطا روبه‌رو شد. لطفاً بعداً دوباره امتحان کن.",
            reply_markup=report_keyboard(movie_id),
        )
        return
    if not public_member or not koj_member:
        missing = []
        if not public_member:
            missing.append("کانال عمومی فیلم‌ها")
        if not koj_member:
            missing.append("کانال کجانت")
        await callback.message.answer(
            "هنوز عضویت شما در " + " و ".join(missing) + " تأیید نشده است.",
            reply_markup=join_keyboard(movie_id),
        )
        return
    await attempt_download(callback.message, movie_id, bot)

@dp2.callback_query(F.data.startswith("report:"))
async def report_problem(callback: CallbackQuery, bot: Bot):
    movie_id = int(callback.data.split(":", 1)[1])
    movie = get_movie(movie_id)
    if not movie:
        await callback.answer("فیلم پیدا نشد.", show_alert=True)
        return
    # Prevent repeated reports for the same user/movie within 24 hours.
    recent = db.execute(
        """SELECT id FROM reports WHERE user_id=? AND movie_id=?
           AND reported_at >= ? LIMIT 1""",
        (callback.from_user.id, movie_id,
         datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()),
    ).fetchone()
    if recent:
        await callback.answer("گزارش این فیلم را قبلاً ثبت کرده‌ای.", show_alert=True)
        return
    report_id = add_report(callback.from_user.id, movie_id, "خرابی یا عدم دریافت فایل")
    await callback.answer("گزارش ثبت شد؛ ممنون از اطلاع‌رسانی.")
    await callback.message.answer("گزارش خرابی این فیلم برای مدیران ارسال شد. ممنون که اطلاع دادی.")
    username = f"@{callback.from_user.username}" if callback.from_user.username else "ندارد"
    await notify_admins(
        bot,
        "🚨 <b>گزارش خرابی لینک</b>\n"
        f"شماره گزارش: {report_id}\n"
        f"فیلم: {movie['title']}\nشناسه فیلم: {movie_id}\n"
        f"شناسه کاربر: <code>{callback.from_user.id}</code>\n"
        f"نام کاربری: {username}\n"
        f"نام نمایشی: {callback.from_user.full_name}\n"
        f"زمان: {now_iso()}"
    )

# -------------------- Startup --------------------
async def main():
    init_db()
    bot1 = Bot(BOT1_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot2 = Bot(BOT2_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    # Validate tokens and log bot identities without exposing tokens.
    me1, me2 = await asyncio.gather(bot1.get_me(), bot2.get_me())
    log.info("Admin bot online: @%s", me1.username)
    log.info("Download bot online: @%s", me2.username)

    await asyncio.gather(
        dp1.start_polling(bot1, allowed_updates=dp1.resolve_used_update_types()),
        dp2.start_polling(bot2, allowed_updates=dp2.resolve_used_update_types()),
    )

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Bot application stopped.")
