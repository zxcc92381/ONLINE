import os
import sys

# Suppress ONNX Runtime graphics warnings before importing ddddocr
os.environ["ORT_LOGGING_LEVEL"] = "3"

import base64
import hashlib
import html
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Dict, List, Optional, Tuple

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageEnhance, ImageOps
from playwright.sync_api import Browser, Page, sync_playwright

# Pillow >= 10 compatibility patch for ddddocr
if not hasattr(Image, "ANTIALIAS"):
    Image.ANTIALIAS = Image.Resampling.LANCZOS

# Allow running both as `python bot_sync/run_task.py` and `python -m bot_sync.run_task`
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from vless_proxy import DEFAULT_VLESS_URI, VlessSystemProxy

# ==================== Centralized Configuration ====================
RELAY_URL = os.environ.get("RELAY_URL", "https://relay.litebase.ir/lemeonline/?action=export").strip()
RELAY_SECRET = os.environ.get("RELAY_SECRET", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
VLESS_URI = os.environ.get("VLESS_URI", DEFAULT_VLESS_URI).strip()

LOGIN_URL = "https://lemehost.com/site/login"

# Extension & retry settings (override via env vars if needed)
MIN_SAFE_MINUTES = int(os.environ.get("MIN_SAFE_MINUTES", "29"))
MAX_LOGIN_ATTEMPTS = int(os.environ.get("MAX_LOGIN_ATTEMPTS", "3"))
LOGIN_CAPTCHA_TIMEOUT_SEC = int(os.environ.get("LOGIN_CAPTCHA_TIMEOUT_SEC", "150"))
MAX_EXTEND_ATTEMPTS = int(os.environ.get("MAX_EXTEND_ATTEMPTS", "25"))
MAX_EXTEND_DURATION_SEC = int(os.environ.get("MAX_EXTEND_DURATION_SEC", "240"))

# LemeHost DOM selectors (carried from your existing script; adjust here if site markup changes)
SELECTORS = {
    "login_user": [
        '#loginform-username',
        '#loginform-email',
        'input[name="LoginForm[username]"]',
        'input[name="LoginForm[email]"]',
        'input[name*="login"]',
        'input[name*="username"]',
        'input[type="email"]',
        'form input[type="text"]',
    ],
    "login_pass": [
        '#loginform-password',
        'input[name="LoginForm[password]"]',
        'input[name*="password"]',
        'input[type="password"]',
    ],
    "login_captcha_img": [
        '#loginform-captcha-image',
        'img[src*="captcha"]',
    ],
    "login_captcha_input": [
        '#loginform-verifycode',
        '#loginform-captcha',
        'input[name*="verifyCode"]',
        'input[name*="captcha"]',
    ],
    "login_submit": [
        'form button[type="submit"]',
        'button[name="login-button"]',
        'input[type="submit"]',
    ],
    "countdown": [
        '#countdown-free-plan',
        '#countdown',
        '[data-timestamp]',
    ],
    "extend_captcha_img": [
        '#extendfreeplanform-captcha-image',
        'form img[src*="captcha"]',
        'img[src*="captcha"]',
    ],
    "extend_captcha_input": [
        '#extendfreeplanform-captcha',
        'form input[name*="captcha"]',
        'input[name*="captcha"]',
    ],
    "extend_submit": [
        'form:has(#extendfreeplanform-captcha) button[type="submit"]',
        'button:has-text("Extend time")',
        'button[type="submit"]:has-text("Extend")',
        'form[action*="extend"] button[type="submit"]',
        'button[type="submit"]',
    ],
    "error_banner": [
        '.help-block-error:not(:empty)',
        '.invalid-feedback:not(:empty)',
        '.alert-danger',
        '.has-error .help-block',
    ],
    "server_status": [
        '[data-put="status"]',
    ],
    "server_start_btn": [
        'button[data-state="start"]',
    ],
}
# ===================================================================


def log(tag: str, msg: str):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [{tag}] {msg}", flush=True)


def init_ocr_engines() -> List[Tuple[str, object]]:
    engines: List[Tuple[str, object]] = []
    try:
        import ddddocr

        try:
            engines.append(("default", ddddocr.DdddOcr(show_ad=False)))
        except Exception as exc:
            log("OCR-WARN", f"Failed to initialize default ddddocr model: {exc}")

        try:
            engines.append(("beta", ddddocr.DdddOcr(show_ad=False, beta=True)))
        except Exception:
            pass
    except Exception as exc:
        log("OCR-ERROR", f"Failed to import ddddocr: {exc}")
    return engines


OCR_ENGINES = init_ocr_engines()


def tg_escape(value: object) -> str:
    return html.escape(str(value), quote=False)


def send_telegram(text_html: str):
    plain_log = re.sub(r"<[^>]+>", "", text_html)
    log("NOTIFY", plain_log)
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("TG-WARN", "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode(
        {"chat_id": TELEGRAM_CHAT_ID, "text": text_html, "parse_mode": "HTML"}
    ).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=payload)
        with urllib.request.urlopen(req, timeout=15):
            pass
    except Exception as exc:
        log("TG-ERROR", f"Failed to send Telegram message: {exc}")


