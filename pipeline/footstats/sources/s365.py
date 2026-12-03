"""Źródło meczów: 365scores — zastępca FotMob od 03.12.2026 (FotMob: 401 od 01.12).

PO CO. 01.12 ~09:40 UTC FotMob zaczął wymagać podpisu zapytań („x-mas”),
który generuje ich strona w przeglądarce – podrabiać go nie wolno, więc
źródło odpadło (tak samo z domu). 365scores (`webws.365scores.com`) odpowiada
na zwykłe zapytania z naszym nagłówkiem i ma to, czego używamy: terminarz,
składy przewidywane i ogłoszone, niedostępnych, sędziego, statystyki drużyn
(też per połowa) i zawodników, a w ~30 ligach mapę strzałów (zza pola,
głową). Zgodność z FotMob na 55 meczach listopada: strzały, celne, faule,
kartki zawodników 99%+, minuty 99,2%, rożne drużyn 100%.

JAK UDAJEMY MODUŁ FotMob. Reszta pipeline'u (`wlasny_statshub`, `fm_baza`,
`baza_meczow`, mapa tożsamości) zna numery FotMob. Ten moduł oddaje te same
funkcje i ten sam kształt (`mecze_dnia`, `szczegoly_meczu` + `mecz_do_bazy`,
`przed_meczem` = przycięte `matchDetails`) w PRZESTRZENI NUMERÓW FotMob:
  * drużyna / rozgrywki / zawodnik / sędzia znany z FotMob → jego numer
    FotMob (most `s365_most`, budowany z meczów listopada obecnych w obu
    źródłach – `jobs/s365_most.py`); wtedy mapa tożsamości (FotMob →
    Sofascore) i cała historia działają bez zmian,
  * nowy (bez pary) → `PRZESUNIECIE + numer 365` (numery FotMob < 1,1·10⁹),
  * mecz → zawsze `PRZESUNIECIE + numer 365`; typ sprzed przełączenia
    (mecz FotMob) łączy z nim `tozsamosc.dopasuj_mecze_znane` (nazwy + start).

JAK GRAMY ZE ŹRÓDŁEM – jak z FotMob: mały, równy ruch (odstęp + rozrzut),
twardy limit zapytań na proces, odmowa = pauza do końca procesu, zwykłe
zapytania z własnym nagłówkiem – bez podszywania się pod przeglądarkę i bez
obchodzenia zabezpieczeń.

Kształty odpowiedzi (sprawdzone na żywo 03.12, ~600 meczów z 19.11–03.12):
  * `games/allscores/?sports=1&startDate=DD/MM/RRRR` → games[] {id, startTime,
    statusGroup (2 przed, 3 trwa, 4 po), statusText, competitionId,
    home/awayCompetitor {id, name, score}}, competitions[], countries[],
  * `game/?gameId=` → game {stages (9 = po 90 min, 10 dogrywka, 11 karne),
    officials, members (id → nazwisko), home/awayCompetitor.lineups {status
    Confirmed/NotConfirmed, members [status Starting/Substitute/Missing/
    Doubtful/Management, substitution {playerId zmieniony, time} u
    wchodzącego, stats [{name, value}] – brak pola = 0], injury}, events
    (kartki, zmiany, gole), chartEvents {events: strzały [playerId,
    competitorNum, status 6/8 = połowy, outcome 0 gol / 1 niecelny / 2
    obroniony / 3 słupek / 4 zablokowany, bodyPart, side = % długości boiska
    (bramka rywala 100), line = % szerokości, subType], statuses, eventSubTypes}},
  * `game/stats/?games=&filterId=6|8` → statistics [{id, competitorId, value}]
    (jeden mecz na zapytanie – lista numerów oddaje tylko pierwszy).
"""

from __future__ import annotations

import random
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from curl_cffi import requests

from .. import diagnostyka
from . import bbc_opta

BASE = "https://webws.365scores.com/web"
# doba terminarza = doba UTC (jak `fotmob.mecze_dnia` z `by_date`)
Q = {"appTypeId": 5, "langId": 1, "timezoneName": "UTC", "userCountryId": 1}
HEADERS = {"Accept": "application/json", "User-Agent": "footstats-pipeline/1.0"}

ODSTEP_S = 1.6
ROZRZUT_S = 0.8
# mecz zakończony = 3 zapytania (mecz + statystyki całości + 1. połowy;
# dogrywka 4), FotMob – 1. Limit na proces odpowiednio większy
LIMIT_ZAPYTAN = 1600
TIMEOUT_S = 30
PAUZA_PONOWIENIA_S = 10
KODY_ODMOWY = {401, 403, 429}
ZNAKI_WYZWANIA = ("just a moment", "challenge-platform", "cf-mitigated", "captcha")

# numery 365 bez pary w FotMob → przestrzeń numerów FotMob (FotMob < 1,1·10⁹;
# mecze banku 3·10⁹, zastępcze mapy tożsamości 4·10⁹ – patrz tozsamosc.ZASTEPCZY)
PRZESUNIECIE = 2_000_000_000
KLUCZ_MOSTU = "s365_most"


class Odmowa(RuntimeError):
    """Źródło odmówiło (albo wcześniej w tym procesie odmówiło) — nie pytamy dalej."""


class Limit(RuntimeError):
    """Przekroczony LIMIT_ZAPYTAN w procesie — błąd w kodzie wołającym."""


# interfejs modułu `fotmob` – wołający łapią `src.FotmobOdmowa, src.FotmobLimit`
FotmobOdmowa = Odmowa
FotmobLimit = Limit

_stan: dict = {"wstrzymany": None, "ostatnie": 0.0}
_licznik: Counter = Counter()
_cache: dict[str, dict] = {}


def statystyki() -> dict:
    return {"zapytania": _licznik["zapytania"], "z_pamieci": _licznik["z_pamieci"],
            "ponowienia": _licznik["ponowienia"], "odmowa": _stan["wstrzymany"],
            **({"bbc": bbc_opta.statystyki()} if bbc_opta.statystyki()["zapytania"] else {})}


def wyczysc() -> None:
    _stan.update(wstrzymany=None, ostatnie=0.0)
    _licznik.clear()
    _cache.clear()


def _odczekaj() -> None:
    teraz = time.monotonic()
    czekaj = _stan["ostatnie"] + ODSTEP_S + random.uniform(0, ROZRZUT_S) - teraz
    if czekaj > 0:
        time.sleep(czekaj)
    _stan["ostatnie"] = time.monotonic()


