# -*- coding: utf-8 -*-
"""ops/presentation_lint.py — Этап3 (пакет после аудита): линтер СТИЛЬ-КОНТРАКТА артефактов.

Реализует правило STYLE_CONTRACT.md (§6): линтер ВАЛИТ сборку/пуш на нарушении контракта. Держит
дисциплину «Разбора дня» и любого текста для владельца: ноль эмодзи, обязательные секции,
расшифровка жаргона при первом употреблении. Чистая функция (без I/O) — тестируемо и вызываемо
из бота ПЕРЕД отправкой (fail-closed: сломанный шаблон не уходит владельцу).

check_daily_case(text) → [нарушения]; пусто = чисто. lint_for_user(text, *, require_sections)
— общий проход (эмодзи + жаргон + опц. секции) для прочих артефактов.
"""
import re
import unicodedata

# Жаргон из стоп-списка STYLE_CONTRACT п.2: при ПЕРВОМ употреблении обязана быть расшифровка в
# одну строку. Регистронезависимо; для латиницы — границы слова, чтобы не ловить подстроки.
STOPLIST = ["q-value", "fdr", "z-score", "tier", "ярус", "каскад", "brier", "σ", "r²",
            # испытатель №1 (01.11): жаргон, доходивший до владельца сырым
            "чокпоинт", "edge", "первого порядка", "второго порядка", "лонг", "шорт"]

# Маркеры расшифровки рядом с термином — «(…)», тире-расшифровка, «то есть». Ищем ТОЛЬКО в пределах
# той же фразы (до ближайшего . ! ? или перевода строки), иначе далёкое «что это» ложно засчитается.
_GLOSS = ("(", " — ", " – ", "—", "–", "то есть", ", что ")

# Обязательные секции «Разбора дня»/дайджеста (STYLE_CONTRACT п.3, п.6). Проверяем по подстроке
# (регистронезависимо), а не по точному заголовку — терпимо к пунктуации.
DAILY_SECTIONS = [
    ("что это значит для тебя", "нет секции «что это значит для тебя» (п.3)"),
    ("что делать", "нет вывода «что делать / чего не делать / что решать» (п.6)"),
]

MAX_LEN = 3500              # кэп артефакта (зеркалит bot_reports.DAILY_CASE_MAX)


# Легитимная типографика категории «So», которую НЕ считаем эмодзи: параграф, номер, градус, валюты,
# стрелка-логика каскада →. Всё остальное из «So»/эмодзи-плоскостей — декоративная пиктограмма (п.2).
_ALLOWED_SYMBOLS = set("§№°₽$€£→")


def _emoji_glyphs(text):
    """Список эмодзи/декоративных пиктограмм в тексте (нарушение п.2). Определяем по Unicode-блокам
    и категории Symbol-Other; легитимную типографику (§, №, °, валюты, → каскада) НЕ трогаем."""
    out = []
    for ch in text:
        if ch in _ALLOWED_SYMBOLS:
            continue
        cp = ord(ch)
        if (0x1F000 <= cp <= 0x1FAFF        # эмодзи-плоскости (иконки, лица, символы)
                or 0x2600 <= cp <= 0x27BF    # Misc symbols + Dingbats (☀✅⚠✂ и пр.)
                or 0x2190 <= cp <= 0x21FF    # стрелки (→ уже в allow-list; прочие — декор)
                or cp in (0xFE0F, 0x20E3)):  # variation selector / keycap
            out.append(ch)
        elif unicodedata.category(ch) == "So":   # прочие символы-пиктограммы
            out.append(ch)
    return out


