import random
import urllib.parse
from typing import Callable
from curl_cffi import requests as cf_requests

import db

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

IOSUI_TOKEN_URL = "https://ios.prod.ftl.netflix.com/iosui/user/15.48"
IOSUI_QUERY_PARAMS = {
    "appVersion": "15.48.1",
    "config": '{"gamesInTrailersEnabled":"false","isTrailersEvidenceEnabled":"false","cdsMyListSortEnabled":"true","kidsBillboardEnabled":"true","addHorizontalBoxArtToVideoSummariesEnabled":"false","skOverlayTestEnabled":"false","homeFeedTestTVMovieListsEnabled":"false","baselineOnIpadEnabled":"true","trailersVideoIdLoggingFixEnabled":"true","postPlayPreviewsEnabled":"false","bypassContextualAssetsEnabled":"false","roarEnabled":"false","useSeason1AltLabelEnabled":"false","disableCDSSearchPaginationSectionKinds":["searchVideoCarousel"],"cdsSearchHorizontalPaginationEnabled":"true","searchPreQueryGamesEnabled":"true","kidsMyListEnabled":"true","billboardEnabled":"true","useCDSGalleryEnabled":"true","contentWarningEnabled":"true","videosInPopularGamesEnabled":"true","avifFormatEnabled":"false","sharksEnabled":"true"}',
    "device_type": "NFAPPL-02-",
    "esn": "NFAPPL-02-IPHONE8%3D1-PXA-02026U9VV5O8AUKEAEO8PUJETCGDD4PQRI9DEB3MDLEMD0EACM4CS78LMD334MN3MQ3NMJ8SU9O9MVGS6BJCURM1PH1MUTGDPF4S4200",
    "idiom": "phone",
    "iosVersion": "15.8.5",
    "isTablet": "false",
    "languages": "en-US",
    "locale": "en-US",
    "maxDeviceWidth": "375",
    "model": "saget",
    "modelType": "IPHONE8-1",
    "odpAware": "true",
    "path": '["account","token","default"]',
    "pathFormat": "graph",
    "pixelDensity": "2.0",
    "progressive": "false",
    "responseFormat": "json",
}
IOSUI_HEADERS = {
    "User-Agent": "Argo/15.48.1 (iPhone; iOS 15.8.5; Scale/2.00)",
    "x-netflix.request.routing": '{"path":"/nq/mobile/nqios/~15.48.0/user","control_tag":"iosui_argo"}',
    "x-netflix.client.type": "argo",
    "x-netflix.client.appversion": "15.48.1",
    "x-netflix.context.ui-flavor": "argo",
    "x-netflix.context.app-version": "15.48.1",
    "x-netflix.context.form-factor": "phone",
    "x-netflix.context.os-version": "15.8.5",
    "x-netflix.context.locales": "en-US",
    "accept-language": "en-US;q=1",
}


def _normalize_cookie_header(cookie_str: str) -> str:
    cookie_str = cookie_str.strip()
    if cookie_str.startswith("NetflixId="):
        return cookie_str
    return f"NetflixId={cookie_str}"

def check_cookie_alive(cookie_str: str, timeout: int = 20) -> tuple[bool, str]:
    cookie_header = _normalize_cookie_header(cookie_str)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": cookie_header,
    }
    try:
        resp = cf_requests.get(
            "https://www.netflix.com/browse",
            headers=headers,
            impersonate="chrome",
            allow_redirects=True,
            timeout=timeout,
        )
        final_url = str(resp.url).lower()
        body = resp.text or ""

        if "/login" in final_url or "/signup" in final_url or "id_userLoginId" in body:
            return False, f"redirected_to_login ({resp.status_code})"

        if resp.status_code in (401, 403):
            return False, f"http_{resp.status_code}"

        logged_in_markers = (
            '"authURL"',
            '"userGuid"',
            '"memberContext"',
            "profilesGate",
            "manageProfiles",
            '"isKids"',
        )
        if resp.status_code == 200 and any(m in body for m in logged_in_markers):
            return True, "active"

        # Fallback check on YourAccount if /browse returned ambiguous page
        resp2 = cf_requests.get(
            "https://www.netflix.com/YourAccount",
            headers=headers,
            impersonate="chrome",
            allow_redirects=True,
            timeout=timeout,
        )
        url2 = str(resp2.url).lower()
        body2 = resp2.text or ""
        if "/login" in url2 or "id_userLoginId" in body2:
            return False, "youraccount_redirect_login"
        if resp2.status_code == 200 and any(m in body2 for m in logged_in_markers):
            return True, "active"

        return False, f"unauthenticated_or_unknown ({resp.status_code})"
    except Exception as exc:
        # Network glitch shouldn't falsely delete cookies
        raise RuntimeError(f"network_error: {exc}") from exc


