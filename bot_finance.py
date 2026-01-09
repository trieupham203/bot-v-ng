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
SELF_PING_INTERVAL_SEC = 240  # Ping mỗi 4 phút

def get_render_url():
    """Tự động lấy URL của service từ Render environment"""
    if os.environ.get("RENDER_EXTERNAL_URL"):
        return os.environ.get("RENDER_EXTERNAL_URL")
    
    service_name = os.environ.get("RENDER_SERVICE_NAME", "")
    if service_name:
        return f"https://{service_name}.onrender.com"
    
    # Fallback: nếu bạn biết URL cố định
    return None  # Sẽ tự động disable self-ping nếu không có URL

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

# Thresholds (VND/lượng)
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
    """Keep-alive mechanism để giữ Render service hoạt động liên tục"""
    def __init__(self, session: requests.Session):
        self.session = session
        self.url = RENDER_EXTERNAL_URL.rstrip('/') + '/ping' if RENDER_EXTERNAL_URL else None
        self.ping_count = 0
        self.fail_count = 0
        
    def ping_self(self):
        """Ping chính service này để giữ nó hoạt động"""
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
    """Thread riêng để tự ping service"""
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
        return PriceQuote("SJC (HCM)", INSTR_BAR, buy, sell, updated, SJC_URL)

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
                    out.append(PriceQuote("DOJI (HCM)", INSTR_BAR, buy, sell, updated, DOJI_URL))

        m_ring = re.search(r"Nhẫn\s*Tròn\s*9999.*?Bán\s*Lẻ\s+(\d{4,6})\s+(\d{4,6})", section, re.I)
        if m_ring:
            buy_t = parse_num_token(m_ring.group(1))
            sell_t = parse_num_token(m_ring.group(2))
            if buy_t and sell_t:
                buy, sell = to_luong(buy_t), to_luong(sell_t)
                if is_reasonable_luong(buy) and is_reasonable_luong(sell):
                    out.append(PriceQuote("DOJI (Nhẫn HTV)", INSTR_RING, buy, sell, updated, DOJI_URL))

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
                                out.append(PriceQuote("PNJ (HCM)", INSTR_BAR, buy, sell, updated, PNJ_WEB))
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
                            out.append(PriceQuote("PNJ (Nhẫn 999.9)", INSTR_RING, buy, sell, updated, PNJ_WEB))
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
                    out.append(PriceQuote("BTMC (Nhẫn 999.9)", INSTR_RING, buy, sell, updated, BTMC_URL))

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
# MESSAGES
# ==========================================================
ORDER = [
    "SJC (HCM)", "DOJI (HCM)", "PNJ (HCM)", "BTMC",
    "DOJI (Nhẫn HTV)", "PNJ (Nhẫn 999.9)", "BTMC (Nhẫn 999.9)"
]

def sort_quotes(quotes: List[PriceQuote]) -> List[PriceQuote]:
    idx = {name: i for i, name in enumerate(ORDER)}
    return sorted(quotes, key=lambda q: idx.get(q.source, 999))

def render_source_block(q: PriceQuote) -> str:
    updated = f"  <i>({q.updated})</i>" if q.updated else ""
    spread_chi = q.sell_chi - q.buy_chi
    spread_luong = q.sell_luong - q.buy_luong

    return (
        f"🏷️ <b>{q.source.upper()}</b>{updated}\n"
        f"• <b>CHỈ</b>\n"
        f"  💰 <b>MUA</b>: <code>{fmt_vnd(q.buy_chi)}</code> đ/chỉ\n"
        f"  💵 <b>BÁN</b>: <code>{fmt_vnd(q.sell_chi)}</code> đ/chỉ\n"
        f"  📊 <b>CHÊNH</b>: <code>{fmt_vnd(spread_chi)}</code> đ/chỉ\n"
        f"• <b>LƯỢNG</b>\n"
        f"  💰 <b>MUA</b>: <code>{fmt_vnd(q.buy_luong)}</code> đ/lượng\n"
        f"  💵 <b>BÁN</b>: <code>{fmt_vnd(q.sell_luong)}</code> đ/lượng\n"
        f"  📊 <b>CHÊNH</b>: <code>{fmt_vnd(spread_luong)}</code> đ/lượng\n"
        f"🟦 <a href='{q.url}'>Nguồn</a>"
    )

def build_instrument_message(title: str, icon: str, quotes: List[PriceQuote]) -> str:
    if not quotes:
        return f"⚠️ <b>KHÔNG LẤY ĐƯỢC {title}</b>\nBấm <b>🔄 Làm mới</b>."
    quotes = sort_quotes(quotes)
    msg = f"{icon} <b>{title}</b>\n🕒 <i>{fmt_dt()}</i>\n━━━━━━━━━━━━━━━━━━━━\n\n"
    msg += "\n\n──────────────\n\n".join(render_source_block(q) for q in quotes)
    return msg

