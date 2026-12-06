import os
import threading
from pathlib import Path
from typing import Callable

import telebot

import db
import git_sync
import scraper

_run_lock = threading.Lock()


def _get_bot() -> telebot.TeleBot | None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return None
    return telebot.TeleBot(token, parse_mode=None)


def _get_admin_chat_id() -> int | None:
    env_id = os.getenv("ADMIN_CHAT_ID", "").strip()
    if env_id:
        try:
            return int(env_id)
        except ValueError:
            pass
    saved = db.get_setting("admin_chat_id")
    if saved:
        try:
            return int(saved)
        except ValueError:
            pass
    return None


def _is_authorized(chat_id: int) -> bool:
    admin_id = _get_admin_chat_id()
    if admin_id is None:
        db.set_setting("admin_chat_id", str(chat_id))
        return True
    return chat_id == admin_id


def notify_admin(text: str) -> None:
    bot = _get_bot()
    chat_id = _get_admin_chat_id()
    if not bot or not chat_id:
        return
    try:
        bot.send_message(chat_id, text)
    except Exception as exc:
        print(f"[TG] Gagal kirim notif: {exc}")


def send_admin_document(file_path: Path, caption: str = "") -> None:
    bot = _get_bot()
    chat_id = _get_admin_chat_id()
    if not bot or not chat_id or not file_path.exists():
        return
    try:
        with file_path.open("rb") as f:
            bot.send_document(chat_id, f, caption=caption)
    except Exception as exc:
        print(f"[TG] Gagal kirim file: {exc}")


def execute_extraction_job(source: str = "manual", notify_cb: Callable[[str], None] | None = None) -> dict | None:
    if not _run_lock.acquire(blocking=False):
        msg = "Proses ekstraksi sedang berjalan. Tunggu selesai dulu."
        if notify_cb:
            notify_cb(msg)
        return None

    log_fn = notify_cb or notify_admin
    try:
        log_fn(f"[START] Ekstraksi cookies Netflix dimulai ({source})...")
        result = scraper.run_daily_extraction(progress_cb=log_fn)

        git_msg = "GitHub auto-push dinonaktifkan."
        if os.getenv("AUTO_GIT_PUSH", "true").lower() == "true":
            ok, gmsg = git_sync.push_to_github(
                commit_message=f"Sync ({result['date']}): {result['success_today']}/{result['max_limit']}"
            )
            git_msg = f"GitHub: {'OK' if ok else 'GAGAL'} - {gmsg}"

        summary = (
            f"[SELESAI] Tanggal: {result['date']}\n"
            f"Didapat run ini: {result['fetched_this_run']}\n"
            f"Kuota hari ini: {result['success_today']}/{result['max_limit']}\n"
            f"Total cookies di cookies.txt & DB: {result['total_cookies']}\n"
            f"Status: {result['stopped_reason']}\n"
            f"{git_msg}"
        )
        log_fn(summary)
        if result["fetched_this_run"] > 0 and db.COOKIES_TXT_PATH.exists():
            send_admin_document(db.COOKIES_TXT_PATH, caption=f"cookies.txt ({result['total_cookies']} total)")
        return result
    except scraper.LoginRequiredError as err:
        log_fn(f"[LOGIN REQUIRED] {err}")
        if scraper.QR_SCREENSHOT_PATH.exists():
            bot = _get_bot()
            chat_id = _get_admin_chat_id()
            if bot and chat_id:
                with scraper.QR_SCREENSHOT_PATH.open("rb") as f:
                    bot.send_photo(chat_id, f, caption="Telegram Web butuh login. Jalankan `python main.py --login` di PC.")
        return None
    except Exception as exc:
        log_fn(f"[ERROR] Ekstraksi gagal: {exc}")
        return None
    finally:
        _run_lock.release()