def _to_odmowa(r) -> str | None:
    kod = getattr(r, "status_code", None)
    if kod in KODY_ODMOWY:
        return f"HTTP {kod}"
    h = getattr(r, "headers", None) or {}
    if h.get("cf-mitigated"):
        return "cf-mitigated"
    if "html" in str(h.get("content-type", "")):
        tekst = (getattr(r, "text", "") or "")[:3000].lower()
        if any(z in tekst for z in ZNAKI_WYZWANIA):
            return "strona wyzwania"
    return None


def _get(sciezka: str, **params) -> dict:
    q = "&".join(f"{k}={v}" for k, v in {**Q, **params}.items())
    url = f"{BASE}/{sciezka}?{q}"
    if url in _cache:
        _licznik["z_pamieci"] += 1
        return _cache[url]
    if _stan["wstrzymany"]:
        raise Odmowa(f"365scores wstrzymany w tym procesie ({_stan['wstrzymany']})")
    blad = None
    for proba in range(2):
        if _licznik["zapytania"] >= LIMIT_ZAPYTAN:
            raise Limit(f"przekroczony limit {LIMIT_ZAPYTAN} zapytań 365scores w procesie")
        _odczekaj()
        _licznik["zapytania"] += 1
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT_S)
        except Exception as e:                                  # timeout, sieć
            blad = e
        else:
            powod = _to_odmowa(r)
            if powod:
                _stan["wstrzymany"] = powod
                diagnostyka.cichy("s365", "odmowa", RuntimeError(f"{powod}: {sciezka}"))
                raise Odmowa(f"365scores odmówił ({powod}) na {sciezka}")
            if getattr(r, "status_code", 200) >= 500:
                blad = RuntimeError(f"HTTP {r.status_code}")
            else:
                r.raise_for_status()
                dane = r.json()
                _cache[url] = dane
                return dane
        if proba == 0:
            _licznik["ponowienia"] += 1
            time.sleep(PAUZA_PONOWIENIA_S)
    raise RuntimeError(f"365scores nie odpowiedział na {sciezka}: {blad!r}")


# ------------------------------------------------------------------ most ----
class Most:
    """Numery 365 → numery FotMob (zapis `s365_most`).

    druzyny {cid: [fm, nazwa FotMob]}, ligi {comp: [liga_id, liga_grupa,
    nazwa, kraj]} – jak w rekordach FotMob, zawodnicy / sedziowie {numer 365:
    [fm, nazwa FotMob] | 0}. 0 = sprawdzony, bez pary – decyzja stała
    (zawodnik zostaje przy numerze `PRZESUNIECIE + numer 365`).

    Zawodników i sędziów łączymy przy pierwszym spotkaniu, po nazwisku
    (`tozsamosc.podobienstwo_nazwisk` ≥ PROG_NAZWISKA, jednoznacznie, 1:1):
    najpierw w kadrze drużyny FotMob z bazy (`przygotuj`), potem pełna nazwa
    jedyna w całej bazie (transfer). Bez wczytanej bazy nie decydujemy."""

    def __init__(self, dane: dict | None = None):
        d = dane or {}
        self.druzyny = {int(k): list(v) for k, v in (d.get("druzyny") or {}).items()}
        self.ligi = {int(k): list(v) for k, v in (d.get("ligi") or {}).items()}
        self.zawodnicy = {int(k): (list(v) if v else 0) for k, v in (d.get("zawodnicy") or {}).items()}
        self.sedziowie = {int(k): (list(v) if v else 0) for k, v in (d.get("sedziowie") or {}).items()}
        self.raport = dict(d.get("raport") or {})
        self.kadry: dict[int, list[tuple[int, str]]] = {}
        self.indeks: dict[str, set[int]] = {}
        self.sedz_fm: dict[int, str] = {}
        self.zmieniony = False
        self.licz: Counter = Counter()

    def do_zapisu(self) -> dict:
        return {"wersja": 1,
                "druzyny": {str(k): v for k, v in sorted(self.druzyny.items())},
                "ligi": {str(k): v for k, v in sorted(self.ligi.items())},
                "zawodnicy": {str(k): v for k, v in sorted(self.zawodnicy.items())},
                "sedziowie": {str(k): v for k, v in sorted(self.sedziowie.items())},
                "raport": self.raport}

    def przygotowany(self) -> bool:
        return bool(self.kadry)

    def przygotuj(self, baza: dict[int, dict]) -> None:
        """Kadry drużyn FotMob, indeks pełnych nazw i sędziowie z bazy meczów
        (zapis zwięzły `baza_meczow`). Wiersze z numerami 365 bez pary
        (≥ PRZESUNIECIE) pomijamy – to już decyzje mostu."""
        from ..tozsamosc import norm_nazwy
        kadry: dict[int, dict[int, str]] = defaultdict(dict)
        indeks: dict[str, set[int]] = defaultdict(set)
        sedz: dict[int, str] = {}
        for z in (baza or {}).values():
            for w in z.get("zawodnicy") or []:
                pid, nazwa, team = int(w[0] or 0), str(w[1] or ""), int(w[2] or 0)
                if 0 < pid < PRZESUNIECIE and 0 < team < PRZESUNIECIE and nazwa:
                    kadry[team][pid] = nazwa
                    indeks[norm_nazwy(nazwa)].add(pid)
            s = z.get("sedzia") or {}
            if s.get("id") and s.get("nazwa") and int(s["id"]) < PRZESUNIECIE:
                sedz[int(s["id"])] = str(s["nazwa"])
        self.kadry = {t: sorted(v.items()) for t, v in kadry.items()}
        self.indeks = dict(indeks)
        self.sedz_fm = sedz
        self._uzyci = {v[0] for v in self.zawodnicy.values() if v}
        self._uzyci_sedz = {v[0] for v in self.sedziowie.values() if v}

    # --- numery -------------------------------------------------------------
    def druzyna(self, cid: int, nazwa: str = "") -> tuple[int, str]:
        e = self.druzyny.get(int(cid))
        if e:
            return int(e[0]), str(e[1] or nazwa)
        return PRZESUNIECIE + int(cid), nazwa

    def liga(self, comp: int, nazwa: str = "", kraj: str = "") -> tuple[int, int, str, str]:
        e = self.ligi.get(int(comp))
        if e:
            return int(e[0]), int(e[1]), str(e[2] or nazwa), str(e[3] or kraj)
        return PRZESUNIECIE + int(comp), PRZESUNIECIE + int(comp), nazwa, kraj

    def zawodnik(self, pid: int, nazwa: str, druzyna_fm: int) -> tuple[int, str]:
        """(numer w przestrzeni FotMob, nazwisko do rekordu). Para → nazwisko
        FotMob (mapa tożsamości porównuje wiersz z nazwiskiem przy numerze)."""
        from ..tozsamosc import PROG_NAZWISKA, norm_nazwy, podobienstwo_nazwisk
        pid = int(pid)
        e = self.zawodnicy.get(pid)
        if e is not None:
            return (int(e[0]), str(e[1])) if e else (PRZESUNIECIE + pid, nazwa)
        if not self.kadry or not nazwa:
            self.licz["zawodnik_bez_decyzji"] += 1
            return PRZESUNIECIE + pid, nazwa
        oc = sorted(((podobienstwo_nazwisk(nazwa, n), fm, n) for fm, n in self.kadry.get(int(druzyna_fm), ())
                     if fm not in self._uzyci), reverse=True)
        wybor = None
        if oc and oc[0][0] >= PROG_NAZWISKA:
            if len(oc) > 1 and oc[1][0] == oc[0][0]:
                self.licz["zawodnik_niejednoznaczny"] += 1
            else:
                wybor = (oc[0][1], oc[0][2])
                self.licz["zawodnik_para_kadra"] += 1
        if wybor is None:
            n = norm_nazwy(nazwa)
            obcy = [fm for fm in self.indeks.get(n, ()) if fm not in self._uzyci]
            if len(obcy) == 1 and len(n.split()) >= 2 and len(self.indeks.get(n, ())) == 1:
                wybor = (obcy[0], next(nm for fm, nm in self.kadry_wszystkie() if fm == obcy[0]))
                self.licz["zawodnik_para_nazwa"] += 1
        self.zmieniony = True
        if wybor is None:
            self.zawodnicy[pid] = 0
            self.licz["zawodnik_bez_pary"] += 1
            return PRZESUNIECIE + pid, nazwa
        self.zawodnicy[pid] = [int(wybor[0]), str(wybor[1])]
        self._uzyci.add(int(wybor[0]))
        return int(wybor[0]), str(wybor[1])

    def kadry_wszystkie(self):
        for lst in self.kadry.values():
            yield from lst

    def sedzia(self, aid: int, nazwa: str) -> int:
        from ..tozsamosc import PROG_NAZWISKA, podobienstwo_nazwisk
        aid = int(aid)
        e = self.sedziowie.get(aid)
        if e is not None:
            return int(e[0]) if e else PRZESUNIECIE + aid
        if not self.sedz_fm or not nazwa:
            return PRZESUNIECIE + aid
        oc = sorted(((podobienstwo_nazwisk(nazwa, n), fm, n) for fm, n in self.sedz_fm.items()
                     if fm not in self._uzyci_sedz), reverse=True)
        self.zmieniony = True
        if oc and oc[0][0] >= PROG_NAZWISKA and not (len(oc) > 1 and oc[1][0] >= PROG_NAZWISKA):
            self.sedziowie[aid] = [int(oc[0][1]), str(oc[0][2])]
            self._uzyci_sedz.add(int(oc[0][1]))
            return int(oc[0][1])
        self.sedziowie[aid] = 0
        return PRZESUNIECIE + aid

    def scal(self, inny: "Most") -> None:
        """Dopisz decyzje z `inny` (świeży odczyt przed zapisem) – istniejące
        u nas zostają; ich decyzja wygrywa tylko tam, gdzie my nie mamy żadnej."""
        for nasze, ich in ((self.druzyny, inny.druzyny), (self.ligi, inny.ligi),
                           (self.zawodnicy, inny.zawodnicy), (self.sedziowie, inny.sedziowie)):
            for k, v in ich.items():
                nasze.setdefault(k, v)


