import argparse
import os
import sys
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

import db
import git_sync
import scraper
import tg_bot


def run_self_tests() -> None:
    db.init_db()
    imported = db.import_existing_cookies_txt()
    sample = (
        "Berikut cookie Netflix anda:\n"
        "`NetflixId=ct%3DTestToken1234567890abcdef1234567890.%26ch%3DAQEAEAABABTest.%26v%3D3%26pg%3DABCD`\n"
        "Gunakan segera."
    )
    parsed = db.parse_netflix_cookies(sample)
    assert len(parsed) == 1, f"Expected 1 cookie, got {parsed}"
    assert parsed[0].startswith("NetflixId=ct%3D"), f"Unexpected prefix: {parsed[0]}"
    assert "%26pg%3DABCD" in parsed[0], f"Truncated cookie: {parsed[0]}"

    # Test formatting on temp file
    tmp = Path("_test_cookies_tmp.txt")
    try:
        tmp.write_text("NetflixId=ct%3DAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA.\n", encoding="utf-8")
        c1 = db.parse_netflix_cookies(tmp.read_text(encoding="utf-8"))
        assert len(c1) == 1
    finally:
        if tmp.exists():
            tmp.unlink()

    total_txt = db.sync_cookies_txt()
    stats = db.get_daily_stats()
    print(f"[TEST OK] imported={imported}, total_txt={total_txt}, stats={stats}")


def start_daemon() -> None:
    db.init_db()
    db.import_existing_cookies_txt()

    tz = os.getenv("TIMEZONE", "Asia/Jakarta")
    run_time = os.getenv("DAILY_RUN_TIME", "09:00").strip()
    hour_str, minute_str = run_time.split(":")
    hour, minute = int(hour_str), int(minute_str)

    scheduler = BackgroundScheduler(timezone=tz)
    scheduler.add_job(
        tg_bot.execute_extraction_job,
        trigger=CronTrigger(hour=hour, minute=minute, timezone=tz),
        kwargs={"source": "daily_cron"},
        id="daily_netflix_cookies",
        replace_existing=True,
    )
    scheduler.start()
    print(f"[SCHEDULER] Aktif setiap hari pukul {hour:02d}:{minute:02d} ({tz}), kuota maks {os.getenv('MAX_DAILY_LIMIT', '7')}x/hari.")

    try:
        tg_bot.start_telegram_bot_polling()
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown(wait=False)
        print("[STOP] Bot dihentikan.")


def main() -> None:
    parser = argparse.ArgumentParser(description="SkyStore Netflix Cookie Bot")
    parser.add_argument("--login", action="store_true", help="Buka browser visible untuk login Telegram Web pertama kali")
    parser.add_argument("--run-now", action="store_true", help="Jalankan pengambilan cookies sekarang (maks 7x/hari)")
    parser.add_argument("--push", action="store_true", help="Push source code ke GitHub")
    parser.add_argument("--test", action="store_true", help="Jalankan self-check DB & parser")
    args = parser.parse_args()

    if args.test:
        run_self_tests()
        return

    if args.login:
        msg = scraper.run_login_session()
        print(msg)
        return

    if args.push:
        ok, msg = git_sync.push_to_github()
        print(f"GitHub push {'OK' if ok else 'FAIL'}: {msg}")
        sys.exit(0 if ok else 1)

    if args.run_now:
        res = tg_bot.execute_extraction_job(source="cli --run-now", notify_cb=print)
        print("Result:", res)
        return

    start_daemon()


if __name__ == "__main__":
    main()
