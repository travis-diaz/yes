import base64
import io
import json
import os
import random
import re
import time
import zipfile
import zlib
from pathlib import Path
from typing import Callable

from playwright.sync_api import Page, sync_playwright

import db

SESSION_DIR = Path(os.getenv("TG_SESSION_DIR", "tg_session"))
STORAGE_STATE_FILE = SESSION_DIR / "storage_state.json"
HYDRATED_FLAG = SESSION_DIR / ".hydrated"
QR_SCREENSHOT_PATH = Path("qr_login.png")


def ensure_session_dir() -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    if any(p for p in SESSION_DIR.iterdir() if p.name not in ("storage_state.json", ".hydrated")):
        return
    if STORAGE_STATE_FILE.exists():
        return
    b64_data = os.getenv("TG_SESSION_B64", "").strip()
    if not b64_data:
        return
    raw = base64.b64decode(b64_data)
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            zf.extractall(SESSION_DIR)
    else:
        try:
            json_bytes = zlib.decompress(raw)
        except zlib.error:
            json_bytes = raw
        STORAGE_STATE_FILE.write_bytes(json_bytes)


def export_session_b64(out_path: Path = Path("tg_session_b64.txt")) -> Path:
    if not SESSION_DIR.exists() or not any(SESSION_DIR.iterdir()):
        raise RuntimeError("tg_session/ masih kosong. Jalankan `python main.py --login` dulu.")
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=True,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://web.telegram.org/k/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2000)
            state = ctx.storage_state(indexed_db=False)
        finally:
            ctx.close()
    for orig in state.get("origins") or []:
        for item in orig.get("localStorage") or []:
            if item.get("name", "").startswith("account"):
                try:
                    acc = json.loads(item["value"])
                    if isinstance(acc, dict) and "avatarUri" in acc:
                        acc["avatarUri"] = ""
                        item["value"] = json.dumps(acc, separators=(",", ":"))
                except Exception:
                    pass
    compressed = zlib.compress(json.dumps(state, separators=(",", ":")).encode("utf-8"), level=9)
    encoded = base64.b64encode(compressed).decode("ascii")
    out_path.write_text(encoded, encoding="utf-8")
    return out_path

DEFAULT_TARGET_URL = "https://web.telegram.org/k/#@skystoreautobot"
LIMIT_KEYWORDS = (
    "batas harian",
    "limit harian",
    "sudah mencapai batas",
    "sudah limit",
    "maksimal 7",
    "7 kali",
    "7x",
    "coba lagi besok",
    "kuota habis",
    "stok habis",
    "stok kosong",
)


class LoginRequiredError(RuntimeError):
    pass


class DailyLimitFromBotError(RuntimeError):
    pass


def _is_login_screen(page: Page) -> bool:
    return bool(
        page.evaluate(
            """() => {
                const qr = document.querySelector('.qr-canvas, canvas.qr-canvas, .auth-pages');
                const tel = document.querySelector('input[type="tel"], .input-field-phone');
                const bodyText = (document.body?.innerText || '').toLowerCase();
                return Boolean(qr || tel || bodyText.includes('log in by qr code') || bodyText.includes('sign in to telegram'));
            }"""
        )
    )


def _is_chat_ready(page: Page) -> bool:
    return bool(
        page.evaluate(
            """() => {
                const input = document.querySelector('.input-message-input');
                const startBtn = document.querySelector('.chat-input-control-button');
                const chat = document.querySelector('.chat, .bubbles-group');
                return Boolean((input || startBtn) && chat);
            }"""
        )
    )


def _get_incoming_bubbles(page: Page) -> list[dict]:
    return page.evaluate(
        """() => {
            const bubbles = Array.from(document.querySelectorAll('.bubbles-group .bubble:not(.is-out)'));
            return bubbles.map((el) => {
                const mid = el.getAttribute('data-mid') || el.dataset.mid || '';
                const msgEl = el.querySelector('.message');
                const text = msgEl ? msgEl.innerText : el.innerText;
                const btns = Array.from(el.querySelectorAll('.reply-markup-button')).map((b, idx) => ({
                    idx,
                    text: (b.innerText || '').trim(),
                }));
                const hasDoc = Boolean(el.querySelector('.document, .document-container'));
                return { mid, text: (text || '').trim(), buttons: btns, hasDoc };
            });
        }"""
    )