def _unexplained_terms(text):
    """Термины стоп-списка, чьё ПЕРВОЕ вхождение не сопровождается расшифровкой в окне.
    Цитаты «…» (чужой текст: суд/новость) выключаются, как и у проверки тикеров —
    требовать расшифровку внутри дословной цитаты нельзя (П8: цитату не правим)."""
    text = _strip_quotes(text)
    low = text.lower()
    bad = []
    for term in STOPLIST:
        if term.isascii() and term.isalpha():
            m = re.search(r"\b" + re.escape(term) + r"\b", low)
        elif " " in term:
            m = re.search(re.escape(term), low)
        else:
            # Перепроверка №4: однословный кириллический термин — не часть дефисного имени
            # («порт Лонг-Бич» — не позиция «лонг»). Перепроверка №5 (регрессия): словоформы
            # ловятся («каскадов», «ярусе») — термин = НАЧАЛО слова, хвост окончания допустим.
            m = re.search(r"(?<![а-яё-])" + re.escape(term) + r"[а-яё]*(?![а-яё-])", low)
        if not m:
            continue
        # окно расшифровки = от термина до конца ТЕКУЩЕЙ фразы (. ! ? или перевод строки)
        rest = text[m.end():]
        end = re.search(r"[.!?\n]", rest)
        window = rest[: end.start()] if end else rest
        if not any(g in window for g in _GLOSS):
            bad.append(term)
    return bad


def lint_for_user(text, *, require_sections=None, max_len=None):
    """Общий проход: эмодзи + нерасшифрованный жаргон + (опц.) обязательные секции + (опц.) длина.
    require_sections — список (подстрока, сообщение). Возвращает список строк-нарушений."""
    viol = []
    if not text or not text.strip():
        return ["пустой текст артефакта"]
    gl = _emoji_glyphs(text)
    if gl:
        uniq = "".join(dict.fromkeys(gl))
        viol.append(f"эмодзи/пиктограммы запрещены (п.2): найдено {len(gl)} — {uniq}")
    for term in _unexplained_terms(text):
        viol.append(f"жаргон «{term}» без расшифровки при первом употреблении (п.2)")
    low = text.lower()
    for sub, msg in (require_sections or []):
        if sub.lower() not in low:
            viol.append(msg)
    if max_len and len(text) > max_len:
        viol.append(f"длина {len(text)} > лимита {max_len} знаков")
    return viol


# ── V0 «Идея дня» (карта v3, 31.10; формат владельца 15.07) ─────────────────────────────────────
# Правила подачи сверх общего прохода: ≤4 числа, 0 тех.id, тикеры только с именами, ≤3500 знаков.
# «Число» считаем ВНЕ цитат «…» (цитата = заголовок новости или реплика суда — их не редактируем) и
# без дат («5 ноября», 2026-11-05) — дата срока не «цифра анализа». Это зафиксировано здесь, а не в
# шаблоне, чтобы правило нельзя было обойти формулировкой.
IDEA_DAY_MAX_NUMBERS = 4
IDEA_DAY_MAX_LEN = 3500
_MONTHS_RU = ("январ", "феврал", "март", "апрел", "ма[яй]", "июн", "июл", "август", "сентябр",
              "октябр", "ноябр", "декабр")
_DATE_RE = re.compile(r"\b\d{1,2}\s+(?:" + "|".join(_MONTHS_RU) + r")\w*|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}\.\d{2}\.\d{2,4}\b")
_NUM_RE = re.compile(r"(?<![A-Za-z§])[+−-]?\d+(?:[.,]\d+)?\s*%?")
_TICKER_RE = re.compile(r"\b[A-Z]{1,6}\.(?:US|INDX|LSE|TO)\b")
_TECH_ID_RE = re.compile(r"тех\.?\s*id|\b(?:ef|b4|calibrate|funnel)_\d{8}T\d{6}Z|\bwf_[0-9a-f]{6,}", re.IGNORECASE)
UNKNOWN_NAME_MARK = "компанию не опознал"


