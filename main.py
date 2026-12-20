import asyncio
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from shazamio import Shazam
from yt_dlp import YoutubeDL

# ====== SOZLAMALAR: o'zingiznikiga almashtiring ======
BOT_TOKEN = "9254318032:AAFliB3LMa8qlxZcns-XWjiIqDIgL04y-kk"
CHANNEL_ID = "@moonlight_131"
ADMIN_ID = 8785529485  # birinchi odam (siz)
SECOND_USER_ID = 8534040659  # ikkinchi odam
# ffmpeg topilmasa, uning "bin" papkasi yo'lini shu yerga yozing, masalan:
# FFMPEG_PATH = r"C:\Users\User\AppData\Local\Microsoft\WinGet\Packages\...\bin"
FFMPEG_PATH = ""
# =====================================================

# Botdan foydalana oladigan va kanalga yubora oladigan odamlar
ALLOWED_IDS = {ADMIN_ID, SECOND_USER_ID}

WAIT = "⏳"  # kutish paytida chiqadigan belgi

if FFMPEG_PATH:
    os.environ["PATH"] = FFMPEG_PATH + os.pathsep + os.environ["PATH"]

MAX_SIZE = 50 * 1024 * 1024  # Telegram bot chegarasi: 50 MB
MAX_LIST = 10  # ro'yxatda nechta musiqa chiqadi
MAX_MINUTES = 20  # bundan uzun yozuvlar ro'yxatga kirmaydi
MAX_PARALLEL = 3  # bir vaqtda nechta yuklash ishlaydi (qolganlari navbatda)
DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)
COOKIES_FILE = Path("cookies.txt")  # ixtiyoriy: Instagram "kirish kerak" desa

URL_RE = re.compile(r"https?://\S+")
YT_HOSTS = ("youtube.com", "youtu.be", "soundcloud.com")

lists: dict[str, dict] = {}  # ro'yxat id -> {"results": [...], "text": "..."}
busy: set[str] = set()  # hozir yuklanayotgan ro'yxatlar
ready: dict[str, str] = {}  # token -> Telegram file_id (kanalga yuborish uchun)
link_cache: dict[str, str] = {}  # havola -> aniqlangan musiqa nomi

dp = Dispatcher()
shazam = Shazam()
download_sem = asyncio.Semaphore(MAX_PARALLEL)


class AllowedOnly(BaseMiddleware):
    """Ro'yxatda yo'q odamlarni to'xtatadi."""

    async def __call__(self, handler, event, data):
        user = event.from_user
        if user is None or user.id not in ALLOWED_IDS:
            try:
                if isinstance(event, Message):
                    await event.answer("⛔ Bu bot yopiq. Undan faqat ruxsat berilganlar foydalana oladi.")
                elif isinstance(event, CallbackQuery):
                    await event.answer("⛔ Ruxsat yo'q", show_alert=True)
            except Exception:
                pass
            return
        return await handler(event, data)


dp.message.outer_middleware(AllowedOnly())
dp.callback_query.outer_middleware(AllowedOnly())


# ---------- yordamchi funksiyalar ----------

def took(name: str, t0: float):
    """Terminalga qadam necha soniya ketganini yozadi."""
    logging.info("VAQT %s: %.1f s", name, time.perf_counter() - t0)


def short(e: Exception) -> str:
    return (str(e).strip() or type(e).__name__)[:200]


def safe_filename(title: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "", title).strip() or "musiqa"


def fmt_duration(sec) -> str:
    if not sec:
        return ""
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


async def safe_edit(message: Message, text: str, **kwargs):
    try:
        await message.edit_text(text, **kwargs)
    except Exception as e:
        logging.warning("Xabarni tahrirlab bo'lmadi: %s", short(e))


async def safe_caption(message: Message, caption: str):
    try:
        await message.edit_caption(caption=caption, reply_markup=None)
    except Exception as e:
        logging.warning("Izohni tahrirlab bo'lmadi: %s", short(e))


async def safe_answer(call: CallbackQuery, text: str | None = None, alert: bool = False):
    try:
        await call.answer(text, show_alert=alert)
    except Exception:
        pass


