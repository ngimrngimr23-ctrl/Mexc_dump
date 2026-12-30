"""Свечной график монеты для уведомления: свечи MEXC -> PNG.

Рисуем на Pillow, а не на matplotlib: на сервере одно ядро на несколько ботов,
а картинка простая. Подписи только латиницей и цифрами — у встроенного шрифта
Pillow нет кириллицы, а ставить шрифты на сервер ради этого незачем.
"""

import io
import math
import os
from datetime import datetime, timedelta, timezone

import aiohttp

API = "https://api.mexc.com/api/v3/klines"
INTERVALS = ("1m", "5m", "15m", "30m", "60m", "4h", "1d")
CANDLES = 96            # для 5m это 8 часов
TIMEOUT = 6             # график не должен задерживать сигнал
TZ_HOURS = int(os.environ.get("CHART_TZ_HOURS", "3"))   # время на оси, по умолчанию UTC+3

W, H = 1000, 600
LEFT, TOP, BOTTOM = 16, 52, 34
VOLUME_H = 84

BG, GRID, TEXT, MUTED = "#131722", "#232838", "#d9dde8", "#8a91a5"
UP, DOWN, PEAK = "#26a69a", "#ef5350", "#f0b90b"


async def fetch_candles(symbol, interval):
    """[(время_с, open, high, low, close, объём), ...] от старых к новым."""
    params = {"symbol": symbol, "interval": interval, "limit": str(CANDLES)}
    async with aiohttp.ClientSession() as session:
        async with session.get(API, params=params, timeout=TIMEOUT) as resp:
            if resp.status != 200:
                raise RuntimeError("HTTP %s" % resp.status)
            rows = await resp.json()
    return [(r[0] / 1000, *(float(x) for x in r[1:6])) for r in rows]


def _decimals(step):
    """Сколько знаков после запятой нужно, чтобы соседние деления различались."""
    return max(0, min(12, 1 - math.floor(math.log10(step)))) if step > 0 else 2


def render(symbol, interval, candles, peak=None, price=None):
    """PNG со свечами, объёмом, линией пика до дампа и текущей ценой."""
    from PIL import Image, ImageDraw, ImageFont

    if len(candles) < 2:
        raise ValueError("мало свечей: %d" % len(candles))
    font, bold = ImageFont.load_default(17), ImageFont.load_default(25)
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    price = price or candles[-1][4]
    levels = [price] + ([peak] if peak else [])
    lo = min([c[3] for c in candles] + levels)
    hi = max([c[2] for c in candles] + levels)
    pad = (hi - lo) * 0.06 or hi * 0.01 or 1e-12
    lo, hi = lo - pad, hi + pad

    y0, y1 = TOP, H - BOTTOM - VOLUME_H - 10
    vol_bottom = H - BOTTOM
    dec = _decimals((hi - lo) / 5)

    def y(value):
        return y1 - (value - lo) / (hi - lo) * (y1 - y0)

    def fmt(value):
        return "%.*f" % (dec, value)

    # Поле справа — по ширине самой длинной цены: у дешёвых монет 10+ знаков.
    x0, x1 = LEFT, W - 18 - int(max(d.textlength(fmt(v), font=font) for v in (lo, hi)))
    tags = [y(price)] + ([y(peak)] if peak and peak > price else [])

    # сетка и цены справа
    for i in range(6):
        value = lo + (hi - lo) * i / 5
        d.line([(x0, y(value)), (x1, y(value))], fill=GRID)
        if all(abs(y(value) - t) > 22 for t in tags):   # не налезать на метки пика и цены
            d.text((x1 + 8, y(value)), fmt(value), font=font, fill=MUTED, anchor="lm")

    # свечи и объём
    step = (x1 - x0) / len(candles)
    body = max(1, step * 0.68)
    max_vol = max(c[5] for c in candles) or 1
    tz = timezone(timedelta(hours=TZ_HOURS))
    time_fmt = "%d.%m" if interval in ("4h", "1d") else "%H:%M"
    every = max(1, len(candles) // 6)
    for i, (ts, o, h, l, c, v) in enumerate(candles):
        cx = x0 + step * (i + 0.5)
        color = UP if c >= o else DOWN
        d.line([(cx, y(h)), (cx, y(l))], fill=color)
        top, bottom = y(max(o, c)), y(min(o, c))
        d.rectangle([cx - body / 2, top, cx + body / 2, max(bottom, top + 1)], fill=color)
        vol_h = v / max_vol * VOLUME_H
        if vol_h >= 1:
            d.rectangle([cx - body / 2, vol_bottom - vol_h, cx + body / 2, vol_bottom],
                        fill="#1d5f5b" if c >= o else "#7a3336")
        if i % every == every // 2:
            d.text((cx, vol_bottom + 8), datetime.fromtimestamp(ts, tz).strftime(time_fmt),
                   font=font, fill=MUTED, anchor="mt")

    def level(value, color, label_color):
        yy = y(value)
        for x in range(int(x0), int(x1), 12):
            d.line([(x, yy), (x + 6, yy)], fill=color)
        d.rectangle([x1 + 2, yy - 12, W - 2, yy + 12], fill=color)
        d.text((x1 + 8, yy), fmt(value), font=font, fill=label_color, anchor="lm")

    # текущую цену рисуем последней: при наложении важнее она
    if peak and peak > price:
        level(peak, PEAK, BG)
    level(price, DOWN if peak and price < peak else UP, "#ffffff")

    d.text((x0, 12), "%s/USDT" % symbol.removesuffix("USDT"), font=bold, fill=TEXT)
    right = "%s  MEXC  UTC%+d" % (interval, TZ_HOURS)
    if peak and peak > price:
        right = "%.1f%% from peak    " % ((price - peak) / peak * 100) + right
    d.text((W - 12, 18), right, font=font, fill=MUTED, anchor="rt")

    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
