# -*- coding: utf-8 -*-
import os
import re
import time
import json
import logging
import threading
import signal
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask

# ==========================================================
# CONFIG
# ==========================================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "8086252593:AAHrzxIVxZ3J-P6R6_IfrM1tyNcthuKsroU")
PORT = int(os.environ.get("PORT", 10000))

# Self-ping configuration
SELF_PING_INTERVAL_SEC = 240

def get_render_url():
    if os.environ.get("RENDER_EXTERNAL_URL"):
        return os.environ.get("RENDER_EXTERNAL_URL")
    service_name = os.environ.get("RENDER_SERVICE_NAME", "")
    if service_name:
        return f"https://{service_name}.onrender.com"
    return None

RENDER_EXTERNAL_URL = get_render_url()

# Features
HOURLY_ENABLED = True
ALERTS_ENABLED = True
DAILY_SUMMARY_ENABLED = True

# Schedule (VN time)
DAILY_OPEN_HOUR = 8
DAILY_CLOSE_HOUR = 17
DAILY_WINDOW_MINUTES = 5

# Intervals
ALERT_POLL_SECONDS = 180
WEB_TIMEOUT = 25
CACHE_TTL = 15

# Thresholds
THRESHOLD_BAR_SELL = 800_000
THRESHOLD_RING_SELL = 800_000

# Networking
TG_CONNECT_TIMEOUT = 10
TG_READ_TIMEOUT = 35
UPDATES_LONGPOLL = 35

# Storage
SUBSCRIBERS_FILE = "gold_subscribers.json"
STATE_FILE = "gold_state.json"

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
# GLOBALS
# ==========================================================
shutdown_event = threading.Event()

# ==========================================================
# SELF-PING KEEPER
# ==========================================================
class SelfPingKeeper:
    def __init__(self, session: requests.Session):
        self.session = session
        self.url = RENDER_EXTERNAL_URL.rstrip('/') + '/ping' if RENDER_EXTERNAL_URL else None
        self.ping_count = 0
        self.fail_count = 0
        
    def ping_self(self):
        if not self.url:
            return
            
        try:
            r = self.session.get(self.url, timeout=10)
            if r.status_code == 200:
                self.ping_count += 1
                log.info("🏓 Self-ping OK (#%d)", self.ping_count)
            else:
                self.fail_count += 1
                log.warning("⚠️ Self-ping failed: %d", r.status_code)
        except Exception as e:
            self.fail_count += 1
            log.warning("⚠️ Self-ping error: %s", e)

def run_self_pinger():
    if not RENDER_EXTERNAL_URL:
        log.warning("⚠️ Cannot detect service URL, self-ping disabled")
        return
    
    session = requests.Session()
    session.headers.update({'User-Agent': 'Gold-SelfPing/1.0'})
    keeper = SelfPingKeeper(session)
    
    log.info("🏓 Self-ping keeper started")
    log.info("🌐 Target URL: %s", RENDER_EXTERNAL_URL)
    
    while not shutdown_event.is_set():
        try:
            keeper.ping_self()
            time.sleep(SELF_PING_INTERVAL_SEC)
        except Exception as e:
            log.exception("❌ Self-ping keeper error: %s", e)
            time.sleep(30)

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
# SOURCES
# ==========================================================
SJC_URL = "https://sjc.com.vn/bieu-do-gia-vang"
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
    return re.sub(r"\s+", " ", html).strip()

def digits_only(s: str) -> str:
    return re.sub(r"[^\d]", "", s or "")

def parse_num_token(s: str) -> Optional[int]:
    token = digits_only(s)
    return int(token) if token else None

def fmt_vnd(n: int) -> str:
    return f"{n:,}".replace(",", ".")

def fmt_vnd_short(n: int) -> str:
    """Format ngắn gọn: 15.610 thành 15,61 triệu"""
    trieu = n / 1_000_000
    return f"{trieu:,.2f}".replace(",", ".")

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

def save_json(path: str, data: Any):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        log.error(f"Save error: {e}")

def get_subs() -> Dict:
    return load_json(SUBSCRIBERS_FILE, {"subs": {}})

def set_subs(d: Dict):
    save_json(SUBSCRIBERS_FILE, d)

def subscribe(chat_id: Any):
    with _io_lock:
        d = get_subs()
        d.setdefault("subs", {})[str(chat_id)] = {"enabled": True, "since": fmt_dt()}
        set_subs(d)

def unsubscribe(chat_id: Any):
    with _io_lock:
        d = get_subs()
        if str(chat_id) in d.get("subs", {}):
            d["subs"][str(chat_id)]["enabled"] = False
            set_subs(d)

def list_subscribers() -> List[int]:
    d = get_subs()
    out = []
    for cid_str, meta in d.get("subs", {}).items():
        if meta.get("enabled"):
            try:
                out.append(int(cid_str))
            except Exception:
                pass
    return out

