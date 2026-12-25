"""«Svuota la testa»: una riga per pensiero, trasformata in impegno, abitudine o attività."""
import re
from datetime import date, timedelta

DAYS = {"lun": 0, "mar": 1, "mer": 2, "gio": 3, "ven": 4, "sab": 5, "dom": 6}
MONTHS = {"gen": 1, "feb": 2, "mar": 3, "apr": 4, "mag": 5, "giu": 6, "lug": 7, "ago": 8, "set": 9, "ott": 10, "nov": 11, "dic": 12}
DAY = r"(?:lun(?:ed[iì])?|mar(?:ted[iì])?|mer(?:coled[iì])?|gio(?:ved[iì])?|ven(?:erd[iì])?|sab(?:ato)?|dom(?:enica)?)"
MONTH = (r"(?:gen(?:naio)?|feb(?:braio)?|mar(?:zo)?|apr(?:ile)?|mag(?:gio)?|giu(?:gno)?|lug(?:lio)?|ago(?:sto)?|"
         r"set(?:tembre)?|ott(?:obre)?|nov(?:embre)?|dic(?:embre)?)")
CLOCK = r"([01]?\d|2[0-3])"
SPAN = re.compile(rf"\bdalle\s+(?:ore\s+)?{CLOCK}(?:[:.]([0-5]\d))?\s+alle\s+(?:ore\s+)?{CLOCK}(?:[:.]([0-5]\d))?\b", re.I)
TIME = re.compile(rf"\b(?:alle|ore|h)\s*(?:ore\s+)?{CLOCK}(?:[:.]([0-5]\d))?\b|\b{CLOCK}:([0-5]\d)\b", re.I)
REPEAT = re.compile(rf"\bogni\s+(giorno|mattina|sera|{DAY}(?:(?:\s*,\s*|\s+e\s+|\s+){DAY})*)\b|\btutti\s+i\s+giorni\b", re.I)
WEEKDAY = re.compile(rf"\b(?:(?:di|il|per|entro|questo|questa|prossimo)\s+)?({DAY})\b(?:\s+prossim[oa]\b)?", re.I)
DATE = re.compile(rf"\b(?:(?:il|per|entro)\s+)?(?:(?:il|l[’'])\s*)?(\d{{1,2}})(?:/(\d{{1,2}})(?:/(\d{{4}}))?|\s+({MONTH})(?:\s+(\d{{4}}))?)\b", re.I)
RELATIVE = re.compile(r"\b(?:(?:per|entro)\s+)?(oggi|stasera|stamattina|domani|dopodomani)\b", re.I)


def _clock(hour, minute):
    return f"{int(hour):02d}:{int(minute or 0):02d}"


def _date(match, today):
    number, month, year = int(match[1]), int(match[2]) if match[2] else MONTHS[match[4][:3].lower()], match[3] or match[5]
    try:
        found = date(int(year or today.year), month, number)
        return found if year or found >= today else date(today.year + 1, month, number)
    except ValueError:
        return None


def parse_line(line: str, today: date) -> dict | None:
    text = re.sub(r"^\s*(?:[-*•]|\[ ?\])\s*", "", line).strip()
    if not text:
        return None
    result = {"kind": "task", "title": "", "day": None, "time": None, "end": None, "days": []}
    rest = text

    def take(pattern):
        nonlocal rest
        match = pattern.search(rest)
        if match:
            rest = rest[:match.start()] + " " + rest[match.end():]
        return match

    if span := take(SPAN):
        result["time"], result["end"] = _clock(span[1], span[2]), _clock(span[3], span[4])
    elif found := take(TIME):
        result["time"] = _clock(found[1] or found[3], found[2] or found[4])
    if repeat := take(REPEAT):
        words = re.findall(DAY, repeat[1] or "", re.I) if repeat[1] and repeat[1].lower() not in ("giorno", "mattina", "sera") else []
        result["kind"] = "habit"
        result["days"] = sorted({DAYS[w[:3].lower()] for w in words}) or list(range(7))
    else:
        dated = DATE.search(rest)
        if dated and (day := _date(dated, today)):
            take(DATE)
            result["day"] = day
        elif relative := take(RELATIVE):
            result["day"] = today + timedelta(days={"domani": 1, "dopodomani": 2}.get(relative[1].lower(), 0))
        elif weekday := take(WEEKDAY):
            result["day"] = today + timedelta(days=(DAYS[weekday[1][:3].lower()] - today.weekday()) % 7)
        if result["time"]:
            result["kind"], result["day"] = "event", result["day"] or today
    if result["end"] and result["end"] <= result["time"]:
        result["end"] = None
    title = re.sub(r"\s+", " ", rest).strip(" ,.;:-") or text
    result["title"] = (title[0].upper() + title[1:])[:120]
    return result


def parse(text: str, today: date) -> list[dict]:
    return [row for row in (parse_line(line, today) for line in text.splitlines()) if row][:40]