def _strip_quotes(text):
    """Текст без содержимого цитат «…» (новость/реплика суда — чужие слова, их числа не наши).

    Ре-гейт V0 02.11 (блокер fail-open): жадный «.*» съедал НАШ текст МЕЖДУ двумя цитатами
    на одной строке (similar_case_line несёт три пары) — числа/жаргон/тикеры там выпадали из
    блокирующего линта. Теперь пары режутся нежадно изнутри наружу: сначала самые внутренние
    «без-кавычек-внутри», повторно — пока есть пары (вложенные кавычки суда тоже схлопываются)."""
    out = []
    for line in text.split("\n"):
        prev = None
        while prev != line:
            prev = line
            # пара без кавычек внутри ЛИБО с уже схлопнутыми «» — так вложенность
            # сворачивается изнутри наружу, а текст между ОТДЕЛЬНЫМИ цитатами остаётся
            line = re.sub(r"«(?:[^«»]|«»)*»", "«»", line)
        out.append(line)
    return "\n".join(out)


_NAME_NUM_RE = re.compile(r"[^\s«»(]*\d[^\s«»(]*(?=\s+\([A-Z]{1,6}\.(?:US|INDX|LSE|TO)\))")


def count_numbers(text):
    """Числа анализа в тексте: вне цитат, без дат и без цифр в ИМЕНИ компании перед тикером
    («Phillips 66 (PSX.US)» — имя, не число анализа). Возвращает список найденных токенов."""
    t = _NAME_NUM_RE.sub(" ", _DATE_RE.sub(" ", _strip_quotes(text)))
    return [m.group(0).strip() for m in _NUM_RE.finditer(t)]


def _bare_tickers(text):
    """Тикеры без имени: тикер обязан стоять в скобках сразу после имени — «Nvidia (NVDA.US)» —
    либо нести честную пометку «компанию не опознал» (П8: имя не выдумываем)."""
    bad = []
    text = _strip_quotes(text)          # тикер внутри цитаты суда/новости — чужой текст, не наша подача
    for m in _TICKER_RE.finditer(text):
        before = text[max(0, m.start() - 2):m.start()]
        after = text[m.end():m.end() + 40]
        ok = before.endswith("(") or UNKNOWN_NAME_MARK in after
        if ok and before.endswith("("):
            # испытатель 22.12: «IGOV (IGOV.US)» — тикер вместо имени перед скобкой не считается названием
            prev = re.findall(r"[\w.&'-]+", text[max(0, m.start() - 40):m.start() - 1].rstrip(" ("))
            if prev and prev[-1].upper() == m.group(0).split(".")[0]:
                ok = False
        if not ok:
            bad.append(m.group(0))
    return sorted(set(bad))


def lint_idea_of_day(text):
    """Блокирующий линт «Идеи дня» (V0): общий проход + ≤4 числа вне цитат + 0 тех.id + тикеры с
    именами + секции + длина. Непустой список = пуш НЕ уходит, алерт в дозор."""
    viol = lint_for_user(text, require_sections=DAILY_SECTIONS, max_len=IDEA_DAY_MAX_LEN)
    nums = count_numbers(text)
    if len(nums) > IDEA_DAY_MAX_NUMBERS:
        viol.append(f"чисел вне цитат {len(nums)} > {IDEA_DAY_MAX_NUMBERS}: {', '.join(nums[:8])}")
    if _TECH_ID_RE.search(text):
        viol.append("тех.id в тексте для владельца (V0: 0 тех.id)")
    bare = _bare_tickers(text)
    if bare:
        viol.append("тикеры без имени: " + ", ".join(bare))
    return viol