def get_state() -> Dict:
    return load_json(STATE_FILE, {})

def set_state(s: Dict):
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
        try:
            return r.json()
        except Exception:
            return {"ok": False, "description": f"Non-JSON response: {r.text[:300]}"}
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
            log.error(f"❌ Telegram send failed: {d}")
            return False
    return True

def tg_answer_callback(cq_id: str, text: str = ""):
    tg_call("answerCallbackQuery", payload={"callback_query_id": cq_id, "text": text}, read_timeout=15)

# ==========================================================
# UI - MODERN DESIGN
# ==========================================================
def kb_main() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🟡 Vàng Miếng", "callback_data": "BAR"},
                {"text": "💍 Nhẫn 9999", "callback_data": "RING"},
            ],
            [
                {"text": "📊 Tất Cả", "callback_data": "ALL"},
                {"text": "🔄 Làm Mới", "callback_data": "REFRESH"},
            ],
        ]
    }

# ==========================================================
# FETCHERS
# ==========================================================
def fetch_sjc_bar_hcm() -> Optional[PriceQuote]:
    try:
        r = WEB.get(SJC_URL, timeout=WEB_TIMEOUT)
        txt = strip_html(r.text)

        m = re.search(
            r"Hồ\s*Chí\s*Minh\s+(\d{1,3}(?:[,.]\d{3})+)\s+.*?\s+(\d{1,3}(?:[,.]\d{3})+)",
            txt, re.I
        )
        if not m:
            return None

        buy_k = parse_num_token(m.group(1))
        sell_k = parse_num_token(m.group(2))
        if not (buy_k and sell_k):
            return None

        buy, sell = buy_k * 1000, sell_k * 1000
        if not (is_reasonable_luong(buy) and is_reasonable_luong(sell)):
            return None

        dm = re.search(r"(\d{2}/\d{2}/\d{4})", txt)
        updated = dm.group(1) if dm else ""
        return PriceQuote("SJC", INSTR_BAR, buy, sell, updated, SJC_URL)

    except Exception as e:
        log.warning(f"SJC error: {e}")
        return None

def fetch_doji_hcm() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    try:
        r = WEB.get(DOJI_URL, timeout=WEB_TIMEOUT)
        txt = strip_html(r.text)

        um = re.search(r"Cập\s*nh\w*\s*lúc:\s*([0-9]{1,2}:[0-9]{2}\s+\d{2}/\d{2}/\d{4})", txt, re.I)
        updated = um.group(1) if um else ""

        sm = re.search(r"Bảng\s*giá\s*tại\s*Hồ\s*Chí\s*Minh(.*?)(Bảng\s*giá\s*tại|$)", txt, re.I | re.S)
        section = sm.group(1) if sm else txt

        def to_luong(t: int) -> int:
            return t * 10000

        m_bar = re.search(r"SJC\s*-\s*Bán\s*Lẻ\s+(\d{4,6})\s+(\d{4,6})", section, re.I)
        if m_bar:
            buy_t = parse_num_token(m_bar.group(1))
            sell_t = parse_num_token(m_bar.group(2))
            if buy_t and sell_t:
                buy, sell = to_luong(buy_t), to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("DOJI", INSTR_BAR, buy, sell, updated, DOJI_URL))

        m_ring = re.search(r"Nhẫn\s*Tròn\s*9999.*?Bán\s*Lẻ\s+(\d{4,6})\s+(\d{4,6})", section, re.I)
        if m_ring:
            buy_t = parse_num_token(m_ring.group(1))
            sell_t = parse_num_token(m_ring.group(2))
            if buy_t and sell_t:
                buy, sell = to_luong(buy_t), to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("DOJI", INSTR_RING, buy, sell, updated, DOJI_URL))

    except Exception as e:
        log.warning(f"DOJI error: {e}")

    return out

