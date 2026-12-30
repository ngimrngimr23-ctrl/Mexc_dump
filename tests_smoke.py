#!/usr/bin/env python3
"""Прогон проверок без сети и без Telegram: python3 tests_smoke.py

Всё внешнее подменяется заглушками, поэтому запускать можно где угодно.
Каждая проверка ниже закрывает баг, который уже случался.
"""

import asyncio
import json
import os
import sys
import time
import types
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, ".test_state.json")
os.environ.setdefault("BOT_TOKEN", "123456789:AAFAKEfakeFAKEfakeFAKEfakeFAKEfake1")
os.environ["STATE_FILE"] = STATE
for var in ("CHAT_ID", "CHANNEL_ID", "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"):
    os.environ.pop(var, None)
sys.path.insert(0, HERE)

import coingecko
import halal
import main
import storage
from memecoins import classify

REAL_KLINES = main.get_long_term_changes
checks = []


def check(fn):
    checks.append(fn)
    return fn


def fake_session(responses):
    """responses(url_or_args) -> (status, payload)."""
    class Resp:
        def __init__(self, status, payload):
            self.status, self._payload = status, payload
            self.headers = {}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def json(self): return self._payload
        async def text(self): return json.dumps(self._payload)
    class Sess:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, params=None, headers=None, timeout=None):
            return Resp(*responses(("GET", url, params)))
        def post(self, url, json=None, headers=None, timeout=None):
            return Resp(*responses(("POST", url, json)))
    return types.SimpleNamespace(ClientSession=lambda *a, **k: Sess())


def reset():
    main.blacklist.clear(); main.allowlist.clear()
    main.meme_pairs.clear(); main.symbol_meta.clear()
    main.daily_memory.clear(); main.cg_symbols.clear()
    main.settings.update({"chat_id": 1, "channel_id": None, "skip_memes": True,
                          "use_coingecko": True, "day_drop": 0.0,
                          "day3_min_drop": 0.0, "day3_drop": 0.0,
                          "week_min_drop": 0.0, "week_drop": 0.0,
                          "month_min_drop": 0.0, "month_drop": 0.0,
                          "percent": 5.0, "hour_percent": 15.0,
                          "window_min": 5, "min_volume": 100000})
    main.cg_last_refresh = 0.0
    main.halal_ignore.clear()
    main.halal_checker.cache.clear()
    main.halal_checker.client = None
    main.settings["halal_check"] = True
    main.settings["halal_only"] = False
    main.get_long_term_changes = REAL_KLINES
    if os.path.exists(STATE):
        os.remove(STATE)


SENT = []
async def fake_send(chat, text, **k): SENT.append(text)
main.bot.send_message = fake_send


async def no_candles(symbol, interval): raise RuntimeError("в тестах сети нет")
main.chart.fetch_candles = no_candles     # по умолчанию сигналы в тестах идут текстом


def cand(pair="XUSDT", ch24=-5.0):
    return {"pair": pair, "price": 70.0, "max_p": 100.0, "drop": 30.0,
            "hour_drop": 30.0, "ch_24": ch24, "vol": 5e6, "is_repeat": False,
            "window_trigger": True, "hour_trigger": False}


# ------------------------------------------------- классификация мемкоинов
@check
async def test_classify_layers():
    cg = {"ZZZ", "XYZ", "BTC"}
    assert classify("PEPE", "Pepe", ["mc-trade-zone-MEME"], None, cg)[1].startswith("plate:")
    assert classify("DOGE", "Dogecoin", [], None, cg) == (True, "static")
    assert classify("ZZZ", None, [], None, cg) == (True, "coingecko")
    assert classify("QQQ", "Happy Dog Token", [], None, cg) == (True, "name:dog")
    assert classify("SOMEINU", None, [], None, cg)[1] == "ticker:INU"
    # биржа назвала монету тематической — CoinGecko не может перебить
    assert classify("XYZ", None, ["mc-trade-zone-layer2"], None, cg)[1] == "cg-конфликт-с-плашкой"
    # тарифная плашка защиты не даёт
    assert classify("ZZZ", None, ["mc-trade-zone-innovation"], None, cg)[0] is True
    # whitelist и allowlist сильнее всего
    assert classify("BTC", None, ["mc-trade-zone-MEME"], None, cg)[1] == "whitelist"
    assert classify("ZZZ", None, [], {"ZZZ"}, cg)[1] == "allowlist"


# ------------------------------------------------- exchangeInfo
GOOD_INFO = {"symbols": [
    {"symbol": "PEPEUSDT", "quoteAsset": "USDT", "baseAsset": "PEPE", "fullName": "Pepe",
     "conceptPlates": ["mc-trade-zone-MEME"], "st": False, "isSpotTradingAllowed": True},
    {"symbol": "BTCUSDT", "quoteAsset": "USDT", "baseAsset": "BTC", "fullName": "Bitcoin",
     "conceptPlates": ["mc-trade-zone-mainly"], "st": False, "isSpotTradingAllowed": True},
    {"symbol": "BTCUSDC", "quoteAsset": "USDC", "baseAsset": "BTC", "fullName": "Bitcoin",
     "conceptPlates": [], "st": False, "isSpotTradingAllowed": True},
]}


@check
async def test_exchange_info_keeps_cache_on_failure():
    reset()
    main.aiohttp = fake_session(lambda _: (200, GOOD_INFO))
    await main.refresh_exchange_info(force=True)
    assert set(main.meme_pairs) == {"PEPEUSDT"}, main.meme_pairs
    assert "BTCUSDC" not in main.symbol_meta, "не-USDT пары игнорируются"

    # каждый вид сбоя обязан сохранить прошлый кэш, иначе фильтр молча отключится
    for name, resp in (
        ("HTTP 500", lambda _: (500, {})),
        ("пустой список", lambda _: (200, {"symbols": []})),
        ("нет USDT-пар", lambda _: (200, {"symbols": [{"symbol": "AB", "quoteAsset": "BTC"}]})),
    ):
        main.aiohttp = fake_session(resp)
        await main.refresh_exchange_info(force=True)
        assert set(main.meme_pairs) == {"PEPEUSDT"}, "%s затёр кэш" % name
        assert main.info_last_error, "%s не записал ошибку" % name

    def boom(_): raise ConnectionError("нет сети")
    main.aiohttp = fake_session(boom)
    await main.refresh_exchange_info(force=True)
    assert set(main.meme_pairs) == {"PEPEUSDT"}, "обрыв сети затёр кэш"


