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

# Auto features
HOURLY_ENABLED = True                 # cập nhật mỗi giờ
ALERTS_ENABLED = True                 # cảnh báo biến động mạnh
DAILY_SUMMARY_ENABLED = True          # tổng kết đầu/cuối ngày

# Schedule time (VN)
DAILY_OPEN_HOUR = 8                   # tổng kết đầu ngày: 08:00
DAILY_CLOSE_HOUR = 17                 # tổng kết cuối ngày: 17:00

# Monitor interval for alerts (seconds)
ALERT_POLL_SECONDS = 180              # 3 phút check biến động

# Threshold for strong move (VND/lượng) - giá BÁN
THRESHOLD_BAR_SELL = 800_000          # vàng miếng: 800k/lượng
THRESHOLD_RING_SELL = 800_000         # nhẫn 9999: 800k/lượng

# Telegram networking
TG_CONNECT_TIMEOUT = 10
TG_READ_TIMEOUT = 35
UPDATES_LONGPOLL = 35

# Web networking
WEB_TIMEOUT = 20
CACHE_TTL = 12  # seconds

# Storage files
SUBSCRIBERS_FILE = "gold_subscribers.json"
STATE_FILE = "gold_state.json"

# ==========================================================
# TIMEZONE (không cần tzdata)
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

def today_key() -> str:
    return now_vn().strftime("%Y-%m-%d")

def hour_key() -> str:
    return now_vn().strftime("%Y-%m-%d %H")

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
# SOURCES (official / uy tín)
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

# ==========================================================
# JSON STORAGE
# ==========================================================
_io_lock = threading.Lock()

def load_json(path: str, default: Any) -> Any:
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return default

def save_json(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def get_subs() -> Dict[str, Any]:
    return load_json(SUBSCRIBERS_FILE, {"subs": {}})

def set_subs(d: Dict[str, Any]) -> None:
    save_json(SUBSCRIBERS_FILE, d)

def subscribe(chat_id: Any) -> None:
    with _io_lock:
        d = get_subs()
        d.setdefault("subs", {})[str(chat_id)] = {"enabled": True, "since": fmt_dt()}
        set_subs(d)

def unsubscribe(chat_id: Any) -> None:
    with _io_lock:
        d = get_subs()
        if str(chat_id) in d.get("subs", {}):
            d["subs"][str(chat_id)]["enabled"] = False
            set_subs(d)

def list_subscribers() -> List[int]:
    d = get_subs()
    subs = d.get("subs", {})
    out = []
    for cid_str, meta in subs.items():
        if meta.get("enabled"):
            try:
                out.append(int(cid_str))
            except Exception:
                continue
    return out

def get_state() -> Dict[str, Any]:
    return load_json(STATE_FILE, {})

def set_state(s: Dict[str, Any]) -> None:
    save_json(STATE_FILE, s)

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
        d = tg_call("sendMessage", payload=payload, read_timeout=25)
        if not d.get("ok"):
            log.error(f"Telegram send failed: {d.get('error_code')} | {d.get('description')}")
            return False
    return True

def tg_answer_callback(cq_id: str, text: str = "") -> None:
    tg_call("answerCallbackQuery", payload={"callback_query_id": cq_id, "text": text}, read_timeout=15)

# ==========================================================
# UI
# ==========================================================
def kb_main() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🟡 Vàng miếng", "callback_data": "BAR"},
                {"text": "💍 Nhẫn 9999", "callback_data": "RING"},
            ],
            [
                {"text": "📋 Cả 2", "callback_data": "ALL"},
                {"text": "🔄 Làm mới", "callback_data": "REFRESH"},
            ],
        ]
    }

# ==========================================================
# FETCHERS (official / uy tín)
# ==========================================================
def fetch_sjc_bar_hcm() -> Optional[PriceQuote]:
    # SJC: nghìn đồng/lượng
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

        return PriceQuote("SJC (HCM)", INSTR_BAR, buy, sell, updated, SJC_BIEUDO_URL)
    except Exception as e:
        log.warning(f"SJC fetch error: {e}")
        return None

