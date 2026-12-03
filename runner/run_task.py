import io
import os
import re
import json
import base64
import time
import uuid
import urllib.parse
import urllib.request
import urllib.error
from PIL import Image, ImageEnhance, ImageFilter
from playwright.sync_api import sync_playwright

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# ======================= تنظیمات Gemini API =======================
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
INDEX_FILE = "gemini_index.txt"

GEMINI_API_KEYS = []  # Supply keys securely through environment variables if needed.

# خواندن کلیدهای اضافه از محیط
env_keys = os.environ.get("GEMINI_API_KEYS", "").strip()
if env_keys:
    GEMINI_API_KEYS.extend([k.strip() for k in env_keys.split(",") if k.strip()])

# حذف مقادیر خالی و تکراری
GEMINI_API_KEYS = list(dict.fromkeys([k for k in GEMINI_API_KEYS if k]))


def load_key_index() -> int:
    """خواندن آخرین ایندکس استفاده‌شده از فایل"""
    if os.path.exists(INDEX_FILE):
        try:
            with open(INDEX_FILE, "r", encoding="utf-8") as f:
                val = int(f.read().strip())
                if 0 <= val < len(GEMINI_API_KEYS):
                    return val
        except Exception:
            pass
    return 0


def save_key_index(index: int):
    """ذخیره ایندکس فعلی در فایل جهت حفظ بین ران‌های گیت‌هاب اکشن"""
    try:
        idx_to_save = index % len(GEMINI_API_KEYS)
        with open(INDEX_FILE, "w", encoding="utf-8") as f:
            f.write(str(idx_to_save))
    except Exception as e:
        print(f"⚠️ Failed to save key index: {e}")


CURRENT_KEY_INDEX = load_key_index()
# ==================================================================

def load_remote_accounts():
    """Fetch enabled LemeHost accounts from the encrypted PHP control panel."""
    endpoint = os.environ.get("RELAY_CONFIG_URL", "").strip()
    api_key = os.environ.get("RELAY_API_KEY", "").strip()
    if not endpoint.startswith("https://") or not api_key:
        raise RuntimeError("RELAY_CONFIG_URL (HTTPS) or RELAY_API_KEY is missing.")

    req = urllib.request.Request(
        endpoint,
        headers={"X-Relay-Key": api_key, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            if response.status != 200:
                raise RuntimeError(f"Control panel returned HTTP {response.status}.")
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Could not fetch account configuration: {exc}") from exc

    if payload.get("version") != 1 or not isinstance(payload.get("accounts"), list):
        raise RuntimeError("Control panel returned an unsupported configuration.")

    accounts = []
    for item in payload["accounts"]:
        if not isinstance(item, dict):
            continue
        account_id = str(item.get("id", ""))
        name = str(item.get("name", "")).strip()
        username = str(item.get("username", "")).strip()
        password = str(item.get("password", ""))
        server_url = str(item.get("server_url", "")).strip()
        if not re.fullmatch(r"[a-f0-9]{16}", account_id):
            raise RuntimeError("An account has an invalid ID.")
        parsed = urllib.parse.urlparse(server_url)
        if (parsed.scheme != "https" or parsed.hostname != "lemehost.com"
                or not re.fullmatch(r"/server/[0-9]+/free-plan/?", parsed.path)):
            raise RuntimeError(f"Invalid server URL in account '{name}'.")
        if not name or not username or not password:
            raise RuntimeError(f"Account '{name or account_id}' has missing login fields.")
        accounts.append({
            "id": account_id,
            "name": name,
            "username": username,
            "password": password,
            "server_url": server_url,
            "state_file": f"state_{account_id}.json",
        })
    if not accounts:
        raise RuntimeError("No enabled LemeHost accounts were returned by the control panel.")
    return accounts


ACCOUNTS = load_remote_accounts()


def cleanup_orphan_states(accounts):
    """Remove local session states for accounts deleted from the control panel."""
    from pathlib import Path
    active = {f"state_{acc['id']}" for acc in accounts}
    for pattern in ("state_*.json", "state_*.enc"):
        for path in Path(".").glob(pattern):
            if path.stem not in active:
                try:
                    path.unlink()
                    print(f"Removed orphaned session file: {path.name}")
                except OSError as exc:
                    print(f"Could not remove orphaned session file {path.name}: {exc}")


cleanup_orphan_states(ACCOUNTS)


LOGIN_URL = "https://lemehost.com/site/login"


def log_and_notify(message: str):
    print(message)
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message
    }).encode("utf-8")

    try:
        req = urllib.request.Request(url, data=payload)
        with urllib.request.urlopen(req, timeout=10) as response:
            pass
    except Exception as e:
        print(f"Failed to send log to Telegram: {e}")