# ------------------------------------------------- состояние
@check
async def test_state_roundtrip_and_env():
    reset()
    main.blacklist.add("FOO"); main.allowlist.add("BAR")
    main.settings["chat_id"] = 555
    main.settings["day3_min_drop"] = -9.0
    main.save_state()

    main.blacklist.clear(); main.allowlist.clear()
    main.settings["chat_id"] = None; main.settings["day3_min_drop"] = 0.0
    await main.load_state()
    assert main.blacklist == {"FOO"} and main.allowlist == {"BAR"}
    assert main.settings["chat_id"] == 555
    assert main.settings["day3_min_drop"] == -9.0, "3-дневный порог не сохранился"

    os.environ["CHAT_ID"] = "999"
    main.apply_env_overrides()
    assert main.settings["chat_id"] == 999, "env должен перебивать файл"
    os.environ["CHAT_ID"] = "мусор"
    main.apply_env_overrides()
    assert main.settings["chat_id"] == 999, "кривой CHAT_ID не должен ломать настройку"
    os.environ.pop("CHAT_ID")


@check
async def test_upstash():
    reset()
    storage.URL, storage.TOKEN = "https://demo.upstash.io", "секрет"
    assert storage.is_configured() and "секрет" not in storage.describe()

    box = {"v": None}
    def handler(call):
        _, _, body = call
        if body[0] == "GET":
            return 200, {"result": box["v"]}
        box["v"] = body[2]
        return 200, {"result": "OK"}
    storage.aiohttp = fake_session(handler)

    main.blacklist.add("UP")
    main.settings["chat_id"] = 777
    await main._save_remote(main._state_payload())
    assert box["v"] and "UP" in box["v"]

    # файл врёт — Upstash важнее
    with open(STATE, "w") as f:
        json.dump({"blacklist": ["ИЗ_ФАЙЛА"]}, f)
    main.blacklist.clear(); main.settings["chat_id"] = None
    await main.load_state()
    assert main.blacklist == {"UP"} and main.settings["chat_id"] == 777
    assert main.storage_source == "Upstash"

    # Upstash недоступен — откат на файл, ошибка записана
    def boom(call): raise ConnectionError("нет сети")
    storage.aiohttp = fake_session(boom)
    main.blacklist.clear()
    await main.load_state()
    assert main.blacklist == {"ИЗ_ФАЙЛА"}, main.blacklist
    assert main.storage_error
    storage.URL = storage.TOKEN = ""


# ------------------------------------------------- CoinGecko
@check
async def test_coingecko():
    reset()
    pages = {"n": 0, "status": 200, "fail_first": 0}
    def handler(call):
        pages["n"] += 1
        if pages["fail_first"]:
            pages["fail_first"] -= 1
            pages["n"] -= 1          # повтор той же страницы, нумерация не сдвигается
            return 429, {}
        if pages["status"] != 200:
            return pages["status"], {}
        if pages["n"] == 1:
            return 200, [{"symbol": "s%d" % i, "name": "Meme %d" % i} for i in range(250)]
        if pages["n"] == 2:
            return 200, [{"symbol": "doge", "name": "Dogecoin"}, {"symbol": "doge", "name": "Doge Killer"}]
        return 200, []
    coingecko.aiohttp = fake_session(handler)
    coingecko.PAUSE = 0
    coingecko.RETRY_WAIT = 0

    syms, err = await coingecko.fetch_meme_symbols(main.log)
    assert len(syms) == 251 and not err, (len(syms), err)
    assert syms["DOGE"] == ["Dogecoin", "Doge Killer"], "названия одного тикера копятся"

    # 429 на странице — ждём и повторяем, а не обрываем список
    pages["n"] = 0; pages["fail_first"] = 2
    syms, err = await coingecko.fetch_meme_symbols(main.log)
    assert len(syms) == 251 and not err, "после повтора 429 список должен быть полным: %d %r" % (len(syms), err)

    # 429 и обрыв не должны обнулять прежний список
    main.cg_symbols = {"DOGE": ["Dogecoin"], "PEPE": ["Pepe"]}
    main.cg_last_refresh = 0.0
    pages["status"] = 429
    assert await main.refresh_coingecko(force=True) is False
    assert set(main.cg_symbols) == {"DOGE", "PEPE"}, "429 обнулил список"
    pages["status"] = 200; pages["n"] = 0
    assert await main.refresh_coingecko(force=True) is True
    assert len(main.cg_symbols) == 251

    # раз в сутки, не чаще
    pages["n"] = 0
    assert await main.refresh_coingecko() is False and pages["n"] == 0

    # фоновая загрузка: сканирование не ждёт, второй запуск не дублирует первый
    main.cg_last_refresh = 0.0
    pages["n"] = 0
    job = main.kick_coingecko()
    assert job is not None and main.kick_coingecko() is job
    await job
    assert pages["n"] >= 2 and main.cg_last_refresh > 0
    assert main.kick_coingecko() is None, "после свежего обновления запускать не надо"

    # старый формат кэша (только тикеры) читается
    main.save_state()
    with open(STATE) as f:
        data = json.load(f)
    assert "cg_names" in data and "cg_symbols" not in data
    data.pop("cg_names"); data["cg_symbols"] = ["OLDC"]
    with open(STATE, "w") as f:
        json.dump(data, f)
    await main.load_state()
    assert main.cg_symbols == {"OLDC": []}


@check
async def test_coingecko_name_check():
    from memecoins import names_match
    cg = {"LUNA": ["LUNA by Virtuals"], "BABY": ["Baby Doge Coin"], "PEPE": ["Pepe"],
          "POPCAT": ["Popcat (SOL)"], "OLD": []}
    # тикер совпал, проект другой — не мем
    assert classify("LUNA", "Terra", [], None, cg) == (False, "cg-другое-название")
    assert classify("BABY", "Babylon", [], None, cg) == (False, "cg-другое-название")
    # настоящие мемы узнаются по названию
    assert classify("PEPE", "pepe", [], None, cg)[0] is True  # PEPE ещё и в статике
    assert classify("POPCAT", "Popcat", [], None, cg) == (True, "coingecko") or \
        classify("POPCAT", "Popcat", [], None, cg)[1] == "static"
    assert names_match("Peanut the Squirrel", ["Peanut the Squirrel"])
    assert names_match("Official Trump", ["OFFICIAL TRUMP"])
    assert names_match("SPX6900", ["SPX6900"])
    assert not names_match("Terra", ["LUNA by Virtuals"])
    # нет названия у MEXC или в старом кэше — как раньше, только по тикеру
    assert classify("LUNA", "", [], None, cg) == (True, "coingecko")
    assert classify("OLD", "Something", [], None, cg) == (True, "coingecko")