RESEARCH_FRAME = "исследовательский инструмент, не инвестиционная рекомендация"
# Ре-гейт №2 02.11 (блокер П8/П16/Инв#6 на канале охотника) + перепроверка №2 (medium —
# обходы «один к четырём», «в девяти случаях из десяти», «вероятно»): вероятностные
# утверждения ЗАПРЕЩЕНЫ даже прописью — вероятность и матожидание владельцу печатаются
# только из детерминированного расчёта (Инв#6) по запечатанному треку (П16); у идей
# охотника печати §9 пока нет. Бареные «треть»/«половина» сознательно НЕ в запрете —
# это и величины хода («прибавила половину»); связка с «случаями» — в запрете.
_ODDS_STEMS = ("шанс", "вероят", "матожидан", "коэффициент")
_ODDS_RES = (
    re.compile(r"\b(?:один|одна|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять)"
               r"\s+к\s+[а-яё]+"),
    re.compile(r"\bк\s+(?:одному|двум|тр[её]м|четыр[её]м|пяти|шести|семи|восьми|девяти|десяти)\b"),
    re.compile(r"\bиз\s+(?:десяти|ста|двадцати)\b"),
    re.compile(r"\bслуча[а-яё]*\s+из\s+"),
    re.compile(r"\b(?:в|во)\s+(?:трети|четверти|половине)\s+случа"),
    re.compile(r"\bв\s+каждом\s+[а-яё]+\s+случае\b"),
    # перепроверка №4: цифровые формы шансов — «в 65% случаев», «4 к 1», «случаев из 10»
    re.compile(r"\bв\s+\d+(?:[.,]\d+)?\s*%\s*случа"),
    re.compile(r"\b\d+\s+к\s+\d+\b"),
    re.compile(r"случа[а-яё]*\s+из\s+\d"),
)


def odds_markers(text, include_quotes=False):
    """Вероятностные утверждения словами. → множество сработавших маркеров.
    include_quotes=True — проверяется И содержимое цитат «…» (перепроверка №3: на канале
    охотника кавычки — текст того же LLM-автора, «Суд сказал: «шанс 65%»» не лазейка)."""
    t = str(text or "") if include_quotes else _strip_quotes(str(text or ""))
    t = t.lower()
    toks = set(re.findall(r"[а-яё]+", t))
    out = {s for s in _ODDS_STEMS if any(tok.startswith(s) for tok in toks)}
    for r in _ODDS_RES:
        m = r.search(t)
        if m:
            out.add("«" + m.group(0) + "»")
    return out


_QTY_STEMS = ("вдвое", "втрое", "вчетверо", "впятеро", "удвои", "утрои")
_QTY_EXACT = {"треть", "трети", "четверть", "половина", "половину", "половины"}


def quantity_markers(text, include_quotes=False):
    """Количественные слова (вероятностные + кратные + доли точными формами — порядковые
    «третий/третья» не ловим). Для гарда рассказчика: подмножество входа, П8.
    include_quotes=True — и внутри «…» (перепроверка №5: кавычки рассказчика — его же текст)."""
    t = (str(text or "") if include_quotes else _strip_quotes(str(text or ""))).lower()
    toks = set(re.findall(r"[а-яё]+", t))
    out = odds_markers(text, include_quotes=include_quotes)
    out |= {s for s in _QTY_STEMS if any(tok.startswith(s) for tok in toks)}
    out |= _QTY_EXACT & toks
    return out


HUNTER_MAX_NUMBERS_TOTAL = 14   # числа ВКЛЮЧАЯ цитаты: прецеденты с датами живут, число-спам — нет
# Ревью 02.11: шаблон идеи с планом действий (вход, цель, стоп, потенциал, риск, $ на $500) не
# помещается в ≤4 числа «Идеи дня» — требования взаимоисключали друг друга. Для охотника: ≤8 вне
# кавычек, ≤14 всего (даты не считаются).
HUNTER_MAX_NUMBERS_OUTSIDE = 8


_PROMISE_RE = re.compile(r"(?<![а-яё])(напишу|напишем|пришлю|пришлём|пришлем|сообщу|сообщим|отпишусь|отпишу|"
                         r"доложу|скажу|расскажу|дам\s+знать|вернусь|обновлю|допишу|досчитаю|перепроверю|"
                         r"проверю|сверю|жди(?:те)?\s+сообщени)(?![а-яё])", re.I)
_CHECK_VERBS = ("проверю", "сверю", "перепроверю")


