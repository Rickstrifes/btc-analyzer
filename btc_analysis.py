#!/usr/bin/env python3
"""
btc_analysis.py — Script analisa harian Polymarket BTC Up or Down
Jalankan: python btc_analysis.py
"""

import io
import json
import os
import re
import ssl
import socket
import datetime
import zoneinfo
import urllib.request
import numpy as np
import sys

# SSL context tanpa verifikasi — dipakai untuk urllib (Polymarket) dan DoH
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode    = ssl.CERT_NONE

# ─── Konstanta ──────────────────────────────────────────────────────────────────
TIMEZONE_WIB = zoneinfo.ZoneInfo("Asia/Jakarta")
TIMEZONE_ET  = zoneinfo.ZoneInfo("America/New_York")

GAMMA_API = "https://gamma-api.polymarket.com/events?slug={slug}"
CLOB_API  = "https://clob.polymarket.com/book?token_id={token_id}"

# ─── TeeWriter — tulis ke dua stream sekaligus (terminal + buffer) ───────────────
class _TeeWriter:
    """Redirect stdout ke terminal DAN StringIO buffer secara bersamaan."""
    def __init__(self, stream1, stream2):
        self._s1, self._s2 = stream1, stream2

    def write(self, data):
        self._s1.write(data)
        self._s2.write(data)

    def flush(self):
        self._s1.flush()
        self._s2.flush()

    def isatty(self):
        return getattr(self._s1, "isatty", lambda: False)()


# Domain yang perlu di-bypass ISP DNS hijack (Binance + Deribit + alternative.me)
_BINANCE_DOMAINS = [
    "api.binance.com",
    "stream.binance.com",
    "data.binance.com",
    "fapi.binance.com",        # futures — funding rate, L/S ratio
    "www.deribit.com",         # options max pain
    "api.alternative.me",      # fear & greed index
]

# ─── DNS Bypass via DoH (Cloudflare 1.1.1.1) ────────────────────────────────────
def _resolve_via_doh(domain):
    """
    Resolve domain via DNS-over-HTTPS Cloudflare (1.1.1.1).
    Diakses langsung via IP, jadi tidak kena hijack ISP.
    Return IP string pertama, atau None kalau gagal.
    """
    try:
        url = f"https://1.1.1.1/dns-query?name={domain}&type=A"
        req = urllib.request.Request(url, headers={
            "Accept":     "application/dns-json",
            "User-Agent": "Mozilla/5.0",
        })
        with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as resp:
            data    = json.loads(resp.read().decode())
            answers = data.get("Answer", [])
            for a in answers:
                if a.get("type") == 1:   # type 1 = A record (IPv4)
                    return a["data"]
    except Exception as e:
        print(f"[WARN] DoH gagal untuk {domain}: {e}")
    return None

def patch_binance_dns():
    """
    Patch socket.getaddrinfo supaya domain Binance resolve ke IP asli
    (bypass ISP DNS hijack yang redirect ke internetpositif.ioh.co.id).
    Hanya aktif untuk domain *.binance.com.
    """
    # Resolve semua domain Binance via DoH
    dns_map = {}
    for domain in _BINANCE_DOMAINS:
        ip = _resolve_via_doh(domain)
        if ip:
            dns_map[domain] = ip

    if not dns_map:
        print("[WARN] DNS patch gagal — tidak bisa resolve satu pun domain Binance")
        return

    print(f"[INFO] DNS patch aktif: {dns_map}")

    # Simpan fungsi asli sebelum di-patch
    _real_getaddrinfo = socket.getaddrinfo

    def _patched_getaddrinfo(host, port, *args, **kwargs):
        # Kalau ini domain Binance, ganti dengan IP asli dari DoH
        real_host = dns_map.get(host, host)
        return _real_getaddrinfo(real_host, port, *args, **kwargs)

    socket.getaddrinfo = _patched_getaddrinfo

# Instance ccxt exchange — dibuat sekali, dipakai berkali-kali
_exchange = None

def get_exchange():
    """Inisialisasi ccxt.binance() sekali saja (singleton)."""
    global _exchange
    if _exchange is None:
        import ccxt
        # defaultType=spot + fetchMarkets=['spot'] agar CCXT tidak load dapi
        _exchange = ccxt.binance({"options": {
            "defaultType": "spot",
            "fetchMarkets": ["spot"],
        }})
    return _exchange