def fetch_pnj() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    try:
        r = WEB.get(PNJ_API, timeout=WEB_TIMEOUT)
        if r.status_code != 200:
            return out

        data = r.json()
        updated = str(data.get("updated_text") or data.get("updatedText") or "").strip()

        locations = data.get("locations") or data.get("data", {}).get("locations") or []

        def is_hcm(name: str) -> bool:
            n = (name or "").lower()
            return any(k in n for k in ("tphcm", "tp.hcm", "hồ chí minh", "hcm"))

        for loc in locations:
            if is_hcm(str(loc.get("name", ""))):
                for gt in (loc.get("gold_type") or loc.get("goldTypes") or []):
                    if str(gt.get("name", "")).strip().upper() == "SJC":
                        buy_t = parse_num_token(str(gt.get("gia_mua") or gt.get("buy") or ""))
                        sell_t = parse_num_token(str(gt.get("gia_ban") or gt.get("sell") or ""))
                        if buy_t and sell_t:
                            buy, sell = buy_t * 1000, sell_t * 1000
                            if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                                out.append(PriceQuote("PNJ", INSTR_BAR, buy, sell, updated, PNJ_WEB))
                break

        ring_found = False
        for loc in locations:
            for gt in (loc.get("gold_type") or loc.get("goldTypes") or []):
                n = str(gt.get("name", "")).lower()
                if "nhẫn" in n and ("9999" in n or "999.9" in n or "999,9" in n):
                    buy_t = parse_num_token(str(gt.get("gia_mua") or gt.get("buy") or ""))
                    sell_t = parse_num_token(str(gt.get("gia_ban") or gt.get("sell") or ""))
                    if buy_t and sell_t:
                        buy, sell = buy_t * 1000, sell_t * 1000
                        if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                            out.append(PriceQuote("PNJ", INSTR_RING, buy, sell, updated, PNJ_WEB))
                            ring_found = True
                            break
            if ring_found:
                break

    except Exception as e:
        log.warning(f"PNJ error: {e}")

    return out

def fetch_btmc() -> List[PriceQuote]:
    out: List[PriceQuote] = []
    try:
        r = WEB.get(BTMC_URL, timeout=WEB_TIMEOUT)
        txt = strip_html(r.text)

        um = re.search(r"Cập\s*nhật\s*lúc\s+(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2})", txt, re.I)
        updated = um.group(1) if um else ""

        def to_luong(t: int) -> int:
            return t * 10000

        m_bar = re.search(r"VÀNG\s*MIẾNG\s*SJC.*?\(24k\)\s+(\d{4,6})\s+(\d{4,6})", txt, re.I | re.S)
        if m_bar:
            buy_t = parse_num_token(m_bar.group(1))
            sell_t = parse_num_token(m_bar.group(2))
            if buy_t and sell_t:
                buy, sell = to_luong(buy_t), to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("BTMC", INSTR_BAR, buy, sell, updated, BTMC_URL))

        m_ring = re.search(r"NHẪN\s*TRÒN\s*TRƠN.*?999\.9.*?\(24k\)\s+(\d{4,6})\s+(\d{4,6})", txt, re.I | re.S)
        if m_ring:
            buy_t = parse_num_token(m_ring.group(1))
            sell_t = parse_num_token(m_ring.group(2))
            if buy_t and sell_t:
                buy, sell = to_luong(buy_t), to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("BTMC", INSTR_RING, buy, sell, updated, BTMC_URL))

    except Exception as e:
        log.warning(f"BTMC error: {e}")

    return out

# ==========================================================
# CACHE + COLLECT
# ==========================================================
CACHE = {"ts": 0.0, "quotes": None}
FETCH_LOCK = threading.Lock()

def collect_all_quotes(force: bool = False) -> Dict[str, List[PriceQuote]]:
    ts = time.time()
    if (not force) and CACHE["quotes"] and (ts - CACHE["ts"] < CACHE_TTL):
        return CACHE["quotes"]

    with FETCH_LOCK:
        bar: List[PriceQuote] = []
        ring: List[PriceQuote] = []

        q = fetch_sjc_bar_hcm()
        if q:
            bar.append(q)

        for x in fetch_doji_hcm():
            (bar if x.instrument == INSTR_BAR else ring).append(x)

        for x in fetch_pnj():
            (bar if x.instrument == INSTR_BAR else ring).append(x)

        for x in fetch_btmc():
            (bar if x.instrument == INSTR_BAR else ring).append(x)

        out = {INSTR_BAR: bar, INSTR_RING: ring}
        CACHE["ts"] = ts
        CACHE["quotes"] = out

        log.info(f"✅ Collected {len(bar)} bar + {len(ring)} ring")
        return out

# ==========================================================
# PICK PRIMARY
# ==========================================================
PREF_BAR = ["SJC", "DOJI", "PNJ", "BTMC"]
PREF_RING = ["DOJI", "PNJ", "BTMC"]

def pick_primary(quotes: List[PriceQuote], pref: List[str]) -> Optional[PriceQuote]:
    if not quotes:
        return None
    by = {q.source: q for q in quotes}
    for name in pref:
        if name in by:
            return by[name]
    return quotes[0]