def fetch_doji_hcm() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    # DOJI: nghìn/chỉ -> VND/lượng = token*1000*10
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
            return token * 1000 * 10

        m_bar = re.search(r"SJC\s*-\s*Bán\s*Lẻ\s+(\d{4,6})\s+(\d{4,6})", section, re.I)
        if m_bar:
            buy_t = parse_num_token(m_bar.group(1))
            sell_t = parse_num_token(m_bar.group(2))
            if buy_t and sell_t:
                buy = token_to_luong(buy_t)
                sell = token_to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("DOJI (HCM)", INSTR_BAR, buy, sell, updated, DOJI_URL))

        m_ring = re.search(r"Nhẫn\s*Tròn\s*9999.*?Bán\s*Lẻ\s+(\d{4,6})\s+(\d{4,6})", section, re.I)
        if m_ring:
            buy_t = parse_num_token(m_ring.group(1))
            sell_t = parse_num_token(m_ring.group(2))
            if buy_t and sell_t:
                buy = token_to_luong(buy_t)
                sell = token_to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("DOJI (Nhẫn HTV)", INSTR_RING, buy, sell, updated, DOJI_URL))

    except Exception as e:
        log.warning(f"DOJI fetch error: {e}")
    return out

def fetch_pnj() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    # PNJ API: nghìn/lượng -> *1000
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

        # SJC HCM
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
                                out.append(PriceQuote("PNJ (HCM)", INSTR_BAR, buy, sell, updated_text, PNJ_WEB))
                break

        # Nhẫn 999.9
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
    # BTMC: nghìn/chỉ -> token*1000*10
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
# CACHE + COLLECT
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

# ==========================================================
# PICK PRIMARY QUOTE (để alert / summary)
# ==========================================================
PREF_BAR = ["SJC (HCM)", "DOJI (HCM)", "PNJ (HCM)", "BTMC"]
PREF_RING = ["DOJI (Nhẫn HTV)", "PNJ (Nhẫn 999.9)", "BTMC (Nhẫn 999.9)"]

def pick_primary(quotes: List[PriceQuote], pref: List[str]) -> Optional[PriceQuote]:
    if not quotes:
        return None
    by = {q.source: q for q in quotes}
    for name in pref:
        if name in by:
            return by[name]
    return quotes[0]

# ==========================================================
# MESSAGE (đẹp, rõ, CHỈ trước - LƯỢNG sau; không có tham chiếu)
# ==========================================================
ORDER = [
    "SJC (HCM)",
    "DOJI (HCM)",
    "PNJ (HCM)",
    "BTMC",
    "DOJI (Nhẫn HTV)",
    "PNJ (Nhẫn 999.9)",
    "BTMC (Nhẫn 999.9)",
]

def sort_quotes(quotes: List[PriceQuote]) -> List[PriceQuote]:
    idx = {name: i for i, name in enumerate(ORDER)}
    return sorted(quotes, key=lambda q: idx.get(q.source, 999))

def render_source_block(q: PriceQuote) -> str:
    updated = f"  <i>({q.updated})</i>" if q.updated else ""
    msg = f"🏷️ <b>{q.source.upper()}</b>{updated}\n"
    msg += "• <b>CHỈ</b>\n"
    msg += f"  💰 <b>MUA</b>: <code>{fmt_vnd(q.buy_chi)}</code> đ/chỉ\n"
    msg += f"  💵 <b>BÁN</b>: <code>{fmt_vnd(q.sell_chi)}</code> đ/chỉ\n"
    msg += "• <b>LƯỢNG</b>\n"
    msg += f"  💰 <b>MUA</b>: <code>{fmt_vnd(q.buy_luong)}</code> đ/lượng\n"
    msg += f"  💵 <b>BÁN</b>: <code>{fmt_vnd(q.sell_luong)}</code> đ/lượng\n"
    msg += f"🟦 <a href='{q.url}'>Nguồn</a>"
    return msg

