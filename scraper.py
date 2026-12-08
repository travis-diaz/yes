import base64
import contextlib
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
CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--no-first-run",
    "--mute-audio",
    "--disable-blink-features=AutomationControlled",
]
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def ensure_session_dir() -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    if (SESSION_DIR / "Default").exists():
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
    "batas pergantian",
    "maksimal pergantian",
    "melebihi batas",
    "sudah limit",
    "limit tercapai",
    "coba lagi besok",
    "kuota habis",
    "stok habis",
    "stok kosong",
    "habis hari ini",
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
                const chat = document.querySelector('.chat.active');
                if (!chat) return false;
                const input = chat.querySelector('.input-message-input');
                const inputVis = Boolean(input && input.offsetParent !== null);
                const startBtns = Array.from(chat.querySelectorAll('.chat-input-control-button'));
                const startVis = startBtns.some(b => {
                    if (b.classList.contains('hide') || b.offsetParent === null) return false;
                    const t = (b.innerText || '').trim().toUpperCase();
                    return t === 'START' || t === 'MULAI' || t === '/START';
                });
                return inputVis || startVis;
            }"""
        )
    )

def _is_chatlist_ready(page: Page) -> bool:
    return bool(
        page.evaluate(
            """() => {
                return Boolean(document.querySelector('#column-left .chatlist, .chatlist-chat, .input-search-input'));
            }"""
        )
    )

def _get_incoming_bubbles(page: Page) -> list[dict]:
    return page.evaluate(
        """() => {
            const bubbles = Array.from(document.querySelectorAll('.chat.active .bubbles-group .bubble:not(.is-out), .bubbles-group .bubble:not(.is-out)'));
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


def _click_inline_button(page: Page, target_mid: str, pattern: str) -> None:
    regex = re.compile(pattern, re.I)
    if target_mid:
        loc = page.locator(f'.chat.active .bubble[data-mid="{target_mid}"] .reply-markup-button').filter(has_text=regex).first
        if loc.count() == 0:
            loc = page.locator(f'.bubble[data-mid="{target_mid}"] .reply-markup-button').filter(has_text=regex).first
    else:
        loc = page.locator(".chat.active .bubbles-group .bubble:not(.is-out) .reply-markup-button").filter(has_text=regex).last
    loc.wait_for(state="visible", timeout=20000)
    loc.evaluate("el => el.scrollIntoView({ block: 'center', inline: 'nearest' })")
    time.sleep(0.35)
    try:
        loc.click(force=True, timeout=10000)
    except Exception:
        loc.evaluate("el => el.click()")


def _dom_click_inline_button(page: Page, target_mid: str, pattern: str) -> bool:
    return bool(
        page.evaluate(
            """([mid, pat]) => {
                const re = new RegExp(pat, 'i');
                const scope = mid
                    ? document.querySelector(`.chat.active .bubble[data-mid="${mid}"], .bubble[data-mid="${mid}"]`)
                    : document.querySelector('.chat.active');
                if (!scope) return false;
                const btns = Array.from(scope.querySelectorAll('.reply-markup-button'));
                for (let i = btns.length - 1; i >= 0; i--) {
                    if (re.test((btns[i].innerText || '').trim())) {
                        btns[i].scrollIntoView({ block: 'center' });
                        btns[i].click();
                        return true;
                    }
                }
                return false;
            }""",
            [target_mid, pattern],
        )
    )


def _get_max_bubble_mid(page: Page) -> int:
    val = page.evaluate(
        """() => {
            const all = Array.from(document.querySelectorAll('.chat.active .bubbles-group .bubble, .bubbles-group .bubble'));
            let mx = 0;
            for (const el of all) {
                const m = parseInt(el.getAttribute('data-mid') || '0', 10);
                if (m > mx && m < 1000000000) mx = m;
            }
            return mx;
        }"""
    )
    return int(val or 0)
def _get_popup_or_toast_text(page: Page) -> str:
    return (
        page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('.toast, .popup-confirmation .popup-description, .popup .popup-body, .popup-text'));
                for (const el of els) {
                    if (el.offsetParent !== null || el.classList.contains('toast')) {
                        const t = (el.innerText || '').trim();
                        if (t) return t;
                    }
                }
                return '';
            }"""
        )
        or ""
    )


def _mid_num(mid: str) -> int:
    try:
        return int(mid)
    except (TypeError, ValueError):
        return 0


def _check_limit_message(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in LIMIT_KEYWORDS)


def _send_start_command(page: Page) -> None:
    clicked_start = page.evaluate(
        """() => {
            const btns = Array.from(document.querySelectorAll('.chat.active .chat-input-control-button, .chat-input-control-button'));
            for (const b of btns) {
                if (b.classList.contains('hide') || b.offsetParent === null) continue;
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

    input_box = page.locator(".chat.active .input-message-input").first
    input_box.wait_for(state="visible", timeout=25000)
    input_box.click()
    input_box.fill("/start")
    page.keyboard.press("Enter")
def _wait_until(predicate: Callable[[], object], timeout: float = 20.0, interval: float = 0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return None


@contextlib.contextmanager
def _open_browser_context(p, headless: bool):
    ensure_session_dir()
    has_native_profile = (SESSION_DIR / "Default").exists()
    if STORAGE_STATE_FILE.exists() and not has_native_profile:
        browser = p.chromium.launch(
            headless=headless,
            args=CHROMIUM_ARGS,
        )
        ctx = browser.new_context(
            storage_state=str(STORAGE_STATE_FILE),
            viewport={"width": 1280, "height": 900},
            user_agent=BROWSER_USER_AGENT,
        )
        try:
            yield ctx
        finally:
            ctx.close()
            browser.close()
    else:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=headless,
            viewport={"width": 1280, "height": 900},
            user_agent=BROWSER_USER_AGENT,
            args=CHROMIUM_ARGS,
        )
        try:
            yield ctx
        finally:
            ctx.close()


def _open_telegram_chat(
    page: Page,
    target_url: str,
    login_mode: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> None:
    if progress_cb:
        progress_cb("[BROWSER] Membuka halaman Telegram Web K...")
    page.goto(target_url, wait_until="domcontentloaded", timeout=90000)
    if progress_cb:
        progress_cb("[BROWSER] Menunggu SPA & session Telegram siap...")
    state = _wait_until(
        lambda: (
            "chat"
            if _is_chat_ready(page)
            else ("login" if _is_login_screen(page) else ("chatlist" if _is_chatlist_ready(page) else None))
        ),
        timeout=65.0,
        interval=0.8,
    )
    if state == "chatlist":
        # Logged in, give SPA a moment or re-navigate to bot hash route
        if not _wait_until(lambda: _is_chat_ready(page), timeout=12.0, interval=0.6):
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            if not _wait_until(lambda: _is_chat_ready(page), timeout=20.0, interval=0.6):
                # Search bot username fallback
                try:
                    search = page.locator(".input-search-input").first
                    search.click(timeout=5000)
                    search.fill("skystoreautobot")
                    time.sleep(2.5)
                    page.locator(".search-group-contacts .chatlist-chat, .chatlist-chat").first.click(timeout=8000)
                    _wait_until(lambda: _is_chat_ready(page), timeout=15.0, interval=0.5)
                except Exception:
                    pass
        state = "chat" if _is_chat_ready(page) else state

    if state == "login" or (state is None and _is_login_screen(page)):
        try:
            page.screenshot(path=str(QR_SCREENSHOT_PATH))
        except Exception:
            pass
        if not login_mode:
            raise LoginRequiredError(
                "Telegram Web belum login. Jalankan `python main.py --login` lalu `python main.py --export-session`."
            )
        print("[LOGIN] Silakan scan QR Code atau login nomor HP di browser (maks 180 detik)...")
        logged_in = _wait_until(lambda: _is_chat_ready(page), timeout=180.0, interval=1.0)
        if not logged_in:
            raise LoginRequiredError("Login timeout setelah 180 detik.")
        page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
        _wait_until(lambda: _is_chat_ready(page), timeout=30.0, interval=0.5)
        time.sleep(2.5)
    elif state != "chat":
        try:
            page.screenshot(path=str(QR_SCREENSHOT_PATH))
        except Exception:
            pass
        diag = page.evaluate(
            "() => ({url: location.href, title: document.title, text: (document.body?.innerText || '').slice(0, 160)})"
        )
        raise RuntimeError(f"Halaman Telegram Web K gagal dimuat (timeout menunggu chat/login): {diag}")
    _wait_until(lambda: _get_max_bubble_mid(page) > 0, timeout=8.0, interval=0.5)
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
    target_url = os.getenv("TARGET_URL", DEFAULT_TARGET_URL)
    with sync_playwright() as p:
        with _open_browser_context(p, headless=True) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            _wait_until(lambda: _is_login_screen(page) or _is_chat_ready(page), timeout=25.0, interval=0.7)
            if _is_chat_ready(page):
                return None
            time.sleep(1.5)
            page.screenshot(path=str(QR_SCREENSHOT_PATH))
            return QR_SCREENSHOT_PATH

def _extract_single_cycle(
    page: Page,
    attempt_num: int,
    step_cb: Callable[[str], None] | None = None,
) -> tuple[list[str], str]:
    before_max_mid = _get_max_bubble_mid(page)

    # Step 1: /start
    if step_cb:
        step_cb(f"[{attempt_num}] Mengirim /start...")
    _send_start_command(page)

    # Wait for outgoing /start bubble mid to settle so we only match replies strictly newer than it
    def _get_sent_start_mid():
        val = page.evaluate(
            """(prevMax) => {
                const outs = Array.from(document.querySelectorAll('.chat.active .bubble.is-out, .bubble.is-out'));
                for (let i = outs.length - 1; i >= 0; i--) {
                    const m = parseInt(outs[i].getAttribute('data-mid') || '0', 10);
                    if (m > prevMax && m < 1000000000 && (outs[i].innerText || '').includes('/start')) {
                        return m;
                    }
                }
                return 0;
            }""",
            before_max_mid,
        )
        return int(val or 0)

    sent_mid = _wait_until(_get_sent_start_mid, timeout=10.0, interval=0.4) or before_max_mid
    reply_floor_mid = max(before_max_mid, sent_mid)

    def _find_garansi():
        bubbles = _get_incoming_bubbles(page)
        for b in reversed(bubbles):
            m_num = _mid_num(b["mid"])
            if m_num <= reply_floor_mid or m_num >= 1000000000:
                continue
            if any(re.search(r"garansi\s*netflix", btn["text"], re.I) for btn in b["buttons"]):
                return b
        return None

    garansi_msg = _wait_until(_find_garansi, timeout=30.0, interval=0.5)
    if not garansi_msg:
        raise RuntimeError("Tombol 'Garansi Netflix' tidak muncul setelah /start.")

    menu_mid = garansi_msg["mid"]
    menu_text_before = garansi_msg["text"]
    time.sleep(random.uniform(0.7, 1.2))
    if step_cb:
        step_cb(f"[{attempt_num}] Klik tombol Garansi Netflix (mid={menu_mid})...")
    _click_inline_button(page, menu_mid, r"garansi\s*netflix")

    # Step 2: Wait for 'Ganti Cookie NETFLIX15' on menu_mid (edited in-place) or newer bubble
    def _find_ganti_cookie():
        bubbles = _get_incoming_bubbles(page)
        for b in reversed(bubbles):
            m_num = _mid_num(b["mid"])
            if m_num < _mid_num(menu_mid) or m_num >= 1000000000:
                continue
            if any(re.search(r"ganti\s*cookie\s*netflix\s*15|netflix\s*15", btn["text"], re.I) for btn in b["buttons"]):
                return ("button", b)
            is_edited_or_new = (m_num > _mid_num(menu_mid)) or (b["text"] != menu_text_before)
            if is_edited_or_new and _check_limit_message(b["text"]):
                return ("limit", b)
        return None

    res_step2 = _wait_until(_find_ganti_cookie, timeout=8.0, interval=0.5)
    if not res_step2:
        # Retry click via DOM in case Playwright click hit ripple/overlay
        _dom_click_inline_button(page, menu_mid, r"garansi\s*netflix")
        res_step2 = _wait_until(_find_ganti_cookie, timeout=28.0, interval=0.6)
    if not res_step2:
        raise RuntimeError("Tombol 'Ganti Cookie NETFLIX15' tidak muncul setelah klik Garansi Netflix.")
    if res_step2[0] == "limit":
        raise DailyLimitFromBotError(res_step2[1]["text"])

    target_msg = res_step2[1]
    target_mid = target_msg["mid"]
    snap_text = target_msg["text"]
    snap_max_mid = max((_mid_num(b["mid"]) for b in _get_incoming_bubbles(page) if _mid_num(b["mid"]) < 1000000000), default=_mid_num(target_mid))

    time.sleep(random.uniform(0.7, 1.2))
    if step_cb:
        step_cb(f"[{attempt_num}] Klik tombol Ganti Cookie NETFLIX15 (mid={target_mid})...")
    _click_inline_button(page, target_mid, r"ganti\s*cookie\s*netflix\s*15|netflix\s*15")

    def _find_cookie_reply():
        toast = _get_popup_or_toast_text(page)
        if toast and (_check_limit_message(toast) or "ganti" in toast.lower() or "cookie" in toast.lower()):
            if _check_limit_message(toast):
                return ("limit", toast, [])
        bubbles = _get_incoming_bubbles(page)
        for b in reversed(bubbles):
            m_num = _mid_num(b["mid"])
            if m_num < _mid_num(target_mid) or m_num >= 1000000000:
                continue
            changed = (m_num > snap_max_mid) or (b["mid"] == target_mid and b["text"] != snap_text)
            if not changed:
                continue
            cookies_found = db.parse_netflix_cookies(b["text"])
            if cookies_found:
                return ("ok", b["text"], cookies_found)
            if _check_limit_message(b["text"]):
                return ("limit", b["text"], [])
        return None

    res_step3 = _wait_until(_find_cookie_reply, timeout=8.0, interval=0.5)
    if not res_step3:
        _dom_click_inline_button(page, target_mid, r"ganti\s*cookie\s*netflix\s*15|netflix\s*15")
        res_step3 = _wait_until(_find_cookie_reply, timeout=28.0, interval=0.6)
    if not res_step3:
        toast = _get_popup_or_toast_text(page)
        raise RuntimeError(f"Timeout menunggu balasan cookie NetflixId pada attempt #{attempt_num}. popup={toast!r}")
    if res_step3[0] == "limit":
        raise DailyLimitFromBotError(res_step3[1])

    return res_step3[2], res_step3[1]


def _build_telethon_session_string() -> str | None:
    try:
        from telethon.crypto import AuthKey
        from telethon.sessions import StringSession
    except Exception:
        return None

    state = None
    b64_data = os.getenv("TG_SESSION_B64", "").strip()
    if b64_data:
        try:
            raw = base64.b64decode(b64_data)
            if raw[:2] != b"PK":
                try:
                    json_bytes = zlib.decompress(raw)
                except zlib.error:
                    json_bytes = raw
                state = json.loads(json_bytes.decode("utf-8"))
        except Exception:
            state = None

    if state is None:
        ensure_session_dir()
        if not STORAGE_STATE_FILE.exists():
            return None
        try:
            state = json.loads(STORAGE_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return None

    try:
        for orig in state.get("origins") or []:
            if "telegram.org" not in orig.get("origin", ""):
                continue
            for item in orig.get("localStorage") or []:
                if item.get("name") == "account1":
                    acc = json.loads(item["value"])
                    break
        if not isinstance(acc, dict) or not acc.get("dcId"):
            return None
        dc_id = int(acc["dcId"])
        key_hex = acc.get(f"dc{dc_id}_auth_key")
        if not key_hex:
            return None
        dc_ips = {
            1: ("149.154.175.53", 443),
            2: ("149.154.167.51", 443),
            3: ("149.154.175.100", 443),
            4: ("149.154.167.91", 443),
            5: ("91.108.56.130", 443),
        }
        ip, port = dc_ips.get(dc_id, ("91.108.56.130", 443))
        sess = StringSession()
        sess.set_dc(dc_id, ip, port)
        sess.auth_key = AuthKey(bytes.fromhex(key_hex))
        return sess.save()
    except Exception:
        return None


def _extract_bot_username(target_url: str) -> str:
    m = re.search(r"@([A-Za-z0-9_]+)", target_url)
    if m:
        return m.group(1)
    return "skystoreautobot"


def _try_run_telethon_extraction(
    target_url: str,
    remaining: int,
    progress_cb: Callable[[str], None] | None = None,
) -> dict | None:
    str_sess = _build_telethon_session_string()
    if not str_sess:
        return None

    import asyncio
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    bot_username = _extract_bot_username(target_url)

    async def _run_async() -> dict | None:
        if progress_cb:
            progress_cb("[MTPROTO] Menghubungkan ke Telegram...")
        client = TelegramClient(StringSession(str_sess), 2496, "8da85b0d5bfe62527e5b244c209159c3")
        await client.connect()
        try:
            if not await client.is_user_authorized():
                return None
            entity = await client.get_entity(bot_username)
            if progress_cb:
                progress_cb(f"[MTPROTO] Terhubung ke @{bot_username}!")

            fetched_this_run = 0
            errors: list[str] = []
            stopped_reason = "completed"
            consecutive_errors = 0

            for step in range(remaining):
                current_stats = db.get_daily_stats()
                attempt_num = current_stats["success_count"] + 1
                if progress_cb:
                    progress_cb(f"[{attempt_num}/{current_stats['max_limit']}] Mengirim /start ke @{bot_username}...")

                try:
                    sent = await client.send_message(entity, "/start")
                    menu_msg = None
                    for _ in range(40):
                        await asyncio.sleep(0.6)
                        msgs = await client.get_messages(entity, limit=5)
                        for m in msgs:
                            if not m.out and m.id > sent.id and m.buttons:
                                if any(re.search(r"garansi\s*netflix", b.text, re.I) for r in m.buttons for b in r):
                                    menu_msg = m
                                    break
                        if menu_msg:
                            break
                    if not menu_msg:
                        raise RuntimeError("Tombol 'Garansi Netflix' tidak muncul setelah /start.")

                    if progress_cb:
                        progress_cb(f"[{attempt_num}/{current_stats['max_limit']}] Klik Garansi Netflix...")
                    garansi_btn = next(
                        b for r in menu_msg.buttons for b in r if re.search(r"garansi\s*netflix", b.text, re.I)
                    )
                    cb_res1 = await menu_msg.click(text=garansi_btn.text)
                    cb_txt1 = getattr(cb_res1, "message", None) or ""
                    if cb_txt1 and _check_limit_message(cb_txt1):
                        raise DailyLimitFromBotError(cb_txt1)

                    ganti_msg = None
                    for _ in range(40):
                        await asyncio.sleep(0.6)
                        msgs = await client.get_messages(entity, limit=6)
                        for m in msgs:
                            if not m.out and m.id >= menu_msg.id:
                                if m.buttons and any(
                                    re.search(r"ganti\s*cookie\s*netflix\s*15|netflix\s*15", b.text, re.I)
                                    for r in m.buttons
                                    for b in r
                                ):
                                    ganti_msg = m
                                    break
                                if m.id > menu_msg.id and _check_limit_message(m.raw_text or ""):
                                    raise DailyLimitFromBotError(m.raw_text or "")
                        if ganti_msg:
                            break
                    if not ganti_msg:
                        raise RuntimeError("Tombol 'Ganti Cookie NETFLIX15' tidak muncul.")

                    latest_before_click = (await client.get_messages(entity, limit=1))[0].id
                    snap_text = ganti_msg.raw_text or ""

                    if progress_cb:
                        progress_cb(f"[{attempt_num}/{current_stats['max_limit']}] Klik Ganti Cookie NETFLIX15...")
                    ganti_btn = next(
                        b
                        for r in ganti_msg.buttons
                        for b in r
                        if re.search(r"ganti\s*cookie\s*netflix\s*15|netflix\s*15", b.text, re.I)
                    )
                    cb_res2 = await ganti_msg.click(text=ganti_btn.text)
                    cb_txt2 = getattr(cb_res2, "message", None) or ""
                    if cb_txt2 and _check_limit_message(cb_txt2):
                        raise DailyLimitFromBotError(cb_txt2)

                    found_cookies: list[str] = []
                    raw_reply = ""
                    for _ in range(50):
                        await asyncio.sleep(0.7)
                        msgs = await client.get_messages(entity, limit=6)
                        for m in msgs:
                            if m.out or m.id < ganti_msg.id:
                                continue
                            changed = (m.id > latest_before_click) or (m.id == ganti_msg.id and (m.raw_text or "") != snap_text)
                            if not changed:
                                continue
                            txt = m.raw_text or ""
                            parsed = db.parse_netflix_cookies(txt)
                            if parsed:
                                found_cookies = parsed
                                raw_reply = txt
                                break
                            if _check_limit_message(txt):
                                raise DailyLimitFromBotError(txt)
                        if found_cookies:
                            break

                    if not found_cookies:
                        raise RuntimeError(f"Timeout menunggu balasan cookie NetflixId pada attempt #{attempt_num}.")

                    new_saved = 0
                    for c in found_cookies:
                        inserted, _ = db.save_cookie(c, raw_reply, attempt_num)
                        if inserted:
                            new_saved += 1
                    db.record_attempt(f"ok (+{new_saved} new)", success_increment=1)
                    db.sync_cookies_txt()
                    fetched_this_run += 1
                    consecutive_errors = 0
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
                    consecutive_errors += 1
                    if progress_cb:
                        progress_cb(f"Attempt #{attempt_num} gagal: {err_txt}")
                    if consecutive_errors >= 2:
                        stopped_reason = f"aborted_after_errors: {err_txt[:120]}"
                        break

                if step < remaining - 1:
                    await asyncio.sleep(random.uniform(2.0, 3.5))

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
        finally:
            await client.disconnect()

    return asyncio.run(_run_async())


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

    telethon_result = _try_run_telethon_extraction(target_url, remaining, progress_cb=progress_cb)
    if telethon_result is not None:
        return telethon_result

    fetched_this_run = 0
    errors: list[str] = []
    stopped_reason = "completed"
    consecutive_errors = 0
    if progress_cb:
        progress_cb("[BROWSER] Memulai Chromium headless...")
    with sync_playwright() as p:
        with _open_browser_context(p, headless=headless) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if headless:
                def _route_block(route):
                    try:
                        if route.request.resource_type in ("image", "media", "font"):
                            route.abort()
                        else:
                            route.continue_()
                    except Exception:
                        pass

                page.route("**/*", _route_block)
            _open_telegram_chat(page, target_url, login_mode=not headless, progress_cb=progress_cb)
            if progress_cb:
                progress_cb("[BROWSER] Chat @skystoreautobot siap!")
            for step in range(remaining):
                current_stats = db.get_daily_stats()
                attempt_num = current_stats["success_count"] + 1
                if progress_cb:
                    progress_cb(f"[{attempt_num}/{current_stats['max_limit']}] Mengambil cookie dari @skystoreautobot...")

                try:
                    found_cookies, raw_msg = _extract_single_cycle(page, attempt_num, step_cb=progress_cb)
                    new_saved = 0
                    for c in found_cookies:
                        inserted, _ = db.save_cookie(c, raw_msg, attempt_num)
                        if inserted:
                            new_saved += 1
                    db.record_attempt(f"ok (+{new_saved} new)", success_increment=1)
                    db.sync_cookies_txt()
                    fetched_this_run += 1
                    consecutive_errors = 0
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
                    consecutive_errors += 1
                    if progress_cb:
                        progress_cb(f"Attempt #{attempt_num} gagal: {err_txt}")
                    if consecutive_errors >= 2:
                        stopped_reason = f"aborted_after_errors: {err_txt[:120]}"
                        break

                if step < remaining - 1:
                    time.sleep(random.uniform(3.0, 5.0))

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