# ==========================================================
# MESSAGES - MODERN DESIGN
# ==========================================================
def render_price_card(q: PriceQuote, show_detail: bool = True) -> str:
    """Card hiện đại với emoji và format rõ ràng"""
    spread_luong = q.sell_luong - q.buy_luong
    spread_chi = q.sell_chi - q.buy_chi
    
    # Header với source
    card = f"┏━━ 🏛️ <b>{q.source}</b>\n"
    
    if show_detail:
        # Giá CHỈ
        card += f"┃\n"
        card += f"┣━ <b>GIÁ CHỈ</b> (1/10 lượng)\n"
        card += f"┃  💰 Mua:  <code>{fmt_vnd_short(q.buy_chi)}</code> tr\n"
        card += f"┃  💵 Bán:  <code>{fmt_vnd_short(q.sell_chi)}</code> tr\n"
        card += f"┃  📊 Chênh: <code>{fmt_vnd_short(spread_chi)}</code> tr\n"
        
        # Giá LƯỢNG
        card += f"┃\n"
        card += f"┣━ <b>GIÁ LƯỢNG</b> (37.5g)\n"
        card += f"┃  💰 Mua:  <code>{fmt_vnd_short(q.buy_luong)}</code> tr\n"
        card += f"┃  💵 Bán:  <code>{fmt_vnd_short(q.sell_luong)}</code> tr\n"
        card += f"┃  📊 Chênh: <code>{fmt_vnd_short(spread_luong)}</code> tr\n"
    else:
        # Compact mode
        card += f"┃  💰 Mua: <code>{fmt_vnd_short(q.buy_luong)}</code> tr\n"
        card += f"┃  💵 Bán: <code>{fmt_vnd_short(q.sell_luong)}</code> tr\n"
    
    # Footer với link và time
    card += f"┃\n"
    if q.updated:
        card += f"┣━ 🕐 {q.updated}\n"
    card += f"┗━ <a href='{q.url}'>📱 Xem chi tiết</a>"
    
    return card

def msg_bar(quotes: List[PriceQuote]) -> str:
    if not quotes:
        return "⚠️ <b>Không thể lấy dữ liệu vàng miếng</b>\n\nVui lòng thử lại sau."
    
    msg = "🟡 <b>GIÁ VÀNG MIẾNG SJC</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
    
    for i, q in enumerate(quotes):
        if i > 0:
            msg += "\n\n"
        msg += render_price_card(q, show_detail=True)
    
    return msg

def msg_ring(quotes: List[PriceQuote]) -> str:
    if not quotes:
        return "⚠️ <b>Không thể lấy dữ liệu nhẫn 9999</b>\n\nVui lòng thử lại sau."
    
    msg = "💍 <b>GIÁ VÀNG NHẪN 9999</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
    
    for i, q in enumerate(quotes):
        if i > 0:
            msg += "\n\n"
        msg += render_price_card(q, show_detail=True)
    
    return msg

def msg_all(allq: Dict) -> str:
    bar_quotes = allq.get(INSTR_BAR, [])
    ring_quotes = allq.get(INSTR_RING, [])
    
    msg = "📊 <b>BẢNG GIÁ VÀNG TỔNG HỢP</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
    
    # Vàng miếng
    msg += "🟡 <b>VÀNG MIẾNG SJC</b>\n\n"
    if bar_quotes:
        for i, q in enumerate(bar_quotes):
            if i > 0:
                msg += "\n\n"
            msg += render_price_card(q, show_detail=False)
    else:
        msg += "⚠️ Không có dữ liệu"
    
    msg += "\n\n" + "═" * 25 + "\n\n"
    
    # Nhẫn 9999
    msg += "💍 <b>VÀNG NHẪN 9999</b>\n\n"
    if ring_quotes:
        for i, q in enumerate(ring_quotes):
            if i > 0:
                msg += "\n\n"
            msg += render_price_card(q, show_detail=False)
    else:
        msg += "⚠️ Không có dữ liệu"
    
    return msg

def msg_hourly_compact(allq: Dict) -> str:
    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)

    msg = "🔔 <b>CẬP NHẬT GIÁ VÀNG</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
def msg_hourly_compact(allq: Dict) -> str:
    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)

    # Lấy giá lần trước để show biến động (nếu có)
    st = get_state()
    last_primary = st.get("last_primary", {}) if isinstance(st, dict) else {}

    def delta_str(cur: Optional[int], prev: Optional[int]) -> str:
        if cur is None or prev is None:
            return ""
        d = cur - prev
        if d == 0:
            return " (≈0)"
        arrow = "▲" if d > 0 else "▼"
        return f" ({arrow}{fmt_vnd_short(abs(d))} tr)"

    msg = "🔔 <b>CẬP NHẬT GIÁ VÀNG</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"

    if bar_q:
        prev = last_primary.get(INSTR_BAR, {})
        msg += "🟡 <b>Vàng miếng SJC</b>\n"
        msg += f"🏛️ {bar_q.source}\n"
        msg += f"💰 Mua: <code>{fmt_vnd_short(bar_q.buy_luong)}</code> tr{delta_str(bar_q.buy_luong, prev.get('buy_luong'))}\n"
        msg += f"💵 Bán: <code>{fmt_vnd_short(bar_q.sell_luong)}</code> tr{delta_str(bar_q.sell_luong, prev.get('sell_luong'))}\n"
        msg += f"🔗 <a href='{bar_q.url}'>Xem nguồn</a>\n"
    else:
        msg += "🟡 <b>Vàng miếng SJC</b>\n⚠️ Không có dữ liệu\n"

    msg += "\n"

    if ring_q:
        prev = last_primary.get(INSTR_RING, {})
        msg += "💍 <b>Nhẫn 9999</b>\n"
        msg += f"🏛️ {ring_q.source}\n"
        msg += f"💰 Mua: <code>{fmt_vnd_short(ring_q.buy_luong)}</code> tr{delta_str(ring_q.buy_luong, prev.get('buy_luong'))}\n"
        msg += f"💵 Bán: <code>{fmt_vnd_short(ring_q.sell_luong)}</code> tr{delta_str(ring_q.sell_luong, prev.get('sell_luong'))}\n"
        msg += f"🔗 <a href='{ring_q.url}'>Xem nguồn</a>\n"
    else:
        msg += "💍 <b>Nhẫn 9999</b>\n⚠️ Không có dữ liệu\n"

    return msg

