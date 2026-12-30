import asyncio
import aiohttp
import re
from urllib.parse import quote
from aiogram import Bot, Dispatcher, types, F
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command, CommandObject
from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError
from aiohttp import web
import time
import json
import traceback
from collections import deque, Counter
from datetime import datetime, timezone
import os
import subprocess

import html
import chart
import coingecko
import halal
import storage
from memecoins import classify, MEME_PLATE_MARKERS

# ================= ЛОГИ =================

def log(msg, tag="INFO"):
    """Единая точка логирования: время UTC + тег, чтобы грепать по логам Render."""
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print("%s [%s] %s" % (stamp, tag, msg), flush=True)

# ================= НАСТРОЙКИ =================
# Токен — только из переменной окружения BOT_TOKEN. Старый токен лежал в коде
# в публичном репозитории, его нашли и рассылали спам от имени бота.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    log("нет BOT_TOKEN в окружении — бот запустить нельзя", "ERR")
    raise SystemExit(1)

# Версия кода. Видна в /start, /s и в логе при старте — чтобы сразу отвечать
# на вопрос «какой код реально крутится на этом сервисе».
# Поднимать вручную при заметных правках.
CODE_VERSION = "2026-12-30 chart-button"

# Render сам подставляет эти переменные в окружение сервиса.


