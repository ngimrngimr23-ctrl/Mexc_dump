"""Классификация мемкоинов для сканера MEXC.

Определение идёт слоями, от самого надёжного к запасным:

  0. allowlist        — ручное «никогда не считать мемом» (перебивает всё)
  1. conceptPlates    — зона Meme+ самой биржи из /api/v3/exchangeInfo.
                        Точный, но неполный: это витрина, куда MEXC отбирает
                        монеты вручную (≈200 из ≈1700 пар).
  2. MEME_BASES       — статический список известных мемкоинов.
  3. CoinGecko        — категория meme-token, тысячи тикеров, обновляется сама.
                        Именно она закрывает разрыв между витриной Meme+ и
                        реальным количеством мемов на бирже.
  4. TICKER_PATTERNS  — подстроки в тикере (DOGE, INU, PEPE...).
  5. NAME_RE          — слова в полном названии проекта (fullName из exchangeInfo).

Слои 2-5 нужны потому, что в зону Meme+ попадает меньшинство мемов:
у остальных стоит только тарифная плашка innovation.
"""

import re

# ---------------------------------------------------------------- слой 1
# Подстроки, по которым мем-зона опознаётся в conceptPlates.
# Точное значение слага у MEXC не задокументировано, поэтому ищем по подстроке:
# зона называется "Meme+" / "Memecoin Zone", слаг гарантированно содержит "meme".
# Реальные названия плашек печатаются в лог при старте — см. лог [PLATES].
MEME_PLATE_MARKERS = ("meme",)

# ---------------------------------------------------------------- слой 2
# Стартовый список известных мемкоинов (базовые тикеры, без USDT).
MEME_BASES = {
    "DOGE", "SHIB", "PEPE", "FLOKI", "BONK", "WIF", "BOME", "MEME", "MEW",
    "POPCAT", "BRETT", "MOG", "TURBO", "LADYS", "BABYDOGE", "ELON", "KISHU",
    "AKITA", "HOGE", "SAMO", "MYRO", "SLERF", "PONKE", "WEN", "MICHI",
    "GIGA", "PNUT", "GOAT", "MOODENG", "CHILLGUY", "FARTCOIN", "SPX",
    "TRUMP", "MELANIA", "DEGEN", "TOSHI", "NEIRO", "DOGS", "MUMU", "APU",
    "ANDY", "WOJAK", "PUPS", "LUCE", "SUNDOG", "KOMA", "SIGMA", "BILLY",
    "SNEK", "AIDOGE", "PIT", "LEASH", "BONE", "SAITAMA", "KEKE",
    "RETARDIO", "HARAMBE", "SMOG", "HIPPO", "PEIPEI", "SHIBA", "PORK",
    "TREMP", "BODEN", "JEO",
}
# Намеренно НЕ включены, хотя выглядят «мемно»: SC (Siacoin), BANANA
# (Banana Gun), CATI (Catizen), VOLT. Биржа их мемами не помечает,
# а слой 2 работает без её данных и дал бы ложное срабатывание.

# ---------------------------------------------------------------- слой 3
# Подстроки в тикере. Сюда попадают только достаточно длинные и характерные
# куски — короткие (CAT, BAN, APE) дают слишком много ложных срабатываний
# и вынесены в слой 4, где проверяются по полному названию с границами слов.
TICKER_PATTERNS = (
    "DOGE", "SHIB", "PEPE", "FLOKI", "WOJAK", "ELON", "MEME", "INU",
    "BABYDOGE", "KEKE", "CHAD", "TRUMP", "FART", "CUMMIES", "LAMBO",
)

# ---------------------------------------------------------------- слой 4
# Слова в fullName (полное имя проекта из exchangeInfo). Проверяются
# по границам слов, поэтому "Dog" не срабатывает внутри "Dogma".
NAME_RE = re.compile(
    r"\b("
    r"meme|memes|memecoin|doge|dogecoin|dog|dogs|shiba|inu|cat|cats|kitty|"
    r"pepe|frog|elon|wojak|chad|baby|troll|clown|monkey|ape|penguin|"
    r"hamster|duck|pig|rat|moon|wif|bonk|pump|degen"
    r")\b",
    re.IGNORECASE,
)