# ==========================================================
# BROADCAST HELPERS
# ==========================================================
def broadcast(text: str, reply_markup: Optional[dict] = None):
    subs = list_subscribers()
    if not subs:
        return
    for cid in subs:
        tg_send(cid, text, reply_markup=reply_markup)

def in_trading_hours(dt: datetime) -> bool:
    # 08:00 -> 17:59 (VN)
    return DAILY_OPEN_HOUR <= dt.hour <= DAILY_CLOSE_HOUR

def in_window(dt: datetime, target_hour: int) -> bool:
    return dt.hour == target_hour and 0 <= dt.minute < DAILY_WINDOW_MINUTES

def state_get_locked() -> Dict:
    with _io_lock:
        s = get_state()
        return s if isinstance(s, dict) else {}

def state_set_locked(s: Dict):
    with _io_lock:
        set_state(s)

def ensure_daily_bucket(s: Dict) -> Dict:
    """Reset bucket theo ngày để lưu open/close."""
    tk = today_key()
    daily = s.get("daily", {})
    if not isinstance(daily, dict) or daily.get("date") != tk:
        s["daily"] = {
            "date": tk,
            "open_sent": False,
            "close_sent": False,
            "open_prices": {},   # {INSTR_BAR: {...}, INSTR_RING: {...}}
        }
    return s

def to_state_quote(q: PriceQuote) -> Dict[str, Any]:
    return {
        "source": q.source,
        "buy_luong": q.buy_luong,
        "sell_luong": q.sell_luong,
        "updated": q.updated,
        "url": q.url,
    }

# ==========================================================
# ALERTS
# ==========================================================
def build_alert_msg(title: str, instr_emoji: str, instr_name: str, q: PriceQuote, delta_sell: int) -> str:
    arrow = "▲" if delta_sell > 0 else "▼"
    msg = f"🚨 <b>{title}</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
    msg += f"{instr_emoji} <b>{instr_name}</b> • 🏛️ <b>{q.source}</b>\n"
    msg += f"💵 Bán: <code>{fmt_vnd_short(q.sell_luong)}</code> tr ({arrow}{fmt_vnd_short(abs(delta_sell))} tr)\n"
    msg += f"💰 Mua: <code>{fmt_vnd_short(q.buy_luong)}</code> tr\n"
    if q.updated:
        msg += f"🕐 Nguồn: {q.updated}\n"
    msg += f"🔗 <a href='{q.url}'>Xem chi tiết</a>"
    return msg

def check_and_send_alerts(force_fetch: bool = True):
    if not ALERTS_ENABLED:
        return

    allq = collect_all_quotes(force=force_fetch)
    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)

    s = state_get_locked()
    s = ensure_daily_bucket(s)

    last_primary = s.get("last_primary", {})
    if not isinstance(last_primary, dict):
        last_primary = {}
        s["last_primary"] = last_primary

    alerts_sent = 0

    # BAR alert
    if bar_q:
        prev = last_primary.get(INSTR_BAR, {})
        prev_sell = prev.get("sell_luong") if isinstance(prev, dict) else None
        if isinstance(prev_sell, int):
            delta = bar_q.sell_luong - prev_sell
            if abs(delta) >= THRESHOLD_BAR_SELL and in_trading_hours(now_vn()):
                broadcast(build_alert_msg("CẢNH BÁO BIẾN ĐỘNG", "🟡", "Vàng miếng SJC", bar_q, delta))
                alerts_sent += 1

    # RING alert
    if ring_q:
        prev = last_primary.get(INSTR_RING, {})
        prev_sell = prev.get("sell_luong") if isinstance(prev, dict) else None
        if isinstance(prev_sell, int):
            delta = ring_q.sell_luong - prev_sell
            if abs(delta) >= THRESHOLD_RING_SELL and in_trading_hours(now_vn()):
                broadcast(build_alert_msg("CẢNH BÁO BIẾN ĐỘNG", "💍", "Nhẫn 9999", ring_q, delta))
                alerts_sent += 1

    # Cập nhật last_primary sau khi check để alert dựa đúng mốc trước đó
    if bar_q:
        last_primary[INSTR_BAR] = to_state_quote(bar_q)
    if ring_q:
        last_primary[INSTR_RING] = to_state_quote(ring_q)

    s["last_primary"] = last_primary
    s["last_alert_check"] = time.time()
    if alerts_sent:
        log.info("🚨 Alerts sent: %d", alerts_sent)
    state_set_locked(s)