def build_instrument_message(title: str, icon: str, quotes: List[PriceQuote]) -> str:
    if not quotes:
        return f"⚠️ <b>KHÔNG LẤY ĐƯỢC {title}</b>\nBấm <b>🔄 Làm mới</b> sau ít phút."

    quotes = sort_quotes(quotes)
    msg = f"{icon} <b>{title}</b>\n"
    msg += f"🕒 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
    msg += "\n\n──────────────\n\n".join(render_source_block(q) for q in quotes)
    return msg

def msg_bar(quotes: List[PriceQuote]) -> str:
    return build_instrument_message("VÀNG MIẾNG SJC", "🟡", quotes)

def msg_ring(quotes: List[PriceQuote]) -> str:
    return build_instrument_message("VÀNG NHẪN 9999", "💍", quotes)

def msg_all(allq: Dict[str, List[PriceQuote]]) -> str:
    return msg_bar(allq.get(INSTR_BAR, [])) + "\n\n════════════════════\n\n" + msg_ring(allq.get(INSTR_RING, []))

def msg_hourly_compact(allq: Dict[str, List[PriceQuote]]) -> str:
    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)

    msg = f"🕐 <b>CẬP NHẬT GIÁ VÀNG</b>\n<i>{fmt_dt()}</i>\n━━━━━━━━━━━━━━━━━━━━\n"

    if bar_q:
        msg += f"\n🟡 <b>VÀNG MIẾNG</b> • <b>{bar_q.source}</b>\n"
        msg += f"CHỈ:  💰 <b>MUA</b> <code>{fmt_vnd(bar_q.buy_chi)}</code>  |  💵 <b>BÁN</b> <code>{fmt_vnd(bar_q.sell_chi)}</code>\n"
        msg += f"LƯỢNG: 💰 <b>MUA</b> <code>{fmt_vnd(bar_q.buy_luong)}</code> |  💵 <b>BÁN</b> <code>{fmt_vnd(bar_q.sell_luong)}</code>\n"
        msg += f"🟦 <a href='{bar_q.url}'>Nguồn</a>\n"

    if ring_q:
        msg += f"\n💍 <b>NHẪN 9999</b> • <b>{ring_q.source}</b>\n"
        msg += f"CHỈ:  💰 <b>MUA</b> <code>{fmt_vnd(ring_q.buy_chi)}</code>  |  💵 <b>BÁN</b> <code>{fmt_vnd(ring_q.sell_chi)}</code>\n"
        msg += f"LƯỢNG: 💰 <b>MUA</b> <code>{fmt_vnd(ring_q.buy_luong)}</code> |  💵 <b>BÁN</b> <code>{fmt_vnd(ring_q.sell_luong)}</code>\n"
        msg += f"🟦 <a href='{ring_q.url}'>Nguồn</a>\n"

    if not bar_q and not ring_q:
        msg += "\n⚠️ <b>Không lấy được dữ liệu</b> • bấm <b>🔄 Làm mới</b>."

    return msg

# ==========================================================
# DAILY STATS (đầu/cuối ngày)
# ==========================================================
def _ensure_day(state: Dict[str, Any]) -> Dict[str, Any]:
    d = today_key()
    day = state.get("day", {})
    if day.get("date") != d:
        state["day"] = {
            "date": d,
            "bar": {},
            "ring": {},
            "sent_open": False,
            "sent_close": False,
        }
    return state

def update_day_stats(state: Dict[str, Any], instr: str, q: PriceQuote) -> Dict[str, Any]:
    state = _ensure_day(state)
    box = state["day"].get("bar" if instr == INSTR_BAR else "ring", {})
    # track close every update; high/low on sell
    sell = q.sell_luong
    if "high_sell" not in box or sell > box["high_sell"]:
        box["high_sell"] = sell
    if "low_sell" not in box or sell < box["low_sell"]:
        box["low_sell"] = sell

    box["close_buy"] = q.buy_luong
    box["close_sell"] = q.sell_luong
    box["close_at"] = fmt_dt()

    state["day"]["bar" if instr == INSTR_BAR else "ring"] = box
    return state