# ------------------------------------------------- защита от коллизий тикеров
# В мем-категории CoinGecko тысячи мелких токенов, и их тикеры пересекаются
# с нормальными проектами. Поэтому слою CoinGecko запрещено помечать монету,
# которой сама биржа выдала тематическую плашку (DeFi, AI, Layer 1/2...).
# Тематической считаем любую плашку, кроме тарифных (их получает большинство
# монет) и мем-зон. Так новые названия категорий MEXC работают без правок:
# биржа уже переименовывала их — «mc-trade-zone-layer2» стало «LAYER 1 / LAYER 2».
TIER_PLATES = {
    "innovation", "assessment", "main", "mainly", "standalone", "chinese",
    "0fees", "zerofees", "newlisting",
}


def _plate_key(plate):
    """'mc-trade-zone-DeFi' -> 'defi', 'LAYER 1 / LAYER 2' -> 'layer1layer2'."""
    p = plate or ""
    if p.lower().startswith("mc-trade-zone-"):
        p = p[len("mc-trade-zone-"):]
    return re.sub(r"[^a-z0-9]", "", p.lower())


def has_serious_plate(plates):
    for plate in plates or ():
        key = _plate_key(plate)
        if not key or "meme" in key or key in TIER_PLATES or key.startswith("newlisting"):
            continue
        return True
    return False


# ---------------------------------------------------------------- защита
# Эти монеты не блокируются никогда, чем бы их ни пометили эвристики.
WHITELIST = {
    "BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "AVAX", "LINK", "DOT", "TON",
    "TRX", "LTC", "BCH", "ATOM", "NEAR", "APT", "SUI", "ARB", "OP", "INJ",
    "MATIC", "POL", "ETC", "XLM", "HBAR", "FIL", "ICP", "IMX", "RNDR",
    "RENDER", "TIA", "SEI", "STX", "AAVE", "UNI", "MKR", "LDO", "CRV",
    "ALGO", "VET", "EOS", "XTZ", "EGLD", "FTM", "S", "GRT", "SAND", "MANA",
    "AXS", "THETA", "RUNE", "KAVA", "ZEC", "DASH", "XMR", "COMP", "SNX",
    "USDC", "USDT", "DAI", "TUSD", "FDUSD", "USDE",
}


_NAME_STOP = {"token", "coin", "the", "of", "on", "by"}


def _name_tokens(name):
    return {t for t in re.findall(r"[a-z0-9]+", (name or "").lower()) if t not in _NAME_STOP}


def names_match(full_name, cg_names):
    """Совпадает ли полное имя монеты на MEXC с одним из имён мема в CoinGecko.

    Нужна, потому что тикеры пересекаются: LUNA (Terra), BABY (Babylon), BOB
    (Build on Bitcoin) — нормальные монеты, а в мем-категории CoinGecko есть
    мемы с теми же тикерами.
    """
    compact = re.sub(r"[^a-z0-9]", "", (full_name or "").lower())
    mine = _name_tokens(full_name)
    for other in cg_names:
        other_compact = re.sub(r"[^a-z0-9]", "", other.lower())
        if compact and other_compact and (
                compact == other_compact
                or (min(len(compact), len(other_compact)) >= 4
                    and (compact in other_compact or other_compact in compact))):
            return True
        theirs = _name_tokens(other)
        if mine and theirs and len(mine & theirs) / min(len(mine), len(theirs)) >= 0.5:
            return True
    return False


def classify(base, full_name=None, plates=None, allowlist=None, cg_symbols=None):
    """Определяет, мемкоин ли это.

    Возвращает (is_meme, reason) — reason всегда объясняет решение
    и пишется в лог, чтобы ложное срабатывание было видно сразу.
    """
    base = (base or "").upper()

    if allowlist and base in allowlist:
        return False, "allowlist"
    if base in WHITELIST:
        return False, "whitelist"

    for plate in plates or ():
        low = plate.lower()
        for marker in MEME_PLATE_MARKERS:
            if marker in low:
                return True, "plate:%s" % plate

    if base in MEME_BASES:
        return True, "static"

    if cg_symbols and base in cg_symbols:
        if has_serious_plate(plates):
            # Тикер совпал с мемом из CoinGecko, но MEXC считает монету
            # тематическим проектом — верим бирже, она знает свой листинг.
            return False, "cg-конфликт-с-плашкой"
        cg_names = cg_symbols.get(base) if isinstance(cg_symbols, dict) else None
        if cg_names and full_name and not names_match(full_name, cg_names):
            # Тикер тот же, а проект другой: на MEXC «Terra», в CoinGecko мем «LUNA ...».
            return False, "cg-другое-название"
        return True, "coingecko"

    for pattern in TICKER_PATTERNS:
        if pattern in base:
            return True, "ticker:%s" % pattern

    if full_name:
        found = NAME_RE.search(full_name)
        if found:
            return True, "name:%s" % found.group(1).lower()

    return False, "-"
