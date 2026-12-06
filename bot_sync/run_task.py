# language: Python, file: bot_sync/run_task.py, target: Ubuntu 24.04 / Windows
import os
import sys

# ۱. خاموش کردن وارنینگ‌های اضافی ONNX
os.environ["ORT_LOGGING_LEVEL"] = "3"

import io
import re
import json
import base64
import time
import uuid
import hashlib
import urllib.parse
import urllib.request
import urllib.error
from typing import List, Dict, Optional
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding
from playwright.sync_api import sync_playwright

try:
    import ddddocr
    OCR_ENGINE = ddddocr.DdddOcr(show_ad=False)
except Exception as e:
    print(f"⚠️ [OCR Init] ddddocr بارگذاری نشد: {e}")
    OCR_ENGINE = None

RELAY_URL = os.environ.get("RELAY_URL", "https://relay.litebase.ir/lemeonline/?action=export").strip()
RELAY_SECRET = os.environ.get("RELAY_SECRET", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
LOGIN_URL = "https://lemehost.com/site/login"


def log(tag: str, msg: str):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [{tag}] {msg}", flush=True)


def send_telegram(text: str):
    log("NOTIFY", text)
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("TG-WARN", "توکن یا چت‌آیدی تلگرام ست نشده است؛ ارسال نوتیفیکیشن لغو شد.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=payload)
        urllib.request.urlopen(req, timeout=12)
    except Exception as e:
        log("TG-ERROR", f"ارسال پیام به تلگرام شکست خورد: {e}")


def send_telegram_photo(image_bytes: bytes, caption: str = ""):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    boundary = uuid.uuid4().hex
    body = bytearray()
    body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{TELEGRAM_CHAT_ID}\r\n".encode())
    if caption:
        body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n".encode())
    body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"captcha.png\"\r\nContent-Type: image/png\r\n\r\n".encode())
    body.extend(image_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode())

    req = urllib.request.Request(url, data=bytes(body), headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    try:
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        log("TG-ERROR", f"ارسال تصویر به تلگرام شکست خورد: {e}")


def wait_for_telegram_captcha_reply(timeout_sec: int = 150) -> Optional[str]:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return None

    offset = 0
    try:
        up_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?offset=-1"
        res = json.loads(urllib.request.urlopen(up_url, timeout=10).read().decode())
        if res.get("result"):
            offset = res["result"][-1]["update_id"] + 1
    except Exception:
        pass

    send_telegram("⏳ <b>کپچای ورود ارسال شد.</b> لطفاً کد را در ریپلای بفرستید (حداکثر ۲.۵ دقیقه).")
    start_time = time.time()

    while time.time() - start_time < timeout_sec:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?offset={offset}&timeout=10"
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode())
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message", {})
                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    if chat_id == TELEGRAM_CHAT_ID and "text" in msg:
                        solution = msg["text"].strip()
                        send_telegram(f"✅ کد کپچا دریافت شد: <code>{solution}</code>")
                        return solution
        except Exception:
            pass
        time.sleep(2)

    send_telegram("❌ زمان انتظار برای حل دستی کپچا به پایان رسید.")
    return None


def decrypt_aes_cbc(ciphertext_b64: str, key_str: str) -> str:
    raw = base64.b64decode(ciphertext_b64)
    if len(raw) < 17:
        raise ValueError(f"Payload too short ({len(raw)} bytes), minimum 17 bytes required.")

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
    log("DIAG", "=== بررسی متغیرهای محیطی ===")
    log("DIAG", f"RELAY_URL: {RELAY_URL if RELAY_URL else '[خالی/ست نشده]'}")
    log("DIAG", f"RELAY_SECRET: {'تنظیم شده (طول: ' + str(len(RELAY_SECRET)) + ')' if RELAY_SECRET else '[خالی/ست نشده!]'}")
    log("DIAG", f"TELEGRAM_BOT_TOKEN: {'تنظیم شده' if TELEGRAM_BOT_TOKEN else '[خالی]'}")
    log("DIAG", f"TELEGRAM_CHAT_ID: {TELEGRAM_CHAT_ID if TELEGRAM_CHAT_ID else '[خالی]'}")

    if not RELAY_URL or not RELAY_SECRET:
        log("ERROR", "متغیرهای RELAY_URL یا RELAY_SECRET ست نشده‌اند. درخواست متوقف شد.")
        return []

    target_url = RELAY_URL
    delim = "&" if "?" in target_url else "?"
    target_url = f"{target_url}{delim}token={urllib.parse.quote(RELAY_SECRET)}"

    log("HTTP", f"ارسال درخواست به رله: {target_url.split('token=')[0]}token=***")
    req = urllib.request.Request(
        target_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LemeSync/1.0",
            "Authorization": f"Bearer {RELAY_SECRET}",
            "Accept": "application/json"
        }
    )

    try:
        with urllib.request.urlopen(req, timeout=25) as res:
            status_code = res.getcode()
            content_type = res.headers.get("Content-Type", "")
            raw_body = res.read().decode("utf-8", errors="replace")

            log("HTTP", f"کد پاسخ سرور: {status_code} | نوع محتوا: {content_type}")
            log("HTTP-BODY", f"محتوای خام دریافتی: {raw_body[:400]}")

            try:
                resp_data = json.loads(raw_body)
            except json.JSONDecodeError as je:
                log("ERROR", f"پاسخ سرور JSON معتبر نبود (احتمالاً صفحه خطای HTML/404/500 cPanel است): {je}")
                return []

            if resp_data.get("status") != "success":
                log("ERROR", f"رله وضعیت خطا برگرداند: {resp_data.get('message')}")
                return []

            if "payload" not in resp_data:
                log("ERROR", "فیلد 'payload' در خروجی رله وجود ندارد.")
                return []

            log("CRYPTO", f"طول پی‌لود رمزشده: {len(resp_data['payload'])} کاراکتر. در حال رمزگشایی...")
            decrypted_json = decrypt_aes_cbc(resp_data["payload"], RELAY_SECRET)
            log("CRYPTO", f"رمزگشایی موفق! داده خام: {decrypted_json}")

            payload_obj = json.loads(decrypted_json)
            accounts = payload_obj.get("accounts", [])
            log("PARSER", f"تعداد کل اکانت‌های استخراج‌شده: {len(accounts)}")
            return accounts

    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace")
        log("HTTP-FAIL", f"خطای سرور HTTP {he.code}: {he.reason}")
        log("HTTP-FAIL-BODY", f"بدنه پاسخ خطای سرور: {body[:500]}")
    except urllib.error.URLError as ue:
        log("NET-FAIL", f"عدم اتصال به هاست رله (DNS/Timeout/SSL): {ue.reason}")
    except Exception as ex:
        log("UNEXPECTED", f"خطای ناشناخته در دریافت یا رمزگشایی: {ex}")

    return []