def set_day_open(state: Dict[str, Any], instr: str, q: PriceQuote) -> Dict[str, Any]:
    state = _ensure_day(state)
    box = state["day"].get("bar" if instr == INSTR_BAR else "ring", {})
    if "open_sell" not in box:
        box["open_buy"] = q.buy_luong
        box["open_sell"] = q.sell_luong
        box["open_at"] = fmt_dt()
        box["high_sell"] = q.sell_luong
        box["low_sell"] = q.sell_luong
        state["day"]["bar" if instr == INSTR_BAR else "ring"] = box
    return state

def build_daily_open_message(allq: Dict[str, List[PriceQuote]]) -> str:
    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)
    msg = f"🌅 <b>TỔNG KẾT ĐẦU NGÀY</b>\n<i>{fmt_dt()}</i>\n━━━━━━━━━━━━━━━━━━━━\n"
    if bar_q:
        msg += f"\n🟡 <b>VÀNG MIẾNG</b> • <b>{bar_q.source}</b>\n"
        msg += f"CHỈ:  💰 <b>MUA</b> <code>{fmt_vnd(bar_q.buy_chi)}</code> | 💵 <b>BÁN</b> <code>{fmt_vnd(bar_q.sell_chi)}</code>\n"
        msg += f"LƯỢNG: 💰 <b>MUA</b> <code>{fmt_vnd(bar_q.buy_luong)}</code> | 💵 <b>BÁN</b> <code>{fmt_vnd(bar_q.sell_luong)}</code>\n"
        msg += f"🟦 <a href='{bar_q.url}'>Nguồn</a>\n"
    if ring_q:
        msg += f"\n💍 <b>NHẪN 9999</b> • <b>{ring_q.source}</b>\n"
        msg += f"CHỈ:  💰 <b>MUA</b> <code>{fmt_vnd(ring_q.buy_chi)}</code> | 💵 <b>BÁN</b> <code>{fmt_vnd(ring_q.sell_chi)}</code>\n"
        msg += f"LƯỢNG: 💰 <b>MUA</b> <code>{fmt_vnd(ring_q.buy_luong)}</code> | 💵 <b>BÁN</b> <code>{fmt_vnd(ring_q.sell_luong)}</code>\n"
        msg += f"🟦 <a href='{ring_q.url}'>Nguồn</a>\n"
    if not bar_q and not ring_q:
        msg += "\n⚠️ <b>Không lấy được dữ liệu</b>."
    return msg

def build_daily_close_message(state: Dict[str, Any]) -> str:
    state = _ensure_day(state)
    day = state["day"]
    msg = f"🌙 <b>TỔNG KẾT CUỐI NGÀY</b>\n<i>{fmt_dt()}</i>\n━━━━━━━━━━━━━━━━━━━━\n"

    def block(label: str, box: Dict[str, Any]) -> str:
        if not box:
            return f"\n{label}\n⚠️ Không đủ dữ liệu."
        o = box.get("open_sell")
        c = box.get("close_sell")
        hi = box.get("high_sell")
        lo = box.get("low_sell")
        if o is None or c is None or hi is None or lo is None:
            return f"\n{label}\n⚠️ Không đủ dữ liệu."
        diff = c - o
        icon = "📈" if diff > 0 else ("📉" if diff < 0 else "➖")
        sign = "+" if diff > 0 else ""
        return (
            f"\n{label}\n"
            f"• Mở:  <code>{fmt_vnd(o)}</code> đ/lượng\n"
            f"• Cao:  <code>{fmt_vnd(hi)}</code> đ/lượng\n"
            f"• Thấp: <code>{fmt_vnd(lo)}</code> đ/lượng\n"
            f"• Đóng: <code>{fmt_vnd(c)}</code> đ/lượng\n"
            f"• Biến động: {icon} <b><code>{sign}{fmt_vnd(diff)}</code></b> đ/lượng\n"
        )

    msg += block("🟡 <b>VÀNG MIẾNG (giá BÁN)</b>", day.get("bar", {}))
    msg += block("💍 <b>NHẪN 9999 (giá BÁN)</b>", day.get("ring", {}))
    return msg