def generate_nftoken(cookie_str: str, timeout: int = 25) -> str:
    raw_val = _normalize_cookie_header(cookie_str).split("NetflixId=", 1)[1].strip()
    candidates = []
    unquoted = urllib.parse.unquote(raw_val)
    if unquoted:
        candidates.append(unquoted)
    if raw_val and raw_val not in candidates:
        candidates.append(raw_val)

    last_err = "unknown error"
    saw_empty_token = False
    for val in candidates:
        headers = dict(IOSUI_HEADERS)
        headers["Cookie"] = f"NetflixId={val}"
        try:
            resp = cf_requests.get(
                IOSUI_TOKEN_URL,
                params=IOSUI_QUERY_PARAMS,
                headers=headers,
                timeout=timeout,
            )
            if resp.status_code in (401, 403):
                saw_empty_token = True
                last_err = f"HTTP {resp.status_code}"
                continue
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}"
                continue
            data = resp.json()
            token_data = (
                (((data.get("value") or {}).get("account") or {}).get("token") or {}).get("default")
                or {}
            )
            token = token_data.get("token")
            if token and isinstance(token, str):
                return token.strip()
            saw_empty_token = True
            last_err = "token kosong (cookie expired/invalid)"
        except Exception as exc:
            last_err = str(exc)

    if saw_empty_token:
        raise ValueError("COOKIE_DEAD")
    raise RuntimeError(f"Gagal generate nftoken: {last_err}")


def format_1click_links(nftoken: str) -> str:
    return (
        "— Link Login 1-Klik Baru:\n"
        "✅ PC / Laptop:\n"
        f"https://netflix.com/?nftoken={nftoken}\n\n"
        "✅ HP / Mobile:\n"
        f"https://www.netflix.com/unsupported?nftoken={nftoken}\n\n"
        "✅ TV / Smart TV:\n"
        f"https://www.netflix.com/tv9?nftoken={nftoken}\n\n"
        "✅ PENTING: Link Login di atas HANYA BERLAKU 1 JAM (60 menit)\n\n"
        "📦 Tips: Buka link di browser ponsel/PC langsung (copy paste link).\n"
        "Khusus HP: Hapus data/hapus cache aplikasi Netflix dulu | atau bisa uninstal terus instal lagi netflixnya, "
        "lalu buka dibrowser https://www.netflix.com/clearcookies agar bersih sebelum login."
    )

def check_all_db_cookies(progress_cb: Callable[[str], None] | None = None) -> dict:
    db.init_db()
    rows = db.get_all_cookies(newest_first=False)
    total = len(rows)
    alive_count = 0
    deleted_count = 0
    error_count = 0

    for idx, row in enumerate(rows, 1):
        cid = row["id"]
        cookie_val = row["netflix_id"]
        try:
            alive, reason = check_cookie_alive(cookie_val)
            if alive:
                db.mark_cookie_alive(cid)
                alive_count += 1
                if progress_cb:
                    progress_cb(f"[{idx}/{total}] ID #{cid} AKTIF")
            else:
                db.delete_cookie(cid)
                deleted_count += 1
                if progress_cb:
                    progress_cb(f"[{idx}/{total}] ID #{cid} MATI ({reason}) -> DIHAPUS")
        except Exception as exc:
            error_count += 1
            if progress_cb:
                progress_cb(f"[{idx}/{total}] ID #{cid} skip (error cek: {exc})")

    remaining_txt = db.sync_cookies_txt()
    return {
        "checked": total,
        "alive": alive_count,
        "deleted": deleted_count,
        "errors": error_count,
        "remaining": remaining_txt,
    }


def generate_login_links(cookie_id: int | None = None) -> tuple[dict, str]:
    db.init_db()
    rows = db.get_all_cookies(newest_first=True)
    if cookie_id is not None:
        rows = [r for r in rows if r["id"] == cookie_id]
    else:
        last_id = db.get_setting("last_generated_cookie_id")
        other_rows = [r for r in rows if str(r["id"]) != last_id]
        same_rows = [r for r in rows if str(r["id"]) == last_id]
        random.shuffle(other_rows)
        rows = other_rows + same_rows

    if not rows:
        raise RuntimeError("Tidak ada cookies di database. Jalankan /run dulu untuk ambil cookies.")

    for row in rows:
        cid = row["id"]
        cookie_val = row["netflix_id"]
        try:
            alive, reason = check_cookie_alive(cookie_val)
        except Exception as exc:
            # Network error during check -> still try generate_nftoken
            alive, reason = True, f"skip_check:{exc}"

        if not alive:
            db.delete_cookie(cid)
            db.sync_cookies_txt()
            continue

        try:
            token = generate_nftoken(cookie_val)
            db.mark_cookie_alive(cid)
            db.set_setting("last_generated_cookie_id", str(cid))
            return row, format_1click_links(token)
        except ValueError as dead_err:
            if "COOKIE_DEAD" in str(dead_err):
                db.delete_cookie(cid)
                db.sync_cookies_txt()
                continue
            raise

    raise RuntimeError("Semua cookies di database sudah mati (otomatis terhapus). Ambil ulang via /run.")