# ------------------------------------------------- сигналы
@check
async def test_candidates_parallel_and_isolated():
    reset()
    async def slow(sym, cur):
        await asyncio.sleep(0.2)
        return 0.0, 0.0, 0.0
    main.get_long_term_changes = slow
    SENT.clear()
    started = time.time()
    await main.process_candidates([cand("C%dUSDT" % i) for i in range(20)], Counter(), time.time())
    spent = time.time() - started
    assert len(SENT) == 20, len(SENT)
    assert spent < 1.5, "запросы свечей идут последовательно: %.1f с" % spent

    async def flaky(sym, cur):
        if sym == "BADUSDT":
            raise RuntimeError("таймаут")
        return 0.0, 0.0, 0.0
    main.get_long_term_changes = flaky
    main.daily_memory.clear(); SENT.clear()
    await main.process_candidates([cand("BADUSDT"), cand("OKUSDT")], Counter(), time.time())
    assert len(SENT) == 2, "упавшая свеча съела чужой сигнал"


@check
async def test_day_filter_off_by_zero():
    reset()
    async def zero(sym, cur): return 0.0, 0.0, 0.0
    main.get_long_term_changes = zero

    class Msg:
        async def answer(self, text, **k): self.t = text
    class Cmd:
        def __init__(self, a): self.args = a

    m = Msg(); await main.set_day_drop(m, Cmd("0"))
    assert main.settings["day_drop"] == 0.0 and "ВЫКЛЮЧЕН" in m.t
    assert main.fmt_min(0.0) == "Выкл" and main.fmt_min(-8.0) == "-8.0%"
    # монета в плюсе за сутки: раньше отсеивалась даже при нуле
    main.daily_memory.clear(); SENT.clear()
    await main.process_candidates([cand(ch24=+8.0)], Counter(), time.time())
    assert len(SENT) == 1, "при /d 0 фильтр 24ч должен быть выключен"

    await main.set_day_drop(Msg(), Cmd("5"))
    assert main.settings["day_drop"] == -5.0


@check
async def test_three_day_thresholds():
    reset()
    # свечи идут от старых к новым
    rows = [[0, str(70 + i)] for i in range(31)]
    main.aiohttp = fake_session(lambda _: (200, rows))
    c3, c7, c30 = await REAL_KLINES("XUSDT", 100.0)
    assert abs(c3 - (100 - 97) / 97 * 100) < 0.01, c3
    assert abs(c7 - (100 - 93) / 93 * 100) < 0.01, c7
    assert abs(c30 - (100 - 70) / 70 * 100) < 0.01, c30
    assert c3 < c7 < c30

    # свежий листинг: свечей меньше четырёх, деления на ноль быть не должно
    main.aiohttp = fake_session(lambda _: (200, [[0, "100"], [0, "90"]]))
    c3, c7, c30 = await REAL_KLINES("NEWUSDT", 50.0)
    assert c3 == c7 == c30 == -50.0, (c3, c7, c30)

    box = {"v": (0.0, 0.0, 0.0)}
    async def stub(sym, cur): return box["v"]
    main.get_long_term_changes = stub

    async def fires(ch3):
        box["v"] = (ch3, 0.0, 0.0)
        main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand()], Counter(), time.time())
        return len(SENT)

    main.settings["day3_min_drop"] = -8.0
    assert await fires(-3.0) == 0, "-3% не должно проходить порог -8%"
    st = Counter()
    box["v"] = (-3.0, 0.0, 0.0); main.daily_memory.clear()
    await main.process_candidates([cand(), cand("YUSDT")], st, time.time())
    assert st["кандидаты"] == 2 and st["отсев_3д"] == 2, st
    assert await fires(-12.0) == 1
    main.settings["day3_min_drop"] = 0.0
    assert await fires(-3.0) == 1, "ноль должен выключать порог"

    main.settings["day3_drop"] = 40.0
    assert await fires(-55.0) == 0, "-55% должно отсеиваться максимумом 40%"
    assert await fires(-20.0) == 1
    main.settings["day3_drop"] = 0.0
    assert await fires(-55.0) == 1

    box["v"] = (-17.5, 0.0, 0.0)
    main.daily_memory.clear(); SENT.clear()
    await main.process_candidates([cand()], Counter(), time.time())
    assert "За 3 дня (до дампа): <b>-17.50%</b>" in SENT[0], SENT[0]


# ------------------------------------------------- /set и канал
@check
async def test_set_roundtrip():
    reset()
    for raw, want in {"https://t.me/ch": "@ch", "t.me/ch": "@ch", "ch": "@ch",
                      "@ch": "@ch", "-1001234567890": "-1001234567890",
                      "": None}.items():
        assert main.norm_channel(raw) == want, raw

    main.settings["channel_id"] = "@ch"
    main.settings.update({"percent": 5.0, "day3_min_drop": -8.0, "day3_drop": 40.0,
                          "month_drop": 75.0, "min_volume": 300000})
    line = main.config_line()
    assert line.startswith("/set ") and "d3min=8" in line and "channel=@ch" in line

    before = {f: main.settings[f] for _, f, _ in main.SET_SPEC}
    main.settings.update({"percent": 99.0, "window_min": 99, "day3_drop": 0.0,
                          "skip_memes": False, "channel_id": None})

    class Msg:
        async def answer(self, text, **k): self.t = text
    class Cmd:
        def __init__(self, a): self.args = a

    main.aiohttp = fake_session(lambda _: (200, GOOD_INFO))
    m = Msg(); await main.set_bulk(m, Cmd(line[len("/set "):]))
    after = {f: main.settings[f] for _, f, _ in main.SET_SPEC}
    assert after == before, [(k, before[k], after[k]) for k in before if before[k] != after[k]]

    # одна опечатка не должна ронять остальную строку
    m = Msg(); await main.set_bulk(m, Cmd("p=7 t=abc zzz=1 v=500000 memes=maybe t=-5"))
    assert main.settings["percent"] == 7.0 and main.settings["min_volume"] == 500000
    assert main.settings["window_min"] == before["window_min"]
    assert "Применено (2)" in m.t and "Пропущено (4)" in m.t, m.t


