"""Второй источник мемкоинов — категория meme-token у CoinGecko.

Зачем: плашка mc-trade-zone-MEME у MEXC — это витрина Meme+, куда биржа
отбирает монеты вручную (≈200 из ≈1700 пар). Мемов на бирже заметно больше,
просто у большинства стоит только тарифная плашка innovation.

CoinGecko ведёт категорию meme-token на тысячи монет и обновляет её сам.
Берём оттуда тикеры и используем как дополнительный слой.

Бесплатный тариф, ключ не обязателен. Если задан COINGECKO_KEY, он уходит
заголовком x-cg-demo-api-key и лимиты становятся выше.
"""

import asyncio
import os

import aiohttp

API = "https://api.coingecko.com/api/v3/coins/markets"
KEY = os.environ.get("COINGECKO_KEY", "").strip()

PER_PAGE = 250
MAX_PAGES = 16      # до 4000 монет
PAUSE = 6.0         # пауза между страницами: при 2 с бесплатный тариф отдавал 429 на 7-й странице
RETRY_WAIT = 60     # на 429 ждём столько (или сколько скажет Retry-After) и повторяем страницу
RETRIES = 3
TIMEOUT = 25


async def fetch_meme_symbols(log):
    """Возвращает ({ТИКЕР: [названия]}, текст ошибки).

    Названия нужны, чтобы отличать мем от нормальной монеты с тем же тикером
    (LUNA, BABY, BOB...). При ошибке на первой же странице словарь пустой —
    вызывающий код обязан оставить прежний список, а не затирать его.
    Идёт долго (паузы против лимита), поэтому вызывать фоном.
    """
    headers = {"accept": "application/json"}
    if KEY:
        headers["x-cg-demo-api-key"] = KEY

    symbols = {}
    err = ""
    try:
        async with aiohttp.ClientSession() as session:
            for page in range(1, MAX_PAGES + 1):
                params = {
                    "vs_currency": "usd",
                    "category": "meme-token",
                    "order": "market_cap_desc",
                    "per_page": str(PER_PAGE),
                    "page": str(page),
                    "sparkline": "false",
                }
                data, status = None, None
                for attempt in range(RETRIES + 1):
                    async with session.get(API, params=params, headers=headers,
                                           timeout=TIMEOUT) as resp:
                        status = resp.status
                        if status == 200:
                            data = await resp.json()
                            break
                        wait = RETRY_WAIT
                        try:
                            wait = max(wait, int(resp.headers.get("Retry-After", "0")))
                        except ValueError:
                            pass
                    if status != 429 or attempt == RETRIES:
                        break
                    log("CoinGecko: лимит (429) на странице %d — жду %d с и повторяю" % (page, wait), "WARN")
                    await asyncio.sleep(wait)

                if status == 429:
                    err = "лимит запросов (429) на странице %d" % page
                    log("CoinGecko: %s — беру, что успел (%d тикеров)" % (err, len(symbols)), "WARN")
                    break
                if status != 200:
                    err = "HTTP %s на странице %d" % (status, page)
                    log("CoinGecko: %s" % err, "ERR")
                    break

                if not isinstance(data, list) or not data:
                    break

                for coin in data:
                    sym = str(coin.get("symbol") or "").strip().upper()
                    name = str(coin.get("name") or "").strip()
                    if sym:
                        names = symbols.setdefault(sym, [])
                        if name and name not in names:
                            names.append(name)

                if len(data) < PER_PAGE:
                    break
                await asyncio.sleep(PAUSE)
    except Exception as e:
        err = repr(e)
        log("CoinGecko недоступен: %s" % err, "ERR")

    if symbols:
        log("CoinGecko: получено %d тикеров мемкоинов%s"
            % (len(symbols), " (неполно: %s)" % err if err else ""))
    return symbols, err