# ==========================================================
# BROADCAST
# ==========================================================
def broadcast(text: str, reply_markup: Optional[dict] = None) -> None:
    subs = list_subscribers()
    if not subs:
        return
    for cid in subs:
        ok = tg_send(cid, text, reply_markup=reply_markup)
        if not ok:
            # auto disable if blocked/unavailable
            unsubscribe(cid)

# ==========================================================
# SCHEDULER (hourly + daily)
# ==========================================================
def scheduler_loop() -> None:
    log.info("⏰ Scheduler started")
    while True:
        try:
            now = now_vn()
            st = get_state()
            st = _ensure_day(st)

            # HOURLY (top of hour)
            if HOURLY_ENABLED and now.minute == 0:
                hk = hour_key()
                if st.get("last_hourly_key") != hk:
                    allq = collect_all_quotes()
                    msg = msg_hourly_compact(allq)
                    broadcast(msg, reply_markup=kb_main())
                    st["last_hourly_key"] = hk
                    set_state(st)

            # DAILY OPEN
            if DAILY_SUMMARY_ENABLED and now.hour == DAILY_OPEN_HOUR and now.minute == 0:
                st = get_state()
                st = _ensure_day(st)
                if not st["day"].get("sent_open"):
                    allq = collect_all_quotes()
                    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
                    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)
                    if bar_q:
                        st = set_day_open(st, INSTR_BAR, bar_q)
                    if ring_q:
                        st = set_day_open(st, INSTR_RING, ring_q)

                    broadcast(build_daily_open_message(allq), reply_markup=kb_main())
                    st["day"]["sent_open"] = True
                    set_state(st)

            # DAILY CLOSE
            if DAILY_SUMMARY_ENABLED and now.hour == DAILY_CLOSE_HOUR and now.minute == 0:
                st = get_state()
                st = _ensure_day(st)
                if not st["day"].get("sent_close"):
                    broadcast(build_daily_close_message(st), reply_markup=kb_main())
                    st["day"]["sent_close"] = True
                    set_state(st)

        except Exception as e:
            log.error(f"Scheduler error: {e}")

        time.sleep(20)

# ==========================================================
# ALERT MONITOR (strong move)
# ==========================================================
def alert_monitor_loop() -> None:
    log.info("🚨 Alert monitor started")
    while True:
        try:
            if not ALERTS_ENABLED:
                time.sleep(ALERT_POLL_SECONDS)
                continue

            allq = collect_all_quotes()
            bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
            ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)

            st = get_state()
            st = _ensure_day(st)

            # Update day stats every run (if we have data)
            if bar_q:
                st = update_day_stats(st, INSTR_BAR, bar_q)
            if ring_q:
                st = update_day_stats(st, INSTR_RING, ring_q)

            # Alert compare with last seen sell
            def check(instr: str, q: PriceQuote, threshold: int, icon: str, title: str) -> None:
                key = f"last_sell_{instr}"
                prev = st.get(key)
                if prev is None:
                    st[key] = q.sell_luong
                    return

                diff = q.sell_luong - int(prev)
                if abs(diff) >= threshold:
                    trend = "📈" if diff > 0 else "📉"
                    sign = "+" if diff > 0 else ""
                    msg = (
                        f"⚠️ <b>BIẾN ĐỘNG MẠNH</b> {trend}\n"
                        f"{icon} <b>{title}</b> • <b>{q.source}</b>\n"
                        f"🕒 <i>{fmt_dt()}</i>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"• BÁN (CHỈ):  <code>{fmt_vnd(q.sell_chi)}</code> đ/chỉ\n"
                        f"• BÁN (LƯỢNG): <code>{fmt_vnd(q.sell_luong)}</code> đ/lượng\n"
                        f"• Thay đổi: <b><code>{sign}{fmt_vnd(diff)}</code></b> đ/lượng\n"
                        f"🟦 <a href='{q.url}'>Nguồn</a>"
                    )
                    broadcast(msg, reply_markup=kb_main())
                    st[key] = q.sell_luong  # update after alert
                else:
                    # update baseline slowly (optional) — keep prev to detect real jump
                    pass

            if bar_q:
                check(INSTR_BAR, bar_q, THRESHOLD_BAR_SELL, "🟡", "VÀNG MIẾNG SJC")
            if ring_q:
                check(INSTR_RING, ring_q, THRESHOLD_RING_SELL, "💍", "NHẪN 9999")

            set_state(st)

        except Exception as e:
            log.error(f"Alert monitor error: {e}")

        time.sleep(ALERT_POLL_SECONDS)