# ------------------------------------------------- диагностика
@check
async def test_incoming_diagnostics():
    reset()
    seen = []
    async def handler(event, data): seen.append(event)

    class Upd:
        message = type("M", (), {"text": "/s",
                                 "from_user": type("U", (), {"id": 42})()})()

    before = main.updates_received
    await main.log_incoming(handler, Upd(), {})
    assert main.updates_received == before + 1 and len(seen) == 1
    await main.log_incoming(handler, type("E", (), {"message": None})(), {})
    assert main.updates_received == before + 2

    # упавший обработчик обязан быть погашен, иначе встанет polling
    assert await main.on_handler_error(
        type("Ev", (), {"exception": ValueError("тест")})()) is True

    cap = {}
    class M:
        chat = type("C", (), {"id": 1})()
        async def answer(self, text, **k): cap["t"] = text
    await main.status_cmd(M())
    assert "Апдейтов от Telegram: %d" % main.updates_received in cap["t"]
    assert main.version_line()


# ------------------------------------------------- кнопка «в ЧС» под сигналом
def bl_cb(markup):
    """callback_data кнопки ЧС, где бы она ни стояла."""
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if (b.callback_data or "").startswith("bl:")][0]


def check_urls(markup):
    """{текст кнопки: ссылка} для всех кнопок-ссылок."""
    return {b.text: b.url for row in markup.inline_keyboard for b in row if b.url}


def check_url(markup):
    urls = list(check_urls(markup).values())
    return urls[0] if urls else None


@check
async def test_blacklist_button():
    reset()
    kb = main.alert_keyboard("TICS")
    assert bl_cb(kb) == "bl:add:TICS"
    assert len(bl_cb(main.alert_keyboard("A" * 20)).encode()) <= 64

    # кнопки проверки открывают внешних ботов с вписанным тикером
    urls = check_urls(kb)
    assert urls == {
        "🕌 Проверка халяль": "https://t.me/CryptoGulfHalal_Bot?text=TICS",
        "📊 Проверка маркетов": "https://t.me/SpreaderApp?text=TICS",
    }, urls
    assert len(check_urls(main.alert_keyboard("TICS", in_blacklist=True))) == 2, \
        "после нажатия ЧС кнопки проверки пропали"
    saved = list(main.CHECK_BOTS)
    main.CHECK_BOTS[:] = [(label, "") if "маркетов" in label else (label, b) for label, b in saved]
    assert list(check_urls(main.alert_keyboard("TICS"))) == ["🕌 Проверка халяль"], \
        "пустое имя бота должно убирать только его кнопку"
    main.CHECK_BOTS[:] = [(label, "") for label, _ in saved]
    assert not check_urls(main.alert_keyboard("TICS")), "без ботов кнопок проверки быть не должно"
    assert bl_cb(main.alert_keyboard("TICS")) == "bl:add:TICS", "кнопка ЧС должна остаться"
    main.CHECK_BOTS[:] = saved

    # кнопка уходит только админу: в канале её могли бы нажать подписчики
    sent = []
    async def capture(chat, text, **k): sent.append((chat, k.get("reply_markup")))
    async def zero(sym, cur): return 0.0, 0.0, 0.0
    main.bot.send_message = capture
    main.get_long_term_changes = zero
    main.settings["chat_id"] = 111
    main.settings["channel_id"] = "@chan"
    await main.process_candidates([cand("TICSUSDT")], Counter(), time.time())
    main.bot.send_message = fake_send
    by_chat = dict(sent)
    assert by_chat[111] is not None, "у админа нет кнопки"
    assert by_chat["@chan"] is None, "кнопка попала в канал"
    assert bl_cb(by_chat[111]) == "bl:add:TICS"
    assert check_url(by_chat[111]), "у админа нет кнопки проверки"

    class Chat:
        def __init__(self, cid): self.id = cid
    class Msg:
        def __init__(self, cid): self.chat, self.markup = Chat(cid), None
        async def edit_reply_markup(self, reply_markup=None): self.markup = reply_markup
    class CB:
        def __init__(self, data, cid=111):
            self.data, self.message = data, Msg(cid)
            self.from_user = type("U", (), {"id": 42})()
            self.toast = None
        async def answer(self, text=None, show_alert=False): self.toast = text

    cb = CB("bl:add:TICS")
    await main.on_blacklist_button(cb)
    assert "TICS" in main.blacklist, "кнопка не добавила в ЧС"
    assert bl_cb(cb.message.markup) == "bl:del:TICS"
    assert check_url(cb.message.markup), "кнопка проверки пропала после нажатия ЧС"
    assert "добавлена" in cb.toast
    with open(STATE) as f:
        assert "TICS" in json.load(f)["blacklist"], "ЧС после кнопки не сохранился"

    cb = CB("bl:del:TICS")
    await main.on_blacklist_button(cb)
    assert "TICS" not in main.blacklist, "откат не сработал"
    assert bl_cb(cb.message.markup) == "bl:add:TICS"

    # чужой чат (например, пересланное сообщение) ЧС не меняет
    cb = CB("bl:add:TICS", cid=999)
    await main.on_blacklist_button(cb)
    assert "TICS" not in main.blacklist and "только из чата админа" in cb.toast

    # мусор в callback_data
    for junk in ("bl:add:", "bl:add:ti cs", "bl:zap:TICS", "bl:add:TICS:x", "bl:add:" + "A" * 30):
        cb = CB(junk)
        await main.on_blacklist_button(cb)
        assert not main.blacklist, "мусор %r изменил ЧС" % junk

    # если сообщение слишком старое и кнопку не обновить, ЧС всё равно меняется
    class OldMsg(Msg):
        async def edit_reply_markup(self, reply_markup=None):
            raise RuntimeError("message is too old")
    cb = CB("bl:add:OLD"); cb.message = OldMsg(111)
    await main.on_blacklist_button(cb)
    assert "OLD" in main.blacklist


# ------------------------------------------------- халяль-проверка
# Ответ бота ровно в том виде, в каком его прислали (с двойными пробелами).
HARAM_REPLY = """أسم العملة: MBL
حكم العملة:  غير مباح ❌
رابط الحكم:  https://t.me/CrypoIslam/322
مصدر الحكم: كريبتو اسلام
تحذير: يرجى التحقق من الرابط، قد يكون تغير الحكم"""


