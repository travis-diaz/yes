import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

import db
import git_sync
import netflix_service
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

    # Test DB insert + delete lifecycle without touching real cookies
    dummy = "NetflixId=ct%3DDUMMY_TEST_COOKIE_999999999999999999999999.%26ch%3DTEST."
    inserted, _ = db.save_cookie(dummy, "[self_test]", 0)
    assert inserted, "Failed to insert dummy test cookie"
    rows = [r for r in db.get_all_cookies() if r["netflix_id"] == dummy]
    assert len(rows) == 1, "Dummy cookie not found in DB"
    db.delete_cookie(rows[0]["id"])
    rows_after = [r for r in db.get_all_cookies() if r["netflix_id"] == dummy]
    assert len(rows_after) == 0, "Dummy cookie not deleted from DB"

    # Test 1-click link formatter
    links_msg = netflix_service.format_1click_links("TEST_NFTOKEN_123")
    assert "https://netflix.com/?nftoken=TEST_NFTOKEN_123" in links_msg
    assert "https://www.netflix.com/unsupported?nftoken=TEST_NFTOKEN_123" in links_msg
    assert "https://www.netflix.com/tv9?nftoken=TEST_NFTOKEN_123" in links_msg

    total_txt = db.sync_cookies_txt()
    stats = db.get_daily_stats()
    print(f"[TEST OK] imported={imported}, total_txt={total_txt}, stats={stats}")


def _parse_hhmm(val: str) -> tuple[int, int]:
    h, m = val.strip().split(":")
    return int(h), int(m)


def _start_health_server() -> None:
    port_str = os.getenv("PORT", "").strip()
    if not port_str:
        return
    port = int(port_str)

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            payload = {
                "status": "ok",
                "service": "netflix-cookie-bot",
                "version": "mtproto-v2",
                "engine": "telethon+playwright-fallback",
            }
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, format, *args):
            return
    server = HTTPServer(("0.0.0.0", port), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[HEALTH] HTTP server aktif di 0.0.0.0:{port}")


def start_daemon() -> None:
    db.init_db()
    scraper.ensure_session_dir()
    db.import_existing_cookies_txt()
    _start_health_server()
    tz = os.getenv("TIMEZONE", "Asia/Jakarta")
    check_h, check_m = _parse_hhmm(os.getenv("DAILY_CHECK_TIME", "08:30"))
    run_h, run_m = _parse_hhmm(os.getenv("DAILY_RUN_TIME", "09:00"))

    scheduler = BackgroundScheduler(timezone=tz)
    scheduler.add_job(
        tg_bot.execute_health_check_job,
        trigger=CronTrigger(hour=check_h, minute=check_m, timezone=tz),
        kwargs={"source": "daily_check_cron"},
        id="daily_netflix_check",
        replace_existing=True,
    )
    scheduler.add_job(
        tg_bot.execute_extraction_job,
        trigger=CronTrigger(hour=run_h, minute=run_m, timezone=tz),
        kwargs={"source": "daily_cron"},
        id="daily_netflix_cookies",
        replace_existing=True,
    )
    scheduler.start()
    print(
        f"[SCHEDULER] Cek cookies harian {check_h:02d}:{check_m:02d} ({tz}) | "
        f"Ambil cookies harian {run_h:02d}:{run_m:02d} ({tz}), maks {os.getenv('MAX_DAILY_LIMIT', '7')}x/hari."
    )

    try:
        tg_bot.start_telegram_bot_polling()
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown(wait=False)
        print("[STOP] Bot dihentikan.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Netflix Server Handal")
    parser.add_argument("--login", action="store_true", help="Buka browser visible untuk login Telegram Web pertama kali")
    parser.add_argument("--run-now", action="store_true", help="Jalankan pengambilan cookies sekarang (maks 7x/hari)")
    parser.add_argument("--worker-extract", action="store_true", help="Worker subprocess terisolasi untuk ekstraksi cookies")
    parser.add_argument("--check", action="store_true", help="Cek seluruh cookies di DB dan hapus yang mati")
    parser.add_argument("--generate", action="store_true", help="Generate Link Login 1-Klik dari cookie aktif di DB")
    parser.add_argument("--push", action="store_true", help="Push source code ke GitHub")
    parser.add_argument("--export-session", action="store_true", help="Export tg_session/ ke base64 untuk cloud/GitHub Secrets")
    parser.add_argument("--test", action="store_true", help="Jalankan self-check DB, parser, & formatter")
    args = parser.parse_args()

    if args.test:
        run_self_tests()
        return

    if args.login:
        msg = scraper.run_login_session()
        print(msg)
        return
    if args.export_session:
        out = scraper.export_session_b64()
        b64_val = out.read_text(encoding="utf-8").strip()
        render_env_path = Path("render_env.txt")
        if render_env_path.exists():
            lines = render_env_path.read_text(encoding="utf-8").splitlines()
            updated = [
                f"TG_SESSION_B64={b64_val}" if line.startswith("TG_SESSION_B64=") else line
                for line in lines
            ]
            render_env_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
            print(f"Session exported ke {out} ({out.stat().st_size} bytes) & TG_SESSION_B64 otomatis diisi di render_env.txt.")
        else:
            print(f"Session exported ke {out} ({out.stat().st_size} bytes).")
        return

    if args.check:
        res = tg_bot.execute_health_check_job(source="cli --check", notify_cb=print)
        print("Result:", res)
        return

    if args.generate:
        row, links = netflix_service.generate_login_links()
        print(f"Cookie ID #{row['id']} aktif.\n\n{links}")
        return

    if args.push:
        ok, msg = git_sync.push_to_github()
        print(f"GitHub push {'OK' if ok else 'FAIL'}: {msg}")
        sys.exit(0 if ok else 1)

    if args.run_now:
        res = tg_bot.execute_extraction_job(source="cli --run-now", notify_cb=print)
        print("Result:", res)
        return
    if args.worker_extract:
        try:
            res = scraper.run_daily_extraction(progress_cb=lambda m: print(m, flush=True))
            if os.getenv("AUTO_GIT_PUSH", "true").lower() == "true":
                ok, gmsg = git_sync.push_to_github(
                    commit_message=f"Sync ({res['date']}): {res['success_today']}/{res['max_limit']}"
                )
                print(f"GitHub: {'OK' if ok else 'GAGAL'} - {gmsg}", flush=True)
            print(f"__RESULT__:{json.dumps(res)}", flush=True)
        except scraper.LoginRequiredError as err:
            print(f"[LOGIN REQUIRED] {err}", flush=True)
            sys.exit(2)
        except Exception as exc:
            print(f"[ERROR] Ekstraksi gagal: {exc}", flush=True)
            sys.exit(1)
        return


    start_daemon()


if __name__ == "__main__":
    main()
