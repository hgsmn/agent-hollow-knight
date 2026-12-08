"""Plages horaires de travail des agents.

Format d'une règle (plusieurs règles séparées par « ; » ou des retours à la ligne) :

    <jours> <HH:MM-HH:MM>[,<HH:MM-HH:MM>...]

    jours : mon..sun ou lun..dim, listes (« sat,sun »), intervalles (« mon-fri », « ven-lun ») ou « * »
    plages : « 09:00-12:30,13:30-18:00 » ; une plage qui passe minuit (« 22:00-06:00 »)
             appartient au jour où elle commence ; « 24:00 » est accepté en fin de plage.

Valeurs spéciales : vide, « * », « always », « 24/7 » → toujours ouvert ; « off », « never » → jamais.

Exemple : "mon-fri 09:00-12:30,13:30-18:00; sat 10:00-12:00"
"""
import datetime as dt
import re
from zoneinfo import ZoneInfo

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
        "lun": 0, "mar": 1, "mer": 2, "jeu": 3, "ven": 4, "sam": 5, "dim": 6}
DAY_FR = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]
TIME = re.compile(r"^(\d{1,2}):(\d{2})$")


def _minutes(s, allow_24=False):
    m = TIME.match(s.strip())
    if not m:
        raise ValueError(f"heure invalide : {s!r}")
    h, mi = int(m[1]), int(m[2])
    if mi > 59 or h > 24 or (h == 24 and (mi or not allow_24)):
        raise ValueError(f"heure invalide : {s!r}")
    return h * 60 + mi


def _days(spec):
    out = set()
    for tok in spec.split(","):
        tok = tok.strip()[:3] if "-" not in tok else tok.strip()
        if tok == "*":
            return set(range(7))
        if "-" in tok:
            a, b = (DAYS[x.strip()[:3]] for x in tok.split("-", 1))
            d = a
            while True:
                out.add(d)
                if d == b:
                    break
                d = (d + 1) % 7
        else:
            out.add(DAYS[tok])
    return out


class Schedule:
    def __init__(self, spec="", tz="UTC"):
        self.spec = (spec or "").strip()
        self.tz = ZoneInfo(tz or "UTC")
        self.windows = self._parse(self.spec.lower())   # None = toujours ouvert

    @staticmethod
    def _parse(spec):
        if spec in ("", "*", "always", "24/7"):
            return None
        if spec in ("off", "never"):
            return []
        windows = []
        for rule in re.split(r"[;\n]+", spec):
            rule = rule.strip()
            if not rule:
                continue
            parts = rule.split(None, 1)
            if len(parts) == 1:                 # « 09:00-18:00 » seul = tous les jours
                days, times = set(range(7)), parts[0]
            else:
                try:
                    days = _days(parts[0])
                except KeyError as e:
                    raise ValueError(f"jour inconnu dans {rule!r}") from e
                times = parts[1]
            for w in times.split(","):
                if "-" not in w:
                    raise ValueError(f"plage invalide : {w!r}")
                a, b = w.split("-", 1)
                s, e = _minutes(a), _minutes(b, allow_24=True)
                if s == e:
                    raise ValueError(f"plage vide : {w!r}")
                windows += [(d, s, e) for d in sorted(days)]
        return windows

    def is_open(self, now=None):
        if self.windows is None:
            return True
        t = (now or dt.datetime.now(self.tz)).astimezone(self.tz)
        m, wd = t.hour * 60 + t.minute, t.weekday()
        for d, s, e in self.windows:
            if s < e and d == wd and s <= m < e:
                return True
            if s > e and ((d == wd and m >= s) or (d == (wd - 1) % 7 and m < e)):
                return True
        return False

    def next_open(self, now=None):
        """Prochain début de plage (datetime dans le fuseau), ou None si jamais."""
        t = (now or dt.datetime.now(self.tz)).astimezone(self.tz)
        if self.is_open(t):
            return t
        if not self.windows:
            return None
        best = None
        for off in range(8):
            day = t.date() + dt.timedelta(days=off)
            for d, s, _ in self.windows:
                if d != day.weekday():
                    continue
                start = dt.datetime.combine(day, dt.time(s // 60, s % 60), self.tz)
                if start > t and (best is None or start < best):
                    best = start
        return best

    def describe_next(self, now=None):
        n = self.next_open(now)
        if n is None:
            return "en repos (aucune plage de travail)"
        return f"reprise {DAY_FR[n.weekday()]} {n:%H:%M}"