@check
async def test_halal_parse():
    r = halal.parse_reply(HARAM_REPLY, "MBL")
    assert r["status"] == halal.HARAM, r
    assert r["link"] == "https://t.me/CrypoIslam/322" and r["coin"] == "MBL"
    assert r["source"] == "كريبتو اسلام"
    assert halal.parse_reply(HARAM_REPLY, "mbl")["status"] == halal.HARAM

    # невидимые символы направления текста не должны ломать разбор
    rtl = HARAM_REPLY.replace("غير", "‏غير‎").replace("حكم", "‫حكم")
    assert halal.parse_reply(rtl, "MBL")["status"] == halal.HARAM

    ok = HARAM_REPLY.replace("غير مباح ❌", "مباح ✅")
    assert halal.parse_reply(ok, "MBL")["status"] == halal.HALAL

    # всё непонятное — «не проверено», а не харам
    doubtful = HARAM_REPLY.replace("غير مباح ❌", "مشبوه ⚠️")
    r = halal.parse_reply(doubtful, "MBL")
    assert r["status"] == halal.UNKNOWN and "مشبوه" in r["note"]
    # реальный ответ бота на монету без решения
    r = halal.parse_reply("لايوجد حكم لعملة QQQXYZ حتى الأن من الجهات المعنية", "QQQXYZ")
    assert r["status"] == halal.UNKNOWN and r["note"] == "фатвы пока нет" and r.get("no_ruling"), r
    assert halal.parse_reply("لا يوجد حكم لعملة ABC", "ABC")["note"] == "фатвы пока нет"
    checker = halal.HalalChecker(main.log)
    checker.cache["NR"] = dict(r, ts=time.time() - halal.TTL_UNKNOWN - 1)
    assert checker.cached("NR"), "«фатвы нет» должно жить в кэше дольше обычного «не проверено»"
    checker.cache["NR"]["ts"] = time.time() - halal.TTL_NO_RULING - 1
    assert checker.cached("NR") is None
    r = halal.parse_reply("لم يتم العثور على العملة", "QQQ")
    assert r["status"] == halal.UNKNOWN and "нет вердикта" in r["note"]
    r = halal.parse_reply(HARAM_REPLY, "TICS")
    assert r["status"] == halal.UNKNOWN and "другую монету" in r["note"], \
        "ответ про чужую монету не должен блокировать нашу"


class PollClient:
    """Заглушка Telethon: send_message отдаёт id, get_messages — текущее
    состояние переписки на каждом опросе (так видны и правки сообщений)."""
    def __init__(self, timeline=None, send_exc=None, send_delay=0):
        self.timeline, self.send_exc, self.send_delay = list(timeline or []), send_exc, send_delay
        self.sent, self.polls = [], 0
    async def send_message(self, bot, text):
        if self.send_delay:
            await asyncio.sleep(self.send_delay)
        if self.send_exc:
            raise self.send_exc
        self.sent.append((bot, text))
        return types.SimpleNamespace(id=100)
    async def get_messages(self, bot, limit=5, min_id=0):
        self.polls += 1
        if not self.timeline:
            return []
        state = self.timeline[min(self.polls - 1, len(self.timeline) - 1)]
        return [types.SimpleNamespace(id=i, out=out, raw_text=t)
                for i, t, out in [(x + (False,))[:3] for x in state] if i > min_id]


class FloodWaitError(Exception):
    def __init__(self, seconds): self.seconds = seconds


@check
async def test_halal_checker():
    saved = (halal.MIN_INTERVAL, halal.POLL_INTERVAL, halal.REPLY_TIMEOUT, halal.HARD_TIMEOUT)
    halal.MIN_INTERVAL, halal.POLL_INTERVAL, halal.REPLY_TIMEOUT, halal.HARD_TIMEOUT = 0, 0, 0.2, 2
    try:
        checker = halal.HalalChecker(main.log)

        # вердикт сразу
        checker.client = PollClient([[(101, HARAM_REPLY)]])
        v = await checker.check("MBL")
        assert v["status"] == halal.HARAM, v
        assert checker.client.sent == [(halal.BOT, "MBL")]

        # из кэша — бот не дёргается
        v = await checker.check("mbl")
        assert v["status"] == halal.HARAM and len(checker.client.sent) == 1

        # «ищу…», потом то же сообщение отредактировано в вердикт
        checker.client = PollClient([[(101, "🔎 جاري البحث...")],
                                     [(101, "🔎 جاري البحث...")],
                                     [(101, HARAM_REPLY.replace("MBL", "EDIT"))]])
        v = await checker.check("EDIT")
        assert v["status"] == halal.HARAM, "правка сообщения не увидена: %r" % v
        assert checker.client.polls >= 3

        # запоздалый ответ на прошлый вопрос не принимается за наш
        other = HARAM_REPLY.replace("MBL", "TICS")
        mine = HARAM_REPLY.replace("MBL", "NEWC").replace("غير مباح ❌", "مباح ✅")
        checker.client = PollClient([[(101, other)], [(101, other), (102, mine)]])
        v = await checker.check("NEWC")
        assert v["status"] == halal.HALAL and v["coin"] == "NEWC", v

        # своё исходящее сообщение игнорируется
        checker.client = PollClient([[(101, "QUIETX", True)]])
        v = await checker.check("QUIETX")
        assert v["status"] == halal.UNKNOWN and "не ответил" in v["note"], v

        # бот ответил, но без вердикта — «не проверено» с текстом ответа
        checker.client = PollClient([[(101, "لم يتم العثور على العملة")]])
        v = await checker.check("QQQXYZ")
        assert v["status"] == halal.UNKNOWN and "لم يتم" in v["note"], v

        # тишина
        checker.client = PollClient([])
        v = await checker.check("SILENT")
        assert v["status"] == halal.UNKNOWN and "не ответил" in v["note"]

        # FloodWait: сразу выходим и дальше не спрашиваем до конца паузы
        checker.client = PollClient(send_exc=FloodWaitError(30))
        v = await checker.check("FLOOD")
        assert v["status"] == halal.UNKNOWN and "подождать 30" in v["note"], v
        assert 25 <= checker.cooldown_left() <= 30
        checker.client = PollClient([[(101, HARAM_REPLY.replace("MBL", "LATER"))]])
        v = await checker.check("LATER")
        assert v["status"] == halal.UNKNOWN and not checker.client.sent, \
            "во время паузы бота дёргать нельзя"
        keys = (halal.API_ID, halal.API_HASH, halal.SESSION)
        halal.API_ID, halal.API_HASH, halal.SESSION = "1", "h", "s"
        assert "подождать" in checker.describe(), checker.describe()
        halal.API_ID, halal.API_HASH, halal.SESSION = keys
        checker.cooldown_until = 0

        # зависший запрос обрывается жёстким таймаутом и не держит очередь
        halal.HARD_TIMEOUT = 0.3
        checker.client = PollClient(send_delay=5)
        started = time.time()
        v = await checker.check("HANG")
        assert v["status"] == halal.UNKNOWN and "завис" in v["note"], v
        assert time.time() - started < 2 and not checker.busy
        halal.HARD_TIMEOUT = 2

        # обрыв связи — без исключения
        checker.client = PollClient(send_exc=ConnectionError("нет сети"))
        v = await checker.check("BROKEN")
        assert v["status"] == halal.UNKNOWN and "ошибка" in v["note"]

        # «не проверено» живёт в кэше меньше, чем вердикт
        checker.cache["OLDU"] = {"status": halal.UNKNOWN, "ts": time.time() - halal.TTL_UNKNOWN - 1}
        checker.cache["OLDH"] = {"status": halal.HARAM, "ts": time.time() - halal.TTL_UNKNOWN - 1}
        assert checker.cached("OLDU") is None and checker.cached("OLDH")

        checker.client = None
        v = await checker.check("NOPE")
        assert v["status"] == halal.UNKNOWN and "не подключён" in v["note"]
    finally:
        halal.MIN_INTERVAL, halal.POLL_INTERVAL, halal.REPLY_TIMEOUT, halal.HARD_TIMEOUT = saved