# ==========================================================
# DAILY SUMMARY (OPEN / CLOSE)
# ==========================================================
def msg_daily_open(bar_q: Optional[PriceQuote], ring_q: Optional[PriceQuote]) -> str:
    msg = "🌅 <b>MỞ CỬA • TÓM TẮT GIÁ VÀNG</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"

    if bar_q:
        msg += f"🟡 <b>Miếng SJC</b> ({bar_q.source})\n"
        msg += f"💰 <code>{fmt_vnd_short(bar_q.buy_luong)}</code> tr • 💵 <code>{fmt_vnd_short(bar_q.sell_luong)}</code> tr\n"
        msg += f"🔗 <a href='{bar_q.url}'>Nguồn</a>\n"
    else:
        msg += "🟡 <b>Miếng SJC</b>\n⚠️ Không có dữ liệu\n"

    msg += "\n"

    if ring_q:
        msg += f"💍 <b>Nhẫn 9999</b> ({ring_q.source})\n"
        msg += f"💰 <code>{fmt_vnd_short(ring_q.buy_luong)}</code> tr • 💵 <code>{fmt_vnd_short(ring_q.sell_luong)}</code> tr\n"
        msg += f"🔗 <a href='{ring_q.url}'>Nguồn</a>\n"
    else:
        msg += "💍 <b>Nhẫn 9999</b>\n⚠️ Không có dữ liệu\n"

    return msg

def msg_daily_close(bar_q: Optional[PriceQuote], ring_q: Optional[PriceQuote], open_prices: Dict[str, Any]) -> str:
    def change_line(q: Optional[PriceQuote], instr: str, emoji: str, name: str) -> str:
        if not q:
            return f"{emoji} <b>{name}</b>\n⚠️ Không có dữ liệu\n"
        op = open_prices.get(instr, {}) if isinstance(open_prices, dict) else {}
        o_sell = op.get("sell_luong") if isinstance(op, dict) else None
        o_buy = op.get("buy_luong") if isinstance(op, dict) else None

        def delta(cur: int, prev: Optional[int]) -> str:
            if not isinstance(prev, int):
                return ""
            d = cur - prev
            if d == 0:
                return " (≈0)"
            arrow = "▲" if d > 0 else "▼"
            return f" ({arrow}{fmt_vnd_short(abs(d))} tr)"

        line = f"{emoji} <b>{name}</b> ({q.source})\n"
        line += f"💰 <code>{fmt_vnd_short(q.buy_luong)}</code> tr{delta(q.buy_luong, o_buy)} • "
        line += f"💵 <code>{fmt_vnd_short(q.sell_luong)}</code> tr{delta(q.sell_luong, o_sell)}\n"
        line += f"🔗 <a href='{q.url}'>Nguồn</a>\n"
        return line

    msg = "🌇 <b>ĐÓNG CỬA • TỔNG KẾT GIÁ VÀNG</b>\n"
    msg += f"🕐 <i>{fmt_dt()}</i>\n"
    msg += "━━━━━━━━━━━━━━━━━━━━\n\n"
    msg += change_line(bar_q, INSTR_BAR, "🟡", "Miếng SJC")
    msg += "\n"
    msg += change_line(ring_q, INSTR_RING, "💍", "Nhẫn 9999")
    return msg