def send_telegram_photo(image_bytes: bytes, caption: str = ""):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    boundary = uuid.uuid4().hex
    body = bytearray()
    body.extend(
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{TELEGRAM_CHAT_ID}\r\n'.encode(
            "utf-8"
        )
    )
    if caption:
        body.extend(
            f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'.encode(
                "utf-8"
            )
        )
    body.extend(
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="captcha.png"\r\n'
        f"Content-Type: image/png\r\n\r\n".encode("utf-8")
    )
    body.extend(image_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20):
            pass
    except Exception as exc:
        log("TG-ERROR", f"Failed to send Telegram photo: {exc}")


def wait_for_telegram_captcha_reply(acc_name: str, timeout_sec: int = LOGIN_CAPTCHA_TIMEOUT_SEC) -> Optional[str]:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("TG-ERROR", "Cannot request manual login captcha: Telegram credentials are missing.")
        return None

    offset = 0
    try:
        up_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?offset=-1"
        with urllib.request.urlopen(up_url, timeout=12) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
            if res.get("result"):
                offset = int(res["result"][-1]["update_id"]) + 1
    except Exception as exc:
        log("TG-WARN", f"Could not flush previous Telegram updates: {exc}")

    send_telegram(
        f"Login captcha sent for <b>{tg_escape(acc_name)}</b>. "
        f"Reply with the code within {timeout_sec}s (or send <code>refresh</code> for a new image)."
    )

    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        remaining = max(1, int(deadline - time.time()))
        poll_timeout = min(15, remaining)
        try:
            url = (
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
                f"?offset={offset}&timeout={poll_timeout}"
            )
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=poll_timeout + 10) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not data.get("ok"):
                    log("TG-WARN", f"Telegram getUpdates returned error: {data}")
                    time.sleep(3)
                    continue

                for upd in data.get("result", []):
                    offset = int(upd["update_id"]) + 1
                    msg = upd.get("message") or upd.get("edited_message") or {}
                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    if chat_id == str(TELEGRAM_CHAT_ID) and "text" in msg:
                        solution = msg["text"].strip()
                        if solution:
                            send_telegram(f"Captcha input received: <code>{tg_escape(solution)}</code>")
                            return solution
        except Exception as exc:
            log("TG-WARN", f"Telegram polling error: {exc}")
            time.sleep(2)

    send_telegram(f"Login captcha timed out for <b>{tg_escape(acc_name)}</b>.")
    return None


def decrypt_aes_cbc(ciphertext_b64: str, key_str: str) -> str:
    raw = base64.b64decode(ciphertext_b64)
    if len(raw) < 32 or (len(raw) - 16) % 16 != 0:
        raise ValueError(f"Invalid encrypted payload length ({len(raw)} bytes).")

    iv = raw[:16]
    data = raw[16:]

    key = hashlib.sha256(key_str.encode("utf-8")).digest()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(data) + decryptor.finalize()

    unpadder = padding.PKCS7(128).unpadder()
    unpadded = unpadder.update(padded) + unpadder.finalize()
    return unpadded.decode("utf-8")