def msg_bar(quotes: List[PriceQuote]) -> str:
    return build_instrument_message("VÀNG MIẾNG SJC", "🟡", quotes)

def msg_ring(quotes: List[PriceQuote]) -> str:
    return build_instrument_message("VÀNG NHẪN 9999", "💍", quotes)

def msg_all(allq: Dict) -> str:
    return msg_bar(allq.get(INSTR_BAR, [])) + "\n\n════════════════════\n\n" + msg_ring(allq.get(INSTR_RING, []))

def msg_hourly_compact(allq: Dict) -> str:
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
        msg += "\n⚠️ <b>Không lấy được dữ liệu</b>"

    return msg

# ==========================================================
# DAILY STATS
# ==========================================================
def _ensure_day(state: Dict) -> Dict:
    d = today_key()
    if state.get("day", {}).get("date") != d:
        state["day"] = {
            "date": d,
            "bar": {},
            "ring": {},
            "sent_open": False,
            "sent_close": False,
        }
    return state

def set_day_open(state: Dict, instr: str, q: PriceQuote) -> Dict:
    state = _ensure_day(state)
    key = "bar" if instr == INSTR_BAR else "ring"
    box = state["day"].get(key, {})
    if "open_sell" not in box:
        box["open_buy"] = q.buy_luong
        box["open_sell"] = q.sell_luong
        box["open_at"] = fmt_dt()
        box["high_sell"] = q.sell_luong
        box["low_sell"] = q.sell_luong
        state["day"][key] = box
    return state

def update_day_stats(state: Dict, instr: str, q: PriceQuote) -> Dict:
    state = _ensure_day(state)
    key = "bar" if instr == INSTR_BAR else "ring"
    box = state["day"].get(key, {})

    sell = q.sell_luong
    if "high_sell" not in box or sell > box["high_sell"]:
        box["high_sell"] = sell
    if "low_sell" not in box or sell < box["low_sell"]:
        box["low_sell"] = sell

    box["close_buy"] = q.buy_luong
    box["close_sell"] = q.sell_luong
    box["close_at"] = fmt_dt()
    state["day"][key] = box
    return state

def build_daily_open_message(allq: Dict) -> str:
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
        msg += "\n⚠️ <b>Không lấy được dữ liệu</b>"

    return msg

def build_daily_close_message(state: Dict) -> str:
    state = _ensure_day(state)
    d = state["day"]
    bar = d.get("bar", {})
    ring = d.get("ring", {})

    msg = f"🌙 <b>TỔNG KẾT CUỐI NGÀY</b>\n<i>{fmt_dt()}</i>\n━━━━━━━━━━━━━━━━━━━━\n"

    def section(title: str, icon: str, box: Dict) -> str:
        if not box:
            return f"\n{icon} <b>{title}</b>\n⚠️ Không có dữ liệu trong ngày."
        open_sell = box.get("open_sell")
        close_sell = box.get("close_sell")
        high_sell = box.get("high_sell")
        low_sell = box.get("low_sell")

        chg = None
        if isinstance(open_sell, int) and isinstance(close_sell, int):
            chg = close_sell - open_sell

        s = f"\n{icon} <b>{title}</b>\n"
        if open_sell:
            s += f"• <b>MỞ CỬA</b>: <code>{fmt_vnd(open_sell)}</code> đ/lượng\n"
        if high_sell:
            s += f"• <b>CAO NHẤT</b>: <code>{fmt_vnd(high_sell)}</code> đ/lượng\n"
        if low_sell:
            s += f"• <b>THẤP NHẤT</b>: <code>{fmt_vnd(low_sell)}</code> đ/lượng\n"
        if close_sell:
            s += f"• <b>ĐÓNG CỬA</b>: <code>{fmt_vnd(close_sell)}</code> đ/lượng\n"
        if chg is not None:
            arrow = "📈" if chg > 0 else ("📉" if chg < 0 else "➖")
            sign = "+" if chg > 0 else ""
            s += f"• <b>BIẾN ĐỘNG</b>: {arrow} <code>{sign}{fmt_vnd(chg)}</code> đ/lượng\n"
        return s

    msg += section("VÀNG MIẾNG", "🟡", bar)
    msg += section("NHẪN 9999", "💍", ring)

    return msg

# ==========================================================
# BROADCAST
# ==========================================================
def broadcast(text: str, reply_markup: Optional[dict] = None):
    subs = list_subscribers()
    if not subs:
        return
    bad: List[int] = []
    for cid in subs:
        ok = tg_send(cid, text, reply_markup=reply_markup)
        if not ok:
            bad.append(cid)
    if bad:
        with _io_lock:
            d = get_subs()
            for cid in bad:
                if str(cid) in d.get("subs", {}):
                    d["subs"][str(cid)]["enabled"] = False
            set_subs(d)