# ─── Helper: HTTP GET JSON (hanya untuk Polymarket) ──────────────────────────────
def fetch_json(url, timeout=15):
    """Fetch JSON dari URL, return None kalau gagal."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"[WARN] Gagal fetch: {e}")
        return None

# ─── Slug Generator ──────────────────────────────────────────────────────────────
def get_target_expiry():
    """
    Hitung target expiry = jam 12:00 ET hari ini atau besok.
    Kalau sudah lewat jam 12:00 ET → target = besok.
    Return (slug, target_datetime_ET)
    """
    now_et  = datetime.datetime.now(TIMEZONE_ET)
    noon_et = now_et.replace(hour=12, minute=0, second=0, microsecond=0)

    # Kalau sudah lewat noon ET, target besok
    if now_et >= noon_et:
        target_et = noon_et + datetime.timedelta(days=1)
    else:
        target_et = noon_et

    # Format slug: "bitcoin-up-or-down-on-march-15-2026"
    month_name = target_et.strftime("%B").lower()   # "march", "april", dll
    day        = target_et.day                      # tanpa leading zero
    year       = target_et.year

    slug = f"bitcoin-up-or-down-on-{month_name}-{day}-{year}"
    return slug, target_et

# ─── Polymarket: Ambil Data Event ────────────────────────────────────────────────
def get_polymarket_data(slug):
    """
    Fetch event dari Gamma API berdasarkan slug.
    Return dict berisi price_to_beat, token_up, token_down, atau None kalau gagal.
    """
    url  = GAMMA_API.format(slug=slug)
    data = fetch_json(url)

    if not data or not isinstance(data, list) or len(data) == 0:
        return None

    event   = data[0]
    markets = event.get("markets", [])
    if not markets:
        return None

    market = markets[0]

    # Ambil Price to Beat dari field "line" (prioritas utama)
    price_to_beat = None
    line = market.get("line") or event.get("line")
    if line is not None:
        try:
            price_to_beat = float(line)
        except (ValueError, TypeError):
            pass

    # Ambil token ID Up dan Down dari clobTokenIds
    # Field ini kadang datang sebagai string JSON — perlu di-parse dulu
    raw_tokens = market.get("clobTokenIds", [])
    if isinstance(raw_tokens, str):
        try:
            token_ids = json.loads(raw_tokens)
        except (json.JSONDecodeError, ValueError):
            token_ids = []
    else:
        token_ids = raw_tokens

    raw_outcomes = market.get("outcomes", [])
    if isinstance(raw_outcomes, str):
        try:
            outcomes = json.loads(raw_outcomes)
        except (json.JSONDecodeError, ValueError):
            outcomes = []
    else:
        outcomes = raw_outcomes

    token_up   = None
    token_down = None

    if token_ids and len(token_ids) >= 2:
        # Match berdasarkan nama outcome ("Up"/"Down")
        if outcomes and len(outcomes) >= 2:
            for i, outcome in enumerate(outcomes):
                ol = outcome.lower() if isinstance(outcome, str) else ""
                if "up" in ol or "yes" in ol:
                    token_up = token_ids[i] if i < len(token_ids) else None
                elif "down" in ol or "no" in ol:
                    token_down = token_ids[i] if i < len(token_ids) else None

        # Fallback kalau tidak bisa match: index 0 = Up, 1 = Down
        if token_up is None:
            token_up = token_ids[0]
        if token_down is None:
            token_down = token_ids[1]

    return {
        "price_to_beat": price_to_beat,
        "token_up":      token_up,
        "token_down":    token_down,
        "market":        market,
        "event":         event,
    }

# ─── Price to Beat: Cascade Resolve ─────────────────────────────────────────────
def resolve_price_to_beat(poly_data, target_et):
    """
    Cascade untuk dapat Price to Beat:
    1. Dari field "line" di Gamma API (sudah dicoba di get_polymarket_data)
    2. Parse angka harga dari field "description"
    3. Fallback: fetch close candle 1m Binance kemarin jam 12:00 ET via ccxt
    """
    # Step 1: sudah diambil sebelumnya
    if poly_data.get("price_to_beat") is not None:
        return poly_data["price_to_beat"]

    # Step 2: parse dari description
    desc = (poly_data["event"].get("description") or
            poly_data["market"].get("description") or "")
    prices = re.findall(r'\$[\d,]+\.?\d*', desc)
    for p in prices:
        try:
            val = float(p.replace("$", "").replace(",", ""))
            if 10_000 < val < 1_000_000:   # range masuk akal untuk BTC
                return val
        except ValueError:
            pass

    # Step 3: fallback — fetch candle 1m Binance kemarin jam 12:00 ET via ccxt
    try:
        prev_noon_et = target_et - datetime.timedelta(days=1)
        ts_ms        = int(prev_noon_et.timestamp() * 1000)
        exchange     = get_exchange()
        candles      = exchange.fetch_ohlcv("BTC/USDT", "1m", since=ts_ms, limit=1)
        if candles and len(candles) > 0:
            return float(candles[0][4])   # index 4 = close price
    except Exception as e:
        print(f"[WARN] Gagal fetch candle fallback: {e}")

    return None

# ─── Polymarket: Ambil Odds ──────────────────────────────────────────────────────
def get_odds(token_id):
    """
    Ambil best ask price dari CLOB API.
    Asks diurutkan descending (tertinggi dulu), jadi ambil min() bukan asks[0].
    Return float misal 0.14, atau None kalau gagal.
    """
    if not token_id:
        return None
    url  = CLOB_API.format(token_id=token_id)
    data = fetch_json(url)
    if not data:
        return None
    asks = data.get("asks", [])
    if not asks:
        return None
    try:
        return min(float(a["price"]) for a in asks)
    except (KeyError, ValueError, TypeError):
        return None

# ─── CCXT: Fetch OHLCV ──────────────────────────────────────────────────────────
def fetch_ohlcv(timeframe, limit=100):
    """
    Fetch OHLCV BTC/USDT dari Binance via CCXT (tidak perlu API key).
    Return list of [timestamp, open, high, low, close, volume], atau None kalau gagal.
    """
    try:
        exchange = get_exchange()
        return exchange.fetch_ohlcv("BTC/USDT", timeframe, limit=limit)
    except Exception as e:
        print(f"[WARN] Gagal fetch OHLCV {timeframe}: {e}")
        return None

# ─── Indikator: EMA ─────────────────────────────────────────────────────────────
def calc_ema(closes, period):
    """
    Hitung EMA dengan rumus: EMA = price * k + prev_ema * (1-k)
    k = 2 / (period + 1)
    """
    k   = 2.0 / (period + 1)
    ema = closes[0]
    for price in closes[1:]:
        ema = price * k + ema * (1 - k)
    return ema

# ─── Indikator: RSI ─────────────────────────────────────────────────────────────
def calc_rsi(closes, period=14):
    """
    Hitung RSI dengan Wilder smoothing (standard).
    Return float atau None kalau data tidak cukup.
    """
    if len(closes) < period + 1:
        return None

    deltas = np.diff(closes)
    gains  = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    # Seed: simple average dari period pertama
    avg_gain = np.mean(gains[:period])
    avg_loss = np.mean(losses[:period])

    # Wilder smoothing untuk candle-candle berikutnya
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0

    rs  = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    return round(rsi, 2)

# ─── Indikator: Stochastic RSI ───────────────────────────────────────────────────
def calc_stoch_rsi(closes, rsi_period=14, stoch_period=14, smooth_k=3, smooth_d=3):
    """
    Hitung Stochastic RSI dari array close prices.
    Langkah:
    1. Hitung array RSI penuh dari closes
    2. Terapkan formula Stochastic ke nilai RSI
    3. %K = SMA(raw_stoch, smooth_k)
    4. %D = SMA(%K, smooth_d)
    Butuh minimal 30 candle. Return dict {k, d, k_prev, d_prev} atau None.
    """
    min_candles = rsi_period + stoch_period + smooth_k + smooth_d
    if len(closes) < min_candles:
        return None

    # ── Langkah 1: Hitung array RSI menggunakan Wilder smoothing ──
    deltas = np.diff(closes)
    gains  = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    # Seed awal: rata-rata sederhana dari periode pertama
    avg_gain = float(np.mean(gains[:rsi_period]))
    avg_loss = float(np.mean(losses[:rsi_period]))

    rsi_series = []
    for i in range(rsi_period, len(gains)):
        avg_gain = (avg_gain * (rsi_period - 1) + gains[i]) / rsi_period
        avg_loss = (avg_loss * (rsi_period - 1) + losses[i]) / rsi_period
        if avg_loss == 0:
            rsi_series.append(100.0)
        else:
            rs = avg_gain / avg_loss
            rsi_series.append(100.0 - 100.0 / (1.0 + rs))

    rsi_arr = np.array(rsi_series)
    if len(rsi_arr) < stoch_period:
        return None

    # ── Langkah 2: Hitung raw Stochastic dari nilai RSI ──
    raw_k = []
    for i in range(stoch_period - 1, len(rsi_arr)):
        window = rsi_arr[i - stoch_period + 1 : i + 1]
        mn, mx = float(np.min(window)), float(np.max(window))
        if mx - mn == 0:
            raw_k.append(50.0)
        else:
            raw_k.append((float(rsi_arr[i]) - mn) / (mx - mn) * 100.0)

    if len(raw_k) < smooth_k:
        return None

    raw_k_arr = np.array(raw_k)

    # ── Langkah 3: %K = SMA dari raw_k dengan smooth_k periode ──
    k_vals = np.convolve(raw_k_arr, np.ones(smooth_k) / smooth_k, mode='valid')
    if len(k_vals) < smooth_d + 1:
        return None

    # ── Langkah 4: %D = SMA dari %K dengan smooth_d periode ──
    d_vals = np.convolve(k_vals, np.ones(smooth_d) / smooth_d, mode='valid')
    if len(d_vals) < 2:
        return None

    return {
        "k":      round(float(k_vals[-1]), 1),
        "d":      round(float(d_vals[-1]), 1),
        "k_prev": round(float(k_vals[-2]), 1) if len(k_vals) >= 2 else None,
        "d_prev": round(float(d_vals[-2]), 1) if len(d_vals) >= 2 else None,
    }


def interpret_stoch_rsi(stoch_data):
    """
    Interpretasi Stochastic RSI dan hitung skor UP/DOWN.
    Return (str_display, skor_up, skor_down)
    """
    if stoch_data is None:
        return "N/A", 0, 0

    k      = stoch_data["k"]
    d      = stoch_data["d"]
    k_prev = stoch_data.get("k_prev")
    d_prev = stoch_data.get("d_prev")

    sup, sdn = 0, 0
    parts    = []

    # Cek overbought (>80) dengan kemungkinan cross ke bawah
    if k > 80:
        if k_prev is not None and d_prev is not None and k_prev >= d_prev and k < d:
            parts.append(f"overbought ({k}) + cross ke bawah %D → reversal DOWN")
            sdn += 1
        else:
            parts.append(f"overbought ({k})")

    # Cek oversold (<20) dengan kemungkinan cross ke atas
    elif k < 20:
        if k_prev is not None and d_prev is not None and k_prev <= d_prev and k > d:
            parts.append(f"oversold ({k}) + cross ke atas %D → reversal UP")
            sup += 1
        else:
            parts.append(f"oversold ({k})")

    # Posisi %K vs %D — bullish/bearish cross
    if k > d:
        parts.append(f"%K > %D (bullish bias)")
        sup += 1
    elif k < d:
        parts.append(f"%K < %D (bearish bias)")
        sdn += 1
    else:
        parts.append(f"%K = %D (neutral)")

    return " | ".join(parts) if parts else f"%K={k} | %D={d} (neutral)", sup, sdn


# ─── Indikator: OBV (On Balance Volume) ──────────────────────────────────────────
def calc_obv(ohlcv):
    """
    Hitung OBV kumulatif dan deteksi tren 10 candle terakhir.
    Bandingkan arah OBV vs arah harga untuk cari divergence.
    Return dict {tren, interpretasi, skor_up, skor_down} atau None kalau data tidak cukup.
    """
    if not ohlcv or len(ohlcv) < 12:
        return None

    closes  = [c[4] for c in ohlcv]
    volumes = [c[5] for c in ohlcv]

    # Hitung OBV kumulatif
    obv = [0.0]
    for i in range(1, len(closes)):
        if closes[i] > closes[i - 1]:
            obv.append(obv[-1] + volumes[i])
        elif closes[i] < closes[i - 1]:
            obv.append(obv[-1] - volumes[i])
        else:
            obv.append(obv[-1])

    obv_arr = np.array(obv)

    # Tren OBV: bandingkan rata-rata 5 candle pertama vs 5 candle terakhir dari 10 terakhir
    recent_obv  = obv_arr[-10:]
    obv_first   = float(np.mean(recent_obv[:5]))
    obv_last    = float(np.mean(recent_obv[5:]))

    # Tren harga: bandingkan rata-rata yang sama
    price_first = float(np.mean(closes[-10:-5]))
    price_last  = float(np.mean(closes[-5:]))

    obv_naik   = obv_last   > obv_first
    price_naik = price_last > price_first

    tren = "naik" if obv_naik else "turun"

    # Deteksi konfirmasi atau divergence
    if price_naik and obv_naik:
        interpretasi  = "Konfirmasi UP — harga naik + OBV naik (volume mendukung)"
        skor_up, skor_down = 1, 0
    elif not price_naik and not obv_naik:
        interpretasi  = "Konfirmasi DOWN — harga turun + OBV turun (volume mendukung)"
        skor_up, skor_down = 0, 1
    elif price_naik and not obv_naik:
        interpretasi  = "Divergence BEARISH — harga naik tapi OBV turun (pump palsu)"
        skor_up, skor_down = 0, 1
    else:
        interpretasi  = "Divergence BULLISH — harga turun tapi OBV naik (dump palsu)"
        skor_up, skor_down = 1, 0

    return {
        "tren":         tren,
        "interpretasi": interpretasi,
        "skor_up":      skor_up,
        "skor_down":    skor_down,
    }


# ─── Indikator: Support & Resistance Otomatis (Pivot Point) ──────────────────────
def find_support_resistance(ohlcv, lookback=50, min_touches=2, cluster_range=200):
    """
    Cari level Support & Resistance otomatis dari candle 4H.
    Metode: Pivot Point — swing high = resistance, swing low = support.
    Cluster level yang berdekatan (dalam $cluster_range) untuk temukan S/R kuat.
    Return dict dengan daftar R/S dan interpretasi posisi harga, atau None kalau gagal.
    """
    if not ohlcv:
        return None

    # Ambil 'lookback' candle terakhir
    data = ohlcv[-lookback:] if len(ohlcv) >= lookback else ohlcv
    if len(data) < 5:
        return None

    highs         = [c[2] for c in data]
    lows          = [c[3] for c in data]
    current_price = float(data[-1][4])

    # Kumpulkan semua swing high dan swing low
    swing_highs = []
    swing_lows  = []

    for i in range(1, len(highs) - 1):
        if highs[i] > highs[i - 1] and highs[i] > highs[i + 1]:
            swing_highs.append(float(highs[i]))
        if lows[i] < lows[i - 1] and lows[i] < lows[i + 1]:
            swing_lows.append(float(lows[i]))

    def cluster_levels(raw_levels):
        """
        Kelompokkan level yang berdekatan (selisih < cluster_range).
        Hitung jumlah sentuhan per cluster.
        Return list of {price, touches}, hanya yang >= min_touches.
        """
        if not raw_levels:
            return []
        sorted_lvl = sorted(raw_levels)
        clusters   = [[sorted_lvl[0]]]

        for lvl in sorted_lvl[1:]:
            if lvl - clusters[-1][0] <= cluster_range:
                clusters[-1].append(lvl)
            else:
                clusters.append([lvl])

        result = []
        for cluster in clusters:
            if len(cluster) >= min_touches:
                result.append({
                    "price":   round(float(np.mean(cluster))),
                    "touches": len(cluster),
                })
        return result

    all_resistance = cluster_levels(swing_highs)
    all_support    = cluster_levels(swing_lows)

    # Pisahkan berdasarkan posisi vs harga sekarang
    res_above = sorted([r for r in all_resistance if r["price"] > current_price],
                       key=lambda x: x["price"])[:3]
    sup_below = sorted([s for s in all_support if s["price"] < current_price],
                       key=lambda x: x["price"], reverse=True)[:3]

    # Level yang baru di-break (di sisi berlawanan dari ekspektasi)
    broken_res = sorted([r for r in all_resistance if r["price"] <= current_price],
                        key=lambda x: x["price"], reverse=True)
    broken_sup = sorted([s for s in all_support if s["price"] >= current_price],
                        key=lambda x: x["price"])

    skor_up   = 0
    skor_down = 0
    sinyal_parts = []

    # Cek apakah harga dekat support (<$200)
    if sup_below:
        nearest_sup  = sup_below[0]["price"]
        sel_sup      = current_price - nearest_sup
        if sel_sup < 200:
            sinyal_parts.append(f"Dekat support ${nearest_sup:,.0f} (selisih ${sel_sup:,.0f}) → bounce UP")
            skor_up += 1

    # Cek apakah harga dekat resistance (<$200)
    if res_above:
        nearest_res  = res_above[0]["price"]
        sel_res      = nearest_res - current_price
        if sel_res < 200:
            sinyal_parts.append(f"Dekat resistance ${nearest_res:,.0f} (selisih ${sel_res:,.0f}) → rejection DOWN")
            skor_down += 1

    # Cek baru break resistance ke atas (ada swing_high cluster tepat di bawah, <$500)
    if broken_res and (current_price - broken_res[0]["price"]) < 500:
        sinyal_parts.append(f"Baru break resistance ${broken_res[0]['price']:,.0f} ke atas → bullish")
        skor_up += 1

    # Cek baru break support ke bawah (ada swing_low cluster tepat di atas, <$500)
    if broken_sup and (broken_sup[0]["price"] - current_price) < 500:
        sinyal_parts.append(f"Baru break support ${broken_sup[0]['price']:,.0f} ke bawah → bearish")
        skor_down += 1

    sinyal_str = " | ".join(sinyal_parts) if sinyal_parts else "Tidak ada sinyal S/R"

    # Posisi harga deskriptif
    if sup_below and res_above:
        nearest_sup = sup_below[0]["price"]
        nearest_res = res_above[0]["price"]
        sel_s = current_price - nearest_sup
        sel_r = nearest_res - current_price
        if sel_s < 200:
            posisi_str = f"Dekat support ${nearest_sup:,.0f}"
        elif sel_r < 200:
            posisi_str = f"Dekat resistance ${nearest_res:,.0f}"
        else:
            posisi_str = f"Di antara support ${nearest_sup:,.0f} dan resistance ${nearest_res:,.0f}"
    elif res_above:
        posisi_str = f"Di bawah resistance ${res_above[0]['price']:,.0f}"
    elif sup_below:
        posisi_str = f"Di atas support ${sup_below[0]['price']:,.0f}"
    else:
        posisi_str = "Tidak ada level S/R terdeteksi"

    return {
        "resistances": res_above,
        "supports":    sup_below,
        "posisi_str":  posisi_str,
        "sinyal_str":  sinyal_str,
        "skor_up":     skor_up,
        "skor_down":   skor_down,
    }


# ─── Indikator: ATR (Average True Range) ────────────────────────────────────────
def calc_atr(ohlcv_1d, period=14):
    """
    Hitung ATR dari candle harian (1D).
    True Range per candle = max(high-low, abs(high-close_prev), abs(low-close_prev))
    ATR = rata-rata True Range dari 'period' candle terakhir.
    Return float atau None kalau data tidak cukup.
    """
    if not ohlcv_1d or len(ohlcv_1d) < period + 1:
        return None

    true_ranges = []
    for i in range(1, len(ohlcv_1d)):
        high       = ohlcv_1d[i][2]
        low        = ohlcv_1d[i][3]
        close_prev = ohlcv_1d[i - 1][4]   # close candle sebelumnya

        tr = max(
            high - low,
            abs(high - close_prev),
            abs(low  - close_prev),
        )
        true_ranges.append(tr)

    # Rata-rata 14 True Range terakhir
    atr = float(np.mean(true_ranges[-period:]))
    return round(atr, 2)


# ─── Indikator: BB Width (Squeeze Detector) ──────────────────────────────────────
def calc_bb_width(closes, period=20, num_history=20):
    """
    Hitung BB Width sekarang vs rata-rata 'num_history' candle sebelumnya.
    BB Width = (upper - lower) / middle * 100

    Cara kerja:
    - Hitung BB Width tiap candle dalam 'num_history' candle sebelumnya
    - Bandingkan BB Width sekarang vs rata-rata tersebut

    Return (current_width, avg_width, ratio) atau (None, None, None)
    kalau data tidak cukup.
    """
    if len(closes) < period + num_history:
        return None, None, None

    widths_history = []

    # Hitung BB Width untuk num_history candle terakhir (sebelum candle sekarang)
    # back=1 → closes[:-1] = candle 1 sebelum sekarang, dst
    for back in range(num_history, 0, -1):
        subset = closes[:-back]   # semua candle kecuali 'back' candle terakhir
        if len(subset) < period:
            continue
        upper, middle, lower = calc_bollinger(subset, period)
        if upper is not None and middle is not None and middle != 0:
            w = (upper - lower) / middle * 100
            widths_history.append(w)

    # BB Width candle sekarang (gunakan semua closes)
    upper_now, middle_now, lower_now = calc_bollinger(closes, period)
    if upper_now is None or middle_now is None or middle_now == 0:
        return None, None, None

    current_width = (upper_now - lower_now) / middle_now * 100

    if not widths_history:
        return round(current_width, 2), None, None

    avg_width = float(np.mean(widths_history))
    ratio     = current_width / avg_width if avg_width > 0 else None

    return round(current_width, 2), round(avg_width, 2), ratio


def interpret_bb_width(ratio, last_candle=None):
    """
    Interpretasi BB Width sekarang vs rata-rata berdasarkan ratio.
    ratio       = current_width / avg_width
    last_candle = dict bb_last_candle dari analyze_timeframe (opsional)
                  Kalau ada dan squeeze terdeteksi, tampilkan arah candle terakhir.
    Makin rendah ratio → makin sempit band → potensi breakout besar
    """
    if ratio is None:
        return "N/A"
    if ratio < 0.60:
        # Squeeze ekstrem — cek arah candle untuk konfirmasi arah breakout
        if last_candle is None or last_candle.get("avg_body") is None:
            return "⚡ BB SQUEEZE Ekstrem — arah belum terkonfirmasi → 0 poin"
        if last_candle.get("is_doji"):
            return "⚡ BB SQUEEZE Ekstrem — candle doji, arah belum terkonfirmasi → 0 poin"
        elif last_candle.get("is_bullish"):
            return "⚡ BB SQUEEZE Ekstrem + candle 4H bullish → UP +1"
        else:
            return "⚡ BB SQUEEZE Ekstrem + candle 4H bearish → DOWN +1"
    elif ratio < 0.75:
        return "BB Squeeze — volatilitas rendah, breakout akan terjadi"
    elif ratio > 1.50:
        return "Volatilitas tinggi — pasar sedang bergerak kuat"
    else:
        return "Volatilitas normal"


def interpret_reversal_probability(selisih, atr_1d, sisa_jam, arah_sementara):
    """
    Estimasi peluang harga berbalik arah melewati Price to Beat.

    selisih       : abs(btc_price - price_to_beat)
    atr_1d        : ATR harian (rata-rata gerak BTC dalam 24 jam)
    sisa_jam      : sisa waktu ke resolusi dalam jam (float)
    arah_sementara: "UP" atau "DOWN" (posisi BTC saat ini relatif ke PTB)

    Return dict dengan detail analisis, atau None kalau ATR tidak tersedia.
    """
    if atr_1d is None or atr_1d == 0:
        return None

    proporsi = selisih / atr_1d   # 0.5 = selisih 50% dari ATR harian

    # Interpretasi berdasarkan proporsi selisih vs ATR
    if proporsi < 0.25:
        peluang = "SANGAT MUNGKIN berbalik (selisih < 25% ATR)"
    elif proporsi < 0.50:
        peluang = "MUNGKIN berbalik (selisih 25-50% ATR)"
    elif proporsi < 0.75:
        peluang = "CUKUP SULIT berbalik (selisih 50-75% ATR)"
    elif proporsi <= 1.00:
        peluang = "SULIT berbalik (selisih 75-100% ATR)"
    else:
        peluang = "SANGAT SULIT berbalik (selisih > 1 ATR)"

    # Interpretasi berdasarkan sisa waktu ke resolusi
    if sisa_jam > 20:
        faktor_waktu = f"cukup waktu untuk berbalik ({sisa_jam:.0f} jam)"
    elif sisa_jam >= 10:
        faktor_waktu = f"waktu terbatas ({sisa_jam:.0f} jam)"
    elif sisa_jam >= 3:
        faktor_waktu = f"waktu sangat sempit ({sisa_jam:.0f} jam)"
    else:
        faktor_waktu = f"hampir tidak mungkin berbalik ({sisa_jam:.1f} jam tersisa)"

    # Kesimpulan gabungan — arah reversal = kebalikan dari posisi saat ini
    arah_reversal = "DOWN" if arah_sementara == "UP" else "UP"
    proporsi_pct  = round(proporsi * 100, 1)

    if proporsi < 0.75:
        kualifikasi = "masih realistis tapi tidak dominan"
    else:
        kualifikasi = "sangat sulit"

    kesimpulan = (
        f"Dengan selisih {proporsi_pct}% ATR dan sisa {sisa_jam:.0f} jam, "
        f"{arah_reversal} {kualifikasi}"
    )

    return {
        "proporsi":     round(proporsi, 4),
        "proporsi_pct": proporsi_pct,
        "peluang":      peluang,
        "faktor_waktu": faktor_waktu,
        "kesimpulan":   kesimpulan,
    }


# ─── Indikator: Bollinger Bands ──────────────────────────────────────────────────
def calc_bollinger(closes, period=20, std_mult=2):
    """
    Hitung Bollinger Bands (period 20, std 2).
    Return (upper, middle, lower) atau (None, None, None) kalau data tidak cukup.
    """
    if len(closes) < period:
        return None, None, None

    recent = closes[-period:]
    middle = np.mean(recent)
    std    = np.std(recent, ddof=0)
    upper  = middle + std_mult * std
    lower  = middle - std_mult * std
    return round(upper, 2), round(middle, 2), round(lower, 2)

# ─── Indikator: Volume Trend ─────────────────────────────────────────────────────
def calc_volume_trend(volumes):
    """
    Bandingkan volume candle terakhir vs rata-rata 5 candle sebelumnya.
    > 1.2x → "naik", < 0.8x → "turun", sisanya → "normal"
    """
    if len(volumes) < 6:
        return "normal"

    last_vol = volumes[-1]
    avg_vol  = np.mean(volumes[-6:-1])   # rata-rata 5 candle sebelum terakhir

    if avg_vol == 0:
        return "normal"

    ratio = last_vol / avg_vol
    if ratio > 1.2:
        return "naik"
    elif ratio < 0.8:
        return "turun"
    else:
        return "normal"

# ─── Indikator: EMA Series (array) ──────────────────────────────────────────────
def calc_ema_series(closes, period):
    """
    Hitung EMA sebagai array penuh — dipakai untuk MACD Signal Line.
    Berbeda dengan calc_ema() yang hanya return nilai terakhir.
    """
    k      = 2.0 / (period + 1)
    ema    = closes[0]
    result = [ema]
    for price in closes[1:]:
        ema = price * k + ema * (1 - k)
        result.append(ema)
    return np.array(result)

# ─── Indikator: MACD ─────────────────────────────────────────────────────────────
def calc_macd(closes):
    """
    Hitung MACD standar: EMA(12) - EMA(26), Signal = EMA(9) dari MACD.
    Butuh minimal 35 candle (26 + 9). Return dict atau None kalau data tidak cukup.
    """
    if len(closes) < 35:
        return None

    ema12_series = calc_ema_series(closes, 12)
    ema26_series = calc_ema_series(closes, 26)

    # MACD line mulai valid dari index ke-25 (saat EMA26 punya cukup history)
    macd_series   = ema12_series[25:] - ema26_series[25:]
    signal_series = calc_ema_series(macd_series, 9)

    macd_curr   = macd_series[-1]
    macd_prev   = macd_series[-2]
    signal_curr = signal_series[-1]
    signal_prev = signal_series[-2]
    histogram   = macd_curr - signal_curr

    # Deteksi cross MACD vs Signal
    if macd_prev < signal_prev and macd_curr > signal_curr:
        status = "golden cross (baru bullish)"
    elif macd_prev > signal_prev and macd_curr < signal_curr:
        status = "death cross (baru bearish)"
    elif macd_curr > signal_curr:
        status = "bullish (MACD di atas Signal)"
    else:
        status = "bearish (MACD di bawah Signal)"

    return {
        "macd":      round(float(macd_curr), 2),
        "signal":    round(float(signal_curr), 2),
        "histogram": round(float(histogram), 2),
        "status":    status,
    }

# ─── Deteksi Price Action: Swing High / Swing Low ───────────────────────────────
def detect_price_action(closes):
    """
    Deteksi pola price action dari 20 candle terakhir closes 1H.
    Cari swing high (lebih tinggi dari 2 kiri & kanan) dan
    swing low (lebih rendah dari 2 kiri & kanan).
    Bandingkan 2 swing terakhir untuk tentukan pola.
    Return dict dengan flags dan display string, atau None kalau data tidak cukup.
    """
    data = closes[-20:]   # ambil 20 candle terakhir
    n    = len(data)

    if n < 6:
        return None

    swing_highs = []
    swing_lows  = []

    # Cari swing high: candle lebih tinggi dari 2 candle sebelum dan sesudahnya
    for i in range(2, n - 2):
        if (data[i] > data[i-1] and data[i] > data[i-2] and
                data[i] > data[i+1] and data[i] > data[i+2]):
            swing_highs.append(float(data[i]))

    # Cari swing low: candle lebih rendah dari 2 candle sebelum dan sesudahnya
    for i in range(2, n - 2):
        if (data[i] < data[i-1] and data[i] < data[i-2] and
                data[i] < data[i+1] and data[i] < data[i+2]):
            swing_lows.append(float(data[i]))

    has_highs = len(swing_highs) >= 2
    has_lows  = len(swing_lows) >= 2

    # Tidak cukup data untuk deteksi
    if not has_highs and not has_lows:
        return None

    lower_high  = False
    higher_high = False
    lower_low   = False
    higher_low  = False

    if has_highs:
        if swing_highs[-1] < swing_highs[-2]:
            lower_high = True    # bearish: gagal bikin puncak lebih tinggi
        elif swing_highs[-1] > swing_highs[-2]:
            higher_high = True   # bullish: buat puncak baru lebih tinggi

    if has_lows:
        if swing_lows[-1] > swing_lows[-2]:
            higher_low = True    # bullish: gagal breakdown lebih rendah
        elif swing_lows[-1] < swing_lows[-2]:
            lower_low = True     # bearish: buat titik rendah baru

    up_count   = int(higher_high) + int(higher_low)
    down_count = int(lower_high)  + int(lower_low)

    # Konflik: ada sinyal up dan down bersamaan
    if up_count > 0 and down_count > 0:
        display = "Mixed (sinyal konflik)"
    elif up_count > 0:
        parts = []
        if higher_high:
            parts.append("Higher High")
        if higher_low:
            parts.append("Higher Low")
        display = " + ".join(parts) + " (bullish)"
    elif down_count > 0:
        parts = []
        if lower_high:
            parts.append("Lower High")
        if lower_low:
            parts.append("Lower Low")
        display = " + ".join(parts) + " (bearish)"
    else:
        display = "Tidak ada pola jelas"

    return {
        "display":      display,
        "lower_high":   lower_high,
        "higher_high":  higher_high,
        "lower_low":    lower_low,
        "higher_low":   higher_low,
    }


# ─── Deteksi BB Rejection ─────────────────────────────────────────────────────
def detect_bb_rejection(ohlcv, closes):
    """
    Deteksi rejection dari upper/lower Bollinger Band 1H.
    Cek 10 candle terakhir sebelum candle sekarang (index -11 sampai -2).
    Kalau salah satu menyentuh band DAN harga sekarang sudah berbalik
    melewati middle band → dianggap rejection.
    Return dict dengan display string dan flags.
    """
    n = len(closes)
    if n < 31:   # butuh minimal 20 untuk BB + 11 candle buffer
        return {"display": "N/A", "upper_rejection": False, "lower_rejection": False}

    highs = [c[2] for c in ohlcv]
    lows  = [c[3] for c in ohlcv]

    current_price = float(closes[-1])

    # Hitung middle band saat ini untuk referensi posisi harga sekarang
    _, bb_middle_now, _ = calc_bollinger(closes, 20)
    if bb_middle_now is None:
        return {"display": "N/A", "upper_rejection": False, "lower_rejection": False}

    touched_upper = False
    touched_lower = False

    # Cek 10 candle terakhir sebelum candle sekarang (index -11 s.d. -2)
    for i in range(-11, -1):
        idx = n + i   # absolute index (misal n=100: 94, 95, 96, 97, 98)
        if idx < 20:
            continue

        # Hitung BB pada saat candle ke-idx menggunakan data closes sebelumnya
        upper_i, _, lower_i = calc_bollinger(closes[:idx], 20)

        if upper_i is not None and highs[idx] >= upper_i:
            touched_upper = True
        if lower_i is not None and lows[idx] <= lower_i:
            touched_lower = True

    # Upper rejection: menyentuh upper band DAN harga sekarang sudah turun di bawah middle
    if touched_upper and current_price < bb_middle_now:
        return {
            "display":         "Rejection dari Upper Band (bearish)",
            "upper_rejection": True,
            "lower_rejection": False,
        }

    # Lower rejection: menyentuh lower band DAN harga sekarang sudah naik di atas middle
    if touched_lower and current_price > bb_middle_now:
        return {
            "display":         "Rejection dari Lower Band (bullish)",
            "upper_rejection": False,
            "lower_rejection": True,
        }

    return {
        "display":         "Tidak ada rejection",
        "upper_rejection": False,
        "lower_rejection": False,
    }


# ─── Indikator: VWAP ─────────────────────────────────────────────────────────────
def calc_vwap(ohlcv, since_ts_ms=None):
    """
    Hitung VWAP dari candle OHLCV.
    Typical Price = (High + Low + Close) / 3
    Kalau since_ts_ms diberikan, filter hanya candle >= timestamp tersebut.
    Kalau hasil filter < 3 candle, fallback ke semua candle yang ada.
    Return float atau None kalau data tidak ada.
    """
    if since_ts_ms is not None:
        filtered = [c for c in ohlcv if c[0] >= since_ts_ms]
        if len(filtered) < 3:
            filtered = ohlcv   # fallback: pakai semua candle
    else:
        filtered = ohlcv

    if not filtered:
        return None

    total_tp_vol = 0.0
    total_vol    = 0.0
    for candle in filtered:
        high, low, close, volume = candle[2], candle[3], candle[4], candle[5]
        tp            = (high + low + close) / 3   # Typical Price
        total_tp_vol += tp * volume
        total_vol    += volume

    if total_vol == 0:
        return None

    return round(total_tp_vol / total_vol, 2)

# ─── Analisa Satu Timeframe ──────────────────────────────────────────────────────
def analyze_timeframe(timeframe):
    """
    Fetch OHLCV dan hitung semua indikator untuk satu timeframe.
    Return dict hasil, atau None kalau gagal.
    """
    ohlcv = fetch_ohlcv(timeframe, limit=100)
    if not ohlcv:
        return None

    closes  = np.array([c[4] for c in ohlcv], dtype=float)
    volumes = np.array([c[5] for c in ohlcv], dtype=float)

    current_price = closes[-1]

    ema20 = calc_ema(closes, 20)
    ema50 = calc_ema(closes, 50)
    rsi   = calc_rsi(closes, 14)

    bb_upper, bb_middle, bb_lower = calc_bollinger(closes, 20)

    vol_trend = calc_volume_trend(volumes)

    # Posisi harga vs EMA 20 & 50
    if current_price > ema20 and current_price > ema50:
        pos_ema = "di atas EMA 20 & 50"
    elif current_price < ema20 and current_price < ema50:
        pos_ema = "di bawah EMA 20 & 50"
    else:
        pos_ema = "di antara EMA 20 & 50"

    # Deteksi EMA cross: bandingkan posisi EMA20 vs EMA50 di candle[-2] vs candle[-1]
    ema20_prev = calc_ema(closes[:-1], 20)
    ema50_prev = calc_ema(closes[:-1], 50)
    if ema20_prev < ema50_prev and ema20 > ema50:
        ema_cross = "golden cross"   # EMA20 baru cross ke atas EMA50
    elif ema20_prev > ema50_prev and ema20 < ema50:
        ema_cross = "death cross"    # EMA20 baru cross ke bawah EMA50
    else:
        ema_cross = "tidak ada cross"

    # Posisi harga vs Bollinger Band (toleransi 0.2%)
    pos_boll = "tengah"
    if bb_upper is not None and bb_lower is not None:
        if current_price >= bb_upper * 0.998:
            pos_boll = "upper"
        elif current_price <= bb_lower * 1.002:
            pos_boll = "lower"

    # MACD — dihitung untuk semua timeframe, paling relevan di 4H
    macd_data = calc_macd(closes)

    # VWAP — hanya relevan di 1H, filter candle mulai tengah malam WIB hari ini
    vwap     = None
    vwap_pos = None
    if timeframe == "1h":
        now_wib      = datetime.datetime.now(TIMEZONE_WIB)
        midnight_wib = now_wib.replace(hour=0, minute=0, second=0, microsecond=0)
        midnight_ts  = int(midnight_wib.timestamp() * 1000)
        vwap         = calc_vwap(ohlcv, since_ts_ms=midnight_ts)
        if vwap is not None:
            diff_pct = abs(current_price - vwap) / vwap
            if diff_pct < 0.001:
                vwap_pos = "di VWAP (neutral)"
            elif current_price > vwap:
                vwap_pos = "di atas VWAP (bullish bias)"
            else:
                vwap_pos = "di bawah VWAP (bearish bias)"

    # Price Action — untuk timeframe 1H dan 15m (cukup data swing)
    price_action = None
    if timeframe in ("1h", "15m"):
        price_action = detect_price_action(closes)

    # BB Rejection — untuk 1H, 4H, dan 15m
    bb_rejection = None
    if timeframe in ("1h", "4h", "15m"):
        bb_rejection = detect_bb_rejection(ohlcv, closes)

    # BB Width (Squeeze Detector) — dihitung khusus untuk timeframe 4H
    bb_width_current = None
    bb_width_avg     = None
    bb_width_ratio   = None
    bb_last_candle   = None   # info candle terakhir untuk filter arah squeeze
    if timeframe == "4h":
        bb_width_current, bb_width_avg, bb_width_ratio = calc_bb_width(closes, 20, 20)
        # Hitung arah candle 4H terakhir dan cek doji (body < 30% rata-rata 10 candle sebelumnya)
        last_open  = float(ohlcv[-1][1])
        last_close = float(ohlcv[-1][4])
        body       = abs(last_close - last_open)
        # Rata-rata body 10 candle sebelum candle terakhir
        recent_bodies = [abs(float(c[4]) - float(c[1])) for c in ohlcv[-11:-1]]
        avg_body = float(np.mean(recent_bodies)) if recent_bodies else None
        bb_last_candle = {
            "open":       last_open,
            "close":      last_close,
            "is_bullish": last_close > last_open,
            "is_doji":    (body < avg_body * 0.3) if avg_body else False,
            "avg_body":   avg_body,
        }

    # Stochastic RSI — untuk semua timeframe yang punya cukup candle
    stoch_rsi = calc_stoch_rsi(closes) if len(closes) >= 30 else None

    # OBV — untuk 4H dan 15m (cukup reliable di kedua timeframe ini)
    obv_data = None
    if timeframe in ("4h", "15m"):
        obv_data = calc_obv(ohlcv)

    # Support & Resistance otomatis — hanya untuk 4H
    sr_data = None
    if timeframe == "4h":
        sr_data = find_support_resistance(ohlcv)

    return {
        "price":            round(current_price, 2),
        "ema20":            round(ema20, 2),
        "ema50":            round(ema50, 2),
        "rsi":              rsi,
        "bb_upper":         bb_upper,
        "bb_middle":        bb_middle,
        "bb_lower":         bb_lower,
        "pos_ema":          pos_ema,
        "pos_boll":         pos_boll,
        "vol_trend":        vol_trend,
        "ema_cross":        ema_cross,
        "macd":             macd_data,
        "vwap":             vwap,
        "vwap_pos":         vwap_pos,
        "price_action":     price_action,
        "bb_rejection":     bb_rejection,
        "bb_width_current": bb_width_current,
        "bb_width_avg":     bb_width_avg,
        "bb_width_ratio":   bb_width_ratio,
        "bb_last_candle":   bb_last_candle,
        "stoch_rsi":        stoch_rsi,
        "obv_data":         obv_data,
        "sr_data":          sr_data,
    }

# ─── Format Helper ───────────────────────────────────────────────────────────────
def fmt_price(val):
    """Format angka jadi string harga, N/A kalau None."""
    if val is None:
        return "N/A"
    return f"${val:,.2f}"

def fmt_odds(val):
    """Format odds (0.0–1.0) jadi sen, N/A kalau None."""
    if val is None:
        return "N/A"
    return f"{round(val * 100)}¢"

def fmt_na(val):
    """Return string val, atau N/A kalau None."""
    if val is None:
        return "N/A"
    return str(val)

# ─── Derivatives: Funding Rate Binance Futures ───────────────────────────────────
def fetch_funding_rate():
    """
    Ambil funding rate terbaru BTC/USDT dari Binance Futures API.
    Endpoint: GET https://fapi.binance.com/fapi/v1/fundingRate?symbol=BTCUSDT&limit=1
    Return (rate_pct, interpretasi, skor_up, skor_down) atau (None, None, 0, 0) kalau gagal.
    """
    url  = "https://fapi.binance.com/fapi/v1/fundingRate?symbol=BTCUSDT&limit=1"
    data = fetch_json(url)

    if not data or not isinstance(data, list) or len(data) == 0:
        return None, None, 0, 0

    try:
        rate = float(data[0]["fundingRate"]) * 100   # konversi ke persen
    except (KeyError, ValueError, TypeError):
        return None, None, 0, 0

    # Interpretasi dan scoring sesuai threshold
    if rate > 0.05:
        interpretasi  = f"TINGGI — terlalu banyak long, waspada reversal DOWN"
        skor_up, skor_down = 0, 1
    elif rate >= 0.01:
        interpretasi  = f"Normal bullish bias → dukung UP"
        skor_up, skor_down = 1, 0
    elif rate >= -0.01:
        interpretasi  = f"Neutral"
        skor_up, skor_down = 0, 0
    elif rate >= -0.05:
        interpretasi  = f"Negatif — potensi short squeeze → dukung UP"
        skor_up, skor_down = 1, 0
    else:
        interpretasi  = f"SANGAT NEGATIF — squeeze besar → dukung UP kuat"
        skor_up, skor_down = 2, 0

    return rate, interpretasi, skor_up, skor_down


# ─── Derivatives: Long/Short Ratio Binance Futures ───────────────────────────────
def fetch_long_short_ratio():
    """
    Ambil Long/Short Ratio BTC/USDT dari Binance Futures API.

    Mengambil 3 data sekaligus:
    1. topLongShortPositionRatio 4H  → scoring utama (value-based, paling akurat,
                                       mirip dengan yang ditampilkan CoinGlass)
    2. topLongShortPositionRatio 12H → konfirmasi trend harian
    3. takerlongshortRatio 1h×3      → rata-rata 3 candle 1H terakhir (lebih stabil,
                                       tidak reaktif terhadap satu spike volume)

    Fallback ke globalLongShortAccountRatio 1H kalau topLongShortPositionRatio gagal.

    Return dict berisi semua data, atau None kalau semua endpoint gagal.
    """
    result = {
        "ratio_4h":   None, "long_4h":   None, "short_4h":   None,
        "ratio_12h":  None, "long_12h":  None, "short_12h":  None,
        "taker_buy":  None, "taker_sell": None,
        "interpretasi": None, "skor_up": 0, "skor_down": 0,
        "source": None,
    }

    # ── 1. Top Trader Position Ratio 4H (primary untuk scoring) ──────────────
    # Menggunakan VALUE posisi, bukan jumlah akun → lebih akurat
    # Ini yang paling mendekati data yang ditampilkan CoinGlass
    url_4h = (
        "https://fapi.binance.com/futures/data/topLongShortPositionRatio"
        "?symbol=BTCUSDT&period=4h&limit=1"
    )
    data_4h = fetch_json(url_4h)
    if data_4h and isinstance(data_4h, list) and len(data_4h) > 0:
        try:
            entry          = data_4h[0]
            result["ratio_4h"] = float(entry["longShortRatio"])
            result["long_4h"]  = float(entry["longAccount"])  * 100
            result["short_4h"] = float(entry["shortAccount"]) * 100
            result["source"]   = "top_position_4h"
        except (KeyError, ValueError, TypeError):
            pass

    # ── 2. Top Trader Position Ratio 12H (konfirmasi trend harian) ───────────
    url_12h = (
        "https://fapi.binance.com/futures/data/topLongShortPositionRatio"
        "?symbol=BTCUSDT&period=12h&limit=1"
    )
    data_12h = fetch_json(url_12h)
    if data_12h and isinstance(data_12h, list) and len(data_12h) > 0:
        try:
            entry           = data_12h[0]
            result["ratio_12h"] = float(entry["longShortRatio"])
            result["long_12h"]  = float(entry["longAccount"])  * 100
            result["short_12h"] = float(entry["shortAccount"]) * 100
        except (KeyError, ValueError, TypeError):
            pass

    # ── 3. Taker Buy/Sell Ratio 1H — rata-rata 3 candle terakhir ─────────────
    # Pakai limit=3 lalu rata-ratakan supaya tidak terlalu reaktif terhadap
    # satu spike volume (penting di night mode ketika candle baru saja mulai)
    url_taker = (
        "https://fapi.binance.com/futures/data/takerlongshortRatio"
        "?symbol=BTCUSDT&period=1h&limit=3"
    )
    data_taker = fetch_json(url_taker)
    if data_taker and isinstance(data_taker, list) and len(data_taker) > 0:
        try:
            buy_pcts = []
            for entry in data_taker:
                buy_ratio = float(entry["buySellRatio"])
                buy_pcts.append(buy_ratio / (1.0 + buy_ratio) * 100)
            buy_pct  = sum(buy_pcts) / len(buy_pcts)   # rata-rata 3 candle
            sell_pct = 100.0 - buy_pct
            result["taker_buy"]  = buy_pct
            result["taker_sell"] = sell_pct
        except (KeyError, ValueError, TypeError):
            pass

    # ── Fallback ke globalLongShortAccountRatio 1H kalau top position gagal ──
    if result["source"] is None:
        url_global = (
            "https://fapi.binance.com/futures/data/globalLongShortAccountRatio"
            "?symbol=BTCUSDT&period=1h&limit=1"
        )
        data_global = fetch_json(url_global)
        if data_global and isinstance(data_global, list) and len(data_global) > 0:
            try:
                entry          = data_global[0]
                result["ratio_4h"] = float(entry["longShortRatio"])
                result["long_4h"]  = float(entry["longAccount"])  * 100
                result["short_4h"] = float(entry["shortAccount"]) * 100
                result["source"]   = "global_account_1h"
            except (KeyError, ValueError, TypeError):
                pass

    # Kalau semua endpoint gagal, return None
    if result["source"] is None:
        return None

    # ── Scoring berdasarkan data utama (4H top position atau fallback) ────────
    # Logic contrarian: terlalu banyak satu sisi → market cenderung berbalik
    long_pct = result["long_4h"]

    if long_pct > 60:
        result["interpretasi"]  = f"Terlalu banyak long ({long_pct:.1f}%) — contrarian bearish → dukung DOWN"
        result["skor_up"], result["skor_down"] = 0, 1
    elif long_pct >= 55:
        result["interpretasi"]  = f"Long sedikit dominan ({long_pct:.1f}%) → dukung UP"
        result["skor_up"], result["skor_down"] = 1, 0
    elif long_pct >= 45:
        result["interpretasi"]  = f"Seimbang ({long_pct:.1f}%) — neutral"
        result["skor_up"], result["skor_down"] = 0, 0
    elif long_pct >= 40:
        result["interpretasi"]  = f"Short sedikit dominan ({long_pct:.1f}%) → dukung DOWN"
        result["skor_up"], result["skor_down"] = 0, 1
    else:
        result["interpretasi"]  = f"Terlalu banyak short ({long_pct:.1f}%) — contrarian bullish → dukung UP"
        result["skor_up"], result["skor_down"] = 1, 0

    return result


# ─── Derivatives: Open Interest Trend (Leading Indicator) ────────────────────────
def fetch_open_interest_trend():
    """
    Fetch histori Open Interest dari Binance Futures (8 data terakhir = 8 jam).
    Endpoint: GET /futures/data/openInterestHist?symbol=BTCUSDT&period=1h&limit=8
    OI adalah leading indicator — perubahan OI menunjukkan posisi baru terbuka/tutup.
    Return dict atau None kalau gagal.
    """
    url = (
        "https://fapi.binance.com/futures/data/openInterestHist"
        "?symbol=BTCUSDT&period=1h&limit=8"
    )
    data = fetch_json(url)

    if not data or not isinstance(data, list) or len(data) < 2:
        return None

    try:
        # Data diurutkan dari lama ke baru (index 0 = paling lama)
        oi_values = [float(d["sumOpenInterest"]) for d in data]
        oi_now    = oi_values[-1]
        # OI 4 jam lalu: index ke-4 dari belakang (kalau ada), atau index pertama
        oi_4h_ago = oi_values[-5] if len(oi_values) >= 5 else oi_values[0]
        oi_8h_ago = oi_values[0]

        # Hitung persentase perubahan
        tren_pct_4h = ((oi_now - oi_4h_ago) / oi_4h_ago * 100) if oi_4h_ago > 0 else 0.0
        tren_pct_8h = ((oi_now - oi_8h_ago) / oi_8h_ago * 100) if oi_8h_ago > 0 else 0.0

        # oi_naik = perbandingan langsung, tidak pakai threshold persentase
        # agar arah yang ditampilkan selalu konsisten dengan angka yang tertera
        oi_naik = oi_now > oi_4h_ago

        return {
            "oi_now":       oi_now,
            "oi_4h_ago":    oi_4h_ago,
            "tren_pct_4h":  round(tren_pct_4h, 2),
            "tren_pct_8h":  round(tren_pct_8h, 2),
            "oi_naik":      oi_naik,
        }
    except (KeyError, ValueError, TypeError, IndexError):
        return None


def interpret_oi(oi_data, price_naik, fr_rate=None):
    """
    Interpretasi tren OI berdasarkan arah harga.
    oi_data    : hasil fetch_open_interest_trend()
    price_naik : True kalau harga sekarang > harga 4H lalu, False sebaliknya
    fr_rate    : funding rate terkini (opsional) — dipakai untuk konfirmasi SHORT COVERING
    Return (interpretasi_str, skor_up, skor_down)
    """
    if oi_data is None or price_naik is None:
        return "N/A", 0, 0

    oi_naik = oi_data["oi_naik"]
    tren    = "naik" if oi_naik else "turun"
    pct     = abs(oi_data["tren_pct_4h"])

    if oi_naik and price_naik:
        interp = f"OI {tren} {pct:.1f}% + harga naik → LONG BUILDUP (momentum kuat)"
        return interp, 1, 0
    elif oi_naik and not price_naik:
        interp = f"OI {tren} {pct:.1f}% + harga turun → SHORT BUILDUP"
        return interp, 0, 1
    elif not oi_naik and price_naik:
        interp = f"OI {tren} {pct:.1f}% + harga naik → LONG UNWIND (pump lemah)"
        return interp, 0, 1
    else:
        # OI turun + harga turun: bisa short covering, long cut loss, atau deleveraging biasa
        # Perlu konfirmasi dari FR — kalau FR negatif, short memang dominan → SHORT COVERING valid
        if fr_rate is not None and fr_rate < -0.01:
            interp = f"OI {tren} {pct:.1f}% + harga turun + FR negatif ({fr_rate:+.4f}%) → SHORT COVERING terkonfirmasi"
            return interp, 1, 0
        else:
            # Tanpa konfirmasi FR, sinyal terlalu ambiguous (bisa long cut loss atau deleveraging)
            interp = f"OI {tren} {pct:.1f}% + harga turun → NETRAL (ambiguous tanpa konfirmasi FR negatif)"
            return interp, 0, 0


# ─── Multi-Timeframe Confluence ───────────────────────────────────────────────────
def calc_mtf_confluence(tf15m, tf1h, tf4h):
    """
    Deteksi apakah ketiga timeframe (15m, 1H, 4H) sepakat ke satu arah.
    Bias per TF dihitung dari EMA, RSI, Stoch RSI, OBV, dan Price Action.
    Return dict dengan bias per TF, label confluence, dan poin scoring.
    """
    def _tf_bias(tf_data):
        """
        Hitung bias satu timeframe: +1 bullish, -1 bearish, 0 neutral.
        Gunakan voting sederhana dari beberapa indikator.
        """
        if tf_data is None:
            return None

        score = 0

        # EMA: posisi harga vs EMA 20 & 50
        pos_ema = tf_data.get("pos_ema", "")
        if "di atas" in pos_ema:
            score += 1
        elif "di bawah" in pos_ema:
            score -= 1

        # RSI: zone bullish atau bearish
        rsi = tf_data.get("rsi")
        if rsi is not None:
            if rsi > 55:
                score += 1
            elif rsi < 45:
                score -= 1

        # Stoch RSI: posisi %K vs %D
        stoch = tf_data.get("stoch_rsi")
        if stoch:
            if stoch["k"] > stoch["d"]:
                score += 1
            elif stoch["k"] < stoch["d"]:
                score -= 1

        # OBV: konfirmasi atau divergence
        obv = tf_data.get("obv_data")
        if obv:
            score += obv["skor_up"]
            score -= obv["skor_down"]

        # Price Action: higher/lower high/low
        pa = tf_data.get("price_action")
        if pa:
            if pa.get("higher_high") or pa.get("higher_low"):
                score += 1
            if pa.get("lower_high") or pa.get("lower_low"):
                score -= 1

        # Konversi ke bias sederhana
        if score > 0:
            return 1      # bullish
        elif score < 0:
            return -1     # bearish
        else:
            return 0      # neutral

    def _label(b):
        """Konversi nilai bias ke label teks."""
        if b == 1:
            return "BULLISH"
        elif b == -1:
            return "BEARISH"
        elif b == 0:
            return "NEUTRAL"
        return "N/A"

    bias_15m = _tf_bias(tf15m)
    bias_1h  = _tf_bias(tf1h)
    bias_4h  = _tf_bias(tf4h)

    # Kumpulkan bias yang valid (bukan None = TF dilewati)
    valid = [(b, name) for b, name in [
        (bias_15m, "15m"), (bias_1h, "1h"), (bias_4h, "4h")
    ] if b is not None]

    if not valid:
        return {
            "bias_15m": "N/A", "bias_1h": "N/A", "bias_4h": "N/A",
            "confluence": "N/A", "label": "N/A",
            "skor_up": 0, "skor_down": 0,
        }

    up_count   = sum(1 for b, _ in valid if b == 1)
    dn_count   = sum(1 for b, _ in valid if b == -1)
    total      = len(valid)

    # Tentukan confluence berdasarkan jumlah TF yang sepakat
    if up_count == total:
        confluence = "STRONG UP"
        label      = "STRONG UP CONFLUENCE"
        sup, sdn   = 2, 0
    elif dn_count == total:
        confluence = "STRONG DOWN"
        label      = "STRONG DOWN CONFLUENCE"
        sup, sdn   = 0, 2
    elif up_count >= 2 and up_count > dn_count:
        confluence = "WEAK UP"
        label      = "WEAK UP CONFLUENCE"
        sup, sdn   = 1, 0
    elif dn_count >= 2 and dn_count > up_count:
        confluence = "WEAK DOWN"
        label      = "WEAK DOWN CONFLUENCE"
        sup, sdn   = 0, 1
    else:
        confluence = "CONFLICTED"
        label      = "CONFLICTED"
        sup, sdn   = 0, 0

    return {
        "bias_15m":   _label(bias_15m),
        "bias_1h":    _label(bias_1h),
        "bias_4h":    _label(bias_4h),
        "confluence": confluence,
        "label":      label,
        "skor_up":    sup,
        "skor_down":  sdn,
    }


# ─── Options Max Pain (Deribit) ───────────────────────────────────────────────────
def fetch_options_max_pain():
    """
    Hitung Max Pain BTC dari data options Deribit (gratis, tidak perlu API key).
    Max Pain = level harga dimana total kerugian option holder paling besar.
    Market maker cenderung mendorong harga ke level ini menjelang expiry.

    Menggunakan get_instruments (dengan expiration_timestamp) untuk filter expiry
    yang akurat — lebih reliable dari string matching nama instrumen.
    Return dict atau None kalau gagal.
    """
    try:
        # STEP 1: Ambil daftar instrumen options BTC aktif beserta expiration_timestamp
        url_inst = (
            "https://www.deribit.com/api/v2/public/get_instruments"
            "?currency=BTC&kind=option&expired=false"
        )
        data_inst = fetch_json(url_inst, timeout=5)
        if not data_inst or "result" not in data_inst:
            return None

        instruments_list = data_inst["result"]

        # STEP 2: Filter instrumen yang expire hari ini (08:00 UTC = jam expiry standar Deribit)
        now_utc   = datetime.datetime.now(datetime.timezone.utc)
        today     = now_utc.date()
        today_start_ms = int(
            datetime.datetime(today.year, today.month, today.day, 8, 0, 0,
                              tzinfo=datetime.timezone.utc).timestamp() * 1000
        )
        today_end_ms = today_start_ms + 24 * 3600 * 1000   # window 24 jam

        today_insts = [
            inst for inst in instruments_list
            if today_start_ms <= inst.get("expiration_timestamp", 0) < today_end_ms
        ]

        # Kalau tidak ada expiry hari ini, ambil expiry terdekat berikutnya
        if not today_insts:
            now_ms       = int(now_utc.timestamp() * 1000)
            future_insts = [
                inst for inst in instruments_list
                if inst.get("expiration_timestamp", 0) > now_ms
            ]
            if not future_insts:
                return None
            min_exp      = min(inst["expiration_timestamp"] for inst in future_insts)
            today_insts  = [inst for inst in future_insts
                            if inst["expiration_timestamp"] == min_exp]

        # Label expiry untuk ditampilkan (format DDMMMYY dari timestamp)
        target_exp_ms  = today_insts[0].get("expiration_timestamp", 0)
        target_exp_dt  = datetime.datetime.fromtimestamp(
            target_exp_ms / 1000, tz=datetime.timezone.utc
        )
        target_exp_str = target_exp_dt.strftime("%d%b%y").upper()
        target_names   = {inst["instrument_name"] for inst in today_insts}

        # STEP 3: Ambil OI per instrumen dari book summary (1 call efisien)
        url_book = (
            "https://www.deribit.com/api/v2/public/get_book_summary_by_currency"
            "?currency=BTC&kind=option"
        )
        data_book = fetch_json(url_book, timeout=5)
        if not data_book or "result" not in data_book:
            return None

        # Kumpulkan OI per strike dan tipe — hanya instrumen dengan expiry target
        calls = {}   # {strike: total_oi}
        puts  = {}   # {strike: total_oi}
        for entry in data_book["result"]:
            name = entry.get("instrument_name", "")
            if name not in target_names:
                continue
            parts = name.split("-")
            if len(parts) != 4:
                continue
            try:
                strike   = float(parts[2])
                oi       = float(entry.get("open_interest", 0) or 0)
                opt_type = parts[3]   # "C" atau "P"
                if opt_type == "C":
                    calls[strike] = calls.get(strike, 0) + oi
                elif opt_type == "P":
                    puts[strike]  = puts.get(strike, 0) + oi
            except (ValueError, TypeError):
                continue

        all_strikes = sorted(set(list(calls.keys()) + list(puts.keys())))
        if not all_strikes:
            return None

        # STEP 4-5: Hitung Max Pain
        # pain(P) = Σ_K [ max(0, P-K) × call_OI(K) + max(0, K-P) × put_OI(K) ]
        # Strike dengan total pain terkecil = Max Pain (market maker paling diuntungkan)
        min_pain   = float("inf")
        max_pain_p = all_strikes[0]
        for candidate in all_strikes:
            total = sum(
                max(0.0, candidate - k) * calls.get(k, 0)
                + max(0.0, k - candidate) * puts.get(k, 0)
                for k in all_strikes
            )
            if total < min_pain:
                min_pain   = total
                max_pain_p = candidate

        return {
            "max_pain":  max_pain_p,
            "expiry":    target_exp_str,
            "n_strikes": len(all_strikes),
        }

    except Exception as e:
        print(f"[WARN] fetch_options_max_pain gagal: {e}")
        return None


# ─── Fear & Greed Index (alternative.me) ──────────────────────────────────────────
def fetch_fear_greed():
    """
    Ambil Fear & Greed Index dari api.alternative.me (gratis, no API key).
    Ambil 2 data: hari ini dan kemarin untuk deteksi perubahan cepat.
    Return dict atau None kalau gagal.
    """
    try:
        url  = "https://api.alternative.me/fng/?limit=2"
        data = fetch_json(url, timeout=5)
        if not data or "data" not in data or len(data["data"]) < 1:
            return None

        hari_ini = data["data"][0]
        kemarin  = data["data"][1] if len(data["data"]) >= 2 else None

        nilai      = int(hari_ini.get("value", 50))
        label      = hari_ini.get("value_classification", "Unknown")
        nilai_kema = int(kemarin.get("value", 50)) if kemarin else None
        perubahan  = (nilai - nilai_kema) if nilai_kema is not None else None

        # Scoring: gunakan label value_classification dari API (bukan hardcoded range)
        # API mengembalikan: "Extreme Fear", "Fear", "Neutral", "Greed", "Extreme Greed"
        if label == "Extreme Fear":
            skor_up, skor_down = 1, 0
            interp = "Extreme Fear → contrarian UP +1"
        elif label == "Extreme Greed":
            skor_up, skor_down = 0, 1
            interp = "Extreme Greed → contrarian DOWN +1"
        else:
            skor_up, skor_down = 0, 0
            interp = f"{label} → 0 poin"

        return {
            "nilai":         nilai,
            "label":         label,
            "interpretasi":  interp,
            "nilai_kemarin": nilai_kema,
            "perubahan":     perubahan,
            "skor_up":       skor_up,
            "skor_down":     skor_down,
        }

    except Exception as e:
        print(f"[WARN] fetch_fear_greed gagal: {e}")
        return None


# ─── OI Change 24H (Exchange Flow Estimasi) ───────────────────────────────────────
def fetch_oi_change_24h(ohlcv_4h):
    """
    Estimasi exchange flow dari perubahan Open Interest 24 jam.
    Bandingkan OI sekarang vs OI 24 jam lalu + arah harga dari candle 4H.

    Arah harga 24H: ohlcv_4h[-1][4] (close terbaru) vs ohlcv_4h[-7][4] (close 24 jam lalu).
    Butuh ohlcv_4h minimal 7 candle — pastikan fetch_ohlcv("4h", limit=8) di main().

    Threshold NETRAL: perubahan OI < 0.5% dianggap tidak signifikan.

    Scoring yang benar:
      SHORT COVERING (OI turun + harga naik) → aksi tutup posisi short → UP +1
      LONG CLOSING   (OI turun + harga turun) → aksi tutup posisi long → DOWN +1

    Return dict atau None kalau gagal.
    """
    try:
        # Ambil 25 data OI per jam → index 0 = ~24 jam lalu, index -1 = sekarang
        url  = (
            "https://fapi.binance.com/futures/data/openInterestHist"
            "?symbol=BTCUSDT&period=1h&limit=25"
        )
        data = fetch_json(url, timeout=5)
        if not data or not isinstance(data, list) or len(data) < 2:
            return None

        oi_values     = [float(d["sumOpenInterest"]) for d in data]
        oi_now        = oi_values[-1]
        oi_24h_ago    = oi_values[0]   # data terlama dalam window = ~24 jam lalu

        oi_change_24h = ((oi_now - oi_24h_ago) / oi_24h_ago * 100) if oi_24h_ago > 0 else 0.0

        # Arah harga 24H: close candle 4H terbaru vs close candle 4H 24 jam lalu (index -7)
        # Gunakan bool() eksplisit karena nilai numpy.float64 → numpy.bool_ → is True gagal
        price_naik_24h = None
        if ohlcv_4h and len(ohlcv_4h) >= 7:
            price_now_4h  = float(ohlcv_4h[-1][4])
            price_24h_4h  = float(ohlcv_4h[-7][4])
            price_naik_24h = bool(price_now_4h > price_24h_4h)

        # Threshold NETRAL: OI berubah < 0.5% = tidak signifikan, tidak perlu scoring
        NETRAL_THRESHOLD = 0.5
        oi_naik   = oi_now > oi_24h_ago
        skor_up   = 0
        skor_down = 0

        if abs(oi_change_24h) < NETRAL_THRESHOLD:
            flow_label = "NETRAL"
            interp     = f"Perubahan OI kecil ({oi_change_24h:+.2f}%) → tidak signifikan"
        elif oi_naik and price_naik_24h is True:
            flow_label = "INFLOW (LONG BUILDUP)"
            interp     = "OI naik + harga naik 24H → LONG BUILDUP → bullish"
            skor_up    = 1
        elif oi_naik and price_naik_24h is False:
            flow_label = "INFLOW (SHORT BUILDUP)"
            interp     = "OI naik + harga turun 24H → SHORT BUILDUP → bearish"
            skor_down  = 1
        elif not oi_naik and price_naik_24h is True:
            flow_label = "OUTFLOW (SHORT COVERING)"
            interp     = "OI turun + harga naik 24H → SHORT COVERING → UP +1"
            skor_up    = 1   # SHORT COVERING = bullish (aksi tutup short)
        elif not oi_naik and price_naik_24h is False:
            flow_label = "OUTFLOW (LONG CLOSING)"
            interp     = "OI turun + harga turun 24H → LONG CLOSING → DOWN +1"
            skor_down  = 1   # LONG CLOSING = bearish (aksi tutup long)
        else:
            flow_label = "NETRAL"
            interp     = "Tidak cukup data harga 24H untuk interpretasi"

        # Signifikan kalau perubahan OI ≥ 2%
        signifikan = abs(oi_change_24h) >= 2.0

        return {
            "oi_change_24h": round(oi_change_24h, 2),
            "flow_label":    flow_label,
            "interpretasi":  interp,
            "signifikan":    signifikan,
            "skor_up":       skor_up,
            "skor_down":     skor_down,
        }

    except Exception as e:
        print(f"[WARN] fetch_oi_change_24h gagal: {e}")
        return None


# ─── Conflict Ratio ────────────────────────────────────────────────────────────────
def calc_conflict_ratio(skor_up, skor_down):
    """
    Hitung rasio konflik antara sinyal UP dan DOWN.
    conflict_ratio = min(up, down) / max(up, down)
    Mendekati 1.0 = sinyal sangat bertentangan (tidak ada arah dominan).
    Return (ratio, label, catatan).
    """
    # Tidak ada skor sama sekali
    if skor_up == 0 and skor_down == 0:
        return 0.0, "N/A", "Tidak ada sinyal"

    # Salah satu sisi nol = arah sangat jelas
    if skor_up == 0 or skor_down == 0:
        return 0.0, "KONSISTEN", "✅ Arah dominan sangat jelas"

    ratio = round(min(skor_up, skor_down) / max(skor_up, skor_down), 2)

    if ratio > 0.7:
        label   = "SANGAT KONFLIK"
        catatan = "⚠️ Sinyal sangat campur — SKIP dianjurkan"
    elif ratio >= 0.5:
        label   = "KONFLIK SEDANG"
        catatan = "⚠️ Ada sinyal berlawanan — kurangi bet size 30%"
    else:
        label   = "KONSISTEN"
        catatan = "✅ Arah dominan cukup jelas"

    return ratio, label, catatan


# ─── Trade Summary: Baca trades.json ─────────────────────────────────────────────
def load_trade_summary():
    """
    Baca file trades.json dan return summary untuk ditampilkan di output.
    Kalau file tidak ada → buat otomatis dengan struktur kosong.
    Kalau trades kosong → return None supaya output menampilkan pesan kosong.
    """
    trades_path = os.path.join(os.path.dirname(__file__), "trades.json")

    # Buat file kalau belum ada
    if not os.path.exists(trades_path):
        struktur_kosong = {
            "bankroll_awal": 78.07,
            "bankroll_sekarang": 78.07,
            "total_trades": 0,
            "total_menang": 0,
            "total_kalah": 0,
            "winrate": 0.0,
            "total_pnl": 0.0,
            "trades": []
        }
        with open(trades_path, "w") as f:
            json.dump(struktur_kosong, f, indent=2)
        return None

    try:
        with open(trades_path, "r") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None

    # Kalau belum ada trade, return None
    if not data.get("trades"):
        return None

    return data

# ─── Auto-Scoring ─────────────────────────────────────────────────────────────────
def calc_score(btc_price, price_to_beat, tf4h, tf1h,
               fr_skor_up, fr_skor_down, ls_skor_up, ls_skor_down,
               tf15m=None, mtf_confluence=None,
               oi_skor_up=0, oi_skor_down=0,
               is_night_mode=False, fr_rate=None):
    """
    Hitung skor otomatis berdasarkan semua indikator teknikal.
    Tidak termasuk: Liquidation Heatmap (manual) dan Data Ekonomi (eksternal).
    Night mode: lewati semua indikator 1H, pakai threshold FR berbeda.
    Return (skor_up, skor_down, confidence, rekomendasi)
    """
    sup = 0   # akumulasi poin UP
    sdn = 0   # akumulasi poin DOWN

    # 1. Price to Beat vs Harga Sekarang
    if btc_price is not None and price_to_beat is not None:
        if btc_price > price_to_beat:
            sup += 1
        elif btc_price < price_to_beat:
            sdn += 1

    # 2. RSI 4H — oversold/overbought dan momentum
    if tf4h and tf4h.get("rsi") is not None:
        rsi4 = tf4h["rsi"]
        if rsi4 < 30:
            sup += 2   # oversold → potensi naik
        elif rsi4 > 70:
            sdn += 2   # overbought → potensi turun
        elif 45 <= rsi4 <= 70:
            sup += 1   # momentum bullish
        elif 30 <= rsi4 < 45:
            sdn += 1   # momentum bearish

    # 3. EMA 4H — posisi harga dan cross
    if tf4h:
        pos4 = tf4h.get("pos_ema", "")
        if "di atas" in pos4:
            sup += 2
        elif "di bawah" in pos4:
            sdn += 2
        cross4 = tf4h.get("ema_cross", "")
        if "golden" in cross4:
            sup += 1
        elif "death" in cross4:
            sdn += 1

    # 4. MACD 4H — status termasuk golden/death cross
    if tf4h and tf4h.get("macd"):
        status = tf4h["macd"].get("status", "")
        if "golden cross" in status:
            sup += 2   # bullish (+1) + golden cross (+1)
        elif "death cross" in status:
            sdn += 2   # bearish (+1) + death cross (+1)
        elif "bullish" in status:
            sup += 1
        elif "bearish" in status:
            sdn += 1

    # 5. BB Rejection 4H
    if tf4h and tf4h.get("bb_rejection"):
        br4 = tf4h["bb_rejection"]
        if br4.get("lower_rejection"):
            sup += 1
        elif br4.get("upper_rejection"):
            sdn += 1

    # 6–12. Indikator 1H — dilewati di night mode (belum valid < 14 candle)
    if not is_night_mode:

        # 6. EMA 1H — posisi harga
        if tf1h:
            pos1 = tf1h.get("pos_ema", "")
            if "di atas" in pos1:
                sup += 1
            elif "di bawah" in pos1:
                sdn += 1

        # 7. RSI 1H — oversold/overbought dan momentum
        if tf1h and tf1h.get("rsi") is not None:
            rsi1 = tf1h["rsi"]
            if rsi1 < 30:
                sup += 1
            elif rsi1 > 70:
                sdn += 1
            elif 45 <= rsi1 <= 70:
                sup += 1
            elif 30 <= rsi1 < 45:
                sdn += 1

        # 8. VWAP 1H — posisi harga relatif ke VWAP
        if tf1h and tf1h.get("vwap_pos"):
            vpos = tf1h["vwap_pos"]
            if "di atas" in vpos:
                sup += 1
            elif "di bawah" in vpos:
                sdn += 1

        # 9. Price Action 1H — Higher/Lower High/Low
        if tf1h and tf1h.get("price_action"):
            pa = tf1h["price_action"]
            if pa.get("higher_high"):
                sup += 1
            if pa.get("higher_low"):
                sup += 1
            if pa.get("lower_high"):
                sdn += 1
            if pa.get("lower_low"):
                sdn += 1

        # 10. BB Rejection 1H — rejection dari upper/lower band
        if tf1h and tf1h.get("bb_rejection"):
            br1 = tf1h["bb_rejection"]
            if br1.get("lower_rejection"):
                sup += 1
            elif br1.get("upper_rejection"):
                sdn += 1

        # 11. Bollinger Band 1H — posisi di upper/lower band
        if tf1h:
            pos_boll1 = tf1h.get("pos_boll", "")
            if pos_boll1 == "lower":
                sup += 1
            elif pos_boll1 == "upper":
                sdn += 1

        # 12. Volume 1H — konfirmasi arah pergerakan
        if tf1h and btc_price is not None and price_to_beat is not None:
            if tf1h.get("vol_trend") == "naik":
                if btc_price > price_to_beat:
                    sup += 1   # naik + volume naik = konfirmasi UP
                else:
                    sdn += 1   # turun + volume naik = konfirmasi DOWN

    # 13. Derivatives: Funding Rate
    if is_night_mode and fr_rate is not None:
        # Night mode: threshold lebih sensitif (FR baru reset jam 00:00 UTC)
        if fr_rate > 0.03:
            sdn += 2   # Terlalu banyak long terbuka → DOWN +2
        elif fr_rate >= 0.01:
            sup += 1   # Normal bullish bias → UP +1
        elif fr_rate < -0.05:
            sup += 2   # Squeeze sangat besar → UP +2
        elif fr_rate < -0.01:
            sup += 1   # Short dominan → potensi squeeze UP +1
        # -0.01 sampai 0.01: neutral, tidak ada poin
    else:
        # Normal mode: pakai skor yang sudah dihitung fetch_funding_rate()
        sup += fr_skor_up
        sdn += fr_skor_down

    # Long/Short Ratio — sama di semua mode
    sup += ls_skor_up
    sdn += ls_skor_down

    # 14. BB Squeeze 4H → +1 ke arah candle 4H terakhir (bukan arah dominan — hindari circular logic)
    if tf4h and tf4h.get("bb_width_ratio") is not None:
        if tf4h["bb_width_ratio"] < 0.50:   # squeeze terdeteksi
            lc = tf4h.get("bb_last_candle")
            if lc and not lc.get("is_doji") and lc.get("avg_body") is not None:
                if lc.get("is_bullish"):
                    sup += 1   # candle 4H bullish saat squeeze → arah pre-breakout ke atas
                else:
                    sdn += 1   # candle 4H bearish saat squeeze → arah pre-breakout ke bawah
            # doji atau avg_body None → 0 poin (arah tidak terkonfirmasi)

    # 15. Stochastic RSI 4H
    if tf4h and tf4h.get("stoch_rsi"):
        sr4  = tf4h["stoch_rsi"]
        k4   = sr4["k"]
        d4   = sr4["d"]
        kp4  = sr4.get("k_prev")
        dp4  = sr4.get("d_prev")
        # Oversold + cross ke atas %D → reversal UP
        if k4 < 20 and kp4 is not None and dp4 is not None and kp4 <= dp4 and k4 > d4:
            sup += 1
        # Overbought + cross ke bawah %D → reversal DOWN
        elif k4 > 80 and kp4 is not None and dp4 is not None and kp4 >= dp4 and k4 < d4:
            sdn += 1
        # %K vs %D — bullish atau bearish bias
        if k4 > d4:
            sup += 1
        elif k4 < d4:
            sdn += 1

    # 16. Stochastic RSI 1H — dilewati di night mode
    if not is_night_mode and tf1h and tf1h.get("stoch_rsi"):
        sr1  = tf1h["stoch_rsi"]
        k1   = sr1["k"]
        d1   = sr1["d"]
        kp1  = sr1.get("k_prev")
        dp1  = sr1.get("d_prev")
        # Oversold + cross ke atas %D
        if k1 < 20 and kp1 is not None and dp1 is not None and kp1 <= dp1 and k1 > d1:
            sup += 1
        # Overbought + cross ke bawah %D
        elif k1 > 80 and kp1 is not None and dp1 is not None and kp1 >= dp1 and k1 < d1:
            sdn += 1

    # 17. OBV 4H — konfirmasi volume vs divergence
    if tf4h and tf4h.get("obv_data"):
        obv = tf4h["obv_data"]
        sup += obv["skor_up"]
        sdn += obv["skor_down"]

    # 18. Support & Resistance 4H
    if tf4h and tf4h.get("sr_data"):
        sr_d = tf4h["sr_data"]
        sup += sr_d["skor_up"]
        sdn += sr_d["skor_down"]

    # 19. Indikator 15m (leading — momentum jangka pendek)
    if tf15m:
        # EMA 15m
        pos15 = tf15m.get("pos_ema", "")
        if "di atas" in pos15:
            sup += 1
        elif "di bawah" in pos15:
            sdn += 1

        # RSI 15m
        rsi15 = tf15m.get("rsi")
        if rsi15 is not None:
            if rsi15 < 30:
                sup += 1
            elif rsi15 > 70:
                sdn += 1
            elif 45 <= rsi15 <= 70:
                sup += 1
            elif 30 <= rsi15 < 45:
                sdn += 1

        # Stoch RSI 15m — cari cross oversold/overbought
        stoch15 = tf15m.get("stoch_rsi")
        if stoch15:
            k15  = stoch15["k"]
            d15  = stoch15["d"]
            kp15 = stoch15.get("k_prev")
            dp15 = stoch15.get("d_prev")
            if k15 < 20 and kp15 is not None and dp15 is not None and kp15 <= dp15 and k15 > d15:
                sup += 1   # Oversold + cross UP → reversal bullish
            elif k15 > 80 and kp15 is not None and dp15 is not None and kp15 >= dp15 and k15 < d15:
                sdn += 1   # Overbought + cross DOWN → reversal bearish

        # OBV 15m — konfirmasi atau divergence
        obv15 = tf15m.get("obv_data")
        if obv15:
            sup += obv15["skor_up"]
            sdn += obv15["skor_down"]

        # BB Rejection 15m
        br15 = tf15m.get("bb_rejection")
        if br15:
            if br15.get("lower_rejection"):
                sup += 1
            elif br15.get("upper_rejection"):
                sdn += 1

        # Price Action 15m — swing high/low
        pa15 = tf15m.get("price_action")
        if pa15:
            if pa15.get("higher_high"):
                sup += 1
            if pa15.get("higher_low"):
                sup += 1
            if pa15.get("lower_high"):
                sdn += 1
            if pa15.get("lower_low"):
                sdn += 1

    # 20. Multi-Timeframe Confluence
    if mtf_confluence:
        sup += mtf_confluence["skor_up"]
        sdn += mtf_confluence["skor_down"]

    # 21. Open Interest (leading indicator dari derivatives)
    sup += oi_skor_up
    sdn += oi_skor_down

    # Tentukan confidence dan rekomendasi berdasarkan selisih poin
    selisih = sup - sdn
    abs_sel = abs(selisih)

    if abs_sel >= 5:
        confidence  = "HIGH"
        rekomendasi = "UP" if selisih > 0 else "DOWN"
    elif abs_sel >= 3:
        confidence  = "MEDIUM"
        rekomendasi = "UP" if selisih > 0 else "DOWN"
    elif abs_sel >= 1:
        confidence  = "LOW"
        rekomendasi = "SKIP"
    else:
        confidence  = "DRAW"
        rekomendasi = "SKIP"

    return sup, sdn, confidence, rekomendasi


# ─── Value Window Check ───────────────────────────────────────────────────────
def check_value_window(odds_up, odds_down, btc_price, price_to_beat,
                       atr_1d, sisa_jam, skor_up, skor_down):
    """
    Filter otomatis sebelum entry — cek apakah kondisi layak untuk masuk posisi.
    Melakukan 4 pengecekan: odds zone, selisih PTB, value gap, dan sisa waktu.
    Return dict lengkap berisi status tiap check dan kesimpulan akhir per sisi.
    """

    # ── Helper: klasifikasi odds zone ────────────────────────────────────────
    def _odds_zone(odds):
        """Klasifikasi zone odds dan return (label, simbol)."""
        if odds is None:
            return "N/A", "—"
        pct = odds * 100   # konversi ke persen (35¢ = 35%)
        if pct > 75:
            return "TERLALU MAHAL", "❌"
        elif pct > 65:
            return "MAHAL, value tipis", "⚠️"
        elif pct >= 35:
            return "SWEET SPOT", "✅"
        elif pct >= 25:
            return "MURAH, pasar yakin sisi lain", "⚠️"
        else:
            return "PASAR SUDAH TAHU", "❌"

    # ── Helper: klasifikasi selisih PTB ──────────────────────────────────────
    def _ptb_zone(selisih):
        """Klasifikasi jarak harga dari Price to Beat."""
        if selisih is None:
            return "N/A", "—"
        if selisih < 200:
            return "TERLALU TIPIS — 50/50 berisiko", "⚠️"
        elif selisih <= 800:
            return "SWEET SPOT", "✅"
        elif selisih <= 1500:
            return "CUKUP JAUH — butuh value kuat", "⚠️"
        else:
            return "TERLALU JAUH", "❌"

    # ── Helper: klasifikasi value gap ────────────────────────────────────────
    def _value_zone(value_pct):
        """Klasifikasi besarnya value gap dalam persen."""
        if value_pct is None:
            return "N/A", "—"
        if value_pct >= 15:
            return f"{value_pct:.1f}%", "✅"
        elif value_pct >= 10:
            return f"{value_pct:.1f}%", "✅"
        elif value_pct >= 5:
            return f"{value_pct:.1f}%", "⚠️"
        else:
            return f"{value_pct:.1f}%", "❌"

    # ── Helper: klasifikasi sisa waktu ────────────────────────────────────────
    def _time_zone(jam):
        """Klasifikasi sisa waktu ke resolusi."""
        if jam >= 15:
            return f"{jam:.0f} jam", "✅"
        elif jam >= 10:
            return f"{jam:.0f} jam", "⚠️"
        else:
            return f"{jam:.1f} jam", "❌"

    # ── Hitung estimasi probabilitas dari skor ────────────────────────────────
    total_skor = skor_up + skor_down
    if total_skor > 0:
        est_up   = skor_up   / total_skor
        est_down = skor_down / total_skor
    else:
        est_up   = 0.5   # default 50/50 kalau tidak ada skor
        est_down = 0.5

    # ── Hitung value gap tiap sisi ────────────────────────────────────────────
    value_up   = round((est_up   - odds_up)   * 100, 1) if odds_up   is not None else None
    value_down = round((est_down - odds_down) * 100, 1) if odds_down is not None else None

    # ── Selisih PTB ───────────────────────────────────────────────────────────
    selisih_ptb = abs(btc_price - price_to_beat) if (btc_price and price_to_beat) else None

    # ── Jalankan semua check ──────────────────────────────────────────────────
    odds_up_label,   odds_up_sym   = _odds_zone(odds_up)
    odds_down_label, odds_down_sym = _odds_zone(odds_down)
    ptb_label,       ptb_sym       = _ptb_zone(selisih_ptb)
    val_up_label,    val_up_sym    = _value_zone(value_up)
    val_down_label,  val_down_sym  = _value_zone(value_down)
    time_label,      time_sym      = _time_zone(sisa_jam)

    # ── Logic kesimpulan per sisi ─────────────────────────────────────────────
    def _kesimpulan(odds_sym, val_sym, val_pct, ptb_sym_local, time_sym_local,
                    sisa_jam_local, selisih_ptb_local, atr_1d_local,
                    odds_pct_local=None):
        """
        Tentukan apakah sisi ini layak entry, pertimbangkan, atau skip.
        Return (label, simbol, alasan)
        """
        # Kondisi SKIP langsung (hard block)
        ada_merah = "❌" in [odds_sym, time_sym_local]
        ada_merah_ptb = ptb_sym_local == "❌"

        # Kalau selisih sangat jauh tapi odds sisi berlawanan < 30¢ → masih OK
        if ada_merah_ptb and selisih_ptb_local is not None:
            # Pengecualian: kalau odds sisi ini < 30¢ (sudah sangat murah)
            # → tetap dihitung sebagai merah karena terlalu jauh dari PTB
            pass   # tetap merah, tidak ada pengecualian untuk sisi ini

        if ada_merah or ada_merah_ptb:
            # Bangun alasan spesifik berdasarkan kondisi yang gagal
            alasan_parts = []
            if odds_sym == "❌" and odds_pct_local is not None:
                odds_c = round(odds_pct_local * 100)
                if odds_pct_local > 0.75:
                    # Odds terlalu mahal
                    alasan_parts.append(
                        f"Odds {odds_c}¢ terlalu mahal — pasar sudah {odds_c}% yakin arah ini. "
                        f"Hampir tidak ada value tersisa. Tunggu odds turun ke 35–65¢"
                    )
                elif odds_pct_local < 0.25:
                    # Odds terlalu murah (pasar sangat yakin sisi berlawanan)
                    lawan_c = 100 - odds_c
                    alasan_parts.append(
                        f"Odds {odds_c}¢ terlalu ekstrem — pasar sudah {lawan_c}% yakin sisi "
                        f"berlawanan. Melawan pasar yang sangat yakin = risiko sangat tinggi. "
                        f"Tunggu odds kembali ke 25–65¢"
                    )
                else:
                    alasan_parts.append("Odds tidak memenuhi syarat entry")
            if ada_merah_ptb and selisih_ptb_local is not None:
                alasan_parts.append(
                    f"BTC sudah ${selisih_ptb_local:,.0f} jauh dari PTB — "
                    f"entry terlambat, risiko reversal besar"
                )
            if time_sym_local == "❌":
                alasan_parts.append(
                    f"Sisa waktu {sisa_jam_local:.1f} jam terlalu sempit — "
                    f"risiko pergerakan mendadak sebelum resolusi"
                )
            alasan = "; ".join(alasan_parts) if alasan_parts else "Ada kondisi yang tidak memenuhi syarat entry"
            return "SKIP", "❌", alasan

        if val_pct is not None and val_pct < 5:
            return "SKIP", "❌", "Value terlalu tipis (< 5%) — skor tinggi bukan jaminan layak entry"

        if sisa_jam_local < 10 and (val_pct is None or val_pct < 20):
            return "SKIP", "❌", "Waktu terlalu sempit dan value tidak cukup besar"

        # Hitung jumlah warning
        jumlah_warning = sum(1 for s in [odds_sym, val_sym, ptb_sym_local, time_sym_local]
                             if s == "⚠️")

        if jumlah_warning >= 3:
            return "PERTIMBANGKAN", "⚠️", "Banyak kondisi kurang ideal — entry kecil saja"

        # Kondisi LAYAK
        layak_value  = val_pct is not None and val_pct >= 10
        layak_odds   = odds_sym == "✅"
        layak_ptb    = ptb_sym_local == "✅"
        layak_waktu  = time_sym_local == "✅"

        if layak_value and layak_odds and layak_waktu:
            if layak_ptb:
                return "LAYAK ENTRY", "✅", "Semua kondisi terpenuhi — odds, value, waktu, dan jarak PTB ideal"
            else:
                return "LAYAK ENTRY", "✅", "Odds dan value bagus — jarak PTB agak jauh tapi masih layak"

        if val_pct is not None and val_pct >= 15 and not ada_merah:
            return "LAYAK ENTRY", "✅", "Value besar mengkompensasi kondisi lain yang kurang ideal"

        if jumlah_warning <= 1 and layak_value:
            return "LAYAK ENTRY", "✅", "Kondisi mayoritas terpenuhi"

        return "PERTIMBANGKAN", "⚠️", "Ada beberapa kondisi kurang ideal — evaluasi lebih lanjut"

    label_up, sym_up, alasan_up = _kesimpulan(
        odds_up_sym, val_up_sym, value_up, ptb_sym, time_sym,
        sisa_jam, selisih_ptb, atr_1d, odds_up,
    )
    label_down, sym_down, alasan_down = _kesimpulan(
        odds_down_sym, val_down_sym, value_down, ptb_sym, time_sym,
        sisa_jam, selisih_ptb, atr_1d, odds_down,
    )

    return {
        # Data mentah
        "selisih_ptb":    selisih_ptb,
        "est_up":         round(est_up * 100, 1),
        "est_down":       round(est_down * 100, 1),
        "value_up":       value_up,
        "value_down":     value_down,
        # Odds zone
        "odds_up_label":  odds_up_label,   "odds_up_sym":  odds_up_sym,
        "odds_down_label":odds_down_label, "odds_down_sym":odds_down_sym,
        # PTB zone
        "ptb_label":      ptb_label,       "ptb_sym":      ptb_sym,
        # Value zone
        "val_up_label":   val_up_label,    "val_up_sym":   val_up_sym,
        "val_down_label": val_down_label,  "val_down_sym": val_down_sym,
        # Waktu zone
        "time_label":     time_label,      "time_sym":     time_sym,
        # Kesimpulan
        "label_up":       label_up,        "sym_up":       sym_up,
        "label_down":     label_down,      "sym_down":     sym_down,
        "alasan_up":      alasan_up,
        "alasan_down":    alasan_down,
    }


# ─── Betting Size Calculator ──────────────────────────────────────────────────
def calc_betting_size(bankroll, odds_up, odds_down, custom_amount=None):
    """
    Hitung kalkulasi bet untuk sisi UP dan DOWN.
    Kalau custom_amount ada → pakai itu, kalau tidak → pakai 10% bankroll.
    Return dict {'up': {...}, 'down': {...}}
    """
    # Gunakan amount custom atau default 10% bankroll
    amount = custom_amount if custom_amount is not None else round(bankroll * 0.10, 2)

    hasil = {}
    for sisi, odds in [("up", odds_up), ("down", odds_down)]:
        if odds is None or odds <= 0:
            hasil[sisi] = None
            continue
        shares      = round(amount / odds)
        cost_aktual = round(shares * odds, 2)
        pot_profit  = round(shares - cost_aktual, 2)
        roi         = round(pot_profit / cost_aktual * 100, 1) if cost_aktual > 0 else 0.0
        hasil[sisi] = {
            "amount":      amount,
            "odds":        odds,
            "shares":      shares,
            "cost_aktual": cost_aktual,
            "pot_profit":  pot_profit,
            "roi":         roi,
        }
    return hasil


# ─── Save Log Analisa ─────────────────────────────────────────────────────────
def save_log(analisa_id, now_wib, btc_price, price_to_beat, selisih_signed,
             arah_sementara, odds_up, odds_down, skor_up, skor_down,
             confidence, rekomendasi, fr_rate, ls_data, tf4h, tf1h, atr_1d,
             mp_data=None, fg_data=None, ef_data=None, conflict_ratio=None):
    """
    Simpan hasil analisa ke ~/btc-analyzer/logs/<ID>.json.
    Batasi max 30 file — hapus yang paling lama kalau sudah penuh.
    Return True kalau berhasil, False kalau gagal.
    """
    logs_dir = os.path.expanduser("~/btc-analyzer/logs")
    os.makedirs(logs_dir, exist_ok=True)

    log_data = {
        "id":            analisa_id,
        "timestamp":     now_wib.strftime("%Y-%m-%d %H:%M WIB"),
        "btc_price":     btc_price,
        "price_to_beat": price_to_beat,
        "selisih":       round(selisih_signed, 2) if selisih_signed is not None else None,
        "arah":          arah_sementara,
        "odds_up":       odds_up,
        "odds_down":     odds_down,
        "skor_up":       skor_up,
        "skor_down":     skor_down,
        "confidence":    confidence,
        "rekomendasi":   rekomendasi,
        "funding_rate":  fr_rate,
        "long_pct_4h":   ls_data["long_4h"]   if ls_data else None,
        "short_pct_4h":  ls_data["short_4h"]  if ls_data else None,
        "taker_buy":     ls_data["taker_buy"] if ls_data else None,
        "rsi_4h":        tf4h["rsi"]           if tf4h  else None,
        "rsi_1h":        tf1h["rsi"]           if tf1h  else None,
        "atr_1d":        atr_1d,
        "bb_width_4h":   tf4h["bb_width_current"] if tf4h else None,
        "stoch_k_4h":    tf4h["stoch_rsi"]["k"]   if tf4h and tf4h.get("stoch_rsi") else None,
        "stoch_k_1h":    tf1h["stoch_rsi"]["k"]   if tf1h and tf1h.get("stoch_rsi") else None,
        "obv_trend_4h":  tf4h["obv_data"]["tren"] if tf4h and tf4h.get("obv_data")  else None,
        "max_pain":         mp_data["max_pain"]      if mp_data  else None,
        "fear_greed":       fg_data["nilai"]         if fg_data  else None,
        "fear_greed_label": fg_data["label"]         if fg_data  else None,
        "oi_change_24h":    ef_data["oi_change_24h"] if ef_data  else None,
        "conflict_ratio":   conflict_ratio,
    }

    log_path = os.path.join(logs_dir, f"{analisa_id}.json")
    try:
        with open(log_path, "w") as f:
            json.dump(log_data, f, indent=2)
    except OSError as e:
        print(f"[WARN] Gagal simpan log: {e}")
        return False

    # Batasi max 30 file — hapus yang paling lama (urutan nama = urutan waktu)
    try:
        semua = sorted(f for f in os.listdir(logs_dir) if f.endswith(".json"))
        while len(semua) > 30:
            os.remove(os.path.join(logs_dir, semua.pop(0)))
    except OSError:
        pass

    return True


def save_log_txt(analisa_id, teks):
    """
    Simpan output CLI ke ~/btc-analyzer/logs/<ID>.txt.
    Batasi max 30 file — hapus yang paling lama kalau sudah penuh.
    Return True kalau berhasil, False kalau gagal.
    """
    logs_dir = os.path.expanduser("~/btc-analyzer/logs")
    os.makedirs(logs_dir, exist_ok=True)

    txt_path = os.path.join(logs_dir, f"{analisa_id}.txt")
    try:
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(teks)
    except OSError as e:
        print(f"[WARN] Gagal simpan log txt: {e}")
        return False

    # Batasi max 30 file .txt — hapus yang paling lama
    try:
        semua = sorted(f for f in os.listdir(logs_dir) if f.endswith(".txt"))
        while len(semua) > 30:
            os.remove(os.path.join(logs_dir, semua.pop(0)))
    except OSError:
        pass

    return True


# ─── Main ─────────────────────────────────────────────────────────────────────────
def main():
    now_wib = datetime.datetime.now(TIMEZONE_WIB)

    # Tangkap semua output ke buffer StringIO sekaligus tetap tampilkan ke terminal
    _real_stdout = sys.stdout
    _buf         = io.StringIO()
    sys.stdout   = _TeeWriter(_real_stdout, _buf)

    # ── Parse argumen baris perintah ──────────────────────────────────────────────
    custom_bet    = None    # --bet XX → bet size kustom dalam USD
    compare_id    = None    # --compare BTC-YYYYMMDD-HHMM → mode bandingkan analisa
    is_night_mode = False   # --mode night → aktifkan night mode
    args = sys.argv[1:]
    idx  = 0
    while idx < len(args):
        if args[idx] == "--bet" and idx + 1 < len(args):
            try:
                custom_bet = float(args[idx + 1])
            except ValueError:
                pass
            idx += 2
        elif args[idx] == "--compare" and idx + 1 < len(args):
            compare_id = args[idx + 1]
            idx += 2
        elif args[idx] == "--mode" and idx + 1 < len(args):
            if args[idx + 1].lower() == "night":
                is_night_mode = True
            idx += 2
        else:
            idx += 1

    # Muat log lama kalau mode --compare aktif
    old_log = None
    if compare_id:
        log_path_cmp = os.path.expanduser(f"~/btc-analyzer/logs/{compare_id}.json")
        try:
            with open(log_path_cmp, "r") as f:
                old_log = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"[WARN] Log {compare_id} tidak ditemukan: {e}")

    # Generate ID unik untuk analisa ini: BTC-YYYYMMDD-HHMM (WIB)
    analisa_id = now_wib.strftime("BTC-%Y%m%d-%H%M")

    # ── 0. Bypass ISP DNS hijack untuk semua domain Binance ──────────────────────
    patch_binance_dns()

    # ── 0b. Derivatives data dari Binance Futures (tidak butuh API key) ──────────
    print("[INFO] Fetching derivatives data (Funding Rate & L/S Ratio)...")
    fr_rate, fr_interp, fr_skor_up, fr_skor_down = fetch_funding_rate()
    ls_data      = fetch_long_short_ratio()
    ls_skor_up   = ls_data["skor_up"]   if ls_data else 0
    ls_skor_down = ls_data["skor_down"] if ls_data else 0

    # ── 0c. Open Interest — leading indicator ─────────────────────────────────────
    print("[INFO] Fetching Open Interest data...")
    oi_data = fetch_open_interest_trend()

    # ── 0d. Options Max Pain dan Fear & Greed ─────────────────────────────────────
    print("[INFO] Fetching Options Max Pain (Deribit)...")
    mp_data = fetch_options_max_pain()
    print("[INFO] Fetching Fear & Greed Index...")
    fg_data = fetch_fear_greed()

    # ── 1. Slug dan target waktu resolusi ────────────────────────────────────────
    slug, target_et = get_target_expiry()
    resolusi_wib    = target_et.astimezone(TIMEZONE_WIB)

    # Hitung sisa waktu ke resolusi
    delta     = resolusi_wib - now_wib
    total_sec = max(0, int(delta.total_seconds()))
    jam       = total_sec // 3600
    menit     = (total_sec % 3600) // 60
    sisa_str  = f"{jam} jam {menit} menit"

    # Format tanggal header dalam Bahasa Indonesia
    bulan_id = {
        "January": "Januari", "February": "Februari", "March": "Maret",
        "April": "April",     "May": "Mei",            "June": "Juni",
        "July": "Juli",       "August": "Agustus",     "September": "September",
        "October": "Oktober", "November": "November",  "December": "Desember",
    }
    tanggal_str = now_wib.strftime("%-d %B %Y")
    for en, id_ in bulan_id.items():
        tanggal_str = tanggal_str.replace(en, id_)

    # ── 2. Data teknikal dari Binance via ccxt ───────────────────────────────────
    # Fetch 4H, 1H, 15m, dan 1D
    print("[INFO] Fetching data teknikal 4H...")
    tf4h = analyze_timeframe("4h")

    print("[INFO] Fetching data teknikal 1H...")
    tf1h = analyze_timeframe("1h")

    print("[INFO] Fetching data teknikal 15m...")
    tf15m = analyze_timeframe("15m")
    # Validasi: 15m butuh minimal 20 candle untuk indikator dasar
    if tf15m and tf15m.get("rsi") is None:
        print("[WARN] Data 15m tidak cukup — beberapa indikator mungkin N/A")

    # Fetch 1D (30 candle) khusus untuk perhitungan ATR
    print("[INFO] Fetching data 1D untuk ATR...")
    ohlcv_1d = fetch_ohlcv("1d", limit=30)
    atr_1d   = calc_atr(ohlcv_1d, period=14) if ohlcv_1d else None

    # Harga BTC sekarang = close candle 1H terakhir
    btc_price = tf1h["price"] if tf1h else (tf15m["price"] if tf15m else None)

    # Bandingkan close candle 4H terbaru vs close candle 4H sebelumnya
    # Gunakan data 4H vs 4H — bukan 1H price vs 4H, untuk hindari inkonsistensi timeframe
    btc_price_4h_now = None   # close candle 4H terbaru
    btc_price_4h_ago = None   # close candle 4H sebelumnya (4 jam lalu)
    try:
        # limit=8 untuk dapat 7 candle lookback (index -7 = ~24 jam lalu) yang dibutuhkan fetch_oi_change_24h
        ohlcv_4h_raw = fetch_ohlcv("4h", limit=8)
        if ohlcv_4h_raw and len(ohlcv_4h_raw) >= 2:
            btc_price_4h_now = float(ohlcv_4h_raw[-1][4])   # close candle 4H terbaru
            btc_price_4h_ago = float(ohlcv_4h_raw[-2][4])   # close candle 4H sebelumnya
    except Exception:
        pass

    # Interpretasi OI berdasarkan arah harga 4 jam terakhir (perbandingan 4H vs 4H)
    oi_interp    = "N/A"
    oi_skor_up   = 0
    oi_skor_down = 0
    if oi_data is not None:
        price_naik = (btc_price_4h_now > btc_price_4h_ago) if (btc_price_4h_now and btc_price_4h_ago) else None
        oi_interp, oi_skor_up, oi_skor_down = interpret_oi(oi_data, price_naik, fr_rate=fr_rate)

    # OI Change 24H: estimasi exchange flow dari perubahan OI + arah harga 4H (24 jam lookback)
    ef_data = fetch_oi_change_24h(ohlcv_4h_raw)

    # ── 3. Polymarket ────────────────────────────────────────────────────────────
    print(f"[INFO] Fetching Polymarket: {slug}")
    poly_data     = get_polymarket_data(slug)
    price_to_beat = None
    odds_up       = None
    odds_down     = None

    if poly_data:
        price_to_beat = resolve_price_to_beat(poly_data, target_et)
        print("[INFO] Fetching odds...")
        odds_up   = get_odds(poly_data.get("token_up"))
        odds_down = get_odds(poly_data.get("token_down"))
    else:
        print("[WARN] Data Polymarket tidak tersedia")

    # ── 4. Arah sementara ────────────────────────────────────────────────────────
    arah_str       = "N/A"
    arah_sementara = None   # "UP" atau "DOWN"
    selisih_abs    = None   # abs(btc - ptb)

    if btc_price is not None and price_to_beat is not None:
        selisih     = btc_price - price_to_beat
        selisih_abs = abs(selisih)
        if selisih > 0:
            arah_sementara = "UP"
            arah_str = f"▲ UP sementara (selisih ${selisih_abs:,.2f} dari Price to Beat)"
        else:
            arah_sementara = "DOWN"
            arah_str = f"▼ DOWN sementara (selisih ${selisih_abs:,.2f} dari Price to Beat)"

    # ── 4b. Estimasi reversal probability berbasis ATR ─────────────────────────
    sisa_jam = total_sec / 3600
    reversal_info = None
    if selisih_abs is not None and atr_1d is not None and arah_sementara is not None:
        reversal_info = interpret_reversal_probability(
            selisih_abs, atr_1d, sisa_jam, arah_sementara
        )

    # ── 4c. Multi-Timeframe Confluence ───────────────────────────────────────────
    # Night mode: gunakan 15m + 4H saja (1H belum valid)
    tf1h_confluence = None if is_night_mode else tf1h
    mtf_confluence  = calc_mtf_confluence(tf15m, tf1h_confluence, tf4h)

    # ── 5. Output Header ─────────────────────────────────────────────────────────
    SEP = "═" * 59

    print()
    print(SEP)
    if is_night_mode:
        print(f"🌙 ANALISA NIGHT MODE - [{tanggal_str}]")
        print(f"   ID Analisa  : {analisa_id}")
        print(f"   Sisa waktu  : ~{jam} jam (entry optimal)")
        print(f"   Mode        : NIGHT (4H + 15m + Derivatives)")
        print(f"   Catatan     : 1H dilewati — belum valid di awal market")
    else:
        print(f"🕚 ANALISA POLYMARKET BTC - [{tanggal_str}]")
        print(f"   ID Analisa  : {analisa_id}")
        print(f"   Sisa waktu  : {sisa_str}")
    print(SEP)

    print()
    print("📍 POLYMARKET")
    print(f"Price to Beat   : {fmt_price(price_to_beat)}")
    print(f"Harga BTC skrg  : {fmt_price(btc_price)}")
    print(f"Arah sementara  : {arah_str}")
    print(f"Odds saat ini   : Up {fmt_odds(odds_up)} / Down {fmt_odds(odds_down)}")

    # ── Night mode: warning kalau odds sudah condong terlalu awal ─────────────
    if is_night_mode and odds_up is not None and odds_down is not None:
        if odds_up > 0.70 or odds_down < 0.30:
            print(f"⚠️  Odds sudah condong terlalu awal (Up {fmt_odds(odds_up)}) —")
            print(f"   pertimbangkan skip atau tunggu reversal")
        elif odds_down > 0.70 or odds_up < 0.30:
            print(f"⚠️  Odds sudah condong terlalu awal (Down {fmt_odds(odds_down)}) —")
            print(f"   pertimbangkan skip atau tunggu reversal")

    print()
    print("📊 CHART 4H")
    if tf4h:
        print(f"EMA 20 (4H)     : {fmt_price(tf4h['ema20'])}")
        print(f"EMA 50 (4H)     : {fmt_price(tf4h['ema50'])}")
        print(f"Posisi harga    : {tf4h['pos_ema']}")
        print(f"RSI (4H)        : {fmt_na(tf4h['rsi'])}")
        print(f"Posisi di BOLL  : {tf4h['pos_boll']}")
        print(f"Volume (4H)     : {tf4h['vol_trend']}")
        print(f"EMA Cross (4H)  : {tf4h['ema_cross']}")
        if tf4h.get("macd"):
            m = tf4h["macd"]
            print(f"MACD Line (4H)  : {m['macd']}")
            print(f"Signal Line(4H) : {m['signal']}")
            hist_sign = "positif" if m["histogram"] >= 0 else "negatif"
            print(f"Histogram (4H)  : {m['histogram']} ({hist_sign})")
            print(f"MACD Status     : {m['status']}")
        else:
            print("MACD (4H)       : N/A")
        br4h = tf4h.get("bb_rejection")
        print(f"BB Rejection(4H): {br4h['display'] if br4h else 'N/A'}")
        stoch4 = tf4h.get("stoch_rsi")
        if stoch4:
            interp4, _, _ = interpret_stoch_rsi(stoch4)
            print(f"Stoch RSI(4H)   : %K={stoch4['k']} | %D={stoch4['d']} → {interp4}")
        else:
            print("Stoch RSI(4H)   : N/A (data tidak cukup)")
        obv4 = tf4h.get("obv_data")
        if obv4:
            print(f"OBV (4H)        : {obv4['tren']} | {obv4['interpretasi']}")
        else:
            print("OBV (4H)        : N/A")
    else:
        print("Data 4H tidak tersedia (N/A)")

    # ── Section Support & Resistance ──────────────────────────────────────────────
    print()
    print("📏 SUPPORT & RESISTANCE (4H)")
    if tf4h and tf4h.get("sr_data"):
        sr = tf4h["sr_data"]
        if sr["resistances"]:
            for i, r in enumerate(sr["resistances"], 1):
                print(f"Resistance {i}     : ${r['price']:,.0f} ({r['touches']} sentuhan)")
        else:
            print("Resistance      : Tidak ada level kuat terdeteksi")
        if sr["supports"]:
            for i, s in enumerate(sr["supports"], 1):
                print(f"Support {i}        : ${s['price']:,.0f} ({s['touches']} sentuhan)")
        else:
            print("Support         : Tidak ada level kuat terdeteksi")
        print(f"Posisi harga    : {sr['posisi_str']}")
        print(f"Sinyal          : {sr['sinyal_str']}")
    else:
        print("Data S/R tidak tersedia (butuh minimal 50 candle 4H)")

    # ── Section 15M (baru di Sprint 3) ───────────────────────────────────────────
    print()
    print("📊 CHART 15m")
    if tf15m:
        print(f"EMA 20 (15m)    : {fmt_price(tf15m['ema20'])}")
        print(f"EMA 50 (15m)    : {fmt_price(tf15m['ema50'])}")
        print(f"Posisi harga    : {tf15m['pos_ema']}")
        print(f"RSI (15m)       : {fmt_na(tf15m['rsi'])}")
        stoch15 = tf15m.get("stoch_rsi")
        if stoch15:
            interp15, _, _ = interpret_stoch_rsi(stoch15)
            print(f"Stoch RSI(15m)  : %K={stoch15['k']} | %D={stoch15['d']} → {interp15}")
        else:
            print("Stoch RSI(15m)  : N/A (data tidak cukup)")
        obv15 = tf15m.get("obv_data")
        if obv15:
            print(f"OBV (15m)       : {obv15['tren']} | {obv15['interpretasi']}")
        else:
            print("OBV (15m)       : N/A")
        pa15 = tf15m.get("price_action")
        print(f"Price Action(15m): {pa15['display'] if pa15 else 'N/A'}")
        br15 = tf15m.get("bb_rejection")
        print(f"BB Rejection(15m): {br15['display'] if br15 else 'N/A'}")
        print(f"Volume (15m)    : {tf15m['vol_trend']}")
    else:
        print("Data 15m tidak tersedia (N/A)")

    # ── Section MTF Confluence (baru di Sprint 3) ─────────────────────────────────
    print()
    print("🔀 MULTI-TIMEFRAME CONFLUENCE")
    if mtf_confluence:
        print(f"15m bias        : {mtf_confluence['bias_15m']}")
        if is_night_mode:
            print(f"1H bias         : N/A (dilewati — night mode)")
        else:
            print(f"1H bias         : {mtf_confluence['bias_1h']}")
        print(f"4H bias         : {mtf_confluence['bias_4h']}")
        conf_label = mtf_confluence["label"]
        conf_poin  = ""
        if mtf_confluence["skor_up"] > 0:
            conf_poin = f" → UP +{mtf_confluence['skor_up']}"
        elif mtf_confluence["skor_down"] > 0:
            conf_poin = f" → DOWN +{mtf_confluence['skor_down']}"
        else:
            conf_poin = " → 0 poin"
        print(f"Confluence      : {conf_label}{conf_poin}")
    else:
        print("Data confluence tidak tersedia")

    # ── Section 1H — dilewati di night mode ──────────────────────────────────────
    if not is_night_mode:
        print()
        print("📊 CHART 1H")
        if tf1h:
            print(f"EMA 20 (1H)     : {fmt_price(tf1h['ema20'])}")
            print(f"EMA 50 (1H)     : {fmt_price(tf1h['ema50'])}")
            print(f"Posisi harga    : {tf1h['pos_ema']}")
            print(f"RSI (1H)        : {fmt_na(tf1h['rsi'])}")
            print(f"Volume (1H)     : {tf1h['vol_trend']}")
            vwap_str = fmt_price(tf1h.get("vwap"))
            print(f"VWAP (1H)       : {vwap_str}")
            print(f"Posisi vs VWAP  : {tf1h.get('vwap_pos') or 'N/A'}")
            pa = tf1h.get("price_action")
            print(f"Price Action(1H): {pa['display'] if pa else 'N/A'}")
            br = tf1h.get("bb_rejection")
            print(f"BB Rejection(1H): {br['display'] if br else 'N/A'}")
            stoch1 = tf1h.get("stoch_rsi")
            if stoch1:
                interp1, _, _ = interpret_stoch_rsi(stoch1)
                print(f"Stoch RSI(1H)   : %K={stoch1['k']} | %D={stoch1['d']} → {interp1}")
            else:
                print("Stoch RSI(1H)   : N/A (data tidak cukup)")
        else:
            print("Data 1H tidak tersedia (N/A)")

    # ── Section VOLATILITAS & PROBABILITAS ────────────────────────────────────────
    print()
    print("📐 VOLATILITAS & PROBABILITAS")

    if atr_1d is not None and price_to_beat is not None:
        range_low  = price_to_beat - atr_1d
        range_high = price_to_beat + atr_1d
        print(f"ATR (1D)         : {fmt_price(atr_1d)} (rata-rata gerak BTC per hari)")
        print(f"Range ekspektasi : {fmt_price(range_low)} — {fmt_price(range_high)}")
    elif atr_1d is not None:
        print(f"ATR (1D)         : {fmt_price(atr_1d)} (rata-rata gerak BTC per hari)")
        print(f"Range ekspektasi : N/A (Price to Beat tidak tersedia)")
    else:
        print("ATR (1D)         : N/A")
        print("Range ekspektasi : N/A")

    if tf4h and tf4h.get("bb_width_current") is not None:
        bbw_curr   = tf4h["bb_width_current"]
        bbw_avg    = tf4h["bb_width_avg"]
        bbw_ratio  = tf4h["bb_width_ratio"]
        bbw_status = interpret_bb_width(bbw_ratio, tf4h.get("bb_last_candle"))
        print(f"BB Width (4H)    : {bbw_curr:.2f}%")
        if bbw_avg is not None:
            print(f"BB Width avg(4H) : {bbw_avg:.2f}% (rata-rata 20 candle sebelumnya)")
        print(f"Status volatilitas: {bbw_status}")
    else:
        print("BB Width (4H)    : N/A")
        print("Status volatilitas: N/A")

    print()
    print("📊 ESTIMASI PELUANG")

    if reversal_info is not None:
        pct_str = f"{reversal_info['proporsi_pct']}% dari ATR harian"
        print(f"Selisih vs PTB   : {fmt_price(selisih_abs)} ({pct_str})")
        print(f"Peluang berbalik : {reversal_info['peluang']}")
        print(f"Faktor waktu     : {reversal_info['faktor_waktu']}")
        print(f"Kesimpulan       : {reversal_info['kesimpulan']}")
    elif selisih_abs is None:
        print("Selisih vs PTB   : N/A (harga atau PTB tidak tersedia)")
    elif atr_1d is None:
        print("Selisih vs PTB   : N/A (ATR 1D gagal di-fetch)")
    else:
        print("Estimasi peluang : N/A")

    # ── Section DERIVATIVES DATA ──────────────────────────────────────────────────
    print()
    print("📡 DERIVATIVES DATA")

    # Funding Rate
    if fr_rate is not None:
        if fr_skor_up > 0:
            skor_hint = f"+{fr_skor_up} UP"
        elif fr_skor_down > 0:
            skor_hint = f"+{fr_skor_down} DOWN"
        else:
            skor_hint = "neutral (0 poin)"
        night_tag = " [night mode — threshold sensitif]" if is_night_mode else ""
        print(f"Funding Rate    : {fr_rate:+.4f}% → {fr_interp} [{skor_hint}]{night_tag}")
    else:
        print("Funding Rate    : N/A")

    # Long/Short Ratio
    if ls_data is not None:
        if ls_data["skor_up"] > 0:
            skor_hint = f"+{ls_data['skor_up']} UP"
        elif ls_data["skor_down"] > 0:
            skor_hint = f"+{ls_data['skor_down']} DOWN"
        else:
            skor_hint = "neutral (0 poin)"
        src_label = "Top Trader 4H " if ls_data["source"] == "top_position_4h" else "Global Akun 1H"
        print(f"{src_label}   : Long {ls_data['long_4h']:.1f}% | Short {ls_data['short_4h']:.1f}% [{skor_hint}]")
        if ls_data["ratio_12h"] is not None:
            print(f"Top Trader 12H  : Long {ls_data['long_12h']:.1f}% | Short {ls_data['short_12h']:.1f}% (konfirmasi)")
        if ls_data["taker_buy"] is not None:
            if ls_data["taker_buy"] > 52:
                taker_hint = "→ momentum BELI dominan"
            elif ls_data["taker_sell"] > 52:
                taker_hint = "→ momentum JUAL dominan"
            else:
                taker_hint = "→ seimbang"
            print(f"Taker Buy/Sell  : Buy {ls_data['taker_buy']:.1f}% | Sell {ls_data['taker_sell']:.1f}% {taker_hint}")
        print(f"Sentiment       : {ls_data['interpretasi']}")
    else:
        print("Long/Short Ratio: N/A")
        print("Sentiment       : N/A")

    # Open Interest (baru di Sprint 3)
    # sumOpenInterest dari Binance = nilai dalam BTC, perlu dikali harga untuk dapat USD
    if oi_data is not None:
        oi_tren    = "naik" if oi_data["oi_naik"] else "turun"
        ref_price  = btc_price or 0
        # Konversi BTC → USD, lalu ke miliar
        oi_now_usd = oi_data["oi_now"]    * ref_price / 1e9
        oi_4h_usd  = oi_data["oi_4h_ago"] * ref_price / 1e9
        print(f"Open Interest   : ${oi_now_usd:.2f}B (4j lalu: ${oi_4h_usd:.2f}B)")
        print(f"OI Trend (4j)   : {oi_tren} {abs(oi_data['tren_pct_4h']):.2f}%")
        print(f"OI Signal       : {oi_interp}")
    else:
        print("Open Interest   : N/A (endpoint gagal)")
        print("OI Signal       : N/A")

    # ── Section OPTIONS & SENTIMENT ───────────────────────────────────────────────
    print()
    print("🧠 OPTIONS & SENTIMENT")

    # Max Pain dari Deribit
    if mp_data:
        mp_val  = mp_data["max_pain"]
        mp_exp  = mp_data["expiry"]
        mp_diff = (btc_price - mp_val) if btc_price else None
        if mp_diff is not None:
            mp_diff_abs = abs(mp_diff)
            if mp_diff > 500:
                mp_grav = f"di atas +${mp_diff_abs:,.0f} → gravitasi DOWN"
                mp_poin = "DOWN +1"
            elif mp_diff < -500:
                mp_grav = f"di bawah -${mp_diff_abs:,.0f} → gravitasi UP"
                mp_poin = "UP +1"
            else:
                mp_grav = f"dekat (selisih ${mp_diff_abs:,.0f}) → 0 poin"
                mp_poin = "0 poin"
        else:
            mp_grav = "N/A"
            mp_poin = "N/A"
        print(f"Max Pain ({mp_exp})  : ${mp_val:,.0f} ({mp_data['n_strikes']} strikes)")
        print(f"Gravitasi Max Pain : Harga {mp_grav} [{mp_poin}]")
    else:
        print("Max Pain           : N/A (Deribit tidak tersedia)")

    # Fear & Greed Index
    if fg_data:
        pchg_str = ""
        if fg_data["perubahan"] is not None:
            pchg     = fg_data["perubahan"]
            pchg_str = f" | Kemarin: {fg_data['nilai_kemarin']} | Δ: {'+' if pchg >= 0 else ''}{pchg}"
            if abs(pchg) >= 10:
                pchg_str += " ⚠️ perubahan cepat"
        print(f"Fear & Greed       : {fg_data['nilai']} ({fg_data['label']}) → {fg_data['interpretasi']}{pchg_str}")
    else:
        print("Fear & Greed       : N/A (alternative.me tidak tersedia)")

    # Exchange Flow estimasi dari OI 24H
    if ef_data:
        sig_tag  = " ⚠️ signifikan" if ef_data["signifikan"] else ""
        chg_sign = "+" if ef_data["oi_change_24h"] >= 0 else ""
        print(f"Exchange Flow (est): {ef_data['flow_label']}")
        print(f"OI Change 24H      : {chg_sign}{ef_data['oi_change_24h']:.1f}%{sig_tag} → {ef_data['interpretasi']}")
    else:
        print("Exchange Flow      : N/A")

    # Liquidation Heatmap — input manual
    print()
    print("🔥 LIQUIDATION HEATMAP (dari screenshot manual)")
    print("Tidak ada data hari ini")

    print()
    print("📰 MOHON CHECK DATA EKONOMI HARI INI")

    # ── Night mode: tampilkan LEADING INDICATORS SUMMARY ─────────────────────────
    if is_night_mode:
        print()
        print("⚡ LEADING INDICATORS SUMMARY")
        print("─" * 45)

        # Hitung skor sementara sebelum scoring lengkap untuk summary
        _fr_night_up   = 0
        _fr_night_down = 0
        if fr_rate is not None:
            if fr_rate > 0.03:
                _fr_night_down = 2
            elif fr_rate >= 0.01:
                _fr_night_up = 1
            elif fr_rate < -0.05:
                _fr_night_up = 2
            elif fr_rate < -0.01:
                _fr_night_up = 1

        def _poin_str(up, dn):
            if up > 0:
                return f"UP +{up}"
            elif dn > 0:
                return f"DOWN +{dn}"
            return "0 poin"

        fr_poin   = _poin_str(_fr_night_up, _fr_night_down)
        oi_poin   = _poin_str(oi_skor_up, oi_skor_down)
        conf_poin = _poin_str(mtf_confluence["skor_up"] if mtf_confluence else 0,
                              mtf_confluence["skor_down"] if mtf_confluence else 0)

        taker_poin = "0 poin"
        if ls_data and ls_data.get("taker_buy"):
            if ls_data["taker_buy"] > 55:
                taker_poin = "UP +1"
            elif ls_data["taker_sell"] > 55:
                taker_poin = "DOWN +1"

        obv4_poin = "0 poin"
        if tf4h and tf4h.get("obv_data"):
            obv4_poin = _poin_str(tf4h["obv_data"]["skor_up"], tf4h["obv_data"]["skor_down"])

        stoch4_poin = "0 poin"
        if tf4h and tf4h.get("stoch_rsi"):
            sr4 = tf4h["stoch_rsi"]
            if sr4["k"] > sr4["d"]:
                stoch4_poin = "UP +1"
            elif sr4["k"] < sr4["d"]:
                stoch4_poin = "DOWN +1"

        fr_disp   = f"{fr_rate:+.4f}%" if fr_rate is not None else "N/A"
        conf_disp = mtf_confluence["label"] if mtf_confluence else "N/A"
        obv4_disp = tf4h["obv_data"]["tren"] if tf4h and tf4h.get("obv_data") else "N/A"
        stoch4_k  = tf4h["stoch_rsi"]["k"] if tf4h and tf4h.get("stoch_rsi") else "N/A"

        print(f"Funding Rate   : {fr_disp} → {fr_poin}")
        # Bug 2 fix: tampilkan teks OI tanpa truncation
        print(f"Open Interest  : {oi_interp}")
        print(f"               → {oi_poin}")
        if ls_data and ls_data.get("taker_buy"):
            print(f"Taker Buy/Sell : Buy {ls_data['taker_buy']:.1f}% → {taker_poin}")
        print(f"OBV 4H         : {obv4_disp} → {obv4_poin}")

        # OBV 15m — tambahan leading indicator dari timeframe pendek
        obv15_poin = "0 poin"
        obv15_disp = "N/A"
        obv15_skor_up, obv15_skor_dn = 0, 0
        if tf15m and tf15m.get("obv_data"):
            o15 = tf15m["obv_data"]
            obv15_disp = o15["interpretasi"]
            obv15_skor_up = o15["skor_up"]
            obv15_skor_dn = o15["skor_down"]
            obv15_poin = _poin_str(obv15_skor_up, obv15_skor_dn)
        print(f"OBV 15m        : {obv15_disp} → {obv15_poin}")

        print(f"Stoch RSI 4H   : %K={stoch4_k} → {stoch4_poin}")
        print(f"MTF Confluence : {conf_disp} → {conf_poin}")
        print("─" * 45)

        # Hitung total leading bias — sertakan semua indikator yang ditampilkan
        lead_up = _fr_night_up + oi_skor_up + (1 if taker_poin == "UP +1" else 0)
        lead_dn = _fr_night_down + oi_skor_down + (1 if taker_poin == "DOWN +1" else 0)
        if tf4h and tf4h.get("obv_data"):
            lead_up += tf4h["obv_data"]["skor_up"]
            lead_dn += tf4h["obv_data"]["skor_down"]
        # OBV 15m ikut ke bias
        lead_up += obv15_skor_up
        lead_dn += obv15_skor_dn
        if mtf_confluence:
            lead_up += mtf_confluence["skor_up"]
            lead_dn += mtf_confluence["skor_down"]
        # Stoch RSI 4H ikut ke bias
        if stoch4_poin == "UP +1":
            lead_up += 1
        elif stoch4_poin == "DOWN +1":
            lead_dn += 1

        lead_arah = "UP" if lead_up > lead_dn else ("DOWN" if lead_dn > lead_up else "NETRAL")
        print(f"Leading bias   : UP {lead_up} poin | DOWN {lead_dn} poin")
        print(f"Kesimpulan     : Leading indicators condong ke {lead_arah}")

    # ── 6. Auto-Scoring ───────────────────────────────────────────────────────────
    skor_up, skor_down, confidence, rekomendasi = calc_score(
        btc_price, price_to_beat, tf4h, tf1h,
        fr_skor_up, fr_skor_down, ls_skor_up, ls_skor_down,
        tf15m=tf15m, mtf_confluence=mtf_confluence,
        oi_skor_up=oi_skor_up, oi_skor_down=oi_skor_down,
        is_night_mode=is_night_mode, fr_rate=fr_rate,
    )

    # Tambahkan skor Sprint 4: Max Pain, Fear & Greed, Exchange Flow
    if mp_data and btc_price:
        mp_diff = btc_price - mp_data["max_pain"]
        if mp_diff > 500:
            skor_down += 1   # harga jauh di atas max pain → gravitasi turun
        elif mp_diff < -500:
            skor_up += 1     # harga jauh di bawah max pain → gravitasi naik

    if fg_data:
        skor_up   += fg_data["skor_up"]
        skor_down += fg_data["skor_down"]

    if ef_data:
        skor_up   += ef_data["skor_up"]
        skor_down += ef_data["skor_down"]

    # Recalculate confidence dan rekomendasi setelah semua skor sprint 4 ditambahkan
    _sel_final = skor_up - skor_down
    _abs_final = abs(_sel_final)
    if _abs_final >= 5:
        confidence  = "HIGH"
        rekomendasi = "UP" if _sel_final > 0 else "DOWN"
    elif _abs_final >= 3:
        confidence  = "MEDIUM"
        rekomendasi = "UP" if _sel_final > 0 else "DOWN"
    elif _abs_final >= 1:
        confidence  = "LOW"
        rekomendasi = "SKIP"
    else:
        confidence  = "DRAW"
        rekomendasi = "SKIP"

    # Hitung conflict ratio dari total skor akhir
    conflict_ratio, conflict_label, conflict_catatan = calc_conflict_ratio(skor_up, skor_down)

    selisih_skor = skor_up - skor_down

    # ── 6b. Value Window Check ────────────────────────────────────────────────────
    vw = None
    if odds_up is not None or odds_down is not None:
        vw = check_value_window(
            odds_up, odds_down, btc_price, price_to_beat,
            atr_1d, sisa_jam, skor_up, skor_down,
        )

    if vw:
        if rekomendasi == "UP" and vw["sym_up"] == "❌":
            rekomendasi = "SKIP (VALUE WINDOW)"
        elif rekomendasi == "DOWN" and vw["sym_down"] == "❌":
            rekomendasi = "SKIP (VALUE WINDOW)"

    # ── 6c. Conflict Ratio ────────────────────────────────────────────────────────
    print()
    print("⚔️  CONFLICT RATIO")
    print(f"Skor final      : UP {skor_up} vs DOWN {skor_down} (selisih {abs(skor_up - skor_down)})")
    print(f"Conflict Ratio  : {conflict_ratio:.2f} → {conflict_label}")
    print(f"                  {conflict_catatan}")

    # ── 7. Track Record ───────────────────────────────────────────────────────────
    summary      = load_trade_summary()
    bankroll_now = summary.get("bankroll_sekarang", 78.07) if summary else 78.07
    if summary is None:
        print()
        print("📊 TRACK RECORD")
        print("Belum ada trade — mulai catat hasil trade pertamamu!")
    else:
        trades        = summary["trades"]
        bankroll_awal = summary.get("bankroll_awal", 78.07)
        total_trades  = summary.get("total_trades", len(trades))
        total_menang  = summary.get("total_menang", 0)
        total_kalah   = summary.get("total_kalah", 0)
        winrate       = summary.get("winrate", 0.0)
        total_pnl     = summary.get("total_pnl", 0.0)

        pnl_sign = "+" if total_pnl >= 0 else ""
        br_sign  = "+" if (bankroll_now - bankroll_awal) >= 0 else ""

        print()
        print("📊 TRACK RECORD")
        print(f"Bankroll       : ${bankroll_now:.2f} ({br_sign}${bankroll_now - bankroll_awal:.2f} dari awal ${bankroll_awal:.2f})")
        print(f"Total Trades   : {total_trades} (W: {total_menang} | L: {total_kalah})")
        print(f"Winrate        : {winrate:.1f}%")
        print(f"Total PnL      : {pnl_sign}${total_pnl:.2f}")

        recent_5 = sorted(trades, key=lambda x: x.get("id", 0), reverse=True)[:5]
        if recent_5:
            print()
            print("📈 5 TRADE TERAKHIR")
            print(f"  {'Tanggal':<12} {'Posisi':<6} {'Odds':>5} {'Bet':>6} {'Hasil':<7} {'PnL':>8}")
            print(f"  {'-'*12} {'-'*6} {'-'*5} {'-'*6} {'-'*7} {'-'*8}")
            for t in recent_5:
                tgl    = t.get("tanggal", "?")
                posisi = t.get("posisi", "?")
                _eo    = t.get("entry_odds", "?")
                odds_t = f"{round(_eo * 100)}¢" if isinstance(_eo, (int, float)) and _eo < 1 else f"{_eo}¢"
                bet    = f"${t.get('bet_size', 0):.2f}"
                hasil  = t.get("status", "?")
                pnl_t  = t.get("pnl") or 0
                pnl_s  = f"+${pnl_t:.2f}" if pnl_t >= 0 else f"-${abs(pnl_t):.2f}"
                print(f"  {tgl:<12} {posisi:<6} {odds_t:>5} {bet:>6} {hasil:<7} {pnl_s:>8}")

        if len(trades) >= 3:
            streak_kalah  = 0
            streak_menang = 0
            for t in recent_5:
                st = t.get("status", "")
                if st == "KALAH":
                    if streak_menang > 0:
                        break
                    streak_kalah += 1
                elif st == "MENANG":
                    if streak_kalah > 0:
                        break
                    streak_menang += 1
                else:
                    break
            print()
            if streak_kalah >= 5:
                print("🛑 STOP: Kalah 5x berturut-turut — WAJIB SKIP sampai evaluasi ulang sistem")
            elif streak_kalah >= 3:
                print("⚠️  HATI-HATI: Kalah 3x berturut-turut — pertimbangkan kurangi bet size atau skip dulu")
            elif streak_menang >= 3:
                print(f"✅ Streak bagus: Menang {streak_menang}x berturut-turut")

    # ── 9. Simpan log analisa ke file JSON ────────────────────────────────────────
    selisih_signed = (btc_price - price_to_beat) if (btc_price and price_to_beat) else None
    log_saved = save_log(
        analisa_id, now_wib, btc_price, price_to_beat, selisih_signed,
        arah_sementara, odds_up, odds_down, skor_up, skor_down,
        confidence, rekomendasi, fr_rate, ls_data, tf4h, tf1h, atr_1d,
        mp_data=mp_data, fg_data=fg_data, ef_data=ef_data,
        conflict_ratio=conflict_ratio,
    )
    if log_saved:
        print()
        print(f"💾 Log tersimpan: {analisa_id}")
        print(f"   JSON : logs/{analisa_id}.json")
        print(f"   TXT  : logs/{analisa_id}.txt")

    # ── 10. Compare Mode ──────────────────────────────────────────────────────────
    if compare_id and old_log:
        old_btc       = old_log.get("btc_price")
        old_ptb       = old_log.get("price_to_beat")
        old_sel       = old_log.get("selisih")
        old_arah      = old_log.get("arah", "N/A")
        old_sup       = old_log.get("skor_up",  0)
        old_sdn       = old_log.get("skor_down", 0)
        old_conf      = old_log.get("confidence", "N/A")
        old_rek       = old_log.get("rekomendasi", "N/A")
        old_rsi4      = old_log.get("rsi_4h")
        old_rsi1      = old_log.get("rsi_1h")
        old_odds_up   = old_log.get("odds_up")
        old_odds_down = old_log.get("odds_down")
        old_fr        = old_log.get("funding_rate")
        old_long4h    = old_log.get("long_pct_4h")
        old_taker_buy = old_log.get("taker_buy")
        old_bb_width  = old_log.get("bb_width_4h")
        old_atr       = old_log.get("atr_1d")

        curr_rsi4      = tf4h["rsi"]              if tf4h    else None
        curr_rsi1      = tf1h["rsi"]              if tf1h    else None
        curr_bb_width  = tf4h["bb_width_current"] if tf4h    else None
        curr_long4h    = ls_data["long_4h"]       if ls_data else None
        curr_taker_buy = ls_data["taker_buy"]     if ls_data else None

        def _chg_price(o, n):
            if o is None or n is None:
                return "N/A"
            diff  = n - o
            arrow = "↑" if diff > 0 else ("↓" if diff < 0 else "→")
            return f"{'+' if diff >= 0 else ''}{diff:,.0f} {arrow}"

        def _chg_odds(o, n):
            if o is None or n is None:
                return "N/A"
            diff  = n - o
            arrow = "↑" if diff > 0 else ("↓" if diff < 0 else "→")
            return f"{'+' if diff >= 0 else ''}{round(diff*100):.0f}¢ {arrow}"

        def _chg_num(o, n):
            if o is None or n is None:
                return "N/A"
            diff  = n - o
            arrow = "↑" if diff > 0 else ("↓" if diff < 0 else "→")
            return f"{'+' if diff >= 0 else ''}{diff:.2f} {arrow}"

        def _chg_pct(o, n):
            if o is None or n is None:
                return "N/A"
            diff  = n - o
            arrow = "↑" if diff > 0 else ("↓" if diff < 0 else "→")
            return f"{'+' if diff >= 0 else ''}{diff:.2f}% {arrow}"

        def _fmt_sel(v):
            if v is None:
                return "N/A"
            return f"{'+' if v >= 0 else ''}{v:,.0f}"

        print()
        print(f"📊 COMPARE MODE — vs {compare_id}")
        print("─" * 62)
        print(f"{'':24s} {'Lama':>12} {'Sekarang':>10} {'Perubahan':>12}")
        print("─" * 62)
        print(f"{'BTC Price':<24} {fmt_price(old_btc):>12} {fmt_price(btc_price):>10} {_chg_price(old_btc, btc_price):>12}")
        print(f"{'Price to Beat':<24} {fmt_price(old_ptb):>12} {fmt_price(price_to_beat):>10} {_chg_price(old_ptb, price_to_beat):>12}")
        print(f"{'Selisih vs PTB':<24} {_fmt_sel(old_sel):>12} {_fmt_sel(selisih_signed):>10} {_chg_price(old_sel, selisih_signed):>12}")
        print(f"{'Arah sementara':<24} {str(old_arah):>12} {str(arah_sementara):>10}")
        print("─" * 62)
        print(f"{'Odds UP':<24} {fmt_odds(old_odds_up):>12} {fmt_odds(odds_up):>10} {_chg_odds(old_odds_up, odds_up):>12}")
        print(f"{'Odds DOWN':<24} {fmt_odds(old_odds_down):>12} {fmt_odds(odds_down):>10} {_chg_odds(old_odds_down, odds_down):>12}")
        print("─" * 62)
        print(f"{'Skor UP':<24} {str(old_sup):>12} {str(skor_up):>10} {_chg_num(old_sup, skor_up):>12}")
        print(f"{'Skor DOWN':<24} {str(old_sdn):>12} {str(skor_down):>10} {_chg_num(old_sdn, skor_down):>12}")
        print(f"{'Confidence':<24} {str(old_conf):>12} {str(confidence):>10}")
        print(f"{'Rekomendasi (skor)':<24} {str(old_rek):>12} {str(rekomendasi):>10}")
        print("─" * 62)
        rsi4_old_s  = f"{old_rsi4:.2f}"      if old_rsi4      is not None else "N/A"
        rsi4_cur_s  = f"{curr_rsi4:.2f}"     if curr_rsi4     is not None else "N/A"
        rsi1_old_s  = f"{old_rsi1:.2f}"      if old_rsi1      is not None else "N/A"
        rsi1_cur_s  = f"{curr_rsi1:.2f}"     if curr_rsi1     is not None else "N/A"
        bbw_old_s   = f"{old_bb_width:.2f}%" if old_bb_width  is not None else "N/A"
        bbw_cur_s   = f"{curr_bb_width:.2f}%" if curr_bb_width is not None else "N/A"
        print(f"{'RSI 4H':<24} {rsi4_old_s:>12} {rsi4_cur_s:>10} {_chg_num(old_rsi4, curr_rsi4):>12}")
        print(f"{'RSI 1H':<24} {rsi1_old_s:>12} {rsi1_cur_s:>10} {_chg_num(old_rsi1, curr_rsi1):>12}")
        print(f"{'BB Width 4H':<24} {bbw_old_s:>12} {bbw_cur_s:>10} {_chg_pct(old_bb_width, curr_bb_width):>12}")
        print(f"{'ATR 1D':<24} {fmt_price(old_atr):>12} {fmt_price(atr_1d):>10} {_chg_price(old_atr, atr_1d):>12}")
        print("─" * 62)
        fr_old_s  = f"{old_fr:.4f}%"        if old_fr        is not None else "N/A"
        fr_cur_s  = f"{fr_rate:.4f}%"       if fr_rate       is not None else "N/A"
        lg_old_s  = f"{old_long4h:.1f}%"    if old_long4h    is not None else "N/A"
        lg_cur_s  = f"{curr_long4h:.1f}%"   if curr_long4h   is not None else "N/A"
        tb_old_s  = f"{old_taker_buy:.1f}%" if old_taker_buy is not None else "N/A"
        tb_cur_s  = f"{curr_taker_buy:.1f}%" if curr_taker_buy is not None else "N/A"
        print(f"{'Funding Rate':<24} {fr_old_s:>12} {fr_cur_s:>10} {_chg_pct(old_fr, fr_rate):>12}")
        print(f"{'Long % (4H)':<24} {lg_old_s:>12} {lg_cur_s:>10} {_chg_pct(old_long4h, curr_long4h):>12}")
        print(f"{'Taker Buy %':<24} {tb_old_s:>12} {tb_cur_s:>10} {_chg_pct(old_taker_buy, curr_taker_buy):>12}")
        print("─" * 62)

    print(SEP)

    # Restore stdout lalu simpan seluruh output ke file .txt
    sys.stdout = _real_stdout
    save_log_txt(analisa_id, _buf.getvalue())


if __name__ == "__main__":
    main()