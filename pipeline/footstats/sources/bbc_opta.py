"""Łatka mapy strzałów z relacji Opta na BBC Sport – Ekstraklasa i Szkocja (03.12.2026).

PO CO. 365scores (od 03.12 nasze źródło meczów, `s365`) w Ekstraklasie
i Premiership szkockiej podaje statystyki zawodników, ale BEZ mapy strzałów –
a Superbet i Betclic mają tam rynki „strzały zza pola” i „głową” (Ekstraklasa:
SB 100% meczów, BC 85%). BBC Sport publikuje do każdego meczu tych lig pełną
relację Opta: przy każdym strzale zawodnik, drużyna, „outside the box”,
„header”, wynik (obroniony / niecelny / zablokowany / gol).

Sprawdzone 03.12 na 10 meczach (303 strzały): suma z relacji = statystyki
drużyn BBC/Opta – strzały i zza pola 20/20 drużyn, celne 18/20 (dwa razy
relacja pisze „blocked” o strzale, który Opta potem przekwalifikowała na
obroniony – relacji się nie poprawia). Na 5 meczach Ekstraklasy 28–30.11
z 365: strzały zawodników relacja = 365 w każdym, 1. połowa drużyn = 365.

Dlatego łatka TYLKO, gdy (`scal`): każdy strzelający ma parę w składzie 365,
strzały każdego zawodnika relacja = 365, różnica celnych nie dotyczy
zawodnika ze strzałem zza pola / głową / z 1. połowy, a sumy drużyn zza pola
i 1. połowy = statystyki drużyn 365 (gdy 365 je podaje). Inaczej mecz zostaje
bez mapy (rynki zza pola / głową = brak danych, jak dotąd).

Zapytania (zwykłe, z naszym nagłówkiem, jak `s365`): terminarz dnia
(`sport-data-scores-fixtures`, kolekcja „collated” – zakres dat i turniej
wprost dają 400) i relacja (`stream`, 100 wpisów na stronę, 1–2 strony).
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from urllib.parse import quote

from curl_cffi import requests

from .. import diagnostyka

BASE = "https://web-cdn.api.bbci.co.uk/wc-poll-data/container"
HEADERS = {"Accept": "application/json", "User-Agent": "footstats-pipeline/1.0"}
ODSTEP_S = 2.0
LIMIT_ZAPYTAN = 200
TIMEOUT_S = 30
KODY_ODMOWY = {401, 403, 429}

# rozgrywki 365 → etykieta grupy w terminarzu BBC
LIGI_365 = {153: "Polish Ekstraklasa", 61: "Scottish Premiership"}

RYNKI = ("shots_outside_box", "sot_outside_box", "headed_shots", "headed_sot", "fh_shots", "fh_sot")

_stan: dict = {"wstrzymany": None, "ostatnie": 0.0}
_licznik: Counter = Counter()
_cache: dict[str, dict] = {}
licz: Counter = Counter()        # latka / odrzucona / bez_meczu / blad


class Odmowa(RuntimeError):
    pass


def statystyki() -> dict:
    return {"zapytania": _licznik["zapytania"], "odmowa": _stan["wstrzymany"], **licz}


def wyczysc() -> None:
    _stan.update(wstrzymany=None, ostatnie=0.0)
    _licznik.clear()
    _cache.clear()
    licz.clear()


def _get(sciezka: str, **params) -> dict:
    url = f"{BASE}/{sciezka}?" + "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
    if url in _cache:
        return _cache[url]
    if _stan["wstrzymany"]:
        raise Odmowa(f"BBC wstrzymane w tym procesie ({_stan['wstrzymany']})")
    if _licznik["zapytania"] >= LIMIT_ZAPYTAN:
        raise Odmowa(f"limit {LIMIT_ZAPYTAN} zapytań BBC w procesie")
    czekaj = _stan["ostatnie"] + ODSTEP_S - time.monotonic()
    if czekaj > 0:
        time.sleep(czekaj)
    _stan["ostatnie"] = time.monotonic()
    _licznik["zapytania"] += 1
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT_S)
    if getattr(r, "status_code", 200) in KODY_ODMOWY:
        _stan["wstrzymany"] = f"HTTP {r.status_code}"
        diagnostyka.cichy("bbc_opta", "odmowa", RuntimeError(f"{r.status_code}: {sciezka}"))
        raise Odmowa(f"BBC odmówiło ({r.status_code})")
    r.raise_for_status()
    dane = r.json() if (r.text or "").strip() else {}
    _cache[url] = dane
    return dane


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or "").replace("ł", "l").replace("Ł", "L").replace("ø", "o")
                              .replace("đ", "d"))
    return "".join(c for c in s if not unicodedata.combining(c)).lower().strip()


def _tokeny(s: str, od: int = 3) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", _norm(s)) if len(t) >= od}


# ------------------------------------------------------------- terminarz ----
def _pod_druzyny(nasza: str, *bbc: str) -> float:
    """Zgodność nazwy drużyny 365 z pełną / krótką nazwą BBC: udział wspólnych
    członów (≥ 4 litery) w krótszej nazwie albo podobieństwo napisu."""
    best = 0.0
    tn = _tokeny(nasza, 4)
    for b in bbc:
        if not b:
            continue
        tb = _tokeny(b, 4)
        if tn and tb:
            best = max(best, len(tn & tb) / min(len(tn), len(tb)))
        best = max(best, SequenceMatcher(None, _norm(nasza), _norm(b)).ratio())
    return best


def mecz_bbc(liga_365: int, start_ts: int, gospodarz: str, gosc: str) -> dict | None:
    """Zakończony mecz w terminarzu BBC (id relacji, link, nazwy) albo None."""
    etykieta = LIGI_365.get(int(liga_365))
    if not etykieta:
        return None
    dzien = datetime.fromtimestamp(int(start_ts), timezone.utc).strftime("%Y-%m-%d")
    dzis = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    d = _get("sport-data-scores-fixtures", selectedStartDate=dzien, selectedEndDate=dzien, todayDate=dzis,
             urn="urn:bbc:sportsdata:football:tournament-collection:collated")
    kand = []
    for g in d.get("eventGroups") or []:
        if str(g.get("displayLabel") or "") != etykieta:
            continue
        for sg in g.get("secondaryGroups") or []:
            for e in sg.get("events") or []:
                try:
                    ts = int(datetime.fromisoformat(str(e.get("startDateTime")).replace("Z", "+00:00")).timestamp())
                except ValueError:
                    continue
                if abs(ts - int(start_ts)) > 3 * 3600:
                    continue
                h, a = e.get("home") or {}, e.get("away") or {}
                p = min(_pod_druzyny(gospodarz, h.get("fullName"), h.get("shortName")),
                        _pod_druzyny(gosc, a.get("fullName"), a.get("shortName")))
                if p >= 0.6:
                    kand.append((p, e))
    kand.sort(key=lambda x: -x[0])
    if not kand or (len(kand) > 1 and kand[1][0] == kand[0][0]):
        return None
    e = kand[0][1]
    if str(e.get("status") or "") != "PostEvent":
        return None
    h, a = e.get("home") or {}, e.get("away") or {}
    return {"id": str(e["id"]), "link": str(e.get("onwardJourneyLink") or ""),
            "home": h.get("fullName") or "", "away": a.get("fullName") or "",
            "home_krotka": h.get("shortName") or "", "away_krotka": a.get("shortName") or ""}


# --------------------------------------------------------------- relacja ----
def _akapity(node, out: list) -> None:
    if isinstance(node, dict):
        if node.get("type") == "paragraph":
            out.append(str((node.get("model") or {}).get("text") or ""))
            return
        for v in node.values():
            _akapity(v, out)
    elif isinstance(node, list):
        for v in node:
            _akapity(v, out)


def relacja(mecz: dict) -> list[list[str]]:
    """[[czas publikacji ISO, tekst]] całej relacji w kolejności publikacji."""
    wpisy: dict[str, list[str]] = {}
    strona, stron = 1, 1
    while strona <= stron and strona <= 5:
        d = _get("stream", globalContainerPolling="true", liveTextStreamId=mecz["id"], pageNumber=strona,
                 pageSize=100, pageUrl=mecz.get("link") or "", type="football")
        stron = int((d.get("page") or {}).get("total") or 1)
        for r in d.get("results") or []:
            out: list[str] = []
            _akapity(r.get("content"), out)
            wpisy[str(r.get("urn"))] = [str(r.get("unformattedTime") or ""), " ".join(out).strip()]
        strona += 1
    return sorted(wpisy.values())


def pobierz(liga_365: int, start_ts: int, gospodarz: str, gosc: str) -> dict | None:
    """{"mecz", "wpisy"} do `latka` albo None (meczu nie ma u BBC)."""
    m = mecz_bbc(liga_365, start_ts, gospodarz, gosc)
    if not m:
        licz["bez_meczu"] += 1
        return None
    return {"mecz": m, "wpisy": relacja(m)}


_STRZAL = re.compile(r"^(?P<rodzaj>Attempt saved|Attempt missed|Attempt blocked|Goal!|Penalty saved!|Penalty missed!)")
_SLUPEK = re.compile(r"hits the (?:left post|right post|bar|crossbar|post)")
_GRACZ = re.compile(r"([A-ZÀ-ÿĀ-ž'][^()]*?) \(([^)]+)\)")


def strzaly(wpisy: list, mecz: dict) -> dict[str, dict[str, Counter]] | None:
    """Relacja → {"home"/"away": {nazwisko: Counter(shots, sot, shots_blocked,
    shots_outside_box, sot_outside_box, headed_shots, headed_sot, fh_shots,
    fh_sot, _mapowe)}} – czas regularny, bez samobójów. None = relacja
    niepełna (bez początku albo końca meczu) albo strzał, którego nie umiemy
    przypisać – wtedy łatki nie ma."""
    nazwy = {"home": {_norm(mecz.get("home")), _norm(mecz.get("home_krotka"))},
             "away": {_norm(mecz.get("away")), _norm(mecz.get("away_krotka"))}}

    def strona(druzyna: str) -> str | None:
        t = _norm(druzyna)
        trafione = {s for s, ns in nazwy.items() for n in ns
                    if n and (t == n or t in n or n in t or t.split()[0] == n.split()[0])}
        return next(iter(trafione)) if len(trafione) == 1 else None

    out: dict[str, dict[str, Counter]] = {"home": defaultdict(Counter), "away": defaultdict(Counter)}
    pierwsza, poczatek, koniec = True, False, False
    for _ts, x in wpisy:
        if re.match(r"(First Half Extra Time begins|Penalty Shootout begins)", x):
            break
        if x.startswith("First Half begins"):
            poczatek = True
        if x.startswith("First Half ends"):
            pierwsza = False
        if x.startswith(("Second Half ends", "Match ends")):
            koniec = True
        if x.startswith("Own Goal"):
            continue
        m = _STRZAL.match(x)
        if not m and not _SLUPEK.search(x):
            continue
        rodzaj = m.group("rodzaj") if m else "Słupek"
        cialo = x
        if rodzaj == "Goal!":
            cialo = re.sub(r"^Goal!\s*[^.]*?\d+\.\s*", "", x)
        elif m:
            cialo = x[m.end():].lstrip(" .")
        cialo = re.sub(r"^(Bad penalty by |Penalty saved! )", "", cialo)
        g = _GRACZ.search(cialo)
        if not g:
            return None
        gracz = re.split(r"\.\s+", g.group(1).strip())[-1].strip()
        s = strona(g.group(2))
        if s is None:
            return None
        zza = bool(re.search(r"from (?:outside the box|more than \d+ yards|long range)", x)) \
            or "difficult angle and long range" in x
        glowa = bool(re.search(r"\bheader\b", x))
        celny = rodzaj in ("Attempt saved", "Goal!", "Penalty saved!")
        k = out[s][gracz]
        k["shots"] += 1
        k["sot"] += celny
        k["shots_blocked"] += rodzaj == "Attempt blocked"
        if zza:
            k["shots_outside_box"] += 1
            k["sot_outside_box"] += celny
        if glowa:
            k["headed_shots"] += 1
            k["headed_sot"] += celny
        if pierwsza:
            k["fh_shots"] += 1
            k["fh_sot"] += celny
        # strzał liczony do rynku z mapy: przy różnicy celnych relacja / 365
        # nie wiadomo, którego strzału dotyczy przegląd Opta
        k["_mapowe"] += bool(zza or glowa or pierwsza)
    if not (poczatek and koniec):
        return None
    return {s: dict(v) for s, v in out.items()}


def scal(rekord: dict, z_relacji: dict[str, dict[str, Counter]]) -> str:
    """Wpisz rynki z mapy do zawodników rekordu `s365.mecz_do_bazy` (w miejscu).
    Zwraca powód braku łatki albo "" (łatka wpisana). Warunki – docstring modułu."""
    from ..tozsamosc import PROG_NAZWISKA, podobienstwo_nazwisk
    zawodnicy = rekord.get("zawodnicy") or []
    pary: dict[int, Counter] = {}
    for s, team in (("home", rekord["home"]["id"]), ("away", rekord["away"]["id"])):
        sklad = [i for i, z in enumerate(zawodnicy) if z["team_id"] == team and z.get("staty")]
        bez_pary = []
        for gracz, k in (z_relacji.get(s) or {}).items():
            oc = sorted(((podobienstwo_nazwisk(gracz, zawodnicy[i]["name"]), i) for i in sklad), reverse=True)
            if (oc and oc[0][0] >= PROG_NAZWISKA and (len(oc) == 1 or oc[1][0] < oc[0][0])
                    and oc[0][1] not in pary):
                pary[oc[0][1]] = k
            else:
                bez_pary.append((gracz, k))
        # zapas: inne nazwisko w obu źródłach (Ronaldo Afonso / Ronaldo
        # Lumungo) – jedyny zawodnik bez pary ze wspólnym członem i tą samą
        # liczbą strzałów
        for gracz, k in bez_pary:
            kand = [i for i in sklad if i not in pary and _tokeny(gracz) & _tokeny(zawodnicy[i]["name"])
                    and float(zawodnicy[i]["staty"].get("shots") or 0) == k.get("shots", 0)]
            if len(kand) != 1:
                return f"bez pary: {gracz}"
            pary[kand[0]] = k
    for i, z in enumerate(zawodnicy):
        st = z.get("staty")
        if not st:
            continue
        k = pary.get(i, Counter())
        if float(st.get("shots") or 0) != k.get("shots", 0):
            return f"strzały {z['name']}: 365 {st.get('shots')} / relacja {k.get('shots', 0)}"
        if float(st.get("sot") or 0) != k.get("sot", 0) and k.get("_mapowe", 0):
            return f"celne {z['name']}: 365 {st.get('sot')} / relacja {k.get('sot', 0)}"
    for s, team in (("home", rekord["home"]["id"]), ("away", rekord["away"]["id"])):
        suma: Counter = Counter()
        for k in (z_relacji.get(s) or {}).values():
            suma.update(k)
        d = (rekord.get("druzyny") or {}).get(str(team)) or {}
        zza = (d.get("all") or {}).get("shots_outside_box")
        if zza is not None and float(zza) != suma["shots_outside_box"]:
            return f"zza pola drużyny {team}: 365 {zza} / relacja {suma['shots_outside_box']}"
        fh = (d.get("h1") or {}).get("shots")
        if fh is not None and float(fh) != suma["fh_shots"]:
            return f"1. połowa drużyny {team}: 365 {fh} / relacja {suma['fh_shots']}"
    for i, z in enumerate(zawodnicy):
        if z.get("staty"):
            k = pary.get(i, Counter())
            for r in RYNKI:
                z["staty"][r] = float(k.get(r, 0))
    return ""


def latka(rekord: dict, dane: dict | None) -> str:
    """Łatka na rekordzie bez mapy: "" = wpisana (`mapa_strzalow` True,
    `mapa_zrodlo` "bbc", bez współrzędnych strzałów), inaczej powód."""
    if not dane:
        return "brak relacji"
    if rekord.get("mapa_strzalow") or not rekord.get("staty_zawodnikow"):
        return "nie dotyczy"
    rel = strzaly(dane.get("wpisy") or [], dane.get("mecz") or {})
    powod = "relacja niepełna" if rel is None else scal(rekord, rel)
    if powod:
        licz["odrzucona"] += 1
        rekord["mapa_bbc_odrzucona"] = powod
        return powod
    licz["latka"] += 1
    rekord["mapa_strzalow"] = True
    rekord["mapa_zrodlo"] = "bbc"
    return ""