def start_telegram_bot_polling() -> None:
    bot = _get_bot()
    if not bot:
        raise RuntimeError("TELEGRAM_BOT_TOKEN belum diset di .env")

    @bot.message_handler(commands=["start", "help"])
    def cmd_start(message):
        if not _is_authorized(message.chat.id):
            bot.reply_to(message, "Unauthorized.")
            return
        stats = db.get_daily_stats()
        bot.reply_to(
            message,
            "SkyStore Netflix Cookie Bot aktif.\n\n"
            f"Admin Chat ID: {message.chat.id}\n"
            f"Kuota Hari Ini ({stats['date']}): {stats['success_count']}/{stats['max_limit']}\n"
            f"Total Cookies DB: {stats['total_cookies']}\n\n"
            "Commands:\n"
            "/status - Cek kuota & total cookies\n"
            "/run - Jalankan ambil cookies sekarang\n"
            "/cookies - Kirim file cookies.txt\n"
            "/qr - Ambil screenshot QR login Telegram Web\n"
            "/push - Push source ke GitHub\n"
            "/reset_quota - Reset hitungan kuota hari ini",
        )

    @bot.message_handler(commands=["status"])
    def cmd_status(message):
        if not _is_authorized(message.chat.id):
            return
        stats = db.get_daily_stats()
        sched = f"{os.getenv('DAILY_RUN_TIME', '09:00')} ({os.getenv('TIMEZONE', 'Asia/Jakarta')})"
        bot.reply_to(
            message,
            f"Tanggal: {stats['date']}\n"
            f"Sukses hari ini: {stats['success_count']}/{stats['max_limit']} (sisa {stats['remaining']})\n"
            f"Total attempt hari ini: {stats['attempt_count']}\n"
            f"Status terakhir: {stats['last_status']}\n"
            f"Total cookies di DB: {stats['total_cookies']}\n"
            f"Jadwal harian: {sched}",
        )

    @bot.message_handler(commands=["run"])
    def cmd_run(message):
        if not _is_authorized(message.chat.id):
            return
        bot.reply_to(message, "Memulai ekstraksi di background...")
        t = threading.Thread(
            target=execute_extraction_job,
            kwargs={"source": "telegram /run", "notify_cb": lambda txt: bot.send_message(message.chat.id, txt)},
            daemon=True,
        )
        t.start()

    @bot.message_handler(commands=["cookies"])
    def cmd_cookies(message):
        if not _is_authorized(message.chat.id):
            return
        count = db.sync_cookies_txt()
        if not db.COOKIES_TXT_PATH.exists() or count == 0:
            bot.reply_to(message, "Belum ada cookies tersimpan.")
            return
        with db.COOKIES_TXT_PATH.open("rb") as f:
            bot.send_document(message.chat.id, f, caption=f"Total cookies: {count}")

    @bot.message_handler(commands=["qr"])
    def cmd_qr(message):
        if not _is_authorized(message.chat.id):
            return
        bot.reply_to(message, "Mengecek status login Telegram Web...")
        qr_path = scraper.capture_login_qr()
        if qr_path is None:
            bot.reply_to(message, "Telegram Web sudah login (session aktif).")
            return
        with qr_path.open("rb") as f:
            bot.send_photo(message.chat.id, f, caption="QR Telegram Web. Untuk login permanen jalankan `python main.py --login` di PC.")

    @bot.message_handler(commands=["push"])
    def cmd_push(message):
        if not _is_authorized(message.chat.id):
            return
        ok, msg = git_sync.push_to_github()
        bot.reply_to(message, f"GitHub push {'berhasil' if ok else 'gagal'}: {msg}")

    @bot.message_handler(commands=["reset_quota"])
    def cmd_reset(message):
        if not _is_authorized(message.chat.id):
            return
        db.reset_daily_quota()
        bot.reply_to(message, "Kuota harian di database lokal sudah di-reset ke 0/7.")

    print("[TG BOT] Polling aktif (@gudangseller_bot)...")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)