def fetch_remote_accounts() -> List[Dict]:
    log("DIAG", f"RELAY_URL: {RELAY_URL if RELAY_URL else '[empty]'}")
    log("DIAG", f"RELAY_SECRET: {'set (len=' + str(len(RELAY_SECRET)) + ')' if RELAY_SECRET else '[empty]'}")

    if not RELAY_URL or not RELAY_SECRET:
        log("ERROR", "RELAY_URL or RELAY_SECRET is empty.")
        return []

    req = urllib.request.Request(
        RELAY_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LemeSync/2.0",
            "Authorization": f"Bearer {RELAY_SECRET}",
            "X-Relay-Secret": RELAY_SECRET,
            "Accept": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=25) as res:
            status_code = res.getcode()
            raw_body = res.read().decode("utf-8", errors="replace")
            log("HTTP", f"Relay responded with HTTP {status_code} ({len(raw_body)} bytes).")

            resp_data = json.loads(raw_body)
            if resp_data.get("status") != "success":
                log("ERROR", f"Relay error message: {resp_data.get('message')}")
                return []

            if "payload" not in resp_data:
                log("ERROR", "Relay response is missing 'payload'.")
                return []

            decrypted_json = decrypt_aes_cbc(resp_data["payload"], RELAY_SECRET)
            payload_obj = json.loads(decrypted_json)
            accounts = payload_obj.get("accounts", [])
            active_accounts = [a for a in accounts if a.get("active", True)]
            log(
                "PARSER",
                f"Fetched {len(accounts)} account(s) from relay ({len(active_accounts)} active).",
            )
            return active_accounts

    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace")
        log("HTTP-FAIL", f"Relay HTTP {he.code}: {body[:300]}")
    except urllib.error.URLError as ue:
        log("NET-FAIL", f"Failed to reach relay: {ue.reason}")
    except Exception as ex:
        log("UNEXPECTED", f"Failed to process relay payload: {ex}")

    return []


def first_visible(page: Page, selectors: List[str], timeout_ms: int = 2000):
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible(timeout=timeout_ms):
                return loc.first
        except Exception:
            continue
    return None


def get_visible_error_text(page: Page) -> str:
    for sel in SELECTORS["error_banner"]:
        try:
            loc = page.locator(sel)
            count = min(loc.count(), 5)
            for i in range(count):
                item = loc.nth(i)
                if item.is_visible(timeout=500):
                    txt = (item.text_content() or "").strip()
                    if txt:
                        return txt
        except Exception:
            continue
    return ""


