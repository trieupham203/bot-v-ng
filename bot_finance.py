# -*- coding: utf-8 -*-
import os
import re
import time
import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask

# ==========================================================
# CONFIG (GIỮ NGUYÊN TOKEN)
# ==========================================================
TELEGRAM_BOT_TOKEN = "8086252593:AAHrzxIVxZ3J-P6R6_IfrM1tyNcthuKsroU"
PORT = int(os.environ.get("PORT", 10000))

TG_CONNECT_TIMEOUT = 10
TG_READ_TIMEOUT = 25
UPDATES_LONGPOLL = 35

WEB_TIMEOUT = 20
CACHE_TTL = 12  # seconds

# ==========================================================
# TIMEZONE
# ==========================================================
try:
    from zoneinfo import ZoneInfo
    try:
        VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
    except Exception:
        VN_TZ = timezone(timedelta(hours=7))
except Exception:
    VN_TZ = timezone(timedelta(hours=7))

def now_vn() -> datetime:
    return datetime.now(VN_TZ)

def fmt_dt() -> str:
    return now_vn().strftime("%H:%M • %d/%m/%Y")

# ==========================================================
# LOGGING
# ==========================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger("GOLD_BOT")

# ==========================================================
# HTTP SESSIONS
# ==========================================================
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/html,application/json,*/*",
    "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "Cache-Control": "no-cache",
}

def make_session(total: int, backoff: float) -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=total,
        connect=total,
        read=total,
        backoff_factor=backoff,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers.update(DEFAULT_HEADERS)
    return s

WEB = make_session(total=3, backoff=0.6)
TG_HTTP = make_session(total=3, backoff=0.5)

# ==========================================================
# SOURCES (official/uy tín)
# ==========================================================
SJC_BIEUDO_URL = "https://sjc.com.vn/bieu-do-gia-vang"
DOJI_URL = "https://giavang.doji.vn/"
PNJ_API = "https://edge-api.pnj.io/ecom-frontend/v3/get-gold-price"
PNJ_WEB = "https://www.giavang.pnj.com.vn/"
BTMC_URL = "https://btmc.vn/"

INSTR_BAR = "bar_sjc"
INSTR_RING = "ring_9999"

@dataclass
class PriceQuote:
    source: str
    instrument: str
    buy_luong: int
    sell_luong: int
    updated: str
    url: str

    @property
    def buy_chi(self) -> int:
        return self.buy_luong // 10

    @property
    def sell_chi(self) -> int:
        return self.sell_luong // 10

# ==========================================================
# HELPERS
# ==========================================================
def strip_html(html: str) -> str:
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", " ", html)
    html = re.sub(r"\s+", " ", html).strip()
    return html

def digits_only(s: str) -> str:
    return re.sub(r"[^\d]", "", s or "")

def parse_num_token(s: str) -> Optional[int]:
    token = digits_only(s)
    return int(token) if token else None

def fmt_vnd(n: int) -> str:
    return f"{n:,}".replace(",", ".")

def is_reasonable_luong(n: int) -> bool:
    return 50_000_000 <= n <= 300_000_000

def median_int(values: List[int]) -> int:
    s = sorted(values)
    n = len(s)
    m = n // 2
    return s[m] if n % 2 else (s[m - 1] + s[m]) // 2

# ==========================================================
# TELEGRAM API
# ==========================================================
TG_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

def tg_call(method: str, *, params: Optional[Dict] = None, payload: Optional[Dict] = None,
            read_timeout: int = TG_READ_TIMEOUT) -> Dict:
    url = f"{TG_API}/{method}"
    timeout = (TG_CONNECT_TIMEOUT, read_timeout)
    try:
        if payload is not None:
            r = TG_HTTP.post(url, json=payload, params=params, timeout=timeout)
        else:
            r = TG_HTTP.get(url, params=params, timeout=timeout)
        return r.json()
    except requests.exceptions.Timeout:
        return {"ok": False, "description": "Timeout"}
    except Exception as e:
        return {"ok": False, "description": str(e)}

def tg_send(chat_id: Any, text: str, reply_markup: Optional[dict] = None) -> bool:
    chunks = [text[i:i+3900] for i in range(0, len(text), 3900)] or [""]
    for chunk in chunks:
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        d = tg_call("sendMessage", payload=payload, read_timeout=20)
        if not d.get("ok"):
            log.error(f"Telegram send failed: {d.get('error_code')} | {d.get('description')}")
            return False
    return True

def tg_answer_callback(cq_id: str, text: str = "") -> None:
    tg_call("answerCallbackQuery", payload={"callback_query_id": cq_id, "text": text}, read_timeout=15)

# ==========================================================
# UI (chia rõ mục)
# ==========================================================
def kb_main() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🟡 Vàng miếng", "callback_data": "BAR"},
                {"text": "💍 Nhẫn 9999", "callback_data": "RING"},
            ],
            [
                {"text": "📊 Cả 2", "callback_data": "ALL"},
                {"text": "🔄 Làm mới", "callback_data": "REFRESH"},
            ],
        ]
    }

# ==========================================================
# FETCHERS
# ==========================================================
def fetch_sjc_bar_hcm() -> Optional[PriceQuote]:
    try:
        r = WEB.get(SJC_BIEUDO_URL, timeout=WEB_TIMEOUT)
        txt = strip_html(r.text)

        m = re.search(
            r"Hồ\s*Chí\s*Minh\s+(\d{1,3}(?:[,.]\d{3})+)\s+.*?\s+(\d{1,3}(?:[,.]\d{3})+)",
            txt, re.I
        )
        if not m:
            return None

        buy_k = parse_num_token(m.group(1))
        sell_k = parse_num_token(m.group(2))
        if not buy_k or not sell_k:
            return None

        buy = buy_k * 1000
        sell = sell_k * 1000
        if not (is_reasonable_luong(buy) and is_reasonable_luong(sell)):
            return None

        dm = re.search(r"NGÀY\s+(\d{2}/\d{2}/\d{4})", txt, re.I)
        updated = dm.group(1) if dm else ""

        return PriceQuote("SJC", INSTR_BAR, buy, sell, updated, SJC_BIEUDO_URL)
    except Exception as e:
        log.warning(f"SJC fetch error: {e}")
        return None

def fetch_doji_hcm() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    try:
        r = WEB.get(DOJI_URL, timeout=WEB_TIMEOUT)
        txt = strip_html(r.text)

        um = re.search(r"Cập\s*nh\w*\s*lúc:\s*([0-9]{1,2}:[0-9]{2}\s+\d{2}/\d{2}/\d{4})", txt, re.I)
        updated = um.group(1) if um else ""

        sm = re.search(
            r"Bảng\s*giá\s*tại\s*Hồ\s*Chí\s*Minh(.*?)(Bảng\s*giá\s*tại|$)",
            txt, re.I | re.S
        )
        section = sm.group(1) if sm else txt

        def token_to_luong(token: int) -> int:
            return token * 1000 * 10  # nghìn/chỉ -> VND/lượng

        m_bar = re.search(r"SJC\s*-\s*Bán\s*Lẻ\s+(\d{4,6})\s+(\d{4,6})", section, re.I)
        if m_bar:
            buy_t = parse_num_token(m_bar.group(1))
            sell_t = parse_num_token(m_bar.group(2))
            if buy_t and sell_t:
                buy = token_to_luong(buy_t)
                sell = token_to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("DOJI", INSTR_BAR, buy, sell, updated, DOJI_URL))

        m_ring = re.search(r"Nhẫn\s*Tròn\s*9999.*?Bán\s*Lẻ\s+(\d{4,6})\s+(\d{4,6})", section, re.I)
        if m_ring:
            buy_t = parse_num_token(m_ring.group(1))
            sell_t = parse_num_token(m_ring.group(2))
            if buy_t and sell_t:
                buy = token_to_luong(buy_t)
                sell = token_to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("DOJI (HTV)", INSTR_RING, buy, sell, updated, DOJI_URL))

    except Exception as e:
        log.warning(f"DOJI fetch error: {e}")
    return out

def fetch_pnj() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    try:
        r = WEB.get(PNJ_API, timeout=WEB_TIMEOUT)
        if r.status_code != 200:
            return out
        data = r.json()
        updated_text = str(data.get("updated_text") or "").strip()
        locations = data.get("locations") or []

        def is_hcm(name: str) -> bool:
            n = (name or "").lower()
            return any(k in n for k in ("tphcm", "tp.hcm", "tp hcm", "hồ chí minh", "ho chi minh", "hcm"))

        # SJC in HCM
        for loc in locations:
            if is_hcm(str(loc.get("name", ""))):
                for gt in (loc.get("gold_type") or []):
                    if str(gt.get("name", "")).strip().upper() == "SJC":
                        buy_t = parse_num_token(str(gt.get("gia_mua", "")))
                        sell_t = parse_num_token(str(gt.get("gia_ban", "")))
                        if buy_t and sell_t:
                            buy = buy_t * 1000
                            sell = sell_t * 1000
                            if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                                out.append(PriceQuote("PNJ", INSTR_BAR, buy, sell, updated_text, PNJ_WEB))
                break

        # Ring 999.9 (nhẫn)
        for loc in locations:
            name = str(loc.get("name", "")).lower()
            if "nữ trang" in name:
                for gt in (loc.get("gold_type") or []):
                    n = str(gt.get("name", "")).lower()
                    if "nhẫn" in n and ("999.9" in n or "9999" in n):
                        buy_t = parse_num_token(str(gt.get("gia_mua", "")))
                        sell_t = parse_num_token(str(gt.get("gia_ban", "")))
                        if buy_t and sell_t:
                            buy = buy_t * 1000
                            sell = sell_t * 1000
                            if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                                out.append(PriceQuote("PNJ (Nhẫn 999.9)", INSTR_RING, buy, sell, updated_text, PNJ_WEB))
                        break
                break

    except Exception as e:
        log.warning(f"PNJ fetch error: {e}")
    return out

def fetch_btmc() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    try:
        r = WEB.get(BTMC_URL, timeout=WEB_TIMEOUT)
        txt = strip_html(r.text)

        um = re.search(r"Cập\s*nhật\s*lúc\s+(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2})", txt, re.I)
        updated = um.group(1) if um else ""

        def token_to_luong(token: int) -> int:
            return token * 1000 * 10

        m_bar = re.search(r"VÀNG\s*MIẾNG\s*SJC.*?\(24k\)\s+(\d{4,6})\s+(\d{4,6})", txt, re.I | re.S)
        if m_bar:
            buy_t = parse_num_token(m_bar.group(1))
            sell_t = parse_num_token(m_bar.group(2))
            if buy_t and sell_t:
                buy = token_to_luong(buy_t)
                sell = token_to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("BTMC", INSTR_BAR, buy, sell, updated, BTMC_URL))

        m_ring = re.search(r"NHẪN\s*TRÒN\s*TRƠN.*?999\.9.*?\(24k\)\s+(\d{4,6})\s+(\d{4,6})", txt, re.I | re.S)
        if m_ring:
            buy_t = parse_num_token(m_ring.group(1))
            sell_t = parse_num_token(m_ring.group(2))
            if buy_t and sell_t:
                buy = token_to_luong(buy_t)
                sell = token_to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("BTMC (Nhẫn 999.9)", INSTR_RING, buy, sell, updated, BTMC_URL))

    except Exception as e:
        log.warning(f"BTMC fetch error: {e}")
    return out

# ==========================================================
# AGG + CACHE
# ==========================================================
CACHE: Dict[str, Any] = {"ts": 0.0, "quotes": None}
FETCH_LOCK = threading.Lock()

def collect_all_quotes() -> Dict[str, List[PriceQuote]]:
    ts = time.time()
    if CACHE["quotes"] and (ts - CACHE["ts"] < CACHE_TTL):
        return CACHE["quotes"]

    with FETCH_LOCK:
        bar: List[PriceQuote] = []
        ring: List[PriceQuote] = []

        q_sjc = fetch_sjc_bar_hcm()
        if q_sjc:
            bar.append(q_sjc)

        for q in fetch_doji_hcm():
            (bar if q.instrument == INSTR_BAR else ring).append(q)

        for q in fetch_pnj():
            (bar if q.instrument == INSTR_BAR else ring).append(q)

        for q in fetch_btmc():
            (bar if q.instrument == INSTR_BAR else ring).append(q)

        out = {INSTR_BAR: bar, INSTR_RING: ring}
        CACHE["ts"] = ts
        CACHE["quotes"] = out
        return out

def reference_price(quotes: List[PriceQuote]) -> Optional[Tuple[int, int]]:
    if not quotes:
        return None

    # ưu tiên SJC cho vàng miếng nếu có
    sjc = next((q for q in quotes if q.source == "SJC"), None)
    if sjc:
        return sjc.buy_luong, sjc.sell_luong

    buys = [q.buy_luong for q in quotes if is_reasonable_luong(q.buy_luong)]
    sells = [q.sell_luong for q in quotes if is_reasonable_luong(q.sell_luong)]
    if not buys or not sells:
        return None
    return median_int(buys), median_int(sells)

# ==========================================================
# MESSAGE (CHỈ TRƯỚC - LƯỢNG SAU, chia mục rõ)
# ==========================================================
def sources_line(quotes: List[PriceQuote]) -> str:
    seen: Dict[str, str] = {}
    for q in quotes:
        seen[q.source] = q.url

    order = ["SJC", "DOJI", "DOJI (HTV)", "PNJ", "PNJ (Nhẫn 999.9)", "BTMC", "BTMC (Nhẫn 999.9)"]
    parts = []
    for name in order:
        if name in seen:
            parts.append(f"<a href='{seen[name]}'>{name}</a>")
    if not parts:
        parts = [f"<a href='{q.url}'>{q.source}</a>" for q in quotes[:4]]
    return "🔗 " + " • ".join(parts)

def detail_lines(quotes: List[PriceQuote]) -> str:
    lines = []
    for q in quotes:
        lines.append(
            f"• <b>{q.source}</b>\n"
            f"  CHỈ: <code>{fmt_vnd(q.buy_chi)}</code> / <code>{fmt_vnd(q.sell_chi)}</code>\n"
            f"  LƯỢNG: <code>{fmt_vnd(q.buy_luong)}</code> / <code>{fmt_vnd(q.sell_luong)}</code>"
        )
    return "\n".join(lines)

def block(title: str, ref: Tuple[int, int], quotes: List[PriceQuote]) -> str:
    buy, sell = ref
    spread = sell - buy

    msg = f"{title}\n"
    msg += f"🕒 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n"

    # CHỈ TRƯỚC
    msg += "<b>GIÁ THAM CHIẾU</b>\n"
    msg += f"CHỈ:  Mua <b><code>{fmt_vnd(buy//10)}</code></b>  |  Bán <b><code>{fmt_vnd(sell//10)}</code></b>\n"
    msg += f"LƯỢNG: Mua <b><code>{fmt_vnd(buy)}</code></b>  |  Bán <b><code>{fmt_vnd(sell)}</code></b>\n"
    msg += f"Chênh: <code>{fmt_vnd(spread)}</code> đ/lượng\n\n"

    msg += "<b>THEO TỪNG NGUỒN</b>\n"
    msg += detail_lines(quotes)
    msg += "\n\n" + sources_line(quotes)
    return msg

def msg_bar(quotes: List[PriceQuote]) -> str:
    if not quotes:
        return (
            "⚠️ <b>Không lấy được giá VÀNG MIẾNG</b>\n"
            "Bấm <b>Làm mới</b> sau ít phút.\n\n"
            f"🔗 <a href='{SJC_BIEUDO_URL}'>SJC</a> • <a href='{DOJI_URL}'>DOJI</a> • <a href='{PNJ_WEB}'>PNJ</a> • <a href='{BTMC_URL}'>BTMC</a>"
        )
    ref = reference_price(quotes)
    if not ref:
        return "⚠️ <b>Dữ liệu VÀNG MIẾNG chưa đủ</b>. Bấm <b>Làm mới</b>."
    return block("🟡 <b>VÀNG MIẾNG SJC</b>", ref, quotes)

def msg_ring(quotes: List[PriceQuote]) -> str:
    if not quotes:
        return (
            "⚠️ <b>Không lấy được giá NHẪN 9999</b>\n"
            "Bấm <b>Làm mới</b> sau ít phút.\n\n"
            f"🔗 <a href='{DOJI_URL}'>DOJI</a> • <a href='{PNJ_WEB}'>PNJ</a> • <a href='{BTMC_URL}'>BTMC</a>"
        )
    ref = reference_price(quotes)
    if not ref:
        return "⚠️ <b>Dữ liệu NHẪN 9999 chưa đủ</b>. Bấm <b>Làm mới</b>."
    return block("💍 <b>NHẪN TRÒN 9999</b>", ref, quotes)

def msg_all(allq: Dict[str, List[PriceQuote]]) -> str:
    return (
        msg_bar(allq.get(INSTR_BAR, []))
        + "\n\n"
        + "════════════════════\n\n"
        + msg_ring(allq.get(INSTR_RING, []))
    )

# ==========================================================
# UPDATES LOOP
# ==========================================================
def handle_updates_forever() -> None:
    log.info("📱 Updates handler started")
    offset = 0

    while True:
        try:
            d = tg_call(
                "getUpdates",
                params={"offset": offset + 1, "timeout": UPDATES_LONGPOLL},
                read_timeout=UPDATES_LONGPOLL + 10,
            )
            if not d.get("ok"):
                time.sleep(2)
                continue

            for upd in d.get("result", []):
                offset = upd.get("update_id", offset)

                if "callback_query" in upd:
                    cq = upd["callback_query"]
                    cid = cq.get("message", {}).get("chat", {}).get("id")
                    action = (cq.get("data") or "").upper()
                    if not cid:
                        continue

                    tg_answer_callback(cq["id"], "✅ Đang cập nhật...")

                    allq = collect_all_quotes()
                    if action == "BAR":
                        tg_send(cid, msg_bar(allq.get(INSTR_BAR, [])), reply_markup=kb_main())
                    elif action == "RING":
                        tg_send(cid, msg_ring(allq.get(INSTR_RING, [])), reply_markup=kb_main())
                    else:  # ALL / REFRESH
                        tg_send(cid, msg_all(allq), reply_markup=kb_main())
                    continue

                msg = upd.get("message", {})
                text = (msg.get("text") or "").strip()
                if not text:
                    continue
                cid = msg["chat"]["id"]
                cmd = text.split()[0].lower()

                if cmd == "/start":
                    tg_send(cid, "Chọn loại vàng bạn muốn xem 👇", reply_markup=kb_main())
                elif cmd in ("/mieng", "/sjc"):
                    allq = collect_all_quotes()
                    tg_send(cid, msg_bar(allq.get(INSTR_BAR, [])), reply_markup=kb_main())
                elif cmd in ("/nhan", "/nhan9999"):
                    allq = collect_all_quotes()
                    tg_send(cid, msg_ring(allq.get(INSTR_RING, [])), reply_markup=kb_main())
                elif cmd in ("/all", "/vang"):
                    allq = collect_all_quotes()
                    tg_send(cid, msg_all(allq), reply_markup=kb_main())
                else:
                    tg_send(cid, "Chọn nhanh bằng nút bên dưới 👇", reply_markup=kb_main())

        except Exception as e:
            log.error(f"Updates loop error: {e}")
            time.sleep(2)

# ==========================================================
# FLASK HEALTHCHECK (optional)
# ==========================================================
app = Flask(__name__)

@app.route("/")
def home():
    return {
        "status": "online",
        "service": "Gold Market Watch",
        "time": fmt_dt(),
        "sources": ["SJC", "DOJI", "PNJ", "BTMC"],
    }

@app.route("/health")
def health():
    return {"status": "healthy", "timestamp": now_vn().isoformat()}

# ==========================================================
# MAIN
# ==========================================================
if __name__ == "__main__":
    log.info("🚀 Starting Gold Market Watch...")

    me = tg_call("getMe", read_timeout=15)
    if me.get("ok"):
        log.info(f"✅ Telegram connected: @{me.get('result', {}).get('username')}")
    else:
        log.warning(f"⚠️ Telegram connection issue: {me.get('description')}")

    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=PORT, debug=False),
        daemon=True
    ).start()
    log.info(f"✅ Flask running on port {PORT}")

    handle_updates_forever()