def preprocess_captcha(image_bytes: bytes) -> bytes:
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
        white_bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(white_bg, img).convert("L")
        img = img.resize((img.width * 2, img.height * 2), Image.Resampling.LANCZOS)
        enhancer = ImageEnhance.Contrast(img)
        img = enhancer.enhance(2.0)
        img = img.filter(ImageFilter.SHARPEN)

        output = io.BytesIO()
        img.save(output, format="PNG")
        return output.getvalue()
    except Exception:
        return image_bytes


def send_telegram_photo(image_bytes: bytes, caption: str = ""):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    boundary = uuid.uuid4().hex

    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode('utf-8'))
    body.extend(f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{TELEGRAM_CHAT_ID}\r\n'.encode('utf-8'))

    if caption:
        body.extend(f"--{boundary}\r\n".encode('utf-8'))
        body.extend(f'Content-Disposition: form-data; name="caption"\r\n\r\n{caption}\r\n'.encode('utf-8'))

    body.extend(f"--{boundary}\r\n".encode('utf-8'))
    body.extend(f'Content-Disposition: form-data; name="photo"; filename="captcha.png"\r\n'.encode('utf-8'))
    body.extend(b'Content-Type: image/png\r\n\r\n')
    body.extend(image_bytes)
    body.extend(b'\r\n')
    body.extend(f"--{boundary}--\r\n".encode('utf-8'))

    headers = {
        'Content-Type': f'multipart/form-data; boundary={boundary}',
        'Content-Length': str(len(body))
    }

    try:
        req = urllib.request.Request(url, data=bytes(body), headers=headers)
        with urllib.request.urlopen(req, timeout=15) as response:
            pass
    except Exception as e:
        print(f"Failed to send Telegram photo: {e}")


def solve_captcha_with_gemini(image_bytes: bytes) -> str:
    """Automatic CAPTCHA solving is disabled; use the service's normal manual flow."""
    log_and_notify("CAPTCHA detected. Manual verification is required.")
    return ""


def get_remaining_minutes(page) -> int:
    """استخراج زمان باقی‌مانده بر حسب دقیقه"""
    try:
        selectors = ["#countdown-free-plan", "#countdown", '[data-timestamp]']
        for sel in selectors:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible(timeout=2500):
                text = loc.first.text_content().strip()
                parts = text.split(":")
                
                if len(parts) == 3:
                    if "d" in parts[0]:
                        day_parts = parts[0].split("d")
                        days = int(re.sub(r'\D', '', day_parts[0])) if re.sub(r'\D', '', day_parts[0]) else 0
                        hours = int(re.sub(r'\D', '', day_parts[1])) if re.sub(r'\D', '', day_parts[1]) else 0
                    else:
                        days = 0
                        hours = int(re.sub(r'\D', '', parts[0])) if re.sub(r'\D', '', parts[0]) else 0

                    m = int(re.sub(r'\D', '', parts[1])) if re.sub(r'\D', '', parts[1]) else 0
                    return (days * 1440) + (hours * 60) + m

                elif len(parts) == 2:
                    m = int(re.sub(r'\D', '', parts[0])) if re.sub(r'\D', '', parts[0]) else 0
                    return m
    except Exception as e:
        print(f"⚠️ Error parsing remaining minutes: {e}")
    return 0


def solve_login_if_needed(page, username, password, acc_name):
    log_and_notify(f"🔐 [{acc_name}] Logging in...")
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if "login" not in page.url.lower():
        log_and_notify(f"[{acc_name}] Already logged in.")
        return

    page.fill('input[name*="login"], input[name*="username"], input[type="text"], input[type="email"]', username)
    page.fill('input[name*="password"], input[type="password"]', password)

    login_captcha_img = page.locator('img[src*="captcha"], #loginform-captcha-image')
    if login_captcha_img.is_visible(timeout=3000):
        log_and_notify(f"[{acc_name}] CAPTCHA required. Complete login verification manually.")
        raise RuntimeError("Manual CAPTCHA verification required; automation stopped safely.")

    page.click('button[type="submit"], input[type="submit"]')
    page.wait_for_timeout(4000)


def extend_time_with_retry(page, acc_name: str) -> bool:
    max_attempts = 12
    captcha_img_selector = "#extendfreeplanform-captcha-image, img[src*='captcha']"
    captcha_input_selector = "#extendfreeplanform-captcha, input[name*='captcha']"
    button_selector = 'button:has-text("Extend time"), button[type="submit"]:has-text("Extend"), button[type="submit"]'

    remaining = get_remaining_minutes(page)
    if remaining >= 29:
        log_and_notify(f"[{acc_name}] Time is already sufficient ({remaining} mins >= 29 mins). Skipping extension.")
        return True

    log_and_notify(f"[{acc_name}] Current time: {remaining} mins (< 29 mins). Starting extension process...")

    for attempt in range(1, max_attempts + 1):
        try:
            captcha_img = page.locator(captcha_img_selector).first
            captcha_visible = captcha_img.is_visible(timeout=3000)

            if not captcha_visible:
                log_and_notify(f"ℹ️ [{acc_name}] No CAPTCHA visible. Trying direct extend button...")
                btn = page.locator(button_selector).first
                if btn.is_visible(timeout=3000):
                    btn.click(force=True)
                    page.wait_for_timeout(4000)

                    new_remaining = get_remaining_minutes(page)
                    if new_remaining >= 29:
                        log_and_notify(f"✅ [{acc_name}] Successfully extended directly without CAPTCHA! ({new_remaining} mins >= 29 mins)")
                        return True

                captcha_visible = captcha_img.is_visible(timeout=3000)

            if captcha_visible:
                log_and_notify(
                    f"[{acc_name}] CAPTCHA detected. Automatic solving and submission are disabled. "
                    "Complete verification manually in the service interface."
                )
                return False
            else:
                log_and_notify(f"⚠️ [{acc_name}] Form/Captcha element not found. Reloading page...")
                page.reload(wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(3000)

        except Exception as e:
            log_and_notify(f"⚠️ [{acc_name}] Attempt {attempt} error: {e}")
            page.wait_for_timeout(2500)

    log_and_notify(f"🚨 [{acc_name}] Failed to extend server time to >= 29 mins after {max_attempts} attempts.")
    return False


def check_and_start_server(page, acc_name: str) -> bool:
    try:
        page.reload(wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)

        status_locator = page.locator('[data-put="status"]')
        if not status_locator.is_visible(timeout=5000):
            log_and_notify(f"⚠️ [{acc_name}] Status indicator not found.")
            return False

        status_text = status_locator.text_content().strip().lower()
        log_and_notify(f"[{acc_name}] Current Server Status: '{status_text}'")

        is_offline = any(off in status_text for off in ["offline", "stopped"])

        if not is_offline:
            log_and_notify(f"✅ [{acc_name}] Server is considered ACTIVE/ONLINE (Status: '{status_text}').")
            return True

        start_btn = page.locator('button[data-state="start"]')
        if start_btn.is_visible(timeout=3000):
            if start_btn.is_disabled():
                log_and_notify(f"ℹ️ [{acc_name}] Start button is disabled. Server is transitioning state.")
                return True

            log_and_notify(f"⚡ [{acc_name}] Server is offline. Starting server...")
            start_btn.click(force=True)

            for _ in range(12):
                page.wait_for_timeout(4000)
                current_status = status_locator.text_content().strip().lower()
                is_now_offline = any(off in current_status for off in ["offline", "stopped"])
                if not is_now_offline:
                    log_and_notify(f"✅ [{acc_name}] Server transitioned to '{current_status}'.")
                    return True

            log_and_notify(f"⚠️ [{acc_name}] Server did not change from offline state.")
            return False

        return False
    except Exception as e:
        log_and_notify(f"[{acc_name}] Start error: {e}")
        return False


def process_account(browser, acc):
    acc_name = acc["name"]
    state_file = acc["state_file"]
    server_url = acc["server_url"]
    username = acc["username"]
    password = acc["password"]

    if not username or not password:
        log_and_notify(f"⚠️ [{acc_name}] Username or password missing.")
        return

    context = None
    if os.path.exists(state_file):
        try:
            context = browser.new_context(storage_state=state_file)
            page = context.new_page()
            page.goto(server_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3000)

            if "login" in page.url.lower():
                log_and_notify(f"[{acc_name}] Session expired. Logging in again...")
                if os.path.exists(state_file):
                    os.remove(state_file)
                context.close()
                context = None
        except Exception:
            if context:
                context.close()
            context = None

    if context is None:
        context = browser.new_context()
        page = context.new_page()
        solve_login_if_needed(page, username, password, acc_name)
        page.goto(server_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)

    extend_time_with_retry(page, acc_name)
    check_and_start_server(page, acc_name)

    try:
        context.storage_state(path=state_file)
    except Exception:
        pass

    context.close()


def main():
    log_and_notify("Sync Task Started")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"]
        )
        for acc in ACCOUNTS:
            try:
                process_account(browser, acc)
            except Exception as e:
                log_and_notify(f"Error on {acc['name']}: {e}")
        browser.close()


if __name__ == "__main__":
    main()
