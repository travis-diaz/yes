import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

import telebot
from telebot import types

import db
import git_sync
import netflix_service
import scraper

_run_lock = threading.Lock()
_active_job: dict = {"name": None, "started_at": 0.0, "proc": None}
_WORKER_TIMEOUT_SEC = int(os.getenv("WORKER_TIMEOUT_SEC", "240"))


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


def _build_main_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🔑 Generate Cookies", callback_data="act_generate"),
        types.InlineKeyboardButton("🎯 Pilih Cookie", callback_data="act_pick_cookie"),
        types.InlineKeyboardButton("🩺 Cek Cookies", callback_data="act_check"),
        types.InlineKeyboardButton("📥 Ambil Cookies (7x)", callback_data="act_run"),
        types.InlineKeyboardButton("📊 Status", callback_data="act_status"),
        types.InlineKeyboardButton("📄 Kirim cookies.txt", callback_data="act_cookies"),
        types.InlineKeyboardButton("📱 QR Login", callback_data="act_qr"),
        types.InlineKeyboardButton("☁️ Push GitHub", callback_data="act_push"),
        types.InlineKeyboardButton("🛑 Unlock Job", callback_data="act_unlock"),
    )
    return kb


def _build_busy_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("🛑 Paksa Stop & Unlock (/unlock)", callback_data="act_unlock"))
    return kb


def _build_generate_keyboard(cookie_id: int | None = None) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🔄 Generate Random", callback_data="act_generate"),
        types.InlineKeyboardButton("🎯 Pilih Cookie", callback_data="act_pick_cookie"),
    )
    kb.add(
        types.InlineKeyboardButton("🩺 Cek Cookies", callback_data="act_check"),
        types.InlineKeyboardButton("🏠 Menu Start", callback_data="act_menu"),
    )
    return kb


def _build_reply_keyboard() -> types.ReplyKeyboardMarkup:
    rk = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    rk.add(
        types.KeyboardButton("🔑 Generate Cookies"),
        types.KeyboardButton("🩺 Cek Cookies"),
        types.KeyboardButton("📥 Ambil Cookies (7x)"),
        types.KeyboardButton("📊 Status"),
        types.KeyboardButton("📄 Kirim cookies.txt"),
        types.KeyboardButton("🏠 Menu Start"),
    )
    return rk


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


def _send_busy_message(notify_cb: Callable[[str], None] | None, chat_id: int | None = None) -> None:
    elapsed = int(time.time() - (_active_job.get("started_at") or time.time()))
    job_name = _active_job.get("name") or "unknown"
    msg = (
        f"Proses '{job_name}' masih berjalan ({elapsed} detik).\n"
        "Jika macet/hang, klik tombol di bawah atau kirim /unlock."
    )
    bot = _get_bot()
    target_id = chat_id or _get_admin_chat_id()
    if bot and target_id:
        try:
            bot.send_message(target_id, msg, reply_markup=_build_busy_keyboard())
            return
        except Exception:
            pass
    if notify_cb:
        notify_cb(msg)


def force_unlock_active_job() -> str:
    proc = _active_job.get("proc")
    prev_name = _active_job.get("name")
    killed = False
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
            proc.wait(timeout=5)
            killed = True
        except Exception:
            pass
    _active_job["proc"] = None
    _active_job["name"] = None
    _active_job["started_at"] = 0.0
    if _run_lock.locked():
        try:
            _run_lock.release()
        except RuntimeError:
            pass
    if prev_name:
        return f"Job '{prev_name}' dihentikan ({'process killed' if killed else 'lock cleared'}). Siap dijalankan lagi."
    return "Tidak ada job aktif. Lock dalam keadaan bersih."