def _click_latest_inline_button(page: Page, pattern: str) -> tuple[bool, str]:
    result = page.evaluate(
        """(pat) => {
            const re = new RegExp(pat, 'i');
            const bubbles = Array.from(document.querySelectorAll('.bubbles-group .bubble:not(.is-out)'));
            for (let i = bubbles.length - 1; i >= 0; i--) {
                const btns = Array.from(bubbles[i].querySelectorAll('.reply-markup-button'));
                for (const b of btns) {
                    const txt = (b.innerText || '').trim();
                    if (re.test(txt)) {
                        b.scrollIntoView({ block: 'center' });
                        b.click();
                        return { clicked: true, mid: bubbles[i].getAttribute('data-mid') || '', text: txt };
                    }
                }
            }
            return { clicked: false, mid: '', text: '' };
        }""",
        pattern,
    )
    return bool(result.get("clicked")), result.get("mid", "")


def _check_limit_message(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in LIMIT_KEYWORDS)


def _send_start_command(page: Page) -> None:
    clicked_start = page.evaluate(
        """() => {
            const btns = Array.from(document.querySelectorAll('.chat-input-control-button, button'));
            for (const b of btns) {
                const t = (b.innerText || '').trim().toUpperCase();
                if (t === 'START' || t === 'MULAI' || t === '/START') {
                    b.click();
                    return true;
                }
            }
            return false;
        }"""
    )
    if clicked_start:
        return

    input_box = page.locator(".input-message-input").first
    input_box.wait_for(state="visible", timeout=15000)
    input_box.click()
    input_box.fill("")
    input_box.type("/start", delay=30)
    page.keyboard.press("Enter")