class StubChecker:
    def __init__(self, verdicts): self.verdicts, self.asked = verdicts, []
    @staticmethod
    def is_configured(): return True
    ready = True
    cache = {}
    def cached(self, t):
        v = self.verdicts.get(t.upper())
        return dict(v, ts=time.time()) if v else None
    async def check(self, t, fresh=False):
        self.asked.append(t)
        return self.verdicts.get(t, {"status": halal.UNKNOWN, "note": "бот <молчит> & всё"})
    def export_cache(self): return {}
    def import_cache(self, d): pass
    def describe(self): return "заглушка"


@check
async def test_halal_blocks_alerts():
    reset()
    async def zero(sym, cur): return 0.0, 0.0, 0.0
    main.get_long_term_changes = zero
    real = main.halal_checker
    main.halal_checker = StubChecker({
        "MBL": {"status": halal.HARAM, "link": "https://t.me/CrypoIslam/322"},
        "GOOD": {"status": halal.HALAL},
    })
    try:
        SENT.clear()
        stats = Counter()
        await main.process_candidates(
            [cand("MBLUSDT"), cand("GOODUSDT"), cand("ODDUSDT")], stats, time.time())
        assert "MBL" in main.blacklist, "харам-монета не попала в ЧС"
        assert stats["харам"] == 1
        texts = "\n".join(SENT)
        assert "ДАМП: <code>MBL</code>" not in texts, "по харам-монете пришёл сигнал"
        good = [t for t in SENT if "<code>GOOD</code>" in t][0]
        assert "Халяль: <b>مباح ✅</b>" in good
        odd = [t for t in SENT if "<code>ODD</code>" in t][0]
        assert "не проверено" in odd, "непонятный ответ должен пропускать сигнал с пометкой"
        assert "&lt;молчит&gt; &amp;" in odd, "текст ответа не экранирован для HTML"
        with open(STATE) as f:
            assert "MBL" in json.load(f)["blacklist"]

        # ты вернул MBL из ЧС — проверка больше не должна её блокировать
        class Msg:
            async def answer(self, text, **k): self.t = text
        class Cmd:
            def __init__(self, a): self.args = a
        await main.del_blacklist(Msg(), Cmd("MBL"))
        assert "MBL" not in main.blacklist and "MBL" in main.halal_ignore
        main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand("MBLUSDT")], Counter(), time.time())
        assert len(SENT) == 1 and "не проверяется" in SENT[0], SENT
        assert "MBL" not in main.blacklist

        # а /b снова отдаёт монету под проверку
        await main.add_blacklist(Msg(), Cmd("MBL"))
        assert "MBL" not in main.halal_ignore

        # выключили проверку — сигналы без вопросов к боту
        main.settings["halal_check"] = False
        main.halal_checker.asked.clear(); main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand("ODDUSDT")], Counter(), time.time())
        assert len(SENT) == 1 and not main.halal_checker.asked and "Халяль" not in SENT[0]
    finally:
        main.halal_checker = real

    # без ключей юзербота сигнал идёт, но с явной пометкой и именем сервиса
    reset()
    main.get_long_term_changes = zero
    saved_service = main.RENDER_SERVICE
    main.RENDER_SERVICE = "mexc-dump-old"
    SENT.clear()
    await main.process_candidates([cand("ODDUSDT")], Counter(), time.time())
    assert len(SENT) == 1 and "проверка не настроена на сервисе mexc-dump-old" in SENT[0], SENT

    # проверку выключили сами — тогда без пометки
    main.settings["halal_check"] = False
    main.daily_memory.clear(); SENT.clear()
    await main.process_candidates([cand("ODDUSDT")], Counter(), time.time())
    assert len(SENT) == 1 and "Халяль" not in SENT[0]
    main.RENDER_SERVICE = saved_service


@check
async def test_halal_state_persists():
    reset()
    main.halal_ignore.add("MBL")
    main.halal_checker.cache["XYZ"] = {"status": halal.HARAM, "ts": time.time()}
    main.settings["halal_check"] = False
    main.save_state()
    main.halal_ignore.clear(); main.halal_checker.cache.clear()
    main.settings["halal_check"] = True
    await main.load_state()
    assert main.halal_ignore == {"MBL"}
    assert main.halal_checker.cached("XYZ")["status"] == halal.HARAM
    assert main.settings["halal_check"] is False