def daily_scheduler_tick():
    if not DAILY_SUMMARY_ENABLED:
        return

    dt = now_vn()
    s = state_get_locked()
    s = ensure_daily_bucket(s)
    daily = s.get("daily", {})

    # Lấy giá primary hiện tại (không cần force quá dày vì window vài phút)
    allq = collect_all_quotes(force=False)
    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)

    # OPEN
    if in_window(dt, DAILY_OPEN_HOUR) and not daily.get("open_sent"):
        # Lưu open_prices (dùng cho close so sánh)
        op = {}
        if bar_q:
            op[INSTR_BAR] = to_state_quote(bar_q)
        if ring_q:
            op[INSTR_RING] = to_state_quote(ring_q)

        daily["open_prices"] = op
        daily["open_sent"] = True
        s["daily"] = daily
        state_set_locked(s)

        broadcast(msg_daily_open(bar_q, ring_q), reply_markup=kb_main())
        log.info("🌅 Daily OPEN sent")

    # CLOSE
    if in_window(dt, DAILY_CLOSE_HOUR) and not daily.get("close_sent"):
        open_prices = daily.get("open_prices", {}) or {}
        daily["close_sent"] = True
        s["daily"] = daily
        state_set_locked(s)

        # Lúc close thì force fetch để chắc dữ liệu mới
        allq2 = collect_all_quotes(force=True)
        bar2 = pick_primary(allq2.get(INSTR_BAR, []), PREF_BAR)
        ring2 = pick_primary(allq2.get(INSTR_RING, []), PREF_RING)

        broadcast(msg_daily_close(bar2, ring2, open_prices), reply_markup=kb_main())
        log.info("🌇 Daily CLOSE sent")

# ==========================================================
# HOURLY PUSH
# ==========================================================
def hourly_scheduler_tick():
    if not HOURLY_ENABLED:
        return

    dt = now_vn()
    if not in_trading_hours(dt):
        return

    # Chỉ gửi trong window đầu giờ
    if dt.minute >= DAILY_WINDOW_MINUTES:
        return

    hk = hour_key()
    s = state_get_locked()
    last_h = s.get("last_hourly")
    if last_h == hk:
        return

    # Force lấy mới để hourly “đúng”
    allq = collect_all_quotes(force=True)
    text = msg_hourly_compact(allq)

    broadcast(text, reply_markup=kb_main())

    # Update state
    s = state_get_locked()
    s["last_hourly"] = hk

    # Cập nhật last_primary luôn để delta giờ sau + alerts
    bar_q = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
    ring_q = pick_primary(allq.get(INSTR_RING, []), PREF_RING)
    lp = s.get("last_primary", {})
    if not isinstance(lp, dict):
        lp = {}
    if bar_q:
        lp[INSTR_BAR] = to_state_quote(bar_q)
    if ring_q:
        lp[INSTR_RING] = to_state_quote(ring_q)
    s["last_primary"] = lp

    state_set_locked(s)
    log.info("🔔 Hourly sent for %s", hk)

# ==========================================================
# TELEGRAM HANDLERS (MESSAGE + CALLBACK)
# ==========================================================
def tg_edit(chat_id: Any, message_id: Any, text: str, reply_markup: Optional[dict] = None) -> bool:
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    d = tg_call("editMessageText", payload=payload, read_timeout=25)
    if not d.get("ok"):
        log.error("❌ Telegram edit failed: %s", d)
        return False
    return True

def help_text() -> str:
    return (
        "🤖 <b>Gold Bot</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• /start : Đăng ký nhận thông báo\n"
        "• /stop  : Tắt thông báo\n"
        "• /bar   : Xem vàng miếng\n"
        "• /ring  : Xem nhẫn 9999\n"
        "• /all   : Xem tổng hợp\n\n"
        "Bạn cũng có thể bấm nút bên dưới để xem nhanh."
    )

def handle_command(chat_id: Any, text: str):
    t = (text or "").strip().lower()

    if t.startswith("/start"):
        subscribe(chat_id)
        tg_send(chat_id, "✅ <b>Đã bật theo dõi giá vàng</b>\n\n" + help_text(), reply_markup=kb_main())
        return

    if t.startswith("/stop"):
        unsubscribe(chat_id)
        tg_send(chat_id, "🛑 <b>Đã tắt thông báo</b>\n\nGõ /start để bật lại.", reply_markup=kb_main())
        return

    if t.startswith("/help"):
        tg_send(chat_id, help_text(), reply_markup=kb_main())
        return

    if t.startswith("/bar") or t in ("bar", "vang mieng", "vàng miếng", "🟡"):
        allq = collect_all_quotes(force=True)
        tg_send(chat_id, msg_bar(allq.get(INSTR_BAR, [])), reply_markup=kb_main())
        return

    if t.startswith("/ring") or t in ("ring", "nhan", "nhẫn", "💍"):
        allq = collect_all_quotes(force=True)
        tg_send(chat_id, msg_ring(allq.get(INSTR_RING, [])), reply_markup=kb_main())
        return

    if t.startswith("/all") or t in ("all", "tat ca", "tất cả", "📊"):
        allq = collect_all_quotes(force=True)
        tg_send(chat_id, msg_all(allq), reply_markup=kb_main())
        return

    # Fallback
    tg_send(chat_id, "📌 Chọn một mục bên dưới hoặc gõ /help để xem lệnh.", reply_markup=kb_main())