def _wait_until(predicate: Callable[[], object], timeout: float = 20.0, interval: float = 0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return None


def _hydrate_storage_state(page: Page) -> None:
    if not STORAGE_STATE_FILE.exists() or HYDRATED_FLAG.exists():
        return
    state = json.loads(STORAGE_STATE_FILE.read_text(encoding="utf-8"))
    cookies = state.get("cookies") or []
    if cookies:
        try:
            page.context.add_cookies(cookies)
        except Exception:
            pass
    page.goto("https://web.telegram.org/k/", wait_until="domcontentloaded", timeout=60000)
    for orig in state.get("origins") or []:
        if "telegram.org" in orig.get("origin", ""):
            items = orig.get("localStorage") or []
            page.evaluate(
                """(entries) => {
                    for (const item of entries) {
                        localStorage.setItem(item.name, item.value);
                    }
                }""",
                items,
            )
    HYDRATED_FLAG.write_text("1", encoding="utf-8")
    page.goto("about:blank")

def _open_telegram_chat(page: Page, target_url: str, login_mode: bool = False) -> None:
    _hydrate_storage_state(page)
    page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
    # Wait up to 30s for either chat ready or login screen
    state = _wait_until(
        lambda: "chat" if _is_chat_ready(page) else ("login" if _is_login_screen(page) else None),
        timeout=30.0,
        interval=0.7,
    )

    if state == "login" or (state is None and _is_login_screen(page)):
        try:
            page.screenshot(path=str(QR_SCREENSHOT_PATH))
        except Exception:
            pass
        if not login_mode:
            raise LoginRequiredError(
                "Telegram Web belum login. Jalankan `python main.py --login` (atau kirim /qr ke bot) untuk scan QR sekali."
            )
        print("[LOGIN] Silakan scan QR Code atau login nomor HP di browser (maks 180 detik)...")
        logged_in = _wait_until(lambda: _is_chat_ready(page), timeout=180.0, interval=1.0)
        if not logged_in:
            raise LoginRequiredError("Login timeout setelah 180 detik.")
        # Re-open target bot URL once logged in to ensure chat is focused
        page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
        _wait_until(lambda: _is_chat_ready(page), timeout=30.0, interval=0.5)
        time.sleep(2.5)
    elif state is None:
        raise RuntimeError("Halaman Telegram Web K gagal dimuat (timeout menunggu chat/login).")

    # Verify target chat opened (if search needed, fallback)
    time.sleep(1.5)


def run_login_session() -> str:
    ensure_session_dir()
    target_url = os.getenv("TARGET_URL", DEFAULT_TARGET_URL)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            _open_telegram_chat(page, target_url, login_mode=True)
            print("[LOGIN] Telegram Web session tersimpan di tg_session/.")
            return "Login berhasil dan session tersimpan."
        finally:
            ctx.close()


def capture_login_qr() -> Path | None:
    ensure_session_dir()
    target_url = os.getenv("TARGET_URL", DEFAULT_TARGET_URL)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=True,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            _hydrate_storage_state(page)
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            _wait_until(lambda: _is_login_screen(page) or _is_chat_ready(page), timeout=25.0, interval=0.7)
            if _is_chat_ready(page):
                return None
            time.sleep(1.5)
            page.screenshot(path=str(QR_SCREENSHOT_PATH))
            return QR_SCREENSHOT_PATH
        finally:
            ctx.close()


def _extract_single_cycle(page: Page, attempt_num: int) -> tuple[list[str], str]:
    before_bubbles = _get_incoming_bubbles(page)
    before_count = len(before_bubbles)
    before_last_mid = before_bubbles[-1]["mid"] if before_bubbles else ""
    before_last_text = before_bubbles[-1]["text"] if before_bubbles else ""

    # Step 1: /start
    _send_start_command(page)

    def _find_garansi():
        bubbles = _get_incoming_bubbles(page)
        for b in reversed(bubbles):
            is_newer = (len(bubbles) > before_count) or (b["mid"] != before_last_mid) or (b["text"] != before_last_text)
            if not is_newer:
                continue
            if any(re.search(r"garansi\s*netflix", btn["text"], re.I) for btn in b["buttons"]):
                return b
        return None

    garansi_msg = _wait_until(_find_garansi, timeout=22.0, interval=0.5)
    if not garansi_msg:
        # Fallback: maybe button is already in the latest visible menu without new mid
        clicked, _ = _click_latest_inline_button(page, r"garansi\s*netflix")
        if not clicked:
            raise RuntimeError("Tombol 'Garansi Netflix' tidak muncul setelah /start.")
    else:
        time.sleep(random.uniform(0.8, 1.5))
        clicked, _ = _click_latest_inline_button(page, r"garansi\s*netflix")
        if not clicked:
            raise RuntimeError("Gagal klik tombol 'Garansi Netflix'.")

    snap_after_garansi = _get_incoming_bubbles(page)
    mid_snap = snap_after_garansi[-1]["mid"] if snap_after_garansi else ""
    txt_snap = snap_after_garansi[-1]["text"] if snap_after_garansi else ""
    cnt_snap = len(snap_after_garansi)

    # Step 2: Wait for 'Ganti Cookie NETFLIX15'
    def _find_ganti_cookie():
        bubbles = _get_incoming_bubbles(page)
        if not bubbles:
            return None
        latest = bubbles[-1]
        changed = (len(bubbles) > cnt_snap) or (latest["mid"] != mid_snap) or (latest["text"] != txt_snap)
        for b in reversed(bubbles[-3:]):
            if any(re.search(r"ganti\s*cookie\s*netflix\s*15|netflix\s*15", btn["text"], re.I) for btn in b["buttons"]):
                if changed or b["mid"] != before_last_mid:
                    return ("button", b)
        if changed and _check_limit_message(latest["text"]):
            return ("limit", latest)
        return None

    res_step2 = _wait_until(_find_ganti_cookie, timeout=22.0, interval=0.5)
    if res_step2 and res_step2[0] == "limit":
        raise DailyLimitFromBotError(res_step2[1]["text"])
    if not res_step2:
        clicked, _ = _click_latest_inline_button(page, r"ganti\s*cookie\s*netflix\s*15|netflix\s*15")
        if not clicked:
            raise RuntimeError("Tombol 'Ganti Cookie NETFLIX15' tidak ditemukan.")
    else:
        time.sleep(random.uniform(0.8, 1.5))
        clicked, _ = _click_latest_inline_button(page, r"ganti\s*cookie\s*netflix\s*15|netflix\s*15")
        if not clicked:
            raise RuntimeError("Gagal klik tombol 'Ganti Cookie NETFLIX15'.")

    snap_before_cookie = _get_incoming_bubbles(page)
    mid_cookie_snap = snap_before_cookie[-1]["mid"] if snap_before_cookie else ""
    txt_cookie_snap = snap_before_cookie[-1]["text"] if snap_before_cookie else ""
    cnt_cookie_snap = len(snap_before_cookie)

    # Step 3: Wait for cookie payload in reply
    def _find_cookie_reply():
        bubbles = _get_incoming_bubbles(page)
        if not bubbles:
            return None
        # Check last 2 bubbles in case bot sent menu + cookie message
        for b in reversed(bubbles[-2:]):
            cookies_found = db.parse_netflix_cookies(b["text"])
            changed = (len(bubbles) > cnt_cookie_snap) or (b["mid"] != mid_cookie_snap) or (b["text"] != txt_cookie_snap)
            if cookies_found and (changed or b["text"] != before_last_text):
                return ("ok", b["text"], cookies_found)
            if changed and _check_limit_message(b["text"]):
                return ("limit", b["text"], [])
        return None

    res_step3 = _wait_until(_find_cookie_reply, timeout=25.0, interval=0.6)
    if not res_step3:
        raise RuntimeError(f"Timeout menunggu balasan cookie NetflixId pada attempt #{attempt_num}.")
    if res_step3[0] == "limit":
        raise DailyLimitFromBotError(res_step3[1])

    return res_step3[2], res_step3[1]


def run_daily_extraction(
    progress_cb: Callable[[str], None] | None = None,
    headless: bool | None = None,
) -> dict:
    db.init_db()
    db.import_existing_cookies_txt()
    stats = db.get_daily_stats()
    remaining = stats["remaining"]

    if remaining <= 0:
        msg = f"Kuota harian sudah penuh ({stats['success_count']}/{stats['max_limit']}) untuk {stats['date']}."
        if progress_cb:
            progress_cb(msg)
        return {
            "date": stats["date"],
            "fetched_this_run": 0,
            "success_today": stats["success_count"],
            "max_limit": stats["max_limit"],
            "total_cookies": stats["total_cookies"],
            "stopped_reason": "daily_quota_full",
            "errors": [],
        }

    if headless is None:
        headless = os.getenv("HEADLESS", "true").lower() == "true"
    target_url = os.getenv("TARGET_URL", DEFAULT_TARGET_URL)
    ensure_session_dir()

    fetched_this_run = 0
    errors: list[str] = []
    stopped_reason = "completed"

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=headless,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            _open_telegram_chat(page, target_url, login_mode=not headless)

            for step in range(remaining):
                current_stats = db.get_daily_stats()
                attempt_num = current_stats["success_count"] + 1
                if progress_cb:
                    progress_cb(f"[{attempt_num}/{current_stats['max_limit']}] Mengambil cookie dari @skystoreautobot...")

                try:
                    found_cookies, raw_msg = _extract_single_cycle(page, attempt_num)
                    new_saved = 0
                    for c in found_cookies:
                        inserted, _ = db.save_cookie(c, raw_msg, attempt_num)
                        if inserted:
                            new_saved += 1
                    # Count 1 successful extraction cycle even if duplicate cookie returned, or count new_saved?
                    # Bot quota at @skystoreautobot counts each Ganti Cookie request (max 7x/day).
                    db.record_attempt(f"ok (+{new_saved} new)", success_increment=1)
                    db.sync_cookies_txt()
                    fetched_this_run += 1
                    if progress_cb:
                        progress_cb(
                            f"[{attempt_num}/{current_stats['max_limit']}] Berhasil ambil {len(found_cookies)} cookie ({new_saved} baru) & simpan ke DB + cookies.txt."
                        )
                except DailyLimitFromBotError as lim_err:
                    lim_txt = str(lim_err)
                    stopped_reason = f"bot_limit: {lim_txt[:120]}"
                    db.record_attempt(stopped_reason, success_increment=0)
                    errors.append(stopped_reason)
                    if progress_cb:
                        progress_cb(f"Bot membalas limit tercapai: {lim_txt[:160]}")
                    break
                except Exception as exc:
                    err_txt = str(exc)
                    db.record_attempt(f"error: {err_txt[:120]}", success_increment=0)
                    errors.append(err_txt)
                    if progress_cb:
                        progress_cb(f"Attempt #{attempt_num} gagal: {err_txt}")

                if step < remaining - 1:
                    time.sleep(random.uniform(3.0, 5.0))
        finally:
            ctx.close()

    total_in_txt = db.sync_cookies_txt()
    final_stats = db.get_daily_stats()
    return {
        "date": final_stats["date"],
        "fetched_this_run": fetched_this_run,
        "success_today": final_stats["success_count"],
        "max_limit": final_stats["max_limit"],
        "total_cookies": total_in_txt,
        "stopped_reason": stopped_reason,
        "errors": errors,
    }
