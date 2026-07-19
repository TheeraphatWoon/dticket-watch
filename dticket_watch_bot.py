#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
บอทแจ้งเตือน Telegram สำหรับตรวจสอบที่นั่งรถไฟว่างบน D-Ticket (การรถไฟแห่งประเทศไทย)
เส้นทาง: กรุงเทพอภิวัฒน์ -> ชุมพร
ดูรายละเอียดวิธีตั้งค่าใน README.md
"""

import io
import json
import os
import re
import sys
import time
from datetime import date, datetime

import requests
from playwright.sync_api import sync_playwright

# ============================= CONFIG =============================

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "PUT_YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "PUT_YOUR_CHAT_ID_HERE")

ORIGIN_ID = "1679"     # สถานีกลางกรุงเทพอภิวัฒน์
DEST_ID = "278"        # ชุมพร

# วันที่ต้องการเดินทาง (เฉพาะวันที่ในเดือน/ปีปัจจุบันตอนรันสคริปต์ - กรกฎาคม 2569)
TARGET_DAYS = [24, 25, 26]

# หลังวันที่นี้ (ปฏิทินจริง) จะไม่สแกนอีกต่อไป กันลืมปิด workflow แล้วมันรันฟรีทิ้งไว้เฉยๆ
STOP_SCANNING_AFTER = date(2026, 7, 26)

# กรองประเภทที่นั่ง: ตัดชั้น 3 พัดลม / ชั้น 2 พัดลมทิ้ง, เอาเฉพาะตู้ปรับอากาศ (นั่งหรือนอนก็ได้)
EXCLUDE_KEYWORDS = ["พัดลม"]
INCLUDE_KEYWORDS = ["ปรับอากาศ"]

# ใช้เฉพาะตอนรันแบบ loop ค้างไว้เองในเครื่อง (RUN_FOREVER=1) ถ้ารันผ่าน GitHub Actions
# แต่ละ workflow run จะสแกนแค่ 1 รอบแล้วจบ (ตัว schedule ของ Actions เป็นคนสั่งให้รันซ้ำเอง)
POLL_INTERVAL_SECONDS = 300
ALERT_COOLDOWN_SECONDS = 600    # แจ้งเตือนซ้ำสำหรับที่นั่งเดิมที่ยังว่างอยู่ ทุกๆ กี่วินาที
HEADLESS = True                 # ตั้งเป็น False ถ้าอยากเห็นเบราว์เซอร์ทำงานจริง (รันในเครื่องเท่านั้น)

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_state.json")
HOME_URL = "https://dticket.railway.co.th/DTicketPublicWeb/home/Home"
BOOKING_URL_HINT = "https://dticket.railway.co.th/DTicketPublicWeb/home/Home"

# ====================================================================


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def send_telegram(text):
    if "PUT_YOUR" in TELEGRAM_BOT_TOKEN or "PUT_YOUR" in TELEGRAM_CHAT_ID:
        log("!! ยังไม่ได้ตั้งค่า TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID - ข้ามการส่งข้อความ")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": True},
            timeout=15,
        )
        if r.status_code != 200:
            log(f"[telegram] error {r.status_code}: {r.text}")
    except Exception as e:
        log(f"[telegram] exception: {e}")


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def accept_cookies_if_present(page):
    try:
        page.click("text=Accept All", timeout=3000)
    except Exception:
        pass


def do_search(page, day):
    """ไปหน้าแรก กรอกต้นทาง/ปลายทาง/วันที่ แล้วกดค้นหา -> อยู่ที่หน้ารายการขบวนรถ"""
    page.goto(HOME_URL, wait_until="load", timeout=60000)
    page.wait_for_selector("#province_start_all", timeout=20000)
    page.select_option("#province_start_all", ORIGIN_ID)
    page.select_option("#province_end_all", DEST_ID)
    page.click("#date_start_all")
    page.wait_for_selector(".datepicker.dropdown-menu:visible", timeout=5000)
    page.click(
        f".datepicker.dropdown-menu:visible td.day:not(.disabled):not(.old):not(.new) >> text='{day}'"
    )
    with page.expect_navigation(timeout=20000, wait_until="load"):
        page.locator(".bt-search").first.click()
    page.wait_for_selector(".booking-box", timeout=20000)


def get_trains(page):
    rows = page.eval_on_selector_all(".booking-box", "els => els.map(e => e.innerText)")
    trains = []
    for t in rows:
        dep = re.search(r"เวลาออก\s*([0-9:]+)", t)
        arr = re.search(r"เวลาถึง\s*([0-9:]+)", t)
        typ = re.search(r"ประเภท\s*(.+?)\s*ขบวนที่", t, re.S)
        no = re.search(r"ขบวนที่\s*([0-9A-Za-z]+)", t)
        trains.append(
            {
                "dep": dep.group(1) if dep else "?",
                "arr": arr.group(1) if arr else "?",
                "type": typ.group(1).strip() if typ else "?",
                "no": no.group(1) if no else "?",
            }
        )
    return trains


def check_train_classes(page, index):
    """กด 'เลือก' ที่ขบวนลำดับที่ index (0-based) แล้วอ่านรายการชั้นที่นั่งของขบวนนั้น"""
    buttons = page.locator("button:has-text('เลือก'), a:has-text('เลือก')")
    buttons.nth(index).click()
    page.wait_for_selector(".choose-box--top", timeout=15000)
    time.sleep(0.4)
    boxes = page.eval_on_selector_all(
        ".choose-box--top", "els => els.map(e => ({cls: e.className, text: e.innerText}))"
    )
    results = []
    for b in boxes:
        text = b["text"]
        cls = b["cls"]
        if any(k in text for k in EXCLUDE_KEYWORDS):
            continue
        if not any(k in text for k in INCLUDE_KEYWORDS):
            continue
        sold_out = "disabled-booking-box" in cls
        results.append({"text": text.replace("\n", " | "), "available": not sold_out})
    return results


def scan_once(page, state):
    for day in TARGET_DAYS:
        try:
            do_search(page, day)
        except Exception as e:
            log(f"  [warn] ค้นหาสำหรับวันที่ {day} ไม่สำเร็จ: {e}")
            continue

        trains = get_trains(page)
        log(f"  {day}/07/2569: พบ {len(trains)} ขบวน")

        for i, tmeta in enumerate(trains):
            try:
                do_search(page, day)  # รีเซ็ตกลับไปหน้ารายการขบวนก่อนกดเข้าแต่ละขบวน
                classes = check_train_classes(page, i)
            except Exception as e:
                log(f"  [warn] ตรวจขบวนที่ {tmeta.get('no')} วันที่ {day} ไม่สำเร็จ: {e}")
                continue

            for c in classes:
                key = f"{day}|{tmeta['no']}|{c['text'][:40]}"
                prev = state.get(key, {"available": False, "last_alert": 0})
                now_ts = time.time()

                should_alert = c["available"] and (
                    not prev["available"] or (now_ts - prev.get("last_alert", 0) > ALERT_COOLDOWN_SECONDS)
                )

                if should_alert:
                    msg = (
                        "\U0001F6A8 พบที่นั่งว่าง!\n"
                        f"วันที่ {day} ก.ค. 2569\n"
                        f"ขบวนที่ {tmeta['no']} ({tmeta['type']}) {tmeta['dep']} -> {tmeta['arr']}\n"
                        f"{c['text']}\n"
                        f"รีบเข้าไปจองด่วน: {BOOKING_URL_HINT}"
                    )
                    log(f"  >> แจ้งเตือน: {key}")
                    send_telegram(msg)
                    prev["last_alert"] = now_ts

                prev["available"] = c["available"]
                state[key] = prev

        save_state(state)


def run_one_cycle(state):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        page = browser.new_page()
        page.goto(HOME_URL, wait_until="load", timeout=60000)
        accept_cookies_if_present(page)
        cycle_start = time.time()
        try:
            scan_once(page, state)
        except Exception as e:
            log(f"[error] scan_once ล้มเหลว: {e}")
            send_telegram(f"⚠️ บอทเจอปัญหาระหว่างตรวจสอบ: {e}")
        finally:
            browser.close()
        log(f"ตรวจครบ 1 รอบ ใช้เวลา {time.time() - cycle_start:.0f} วินาที")


def main():
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    if date.today() > STOP_SCANNING_AFTER:
        log(f"เลยวันที่ {STOP_SCANNING_AFTER} มาแล้ว ข้ามการสแกน (ไปปิด/ลบ workflow ได้เลย)")
        return

    state = load_state()
    log("เริ่มตรวจสอบที่นั่งรถไฟ กรุงเทพอภิวัฒน์ -> ชุมพร")

    if os.environ.get("ANNOUNCE_START") == "true":
        send_telegram(
            "✅ บอทตรวจสอบที่นั่งรถไฟ กรุงเทพอภิวัฒน์ -> ชุมพร (24-26 ก.ค. 2569) ทำงานแล้ว\n"
            "จะแจ้งเตือนเมื่อพบที่นั่งชั้นปรับอากาศ (นั่งหรือนอน) ว่าง"
        )

    if os.environ.get("RUN_FOREVER") == "1":
        # สำหรับรันค้างไว้เองในเครื่อง (ไม่ใช้ผ่าน GitHub Actions)
        while True:
            run_one_cycle(state)
            log(f"พักต่ออีก {POLL_INTERVAL_SECONDS} วินาที")
            time.sleep(POLL_INTERVAL_SECONDS)
    else:
        # โหมดปกติ: สแกน 1 รอบแล้วจบ (ใช้กับ GitHub Actions ที่ schedule จะมาเรียกซ้ำเอง)
        run_one_cycle(state)


if __name__ == "__main__":
    main()