def _git(*args):
    """Версия из git — на VPS нет переменных Render, а код лежит клоном репозитория."""
    try:
        out = subprocess.run(["git", "-C", os.path.dirname(os.path.abspath(__file__))] + list(args),
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


# SERVICE_NAME задаётся в службе systemd на VPS (deploy/mexcdump-bot.service).
RENDER_SERVICE = os.environ.get("RENDER_SERVICE_NAME", "") or os.environ.get("SERVICE_NAME", "")
RENDER_BRANCH = os.environ.get("RENDER_GIT_BRANCH", "") or _git("rev-parse", "--abbrev-ref", "HEAD")
RENDER_COMMIT = os.environ.get("RENDER_GIT_COMMIT", "")[:7] or _git("rev-parse", "--short=7", "HEAD")

STATE_FILE = os.environ.get("STATE_FILE", "filters_state.json")
EXCHANGE_INFO_URL = "https://api.mexc.com/api/v3/exchangeInfo"
KLINE_CONCURRENCY = 10   # сколько запросов свечей держать одновременно

settings = {
    "percent": 5.0,          # Порог падения в окне (%)
    "window_min": 15,        # Окно анализа (мин)
    "hour_percent": 10.0,    # Порог падения за 1 час (%)
    "check_interval": 30,    # Как часто проверять (сек)
    "min_volume": 100000,    # Мин. объем 24ч ($)
    "day_drop": 0.0,         # Порог падения за 24ч (%) (0 - выключено)
    "cooldown_min": 5,       # Минимальная пауза от спама (мин)
    "day3_min_drop": 0.0,    # МИН. порог падения за 3 дня (0 - выключено)
    "day3_drop": 0.0,        # МАКС. падение за 3 дня (0 - выключено)
    "week_min_drop": 0.0,    # МИН. порог падения за 7 дней (0 - выключено)
    "week_drop": 0.0,        # МАКС. падение за 7 дней (0 - выключено)
    "month_min_drop": 0.0,   # МИН. порог падения за 30 дней (0 - выключено)
    "month_drop": 0.0,       # МАКС. падение за 30 дней (0 - выключено)
    "chat_id": None,         # ID админа (куда пишутся логи и команды)
    "channel_id": None,      # ID или юзернейм канала для дублирования сигналов
    "skip_memes": True,      # Пропускать мемкоины
    "info_refresh_min": 60,  # Как часто обновлять exchangeInfo (мин)
    "use_coingecko": True,   # Брать мемкоины ещё и из категории meme-token
    "halal_check": True,     # Проверять монету в халяль-боте перед сигналом (если юзербот настроен)
    "chart": "5m",           # Свечи на картинке к сигналу: 1m/5m/15m/... или off
    "halal_only": False,     # Пропускать только подтверждённые халяль, неизвестные тоже отсеивать
    "cg_refresh_hours": 24   # Как часто обновлять список CoinGecko
}

price_history = {}
price_history_hour = {}
blacklist = set()          # ручной ЧС, базовые тикеры (BTC, а не BTCUSDT)
allowlist = set()          # ручные исключения из мем-фильтра
halal_ignore = set()       # монеты, которые ты вернул из ЧС после харам-вердикта
daily_memory = {}

symbol_meta = {}           # PAIR -> {base, plates, full_name, st, tradable}
meme_pairs = {}            # PAIR -> причина, по которой признан мемом
plate_counter = Counter()  # какие conceptPlates вообще встречаются
last_ticker = {}           # PAIR -> {price, vol}, нужен для диагностики /why
info_last_refresh = 0.0
info_last_error = ""
storage_source = "файл"    # откуда прочитано состояние — видно в /s
storage_error = ""
cg_symbols = {}            # ТИКЕР -> [названия мемов в CoinGecko]
cg_task = None             # фоновая загрузка CoinGecko (идёт минуты из-за лимитов)
cg_last_refresh = 0.0
cg_last_error = ""
updates_received = 0      # сколько апдейтов дошло от Telegram
last_update_at = 0.0

bot = Bot(token=BOT_TOKEN)
halal_checker = halal.HalalChecker(log)
dp = Dispatcher()

# ================= СОХРАНЕНИЕ СОСТОЯНИЯ =================
# На Render диск эфемерный: файл переживает рестарт процесса, но не редеплой.
# Постоянные правки списков делай в memecoins.py — он в git.

def apply_env_overrides():
    """CHAT_ID и CHANNEL_ID из окружения важнее файла: диск на Render
    эфемерный и при редеплое filters_state.json пропадает."""
    raw = os.environ.get("CHAT_ID", "").strip()
    if raw:
        try:
            settings["chat_id"] = int(raw)
            log("chat_id взят из переменной окружения: %s" % raw)
        except ValueError:
            log("CHAT_ID=%r не число — игнорирую" % raw, "ERR")
    raw = os.environ.get("CHANNEL_ID", "").strip()
    if raw:
        settings["channel_id"] = norm_channel(raw)
        log("channel_id взят из переменной окружения: %s" % settings["channel_id"])


def _read_file():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        log("%s не найден" % STATE_FILE)
    except Exception as e:
        log("не смог прочитать %s: %r" % (STATE_FILE, e), "ERR")
    return None


async def load_state():
    """Состояние берём из Upstash, если он настроен, иначе из файла.
    Файл остаётся запасным вариантом, если Redis недоступен."""
    global storage_source, storage_error

    data = None
    from_file = False
    if storage.is_configured():
        data, storage_error = await storage.load(log)
        if data is not None:
            storage_source = "Upstash"
        elif storage_error:
            log("Upstash недоступен — пробую локальный файл", "WARN")
            storage_source = "файл (Upstash с ошибкой)"
        else:
            storage_source = "Upstash"
    if data is None:
        data = _read_file()
        from_file = data is not None
        if from_file and storage_source == "файл":
            storage_source = "файл"

    if data is None:
        log("состояние пустое — стартую с чистыми списками")
        return

    blacklist.update(str(x).upper() for x in data.get("blacklist", []))
    allowlist.update(str(x).upper() for x in data.get("allowlist", []))
    for key in ("skip_memes", "use_coingecko"):
        if key in data:
            settings[key] = bool(data[key])
    if data.get("cg_names") or data.get("cg_symbols"):
        global cg_symbols, cg_last_refresh
        if isinstance(data.get("cg_names"), dict):
            cg_symbols = {str(k).upper(): list(v or []) for k, v in data["cg_names"].items()}
        else:
            # Старый формат — только тикеры. Сверка по названию заработает
            # после ближайшего обновления списка.
            cg_symbols = {str(k).upper(): [] for k in data["cg_symbols"]}
        cg_last_refresh = float(data.get("cg_last_refresh") or 0)
        log("CoinGecko: из кэша поднято %d тикеров (обновлялось %s)"
            % (len(cg_symbols), _ago(cg_last_refresh)))
    for key in ("chat_id", "channel_id"):
        if data.get(key):
            settings[key] = data[key]
    for key in ("day3_min_drop", "day3_drop"):
        if key in data:
            settings[key] = float(data[key])
    for key in ("halal_check", "halal_only"):
        if key in data:
            settings[key] = bool(data[key])
    halal_ignore.update(str(x).upper() for x in data.get("halal_ignore", []))
    saved = data.get("settings") or {}
    restored = 0
    for _, field, kind in SET_SPEC:
        if field not in saved:
            continue
        val = saved[field]
        try:
            if kind == "bool":
                settings[field] = bool(val)
            elif kind == "int":
                settings[field] = int(val)
            elif kind == "text":
                settings[field] = str(val) if val else None
            elif kind == "chart":
                if val not in chart.INTERVALS and val != "off":
                    raise ValueError(val)
                settings[field] = val
            else:
                settings[field] = float(val)
            restored += 1
        except (TypeError, ValueError):
            log("настройка %s в состоянии битая (%r) — оставляю по умолчанию" % (field, val), "WARN")
    if restored:
        log("пороги и режимы восстановлены: %d шт." % restored)
    halal_checker.import_cache(data.get("halal_cache"))
    log("состояние загружено из «%s»: ЧС=%d, allowlist=%d, skip_memes=%s"
        % (storage_source, len(blacklist), len(allowlist), settings["skip_memes"]))

    if from_file and storage.is_configured() and not storage_error:
        # Первый запуск с Upstash: переносим то, что накопилось в файле.
        log("переношу состояние из файла в Upstash")
        storage_error = await storage.save(_state_payload(), log)


def _state_payload():
    return {
        "blacklist": sorted(blacklist),
        "allowlist": sorted(allowlist),
        "skip_memes": settings["skip_memes"],
        "chat_id": settings["chat_id"],
        "channel_id": settings["channel_id"],
        "use_coingecko": settings["use_coingecko"],
        "day3_min_drop": settings["day3_min_drop"],
        "day3_drop": settings["day3_drop"],
        "cg_names": cg_symbols,
        "cg_last_refresh": cg_last_refresh,
        "halal_check": settings["halal_check"],
        "halal_only": settings["halal_only"],
        "halal_ignore": sorted(halal_ignore),
        "halal_cache": halal_checker.export_cache(),
        # Пороги и режимы целиком: иначе каждый перезапуск (на VPS — каждый коммит)
        # сбрасывал их к значениям по умолчанию.
        "settings": {field: settings[field] for _, field, _ in SET_SPEC},
    }


async def _save_remote(payload):
    global storage_error
    storage_error = await storage.save(payload, log)


def save_state():
    """Пишем в файл всегда, в Upstash — фоном, чтобы не тормозить команды."""
    payload = _state_payload()
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log("не смог сохранить %s: %r" % (STATE_FILE, e), "ERR")

    if storage.is_configured():
        try:
            asyncio.get_running_loop().create_task(_save_remote(payload))
        except RuntimeError:
            # Вне цикла событий (например, в тестах) — остаётся только файл.
            pass


TICKER_RE = re.compile(r"^[A-Z0-9]{1,20}$")

# Внешние боты для проверки монеты. Кнопка открывает бота со вписанным
# тикером (ссылка t.me/<бот>?text=<тикер>). Пустое значение в env убирает кнопку.
CHECK_BOTS = [
    (label, os.environ.get(env, default).strip().lstrip("@"))
    for label, env, default in (
        ("🕌 Проверка халяль", "CHECK_BOT_USERNAME", "CryptoGulfHalal_Bot"),
        ("📊 Проверка маркетов", "MARKETS_BOT_USERNAME", "SpreaderApp"),
    )
]


def alert_keyboard(base, in_blacklist=False):
    """Кнопки под сигналом: проверка во внешнем боте и ЧС.
    callback_data ЧС: 'bl:add:TICS' / 'bl:del:TICS'."""
    rows = []
    checks = [InlineKeyboardButton(text=label,
                                   url="https://t.me/%s?text=%s" % (bot_name, quote(base)))
              for label, bot_name in CHECK_BOTS if bot_name]
    if checks:
        rows.append(checks)
    rows.append([InlineKeyboardButton(text="📈 Chart", callback_data="ch:new:%s" % base)])
    if in_blacklist:
        rows.append([InlineKeyboardButton(text="✅ %s в ЧС · ↩️ вернуть" % base,
                                          callback_data="bl:del:%s" % base)])
    else:
        rows.append([InlineKeyboardButton(text="🚫 Добавить %s в ЧС" % base,
                                          callback_data="bl:add:%s" % base)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def halal_mode():
    if not settings["halal_check"]:
        return "выкл"
    return "ТОЛЬКО ХАЛЯЛЬ" if settings["halal_only"] else "ВКЛ (блок харам)"


def chart_keyboard(base, current):
    """Переключатель размера свечи под графиком: 'ch:15m:TICS'."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="• %s •" % tf if tf == current else tf,
                             callback_data="ch:%s:%s" % (tf, base))
        for tf in chart.INTERVALS]])


def note_manual_unblacklist(base):
    """Ты сам вернул монету из ЧС — если её туда отправил харам-вердикт,
    больше не блокируем её автоматически, иначе проверка будет воевать с тобой."""
    hit = halal_checker.cached(base)
    if hit and hit.get("status") == halal.HARAM:
        halal_ignore.add(base)
        log("%s вернули из ЧС вручную — халяль-проверка её больше не блокирует" % base, "HALAL")


def norm_base(arg):
    """'btc', 'BTCUSDT', ' btc ' -> 'BTC'"""
    coin = (arg or "").strip().upper()
    return coin[:-4] if coin.endswith("USDT") and len(coin) > 4 else coin

# ================= ДИАГНОСТИКА TELEGRAM =================
# Сигналы уходят через sendMessage, а команды приходят через getUpdates —
# это два независимых канала. Если бот сыплет сигналами, но молчит на команды,
# значит getUpdates ничего не приносит. Логи ниже показывают это прямо.

@dp.update.outer_middleware()
async def log_incoming(handler, event, data):
    global updates_received, last_update_at
    updates_received += 1
    last_update_at = time.time()

    msg = getattr(event, "message", None)
    if msg is not None and getattr(msg, "text", None):
        who = getattr(getattr(msg, "from_user", None), "id", "?")
        log("входящее от %s: %s" % (who, msg.text[:80]), "CMD")
    else:
        log("входящий апдейт #%d (%s)" % (updates_received, type(event).__name__), "CMD")
    return await handler(event, data)


@dp.errors()
async def on_handler_error(event: types.ErrorEvent):
    log("обработчик упал: %r" % event.exception, "ERR")
    traceback.print_exception(type(event.exception), event.exception,
                              event.exception.__traceback__)
    return True


# ================= TELEGRAM UI =================

@dp.callback_query(F.data.startswith("bl:"))
async def on_blacklist_button(cb: types.CallbackQuery):
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("add", "del"):
        return await cb.answer("Непонятная кнопка", show_alert=True)
    action, base = parts[1], parts[2].upper()
    if not TICKER_RE.match(base):
        return await cb.answer("Непонятный тикер", show_alert=True)

    # Кнопка ставится только в чат админа, но проверяем и здесь:
    # иначе её можно было бы нажать из пересланного сообщения.
    chat_id = getattr(getattr(cb.message, "chat", None), "id", None)
    if not settings["chat_id"] or chat_id != settings["chat_id"]:
        log("кнопка ЧС нажата не из чата админа (chat %s, user %s) — отказ"
            % (chat_id, getattr(cb.from_user, "id", "?")), "WARN")
        return await cb.answer("Менять ЧС можно только из чата админа", show_alert=True)

    if action == "add":
        blacklist.add(base)
        allowlist.discard(base)
        halal_ignore.discard(base)
        note = "🚫 %s добавлена в ЧС — сигналов по ней больше не будет" % base
    else:
        blacklist.discard(base)
        note_manual_unblacklist(base)
        note = "↩️ %s убрана из ЧС" % base
    save_state()
    log("кнопка: ЧС %s %s (всего %d)" % ("+=" if action == "add" else "-=", base,
                                          len(blacklist)), "CMD")

    try:
        await cb.message.edit_reply_markup(
            reply_markup=alert_keyboard(base, in_blacklist=(action == "add")))
    except Exception as e:
        # Например, сообщение слишком старое — ЧС всё равно уже изменён.
        log("не смог обновить кнопку под сигналом %s: %r" % (base, e), "WARN")
    await cb.answer(note)


@dp.callback_query(F.data.startswith("ch:"))
async def on_chart_button(cb: types.CallbackQuery):
    """'ch:new:TICS' — прислать свежий график, 'ch:15m:TICS' — сменить свечу на этом же."""
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or not TICKER_RE.match(parts[2]) or parts[1] not in ("new",) + chart.INTERVALS:
        return await cb.answer("Непонятная кнопка", show_alert=True)
    action, base = parts[1], parts[2]
    interval = chart_interval() if action == "new" else action
    png = await make_chart(base + "USDT", interval=interval)
    if not png:
        return await cb.answer("График не получился, попробуй ещё раз", show_alert=True)
    photo = types.BufferedInputFile(png, base + ".png")
    keyboard = chart_keyboard(base, interval)
    try:
        if action == "new":
            await bot.send_photo(cb.message.chat.id, photo, caption=base, reply_markup=keyboard)
        else:
            await cb.message.edit_media(types.InputMediaPhoto(media=photo, caption=base),
                                        reply_markup=keyboard)
    except Exception as e:
        log("кнопка графика %s %s: %r" % (base, action, e), "WARN")
        return await cb.answer("Telegram не принял картинку, попробуй ещё раз", show_alert=True)
    await cb.answer()


@dp.message(Command("start"))
async def start_cmd(message: types.Message):
    settings["chat_id"] = message.chat.id
    save_state()
    await message.answer(
        "🚀 <b>Бот-сканер MEXC запущен</b>\n"
        f"<code>{version_line()}</code>\n\n"
        f"📉 Порог окна: <b>{settings['percent']}%</b>\n"
        f"⏱ Порог за 1 час: <b>{settings['hour_percent']}%</b>\n"
        f"📅 Порог 24ч: <b>{fmt_min(settings['day_drop'])}</b>\n"
        f"📆 Мин. порог 3д: <b>{fmt_min(settings['day3_min_drop'])}</b>\n"
        f"📆 Мин. порог 7д: <b>{fmt_min(settings['week_min_drop'])}</b>\n"
        f"🗓 Мин. порог 30д: <b>{fmt_min(settings['month_min_drop'])}</b>\n"
        f"📆 Фильтр макс 3д: <b>{fmt_max(settings['day3_drop'])}</b>\n"
        f"📆 Фильтр макс 7д: <b>{fmt_max(settings['week_drop'])}</b>\n"
        f"🗓 Фильтр макс 30д: <b>{fmt_max(settings['month_drop'])}</b>\n"
        f"💰 Мин. объём: <b>{settings['min_volume']:,}$</b>\n"
        f"🎭 Мем-фильтр: <b>{'ВКЛ' if settings['skip_memes'] else 'выкл'}</b> (мемов в базе: {len(meme_pairs)})\n"
        f"🕌 Халяль: <b>{halal_mode()}</b>\n"
        f"📢 Канал: <b>{settings['channel_id'] or 'Не задан'}</b>\n\n"
        "⚙️ <b>Команды:</b>\n"
        "/p 5 — % падения в окне\n"
        "/ph 8 — % падения за 1 час\n"
        "/d 5 — мин. % падения за 24ч\n"
        "/d3min 8 — мин. % падения за 3 дня (0=выкл)\n"
        "/d3 40 — скрыть, если упала >40% за 3 дня (0=выкл)\n"
        "/wmin 10 — мин. % падения за 7 дней (0=выкл)\n"
        "/mmin 20 — мин. % падения за 30 дней (0=выкл)\n"
        "/w 30 — скрыть, если упала >30% за 7 дней (0=выкл)\n"
        "/m 50 — скрыть, если упала >50% за 30 дней (0=выкл)\n"
        "/t 10 — окно (мин)\n"
        "/v 200000 — объем $\n"
        "/b BTC — в ЧС\n"
        "/unb BTC — убрать из ЧС\n"
        "/bl — показать ЧС и исключения\n"
        "/memes on|off — фильтр мемкоинов\n"
        "/allow PEPE — считать монету НЕ мемом\n"
        "/plates — категории монет по данным MEXC\n"
        "/cg on|off|refresh — второй источник мемов (CoinGecko)\n"
        "/halal on|off|MBL — автопроверка халяльности перед сигналом\n"
        "/halal only — только халяль (неизвестные тоже отсеять), /halal all — обычный\n"
        "/chart 5m|15m|60m|off — график к сигналу, /chart BTC 15m — показать сейчас\n"
        "/why DOGE — почему монета проходит/не проходит\n"
        "/channel @имя_канала — куда дублировать сигналы (пусто = выкл)\n"
        "/set p=5 t=5 — менять несколько настроек разом\n"
        "/config — строка настроек для копирования\n"
        "/s — статус\n\n"
        "📋 <b>Скопировать текущие настройки</b>\n"
        "<i>нажми на строку, потом вставь и отправь — применятся все сразу:</i>\n"
        f"<code>{config_line()}</code>"
        , parse_mode="HTML")

@dp.message(Command("channel"))
async def set_channel(message: types.Message, command: CommandObject):
    if command.args:
        settings["channel_id"] = norm_channel(command.args)
        save_state()
        note = ""
        if settings["channel_id"] != command.args.strip():
            note = f"\n<i>Ссылку привёл к виду {settings['channel_id']} — Bot API понимает только @имя или числовой id.</i>"
        await message.answer(
            f"✅ Канал для сигналов установлен: <b>{settings['channel_id']}</b>{note}"
            "\n<i>Не забудь сделать бота администратором в этом канале!</i>",
            parse_mode="HTML")
    else:
        settings["channel_id"] = None
        save_state()
        await message.answer("✅ Дублирование в канал <b>ОТКЛЮЧЕНО</b>", parse_mode="HTML")

@dp.message(Command("p"))
async def set_percent(message: types.Message, command: CommandObject):
    try:
        val = float(command.args.replace(',', '.'))
        settings["percent"] = val
        save_state()
        await message.answer(f"✅ Порог падения: <b>{val}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /p 7.5")

@dp.message(Command("ph"))
async def set_hour_percent(message: types.Message, command: CommandObject):
    try:
        val = float(command.args.replace(',', '.'))
        settings["hour_percent"] = val
        save_state()
        await message.answer(f"✅ Порог падения за 1 час: <b>{val}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /ph 8")

@dp.message(Command("d"))
async def set_day_drop(message: types.Message, command: CommandObject):
    try:
        val = float(command.args.replace(',', '.'))
        settings["day_drop"] = -abs(val) if val != 0 else 0.0
        save_state()
        if val == 0:
            await message.answer(
                "✅ Фильтр 24ч <b>ВЫКЛЮЧЕН</b>\n"
                "<i>Теперь ловятся и ножи на монетах, которые за сутки в плюсе.</i>",
                parse_mode="HTML")
        else:
            await message.answer(f"✅ Фильтр 24ч: монета должна быть в минусе минимум на "
                                 f"<b>{settings['day_drop']}%</b> за 24ч", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /d 5 (для отключения введи /d 0)")

@dp.message(Command("d3min"))
async def set_day3_min_drop(message: types.Message, command: CommandObject):
    try:
        val = float(command.args.replace(',', '.'))
        settings["day3_min_drop"] = -abs(val) if val != 0 else 0.0
        save_state()
        if val == 0:
            await message.answer("✅ Мин. порог падения за 3 дня <b>ВЫКЛЮЧЕН</b>", parse_mode="HTML")
        else:
            await message.answer(f"✅ Порог за 3 дня: монета должна упасть минимум на "
                                 f"<b>{settings['day3_min_drop']}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /d3min 8 (для отключения введи /d3min 0)")


@dp.message(Command("d3"))
async def set_day3_drop(message: types.Message, command: CommandObject):
    try:
        val = abs(float(command.args.replace(',', '.')))
        settings["day3_drop"] = val
        save_state()
        if val == 0:
            await message.answer("✅ Макс. фильтр 3 дня <b>ВЫКЛЮЧЕН</b>", parse_mode="HTML")
        else:
            await message.answer(f"✅ Макс. фильтр 3 дня: скрывать монеты, упавшие больше чем на "
                                 f"<b>-{val}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /d3 40 (для отключения введи /d3 0)")


@dp.message(Command("wmin"))
async def set_week_min_drop(message: types.Message, command: CommandObject):
    try:
        val = float(command.args.replace(',', '.'))
        settings["week_min_drop"] = -abs(val) if val != 0 else 0.0
        save_state()
        if val == 0:
            await message.answer("✅ Мин. порог падения за 7 дней <b>ВЫКЛЮЧЕН</b>", parse_mode="HTML")
        else:
            await message.answer(f"✅ Порог за 7 дней: монета должна упасть минимум на <b>{settings['week_min_drop']}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /wmin 10")

@dp.message(Command("mmin"))
async def set_month_min_drop(message: types.Message, command: CommandObject):
    try:
        val = float(command.args.replace(',', '.'))
        settings["month_min_drop"] = -abs(val) if val != 0 else 0.0
        save_state()
        if val == 0:
            await message.answer("✅ Мин. порог падения за 30 дней <b>ВЫКЛЮЧЕН</b>", parse_mode="HTML")
        else:
            await message.answer(f"✅ Порог за 30 дней: монета должна упасть минимум на <b>{settings['month_min_drop']}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /mmin 20")

@dp.message(Command("w"))
async def set_week_drop(message: types.Message, command: CommandObject):
    try:
        val = abs(float(command.args.replace(',', '.')))
        settings["week_drop"] = val
        save_state()
        if val == 0:
            await message.answer("✅ Макс. фильтр 7 дней <b>ВЫКЛЮЧЕН</b>", parse_mode="HTML")
        else:
            await message.answer(f"✅ Макс. фильтр 7 дней: скрывать монеты, упавшие больше чем на <b>-{val}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /w 30 (для отключения введи /w 0)")

@dp.message(Command("m"))
async def set_month_drop(message: types.Message, command: CommandObject):
    try:
        val = abs(float(command.args.replace(',', '.')))
        settings["month_drop"] = val
        save_state()
        if val == 0:
            await message.answer("✅ Макс. фильтр 30 дней <b>ВЫКЛЮЧЕН</b>", parse_mode="HTML")
        else:
            await message.answer(f"✅ Макс. фильтр 30 дней: скрывать монеты, упавшие больше чем на <b>-{val}%</b>", parse_mode="HTML")
    except: await message.answer("❌ Ошибка. Пример: /m 50 (для отключения введи /m 0)")

@dp.message(Command("t"))
async def set_time(message: types.Message, command: CommandObject):
    if command.args and command.args.isdigit():
        settings["window_min"] = int(command.args)
        save_state()
        await message.answer(f"✅ Окно: <b>{command.args} мин</b>", parse_mode="HTML")

@dp.message(Command("v"))
async def set_volume(message: types.Message, command: CommandObject):
    if command.args and command.args.isdigit():
        settings["min_volume"] = int(command.args)
        save_state()
        await message.answer(f"✅ Объём: <b>{settings['min_volume']:,}$</b>", parse_mode="HTML")

def norm_channel(raw):
    """'https://t.me/name', 't.me/name', 'name' -> '@name'.
    Числовой id (-100...) и '@name' оставляем как есть: Bot API принимает
    только @username или числовой id, ссылка t.me даёт «chat not found»."""
    val = (raw or "").strip()
    if not val:
        return None
    low = val.lower()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/", "telegram.me/"):
        if low.startswith(prefix):
            val = val[len(prefix):]
            break
    val = val.split("?")[0].strip("/")
    if not val:
        return None
    if val.startswith("@") or val.lstrip("-").isdigit():
        return val
    return "@" + val


# Описание настроек для /set и для строки «скопировать настройки».
# вид: ключ -> (поле, тип). Типы:
#   pos  — положительное число (порог срабатывания, максимальные фильтры)
#   neg  — хранится отрицательным, вводится положительным, 0 = выкл
#   int  — целое
#   bool — on/off
#   text — строка
SET_SPEC = (
    ("p",       "percent",        "pos"),
    ("ph",      "hour_percent",   "pos"),
    ("t",       "window_min",     "int"),
    ("v",       "min_volume",     "int"),
    ("d",       "day_drop",       "neg"),
    ("d3min",   "day3_min_drop",  "neg"),
    ("d3",      "day3_drop",      "pos"),
    ("wmin",    "week_min_drop",  "neg"),
    ("w",       "week_drop",      "pos"),
    ("mmin",    "month_min_drop", "neg"),
    ("m",       "month_drop",     "pos"),
    ("memes",   "skip_memes",     "bool"),
    ("cg",      "use_coingecko",  "bool"),
    ("halal",   "halal_check",    "bool"),
    ("halalonly", "halal_only",   "bool"),
    ("chart",   "chart",          "chart"),
    ("channel", "channel_id",     "text"),
)
SET_BY_KEY = {k: (field, kind) for k, field, kind in SET_SPEC}
CHART_ALIASES = {"on": "5m", "вкл": "5m", "выкл": "off", "0": "off", "1h": "60m", "1ч": "60m",
                 "4ч": "4h", "1д": "1d", "1": "1m", "5": "5m", "15": "15m", "30": "30m", "60": "60m",
                 "1м": "1m", "5м": "5m", "15м": "15m", "30м": "30m", "60м": "60m"}


def _num(val):
    """5.0 -> '5', 7.5 -> '7.5' — чтобы строка настроек читалась."""
    return str(int(val)) if float(val) == int(val) else str(val)


def config_line():
    """Текущие настройки одной командой — для копирования одним касанием."""
    parts = []
    for key, field, kind in SET_SPEC:
        val = settings[field]
        if kind == "bool":
            parts.append("%s=%s" % (key, "on" if val else "off"))
        elif kind == "chart":
            parts.append("%s=%s" % (key, val))
        elif kind == "text":
            if val:
                parts.append("%s=%s" % (key, val))
        elif kind == "neg":
            parts.append("%s=%s" % (key, _num(abs(val))))
        elif kind == "int":
            parts.append("%s=%d" % (key, val))
        else:
            parts.append("%s=%s" % (key, _num(val)))
    return "/set " + " ".join(parts)


def apply_setting(key, raw):
    """Применяет одну пару ключ=значение. Возвращает (описание, ошибка)."""
    if key not in SET_BY_KEY:
        return None, "неизвестный параметр «%s»" % key
    field, kind = SET_BY_KEY[key]

    if kind == "bool":
        low = raw.lower()
        if low in ("on", "вкл", "1", "true", "да"):
            settings[field] = True
        elif low in ("off", "выкл", "0", "false", "нет"):
            settings[field] = False
        else:
            return None, "%s: нужно on или off, а не «%s»" % (key, raw)
        return "%s=%s" % (key, "on" if settings[field] else "off"), None

    if kind == "text":
        if raw.lower() in ("off", "выкл", "-", "нет"):
            settings[field] = None
            return "%s=выкл" % key, None
        settings[field] = norm_channel(raw)
        return "%s=%s" % (key, settings[field]), None

    if kind == "chart":
        val = CHART_ALIASES.get(raw.lower(), raw.lower())
        if val not in chart.INTERVALS and val != "off":
            return None, "%s: нужно %s или off, а не «%s»" % (key, "/".join(chart.INTERVALS), raw)
        settings[field] = val
        return "%s=%s" % (key, val), None

    try:
        val = float(raw.replace(",", "."))
    except ValueError:
        return None, "%s: «%s» не число" % (key, raw)

    if kind == "int":
        if val < 0:
            return None, "%s: не может быть отрицательным" % key
        settings[field] = int(val)
        return "%s=%d" % (key, settings[field]), None
    if kind == "neg":
        settings[field] = -abs(val) if val != 0 else 0.0
        return "%s=%s" % (key, _num(abs(val))), None
    settings[field] = abs(val)
    return "%s=%s" % (key, _num(settings[field])), None


def fmt_min(val):
    """Порог «минимум столько-то падения»: 0 означает выключено."""
    return "Выкл" if val == 0 else "%s%%" % val


def fmt_max(val):
    """'Выкл' или '-30.0%' — вынесено из f-строк ради Python < 3.12."""
    return "Выкл" if val == 0 else "-%s%%" % val


def version_line():
    """Короткая строка «что именно запущено»."""
    parts = [CODE_VERSION]
    if RENDER_SERVICE:
        parts.append("сервис %s" % RENDER_SERVICE)
    if RENDER_BRANCH:
        parts.append("ветка %s" % RENDER_BRANCH)
    if RENDER_COMMIT:
        parts.append("коммит %s" % RENDER_COMMIT)
    return " | ".join(parts)


def _ago(stamp):
    if not stamp:
        return "никогда"
    mins = int((time.time() - stamp) / 60)
    return "%d ч назад" % (mins // 60) if mins >= 120 else "%d мин назад" % mins


def info_age():
    if not info_last_refresh:
        return "ещё не обновлялось"
    return _ago(info_last_refresh)


@dp.message(Command("b"))
async def add_blacklist(message: types.Message, command: CommandObject):
    if not command.args:
        return await message.answer("❌ Пример: /b DOGE")
    base = norm_base(command.args)
    blacklist.add(base)
    allowlist.discard(base)
    halal_ignore.discard(base)
    save_state()
    log("ручной ЧС += %s (всего %d)" % (base, len(blacklist)), "CMD")
    await message.answer(f"🚫 <b>{base}</b> в ЧС", parse_mode="HTML")


@dp.message(Command("unb"))
async def del_blacklist(message: types.Message, command: CommandObject):
    if not command.args:
        return await message.answer("❌ Пример: /unb DOGE")
    base = norm_base(command.args)
    if base in blacklist:
        blacklist.discard(base)
        note_manual_unblacklist(base)
        save_state()
        log("ручной ЧС -= %s (всего %d)" % (base, len(blacklist)), "CMD")
        await message.answer(f"✅ <b>{base}</b> убрана из ЧС", parse_mode="HTML")
    else:
        await message.answer(f"ℹ️ <b>{base}</b> и так не в ЧС", parse_mode="HTML")


@dp.message(Command("bl"))
async def show_blacklist(message: types.Message):
    bl = ", ".join(sorted(blacklist)) or "пусто"
    al = ", ".join(sorted(allowlist)) or "пусто"
    await message.answer(
        f"🚫 <b>Ручной ЧС</b> ({len(blacklist)}):\n{bl[:1500]}\n\n"
        f"✅ <b>Исключения из мем-фильтра</b> ({len(allowlist)}):\n{al[:1500]}\n\n"
        f"🎭 Мемов по данным биржи и эвристикам: <b>{len(meme_pairs)}</b> (см. /plates)",
        parse_mode="HTML")


@dp.message(Command("memes"))
async def toggle_memes(message: types.Message, command: CommandObject):
    arg = (command.args or "").strip().lower()
    if arg in ("on", "вкл", "1"):
        settings["skip_memes"] = True
    elif arg in ("off", "выкл", "0"):
        settings["skip_memes"] = False
    else:
        return await message.answer(
            f"🎭 Мем-фильтр: <b>{'ВКЛ' if settings['skip_memes'] else 'выкл'}</b>\n"
            f"Мемов найдено: <b>{len(meme_pairs)}</b>\n"
            "Переключить: /memes on | /memes off", parse_mode="HTML")
    save_state()
    log("мем-фильтр -> %s" % settings["skip_memes"], "CMD")
    await message.answer(
        f"✅ Мем-фильтр <b>{'ВКЛЮЧЕН' if settings['skip_memes'] else 'ВЫКЛЮЧЕН'}</b> "
        f"(монет под фильтром: {len(meme_pairs)})", parse_mode="HTML")


@dp.message(Command("allow"))
async def allow_coin(message: types.Message, command: CommandObject):
    if not command.args:
        return await message.answer("❌ Пример: /allow PEPE — монета перестанет считаться мемом")
    base = norm_base(command.args)
    allowlist.add(base)
    blacklist.discard(base)
    meme_pairs.pop(base + "USDT", None)
    save_state()
    log("allowlist += %s" % base, "CMD")
    await message.answer(f"✅ <b>{base}</b> больше не считается мемом", parse_mode="HTML")


@dp.message(Command("unallow"))
async def unallow_coin(message: types.Message, command: CommandObject):
    if not command.args:
        return await message.answer("❌ Пример: /unallow PEPE")
    base = norm_base(command.args)
    allowlist.discard(base)
    save_state()
    await refresh_exchange_info(force=True)
    await message.answer(f"✅ <b>{base}</b> убрана из исключений", parse_mode="HTML")


@dp.message(Command("cg"))
async def toggle_cg(message: types.Message, command: CommandObject):
    arg = (command.args or "").strip().lower()
    if arg in ("on", "вкл", "1"):
        settings["use_coingecko"] = True
    elif arg in ("off", "выкл", "0"):
        settings["use_coingecko"] = False
    elif arg in ("refresh", "обнови"):
        await message.answer("⏳ Обновляю список CoinGecko… (из-за лимитов это до пары минут)")
        job = kick_coingecko(force=True)
        if job is None:
            return await message.answer("CoinGecko выключен — включи: /cg on")
        await job
        return await message.answer(
            f"✅ Тикеров из CoinGecko: <b>{len(cg_symbols)}</b>\n"
            f"Всего мемов: <b>{len(meme_pairs)}</b>\n"
            f"Ошибка: {cg_last_error or 'нет'}", parse_mode="HTML")
    else:
        return await message.answer(
            f"🦎 CoinGecko: <b>{'ВКЛ' if settings['use_coingecko'] else 'выкл'}</b>\n"
            f"Тикеров в списке: <b>{len(cg_symbols)}</b>\n"
            f"Обновлялось: {_ago(cg_last_refresh)}\n"
            f"Ошибка: {cg_last_error or 'нет'}\n\n"
            "/cg on | /cg off | /cg refresh", parse_mode="HTML")
    save_state()
    await refresh_exchange_info(force=True)
    await message.answer(
        f"✅ CoinGecko <b>{'ВКЛЮЧЕН' if settings['use_coingecko'] else 'ВЫКЛЮЧЕН'}</b>\n"
        f"Мемов теперь: <b>{len(meme_pairs)}</b>", parse_mode="HTML")


@dp.message(Command("halal"))
async def halal_cmd(message: types.Message, command: CommandObject):
    arg = (command.args or "").strip()
    low = arg.lower()
    if low in ("on", "вкл", "1"):
        settings["halal_check"] = True
        save_state()
    elif low in ("off", "выкл", "0"):
        # Без проверки режим «только халяль» отсеял бы вообще всё.
        settings["halal_check"] = False
        settings["halal_only"] = False
        save_state()
    elif low in ("only", "только"):
        settings["halal_check"] = True
        settings["halal_only"] = True
        save_state()
        log("режим «только халяль» включён", "CMD")
        warn = "" if halal_checker.ready else (
            "\n\n⚠️ Юзербот сейчас не подключён — пока это так, сигналов не будет вообще: "
            + html.escape(halal_checker.describe()))
        return await message.answer(
            "✅ <b>Только халяль</b>: сигналы приходят лишь по монетам с вердиктом "
            "مباح. Харам уходит в ЧС, «фатвы нет» и любые непроверенные молча "
            "отсеиваются.\nВернуть обычный режим: /halal all" + warn,
            parse_mode="HTML")
    elif low in ("all", "все", "всё"):
        settings["halal_only"] = False
        save_state()
        log("режим «только халяль» выключен", "CMD")
        return await message.answer(
            "✅ Обычный режим: харам блокируется, непроверенные приходят с пометкой.",
            parse_mode="HTML")
    elif arg:
        # Ручная проверка — удобно убедиться, что связка с ботом работает.
        base = norm_base(arg)
        if not TICKER_RE.match(base):
            return await message.answer("❌ Пример: /halal MBL")
        if not halal_checker.ready:
            return await message.answer(
                f"⚠️ Юзербот не подключён: {html.escape(halal_checker.describe())}",
                parse_mode="HTML")
        queue = " (сначала дождусь текущей проверки)" if halal_checker.busy else ""
        await message.answer(f"⏳ Спрашиваю @{halal.BOT} про <b>{base}</b>…{queue}",
                             parse_mode="HTML")
        v = await halal_checker.check(base, fresh=True)
        save_state()
        verdict = {halal.HARAM: "❌ харам (غير مباح) — сигналы по ней будут блокироваться",
                   halal.HALAL: "✅ халяль (مباح)"}.get(
                       v["status"], "❓ не проверено: " + (v.get("note") or "нет ответа"))
        return await message.answer(
            f"🕌 <b>{base}</b>: {html.escape(verdict)}\n"
            + (f"🔗 {html.escape(v['link'])}\n" if v.get("link") else "")
            + (f"📚 {html.escape(v['source'])}" if v.get("source") else ""),
            parse_mode="HTML", disable_web_page_preview=True)

    await message.answer(
        f"🕌 <b>Халяль-проверка</b>: {halal_mode()}\n"
        f"Юзербот: {html.escape(halal_checker.describe())}\n"
        f"Возвращены вручную: {', '.join(sorted(halal_ignore)) or 'нет'}\n\n"
        "/halal only — только халяль, неизвестные тоже отсеивать\n"
        "/halal all — обычный режим (блок только харам)\n"
        "/halal on | /halal off — включить/выключить проверку\n"
        "/halal MBL — проверить монету прямо сейчас",
        parse_mode="HTML")


@dp.message(Command("chart"))
async def chart_cmd(message: types.Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg:
        done, _ = apply_setting("chart", arg)
        if done:
            save_state()
        else:
            # не интервал — значит монета (и, может быть, свеча): /chart BTC 15m.
            # Настройку сигналов это не меняет.
            coin, _, tf = arg.partition(" ")
            base = norm_base(coin)
            tf = CHART_ALIASES.get(tf.strip().lower(), tf.strip().lower())
            if not TICKER_RE.match(base) or (tf and tf not in chart.INTERVALS):
                return await message.answer(
                    "❌ Примеры: /chart 15m, /chart BTC, /chart BTC 15m\n"
                    "Свечи: " + ", ".join(chart.INTERVALS))
            tf = tf or chart_interval()
            png = await make_chart(base + "USDT", interval=tf)
            if not png:
                return await message.answer(f"⚠️ Нет графика для {base} — проверь тикер (подробности в логе)")
            return await message.answer_photo(types.BufferedInputFile(png, base + ".png"),
                                              caption=base, reply_markup=chart_keyboard(base, tf))
    now_tf = settings["chart"]
    await message.answer(
        f"🖼 <b>График к сигналу</b>: {'выкл' if now_tf == 'off' else 'свечи ' + now_tf}\n\n"
        f"/chart {' | '.join(chart.INTERVALS)} — размер свечи в сигналах\n"
        "/chart BTC 15m — график монеты с нужной свечой\n"
        "/chart off — без картинки\n"
        "/chart BTC — показать график монеты сейчас", parse_mode="HTML")


@dp.message(Command("plates"))
async def show_plates(message: types.Message):
    if not plate_counter:
        return await message.answer(
            f"⚠️ Данные exchangeInfo ещё не загружены.\nОшибка: {info_last_error or 'нет'}")
    matched = sorted(p for p in plate_counter if any(m in p.lower() for m in MEME_PLATE_MARKERS))
    top = "\n".join(f"{n:>5} — {p}" for p, n in plate_counter.most_common(25))
    await message.answer(
        f"📚 <b>Категории MEXC</b> (обновлено {info_age()})\n"
        f"<pre>{top}</pre>\n"
        f"🎭 Распознано как мем-зона: <b>{', '.join(matched) or 'НИЧЕГО'}</b>\n"
        f"Всего мемов: <b>{len(meme_pairs)}</b>",
        parse_mode="HTML")


@dp.message(Command("why"))
async def why_coin(message: types.Message, command: CommandObject):
    if not command.args:
        return await message.answer("❌ Пример: /why DOGE")
    base = norm_base(command.args)
    pair = base + "USDT"
    meta = symbol_meta.get(pair)
    tick = last_ticker.get(pair)

    lines = [f"🔍 <b>{pair}</b>"]
    if meta:
        lines.append(f"📛 Название: {meta['full_name'] or '—'}")
        lines.append(f"🏷 Плашки: {', '.join(meta['plates']) or 'нет'}")
        lines.append(f"⚠️ ST: {'да' if meta['st'] else 'нет'}")
        lines.append(f"💱 Торгуется: {'да' if meta['tradable'] else 'НЕТ'}")
    else:
        lines.append("❓ Пары нет в exchangeInfo (не листингована или кэш не загружен)")

    is_meme, reason = classify(
        base,
        meta["full_name"] if meta else None,
        meta["plates"] if meta else None,
        allowlist,
        cg_symbols)
    lines.append(f"🎭 Мем: <b>{'ДА' if is_meme else 'нет'}</b> (причина: {reason})")
    lines.append(f"🚫 В ручном ЧС: {'да' if base in blacklist else 'нет'}")
    hv = halal_checker.cached(base)
    if base in halal_ignore:
        lines.append("🕌 Халяль: не проверяется (возвращена вручную)")
    elif hv:
        lines.append("🕌 Халяль (кэш): %s" % html.escape(
            {halal.HARAM: "харам", halal.HALAL: "халяль"}.get(hv["status"], "не проверено")))
    lines.append(f"✅ В исключениях: {'да' if base in allowlist else 'нет'}")
    if tick:
        lines.append(f"💰 Объём 24ч: {int(tick['vol']):,}$ (мин. {settings['min_volume']:,}$)")
        lines.append(f"💵 Цена: {tick['price']}")
    else:
        lines.append("💰 В последнем скане не встречалась")

    if base in blacklist:
        verdict = "ПРОПУСКАЕТСЯ — ручной ЧС"
    elif meta and not meta["tradable"]:
        verdict = "ПРОПУСКАЕТСЯ — не торгуется"
    elif settings["skip_memes"] and is_meme:
        verdict = "ПРОПУСКАЕТСЯ — мемкоин (%s)" % reason
    elif tick and tick["vol"] < settings["min_volume"]:
        verdict = "ПРОПУСКАЕТСЯ — объём ниже минимума"
    else:
        verdict = "СКАНИРУЕТСЯ"
    lines.append(f"\n📌 Итог: <b>{verdict}</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")

@dp.message(Command("set"))
async def set_bulk(message: types.Message, command: CommandObject):
    if not command.args:
        return await message.answer(
            "⚙️ <b>Все настройки одной командой</b>\n"
            "Нажми на строку ниже — она скопируется, потом вставь и отправь:\n\n"
            f"<code>{config_line()}</code>\n\n"
            "Можно менять и по одному: <code>/set p=5 t=5</code>",
            parse_mode="HTML")

    was_cg = settings["use_coingecko"]
    was_memes = settings["skip_memes"]
    applied, errors = [], []

    for token in command.args.split():
        if "=" not in token:
            errors.append("«%s» — нужно в виде ключ=значение" % token)
            continue
        key, _, raw = token.partition("=")
        done, err = apply_setting(key.strip().lstrip("/").lower(), raw.strip())
        (applied if done else errors).append(done or err)

    if applied:
        save_state()
        log("массовая настройка: %s" % ", ".join(applied), "CMD")

    text = ""
    if applied:
        text += "✅ <b>Применено (%d):</b>\n<code>%s</code>\n" % (
            len(applied), "  ".join(applied))
    if errors:
        text += "\n⚠️ <b>Пропущено (%d):</b>\n%s\n" % (
            len(errors), "\n".join("• " + e for e in errors))
    if not applied and not errors:
        text = "Нечего применять."
    await message.answer(text, parse_mode="HTML")

    if applied and settings["skip_memes"] != was_memes:
        await refresh_exchange_info(force=True)
    if applied and settings["use_coingecko"] != was_cg:
        if settings["use_coingecko"] and not cg_symbols:
            # Список пуст — тянем в фоне, чтобы не держать ответ команды.
            kick_coingecko(force=True)
        else:
            await refresh_exchange_info(force=True)


@dp.message(Command("config"))
async def show_config(message: types.Message):
    await message.answer(
        "📋 <b>Текущие настройки</b>\n"
        "Нажми, чтобы скопировать, потом вставь и отправь — применятся разом:\n\n"
        f"<code>{config_line()}</code>",
        parse_mode="HTML")


@dp.message(Command("s"))
async def status_cmd(message: types.Message):
    await message.answer(
        "📊 <b>Статус</b>\n"
        f"📉 Окно: {settings['percent']}% ({settings['window_min']}м)\n"
        f"⏱ За 1 час: {settings['hour_percent']}%\n"
        f"📅 24ч (мин): {fmt_min(settings['day_drop'])}\n"
        f"📆 3 дня (мин): {fmt_min(settings['day3_min_drop'])}\n"
        f"📆 3 дня (макс): {fmt_max(settings['day3_drop'])}\n"
        f"📆 7 дней (мин): {fmt_min(settings['week_min_drop'])}\n"
        f"🗓 30 дней (мин): {fmt_min(settings['month_min_drop'])}\n"
        f"📆 7 дней (макс): {fmt_max(settings['week_drop'])}\n"
        f"🗓 30 дней (макс): {fmt_max(settings['month_drop'])}\n"
        f"💰 Объём: {settings['min_volume']:,}$\n"
        f"📢 Канал: {settings['channel_id'] or 'Не задан'}\n"
        f"🛑 В памяти дампов: {len(daily_memory)}\n\n"
        f"🎭 Мем-фильтр: {'ВКЛ' if settings['skip_memes'] else 'выкл'}\n"
        f"🚫 Мемов найдено: {len(meme_pairs)}\n"
        f"🕌 Халяль-проверка: {halal_mode()}, "
        f"{html.escape(halal_checker.describe())}\n"
        f"🦎 CoinGecko: {'ВКЛ' if settings['use_coingecko'] else 'выкл'}, "
        f"тикеров {len(cg_symbols)}, {_ago(cg_last_refresh)}\n"
        f"📚 Пар в exchangeInfo: {len(symbol_meta)}\n"
        f"🕒 Обновлено: {info_age()}\n"
        f"❗ Ошибка API: {info_last_error or 'нет'}\n"
        f"🛠 Ручной ЧС: {len(blacklist)} | Исключения: {len(allowlist)}\n"
        f"🧩 Версия: {version_line()}\n"
        f"📨 Апдейтов от Telegram: {updates_received} (последний {_ago(last_update_at)})\n"
        f"💾 Хранилище: {storage.describe()}\n"
        f"📥 Прочитано из: {storage_source}\n"
        f"❗ Ошибка хранилища: {storage_error or 'нет'}"
        , parse_mode="HTML")

# ================= API & LOGIC =================

async def fetch_prices():
    url = "https://api.mexc.com/api/v3/ticker/24hr"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=10) as response:
                if response.status == 200: return await response.json()
    except Exception as e:
        log("ошибка /ticker/24hr: %r" % e, "ERR")
    return []

# Функция для запроса свечей (7 и 30 дней)
async def get_long_term_changes(symbol, current_price):
    url = f"https://api.mexc.com/api/v3/klines?symbol={symbol}&interval=1d&limit=31"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=5) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if not data: return 0.0, 0.0, 0.0
                    # Если монета новая, берем самую старую доступную свечу
                    idx_3 = -4 if len(data) >= 4 else 0
                    idx_7 = -8 if len(data) >= 8 else 0
                    idx_30 = -31 if len(data) >= 31 else 0
                    p_3 = float(data[idx_3][1])   # Цена открытия 3 дня назад
                    p_7 = float(data[idx_7][1])   # Цена открытия 7 дней назад
                    p_30 = float(data[idx_30][1]) # Цена открытия 30 дней назад
                    c_3 = ((current_price - p_3) / p_3) * 100
                    c_7 = ((current_price - p_7) / p_7) * 100
                    c_30 = ((current_price - p_30) / p_30) * 100
                    return c_3, c_7, c_30
    except:
        pass
    return 0.0, 0.0, 0.0

def kick_coingecko(force=False):
    """Запускает обновление CoinGecko фоном, если пора. Сканирование не ждёт:
    из-за лимитов бесплатного API загрузка идёт минуты."""
    global cg_task
    if cg_task is not None and not cg_task.done():
        return cg_task
    if not settings["use_coingecko"]:
        return None
    if not force and (time.time() - cg_last_refresh) < settings["cg_refresh_hours"] * 3600:
        return None
    cg_task = asyncio.create_task(_coingecko_job())
    return cg_task


async def _coingecko_job():
    try:
        if await refresh_coingecko(force=True):
            await refresh_exchange_info(force=True)
    except Exception as e:
        log("фоновое обновление CoinGecko упало: %r" % e, "ERR")


async def refresh_coingecko(force=False):
    """Раз в сутки тянет категорию meme-token. Возвращает True, если список
    изменился и монеты надо переклассифицировать."""
    global cg_symbols, cg_last_refresh, cg_last_error

    if not settings["use_coingecko"]:
        return False
    if not force and (time.time() - cg_last_refresh) < settings["cg_refresh_hours"] * 3600:
        return False

    symbols, err = await coingecko.fetch_meme_symbols(log)
    cg_last_error = err

    if not symbols:
        # Ничего не пришло — оставляем прошлый список, иначе мем-фильтр
        # молча похудеет на тысячу тикеров.
        log("CoinGecko: список не обновлён, работаю на прежнем (%d тикеров)"
            % len(cg_symbols), "WARN")
        return False

    added = len(set(symbols) - set(cg_symbols))
    removed = len(set(cg_symbols) - set(symbols))
    # Новые названия тоже повод переклассифицировать: старый кэш был без них.
    changed = bool(added or removed) or any(symbols[k] != cg_symbols.get(k) for k in symbols)
    cg_symbols = symbols
    cg_last_refresh = time.time()
    if changed:
        log("CoinGecko: список обновлён — стало %d тикеров (+%d, -%d)"
            % (len(cg_symbols), added, removed))
        save_state()
    return changed


async def refresh_exchange_info(force=False):
    """Тянет метаданные символов у MEXC: категории (conceptPlates), полное имя,
    метку ST и флаг торгуемости. При ошибке остаётся на прошлом кэше."""
    global info_last_refresh, info_last_error

    if not force and (time.time() - info_last_refresh) < settings["info_refresh_min"] * 60:
        return

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(EXCHANGE_INFO_URL, timeout=30) as resp:
                if resp.status != 200:
                    info_last_error = "HTTP %s" % resp.status
                    log("exchangeInfo вернул HTTP %s — работаю на старом кэше (%d пар)"
                        % (resp.status, len(symbol_meta)), "ERR")
                    return
                data = await resp.json()
    except Exception as e:
        info_last_error = repr(e)
        log("exchangeInfo недоступен: %r — работаю на старом кэше (%d пар)"
            % (e, len(symbol_meta)), "ERR")
        return

    symbols = data.get("symbols") or []
    if not symbols:
        info_last_error = "пустой список symbols"
        log("exchangeInfo вернул пустой список symbols — кэш не трогаю", "ERR")
        return

    meta, memes = {}, {}
    plates_cnt, status_cnt, reasons, bad = Counter(), Counter(), Counter(), 0
    for s in symbols:
        try:
            if s.get("quoteAsset") != "USDT":
                continue
            pair = s["symbol"]
            base = (s.get("baseAsset") or pair[:-4]).upper()
            plates = [p for p in (s.get("conceptPlates") or []) if p]
            full_name = s.get("fullName") or ""

            status_cnt[str(s.get("status"))] += 1
            for p in plates:
                plates_cnt[p] += 1
            if not plates:
                plates_cnt["<без плашки>"] += 1

            meta[pair] = {
                "base": base,
                "plates": plates,
                "full_name": full_name,
                "st": bool(s.get("st")),
                "tradable": bool(s.get("isSpotTradingAllowed", True)),
            }
            is_meme, reason = classify(base, full_name, plates, allowlist, cg_symbols)
            if is_meme:
                memes[pair] = reason
                reasons[reason.split(":")[0]] += 1
        except Exception as e:
            bad += 1
            log("не разобрал символ %r: %r" % (s.get("symbol"), e), "ERR")

    if not meta and symbol_meta:
        # Ответ разобрался, но USDT-пар в нём нет — скорее всего изменился формат.
        # Затирать рабочий кэш нельзя: молча отключится мем-фильтр.
        info_last_error = "ни одной USDT-пары в ответе"
        log("exchangeInfo: разобрано 0 USDT-пар при %d символах в ответе — "
            "кэш (%d пар) сохранён. Похоже, изменился формат ответа MEXC."
            % (len(symbols), len(symbol_meta)), "ERR")
        return

    symbol_meta.clear()
    symbol_meta.update(meta)
    meme_pairs.clear()
    meme_pairs.update(memes)
    plate_counter.clear()
    plate_counter.update(plates_cnt)
    info_last_refresh = time.time()
    info_last_error = ""

    log("USDT-пар %d, мемов %d, битых символов %d" % (len(meta), len(memes), bad))
    log("статусы symbol.status: %s"
        % ", ".join("%s=%d" % kv for kv in status_cnt.most_common()), "PLATES")
    log("категории (топ-40): %s"
        % ", ".join("%s=%d" % kv for kv in plates_cnt.most_common(40)), "PLATES")

    matched = sorted(p for p in plates_cnt if any(m in p.lower() for m in MEME_PLATE_MARKERS))
    if matched:
        log("мем-зона распознана по плашкам: %s" % ", ".join(matched), "MEME")
    else:
        log("мем-плашка в conceptPlates НЕ найдена. Работают только статический список "
            "и эвристики. Посмотри строку [PLATES] выше и добавь нужный слаг в "
            "MEME_PLATE_MARKERS в memecoins.py", "WARN")

    log("причины срабатывания: %s"
        % (", ".join("%s=%d" % kv for kv in reasons.most_common()) or "нет"), "MEME")
    sample = ", ".join("%s(%s)" % (p[:-4], r) for p, r in sorted(memes.items())[:40])
    log("примеры мемов: %s" % (sample or "нет"), "MEME")

    # Монеты, которые биржа мемами НЕ помечала: только они могут быть
    # ложным срабатыванием, поэтому печатаем их полностью.
    guessed = sorted("%s(%s)" % (pr[:-4], rs) for pr, rs in memes.items()
                     if not rs.startswith("plate:"))
    if guessed:
        shown = guessed[:60]
        tail = " …и ещё %d" % (len(guessed) - len(shown)) if len(guessed) > len(shown) else ""
        log("не по плашке биржи (%d): %s%s — лишнее убирается командой /allow ТИКЕР"
            % (len(guessed), ", ".join(shown), tail), "CHECK")


def chart_interval():
    """Размер свечи из настроек; при выключенных картинках — 5m для ручных запросов."""
    return settings["chart"] if settings["chart"] != "off" else "5m"


async def make_chart(pair, peak=None, price=None, interval=None):
    """PNG с графиком или None. Никогда не бросает: из-за картинки сигнал теряться не должен."""
    interval = interval or chart_interval()
    try:
        candles = await chart.fetch_candles(pair, interval)
        # Рисование — в отдельном потоке, чтобы не задерживать команды и сканирование.
        return await asyncio.to_thread(chart.render, pair, interval, candles, peak, price)
    except Exception as e:
        log("график %s не получился: %r" % (pair, e), "WARN")
        return None


async def send_alert(chat, text, photo=None, keyboard=None):
    """Сигнал одним сообщением: картинка с подписью, а если с ней не вышло — просто текст.
    Возвращает file_id картинки, чтобы не загружать её второй раз для канала."""
    if photo:
        try:
            sent = await bot.send_photo(chat, photo, caption=text, parse_mode="HTML",
                                        reply_markup=keyboard)
            return sent.photo[-1].file_id if sent and sent.photo else None
        except Exception as e:
            log("картинка в %s не ушла: %r — шлю текстом" % (chat, e), "WARN")
    await bot.send_message(chat, text, parse_mode="HTML", reply_markup=keyboard)
    return None


async def process_candidates(candidates, stats, now):
    """Догружает 7/30-дневную историю параллельно, фильтрует и рассылает сигналы."""
    if not candidates:
        return
    stats["кандидаты"] += len(candidates)

    sem = asyncio.Semaphore(KLINE_CONCURRENCY)

    async def fetch(cand):
        async with sem:
            return await get_long_term_changes(cand["pair"], cand["max_p"])

    started = time.time()
    results = await asyncio.gather(*(fetch(c) for c in candidates),
                                   return_exceptions=True)
    if len(candidates) > 1:
        log("свечей запрошено %d за %.1f с (параллельно, до %d разом)"
            % (len(candidates), time.time() - started, KLINE_CONCURRENCY), "DEBUG")

    for cand, res in zip(candidates, results):
        pair = cand["pair"]
        if isinstance(res, Exception):
            log("свечи для %s не пришли: %r — считаю 3д/7д/30д нулями" % (pair, res), "ERR")
            ch_3, ch_7, ch_30 = 0.0, 0.0, 0.0
        else:
            ch_3, ch_7, ch_30 = res

        if settings["day3_min_drop"] != 0 and ch_3 > settings["day3_min_drop"]:
            stats["отсев_3д"] += 1
            continue  # Упала недостаточно за 3 дня
        if settings["day3_drop"] > 0 and ch_3 < -settings["day3_drop"]:
            stats["отсев_3д"] += 1
            continue  # Упала слишком сильно за 3 дня (отсев)
        if settings["week_min_drop"] != 0 and ch_7 > settings["week_min_drop"]:
            stats["отсев_7д"] += 1
            continue  # Упала недостаточно за неделю
        if settings["month_min_drop"] != 0 and ch_30 > settings["month_min_drop"]:
            stats["отсев_30д"] += 1
            continue  # Упала недостаточно за месяц
        if settings["week_drop"] > 0 and ch_7 < -settings["week_drop"]:
            stats["отсев_7д"] += 1
            continue  # Упала слишком сильно за неделю (отсев)
        if settings["month_drop"] > 0 and ch_30 < -settings["month_drop"]:
            stats["отсев_30д"] += 1
            continue  # Упала слишком сильно за месяц

        base_coin = pair[:-4]
        halal_line = ""
        if settings["halal_check"] and halal_checker.is_configured():
            if base_coin in halal_ignore:
                halal_line = "🕌 Халяль: не проверяется — ты вернул монету из ЧС вручную\n"
            else:
                verdict = await halal_checker.check(base_coin)
                if verdict["status"] == halal.HARAM:
                    blacklist.add(base_coin)
                    save_state()
                    stats["харам"] += 1
                    log("ХАРАМ %s: сигнал не отправлен, монета в ЧС (%s)"
                        % (base_coin, verdict.get("link") or "без ссылки"), "HALAL")
                    continue
                if verdict["status"] == halal.HALAL:
                    halal_line = "🕌 Халяль: <b>مباح ✅</b>\n"
                elif settings["halal_only"]:
                    # Режим «только халяль»: неподтверждённые не шлём, но и в ЧС
                    # не кладём — фатва может появиться позже.
                    stats["не_халяль"] += 1
                    log("пропущен %s: не подтверждён как халяль (%s)"
                        % (base_coin, verdict.get("note") or "нет ответа"), "HALAL")
                    continue
                else:
                    halal_line = "🕌 Халяль: не проверено (%s)\n" % html.escape(
                        verdict.get("note") or "нет ответа")
        elif settings["halal_check"] and settings["halal_only"]:
            stats["не_халяль"] += 1
            log("пропущен %s: режим «только халяль», а проверка на этом сервисе "
                "не настроена (нет TG_SESSION)" % base_coin, "WARN")
            continue
        elif settings["halal_check"]:
            # Проверка включена, но на этом сервисе нет ключей юзербота. Молча
            # пропускать нельзя: так сигнал без проверки неотличим от проверенного.
            where = (" на сервисе %s" % RENDER_SERVICE) if RENDER_SERVICE else ""
            halal_line = "🕌 Халяль: проверка не настроена%s (нет TG_SESSION)\n" % html.escape(where)

        price = cand["price"]
        daily_memory[pair] = {
            "time": daily_memory[pair]["time"] if pair in daily_memory else now,
            "price": price,
            "last_msg": now,
        }

        label = "🔥 <b>ПОВТОРНЫЙ ДАМП (x2)</b>\n" if cand["is_repeat"] else ""
        if cand["window_trigger"] and cand["hour_trigger"]:
            trigger_label = "⚡ Триггер: окно + 1 час\n"
        elif cand["hour_trigger"]:
            trigger_label = "⚡ Триггер: падение за 1 час\n"
        else:
            trigger_label = "⚡ Триггер: окно\n"

        drop, hour_drop = cand["drop"], cand["hour_drop"]
        ch_24, vol, max_p = cand["ch_24"], cand["vol"], cand["max_p"]

        alert_text = (
            f"🚨 <b>ДАМП: <code>{base_coin}</code></b>\n{label}{trigger_label}"
            f"📉 В окне: <b>-{drop:.2f}%</b>\n"
            f"⏱ За 1 час: <b>-{hour_drop:.2f}%</b>\n"
            f"📊 За 24 часа: <b>{ch_24:.2f}%</b>\n"
            f"📆 За 3 дня (до дампа): <b>{ch_3:.2f}%</b>\n"
            f"📆 За 7 дней (до дампа): <b>{ch_7:.2f}%</b>\n"
            f"🗓 За 30 дней (до дампа): <b>{ch_30:.2f}%</b>\n"
            f"💵 Было (пик): <code>{max_p}</code>\n"
            f"💸 Стало (тек): <code>{price}</code>\n"
            f"💰 Объём: <b>{int(vol):,}$</b>"
        )
        if halal_line:
            alert_text += "\n" + halal_line.rstrip("\n")

        stats["сигналы"] += 1
        log("СИГНАЛ %s: окно -%.2f%%, час -%.2f%%, 24ч %.2f%%, объём %d$"
            % (base_coin, drop, hour_drop, ch_24, int(vol)), "ALERT")
        png = await make_chart(pair, max_p, price) if settings["chart"] != "off" else None
        photo = types.BufferedInputFile(png, base_coin + ".png") if png else None
        try:
            file_id = await send_alert(settings["chat_id"], alert_text, photo,
                                       alert_keyboard(base_coin))
            photo = file_id or photo
        except Exception as e:
            log("не отправилось админу: %r" % e, "ERR")

        if settings["channel_id"]:
            try:
                await send_alert(settings["channel_id"], alert_text, photo)
            except Exception as e:
                log("не отправилось в канал %s: %r" % (settings["channel_id"], e), "ERR")


async def parser_task():
    log("--- Фоновый парсер запущен ---")
    while True:
        try:
            if settings["chat_id"]:
                kick_coingecko()
                await refresh_exchange_info()
                data = await fetch_prices()
                if not data:
                    log("пустой ответ /ticker/24hr — пропускаю цикл", "ERR")
                now = time.time()
                stats = Counter()
                candidates = []
                max_pts = int((settings["window_min"] * 60) / settings["check_interval"])
                max_pts_hour = max(1, int(3600 / settings["check_interval"]))
                cooldown_sec = settings["cooldown_min"] * 60

                for item in data:
                    pair = item['symbol']
                    stats["всего"] += 1
                    if not pair.endswith("USDT"):
                        continue
                    stats["usdt"] += 1
                    base = pair[:-4]

                    # Цену и объём читаем до фильтров: даже отсеянная монета
                    # должна быть видна в /why с актуальными цифрами.
                    try:
                        vol = float(item['quoteVolume'])
                        price = float(item['lastPrice'])
                        ch_24 = float(item['priceChangePercent']) * 100
                    except Exception:
                        stats["битые"] += 1
                        continue
                    last_ticker[pair] = {"price": price, "vol": vol}

                    if pair in blacklist or base in blacklist:
                        stats["ручной_чс"] += 1
                        continue

                    meta = symbol_meta.get(pair)
                    if meta and not meta["tradable"]:
                        stats["неторгуемые"] += 1
                        continue
                    if settings["skip_memes"]:
                        reason = meme_pairs.get(pair)
                        if reason is None and meta is None:
                            # пары нет в exchangeInfo — классифицируем по тикеру
                            is_meme, r = classify(base, allowlist=allowlist,
                                                  cg_symbols=cg_symbols)
                            if is_meme:
                                reason = meme_pairs[pair] = r + "|нет-в-exchangeInfo"
                                log("мем без метаданных: %s (%s)" % (base, r), "MEME")
                        if reason:
                            stats["мемы"] += 1
                            continue

                    if vol < settings["min_volume"]:
                        stats["объём_мал"] += 1
                        continue
                    stats["анализ"] += 1
                    if meta and meta["st"]:
                        stats["st_в_анализе"] += 1

                    if pair not in price_history or price_history[pair].maxlen != max_pts:
                        price_history[pair] = deque(maxlen=max_pts)
                    if pair not in price_history_hour or price_history_hour[pair].maxlen != max_pts_hour:
                        price_history_hour[pair] = deque(maxlen=max_pts_hour)

                    history = price_history[pair]
                    history_hour = price_history_hour[pair]

                    drop = 0.0
                    if len(history) > 0:
                        max_p = max(history)
                        drop = ((max_p - price) / max_p) * 100
                    else:
                        max_p = price

                    hour_drop = 0.0
                    if len(history_hour) > 0:
                        max_p_hour = max(history_hour)
                        hour_drop = ((max_p_hour - price) / max_p_hour) * 100

                    # Очистка старой памяти (старше 24ч)
                    if pair in daily_memory and (now - daily_memory[pair]["time"]) >= 86400:
                        del daily_memory[pair]

                    window_trigger = drop >= settings["percent"]
                    hour_trigger = hour_drop >= settings["hour_percent"]

                    # Проверка базовых условий (срабатывает окно ИЛИ часовой порог)
                    day_ok = settings["day_drop"] == 0 or ch_24 <= settings["day_drop"]
                    if (window_trigger or hour_trigger) and day_ok:
                        should_alert = True
                        is_repeat = False

                        if pair in daily_memory:
                            if (now - daily_memory[pair]["last_msg"]) < cooldown_sec:
                                should_alert = False
                            else:
                                # Условие x2
                                req_drop = settings["percent"] * 2
                                threshold = daily_memory[pair]["price"] * (1 - (req_drop / 100))
                                if price <= threshold:
                                    is_repeat = True
                                else:
                                    should_alert = False

                        if should_alert:
                            # Свечи за 7/30 дней не запрашиваем здесь: при низком
                            # пороге кандидатов десятки, и последовательные запросы
                            # растянули бы цикл. Копим и забираем разом после цикла.
                            candidates.append({
                                "pair": pair, "price": price, "max_p": max_p,
                                "drop": drop, "hour_drop": hour_drop, "ch_24": ch_24,
                                "vol": vol, "is_repeat": is_repeat,
                                "window_trigger": window_trigger,
                                "hour_trigger": hour_trigger,
                            })

                    history.append(price)
                    history_hour.append(price)

                await process_candidates(candidates, stats, now)

                log("usdt=%d мемы=%d чс=%d неторг=%d объём_мал=%d битые=%d "
                    "анализ=%d (из них с меткой ST %d) | кандидаты=%d отсев 3д/7д/30д=%d/%d/%d "
                    "харам=%d не_халяль=%d сигналы=%d | апдейтов от TG %d"
                    % (stats["usdt"], stats["мемы"], stats["ручной_чс"],
                       stats["неторгуемые"], stats["объём_мал"], stats["битые"],
                       stats["анализ"], stats["st_в_анализе"], stats["кандидаты"],
                       stats["отсев_3д"], stats["отсев_7д"], stats["отсев_30д"],
                       stats["харам"], stats["не_халяль"], stats["сигналы"],
                       updates_received), "SCAN")

        except Exception as e:
            log("ошибка парсера: %r" % e, "ERR")
            traceback.print_exc()
        await asyncio.sleep(settings["check_interval"])

# ================= WEB & RUN =================

async def handle_ping(request): return web.Response(text="OK", status=200)

async def main():
    log("=== старт бота ===")
    log("версия кода: %s" % version_line())
    log("хранилище: %s" % storage.describe())
    await load_state()
    apply_env_overrides()
    await halal_checker.start()
    kick_coingecko()
    if settings["chat_id"]:
        log("chat_id восстановлен (%s) — сканирование начнётся сразу"
            % settings["chat_id"])
    else:
        log("chat_id не задан — жду команду /start, до неё парсер простаивает", "WARN")
    await refresh_exchange_info(force=True)

    app = web.Application()
    app.router.add_get('/', handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', int(os.environ.get("PORT", 10000)))
    await site.start()

    # Вебхук блокирует getUpdates наглухо, поэтому снимаем и проверяем.
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        me = await bot.get_me()
        log("бот @%s (id %s)" % (me.username, me.id))
        hook = await bot.get_webhook_info()
        if getattr(hook, "url", ""):
            log("ВЕБХУК всё ещё стоит (%s) — getUpdates работать не будет" % hook.url, "ERR")
    except TelegramUnauthorizedError:
        log("ТОКЕН НЕВЕРНЫЙ ИЛИ ОТОЗВАН — бот не запустится", "ERR")
        raise
    except Exception as e:
        log("не смог проверить бота: %r" % e, "ERR")

    # Один пробный getUpdates: если тем же токеном опрашивает кто-то ещё,
    # Telegram сразу ответит 409 Conflict — и это видно в логе, а не догадками.
    try:
        await bot.get_updates(offset=-1, timeout=0)
        log("getUpdates доступен — команды будут приходить")
    except TelegramConflictError as e:
        log("КОНФЛИКТ getUpdates: тем же токеном опрашивает другой экземпляр бота. "
            "Команды приходить НЕ БУДУТ, сигналы при этом идут. "
            "Останови лишний сервис (старый Render, локальный запуск) "
            "или заведи отдельный токен. Детали: %r" % e, "ERR")
    except Exception as e:
        log("пробный getUpdates не прошёл: %r" % e, "ERR")
    asyncio.create_task(parser_task())

    log("запускаю polling")
    try:
        await dp.start_polling(bot)
    except Exception as e:
        log("POLLING УПАЛ: %r — команды больше не приходят, выхожу, "
            "чтобы служба перезапустилась" % e, "ERR")
        traceback.print_exc()
        raise
    # Обычный выход: aiogram сам ловит SIGTERM при остановке/перезапуске службы.
    # Настоящее падение polling уходит в except выше.
    log("polling остановлен (служба останавливается или перезапускается)")

if __name__ == "__main__":
    asyncio.run(main())