def solve_extend_captcha_auto(image_bytes: bytes) -> str:
    if OCR_ENGINE is None:
        return ""
    try:
        return OCR_ENGINE.classification(image_bytes).strip()
    except Exception:
        return ""


def get_remaining_minutes(page) -> int:
    try:
        for sel in ["#countdown-free-plan", "#countdown", "[data-timestamp]"]:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible(timeout=2500):
                text = loc.first.text_content().strip()
                parts = text.split(":")
                if len(parts) == 3:
                    days = int(re.sub(r'\D', '', parts[0].split("d")[0])) if "d" in parts[0] else 0
                    hours = int(re.sub(r'\D', '', parts[0].split("d")[-1])) if "d" in parts[0] else int(re.sub(r'\D', '', parts[0]) or 0)
                    m = int(re.sub(r'\D', '', parts[1])) if re.sub(r'\D', '', parts[1]) else 0
                    return (days * 1440) + (hours * 60) + m
                elif len(parts) == 2:
                    return int(re.sub(r'\D', '', parts[0])) if re.sub(r'\D', '', parts[0]) else 0
    except Exception:
        pass
    return 0


def login_flow(page, username, password, acc_name):
    send_telegram(f"🔐 [{acc_name}] در حال لاگین...")
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if "login" not in page.url.lower():
        send_telegram(f"[{acc_name}] سشن از پیش فعال است.")
        return

    page.fill('input[name*="login"], input[name*="username"], input[type="text"], input[type="email"]', username)
    page.fill('input[name*="password"], input[type="password"]', password)

    captcha_img = page.locator('img[src*="captcha"], #loginform-captcha-image')
    if captcha_img.is_visible(timeout=3000):
        img_bytes = captcha_img.first.screenshot()
        send_telegram_photo(img_bytes, f"کپچای لاگین سرور: {acc_name}")
        manual_code = wait_for_telegram_captcha_reply()
        if not manual_code:
            raise RuntimeError(f"کپچا وارد نشد برای اکانت {acc_name}")

        page.fill('input[name*="captcha"], #loginform-verifycode', manual_code)

    page.click('button[type="submit"], input[type="submit"]')
    page.wait_for_timeout(4000)


