import json
import os
import re
from typing import Callable

from curl_cffi import requests as cf_requests

import db

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

CREATE_TOKEN_PERSISTED_IDS = [
    # Standard CreateAutoLoginToken persistedQuery IDs used by Netflix web/mobile clients
    "b62b8868-b95e-4e92-a61e-6c97f9a3e24e",
    "07817761-3192-4888-908a-b88f5070e1d6",
]

GRAPHQL_ENDPOINTS = [
    "https://ios.prod.ftl.netflix.com/graphql",
    "https://web.prod.cloud.netflix.com/graphql",
    "https://www.netflix.com/graphql",
]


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


def generate_nftoken(cookie_str: str, timeout: int = 20) -> str:
    cookie_header = _normalize_cookie_header(cookie_str)
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Origin": "https://www.netflix.com",
        "Referer": "https://www.netflix.com/browse",
        "Cookie": cookie_header,
    }

    last_err = "unknown error"
    for endpoint in GRAPHQL_ENDPOINTS:
        for pq_id in CREATE_TOKEN_PERSISTED_IDS:
            payload = {
                "operationName": "CreateAutoLoginToken",
                "variables": {"scope": "WEBVIEW_MOBILE_STREAMING"},
                "extensions": {
                    "persistedQuery": {
                        "version": 102,
                        "id": pq_id,
                    }
                },
            }
            try:
                resp = cf_requests.post(
                    endpoint,
                    headers=headers,
                    data=json.dumps(payload),
                    impersonate="chrome",
                    timeout=timeout,
                )
                if resp.status_code != 200:
                    last_err = f"{endpoint} HTTP {resp.status_code}"
                    continue
                data = resp.json()
                token = (data.get("data") or {}).get("createAutoLoginToken")
                if token and isinstance(token, str):
                    return token.strip()
                errors = data.get("errors") or []
                if errors:
                    err_msg = str(errors)
                    last_err = err_msg
                    if "UNAUTHENTICATED" in err_msg or "not logged in" in err_msg.lower():
                        raise ValueError("COOKIE_DEAD")
            except ValueError:
                raise
            except Exception as exc:
                last_err = str(exc)

    # Fallback: try direct GraphQL query text if persistedQuery ID rotated
    fallback_payload = {
        "operationName": "CreateAutoLoginToken",
        "variables": {"scope": "WEBVIEW_MOBILE_STREAMING"},
        "query": "mutation CreateAutoLoginToken($scope: AutoLoginTokenScope!) { createAutoLoginToken(scope: $scope) }",
    }
    for endpoint in GRAPHQL_ENDPOINTS:
        try:
            resp = cf_requests.post(
                endpoint,
                headers=headers,
                data=json.dumps(fallback_payload),
                impersonate="chrome",
                timeout=timeout,
            )
            if resp.status_code == 200:
                data = resp.json()
                token = (data.get("data") or {}).get("createAutoLoginToken")
                if token and isinstance(token, str):
                    return token.strip()
                if "UNAUTHENTICATED" in str(data.get("errors") or ""):
                    raise ValueError("COOKIE_DEAD")
        except ValueError:
            raise
        except Exception as exc:
            last_err = str(exc)

    raise RuntimeError(f"Gagal generate nftoken: {last_err}")


def format_1click_links(nftoken: str) -> str:
    return (
        "— Link Login 1-Klik Baru:\n"
        "✅ PC / Laptop:\n"
        f"https://netflix.com/?nftoken={nftoken}\n\n"
        "✅ HP / Mobile:\n"
        f"https://www.netflix.com/unsupported?nftoken={nftoken}\n\n"
        "✅ TV / Smart TV:\n"
        f"https://www.netflix.com/tv9?nftoken={nftoken}"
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
            return row, format_1click_links(token)
        except ValueError as dead_err:
            if "COOKIE_DEAD" in str(dead_err):
                db.delete_cookie(cid)
                db.sync_cookies_txt()
                continue
            raise

    raise RuntimeError("Semua cookies di database sudah mati (otomatis terhapus). Ambil ulang via /run.")