_MOST = Most()


def most() -> Most:
    return _MOST


def ustaw_most(m: Most) -> None:
    global _MOST
    _MOST = m


def wczytaj_most() -> bool:
    """Most ze stanu. Awaria odczytu = False i pusty most (wszystko dostaje
    numery zastępcze 365) – wołający decyduje, czy może tak liczyć."""
    from .. import supa
    dane, ok = supa.get_key_ok(KLUCZ_MOSTU)
    ustaw_most(Most(dane if ok else None))
    _MOST.wczytany = bool(ok)
    return bool(ok)


def zapisz_most() -> bool | None:
    """Zapisz nowe decyzje (odczyt tuż przed zapisem i scalenie – most piszą
    cykl, rozliczanie i baza). None = nic nowego albo most nie był wczytany."""
    from .. import supa
    if not _MOST.zmieniony or not getattr(_MOST, "wczytany", False):
        return None
    b = supa._backend(KLUCZ_MOSTU)
    if hasattr(b, "wyczysc_pamiec"):
        b.wyczysc_pamiec()
    dane, ok = supa.get_key_ok(KLUCZ_MOSTU)
    if not ok:
        return False
    _MOST.scal(Most(dane))
    wynik = bool(supa.put_key(KLUCZ_MOSTU, _MOST.do_zapisu()))
    if wynik:
        _MOST.zmieniony = False
    return wynik


# ---------------------------------------------------------------- status ----
_KONIEC = {"ended": "FT", "just ended": "FT", "after et": "AET", "after extra time": "AET",
           "after penalties": "Pen", "after pen.": "Pen", "after pens": "Pen"}


def status_meczu(g: dict) -> tuple[str, str]:
    """(status w słowniku statshub, powód jak FotMob FT/AET/Pen/PP/Can/Ab)."""
    txt = str(g.get("statusText") or "").strip().lower()
    grupa = int(g.get("statusGroup") or 0)
    if txt in _KONIEC:
        return "finished", _KONIEC[txt]
    if txt == "postponed":
        return "postponed", "PP"
    if txt in ("cancelled", "canceled", "awarded"):
        # walkower – bukmacher zwraca stawki jak przy odwołanym
        return "canceled", "Can"
    if txt in ("abandoned", "suspended", "interrupted"):
        return "abandoned", "Ab"
    if grupa == 2:
        return "notstarted", ""
    if grupa == 3:
        return "inprogress", ""
    # nieznany status po meczu (grupa 4) – nie zgadujemy „zakończony”
    return "inprogress", txt[:12]