def extend_time(page, acc_name: str) -> bool:
    captcha_img_selector = "#extendfreeplanform-captcha-image, img[src*='captcha']"
    captcha_input_selector = "#extendfreeplanform-captcha, input[name*='captcha']"
    btn_selector = 'button:has-text("Extend time"), button[type="submit"]:has-text("Extend"), button[type="submit"]'

    remaining = get_remaining_minutes(page)
    if remaining >= 29:
        send_telegram(f"[{acc_name}] زمان کافی است ({remaining} دقیقه).")
        return True

    send_telegram(f"[{acc_name}] زمان فعلی: {remaining} دقیقه. آغاز فرآیند تمدید اتوماتیک...")

    for attempt in range(1, 10):
        try:
            captcha_img = page.locator(captcha_img_selector).first
            if captcha_img.is_visible(timeout=3000):
                img_bytes = captcha_img.screenshot()
                sol = solve_extend_captcha_auto(img_bytes)
                if sol:
                    page.fill(captcha_input_selector, sol)
                    page.click(btn_selector, force=True)
                    page.wait_for_timeout(4000)
                    new_rem = get_remaining_minutes(page)
                    if new_rem >= 29:
                        send_telegram(f"✅ [{acc_name}] تمدید خودکار با موفقیت انجام شد ({new_rem} دقیقه).")
                        return True
            else:
                btn = page.locator(btn_selector).first
                if btn.is_visible(timeout=2500):
                    btn.click(force=True)
                    page.wait_for_timeout(3500)
                    if get_remaining_minutes(page) >= 29:
                        return True
            page.reload(wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)
        except Exception:
            time.sleep(2)

    return False


def start_server_if_stopped(page, acc_name: str) -> bool:
    try:
        page.reload(wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)
        status_loc = page.locator('[data-put="status"]')
        if not status_loc.is_visible(timeout=5000):
            return False

        status_text = status_loc.text_content().strip().lower()
        if not any(x in status_text for x in ["offline", "stopped"]):
            return True

        start_btn = page.locator('button[data-state="start"]')
        if start_btn.is_visible(timeout=3000) and not start_btn.is_disabled():
            send_telegram(f"⚡ [{acc_name}] سرور متوقف بود، در حال روشن کردن...")
            start_btn.click(force=True)
            page.wait_for_timeout(4000)
            return True
    except Exception:
        pass
    return False


def process_account(browser, acc, idx):
    acc_name = acc.get("name", f"Server_{idx}")
    state_file = f"state_{idx}.json"
    server_url = acc["server_url"]
    context = None

    if os.path.exists(state_file):
        try:
            context = browser.new_context(storage_state=state_file)
            page = context.new_page()
            page.goto(server_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3000)
            if "login" in page.url.lower():
                os.remove(state_file)
                context.close()
                context = None
        except Exception:
            if context: context.close()
            context = None

    if context is None:
        context = browser.new_context()
        page = context.new_page()
        login_flow(page, acc["username"], acc["password"], acc_name)
        page.goto(server_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)

    extend_time(page, acc_name)
    start_server_if_stopped(page, acc_name)

    try:
        context.storage_state(path=state_file)
    except Exception:
        pass
    context.close()


def main():
    log("SYSTEM", "🚀 اجرای چرخه همگام‌سازی آغاز شد.")
    accounts = fetch_remote_accounts()
    if not accounts:
        log("FATAL", "هیچ حسابی دریافت نشد. چرخه متوقف شد.")
        return

    log("SYSTEM", f"در حال اجرای فرآیند برای {len(accounts)} سرور...")
    with sync_playwright() as p:
        browser = p.chromium.launch(
