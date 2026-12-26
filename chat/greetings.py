"""Greeting detection for the academy bots (greet once, again only after 24h).

is_bare_greeting   — the whole message is a hello (ru / kk, incl. Kazakh typed
                     in Russian letters and common misspellings).
strip_leading_greeting — removes a hello the reply opens with.
"""
import re
import unicodedata

# Kazakh letters folded to Russian ones so «Сәлеметсіз бе» and «Салеметсизбе»
# look the same; ы→и covers «-сыз/-сиз».
_KK_FOLD = str.maketrans("әіңғүұқөһы", "аингуукохи")

_KK_BARE = re.compile(
    r"(?:"
    r"а?с+ал+[ая]у?м?у?(?:аг?)?[ао]?л[ае]йк[уо]м(?:ассалам)?"     # ассалаумағалейкум
    r"|с[ая]л[ае][мп][ае]т(?:с?и?з|сиздер)?(?:б[ае]|м[ае])?"       # сәлеметсіз бе, салепетсизбе
    r"|салем|салам"
    r"|кайирли(?:тан|кун|кеш)"
    r")+"
)
_RU_BARE = re.compile(
    r"(?:"
    r"здр?ав?ств?уй(?:те)?|здрасьте|здрасте"
    r"|добр(?:ый|ое|ого)(?:день|вечер|утро|утра|дня|вечера)"
    r"|привет(?:ствую)?"
    r")+"
)

_LEADING = re.compile(
    r"^(?:"
    r"здр?ав?ствуй(?:те)?|добр(?:ый|ое|ого)\s+(?:день|вечер|утро|утра|дня|вечера|времени\s+суток)"
    r"|приветствуе?м(?:\s+вас)?|приветствую(?:\s+вас)?|привет"
    r"|с[әа]лем(?:етсіз(?:дер)?\s*(?:бе|ме)?)?|саламатсыз(?:дар)?\s*(?:ба|ма)?"
    r"|қайырлы\s+(?:таң|күн|кеш)|ассалаума(?:ғ)?алейкум"
    r")(?!\w)"
    # An optional address, only before «!»: «Здравствуйте, Айгерим! …» — a
    # «, Да, …» / «, Понедельник, …» after the hello is the answer itself.
    # «Да!» / «Иә!» there is the answer too, not a name.
    r"(?:[,\s]+(?!(?:да|нет|иә|ия|жоқ|хорошо|жақсы|конечно|әрине|ок|окей)\b)"
    r"(?-i:[A-ZА-ЯЁӘІҢҒҮҰҚӨҺ])[\w-]*\s*(?=!))?",
    re.I,
)
_STRIP_CHARS = set(" \t\n!.,:;-—–)")


def is_bare_greeting(text: str | None) -> str | None:
    """'kk' / 'ru' when the message is only a greeting, else None."""
    letters = "".join(ch for ch in (text or "").lower().replace("ё", "е") if ch.isalpha())
    if not letters:
        return None
    if _RU_BARE.fullmatch(letters):
        return "ru"
    if _KK_BARE.fullmatch(letters.translate(_KK_FOLD)):
        return "kk"
    return None


def _lstrip_noise(text: str) -> str:
    i = 0
    while i < len(text) and (text[i] in _STRIP_CHARS or unicodedata.category(text[i]) in ("So", "Sk", "Mn", "Cf")):
        i += 1
    return text[i:]


def strip_leading_greeting(reply: str | None) -> str:
    """The reply without the greeting it opens with; '' when nothing is left."""
    text = (reply or "").strip()
    while (m := _LEADING.match(text)):
        text = _lstrip_noise(text[m.end():])
    if text != (reply or "").strip() and text:
        text = text[0].upper() + text[1:]
    return text