# ==========================================================
# UPDATES LOOP (commands + buttons)
# ==========================================================
def handle_updates_forever() -> None:
    log.info("📱 Updates handler started")
    offset = 0

    while True:
        try:
            d = tg_call(
                "getUpdates",
                params={"offset": offset + 1, "timeout": UPDATES_LONGPOLL},
                read_timeout=UPDATES_LONGPOLL + 15,
            )
            if not d.get("ok"):
                time.sleep(2)
                continue

            for upd in d.get("result", []):
                offset = upd.get("update_id", offset)

                # Buttons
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

                # Text commands
                msg = upd.get("message", {})
                text = (msg.get("text") or "").strip()
                if not text:
                    continue

                cid = msg["chat"]["id"]
                cmd = text.split()[0].lower()

                if cmd == "/start":
                    subscribe(cid)
                    tg_send(
                        cid,
                        "✅ <b>Đã bật theo dõi</b>\n"
                        "• ⏰ Cập nhật mỗi giờ\n"
                        "• 🚨 Cảnh báo biến động mạnh\n"
                        f"• 🌅 Tổng kết {DAILY_OPEN_HOUR:02d}:00 & 🌙 {DAILY_CLOSE_HOUR:02d}:00\n\n"
                        "Chọn loại vàng bên dưới 👇",
                        reply_markup=kb_main()
                    )

                elif cmd in ("/stop", "/off", "/unsubscribe"):
                    unsubscribe(cid)
                    tg_send(cid, "🔕 <b>Đã tắt theo dõi</b>\nGõ /start để bật lại.", reply_markup=kb_main())

                elif cmd in ("/mieng", "/sjc", "/vangmieng"):
                    allq = collect_all_quotes()
                    tg_send(cid, msg_bar(allq.get(INSTR_BAR, [])), reply_markup=kb_main())

                elif cmd in ("/nhan", "/nhan9999", "/ring"):
                    allq = collect_all_quotes()
                    tg_send(cid, msg_ring(allq.get(INSTR_RING, [])), reply_markup=kb_main())

                elif cmd in ("/all", "/vang", "/gold"):
                    allq = collect_all_quotes()
                    tg_send(cid, msg_all(allq), reply_markup=kb_main())

                else:
                    tg_send(cid, "Chọn nhanh bằng nút bên dưới 👇", reply_markup=kb_main())

        except Exception as e:
            log.error(f"Updates loop error: {e}")
            time.sleep(2)

# ==========================================================
# FLASK HEALTHCHECK
# ==========================================================
app = Flask(__name__)

@app.route("/")
def home():
    return {
        "status": "online",
        "service": "Gold Watch",
        "time": fmt_dt(),
        "features": {
            "hourly": HOURLY_ENABLED,
            "alerts": ALERTS_ENABLED,
            "daily_summary": DAILY_SUMMARY_ENABLED,
        }
    }

@app.route("/health")
def health():
    return {"status": "healthy", "timestamp": now_vn().isoformat()}

# ==========================================================
# MAIN
# ==========================================================
if __name__ == "__main__":
    log.info("🚀 Starting Gold Watch...")

    me = tg_call("getMe", read_timeout=20)
    if me.get("ok"):
        log.info(f"✅ Telegram connected: @{me.get('result', {}).get('username')}")
    else:
        log.warning(f"⚠️ Telegram connection issue: {me.get('description')}")

    # Flask
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=PORT, debug=False),
        daemon=True
    ).start()
    log.info(f"✅ Flask running on port {PORT}")

    # Background: scheduler + alert monitor
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=alert_monitor_loop, daemon=True).start()
    log.info("✅ Scheduler + Alert monitor started")

    # Telegram updates loop (blocking)
    handle_updates_forever()