@check
async def test_halal_only_mode():
    reset()
    async def zero(sym, cur): return 0.0, 0.0, 0.0
    main.get_long_term_changes = zero

    class Msg:
        async def answer(self, text, **k): self.t = text
    class Cmd:
        def __init__(self, a): self.args = a

    real = main.halal_checker
    main.halal_checker = StubChecker({
        "MBL": {"status": halal.HARAM, "link": "x"},
        "GOOD": {"status": halal.HALAL},
        "NORUL": {"status": halal.UNKNOWN, "note": "фатвы пока нет", "no_ruling": True},
    })
    try:
        m = Msg(); await main.halal_cmd(m, Cmd("only"))
        assert main.settings["halal_only"] and main.settings["halal_check"]
        assert "Только халяль" in m.t
        assert main.halal_mode() == "ТОЛЬКО ХАЛЯЛЬ"

        SENT.clear()
        stats = Counter()
        await main.process_candidates(
            [cand("MBLUSDT"), cand("GOODUSDT"), cand("NORULUSDT"), cand("ODDUSDT")],
            stats, time.time())
        coins = [t.split("<code>")[1].split("</code>")[0] for t in SENT]
        assert coins == ["GOOD"], "в режиме «только халяль» пришло лишнее: %s" % coins
        assert stats["харам"] == 1 and stats["не_халяль"] == 2, stats
        assert "MBL" in main.blacklist, "харам по-прежнему уходит в ЧС"
        assert "NORUL" not in main.blacklist and "ODD" not in main.blacklist, \
            "неизвестные не должны попадать в ЧС — фатва может появиться позже"

        # ручной возврат из ЧС уважается и в строгом режиме
        main.halal_ignore.add("MANUAL")
        main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand("MANUALUSDT")], Counter(), time.time())
        assert len(SENT) == 1 and "вручную" in SENT[0]

        # обычный режим: непроверенные снова приходят с пометкой
        m = Msg(); await main.halal_cmd(m, Cmd("all"))
        assert not main.settings["halal_only"] and main.settings["halal_check"]
        main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand("NORULUSDT")], Counter(), time.time())
        assert len(SENT) == 1 and "фатвы пока нет" in SENT[0]

        # /halal off выключает и строгий режим, иначе он отсеял бы всё
        await main.halal_cmd(Msg(), Cmd("only"))
        await main.halal_cmd(Msg(), Cmd("off"))
        assert not main.settings["halal_check"] and not main.settings["halal_only"]
    finally:
        main.halal_checker = real

    # строгий режим без ключей юзербота: ничего не шлём и пишем об этом
    reset()
    main.get_long_term_changes = zero
    main.settings["halal_only"] = True
    SENT.clear()
    stats = Counter()
    await main.process_candidates([cand("ODDUSDT")], stats, time.time())
    assert not SENT and stats["не_халяль"] == 1

    # предупреждение, если включают строгий режим без подключённого юзербота
    m = Msg(); await main.halal_cmd(m, Cmd("only"))
    assert "не подключён" in m.t

    # режим сохраняется и попадает в строку /set
    main.save_state()
    main.settings["halal_only"] = False
    await main.load_state()
    assert main.settings["halal_only"] is True
    assert "halalonly=on" in main.config_line()

@check
async def test_settings_survive_restart():
    reset()
    class Msg:
        async def answer(self, text, **k): self.t = text
    class Cmd:
        def __init__(self, a): self.args = a

    # пороги, заданные обычными командами, сохраняются сразу
    await main.set_percent(Msg(), Cmd("15"))
    await main.set_hour_percent(Msg(), Cmd("20"))
    await main.set_time(Msg(), Cmd("7"))
    await main.set_volume(Msg(), Cmd("250000"))
    await main.set_day3_min_drop(Msg(), Cmd("10"))
    await main.set_month_drop(Msg(), Cmd("75"))
    main.settings["halal_only"] = True
    main.save_state()
    before = {f: main.settings[f] for _, f, _ in main.SET_SPEC}

    # «перезапуск»: всё к значениям по умолчанию, потом загрузка
    main.settings.update({"percent": 5.0, "hour_percent": 10.0, "window_min": 15,
                          "min_volume": 100000, "day3_min_drop": 0.0, "month_drop": 0.0,
                          "halal_only": False})
    await main.load_state()
    after = {f: main.settings[f] for _, f, _ in main.SET_SPEC}
    assert after == before, [(k, before[k], after[k]) for k in before if before[k] != after[k]]
    assert isinstance(main.settings["window_min"], int) and main.settings["percent"] == 15.0

    # битое значение в состоянии не роняет загрузку
    with open(STATE) as f:
        data = json.load(f)
    data["settings"]["percent"] = "мусор"
    with open(STATE, "w") as f:
        json.dump(data, f)
    main.settings["percent"] = 5.0
    await main.load_state()
    assert main.settings["percent"] == 5.0 and main.settings["window_min"] == 7

    # CHANNEL_ID ссылкой из окружения приводится к @имени
    os.environ["CHANNEL_ID"] = "https://t.me/mexc_dumpp"
    main.apply_env_overrides()
    assert main.settings["channel_id"] == "@mexc_dumpp", main.settings["channel_id"]
    os.environ.pop("CHANNEL_ID")


@check
async def test_new_plate_names():
    cg = {"SOL2", "WEB", "STK", "MEMEX", "TIER"}
    # новые названия категорий MEXC защищают от ложного мема из CoinGecko
    assert classify("SOL2", None, ["LAYER 1 / LAYER 2"], None, cg)[1] == "cg-конфликт-с-плашкой"
    assert classify("WEB", None, ["Web3.0"], None, cg)[1] == "cg-конфликт-с-плашкой"
    assert classify("STK", None, ["Tokenized Stocks"], None, cg)[1] == "cg-конфликт-с-плашкой"
    # тарифные плашки и мем-зоны не защищают
    assert classify("TIER", None, ["Innovation", "Assessment", "Main"], None, cg) == (True, "coingecko")
    assert classify("MEMEX", None, ["Stock Meme Tokens"], None, cg)[0] is True
    # мем-зона по новому названию распознаётся
    assert classify("ANY", None, ["MEME"], None, set())[1] == "plate:MEME"

# ------------------------------------------------- график к сигналу
def candles_like(base, n=96):
    return [(1767000000 + i * 300, base, base * 1.02, base * 0.97,
             base * (0.98 if i % 2 else 1.01), 10.0 * i) for i in range(n)]


@check
async def test_chart_render():
    from PIL import Image
    import io
    # копеечные и дорогие монеты, короткая история, плоская цена, нулевой объём
    flat = [(1767000000 + i * 60, 5.0, 5.0, 5.0, 5.0, 0.0) for i in range(10)]
    for candles, peak, price in ((candles_like(1.3e-05), 1.4e-05, 1.1e-05),
                                 (candles_like(95000.0), 99000.0, 91000.0),
                                 (candles_like(0.5, 2), None, None), (flat, None, 5.0)):
        for tf in ("5m", "1d"):
            png = main.chart.render("TICSUSDT", tf, candles, peak, price)
            assert Image.open(io.BytesIO(png)).size == (main.chart.W, main.chart.H)
    try:
        main.chart.render("NEWUSDT", "5m", candles_like(1.0, 1))
        assert False, "по одной свече графика быть не должно"
    except ValueError:
        pass