def execute_extraction_job(
    source: str = "manual",
    notify_cb: Callable[[str], None] | None = None,
    chat_id: int | None = None,
) -> dict | None:
    if not _run_lock.acquire(blocking=False):
        _send_busy_message(notify_cb, chat_id=chat_id)
        return None

    log_fn = notify_cb or notify_admin
    _active_job["name"] = source
    _active_job["started_at"] = time.time()
    _active_job["proc"] = None

    try:
        bot = _get_bot()
        target_id = chat_id or _get_admin_chat_id()
        status_msg_id: int | None = None
        last_edit_ts = 0.0

        if bot and target_id and notify_cb is not print:
            try:
                m = bot.send_message(target_id, f"[START] Ekstraksi cookies Netflix dimulai ({source})...")
                status_msg_id = m.message_id
            except Exception:
                log_fn(f"[START] Ekstraksi cookies Netflix dimulai ({source})...")
        else:
            log_fn(f"[START] Ekstraksi cookies Netflix dimulai ({source})...")

        def _update_progress(text: str, single_line: str = "", force: bool = False) -> None:
            nonlocal last_edit_ts
            if notify_cb is print:
                print(single_line or text, flush=True)
                return
            print(single_line or text, flush=True)
            if bot and target_id and status_msg_id:
                now = time.time()
                if force or (now - last_edit_ts >= 1.8):
                    try:
                        bot.edit_message_text(text, target_id, status_msg_id)
                        last_edit_ts = now
                        return
                    except Exception:
                        pass
                return
            log_fn(single_line or text)
        proc = subprocess.Popen(
            [sys.executable, "-u", "main.py", "--worker-extract"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        _active_job["proc"] = proc

        result_data: dict | None = None
        git_line = ""
        last_lines: list[str] = []
        important_lines: list[str] = []

        def _reader():
            nonlocal result_data, git_line
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("__RESULT__:"):
                    try:
                        result_data = json.loads(line.split("__RESULT__:", 1)[1])
                    except Exception:
                        pass
                    continue
                if line.startswith("GitHub:"):
                    git_line = line
                    continue
                last_lines.append(line)
                if len(last_lines) > 15:
                    last_lines.pop(0)
                if line.startswith("[") or line.startswith("Bot membalas") or line.startswith("Kuota harian"):
                    important_lines.append(line)
                    _update_progress("\n".join(important_lines[-6:]), single_line=line)
        reader_t = threading.Thread(target=_reader, daemon=True)
        reader_t.start()

        timed_out = False
        try:
            rc = proc.wait(timeout=_WORKER_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except Exception:
                pass
            rc = proc.wait()

        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        reader_t.join(timeout=2.0)

        if timed_out:
            tail = "\n".join(last_lines[-5:]) if last_lines else "tidak ada output"
            log_fn(f"[TIMEOUT] Worker dihentikan setelah {_WORKER_TIMEOUT_SEC}s.\nLog terakhir:\n{tail}")
            return None

        if rc == 2:
            log_fn("[LOGIN REQUIRED] Session Telegram Web belum login/kadaluarsa.")
            if scraper.QR_SCREENSHOT_PATH.exists() and bot and target_id:
                with scraper.QR_SCREENSHOT_PATH.open("rb") as f:
                    bot.send_photo(target_id, f, caption="Telegram Web butuh login. Jalankan `python main.py --login` lalu `python main.py --export-session`.")
            return None

        if result_data is None:
            tail = "\n".join(last_lines[-6:]) if last_lines else f"exit code {rc}"
            log_fn(f"[ERROR] Ekstraksi terhenti (rc={rc}):\n{tail}")
            return None

        summary = (
            f"[SELESAI] Tanggal: {result_data['date']}\n"
            f"Didapat run ini: {result_data['fetched_this_run']}\n"
            f"Kuota hari ini: {result_data['success_today']}/{result_data['max_limit']}\n"
            f"Total cookies di cookies.txt & DB: {result_data['total_cookies']}\n"
            f"Status: {result_data['stopped_reason']}"
        )
        if git_line:
            summary += f"\n{git_line}"
        _update_progress(summary, force=True)
        if notify_cb is print:
            pass
        elif status_msg_id is None:
            log_fn(summary)

        if result_data["fetched_this_run"] > 0 and db.COOKIES_TXT_PATH.exists():
            send_admin_document(db.COOKIES_TXT_PATH, caption=f"cookies.txt ({result_data['total_cookies']} total)")
        return result_data
    except Exception as exc:
        log_fn(f"[ERROR] Ekstraksi gagal: {exc}")
        return None
    finally:
        _active_job["proc"] = None
        _active_job["name"] = None
        _active_job["started_at"] = 0.0
        if _run_lock.locked():
            try:
                _run_lock.release()
            except RuntimeError:
                pass


def execute_health_check_job(
    source: str = "manual",
    notify_cb: Callable[[str], None] | None = None,
    chat_id: int | None = None,
) -> dict | None:
    if not _run_lock.acquire(blocking=False):
        _send_busy_message(notify_cb, chat_id=chat_id)
        return None

    log_fn = notify_cb or notify_admin
    _active_job["name"] = source
    _active_job["started_at"] = time.time()
    _active_job["proc"] = None

    try:
        log_fn(f"[CHECK] Memulai pengecekan cookies di database ({source})...")
        res = netflix_service.check_all_db_cookies()

        git_note = ""
        if (
            res["deleted"] > 0
            and os.getenv("AUTO_GIT_PUSH", "true").lower() == "true"
            and os.getenv("SYNC_COOKIES_TO_GIT", "false").lower() == "true"
        ):
            ok, gmsg = git_sync.push_to_github(
                commit_message=f"Prune dead cookies: -{res['deleted']} (sisa {res['remaining']})",
                include_cookies=True,
            )
            git_note = f"\nGitHub sync: {'OK' if ok else 'GAGAL'} ({gmsg})"

        summary = (
            f"[HASIL CEK COOKIES]\n"
            f"Dicek: {res['checked']}\n"
            f"Aktif: {res['alive']}\n"
            f"Mati & dihapus dari DB: {res['deleted']}\n"
            f"Error jaringan (skip): {res['errors']}\n"
            f"Sisa di DB & cookies.txt: {res['remaining']}{git_note}"
        )
        log_fn(summary)
        return res
    except Exception as exc:
        log_fn(f"[ERROR CHECK] {exc}")
        return None
    finally:
        _active_job["proc"] = None
        _active_job["name"] = None
        _active_job["started_at"] = 0.0
        if _run_lock.locked():
            try:
                _run_lock.release()
            except RuntimeError:
                pass


def _send_generated_links(
    bot: telebot.TeleBot | None,
    chat_id: int,
    cookie_id: int | None = None,
) -> None:
    if not bot:
        return
    try:
        bot.send_message(chat_id, "⏳ Mengecek cookie aktif & membuat Link Login 1-Klik...")
        row, formatted_links = netflix_service.generate_login_links(cookie_id=cookie_id)
        bot.send_message(
            chat_id,
            f"Cookie ID #{row['id']} aktif.\n\n{formatted_links}",
            disable_web_page_preview=True,
            reply_markup=_build_generate_keyboard(cookie_id=row["id"]),
        )
    except Exception as exc:
        bot.send_message(
            chat_id,
            f"[GAGAL GENERATE] {exc}",
            reply_markup=_build_main_keyboard(),
        )


def _send_cookie_picker(bot: telebot.TeleBot, chat_id: int) -> None:
    rows = db.get_all_cookies(newest_first=True)
    if not rows:
        bot.send_message(chat_id, "Belum ada cookies di database.", reply_markup=_build_main_keyboard())
        return
    kb = types.InlineKeyboardMarkup(row_width=2)
    buttons = [
        types.InlineKeyboardButton(
            f"🍪 Cookie #{r['id']} ({r['fetched_date']})",
            callback_data=f"act_gen_id:{r['id']}",
        )
        for r in rows[:14]
    ]
    kb.add(*buttons)
    kb.add(types.InlineKeyboardButton("🏠 Menu Start", callback_data="act_menu"))
    bot.send_message(
        chat_id,
        f"Pilih cookie dari database ({len(rows)} tersedia):",
        reply_markup=kb,
    )


def _format_status_text() -> str:
    stats = db.get_daily_stats()
    check_sched = f"{os.getenv('DAILY_CHECK_TIME', '08:30')} ({os.getenv('TIMEZONE', 'Asia/Jakarta')})"
    run_sched = f"{os.getenv('DAILY_RUN_TIME', '09:00')} ({os.getenv('TIMEZONE', 'Asia/Jakarta')})"
    active = _active_job.get("name")
    active_line = (
        f"Job aktif: {active} ({int(time.time() - _active_job['started_at'])}s)"
        if active
        else "Job aktif: tidak ada (idle)"
    )
    return (
        f"Engine: mtproto-v2 (Telethon + Playwright fallback)\n"
        f"Tanggal: {stats['date']}\n"
        f"Sukses ambil hari ini: {stats['success_count']}/{stats['max_limit']} (sisa {stats['remaining']})\n"
        f"Total attempt hari ini: {stats['attempt_count']}\n"
        f"Status terakhir: {stats['last_status']}\n"
        f"Total cookies aktif di DB: {stats['total_cookies']}\n"
        f"{active_line}\n"
        f"Jadwal cek harian: {check_sched}\n"
        f"Jadwal ambil harian: {run_sched}"
    )


def start_telegram_bot_polling() -> None:
    bot = _get_bot()
    if not bot:
        raise RuntimeError("TELEGRAM_BOT_TOKEN belum diset di .env")

    try:
        bot.set_my_commands(
            [
                types.BotCommand("start", "Buka menu utama & tombol interaktif"),
                types.BotCommand("generate", "Generate Link Login 1-Klik (PC/HP/TV)"),
                types.BotCommand("check", "Cek semua cookies & hapus yang mati"),
                types.BotCommand("run", "Ambil cookies dari @skystoreautobot (maks 7x)"),
                types.BotCommand("status", "Lihat kuota harian & total cookies"),
                types.BotCommand("cookies", "Download file cookies.txt"),
                types.BotCommand("unlock", "Paksa hentikan job yang macet"),
                types.BotCommand("qr", "Cek / ambil QR login Telegram Web"),
            ]
        )
    except Exception as exc:
        print(f"[TG BOT] set_my_commands warning: {exc}")

    def _send_start_menu(chat_id: int, reply_to_msg=None) -> None:
        stats = db.get_daily_stats()
        text = (
            "🤖 Netflix Server Handal aktif.\n\n"
            f"Admin Chat ID: {chat_id}\n"
            f"Kuota Hari Ini ({stats['date']}): {stats['success_count']}/{stats['max_limit']}\n"
            f"Total Cookies DB: {stats['total_cookies']}\n\n"
            "Silakan pilih menu lewat tombol di bawah:"
        )
        if reply_to_msg is not None:
            bot.reply_to(reply_to_msg, text, reply_markup=_build_reply_keyboard())
        else:
            bot.send_message(chat_id, text, reply_markup=_build_reply_keyboard())
        bot.send_message(chat_id, "📌 Menu Aksi Cepat:", reply_markup=_build_main_keyboard())

    @bot.message_handler(commands=["start", "help", "menu"])
    def cmd_start(message):
        if not _is_authorized(message.chat.id):
            bot.reply_to(message, "Unauthorized.")
            return
        _send_start_menu(message.chat.id, reply_to_msg=message)

    @bot.message_handler(commands=["status"])
    def cmd_status(message):
        if not _is_authorized(message.chat.id):
            return
        bot.reply_to(message, _format_status_text(), reply_markup=_build_main_keyboard())

    @bot.message_handler(commands=["unlock"])
    def cmd_unlock(message):
        if not _is_authorized(message.chat.id):
            return
        msg = force_unlock_active_job()
        bot.reply_to(message, msg, reply_markup=_build_main_keyboard())

    @bot.message_handler(commands=["generate", "gen"])
    def cmd_generate(message):
        if not _is_authorized(message.chat.id):
            return
        threading.Thread(
            target=_send_generated_links,
            args=(bot, message.chat.id),
            daemon=True,
        ).start()

    @bot.message_handler(commands=["check"])
    def cmd_check(message):
        if not _is_authorized(message.chat.id):
            return
        threading.Thread(
            target=execute_health_check_job,
            kwargs={
                "source": "telegram /check",
                "notify_cb": lambda txt: bot.send_message(message.chat.id, txt),
                "chat_id": message.chat.id,
            },
            daemon=True,
        ).start()

    @bot.message_handler(commands=["run"])
    def cmd_run(message):
        if not _is_authorized(message.chat.id):
            return
        threading.Thread(
            target=execute_extraction_job,
            kwargs={
                "source": "telegram /run",
                "notify_cb": lambda txt: bot.send_message(message.chat.id, txt),
                "chat_id": message.chat.id,
            },
            daemon=True,
        ).start()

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

    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        chat_id = call.message.chat.id
        if not _is_authorized(chat_id):
            bot.answer_callback_query(call.id, "Unauthorized")
            return
        bot.answer_callback_query(call.id)

        if call.data == "act_generate":
            threading.Thread(
                target=_send_generated_links,
                args=(bot, chat_id),
                daemon=True,
            ).start()
        elif call.data.startswith("act_gen_id:"):
            try:
                cid = int(call.data.split(":", 1)[1])
            except ValueError:
                cid = None
            threading.Thread(
                target=_send_generated_links,
                args=(bot, chat_id, cid),
                daemon=True,
            ).start()
        elif call.data == "act_pick_cookie":
            _send_cookie_picker(bot, chat_id)
        elif call.data == "act_menu":
            _send_start_menu(chat_id)
        elif call.data == "act_unlock":
            msg = force_unlock_active_job()
            bot.send_message(chat_id, msg, reply_markup=_build_main_keyboard())
        elif call.data == "act_check":
            threading.Thread(
                target=execute_health_check_job,
                kwargs={
                    "source": "telegram button",
                    "notify_cb": lambda txt: bot.send_message(chat_id, txt),
                    "chat_id": chat_id,
                },
                daemon=True,
            ).start()
        elif call.data == "act_run":
            threading.Thread(
                target=execute_extraction_job,
                kwargs={
                    "source": "telegram button",
                    "notify_cb": lambda txt: bot.send_message(chat_id, txt),
                    "chat_id": chat_id,
                },
                daemon=True,
            ).start()
        elif call.data == "act_status":
            bot.send_message(chat_id, _format_status_text(), reply_markup=_build_main_keyboard())
        elif call.data == "act_cookies":
            count = db.sync_cookies_txt()
            if not db.COOKIES_TXT_PATH.exists() or count == 0:
                bot.send_message(chat_id, "Belum ada cookies tersimpan.")
                return
            with db.COOKIES_TXT_PATH.open("rb") as f:
                bot.send_document(chat_id, f, caption=f"Total cookies: {count}")
        elif call.data == "act_qr":
            bot.send_message(chat_id, "Mengecek status login Telegram Web...")
            qr_path = scraper.capture_login_qr()
            if qr_path is None:
                bot.send_message(chat_id, "Telegram Web sudah login (session aktif).", reply_markup=_build_main_keyboard())
                return
            with qr_path.open("rb") as f:
                bot.send_photo(chat_id, f, caption="QR Telegram Web.")
        elif call.data == "act_push":
            ok, msg = git_sync.push_to_github()
            bot.send_message(chat_id, f"GitHub push {'berhasil' if ok else 'gagal'}: {msg}")

    @bot.message_handler(func=lambda m: bool(m.text))
    def handle_text_buttons(message):
        if not _is_authorized(message.chat.id):
            return
        txt = message.text.strip().lower()
        if "generate" in txt:
            threading.Thread(target=_send_generated_links, args=(bot, message.chat.id), daemon=True).start()
        elif "cek cookies" in txt:
            threading.Thread(
                target=execute_health_check_job,
                kwargs={
                    "source": "telegram reply button",
                    "notify_cb": lambda t: bot.send_message(message.chat.id, t),
                    "chat_id": message.chat.id,
                },
                daemon=True,
            ).start()
        elif "ambil cookies" in txt:
            threading.Thread(
                target=execute_extraction_job,
                kwargs={
                    "source": "telegram reply button",
                    "notify_cb": lambda t: bot.send_message(message.chat.id, t),
                    "chat_id": message.chat.id,
                },
                daemon=True,
            ).start()
        elif "status" in txt:
            bot.send_message(message.chat.id, _format_status_text(), reply_markup=_build_main_keyboard())
        elif "cookies.txt" in txt:
            count = db.sync_cookies_txt()
            if not db.COOKIES_TXT_PATH.exists() or count == 0:
                bot.send_message(message.chat.id, "Belum ada cookies tersimpan.")
                return
            with db.COOKIES_TXT_PATH.open("rb") as f:
                bot.send_document(message.chat.id, f, caption=f"Total cookies: {count}")
        elif "menu" in txt:
            _send_start_menu(message.chat.id, reply_to_msg=message)

    print("[TG BOT] Polling aktif (@gudangseller_bot)...")
    while True:
        try:
            bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=False)
        except Exception as exc:
            err_txt = str(exc)
            if "409" in err_txt:
                print("[TG BOT] 409 Conflict (ada instance lain aktif). Retry dalam 15 detik...")
                time.sleep(15)
            else:
                print(f"[TG BOT] Polling error: {err_txt}. Retry dalam 5 detik...")
                time.sleep(5)