def handle_callback(cq: Dict):
    cq_id = cq.get("id", "")
    data = (cq.get("data") or "").strip().upper()
    msg_obj = cq.get("message") or {}
    chat = msg_obj.get("chat") or {}
    chat_id = chat.get("id")
    message_id = msg_obj.get("message_id")

    if not chat_id or not message_id:
        tg_answer_callback(cq_id, "Thiếu thông tin")
        return

    force = (data == "REFRESH")
    allq = collect_all_quotes(force=force)

    if data == "BAR":
        text = msg_bar(allq.get(INSTR_BAR, []))
        ok = tg_edit(chat_id, message_id, text, reply_markup=kb_main())
        tg_answer_callback(cq_id, "Đã mở Vàng Miếng" if ok else "Lỗi cập nhật")
        return

    if data == "RING":
        text = msg_ring(allq.get(INSTR_RING, []))
        ok = tg_edit(chat_id, message_id, text, reply_markup=kb_main())
        tg_answer_callback(cq_id, "Đã mở Nhẫn 9999" if ok else "Lỗi cập nhật")
        return

    if data == "ALL":
        text = msg_all(allq)
        ok = tg_edit(chat_id, message_id, text, reply_markup=kb_main())
        tg_answer_callback(cq_id, "Đã mở Tất Cả" if ok else "Lỗi cập nhật")
        return

    if data == "REFRESH":
        text = msg_hourly_compact(allq)
        ok = tg_edit(chat_id, message_id, text, reply_markup=kb_main())
        tg_answer_callback(cq_id, "Đã làm mới" if ok else "Lỗi làm mới")
        return

    tg_answer_callback(cq_id, "Không hỗ trợ")

def process_update(update: Dict):
    if "message" in update:
        msg = update["message"]
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        text = msg.get("text", "")
        if chat_id:
            handle_command(chat_id, text)
        return

    if "callback_query" in update:
        handle_callback(update["callback_query"])
        return

# ==========================================================
# TELEGRAM LONG POLL
# ==========================================================
def run_telegram_poller():
    log.info("📡 Telegram poller started")
    offset = None

    # Ping API nhẹ để log token ok
    me = tg_call("getMe", read_timeout=15)
    if me.get("ok"):
        log.info("🤖 Bot: %s", (me.get("result") or {}).get("username"))
    else:
        log.warning("⚠️ getMe failed: %s", me)

    while not shutdown_event.is_set():
        try:
            params = {"timeout": UPDATES_LONGPOLL}
            if offset is not None:
                params["offset"] = offset

            d = tg_call("getUpdates", params=params, read_timeout=UPDATES_LONGPOLL + 10)
            if not d.get("ok"):
                log.warning("getUpdates not ok: %s", d.get("description"))
                time.sleep(2)
                continue

            results = d.get("result") or []
            for upd in results:
                try:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        offset = uid + 1
                    process_update(upd)
                except Exception as e:
                    log.exception("❌ Process update error: %s", e)

        except Exception as e:
            log.exception("❌ Poller error: %s", e)
            time.sleep(3)

# ==========================================================
# SCHEDULER LOOP
# ==========================================================
def run_scheduler_loop():
    log.info("🧠 Scheduler started")
    last_alert_check = 0.0

    while not shutdown_event.is_set():
        try:
            # Hourly + daily chạy thường xuyên trong window (dedupe bằng state)
            hourly_scheduler_tick()
            daily_scheduler_tick()

            # Alerts theo interval
            if ALERTS_ENABLED:
                if time.time() - last_alert_check >= ALERT_POLL_SECONDS:
                    check_and_send_alerts(force_fetch=True)
                    last_alert_check = time.time()

            time.sleep(5)

        except Exception as e:
            log.exception("❌ Scheduler error: %s", e)
            time.sleep(5)

# ==========================================================
# FLASK APP (RENDER KEEP-ALIVE)
# ==========================================================
app = Flask(__name__)

@app.get("/")
def home():
    return "OK", 200

@app.get("/ping")
def ping():
    return "pong", 200

# ==========================================================
# SHUTDOWN
# ==========================================================
def _handle_signal(sig, frame):
    log.warning("🛑 Signal received (%s) - shutting down...", sig)
    shutdown_event.set()

try:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
except Exception:
    pass

# ==========================================================
# MAIN
# ==========================================================
def main():
    # Start background threads
    t_poll = threading.Thread(target=run_telegram_poller, name="tg-poller", daemon=True)
    t_sched = threading.Thread(target=run_scheduler_loop, name="scheduler", daemon=True)

    t_poll.start()
    t_sched.start()

    if RENDER_EXTERNAL_URL:
        t_ping = threading.Thread(target=run_self_pinger, name="self-ping", daemon=True)
        t_ping.start()

    log.info("🚀 Service starting on port %d", PORT)
    try:
        app.run(host="0.0.0.0", port=PORT)
    finally:
        shutdown_event.set()
        log.info("👋 Service stopped")

if __name__ == "__main__":
    main()