def preprocess_captcha_image(image_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(image_bytes)).convert("L")
    img = ImageOps.autocontrast(img, cutoff=2)
    img = ImageEnhance.Contrast(img).enhance(1.8)
    w, h = img.size
    img = img.resize((w * 2, h * 2), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def solve_extend_captcha_auto(image_bytes: bytes, attempt: int) -> str:
    if not OCR_ENGINES:
        return ""

    # Alternate between raw and preprocessed images and available OCR models across retries
    use_preprocessed = (attempt % 2 == 0)
    payload = image_bytes
    if use_preprocessed:
        try:
            payload = preprocess_captcha_image(image_bytes)
        except Exception:
            payload = image_bytes

    engine_name, engine = OCR_ENGINES[(attempt - 1) % len(OCR_ENGINES)]
    try:
        raw_result = str(engine.classification(payload)).strip()
        cleaned = re.sub(r"[^A-Za-z0-9]", "", raw_result)
        log(
            "OCR",
            f"Attempt {attempt} ({engine_name}, {'preprocessed' if use_preprocessed else 'raw'}): "
            f"raw={raw_result!r}, cleaned={cleaned!r}",
        )
        return cleaned
    except Exception as exc:
        log("OCR-ERROR", f"OCR classification failed on attempt {attempt}: {exc}")
        return ""


def parse_countdown_text(text: str) -> Optional[int]:
    cleaned = " ".join(text.strip().lower().split())
    if not cleaned:
        return None

    # Format: "1d 02:30:15" or "02:30:15" or "29:45"
    colon_match = re.search(r"(?:(\d+)\s*d\s*)?(\d+):(\d+)(?::(\d+))?", cleaned)
    if colon_match:
        days = int(colon_match.group(1) or 0)
        first = int(colon_match.group(2))
        second = int(colon_match.group(3))
        third = colon_match.group(4)
        if third is not None:
            # HH:MM:SS
            return (days * 1440) + (first * 60) + second
        # MM:SS
        return (days * 1440) + first

    # Format: "1h 20m" or "45 min"
    total = 0
    matched_any = False
    for pattern, mult in ((r"(\d+)\s*d", 1440), (r"(\d+)\s*h", 60), (r"(\d+)\s*m", 1)):
        m = re.search(pattern, cleaned)
        if m:
            total += int(m.group(1)) * mult
            matched_any = True
    if matched_any:
        return total

    return None


def get_remaining_minutes(page: Page) -> Optional[int]:
    for sel in SELECTORS["countdown"]:
        try:
            loc = page.locator(sel)
            if loc.count() == 0:
                continue
            elem = loc.first

            # Prefer explicit Unix timestamp attribute if available
            ts_attr = elem.get_attribute("data-timestamp")
            if ts_attr:
                ts_digits = re.sub(r"\D", "", ts_attr)
                if ts_digits:
                    ts_val = int(ts_digits)
                    if ts_val > 10**12:
                        ts_val //= 1000
                    diff_min = max(0, int((ts_val - time.time()) // 60))
                    return diff_min

            if elem.is_visible(timeout=2500):
                text = (elem.text_content() or "").strip()
                parsed = parse_countdown_text(text)
                if parsed is not None:
                    return parsed
        except Exception:
            continue
    return None


def is_login_page(page: Page) -> bool:
    if "login" in page.url.lower():
        return True
    return first_visible(page, SELECTORS["login_pass"], timeout_ms=800) is not None


def login_flow(page: Page, username: str, password: str, acc_name: str):
    send_telegram(f"[{tg_escape(acc_name)}] Logging in to LemeHost...")
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if not is_login_page(page):
        log("AUTH", f"[{acc_name}] Session is already active.")
        return

    for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
        user_input = first_visible(page, SELECTORS["login_user"], timeout_ms=5000)
        pass_input = first_visible(page, SELECTORS["login_pass"], timeout_ms=5000)
        if not user_input or not pass_input:
            raise RuntimeError(f"Login form inputs not found for account '{acc_name}'.")

        user_input.fill(username)
        pass_input.fill(password)

        captcha_img = first_visible(page, SELECTORS["login_captcha_img"], timeout_ms=3000)
        if captcha_img is not None:
            while True:
                img_bytes = captcha_img.screenshot()
                send_telegram_photo(
                    img_bytes,
                    f"[{acc_name}] Login captcha (attempt {attempt}/{MAX_LOGIN_ATTEMPTS})",
                )
                manual_code = wait_for_telegram_captcha_reply(acc_name, LOGIN_CAPTCHA_TIMEOUT_SEC)
                if not manual_code:
                    raise RuntimeError(f"Login captcha was not provided for '{acc_name}'.")

                if manual_code.lower() in ("refresh", "/refresh", "reload"):
                    try:
                        captcha_img.click(force=True)
                        page.wait_for_timeout(1500)
                    except Exception:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(1500)
                        user_input = first_visible(page, SELECTORS["login_user"], timeout_ms=4000)
                        pass_input = first_visible(page, SELECTORS["login_pass"], timeout_ms=4000)
                        if user_input and pass_input:
                            user_input.fill(username)
                            pass_input.fill(password)
                        captcha_img = first_visible(page, SELECTORS["login_captcha_img"], timeout_ms=3000)
                        if captcha_img is None:
                            break
                    continue

                captcha_input = first_visible(page, SELECTORS["login_captcha_input"], timeout_ms=3000)
                if not captcha_input:
                    raise RuntimeError(f"Login captcha input field not found for '{acc_name}'.")
                captcha_input.fill(manual_code)
                break

        submit_btn = first_visible(page, SELECTORS["login_submit"], timeout_ms=3000)
        if not submit_btn:
            raise RuntimeError(f"Login submit button not found for '{acc_name}'.")

        submit_btn.click()
        try:
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(3000)

        if not is_login_page(page):
            send_telegram(f"[{tg_escape(acc_name)}] Login succeeded.")
            return

        err_text = get_visible_error_text(page) or "Still on login page after submission."
        send_telegram(
            f"[{tg_escape(acc_name)}] Login attempt {attempt}/{MAX_LOGIN_ATTEMPTS} failed: "
            f"<code>{tg_escape(err_text)}</code>"
        )
        page.reload(wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1500)

    raise RuntimeError(f"Login failed for '{acc_name}' after {MAX_LOGIN_ATTEMPTS} attempts.")


def extend_time(page: Page, server_url: str, acc_name: str) -> bool:
    initial_rem = get_remaining_minutes(page)
    if initial_rem is not None and initial_rem >= MIN_SAFE_MINUTES:
        log("EXTEND", f"[{acc_name}] Time is already sufficient ({initial_rem} min >= {MIN_SAFE_MINUTES} min).")
        return True

    log(
        "EXTEND",
        f"[{acc_name}] Current remaining time: {initial_rem if initial_rem is not None else 'unknown'} min. "
        f"Starting automated AI OCR extension loop...",
    )

    deadline = time.time() + MAX_EXTEND_DURATION_SEC
    last_observed_rem = initial_rem

    for attempt in range(1, MAX_EXTEND_ATTEMPTS + 1):
        if time.time() >= deadline:
            log("EXTEND", f"[{acc_name}] Reached max extension time budget ({MAX_EXTEND_DURATION_SEC}s).")
            break

        try:
            if is_login_page(page):
                raise RuntimeError("Session expired and redirected to login during extension.")

            before_rem = get_remaining_minutes(page)
            if before_rem is not None:
                last_observed_rem = before_rem
                if before_rem >= MIN_SAFE_MINUTES:
                    send_telegram(
                        f"[{tg_escape(acc_name)}] Server time verified at <b>{before_rem} min</b>."
                    )
                    return True

            captcha_img = first_visible(page, SELECTORS["extend_captcha_img"], timeout_ms=2500)
            submit_btn = first_visible(page, SELECTORS["extend_submit"], timeout_ms=2500)

            if captcha_img is not None:
                if not OCR_ENGINES:
                    raise RuntimeError("OCR engine (ddddocr) is unavailable; cannot auto-solve extend captcha.")

                img_bytes = captcha_img.screenshot()
                solution = solve_extend_captcha_auto(img_bytes, attempt)
                if len(solution) < 2:
                    log("EXTEND", f"[{acc_name}] Attempt {attempt}: OCR output too short, refreshing captcha.")
                    try:
                        captcha_img.click(force=True)
                        page.wait_for_timeout(1500)
                    except Exception:
                        page.goto(server_url, wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(2000)
                    continue

                captcha_input = first_visible(page, SELECTORS["extend_captcha_input"], timeout_ms=2500)
                if not captcha_input or not submit_btn:
                    log("EXTEND", f"[{acc_name}] Attempt {attempt}: extend form controls missing, reloading.")
                    page.goto(server_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2000)
                    continue

                captcha_input.fill("")
                captcha_input.fill(solution)
                submit_btn.click(force=True)
            elif submit_btn is not None:
                log("EXTEND", f"[{acc_name}] Attempt {attempt}: no captcha visible, clicking extend button.")
                submit_btn.click(force=True)
            else:
                log("EXTEND", f"[{acc_name}] Attempt {attempt}: extend button not visible, reloading page.")
                page.goto(server_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                continue

            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(3000)

            err_text = get_visible_error_text(page)
            if err_text:
                log("EXTEND", f"[{acc_name}] Attempt {attempt} rejected by page: {err_text}")

            # Always reload the server page to verify the persisted server-side timer
            page.goto(server_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)

            after_rem = get_remaining_minutes(page)
            if after_rem is not None:
                last_observed_rem = after_rem

            confirmed = (
                after_rem is not None
                and after_rem >= MIN_SAFE_MINUTES
                and (before_rem is None or after_rem > before_rem)
            )
            if confirmed:
                send_telegram(
                    f"[{tg_escape(acc_name)}] Auto-extend verified on attempt {attempt}: "
                    f"<b>{before_rem if before_rem is not None else '?'} min -> {after_rem} min</b>."
                )
                return True

            log(
                "EXTEND",
                f"[{acc_name}] Attempt {attempt} not confirmed "
                f"(before={before_rem}, after={after_rem}). Retrying...",
            )
        except Exception as exc:
            log("EXTEND-ERR", f"[{acc_name}] Attempt {attempt} raised error: {exc}")
            try:
                page.goto(server_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
            except Exception:
                time.sleep(2)

    send_telegram(
        f"[{tg_escape(acc_name)}] Auto-extend FAILED after {MAX_EXTEND_ATTEMPTS} attempts "
        f"(last remaining time: <b>{last_observed_rem if last_observed_rem is not None else 'unknown'} min</b>)."
    )
    return False


def start_server_if_stopped(page: Page, server_url: str, acc_name: str) -> bool:
    try:
        page.goto(server_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)

        status_loc = first_visible(page, SELECTORS["server_status"], timeout_ms=5000)
        if status_loc is None:
            log("SERVER", f"[{acc_name}] Status indicator not found.")
            return False

        status_text = (status_loc.text_content() or "").strip().lower()
        log("SERVER", f"[{acc_name}] Current server status: {status_text!r}")

        if not any(word in status_text for word in ("offline", "stopped")):
            return True

        start_btn = first_visible(page, SELECTORS["server_start_btn"], timeout_ms=3000)
        if start_btn is not None and not start_btn.is_disabled():
            send_telegram(f"[{tg_escape(acc_name)}] Server was {tg_escape(status_text)}. Starting server...")
            start_btn.click(force=True)
            page.wait_for_timeout(5000)

            page.reload(wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            new_status_loc = first_visible(page, SELECTORS["server_status"], timeout_ms=5000)
            new_status = (new_status_loc.text_content() or "").strip() if new_status_loc else "unknown"
            send_telegram(f"[{tg_escape(acc_name)}] Post-start server status: <b>{tg_escape(new_status)}</b>.")
            return True
    except Exception as exc:
        log("SERVER-ERR", f"[{acc_name}] Failed to check or start server: {exc}")
    return False


def get_state_filename(acc: Dict) -> str:
    raw_id = str(acc.get("id", "")).strip()
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", raw_id)
    if not safe_id:
        digest = hashlib.sha256(
            f"{acc.get('username', '')}|{acc.get('server_url', '')}".encode("utf-8")
        ).hexdigest()[:12]
        safe_id = digest
    return f"state_{safe_id}.json"


def process_account(browser: Browser, acc: Dict) -> bool:
    acc_name = str(acc.get("name") or acc.get("id") or "Server").strip()
    server_url = str(acc.get("server_url", "")).strip()
    username = str(acc.get("username", "")).strip()
    password = str(acc.get("password", "")).strip()

    if not server_url or not username or not password:
        log("ACC-ERROR", f"[{acc_name}] Missing server_url, username, or password. Skipping.")
        return False

    state_file = get_state_filename(acc)
    context = None
    page = None

    if os.path.exists(state_file):
        try:
            context = browser.new_context(storage_state=state_file)
            page = context.new_page()
            page.goto(server_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            if is_login_page(page):
                log("AUTH", f"[{acc_name}] Saved session expired. Re-authenticating...")
                context.close()
                context = None
                page = None
                try:
                    os.remove(state_file)
                except OSError:
                    pass
        except Exception as exc:
            log("AUTH-WARN", f"[{acc_name}] Could not restore state file ({exc}). Starting fresh.")
            if context:
                context.close()
            context = None
            page = None

    try:
        if context is None or page is None:
            context = browser.new_context()
            page = context.new_page()
            login_flow(page, username, password, acc_name)
            page.goto(server_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)

        extended = extend_time(page, server_url, acc_name)
        start_server_if_stopped(page, server_url, acc_name)

        try:
            context.storage_state(path=state_file)
        except Exception as exc:
            log("STATE-WARN", f"[{acc_name}] Failed to save session state: {exc}")

        return extended
    finally:
        if context is not None:
            context.close()


def main() -> int:
    log("SYSTEM", "Starting LemeHost health-check sync cycle.")

    if not VLESS_URI:
        log("FATAL", "VLESS_URI is empty. Refusing to connect to LemeHost without static proxy.")
        return 1

    # Step 1: Bring up VLESS tunnel and apply System Proxy BEFORE touching LemeHost
    with VlessSystemProxy(VLESS_URI) as proxy:
        log(
            "PROXY",
            f"VLESS system proxy active on {proxy.http_url} (verified egress IP: {proxy.exit_ip}).",
        )

        accounts = fetch_remote_accounts()
        if not accounts:
            log("FATAL", "No active accounts available to process.")
            return 1

        log("SYSTEM", f"Processing {len(accounts)} active server(s) via proxy IP {proxy.exit_ip}...")
        had_failure = False

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                proxy={"server": proxy.http_url},
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            try:
                for acc in accounts:
                    acc_name = acc.get("name", acc.get("id", "Unknown"))
                    try:
                        ok = process_account(browser, acc)
                        if not ok:
                            had_failure = True
                    except Exception as exc:
                        had_failure = True
                        log("ACC-ERROR", f"Error on server '{acc_name}': {exc}")
                        send_telegram(
                            f"[{tg_escape(acc_name)}] Sync error: <code>{tg_escape(exc)}</code>"
                        )
            finally:
                browser.close()

    log("SYSTEM", "Sync cycle finished.")
    return 1 if had_failure else 0


if __name__ == "__main__":
    sys.exit(main())