async def run_blocking(func, *args, tries: int = 2, timeout: int = 120):
    """Og'ir funksiyani alohida oqimda, vaqt chegarasi va qayta urinish bilan ishlatadi."""
    last: Exception | None = None
    for attempt in range(tries):
        try:
            return await asyncio.wait_for(asyncio.to_thread(func, *args), timeout=timeout)
        except Exception as e:
            last = e
            logging.warning("%s: %d-urinish xato: %s", func.__name__, attempt + 1, short(e))
            if attempt + 1 < tries:
                await asyncio.sleep(1)
    raise last


# ---------- yt-dlp qismi ----------

def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_color": True,
        "retries": 3,
        "extractor_retries": 3,
        "socket_timeout": 20,
    }
    if FFMPEG_PATH:
        opts["ffmpeg_location"] = FFMPEG_PATH
    if COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)
    return opts


def name_from_info(info: dict) -> str | None:
    track = info.get("track")
    artist = info.get("artist")
    if track:
        return f"{artist} {track}" if artist else track
    return None


def info_title(url: str) -> str | None:
    """YouTube/SoundCloud havolasidan nom oladi (yuklamaydi)."""
    opts = base_opts() | {"skip_download": True, "noplaylist": True}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return name_from_info(info) or info.get("title")


def fetch_link_audio(url: str, token: str):
    """Instagram va boshqa havolalardan ma'lumot va ovozni bitta so'rovda oladi."""
    opts = base_opts() | {
        "format": "bestaudio/best",
        "outtmpl": str(DOWNLOAD_DIR / f"{token}.%(ext)s"),
        "noplaylist": True,
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = list(DOWNLOAD_DIR.glob(f"{token}.*"))
    return info, (files[0] if files else None)


def search_music(query: str) -> list[dict]:
    """YouTube'dan musiqalarni qidiradi."""
    opts = base_opts() | {"skip_download": True, "extract_flat": True}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{MAX_LIST + 5}:{query}", download=False)
    results = []
    for e in info.get("entries") or []:
        if not e:
            continue
        duration = e.get("duration")
        if duration and duration > MAX_MINUTES * 60:
            continue
        link = e.get("url") or e.get("webpage_url")
        if (not link or not link.startswith("http")) and e.get("id"):
            link = f"https://www.youtube.com/watch?v={e['id']}"
        if not link:
            continue
        results.append({"url": link, "title": e.get("title") or "Musiqa", "duration": duration})
        if len(results) == MAX_LIST:
            break
    return results


def download_audio(url: str, token: str) -> Path:
    opts = base_opts() | {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(DOWNLOAD_DIR / f"{token}.%(ext)s"),
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
        "noplaylist": True,
        "http_chunk_size": 10 * 1024 * 1024,
        "concurrent_fragment_downloads": 4,
    }
    with YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    files = sorted(DOWNLOAD_DIR.glob(f"{token}.*"))
    for f in files:
        if f.suffix == ".m4a":
            return f
    if files:
        return files[0]
    raise FileNotFoundError("Yuklangan fayl topilmadi")


# ---------- Shazam qismi ----------

def to_wav(path: Path) -> Path:
    """Shazam o'qiy olishi uchun ovozni oddiy WAV formatga o'giradi (30 soniya)."""
    out = path.with_suffix(".wav")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(path), "-t", "30", "-ac", "1", "-ar", "44100", str(out)],
            check=True,
            capture_output=True,
            timeout=60,
        )
    except FileNotFoundError:
        raise RuntimeError("ffmpeg topilmadi (FFMPEG_PATH ni tekshiring)")
    except subprocess.CalledProcessError as e:
        raise RuntimeError("ffmpeg: " + e.stderr.decode(errors="ignore")[-150:])
    return out


async def recognize_audio(path: Path) -> str | None:
    """Ovoz faylidan qo'shiqni Shazam orqali aniqlaydi (2 marta urinadi)."""
    wav = await asyncio.to_thread(to_wav, path)
    try:
        recognize = getattr(shazam, "recognize", None) or shazam.recognize_song
        out = None
        last: Exception | None = None
        for attempt in range(2):
            try:
                out = await asyncio.wait_for(recognize(str(wav)), timeout=40)
                break
            except Exception as e:
                last = e
                logging.warning("Shazam %d-urinish xato: %s", attempt + 1, short(e))
        if out is None:
            raise last or RuntimeError("Shazam javob bermadi")
    finally:
        wav.unlink(missing_ok=True)
    track = out.get("track")
    if not track:
        return None
    artist = track.get("subtitle", "")
    title = track.get("title", "")
    return f"{artist} {title}".strip() or None