# ==========================================================
# SCHEDULER
# ==========================================================
def _within_window(target_hour: int, window_min: int) -> bool:
    n = now_vn()
    return (n.hour == target_hour) and (0 <= n.minute < window_min)

def scheduler_loop():
    log.info("🛡️ Scheduler started")
    next_alert_ts = 0

    while not shutdown_event.is_set():
        try:
            n = now_vn()
            state = get_state()
            state = _ensure_day(state)

            if ALERTS_ENABLED and time.time() >= next_alert_ts:
                allq = collect_all_quotes(force=True)
                bar_primary = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
                ring_primary = pick_primary(allq.get(INSTR_RING, []), PREF_RING)

                if DAILY_SUMMARY_ENABLED and _within_window(DAILY_OPEN_HOUR, DAILY_WINDOW_MINUTES):
                    if not state["day"].get("sent_open"):
                        if bar_primary:
                            state = set_day_open(state, INSTR_BAR, bar_primary)
                        if ring_primary:
                            state = set_day_open(state, INSTR_RING, ring_primary)

                if bar_primary:
                    state = update_day_stats(state, INSTR_BAR, bar_primary)
                if ring_primary:
                    state = update_day_stats(state, INSTR_RING, ring_primary)

                if ALERTS_ENABLED:
                    last_bar_sell = int(state.get("last_bar_sell") or 0)
                    last_ring_sell = int(state.get("last_ring_sell") or 0)

                    if bar_primary:
                        cur = bar_primary.sell_luong
                        if last_bar_sell and abs(cur - last_bar_sell) >= THRESHOLD_BAR_SELL:
                            arrow = "📈" if cur > last_bar_sell else "📉"
                            diff = cur - last_bar_sell
                            sign = "+" if diff > 0 else ""
                            msg = (
                                f"⚠️ {arrow} <b>CẢNH BÁO VÀNG MIẾNG</b>\n"
                                f"<i>{fmt_dt()}</i>\n━━━━━━━━━━━━━━━━━━━━\n"
                                f"💵 <b>BÁN</b>: <code>{fmt_vnd(cur)}</code> đ/lượng\n"
                                f"📊 <b>THAY ĐỔI</b>: <code>{sign}{fmt_vnd(diff)}</code> đ/lượng\n"
                                f"🟦 <a href='{bar_primary.url}'>Nguồn</a>"
                            )
                            broadcast(msg, reply_markup=kb_main())
                        state["last_bar_sell"] = cur

                    if ring_primary:
                        cur = ring_primary.sell_luong
                        if last_ring_sell and abs(cur - last_ring_sell) >= THRESHOLD_RING_SELL:
                            arrow = "📈" if cur > last_ring_sell else "📉"
                            diff = cur - last_ring_sell
                            sign = "+" if diff > 0 else ""
                            msg = (
                                f"⚠️ {arrow} <b>CẢNH BÁO NHẪN 9999</b>\n"
                                f"<i>{fmt_dt()}</i>\n━━━━━━━━━━━━━━━━━━━━\n"
                                f"💵 <b>BÁN</b>: <code>{fmt_vnd(cur)}</code> đ/lượng\n"
                                f"📊 <b>THAY ĐỔI</b>: <code>{sign}{fmt_vnd(diff)}</code> đ/lượng\n"
                                f"🟦 <a href='{ring_primary.url}'>Nguồn</a>"
                            )
                            broadcast(msg, reply_markup=kb_main())
                        state["last_ring_sell"] = cur

                set_state(state)
                next_alert_ts = time.time() + ALERT_POLL_SECONDS

            if HOURLY_ENABLED:
                hk = hour_key()
                if n.minute == 0 and state.get("last_hour_sent") != hk:
                    allq = collect_all_quotes(force=True)
                    broadcast(msg_hourly_compact(allq), reply_markup=kb_main())
                    state["last_hour_sent"] = hk
                    set_state(state)

            if DAILY_SUMMARY_ENABLED and _within_window(DAILY_OPEN_HOUR, DAILY_WINDOW_MINUTES):
                state = get_state()
                state = _ensure_day(state)
                if not state["day"].get("sent_open"):
                    allq = collect_all_quotes(force=True)
                    bar_primary = pick_primary(allq.get(INSTR_BAR, []), PREF_BAR)
                    ring_primary = pick_primary(allq.get(INSTR_RING, []), PREF_RING)
                    if bar_primary:
                        state = set_day_open(state, INSTR_BAR, bar_primary)
                    if ring_primary:
                        state = set_day_open(state, INSTR_RING, ring_primary)

                    broadcast(build_daily_open_message(allq), reply_markup=kb_main())
                    state["day"]["sent_open"] = True
                    set_state(state)

            if DAILY_SUMMARY_ENABLED and _within_window(DAILY_CLOSE_HOUR, DAILY_WINDOW_MINUTES):
                state = get_state()
                state = _ensure_day(state)
                if not state["day"].get("sent_close"):
                    broadcast(build_daily_close_message(state), reply_markup=kb_main())
                    state["day"]["sent_close"] = True
                    set_state(state)

        except Exception as e:
            log.exception(f"Scheduler error: {e}")

        time.sleep(2)