@check
async def test_alert_with_chart():
    reset()
    main.settings["chart"] = "5m"
    main.settings["chat_id"], main.settings["channel_id"] = 111, "@chan"
    async def zero(sym, cur): return 0.0, 0.0, 0.0
    main.get_long_term_changes = zero
    asked, photos = [], []
    async def candles(symbol, interval):
        asked.append((symbol, interval)); return candles_like(100.0)
    async def send_photo(chat, photo, caption=None, reply_markup=None, **k):
        photos.append((chat, photo, caption, reply_markup))
        return types.SimpleNamespace(photo=[types.SimpleNamespace(file_id="FILE1")])
    async def broken_photo(*a, **k): raise RuntimeError("Bad Request")
    main.chart.fetch_candles = candles
    main.bot.send_photo = send_photo
    try:
        # одно сообщение: картинка + подпись; кнопки только у админа, в канал — тот же файл
        SENT.clear()
        await main.process_candidates([cand("TICSUSDT")], Counter(), time.time())
        assert not SENT and [p[0] for p in photos] == [111, "@chan"], (SENT, photos)
        assert "ДАМП: <code>TICS</code>" in photos[0][2] and len(photos[0][2]) < 1024
        assert photos[0][3] is not None and photos[1][3] is None, "кнопки попали в канал"
        assert photos[1][1] == "FILE1" and asked == [("TICSUSDT", "5m")]

        # картинка не ушла или свечей нет — сигнал всё равно приходит текстом
        main.bot.send_photo = broken_photo
        main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand("TICSUSDT")], Counter(), time.time())
        assert len(SENT) == 2, SENT
        main.chart.fetch_candles = no_candles
        main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand("TICSUSDT")], Counter(), time.time())
        assert len(SENT) == 2, SENT

        # /chart: интервал, выключение, монета; настройка переживает перезапуск
        main.chart.fetch_candles = candles
        class Msg:
            async def answer(self, text, **k): self.t = text
            async def answer_photo(self, photo, **k): self.p = photo
        class Cmd:
            def __init__(self, a): self.args = a
        await main.chart_cmd(Msg(), Cmd("1h"))
        assert main.settings["chart"] == "60m" and "chart=60m" in main.config_line()
        m = Msg(); await main.chart_cmd(m, Cmd("btc"))
        assert m.p and asked[-1] == ("BTCUSDT", "60m") and main.settings["chart"] == "60m"
        await main.chart_cmd(Msg(), Cmd("btc 15м"))
        assert asked[-1] == ("BTCUSDT", "15m") and main.settings["chart"] == "60m", \
            "свеча для одной монеты не должна менять настройку сигналов"
        m = Msg(); await main.chart_cmd(m, Cmd("btc 7m"))
        assert "Примеры" in m.t
        await main.chart_cmd(Msg(), Cmd("4ч"))
        assert main.settings["chart"] == "4h"
        await main.chart_cmd(Msg(), Cmd("off"))
        main.settings["chart"] = "5m"
        await main.load_state()
        assert main.settings["chart"] == "off"
        asked.clear(); main.daily_memory.clear(); SENT.clear()
        await main.process_candidates([cand("TICSUSDT")], Counter(), time.time())
        assert len(SENT) == 2 and not asked, "при /chart off свечи запрашивать не нужно"
        assert main.apply_setting("chart", "7m")[1]
    finally:
        main.chart.fetch_candles = no_candles
        main.settings["chart"] = "5m"


@check
async def test_chart_button():
    reset()
    datas = [b.callback_data for row in main.alert_keyboard("TICS").inline_keyboard for b in row]
    assert "ch:new:TICS" in datas and "ch:new:TICS" in str(main.alert_keyboard("TICS", True))
    longest = main.chart_keyboard("A" * 20, "5m").inline_keyboard[0]
    assert all(len(b.callback_data.encode()) <= 64 for b in longest)

    asked, sent, edited = [], [], []
    async def candles(symbol, interval):
        asked.append((symbol, interval)); return candles_like(1.0)
    async def send_photo(chat, photo, caption=None, reply_markup=None, **k): sent.append((chat, reply_markup))
    class M:
        chat = types.SimpleNamespace(id=111)
        async def edit_media(self, media, reply_markup=None): edited.append(reply_markup)
    class CB:
        message = M()
        def __init__(self, data): self.data, self.toast = data, None
        async def answer(self, text=None, show_alert=False): self.toast = text
    main.chart.fetch_candles, main.bot.send_photo = candles, send_photo
    main.settings["chart"] = "5m"
    try:
        # кнопка под сигналом — новое сообщение; сам сигнал с его кнопками не трогаем
        await main.on_chart_button(CB("ch:new:TICS"))
        assert asked == [("TICSUSDT", "5m")] and sent[0][0] == 111 and not edited
        # переключение свечи — та же картинка меняется, настройка сигналов нет
        await main.on_chart_button(CB("ch:60m:TICS"))
        assert asked[-1] == ("TICSUSDT", "60m") and len(sent) == 1 and len(edited) == 1
        assert "• 60m •" in str(edited[0]) and main.settings["chart"] == "5m"
        for junk in ("ch:new:", "ch:7m:TICS", "ch:new:ti cs", "ch:x"):
            await main.on_chart_button(CB(junk))
        assert len(asked) == 2, "мусорная кнопка дошла до биржи"
        main.chart.fetch_candles = no_candles
        cb = CB("ch:new:TICS"); await main.on_chart_button(cb)
        assert "не получился" in cb.toast
    finally:
        main.chart.fetch_candles = no_candles


async def main_run():
    failed = []
    for fn in checks:
        name = fn.__name__.replace("test_", "")
        try:
            await fn()
            print("  ок   %s" % name)
        except Exception as e:
            failed.append((name, e))
            print("  СБОЙ %s: %r" % (name, e))
    if os.path.exists(STATE):
        os.remove(STATE)
    print()
    if failed:
        print("ПРОВАЛЕНО %d из %d" % (len(failed), len(checks)))
        return 1
    print("ВСЕ %d ПРОВЕРОК ПРОЙДЕНЫ" % len(checks))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_run()))