async def find_query(url: str) -> tuple[str | None, str | None]:
    """Havoladan qidiruv nomini topadi. Qaytaradi: (nom, xato matni)."""
    if url in link_cache:
        return link_cache[url], None

    err = None
    query = None
    t0 = time.perf_counter()
    if any(h in url for h in YT_HOSTS):
        query = await run_blocking(info_title, url, timeout=60)
        took("havola ma'lumoti", t0)
    else:
        token = "tmp_" + uuid.uuid4().hex
        try:
            async with download_sem:
                info, path = await run_blocking(fetch_link_audio, url, token, timeout=150)
            took("havoladan yuklash", t0)
            query = name_from_info(info)
            if not query and path:
                t1 = time.perf_counter()
                try:
                    query = await recognize_audio(path)
                except Exception as e:
                    logging.exception("Shazam xatosi")
                    err = short(e)
                took("Shazam", t1)
        finally:
            for f in DOWNLOAD_DIR.glob(f"{token}.*"):
                f.unlink(missing_ok=True)

    if query:
        link_cache[url] = query
    return query, err


# ---------- tugmalar ----------

def list_keyboard(sid: str, count: int) -> InlineKeyboardMarkup:
    numbers = [
        InlineKeyboardButton(text=str(i + 1), callback_data=f"pick:{sid}:{i}")
        for i in range(count)
    ]
    rows = [numbers[i:i + 5] for i in range(0, len(numbers), 5)]
    rows.append([InlineKeyboardButton(text="❌ Bekor qilish", callback_data=f"x:{sid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Kanalga yuborish", callback_data=f"ok:{token}"),
                InlineKeyboardButton(text="❌ Bekor qilish", callback_data=f"no:{token}"),
            ]
        ]
    )


# ---------- bot buyruqlari ----------

@dp.message(CommandStart())
async def start(message: Message):
    await message.answer("🎵 Musiqa havolasini yuboring yoki musiqa nomini yozing.")


@dp.message(F.text)
async def handle_text(message: Message):
    text = message.text.strip()
    if text.startswith("/"):
        return

    status = await message.answer(WAIT)
    query = text
    link = URL_RE.search(text)
    if link:
        try:
            query, err = await find_query(link.group(0))
        except Exception as e:
            logging.exception("Havolani o'qishda xato")
            await safe_edit(
                status,
                f"⚠️ Havolani o'qib bo'lmadi: {short(e)}\n\n"
                "Boshqa havola yuboring yoki musiqa nomini yozing.",
            )
            return
        if not query:
            reason = f"\n\nSabab: {err}" if err else ""
            await safe_edit(
                status,
                "Musiqani aniqlab bo'lmadi. Musiqa yoki ijrochi nomini yozib yuboring." + reason,
            )
            return

    t0 = time.perf_counter()
    try:
        results = await run_blocking(search_music, query, timeout=60)
    except Exception as e:
        logging.exception("Qidirishda xato")
        await safe_edit(status, f"⚠️ Qidirib bo'lmadi: {short(e)}\n\nQayta urinib ko'ring.")
        return
    took("YouTube qidiruv", t0)
    if not results:
        await safe_edit(status, "Hech narsa topilmadi. Boshqa nom yozib ko'ring.")
        return

    sid = uuid.uuid4().hex[:12]
    lines = [
        f"{i + 1}. {r['title'][:60]}  {fmt_duration(r['duration'])}"
        for i, r in enumerate(results)
    ]
    list_text = f"🔎 Qidiruv: {query}\n\n" + "\n".join(lines)
    lists[sid] = {"results": results, "text": list_text}
    await safe_edit(
        status,
        list_text + "\n\nQaysi birini yuklay?",
        reply_markup=list_keyboard(sid, len(results)),
    )