# ==========================================================
# TELEGRAM UPDATES
# ==========================================================
def handle_updates():
    log.info("📱 Updates handler started")
    offset = 0

    while not shutdown_event.is_set():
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

                    tg_answer_callback(cq["id"], "✅")
                    subscribe(cid)

                    allq = collect_all_quotes(force=(action in ("REFRESH",)))
                    if action in ("BAR",):
                        tg_send(cid, msg_bar(allq.get(INSTR_BAR, [])), reply_markup=kb_main())
                    elif action in ("RING",):
                        tg_send(cid, msg_ring(allq.get(INSTR_RING, [])), reply_markup=kb_main())
                    else:
                        tg_send(cid, msg_all(allq), reply_markup=kb_main())
                    continue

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
                        "🤖 <b>GOLD BOT</b>\n"
                        "✅ Đã bật theo dõi cho bạn.\n"
                        "Bấm nút để xem giá 👇",
                        reply_markup=kb_main(),
                    )
                    allq = collect_all_quotes(force=True)
                    tg_send(cid, msg_all(allq), reply_markup=kb_main())

                elif cmd in ("/stop", "/unsubscribe"):
                    unsubscribe(cid)
                    tg_send(cid, "🔕 <b>Đã tắt theo dõi</b>\nGõ /start để bật lại.")

                elif cmd in ("/bar", "/mieng"):
                    subscribe(cid)
                    allq = collect_all_quotes(force=True)
                    tg_send(cid, msg_bar(allq.get(INSTR_BAR, [])), reply_markup=kb_main())

                elif cmd in ("/ring", "/nhan", "/9999"):
                    subscribe(cid)
                    allq = collect_all_quotes(force=True)
                    tg_send(cid, msg_ring(allq.get(INSTR_RING, [])), reply_markup=kb_main())

                elif cmd in ("/all", "/vang"):
                    subscribe(cid)
                    allq = collect_all_quotes(force=True)
                    tg_send(cid, msg_all(allq), reply_markup=kb_main())

                else:
                    subscribe(cid)
                    tg_send(cid, "Chọn loại vàng bằng nút bên dưới 👇", reply_markup=kb_main())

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
        "service": "Gold Bot",
        "time": fmt_dt(),
        "features": {
            "hourly": HOURLY_ENABLED,
            "alerts": ALERTS_ENABLED,
            "daily_summary": DAILY_SUMMARY_ENABLED,
            "self_ping": RENDER_EXTERNAL_URL is not None
        }
    }

@app.route("/health")
def health():
    s = get_state()
    return {"status": "healthy", "time": fmt_dt(), "state_keys": list(s.keys())}

@app.route("/ping")
def ping():
    return {"pong": fmt_dt()}

# ==========================================================
# SHUTDOWN
# ==========================================================
def _handle_signal(signum, frame):
    log.warning(f"Signal {signum} received. Shutting down...")
    shutdown_event.set()

signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)

# ==========================================================
# MAIN
# ==========================================================
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("🚀 GOLD BOT v2.0 (Continuous)")
    log.info("=" * 60)
    log.info("🌐 Service URL: %s", RENDER_EXTERNAL_URL or "Not detected")

    me = tg_call("getMe", read_timeout=20)
    if me.get("ok"):
        log.info(f"✅ Telegram connected: @{me.get('result', {}).get('username')}")
    else:
        log.warning(f"⚠️ Telegram issue: {me.get('description')}")

    # Start self-ping keeper
    pinger_thread = threading.Thread(target=run_self_pinger, daemon=True, name="SelfPingerThread")
    pinger_thread.start()
    log.info("✅ Self-ping keeper started")

    # Start scheduler + updates
    t1 = threading.Thread(target=scheduler_loop, daemon=True, name="SchedulerThread")
    t2 = threading.Thread(target=handle_updates, daemon=True, name="UpdatesThread")
    t1.start()
    t2.start()
    log.info("✅ Scheduler + Updates started")

    # Flask in main thread
    log.info("🌐 Starting Flask on 0.0.0.0:%d", PORT)
    app.run(host="0.0.0.0", port=PORT, debug=False)