def _promises(text):
    """Обещания без исполнителя (прицельная проверка 03.11): класс глаголов «сообщу/проверю…».
    Разрешены: (а) предложение про сообщения, которые шлёт КОД — «напоминание» / «итог»; (б) «проверю
    к <дате>» внутри «Что меня опровергнет» — шаблон требует там даты проверки стоп-условий."""
    out = set()
    for block in re.split(r"\n\s*\n", str(text or "")):
        in_kill = block.strip().lower().startswith("что меня опровергнет")
        for sent in re.split(r"(?<=[.!?])\s+", block):
            low = sent.lower()
            if "напомина" in low or "напомн" in low or "итог" in low:
                continue
            for m in _PROMISE_RE.finditer(sent):
                w = m.group(0).lower()
                if in_kill and w.split()[0] in _CHECK_VERBS:
                    continue
                out.add(w)
    return out


def lint_hunter_idea(text):
    """Блокирующий линт идей ОХОТНИКА (облако → git → бот): правила «Идеи дня» + рамка
    «не рекомендация» проверяется КОДОМ + запрет вероятностных слов — ВКЛЮЧАЯ цитаты
    (перепроверка №3: кавычки охотника — его же текст, не лазейка) + кэп чисел по полному
    тексту. Непустой список = пуш НЕ уходит, заметка в дозор."""
    viol = [v for v in lint_idea_of_day(text) if not v.startswith("чисел вне цитат")]
    nums = count_numbers(text)
    if len(nums) > HUNTER_MAX_NUMBERS_OUTSIDE:
        viol.append(f"чисел вне цитат {len(nums)} > {HUNTER_MAX_NUMBERS_OUTSIDE}: {', '.join(nums[:10])}")
    if RESEARCH_FRAME not in str(text or ""):
        viol.append("нет рамки «исследовательский инструмент» (§16 — проверяется кодом)")
    bad = sorted(odds_markers(text, include_quotes=True))
    if bad:
        viol.append("вероятностные слова без расчёта и печати §9 (Инв#6/П16): " + ", ".join(bad))
    promises = sorted(_promises(text))
    if promises:
        # перепроверка №6: обещать можно только то, что шлёт код (напоминание в день развилки, итог)
        viol.append("обещание сообщения без исполнителя в коде: " + ", ".join(promises))
    all_nums = [m.group(0).strip() for m in _NUM_RE.finditer(_DATE_RE.sub(" ", str(text or "")))]
    if len(all_nums) > HUNTER_MAX_NUMBERS_TOTAL:
        viol.append(f"чисел по полному тексту (с цитатами) {len(all_nums)} > "
                    f"{HUNTER_MAX_NUMBERS_TOTAL} — число-спам в кавычках не лазейка")
    return viol


def check_daily_case(text):
    """Линтер «Разбора дня»: эмодзи + жаргон + обязательные секции + длина. Пустой список = чисто;
    непустой = сборка/пуш ВАЛИТСЯ (fail-closed)."""
    return lint_for_user(text, require_sections=DAILY_SECTIONS, max_len=MAX_LEN)


if __name__ == "__main__":       # ручной прогон: печатает нарушения из stdin
    import sys
    src = sys.stdin.read()
    v = check_daily_case(src)
    if v:
        print("НАРУШЕНИЯ СТИЛЬ-КОНТРАКТА:")
        for x in v:
            print("  -", x)
        sys.exit(1)
    print("чисто: артефакт проходит стиль-контракт")


def lint_week_odds(text):
    """Блокирующий линт «Шансов недели» (V5): секции/длина/жаргон/эмодзи как у дневного артефакта,
    0 тех.id, тикеры с именами. ЧИСЛА РАЗРЕШЕНЫ — проценты и пороги и есть содержание пуша."""
    viol = lint_for_user(text, require_sections=DAILY_SECTIONS, max_len=MAX_LEN)
    if _TECH_ID_RE.search(text):
        viol.append("тех.id в тексте для владельца")
    bare = _bare_tickers(text)
    if bare:
        viol.append("тикеры без имени: " + ", ".join(bare))
    return viol