@dp.callback_query(F.data.startswith("pick:"))
async def pick(call: CallbackQuery, bot: Bot):
    _, sid, idx = call.data.split(":")
    data = lists.get(sid)
    if not data:
        await safe_answer(call)
        await safe_edit(call.message, "Bu ro'yxat eskirgan. Havolani yoki nomni qayta yuboring.")
        return
    if sid in busy:
        await safe_answer(call, "⏳")
        return

    busy.add(sid)
    await safe_answer(call)
    try:
        results = data["results"]
        entry = results[int(idx)]
        await safe_edit(call.message, WAIT)
        token = uuid.uuid4().hex
        t0 = time.perf_counter()
        try:
            async with download_sem:
                path = await run_blocking(download_audio, entry["url"], token, timeout=240)
        except Exception as e:
            logging.exception("Yuklashda xato")
            await safe_edit(
                call.message,
                f"⚠️ Yuklab bo'lmadi: {short(e)}\n\nBoshqasini tanlang:\n\n{data['text']}",
                reply_markup=list_keyboard(sid, len(results)),
            )
            return
        took("musiqa yuklash", t0)

        try:
            if path.stat().st_size > MAX_SIZE:
                await safe_edit(
                    call.message,
                    f"⚠️ Fayl 50 MB dan katta. Boshqasini tanlang:\n\n{data['text']}",
                    reply_markup=list_keyboard(sid, len(results)),
                )
                return

            title = entry["title"][:60]
            t1 = time.perf_counter()
            sent = await bot.send_audio(
                chat_id=call.message.chat.id,
                audio=FSInputFile(path, filename=safe_filename(title) + path.suffix),
                title=title,
                caption="Kanalga yuborilsinmi?",
                reply_markup=confirm_keyboard(token),
            )
            took("Telegramga yuborish", t1)
            ready[token] = sent.audio.file_id
        except Exception as e:
            logging.exception("Telegramga yuborishda xato")
            await safe_edit(
                call.message,
                f"⚠️ Telegramga yuborib bo'lmadi: {short(e)}\n\nBoshqasini tanlang:\n\n{data['text']}",
                reply_markup=list_keyboard(sid, len(results)),
            )
            return
        finally:
            path.unlink(missing_ok=True)

        lists.pop(sid, None)
        try:
            await call.message.delete()
        except Exception:
            pass
    finally:
        busy.discard(sid)


@dp.callback_query(F.data.startswith("x:"))
async def cancel_list(call: CallbackQuery):
    sid = call.data.split(":", 1)[1]
    lists.pop(sid, None)
    await safe_edit(call.message, "❌ Bekor qilindi.")
    await safe_answer(call)


@dp.callback_query(F.data.startswith("ok:"))
async def approve(call: CallbackQuery, bot: Bot):
    token = call.data.split(":", 1)[1]
    file_id = ready.pop(token, None)
    if not file_id:
        await safe_answer(call, "Bu allaqachon ishlangan.", alert=True)
        return
    try:
        await bot.send_audio(chat_id=CHANNEL_ID, audio=file_id)
    except Exception as e:
        logging.exception("Kanalga yuborishda xato")
        ready[token] = file_id  # qayta urinib ko'rish uchun saqlab qo'yamiz
        await safe_answer(
            call,
            f"⚠️ Kanalga yuborib bo'lmadi: {short(e)[:120]}\n"
            "Bot kanalda admin ekanini tekshiring va yana bosing.",
            alert=True,
        )
        return
    await safe_caption(call.message, "✅ Kanalga yuborildi.")
    await safe_answer(call)


@dp.callback_query(F.data.startswith("no:"))
async def reject(call: CallbackQuery):
    token = call.data.split(":", 1)[1]
    ready.pop(token, None)
    await safe_caption(call.message, "❌ Bekor qilindi.")
    await safe_answer(call)


@dp.error()
async def on_error(event: ErrorEvent):
    logging.error("Kutilmagan xato", exc_info=event.exception)
    update = event.update
    try:
        if update.message:
            await update.message.answer("⚠️ Kutilmagan xato bo'ldi. Qayta urinib ko'ring.")
        elif update.callback_query and update.callback_query.message:
            await update.callback_query.message.answer(
                "⚠️ Kutilmagan xato bo'ldi. Qayta urinib ko'ring."
            )
    except Exception:
        pass


async def main():
    logging.basicConfig(level=logging.INFO)
    if not shutil.which("ffmpeg"):
        logging.warning("ffmpeg topilmadi! Kodning yuqorisidagi FFMPEG_PATH ga yo'lini yozing.")
    session = AiohttpSession(timeout=180)  # katta fayl yuborishda uzilib qolmasligi uchun
    bot = Bot(BOT_TOKEN, session=session)
    await dp.start_polling(bot, drop_pending_updates=True)


if __name__ == "__main__":
    asyncio.run(main())