def _ts(start) -> int:
    try:
        return int(datetime.fromisoformat(str(start).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return 0


# -------------------------------------------------------------- terminarz ----
def mecze_dnia(data: str) -> list[dict]:
    """Mecze doby UTC `RRRRMMDD` – ten sam kształt co `fotmob.mecze_dnia`
    (numery w przestrzeni FotMob, patrz nagłówek modułu); plus `gid` = numer 365."""
    d = datetime.strptime(str(data), "%Y%m%d").strftime("%d/%m/%Y")
    odp = _get("games/allscores/", sports=1, startDate=d, endDate=d, onlyMajorGames="false", withTop="true")
    ligi = {int(c["id"]): c for c in odp.get("competitions") or [] if c.get("id") is not None}
    kraje = {int(k["id"]): str(k.get("name") or "") for k in odp.get("countries") or [] if k.get("id") is not None}
    out = []
    for g in odp.get("games") or []:
        if int(g.get("sportId") or 1) != 1 or not g.get("id"):
            continue
        h, a = g.get("homeCompetitor") or {}, g.get("awayCompetitor") or {}
        if not h.get("id") or not a.get("id"):
            continue
        c = ligi.get(int(g.get("competitionId") or 0)) or {}
        liga_id, grupa, liga, kraj = _MOST.liga(int(g.get("competitionId") or 0), str(c.get("name") or ""),
                                                kraje.get(int(c.get("countryId") or 0), ""))
        hid, hn = _MOST.druzyna(h["id"], str(h.get("name") or ""))
        aid, an = _MOST.druzyna(a["id"], str(a.get("name") or ""))
        status, powod = status_meczu(g)
        out.append({"id": PRZESUNIECIE + int(g["id"]), "gid": int(g["id"]), "start_ts": _ts(g.get("startTime")),
                    "home_id": hid, "home": hn, "away_id": aid, "away": an,
                    "liga_id": liga_id, "liga_grupa": grupa, "liga": liga, "kraj": kraj,
                    "status": status, "powod": powod})
    return out


# ------------------------------------------------------------ szczegóły ----
def _gid(mecz_id: int) -> int:
    m = int(mecz_id)
    if m < PRZESUNIECIE:
        raise ValueError(f"mecz {m} to numer FotMob – 365scores go nie zna")
    return m - PRZESUNIECIE


def szczegoly_meczu(mecz_id: int) -> dict:
    """Surowe dane meczu: {"game", "stats": {"all", "h1", "h2"}, "competitions",
    "countries"}. Statystyki drużyn tylko po meczu (całość + 1. połowa; 2. połowa
    osobno tylko przy dogrywce – bez niej 2. połowa = całość − 1. połowa)."""
    gid = _gid(mecz_id)
    odp = _get("game/", gameId=gid)
    g = odp.get("game") or {}
    out = {"game": g, "stats": {}, "competitions": odp.get("competitions") or [],
           "countries": odp.get("countries") or []}
    status, powod = status_meczu(g)
    if status == "finished" and g.get("hasStats") is not False:
        out["stats"]["all"] = _get("game/stats/", games=gid).get("statistics") or []
        if out["stats"]["all"]:
            out["stats"]["h1"] = _get("game/stats/", games=gid, filterId=6).get("statistics") or []
            if powod in ("AET", "Pen") and _ma_dogrywke(g):
                out["stats"]["h2"] = _get("game/stats/", games=gid, filterId=8).get("statistics") or []
    # Ekstraklasa i Szkocja: 365 nie ma tam mapy strzałów – relacja Opta z BBC
    # (rynki zza pola / głową / 1. połowa zawodników, `bbc_opta`)
    comp = int(g.get("competitionId") or 0)
    if status == "finished" and comp in bbc_opta.LIGI_365 and out["stats"].get("all") and not _mapa(g)[1]:
        try:
            out["bbc"] = bbc_opta.pobierz(comp, _ts(g.get("startTime")),
                                          (g.get("homeCompetitor") or {}).get("name") or "",
                                          (g.get("awayCompetitor") or {}).get("name") or "")
        except Exception as e:      # BBC nie blokuje meczu: zapis bez mapy, jak dotąd
            bbc_opta.licz["blad"] += 1
            diagnostyka.cichy("s365", "bbc_opta", e)
    return out


def _ma_dogrywke(g: dict) -> bool:
    """Prawdziwa dogrywka (etap 10) – karne zaraz po 90 min (Leagues Cup) jej nie mają."""
    return any(int(s.get("id") or 0) == 10 for s in g.get("stages") or [])


def _wynik_etapu(g: dict, etap: int) -> tuple[int, int] | None:
    for s in g.get("stages") or []:
        if int(s.get("id") or 0) == etap and s.get("homeCompetitorScore") is not None:
            return int(s["homeCompetitorScore"] or 0), int(s.get("awayCompetitorScore") or 0)
    return None


def _liczba(v) -> float | None:
    """'63%' → 63, '1.41' → 1.41, \"90'\" → 90, '3/7' → 3, '5 (25%)' → 5."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().split()[0] if str(v).strip() else ""
    s = s.split("/")[0].split("+")[0].rstrip("%'")
    try:
        return float(s)
    except ValueError:
        return None


def _druga_liczba(v) -> float | None:
    """'3/7' → 7 (próby); bez ukośnika – sama liczba."""
    s = str(v or "").split()[0] if str(v or "").strip() else ""
    if "/" in s:
        try:
            return float(s.split("/")[1])
        except ValueError:
            return None
    return _liczba(v)


# statystyka zawodnika 365 → nasz kod (brak pola u zawodnika z pełnymi
# statystykami = 0). Odbiory = PRÓBY (druga liczba „Tackles Won x/y”): z „Tackles”
# FotMob zgodne w 82%, wygrane – w 66% (55 meczów listopada)
POLA_ZAWODNIKA = {
    "Fouls Made": ("fouls_committed", _liczba), "Was Fouled": ("fouls_won", _liczba),
    "Tackles Won": ("tackles", _druga_liczba), "Interceptions": ("interceptions", _liczba),
    "Offsides": ("offsides", _liczba), "Successful Dribbles": ("dribbles_won", _liczba),
    "Goals": ("goals", _liczba), "Assists": ("assists", _liczba), "Expected Goals": ("xg", _liczba),
    "Passes Into Final Third": ("passes_final_third", _liczba),
}
POLA_STRZALOW = {"Total Shots": "shots", "Shots On Target": "sot", "Shots Off Target": "shots_off_target",
                 "Shots Blocked": "shots_blocked"}
# pole, którego obecność znaczy „zawodnik ma pełne statystyki” (ligi bez nich
# mają u zawodnika tylko Minutes / Goals / Assists)
POLE_PELNYCH = "Total Shots"

# statystyka drużyny 365 (id) → nasz kod (`fotmob.POLA_DRUZYNY`); dotyków
# w polu karnym rywala 365 nie podaje. Odbiory (51, „x/y”) = próby, jak
# u zawodników – Everton 29.11: 365 „10/23”, FotMob 23
POLA_DRUGA_LICZBA = {51}
POLA_DRUZYNY = {3: "shots", 4: "sot", 5: "shots_off_target", 6: "shots_blocked", 146: "shots_inside_box",
                147: "shots_outside_box", 8: "corners", 12: "fouls", 1: "yellow_cards", 2: "red_cards",
                9: "offsides", 10: "possession", 76: "xg", 51: "tackles", 41: "interceptions",
                23: "saves", 52: "accurate_crosses"}
# liczniki, których brak przy meczu z pełnymi statystykami znaczy 0 (365 nie
# podaje pola, gdy obie drużyny mają zero kartek)
ZERO_GDY_BRAK = ("yellow_cards", "red_cards")
NIE_SUMUJ = ("possession", "xg")

POZYCJE = {"Goalkeeper": "G", "Defender": "D", "Midfielder": "M", "Attacker": "F"}

# mapa strzałów: część ciała i sytuacja w nazwach FotMob (`strzaly`, bank stylu)
CIALO = {"Header": "Header", "Left foot": "LeftFoot", "Left Foot": "LeftFoot", "Right Foot": "RightFoot",
         "Right foot": "RightFoot"}
SYTUACJE = {"Fast Break": "FastBreak", "Set Piece": "SetPiece", "From Corner": "FromCorner",
            "Free Kick": "FreeKick", "Regular Play": "RegularPlay", "Assisted": "RegularPlay",
            "Throw In": "ThrowInSetPiece", "Penalty": "Penalty"}
OKRESY_REGULARNE = {"FirstHalf": 1, "SecondHalf": 2}
# pole karne: `side` ≥ 83 (% długości boiska) i `line` 20,4–79,6 (szerokość
# pola 40,3 m z 68 m – strzał z boku przy linii końcowej jest spoza pola).
# Dobrane na 2793 zawodnikach z mapą w obu źródłach (223 mecze 19.11–01.12):
# zza pola zgodne z FotMob w 99,4% (próg 84,3 = 16,5 m z 105 m – tylko 97,9%;
# 365 mierzy długość boiska inaczej niż metry FotMob)
PROG_POLA = 83.0
POLE_SZEROKOSC = (20.4, 79.6)
RYNKI_Z_MAPY = ("shots_outside_box", "sot_outside_box", "headed_shots", "headed_sot", "fh_shots", "fh_sot")


def _w_polu(side, line) -> bool:
    try:
        s, ln = float(side), float(line)
    except (TypeError, ValueError):
        return False
    return s >= PROG_POLA and POLE_SZEROKOSC[0] <= ln <= POLE_SZEROKOSC[1]


def _nazwy_zawodnikow(g: dict) -> dict[int, str]:
    return {int(m["id"]): str(m.get("name") or "") for m in g.get("members") or [] if m.get("id")}


def _staty_druzyn(lista: list, cid_na_fm: dict[int, int]) -> dict[int, dict]:
    """statistics [{id, competitorId, value}] → {drużyna fm: {kod: liczba}}."""
    out: dict[int, dict] = {t: {} for t in cid_na_fm.values()}
    obecne = set()
    for x in lista or []:
        kod = POLA_DRUZYNY.get(int(x.get("id") or 0))
        t = cid_na_fm.get(int(x.get("competitorId") or 0))
        if not kod or t is None:
            continue
        v = (_druga_liczba if int(x.get("id") or 0) in POLA_DRUGA_LICZBA else _liczba)(x.get("value"))
        if v is not None:
            out[t].setdefault(kod, v)
            obecne.add(kod)
    if not obecne:
        return {}
    # pole podane dla jednej drużyny = druga ma 0; kartki przy pełnych statystykach – 0
    pelne = {"shots", "corners"} <= obecne
    for kod in obecne | (set(ZERO_GDY_BRAK) if pelne else set()):
        for t in out:
            out[t].setdefault(kod, 0.0)
    return out


def _mapa(g: dict) -> tuple[list[dict], bool]:
    """Strzały czasu regularnego bez samobójów: [{pid, num, celny, zablok, w_polu,
    glowa, okres, min, gol, syt, cialo, side, line}], czy mecz ma mapę."""
    ce = g.get("chartEvents") or {}
    zd = ce.get("events") or []
    okresy = {int(s["id"]): OKRESY_REGULARNE.get(str(s.get("aliasName") or ""))
              for s in ce.get("statuses") or [] if s.get("id") is not None}
    okresy = {k: v for k, v in okresy.items() if v} or {6: 1, 8: 2}
    podtypy = {int(s["value"]): str(s.get("name") or "") for s in ce.get("eventSubTypes") or []
               if s.get("value") is not None}
    out = []
    for e in zd:
        okres = okresy.get(int(e.get("status") or 0))
        syt = podtypy.get(int(e["subType"])) if e.get("subType") is not None else "Regular Play"
        if okres is None or syt == "Own Goal" or not e.get("playerId"):
            continue
        wynik = int((e.get("outcome") or {}).get("id") if (e.get("outcome") or {}).get("id") is not None else -1)
        gol, obr, zab = wynik == 0, wynik == 2, wynik == 4
        out.append({"pid": int(e["playerId"]), "num": int(e.get("competitorNum") or 0),
                    "celny": gol or obr, "zablok": zab, "w_polu": _w_polu(e.get("side"), e.get("line")),
                    "glowa": e.get("bodyPart") == "Header", "okres": okres,
                    "min": int(_liczba(e.get("time")) or 0), "gol": gol,
                    "syt": SYTUACJE.get(syt or "Regular Play", "RegularPlay"),
                    "cialo": CIALO.get(str(e.get("bodyPart") or ""), "OtherBodyPart"),
                    "side": e.get("side"), "line": e.get("line")})
    jest = len(zd) > 0 and any(e.get("bodyPart") not in (None, "", "-") for e in zd) \
        and any(e.get("side") is not None for e in zd)
    return out, jest


def mecz_do_bazy(dane: dict) -> dict:
    """`szczegoly_meczu` → rekord bazy meczów w kształcie `fotmob.mecz_do_bazy`
    (numery w przestrzeni FotMob przez most)."""
    g = dane.get("game") or {}
    hc, ac = g.get("homeCompetitor") or {}, g.get("awayCompetitor") or {}
    hid, hn = _MOST.druzyna(int(hc.get("id") or 0), str(hc.get("name") or ""))
    aid, an = _MOST.druzyna(int(ac.get("id") or 0), str(ac.get("name") or ""))
    cid_na_fm = {int(hc.get("id") or 0): hid, int(ac.get("id") or 0): aid}
    num_na_fm = {1: hid, 2: aid}
    status, powod = status_meczu(g)
    dogrywka = powod in ("AET", "Pen")
    ligi = {int(c["id"]): c for c in dane.get("competitions") or [] if c.get("id") is not None}
    kraje = {int(k["id"]): str(k.get("name") or "") for k in dane.get("countries") or [] if k.get("id") is not None}
    c = ligi.get(int(g.get("competitionId") or 0)) or {}
    liga_id, grupa, liga, kraj = _MOST.liga(int(g.get("competitionId") or 0),
                                            str(c.get("name") or g.get("competitionDisplayName") or ""),
                                            kraje.get(int(c.get("countryId") or 0), ""))
    po90 = _wynik_etapu(g, 9)
    po_dogrywce = _wynik_etapu(g, 10)
    koncowy = po_dogrywce or po90 or (int(_liczba(hc.get("score")) or 0), int(_liczba(ac.get("score")) or 0))
    if not dogrywka and po90:
        koncowy = po90

    # --- drużyny --------------------------------------------------------------
    st = dane.get("stats") or {}
    okresy = {k: _staty_druzyn(st.get(k) or [], cid_na_fm) for k in ("all", "h1", "h2")}
    druzyny: dict[str, dict] = {str(hid): {}, str(aid): {}}
    for okres, wart in okresy.items():
        for t, d in wart.items():
            if d:
                druzyny[str(t)][okres] = d
    for t in (hid, aid):
        d = druzyny[str(t)]
        if "all" in d and "h1" in d and "h2" not in d and not _ma_dogrywke(g):
            # bez dogrywki 2. połowa = całość − 1. połowa (bez posiadania i xG)
            d["h2"] = {k: max(v - d["h1"].get(k, 0.0), 0.0) for k, v in d["all"].items()
                       if k not in NIE_SUMUJ and k in d["h1"]}

    # --- skład, zmiany, kartki ------------------------------------------------
    nazwy = _nazwy_zawodnikow(g)
    sklad: dict[int, dict] = {}
    wszedl: dict[int, int] = {}
    zszedl: dict[int, int] = {}
    zmiana_za: dict[int, int] = {}
    zmiana_przez: dict[int, int] = {}
    for strona, t in ((hc, hid), (ac, aid)):
        for m in ((strona.get("lineups") or {}).get("members")) or []:
            if not m.get("id") or m.get("statusText") not in ("Starting", "Substitute"):
                continue
            pid = int(m["id"])
            s = {str(x.get("name")): x.get("value") for x in m.get("stats") or []}
            sklad[pid] = {"team": t, "start": m.get("statusText") == "Starting", "s": s,
                          "poz": POZYCJE.get(str((m.get("position") or {}).get("name") or ""), "M")}
            zm = m.get("substitution") or {}
            if zm.get("playerId"):
                # zmiana zapisana u WCHODZĄCEGO: playerId = zmieniony
                z = int(zm["playerId"])
                minuta = int(_liczba(zm.get("time")) or 0)
                wszedl[pid], zszedl[z] = minuta, minuta
                zmiana_za[pid], zmiana_przez[z] = z, pid
    zolte: Counter = Counter()
    czerwone: Counter = Counter()
    for e in g.get("events") or []:
        typ = str((e.get("eventType") or {}).get("name") or "")
        if not e.get("playerId"):
            continue
        if typ == "Yellow Card":
            zolte[int(e["playerId"])] += 1
        elif typ == "Red Card":
            czerwone[int(e["playerId"])] += 1

    # --- mapa strzałów --------------------------------------------------------
    strzaly, jest_mapa = _mapa(g)
    jest_staty = any(POLE_PELNYCH in v["s"] for v in sklad.values())
    if jest_mapa and jest_staty:
        # mapa niepełna (np. same gole) = brak mapy: suma strzałów z mapy musi
        # zgadzać się ze statystyką zawodników (ta zawiera ewentualną dogrywkę)
        z_mapy = Counter(s["pid"] for s in strzaly)
        ze_stat = sum(_liczba(v["s"].get(POLE_PELNYCH)) or 0 for v in sklad.values())
        if sum(z_mapy.values()) < 0.85 * ze_stat - 1:
            jest_mapa = False
    licz_mapy: dict[int, Counter] = defaultdict(Counter)
    if jest_mapa:
        for s in strzaly:
            k = licz_mapy[s["pid"]]
            k["shots"] += 1
            k["sot"] += s["celny"]
            k["shots_blocked"] += s["zablok"]
            k["shots_off_target"] += (not s["celny"] and not s["zablok"])
            if not s["w_polu"]:
                k["shots_outside_box"] += 1
                k["sot_outside_box"] += s["celny"]
            if s["glowa"]:
                k["headed_shots"] += 1
                k["headed_sot"] += s["celny"]
            if s["okres"] == 1:
                k["fh_shots"] += 1
                k["fh_sot"] += s["celny"]

    # --- zawodnicy ------------------------------------------------------------
    numery: dict[int, tuple[int, str]] = {}
    for pid, info in sklad.items():
        numery[pid] = _MOST.zawodnik(pid, nazwy.get(pid, ""), info["team"])
    zawodnicy = []
    for pid, info in sorted(sklad.items()):
        s = info["s"]
        pelne = POLE_PELNYCH in s
        minuty = _liczba(s.get("Minutes"))
        if minuty is None:
            if info["start"]:
                minuty = float(zszedl.get(pid, 90))
            elif pid in wszedl:
                minuty = float(max(90 - wszedl[pid], 1))
            else:
                minuty = 0.0
        staty: dict[str, float | None] = {}
        if pelne:
            for nazwa, (kod, f) in POLA_ZAWODNIKA.items():
                staty[kod] = (f(s[nazwa]) or 0.0) if nazwa in s else 0.0
            if jest_mapa:
                k = licz_mapy.get(pid, Counter())
                for kod in ("shots", "sot", "shots_off_target", "shots_blocked") + RYNKI_Z_MAPY:
                    staty[kod] = float(k.get(kod, 0))
            else:
                for nazwa, kod in POLA_STRZALOW.items():
                    staty[kod] = (_liczba(s[nazwa]) or 0.0) if nazwa in s else 0.0
                for kod in RYNKI_Z_MAPY:
                    staty[kod] = None
        elif minuty == 0 and jest_staty:
            for kod, _f in POLA_ZAWODNIKA.values():
                staty[kod] = 0.0
            for kod in POLA_STRZALOW.values():
                staty[kod] = 0.0
            for kod in RYNKI_Z_MAPY:
                staty[kod] = 0.0 if jest_mapa else None
        if staty or jest_staty:
            staty["yellow_card"] = float(zolte.get(pid, 0))
            staty["red_card"] = float(czerwone.get(pid, 0))
        nr, nazwa = numery[pid]
        zawodnicy.append({
            "pid": nr, "name": nazwa, "team_id": info["team"], "minuty": float(minuty),
            "start": bool(info["start"]), "wszedl": wszedl.get(pid), "zszedl": zszedl.get(pid),
            "poz": info["poz"], "staty": staty or None,
            "zmiana_za": numery[zmiana_za[pid]][0] if pid in zmiana_za and zmiana_za[pid] in numery else None,
            "zmiana_przez": (numery[zmiana_przez[pid]][0]
                             if pid in zmiana_przez and zmiana_przez[pid] in numery else None),
        })

    # --- drużyny: sumy zawodników tylko tam, gdzie 365 nie podaje pola -------
    # (FotMob: pole drużyny miało inną definicję niż statshub; w 365 odbiory
    # drużyny „x/y” = suma prób zawodników FotMob – Everton 29.11: 23 = 23,
    # a suma zawodników 365 gubi próby bez wygranej: 20)
    for t in (hid, aid):
        d = druzyny.setdefault(str(t), {})
        zaw = [z["staty"] for z in zawodnicy if z["team_id"] == t and z["staty"]]
        if jest_staty and zaw and "all" in d:
            for kod in ("tackles", "interceptions", "passes_final_third"):
                d["all"].setdefault(kod, float(sum(s.get(kod) or 0 for s in zaw)))
        if "h1" in d and "h2" in d:
            d["reg"] = {k: d["h1"][k] + d["h2"][k] for k in d["h1"] if k in d["h2"] and k not in NIE_SUMUJ}

    sedzia = None
    for o in g.get("officials") or []:
        if o.get("name"):
            aid_s = int(o.get("athleteId") or o.get("id") or 0)
            sedzia = {"id": _MOST.sedzia(aid_s, str(o["name"])), "nazwa": str(o["name"]), "kraj": None}
            break
    rekord = {
        "id": PRZESUNIECIE + int(g.get("id") or 0),
        "ts": _ts(g.get("startTime")),
        "liga_id": liga_id, "liga_grupa": grupa, "liga": liga, "kraj": kraj,
        "status": status, "powod": powod,
        "home": {"id": hid, "name": hn}, "away": {"id": aid, "name": an},
        "gole": list(koncowy), "gole90": list(po90 or koncowy),
        "dogrywka": dogrywka, "karne": powod == "Pen",
        "sedzia": sedzia,
        "staty_zawodnikow": jest_staty,
        "mapa_strzalow": jest_mapa,
        "druzyny": druzyny,
        "zawodnicy": zawodnicy,
        # [zawodnik, drużyna, x, y (metry jak FotMob: bramka rywala x = 105,
        #  szerokość 68), sytuacja, część ciała, celny, zablokowany, z pola,
        #  połowa, minuta, gol] – jak `fotmob.mecz_do_bazy`
        "strzaly": ([[numery.get(s["pid"], (PRZESUNIECIE + s["pid"], ""))[0], num_na_fm.get(s["num"], 0),
                      round(float(s["side"] or 0) * 1.05, 1), round(float(s["line"] or 0) * 0.68, 1),
                      s["syt"], s["cialo"], int(s["celny"]), int(s["zablok"]), int(s["w_polu"]),
                      s["okres"], s["min"], int(s["gol"])] for s in strzaly] if jest_mapa else []),
    }
    if dane.get("bbc") and not jest_mapa:
        bbc_opta.latka(rekord, dane["bbc"])
    return rekord


# -------------------------------------------------------------- przed meczem ----
# oczekiwany powrót 365 → słowa, które `wlasny_statshub.niedostepny_statshub`
# czyta jako „może zagrać” (doubtful / day to day / back in training)
def _powrot(txt: str) -> str:
    t = str(txt or "")
    if t.lower().startswith("doubtful"):
        return "Doubtful"
    return t


def przed_meczem(mecz_id: int) -> dict:
    """Szczegóły meczu przed gwizdkiem w kształcie `wlasny_statshub.przytnij_przed_meczem`
    (składy, niedostępni, sędzia) – jedno zapytanie."""
    odp = _get("game/", gameId=_gid(mecz_id))
    return przytnij(odp.get("game") or {})


def przytnij(g: dict) -> dict:
    hc, ac = g.get("homeCompetitor") or {}, g.get("awayCompetitor") or {}
    nazwy = _nazwy_zawodnikow(g)
    lu: dict = {}
    statusy = []
    ma_xi = True
    for klucz, strona in (("homeTeam", hc), ("awayTeam", ac)):
        t, _n = _MOST.druzyna(int(strona.get("id") or 0))
        l365 = strona.get("lineups") or {}
        statusy.append(str(l365.get("status") or ""))
        wyj = {"starters": [], "subs": [], "unavailable": []}
        for m in l365.get("members") or []:
            if not m.get("id"):
                continue
            pid = int(m["id"])
            nr, nazwa = _MOST.zawodnik(pid, nazwy.get(pid, ""), t)
            st = str(m.get("statusText") or "")
            if st == "Starting":
                wyj["starters"].append({"id": nr, "name": nazwa})
            elif st == "Substitute":
                wyj["subs"].append({"id": nr, "name": nazwa})
            elif st in ("Missing", "Doubtful"):
                inj = m.get("injury") or {}
                kat = int(inj.get("categoryId") or 0)
                powrot = "Doubtful" if st == "Doubtful" else _powrot(inj.get("expectedReturn"))
                wyj["unavailable"].append({"id": nr, "name": nazwa, "unavailability": {
                    "type": "suspension" if m.get("suspension") or kat == 4 else "injury" if kat in (0, 1) else "other",
                    "expectedReturn": powrot or "Unknown", "expectedReturnDate": None}})
        if len(wyj["starters"]) < 10:
            ma_xi = False
        lu[klucz] = wyj
    typ = ("standard" if ma_xi and all(s == "Confirmed" for s in statusy)
           else "predicted" if ma_xi else "")
    liga_id, grupa, _l, _k = _MOST.liga(int(g.get("competitionId") or 0))
    sedzia = None
    for o in g.get("officials") or []:
        if o.get("name"):
            sedzia = {"id": _MOST.sedzia(int(o.get("athleteId") or o.get("id") or 0), str(o["name"])),
                      "text": str(o["name"]), "stats": []}
            break
    return {"general": {"matchId": PRZESUNIECIE + int(g.get("id") or 0), "parentLeagueId": liga_id,
                        "leagueId": grupa},
            "header": {"teams": [{"id": _MOST.druzyna(int(hc.get("id") or 0))[0]},
                                 {"id": _MOST.druzyna(int(ac.get("id") or 0))[0]}]},
            "content": {"lineup": {"lineupType": typ, **lu},
                        "matchFacts": {"infoBox": {"Referee": sedzia} if sedzia else {}}}}


# ------------------------------------------------------------- budowa mostu ----
def terminarz_zrodlowy(od: str, do: str) -> list[dict]:
    """Mecze 365 z dni [od, do] (RRRRMMDD) w surowych numerach 365 – do budowy
    mostu (`zbuduj_most`). Pusty most w czasie budowy = numery bez przesunięcia
    trzeba odjąć, więc liczymy wprost z odpowiedzi."""
    d = datetime.strptime(od, "%Y%m%d").date()
    koniec = datetime.strptime(do, "%Y%m%d").date()
    out = []
    while d <= koniec:
        s = d.strftime("%d/%m/%Y")
        odp = _get("games/allscores/", sports=1, startDate=s, endDate=s, onlyMajorGames="false", withTop="true")
        ligi = {int(c["id"]): c for c in odp.get("competitions") or [] if c.get("id") is not None}
        kraje = {int(k["id"]): str(k.get("name") or "") for k in odp.get("countries") or [] if k.get("id") is not None}
        for g in odp.get("games") or []:
            h, a = g.get("homeCompetitor") or {}, g.get("awayCompetitor") or {}
            if not g.get("id") or not h.get("id") or not a.get("id"):
                continue
            c = ligi.get(int(g.get("competitionId") or 0)) or {}
            out.append({"id": int(g["id"]), "start_ts": _ts(g.get("startTime")), "home_id": int(h["id"]),
                        "home": str(h.get("name") or ""), "away_id": int(a["id"]), "away": str(a.get("name") or ""),
                        "liga_id": int(g.get("competitionId") or 0), "liga_grupa": int(g.get("competitionId") or 0),
                        "liga": str(c.get("name") or ""), "kraj": kraje.get(int(c.get("countryId") or 0), ""),
                        "status": status_meczu(g)[0]})
        d += timedelta(days=1)
    return out


def zbuduj_most(mecze_365: list[dict], baza: dict[int, dict], stary: Most | None = None) -> tuple[Most, dict]:
    """Drużyny i rozgrywki 365 → FotMob z meczów obecnych w obu źródłach
    (ta sama metoda co mapa FotMob → Sofascore: głosy po starcie meczu,
    weryfikacja przez rywali, propagacja; zapas – jedyna nazwa w obu).
    Istniejących par `stary` nie zmieniamy."""
    from .. import tozsamosc as T
    eventy = {}
    nazwy_fm: dict[int, str] = {}
    liga_fm: dict[int, tuple[int, int, str, str]] = {}
    for mid, z in (baza or {}).items():
        if int(mid) >= PRZESUNIECIE or z.get("status") != "finished":
            continue
        h, a = int((z.get("home") or {}).get("id") or 0), int((z.get("away") or {}).get("id") or 0)
        if not h or not a or not z.get("ts"):
            continue
        grupa = int(z.get("liga_grupa") or z.get("liga_id") or 0)
        eventy[int(mid)] = {"t": int(z["ts"]), "h": h, "a": a, "l": grupa}
        nazwy_fm[h] = str((z.get("home") or {}).get("name") or "")
        nazwy_fm[a] = str((z.get("away") or {}).get("name") or "")
        liga_fm[grupa] = (int(z.get("liga_id") or grupa), grupa, str(z.get("liga") or ""), str(z.get("kraj") or ""))
    zakonczone = [m for m in mecze_365 if m.get("status") == "finished"]
    wynik = T.mapuj_druzyny(zakonczone, eventy)
    druzyny = dict(wynik["druzyny"])
    po_nazwie = T.dopasuj_druzyny_po_nazwie(zakonczone, eventy, nazwy_fm, druzyny)
    druzyny.update(po_nazwie)
    m = stary or Most()
    zajete = {v[0] for v in m.druzyny.values()}
    dodane = 0
    for c, f in druzyny.items():
        if int(c) not in m.druzyny and int(f) not in zajete:
            m.druzyny[int(c)] = [int(f), nazwy_fm.get(int(f), "")]
            zajete.add(int(f))
            dodane += 1
    # rozgrywki: głosy ze WSZYSTKICH meczów, których obie drużyny mają parę –
    # ta sama para w bazie FotMob ±36 h (godzina bywa przesunięta); sama mapa
    # meczów `mapuj_druzyny` (start ±5 min) gubiła ligi z kilkoma meczami
    po_parze: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for e in eventy.values():
        po_parze[(e["h"], e["a"])].append(e)
    glosy: dict[int, Counter] = defaultdict(Counter)
    for x in zakonczone:
        h, a = m.druzyny.get(int(x["home_id"])), m.druzyny.get(int(x["away_id"]))
        if not h or not a:
            continue
        for e in po_parze.get((h[0], a[0]), ()):
            if abs(e["t"] - int(x["start_ts"])) <= 36 * 3600:
                glosy[int(x["liga_grupa"])][e["l"]] += 1
    nowe_ligi = 0
    for comp, c in glosy.items():
        if comp in m.ligi:
            continue
        (grupa, n), *reszta = c.most_common(2)
        if n >= 2 and (not reszta or reszta[0][1] * 3 < n) and int(grupa) in liga_fm:
            m.ligi[comp] = list(liga_fm[int(grupa)])
            nowe_ligi += 1
            continue
        # jedne rozgrywki 365 = kilka grup FotMob (puchar Rosji, Primera
        # Federación): wspólna liga nadrzędna wystarcza (`Tozsamosc.utid`)
        nadrz = Counter()
        for g_, k in c.items():
            if int(g_) in liga_fm:
                nadrz[liga_fm[int(g_)][0]] += k
        if nadrz:
            (lid, n), *reszta = nadrz.most_common(2)
            wzor = next(v for v in liga_fm.values() if v[0] == lid)
            if n >= 2 and (not reszta or reszta[0][1] * 3 < n):
                m.ligi[comp] = [int(lid), int(lid), wzor[2], wzor[3]]
                nowe_ligi += 1
    m.zmieniony = True
    raport = {**wynik["raport"], "po_nazwie": len(po_nazwie), "druzyny_nowe": dodane, "ligi_nowe": nowe_ligi,
              "druzyny_razem": len(m.druzyny), "ligi_razem": len(m.ligi),
              "mecze_365": len(mecze_365), "mecze_fm": len(eventy)}
    m.raport = raport
    return m, raport
