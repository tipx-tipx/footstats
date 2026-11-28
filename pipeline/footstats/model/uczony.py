# -*- coding: utf-8 -*-
"""MODEL UCZONY NA DANYCH — jeden rachunek zamiast formuły i dziesięciu warstw.

⚑ PO CO TO ISTNIEJE (zadanie właściciela 2026-08-17: „chcę prosty system
z prostym modelem, dobrze nauczonym — nie wiem, czy on się w ogóle uczy").

Nie uczył się. Dzisiejszy rachunek to λ ze średnich historycznych pomnożona
przez pięć mnożników WPISANYCH RĘCZNIE (rywal, sędzia, dom/wyjazd, tempo,
matchup) — ani jeden parametr nie pochodzi z danych. Uczyło się dziesięć
warstw korekt NA JEGO WYJŚCIU, a każda poprawiała jedno i psuła drugie.

Zmierzone na 4398 rozliczonych typach, które faktycznie poszły na stronę
(model trenowany wyłącznie na danych starszych, pełne liczby
w `docs/model-uczony-pomiar.md`):

                       deklaruje   weszło    luka       Brier
    DZIŚ (produkcja)     65,1%     50,6%   −14,4 pp    0,2434
    MODEL UCZONY         51,4%     50,6%    −0,7 pp    0,2291

Ta sama luka, którą dziesięć warstw ścigało tygodniami, znika w jednym kroku.

## JAK TO DZIAŁA

Regresja Poissona na liczbę zdarzeń: `log λ = β · cechy`. Cechy WYŁĄCZNIE
z meczów wcześniejszych — własne średnie w oknach, koncesje rywala zmierzone
z JEGO meczów, średnia ligi, dom/wyjazd i statystyki powiązane mechanicznie
(dośrodkowania i wejścia w tercję rodzą rożne, posiadanie rodzi jedno
i drugie). Z λ liczymy `P(powyżej linii)` z rozkładu.

`numpy` + `scipy` wystarczają (IRLS z karą L2) — `sklearn` NIE jest w produkcji
i nie musi być. Trening idzie osobnym jobem raz na dobę, wagi lądują w Supabase,
a cykl tylko mnoży macierze.

## CZEGO TU CELOWO NIE MA

* **KURSU** — decyzja właściciela 17.08. Model liczy sport, cena służy wyłącznie
  do wyboru, czy warto grać. Tylko tak da się uczciwie zmierzyć, czy bijemy
  rynek: dziś kurs wchodzi do prognozy i rusza ją o 41%.
* **Mnożników wpisanych ręcznie** — jeśli sędzia albo tempo mają znaczenie,
  wyjdzie to z danych jako współczynnik. Jeśli nie wyjdzie, nie mają.
* **Zgadywania przy braku danych** — drużyna bez historii nie dostaje prognozy
  (`None`), a nie prognozy ze średniej ligi udającej pomiar.
"""

from __future__ import annotations

import bisect
import math
import time
from collections import defaultdict

import numpy as np

from . import sila_klubow

WERSJA_MODELU_UCZONEGO = "2026-08-17-uczony-1"

# ---------------------------------------------------------------------------
# CO IDZIE NA STRONĘ — PRZEŁĄCZNIK ŹRÓDŁA SZANSY (2026-08-18)
# ---------------------------------------------------------------------------
#
# Decyzja właściciela 18.08: przełączamy na model uczony OD RAZU, bez czekania
# na próg 100 sparowanych rozliczeń — „obecny model i tak nie działa".
#
# DOWÓD, NA KTÓRYM TO STOI (powtórzony 18.08 na 4794 typach, wagi trenowane
# wyłącznie na meczach starszych niż testowe):
#
#     luka deklaracji   −14,3 pp  ->  −1,0 pp
#     Brier              0,2437   ->   0,2280
#     log-loss           0,6943   ->   0,6513
#     lepszy na WSZYSTKICH sześciu rynkach drużynowych
#
# ⚑⚑ MODEL IDZIE SUROWY, BEZ WARSTW KALIBRACYJNYCH — I TO NIE JEST SKRÓT.
# Warstwy (`kal_rynek`, `kal_strumien`, `korekta_strony`) uczą się z rozliczeń,
# O ILE MODEL ZAWYŻA, i o tyle ściągają. Są dopasowane do STAREGO rachunku,
# który zawyża o 14 pp. Nałożone na liczbę, która już nie zawyża, ściągnęłyby
# ją poniżej prawdy — czyli przełączenie źródła BEZ zdjęcia warstw dałoby
# wynik GORSZY niż przed zmianą. Backtest wyżej mierzył model SUROWY i taki
# wygrał, więc taki idzie na stronę.
#
# ⚑ DRABINKI ZOSTAJĄ NA STARYM (decyzja właściciela 18.08). Mają własną
# korektę, własny pomiar drugiego szczebla i wymagają osobnej roboty modelowej
# — patrz [[PLAN-do-29-08]]. Model liczy im drugą liczbę od 17.08, ale strona
# jej nie używa.
#
# POWRÓT: zmienić wartość na "stary" i wypchnąć. Nie trzeba rewertować ani
# jednego commita — obie liczby są stemplowane w księdze niezależnie od tego,
# która poszła na stronę (patrz `stempel_zrodla`).
ZRODLO_SZANSY: dict[str, str] = {
    "druzyny":   "uczony",     # 93% produkcji
    "pewniaki":  "uczony",     # zawodnicy
    "sumy":      "uczony",     # sumy meczowe i „kto więcej"
    "drabinki":  "stary",      # ⚑ decyzja właściciela — osobna robota modelowa
}


def na_stronie(strumien: str) -> bool:
    """Czy TEN strumień liczy stronę modelem uczonym."""
    return ZRODLO_SZANSY.get(str(strumien or ""), "stary") == "uczony"


def wybierz_szanse(
    strumien: str, p_stary: float, p_uczony: dict | None,
    korekta: float | None = None,
) -> tuple[float, str]:
    """Która liczba idzie na stronę. Zwraca (p, źródło).

    Model bez pokrycia (za krótka historia drużyny) NIE jest błędem — wtedy
    zostaje stary rachunek, a stempel mówi „stary_bez_pokrycia", żeby dało się
    policzyć, jak często to się zdarza. Cichy fallback byłby tu najgorszy
    z możliwych: strona pokazywałaby mieszankę dwóch rachunków, a pomiar
    przypisywałby wszystko modelowi.
    """
    if not na_stronie(strumien):
        return float(p_stary), "stary"
    if not isinstance(p_uczony, dict) or p_uczony.get("p") is None:
        return float(p_stary), "stary_bez_pokrycia"
    if korekta:
        # KOREKTA RYNEK|STRONA (2026-10-18, patrz `korekty_rynku_strony`):
        # `p` w słowniku ZOSTAJE SUROWE — z niego uczy się korekta (inaczej
        # uczyłaby się na własnym efekcie, jak dawne warstwy); obok idą delta
        # i liczba po korekcie, która idzie do selekcji i na kartę
        p_kor = 1.0 / (1.0 + math.exp(-(_logit_p(float(p_uczony["p"])) + float(korekta))))
        p_uczony["kor"] = round(float(korekta), 4)
        p_uczony["p_kor"] = round(p_kor, 4)
        return p_kor, "uczony"
    return float(p_uczony["p"]), "uczony"


def _logit_p(p: float) -> float:
    p = min(max(float(p), 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


# ⚑ KOREKTA MODELU DRUŻYN PER RYNEK|STRONA (2026-10-18, właściciel: „ok
# akcept”). Model idzie surowy (nota przy ZRODLO_SZANSY), a na kandydatach
# 25.08–17.10 (16 918 rozliczeń) przecenia strony „poniżej”, stabilnie
# w obu okresach: strzały −10 pp, celne −13, gole −8, rożne −6, sumy meczowe
# „poniżej” −12…−14; „powyżej” prawie trafione. Przy surowej liczbie WYŻSZA
# pewność dawała NIŻSZĄ trafność (próg 0,86 → 66,7%).
# Walk-forward (uczenie na wszystkim wcześniejszym, test co tydzień
# 15.09–17.10): Brier 0,2283 → 0,2251 (kontrola na losowych grupach 0,2262);
# lista „wysoka szansa” drużyn 76,6% przy 5,0/d → 80,0% przy 3,4/d, a samo
# podniesienie progu do tej liczby typów daje 74,5% (połowy 75,0/84,9 wobec
# 70,2/78,4); siła ściągania 50–500 i okno 28 dni/całość: 77–80%.
# Skrypty: scratchpad sesji 18.10 (kor_rynek*.py).
# Uczy się co cykl z księgi, WYŁĄCZNIE z surowego `p_uczony.p`.
KOREKTA_RS_SILA = 200          # n/(n+200) — mała grupa zostaje blisko zera
KOREKTA_RS_OKNO_S = 60 * 86400
KOREKTA_RS_MIN_N = 100
KOREKTA_RS_RYNKI = ("team_", "match_")


def korekty_rynku_strony(log: dict | None, teraz: int | None = None) -> dict[str, float]:
    """{"rynek|strona": delta logitowa} z rozliczonych typów modelu uczonego."""
    import time as _time
    teraz = int(teraz or _time.time())
    grupy: dict[str, list[tuple[float, int]]] = {}
    for k, r in (log or {}).items():
        if str(k).endswith(":drabinka") or r.get("wynik") not in ("wygrany", "przegrany"):
            continue
        rk, st = str(r.get("rynek_kod") or ""), r.get("strona")
        if not rk.startswith(KOREKTA_RS_RYNKI) or st not in ("powyzej", "ponizej"):
            continue
        if teraz - int(r.get("kickoff_ts") or 0) > KOREKTA_RS_OKNO_S:
            continue
        pu = r.get("p_uczony") or {}
        if not isinstance(pu, dict) or pu.get("p") is None:
            continue
        grupy.setdefault(f"{rk}|{st}", []).append(
            (float(pu["p"]), 1 if r["wynik"] == "wygrany" else 0))
    out: dict[str, float] = {}
    for g, v in grupy.items():
        n = len(v)
        if n < KOREKTA_RS_MIN_N:
            continue
        y = sum(w for _, w in v) / n
        p = sum(q for q, _ in v) / n
        out[g] = round((_logit_p(y) - _logit_p(p)) * n / (n + KOREKTA_RS_SILA), 4)
    return out


def stempel_zrodla(p_stary: float, p_uczony: dict | None, zrodlo: str) -> dict:
    """Komplet do księgi: OBIE liczby plus informacja, która poszła na stronę.

    ⚑ Stemplujemy obie ZAWSZE, niezależnie od przełącznika. To jest jedyny
    sposób, żeby za dwa tygodnie dało się odpowiedzieć na pytanie „czy to
    działa" bez odtwarzania backtestu — i warunek postawiony przez właściciela
    przy zatwierdzaniu przełączenia.
    """
    out = {"zrodlo_p": zrodlo, "p_stary": round(float(p_stary), 4)}
    if isinstance(p_uczony, dict) and p_uczony.get("p") is not None:
        out["p_uczony"] = p_uczony
    return out
KLUCZ_WAG = "model_wagi"

# ------------------------------------------------------------------- cele ----
# kod statystyki w magazynie -> kod rynku produktu
CELE = {
    "cor": "team_corners",
    "sh": "team_shots",
    "sot": "team_sot",
    "crd": "team_cards",
    "fol": "team_fouls",
    "gole": "team_goals",
}
RYNEK_NA_KOD = {v: k for k, v in CELE.items()}

# statystyki, których średnie idą jako cechy pomocnicze
POMOCNICZE = ("pos", "crs", "f3", "box", "ins", "out", "off", "tck", "int", "xg")

# cechy wchodzące przez logarytm (wszystkie są liczbami zdarzeń albo udziałami)
#
# ⚑ CELOWO BEZ `w3` I `opp6` (2026-08-17, po pierwszym treningu). Średnie
# z okien 3/6/12 to liczby z zagnieżdżonych okien, czyli prawie ta sama
# informacja trzy razy. Skutek było widać w wagach: `log_w6` dostawało +0,09
# przy kartkach (własna forma prawie bez wpływu), a flagi braków +0,49
# i −0,45 kompensowały się nawzajem. Model nie „nie widział" formy — miał ją
# rozsmarowaną po trzech skorelowanych kolumnach i po flagach.
#
# Zostają: DŁUGIE okno (poziom drużyny) i KRÓTKIE jako osobna cecha trendu,
# liczona jako różnica logarytmów — bo „ostatnio lepiej niż zwykle" to inna
# informacja niż sam poziom.
CECHY_LOG = ["w6", "w12", "w_dom", "opp12", "liga"] + [
    f"p_{p}" for p in POMOCNICZE
]
# cechy wchodzące wprost (bez logarytmu)
CECHY_LIN = ["dom", "trend", "brak_rywala", "sila"]
# ⚑ SIŁA KLUBU (2026-10-15, `sila_klubow`): różnica rankingu drużyny i rywala
# z wyników (Elo z poziomem ligi), w jednostkach 400 pkt, z przewagą domu.
# Model nie wiedział, kto jest faworytem — backtest na dwóch niezależnych
# okresach (trening przed T0, test po), te same wiersze, model bez/z siłą:
#     log-likelihood zdarzeń: lepszy na 5/6 i 6/6 rynków,
#     Brier typów z księgi:  0,2292 → 0,2269 (n=6807), 0,2334 → 0,2318 (n=2123),
#     lista top-K/dobę:       +0,7…+7,0 pp i +1,4…+4,6 pp trafności,
#     wagi stabilne między okresami: gole +0,70, rożne +0,41, celne +0,41,
#     strzały +0,30, kartki −0,18, faule −0,05 (silniejszy fauluje mniej).
# W pucharach europejskich poprawy NIE widać (n=216 i 50) — tam czekamy na
# przebieg meczu z 1X2 w księdze (`rozliczanie._stempel_tempa`).
#
# Wagi zapisane PRZED tą zmianą nie mają kolumny `sila` — `lin` przy wagach
# mówi, z jakimi cechami liniowymi je wytrenowano, a brak pola znaczy listę
# dawną. Bez tego pierwszy cykl po wdrożeniu (wagi jeszcze stare) dostałby
# rozjazd schematu i model milczałby do najbliższego treningu.
CECHY_LIN_DAWNE = ["dom", "trend", "brak_rywala"]

# Ile meczów historii musi być, żeby wiersz w ogóle powstał. Poniżej tego
# własna średnia jest szumem, a model nauczyłby się, że „mało historii"
# znaczy tyle samo co „słaba drużyna".
MIN_HISTORII = 4
# Kara L2 w IRLS. 2,0 wyszło z pomiaru — przy 0 model przeuczał się na
# rynkach o mniejszej próbie (faule, strzały).
RIDGE = 2.0
# Poniżej tylu wierszy nie trenujemy rynku wcale — cisza znaczy „nie wiemy",
# nie „zero" ([[ciche-odrzucenia-zasada]]).
MIN_WIERSZY_RYNKU = 800


# --------------------------------------------------------- cechy z magazynu --
def _wartosc(mecz: dict, kod: str, wlasne: bool = True):
    """Liczba zdarzeń w meczu — `None` gdy źródło jej nie podało."""
    if kod == "gole":
        return mecz.get("g" if wlasne else "gp")
    return (mecz.get("s" if wlasne else "sp") or {}).get(kod)


def _sr(xs) -> float | None:
    xs = [x for x in xs if x is not None]
    return float(np.mean(xs)) if xs else None


def _serie(mag: dict) -> dict[str, list]:
    """{team_id: mecze posortowane po czasie} — bez pola technicznego `_braki`."""
    serie = {}
    for tid, rec in mag.items():
        if tid == "_braki" or not isinstance(rec, dict):
            continue
        mecze = list(rec.get("m") or [])
        mecze.sort(key=lambda m: m.get("t") or 0)
        serie[str(tid)] = mecze
    return serie


def srednie_ligowe(serie: dict[str, list], min_n: int = 20) -> dict:
    """{(liga, kod): średnia} — punkt odniesienia dla drużyny bez historii."""
    zbior: dict = defaultdict(list)
    for mecze in serie.values():
        for m in mecze:
            for kod in CELE:
                v = _wartosc(m, kod)
                if v is not None:
                    zbior[(m.get("l"), kod)].append(float(v))
    return {k: float(np.mean(v)) for k, v in zbior.items() if len(v) >= min_n}


def cechy_wiersza(kod: str, hist: list[dict], opp_hist: list[dict],
                  dom: int, liga_sr: float | None,
                  sila: float | None = None) -> dict | None:
    """Cechy dla jednego (mecz, drużyna, rynek) — WYŁĄCZNIE z przeszłości.

    `hist` to mecze naszej drużyny sprzed tego meczu, `opp_hist` — mecze rywala
    sprzed tego meczu (z nich bierzemy, ile w tym rynku DOPUSZCZA).
    """
    wlasne = [_wartosc(h, kod) for h in hist]
    w6 = _sr(wlasne[-6:])
    if w6 is None:
        return None
    w3 = _sr(wlasne[-3:])
    w12 = _sr(wlasne[-12:])
    hist_dom = [h for h in hist if int(h.get("h") or 0) == dom]
    opp12 = _sr([_wartosc(h, kod, wlasne=False) for h in opp_hist[-12:]])
    return {
        "w6": w6,
        "w12": w12,
        "w_dom": _sr([_wartosc(h, kod) for h in hist_dom[-8:]]),
        "opp12": opp12,
        "liga": liga_sr,
        "dom": dom,
        # TREND: ostatnie trzy mecze wobec dłuższego okna, w logarytmach —
        # osobna cecha, bo „ostatnio więcej niż zwykle" to inna informacja niż
        # sam poziom drużyny. Zero, gdy nie ma z czym porównać (nie zgadujemy).
        "trend": (math.log((w3 + 0.5) / (w12 + 0.5))
                  if w3 is not None and w12 else 0.0),
        # JEDNA flaga braku historii rywala zamiast dwóch skorelowanych —
        # patrz nota przy CECHY_LOG.
        "brak_rywala": 1.0 if opp12 is None else 0.0,
        # siła klubu wobec rywala (`sila_klubow.roznica`); None = jednej
        # z drużyn nie ma w rankingu — kolumna dostaje wtedy 0, czyli
        # „równe siły”, nie zgadujemy
        "sila": sila,
        "n_hist": len(hist),
        **{f"p_{p}": _sr([(h.get("s") or {}).get(p) for h in hist[-6:]])
           for p in POMOCNICZE},
    }


def _ligi_zakresu() -> set:
    """Rozgrywki, dla których LICZYMY rynki drużynowe (jedyne, na których
    warto trenować — patrz `wiersze_treningowe`)."""
    try:
        from .. import rozgrywki
        return set(rozgrywki.PROFILE.keys())
    except Exception:                                          # noqa: BLE001
        return set()


def wiersze_treningowe(mag: dict, tylko_zakres: bool = True) -> dict[str, list[dict]]:
    """{rynek: wiersze} — cel + cechy, po jednym wierszu na (mecz, drużyna).

    ⚑⚑ TRENUJEMY WYŁĄCZNIE NA ROZGRYWKACH, KTÓRE WYCENIAMY (2026-08-18).
    Magazyn urósł 18.08 z 309 do 1299 drużyn, bo backfill zaczął pytać też
    o kluby z nadchodzącego terminarza ([[magazyn-gubil-top-ligi]]). Terminarz
    obejmuje WSZYSTKIE rozgrywki statshuba, więc do magazynu weszło 177 lig,
    a rynki drużynowe liczymy dla 21 — zmierzone: tylko 26,1% meczów magazynu
    było „nasze".

    ZMIERZONE, nie założone (ten sam zbiór testowy, dwa treningi):

        A. cały magazyn, 177 lig, 221 765 wierszy
           luka −0,9 pp   Brier 0,2287   selekcja: trafia 56,9%, margines −2,0 pp
        B. tylko zakres, 21 rozgrywek, 57 256 wierszy
           luka −0,7 pp   Brier 0,2279   selekcja: trafia 58,2%, margines −0,7 pp

    Mniejsza próba wygrywa NA KAŻDEJ MIERZE. To spójne z krzywą uczenia
    zmierzoną tego samego dnia: poczwórna próba treningowa poprawia dewiancję
    o 0,4%, czyli model jest danymi NASYCONY — a wtedy dokładanie obcego
    rozkładu może już tylko szkodzić.

    Historia klubu spoza zakresu ZOSTAJE w magazynie i dalej służy jako profil
    RYWALA (koncesje) — wycinamy ją z treningu, nie z danych.
    """
    serie = _serie(mag)
    zakres = _ligi_zakresu() if tylko_zakres else set()
    liga_sr = srednie_ligowe(serie)
    # ranking z CAŁEGO magazynu (też spoza zakresu — puchary i sparingi
    # niosą porównanie lig); wiersz dostaje siłę PRZED swoim meczem
    przed = sila_klubow.licz(serie)["przed"]
    out: dict[str, list[dict]] = defaultdict(list)
    for tid, mecze in serie.items():
        for i, m in enumerate(mecze):
            if i < MIN_HISTORII:
                continue
            hist = mecze[:i]
            dom = int(m.get("h") or 0)
            czas = int(m.get("t") or 0)
            opp_hist = [
                h for h in serie.get(str(m.get("o")), [])
                if int(h.get("t") or 0) < czas
            ]
            if zakres and m.get("l") not in zakres:
                continue        # mecz spoza zakresu drużynowego — patrz wyżej
            pr = przed.get(sila_klubow.klucz_meczu(m, tid))
            sila = None
            if pr is not None:
                gosp, _, r_g, r_go = pr
                sila = (sila_klubow.roznica(r_g, r_go, True) if str(tid) == gosp
                        else sila_klubow.roznica(r_go, r_g, False))
            for kod, rynek in CELE.items():
                y = _wartosc(m, kod)
                if y is None:
                    continue
                c = cechy_wiersza(kod, hist, opp_hist, dom,
                                  liga_sr.get((m.get("l"), kod)), sila)
                if c is None:
                    continue
                out[rynek].append({**c, "y": float(y), "t": czas, "team": tid})
    return dict(out)


def przygotuj(mag: dict) -> dict:
    """Kontekst liczony RAZ na cykl: serie meczów i średnie ligowe.

    ⚑ BEZ TEGO CYKL BY KLĘKAŁ. `cechy_na_mecz` przelicza cały magazyn (289
    drużyn) przy każdym wywołaniu, a cykl pyta o ~240 drużyn × 6 rynków, czyli
    1400 razy na przebieg. Kontekst zamienia to na jedno przeliczenie.
    """
    serie = _serie(mag)
    return {"serie": serie, "liga_sr": srednie_ligowe(serie),
            "sila": sila_klubow.licz(serie)}


def cechy_z_kontekstu(ctx: dict, team_id: int | str, rynek: str,
                      opp_id: int | str | None, dom: int, liga: int | None,
                      do_ts: int | None = None) -> dict | None:
    """Cechy dla NADCHODZĄCEGO meczu — to samo, co w treningu, tą samą drogą.

    ⚑ JEDNA FUNKCJA CECH DLA TRENINGU I PRODUKCJI. Gdyby produkcja liczyła je
    własną kopią kodu, model dostawałby liczby z innego rozkładu niż te, na
    których się uczył, i nikt by tego nie zauważył — a to najdroższa klasa
    błędu w tym repo (patrz kopia konfiguracji we froncie,
    [[kupony-przebudowa-domknieta]]).

    `do_ts` to godzina meczu: historia liczy się WYŁĄCZNIE z meczów
    wcześniejszych, dokładnie jak przy treningu.
    """
    kod = RYNEK_NA_KOD.get(rynek)
    if kod is None:
        return None
    serie = ctx.get("serie") or {}
    prog = int(do_ts or time.time())
    hist = [h for h in serie.get(str(team_id), []) if int(h.get("t") or 0) < prog]
    if len(hist) < MIN_HISTORII:
        return None
    opp_hist = [h for h in serie.get(str(opp_id), []) if int(h.get("t") or 0) < prog]
    stan = ctx.get("sila") or {}
    sila = sila_klubow.roznica(sila_klubow.sila_na(stan, team_id, do_ts),
                               sila_klubow.sila_na(stan, opp_id, do_ts), int(dom))
    return cechy_wiersza(kod, hist, opp_hist, int(dom),
                         (ctx.get("liga_sr") or {}).get((liga, kod)), sila)


def cechy_na_mecz(mag: dict, team_id: int | str, rynek: str,
                  opp_id: int | str | None, dom: int, liga: int | None,
                  do_ts: int | None = None,
                  liga_sr: dict | None = None) -> dict | None:
    """Wygodna nakładka na `cechy_z_kontekstu` — przelicza magazyn za każdym
    razem, więc do jednorazowych pomiarów, NIE do cyklu."""
    ctx = przygotuj(mag)
    if liga_sr is not None:
        ctx["liga_sr"] = liga_sr
    return cechy_z_kontekstu(ctx, team_id, rynek, opp_id, dom, liga, do_ts)


# ------------------------------------------------- POKRYCIE LINII (24.08) ----
#
# ⚑ CZYM SIĘ RÓŻNI OD TEGO, CO MODEL JUŻ MA. Cechy modelu to ŚREDNIE (`w6`,
# `w12`, `opp12`): „ta drużyna notuje zwykle 5,2 rożnego". Pokrycie odpowiada
# na inne pytanie: „w ilu z ostatnich 10 meczów przekroczyła DOKŁADNIE TĘ
# linię". Drużyna ze średnią 5,2 może mieć przy linii 4,5 pokrycie 8/10 albo
# 4/10 — zależnie od tego, jak równo gra. Średnia tej różnicy nie niesie,
# a to ona jest miarą pewności (wskazał to właściciel 24.08).
#
# Zmierzone tego dnia na 6175 rozliczeniach. Pokrycia liczone WYŁĄCZNIE
# z meczów sprzed kickoffu, więc bez zaglądania w przyszłość; AUC liczone
# W OBRĘBIE PASMA KURSU, bo inaczej mierzy się cennik, nie jakość typu:
#
#   sygnał                   AUC    górna 1/3   dolna 1/3
#   pokrycie WŁASNE         0,499     60,2%       59,8%    <- nie porządkuje NIC
#   pokrycie RYWALA         0,517     61,1%       57,4%    <- bije model
#   szansa modelu           0,515     59,8%       56,7%
#
# ⚑ WŁASNE POKRYCIE SAMO NIE DAJE NIC, RYWALA OWSZEM — ta sama asymetria, którą
# pokazał trening (`w6` prawie bez wpływu, `opp12` najwięcej). W mieszance
# zostają oba, bo Brier z obydwoma wychodzi lepiej niż z samym rywalem.
#
# BRIER — kryterium wpięcia ustalone PRZED pomiarem (poprawa >= 2% OOS):
#
#   sam model                                    0,24172
#   60% model + 40% pokrycie                     0,23606   -2,34%
#   OUT-OF-SAMPLE (waga z I połowy, ocena na II)            -2,09%  <- SPEŁNIONE
#
#   wszystkie sześć rynków w plusie: gole -3,10%, rożne -2,56%, faule -1,96%,
#   kartki -1,63%, strzały -1,22%, celne -0,42%
#
# ⚑ POWRÓT JEDNĄ WARTOŚCIĄ: `WAGA_POKRYCIA = 0.0` wyłącza mieszankę i model
# wraca do zachowania sprzed 24.08. Nie trzeba rewertować commitów.
# ⚑ OBIE LICZBY DOBRANE OUT-OF-SAMPLE (24.08) — nie stroić ich od nowa bez
# nowej próby. Wagi dobierane na I połowie, oceniane na II; dobieranie na
# całości dałoby najlepszą liczbę i bezużyteczny wynik.
#
#   waga (okno 10)   I połowa   II połowa   vs sam model na II
#   0,00              0,24288    0,24276          —
#   0,30              0,23628    0,23821       -1,87%
#   0,40              0,23566    0,23755       -2,15%   <- wybrana na I połowie
#   0,50              0,23582    0,23730       -2,25%
#   0,70              0,23853    0,23808       -1,93%
#
#   okno (waga 0,40)   I połowa   II połowa
#   5                   0,23732    0,24084
#   10                  0,23566    0,23755   <- wybrane
#   20                  0,23457    0,23712      lepsze o 0,18%, czyli szum
#   30                  0,23413    0,23724
#
# Okno 20 wypada minimalnie lepiej, ale różnica jest poniżej progu istotności,
# a kosztuje świeżość: mecz sprzed dwudziestu kolejek to często inny skład.
# Krzywa wagi jest płaska między 0,40 a 0,60 — czyli wynik nie stoi na
# szczęśliwym trafieniu w jedną wartość.
WAGA_POKRYCIA = 0.40      # ile waży pokrycie wobec modelu (0,0 = wyłączone)
OKNO_POKRYCIA = 10        # z ilu ostatnich meczów liczymy pokrycie
MIN_MECZOW_POKRYCIA = 5   # poniżej tylu pokrycie jest szumem, nie liczymy go


def _wartosci_okna(hist: list[dict] | None, kod: str, n: int,
                   wlasne: bool) -> list[float]:
    """Liczby z `n` ostatnich meczów, z pominięciem tych, których źródło nie dało.

    Jedno miejsce, w którym decyduje się, CO wchodzi do pokrycia — żeby licznik
    i mianownik nie mogły się rozjechać.
    """
    wart = [_wartosc(h, kod, wlasne) for h in (hist or [])[-int(n):]]
    return [float(w) for w in wart if w is not None]


def pokrycie_linii(hist: list[dict], kod: str, linia: float,
                   n: int = OKNO_POKRYCIA, wlasne: bool = True) -> float | None:
    """W ilu z `n` ostatnich meczów padło WIĘCEJ niż `linia`.

    `wlasne=False` czyta stronę RYWALA tamtych meczów (`sp`), czyli ile ta
    drużyna DOPUSZCZAŁA — koncesje zmierzone, nie przybliżane.

    Zwraca None, gdy historii jest za mało — cisza znaczy „nie wiemy", nie
    „zero" ([[ciche-odrzucenia-zasada]]).
    """
    if not hist or linia is None:
        return None
    wart = _wartosci_okna(hist, kod, n, wlasne)
    if len(wart) < MIN_MECZOW_POKRYCIA:
        return None
    return sum(1 for w in wart if w > float(linia)) / len(wart)


def meczow_w_pokryciu(hist: list[dict] | None, kod: str,
                      n: int = OKNO_POKRYCIA, wlasne: bool = True) -> int:
    """Ile meczów realnie stoi za pokryciem — MIANOWNIK dla karty.

    ⚑ Karta pokazuje „przekroczył w 8 z 10 ostatnich". Bez tej liczby
    mianownik trzeba by zgadywać z okna (10) — a gdy źródło nie podało
    statystyki w części meczów, byłoby to zdanie NIEPRAWDZIWE pokazane
    klientowi. Liczymy dokładnie to, na czym pokrycie stoi.
    """
    return len(_wartosci_okna(hist, kod, n, wlasne))


def _pokrycie_po_stronie(pokr: float | None, strona: str) -> float | None:
    """Pokrycie przeliczone na STRONĘ zakładu — „poniżej" to dopełnienie."""
    if pokr is None:
        return None
    return float(pokr) if strona == "powyzej" else 1.0 - float(pokr)


def zmieszaj_z_pokryciem(p: float, pk_wlasne: float | None,
                         pk_rywala: float | None, strona: str,
                         waga: float | None = None) -> tuple[float, float | None]:
    """Miesza szansę modelu z pokryciem. Zwraca (p po zmieszaniu, pokrycie).

    Gdy żadne pokrycie się nie policzyło, oddaje `p` bez zmian — model działa
    jak dotąd, a nie dostaje po cichu wartości zastępczej.
    """
    w = WAGA_POKRYCIA if waga is None else float(waga)
    if w <= 0:
        return float(p), None
    czesci = [x for x in (_pokrycie_po_stronie(pk_wlasne, strona),
                          _pokrycie_po_stronie(pk_rywala, strona)) if x is not None]
    if not czesci:
        return float(p), None
    pokr = sum(czesci) / len(czesci)
    return max(0.01, min(0.99, (1.0 - w) * float(p) + w * pokr)), pokr


def powod_braku(wagi: dict | None, ctx: dict, team_id: int | str, rynek: str,
                opp_id: int | str | None = None, dom: int = 0,
                liga: int | None = None, do_ts: int | None = None) -> str:
    """DLACZEGO `prognoza` nie dała liczby — jedno słowo do licznika.

    ⚑ POWSTAŁO, BO „BEZ POKRYCIA" NIE DAŁO SIĘ ZDIAGNOZOWAĆ (2026-09-11).
    Na produkcji 27 z 61 typów na stronie wracało na stary rachunek ze
    stemplem `stary_bez_pokrycia`, a te same typy policzone lokalnie na kopii
    magazynu wychodziły bez problemu (Werder `team_corners` p=0,73). Bez
    powodu zapisanego przy liczniku różnicy nie da się znaleźć: „model nie
    policzył" może znaczyć brak wag rynku, brak drużyny w magazynie, za krótką
    historię albo brak statystyki w tej historii, a to CZTERY różne naprawy.

    Wołane WYŁĄCZNIE wtedy, gdy prognoza zwróciła None, więc koszt jest zerowy
    w ścieżce, która się udała.
    """
    if not wagi:
        return "brak_wag"
    if not ctx:
        return "brak_kontekstu"
    if not ((wagi.get("rynki") or {}).get(rynek)):
        return "rynek_nietrenowany"
    kod = RYNEK_NA_KOD.get(rynek)
    if kod is None:
        return "rynek_nieznany"
    serie = ctx.get("serie") or {}
    klucz = str(team_id)
    if klucz not in serie:
        return "druzyny_nie_ma_w_magazynie"
    prog = int(do_ts or time.time())
    hist = [h for h in serie.get(klucz, []) if int(h.get("t") or 0) < prog]
    if len(hist) < MIN_HISTORII:
        return f"historia_{len(hist)}_z_{MIN_HISTORII}"
    # historia jest, więc brakuje SAMEJ STATYSTYKI w tych meczach — np. źródło
    # nie podało rożnych. To inna dziura niż pusty magazyn i inna naprawa.
    if _sr([_wartosc(h, kod) for h in hist[-6:]]) is None:
        return f"brak_statystyki_{kod}"
    return "inne"


def prognoza(wagi: dict | None, ctx: dict, team_id: int | str, rynek: str,
             opp_id: int | str | None, dom: int, liga: int | None,
             linia: float, strona: str,
             do_ts: int | None = None) -> dict | None:
    """Pełna prognoza modelu dla jednego zakładu — albo None, gdy nie wiemy.

    Zwraca to, co `wycena()`: `{"p", "lam", "r_nb", "odl", "sciag"}`, a od
    24.08 także `pkw` / `pkr` (pokrycie własne i rywala, SUROWE — przed
    przełożeniem na stronę), `pokr` (to, co realnie weszło do mieszanki)
    i `p_bez_pokrycia`. `odl` to odległość linii od SUROWEJ λ, czyli to, na
    czym stoi reguła zasięgu (patrz `MAX_ODLEGLOSC_LINII`); `sciag` mówi, jaką
    siłą ściągnięto λ przy liczeniu `p`.

    ⚑ SUROWE POKRYCIA IDĄ W WYNIKU CELOWO. Zasada z 24.08: nic nie wchodzi do
    produktu, jeśli nie zapisujemy tego, na czym stoi — nie wyniku mnożenia,
    tylko liczb, z których powstał. Bez tego za dwa tygodnie nie da się
    odpowiedzieć, czy mieszanka pomogła, tak samo jak nie dało się tego zrobić
    dla dziewięciu z jedenastu warstw korekt.
    """
    wr = ((wagi or {}).get("rynki") or {}).get(rynek)
    if not wr or not ctx:
        return None
    cechy = cechy_z_kontekstu(ctx, team_id, rynek, opp_id, dom, liga, do_ts)
    if cechy is None:
        return None
    lm = lam(wr, cechy)
    if lm is None:
        return None
    out = wycena(lm, linia, strona, wr.get("r_nb"))
    kod = RYNEK_NA_KOD.get(rynek)
    if not out or out.get("p") is None or kod is None:
        return out
    try:
        out["skl"] = skladniki_druzyny(wr, cechy)
    except Exception:  # noqa: BLE001 – opis nie może kosztować wyceny
        pass
    # ta sama droga do historii co w cechach — jedno źródło prawdy o tym,
    # które mecze wolno widzieć (patrz nota przy `cechy_z_kontekstu`)
    serie = ctx.get("serie") or {}
    prog = int(do_ts or time.time())
    hist = [h for h in serie.get(str(team_id), []) if int(h.get("t") or 0) < prog]
    opp_hist = [h for h in serie.get(str(opp_id), []) if int(h.get("t") or 0) < prog]
    pkw = pokrycie_linii(hist, kod, linia, wlasne=True)
    pkr = pokrycie_linii(opp_hist, kod, linia, wlasne=False)
    p_mix, pokr = zmieszaj_z_pokryciem(out["p"], pkw, pkr, strona)
    out["p_bez_pokrycia"] = round(float(out["p"]), 4)
    out["p"] = p_mix
    if pkw is not None:
        out["pkw"] = round(float(pkw), 3)
        out["pkn"] = meczow_w_pokryciu(hist, kod, wlasne=True)
    if pkr is not None:
        out["pkr"] = round(float(pkr), 3)
        out["pkrn"] = meczow_w_pokryciu(opp_hist, kod, wlasne=False)
    if pokr is not None:
        out["pokr"] = round(float(pokr), 3)
    return out


# --------------------------------------------- SKŁADNIKI λ (opis typu) -----
# ⚑ OPIS PISZE TO, NA CZYM STOI LICZBA (2026-10-11, właściciel: „opisy pod
# typami przepisać dokładnie”). Do dziś karta typu modelu pokazywała czynniki
# STAREGO silnika (scenariusz meczu, sędzia, styl rywala z jego mnożnikami),
# a szansę liczył model uczony – opis i liczba mówiły o dwóch różnych
# rachunkach. λ modelu to exp(Σ β·x), więc wpływ grupy cech da się policzyć
# DOKŁADNIE: exp(Σ β·(x − x_odniesienia)) po kolumnach grupy, gdzie odniesieniem
# jest mediana z treningu (typowa drużyna / typowy zawodnik). Iloczyn grup
# i stałej daje λ – nic nie jest dorysowane.
_STYL_PL = {
    "pos": "posiadanie piłki", "crs": "dośrodkowania", "f3": "gra w ostatniej tercji",
    "box": "dotknięcia w polu karnym", "ins": "strzały z pola karnego",
    "out": "strzały zza pola", "off": "spalone", "tck": "odbiory",
    "int": "przechwyty", "xg": "jakość sytuacji",
}


def _grupa_kolumny(nazwa: str) -> str:
    if nazwa in ("log_w6", "log_w12", "log_w_dom", "trend", "brak_w12", "brak_w_dom"):
        return "forma"
    if nazwa in ("log_opp12", "brak_opp12", "brak_rywala", "log_rywal"):
        return "rywal"
    if nazwa in ("log_liga", "brak_liga"):
        return "liga"
    if nazwa == "dom":
        return "dom"
    if nazwa == "sila":
        return "sila"
    if nazwa.startswith(("log_p_", "brak_p_")):
        return "styl"
    if nazwa in ("log_t3", "log_t6", "log_t12"):
        return "forma"
    if nazwa == "log_min6":
        return "minuty"
    if nazwa == "udzial_startow":
        return "start"
    if nazwa.startswith("poz_"):
        return "pozycja"
    return "inne"


def _rozklad(beta: list, nazwy: list, x: np.ndarray, ref: dict) -> dict:
    """{grupa: czynnik} – exp(Σ β·(x − odniesienie)) po kolumnach grupy."""
    sumy: dict = defaultdict(float)
    for b, n, v in zip(beta, nazwy, x):
        if n == "const":
            continue
        sumy[_grupa_kolumny(n)] += float(b) * (float(v) - ref.get(n, 0.0))
    return {g: round(math.exp(max(min(s, 3.0), -3.0)), 3) for g, s in sumy.items()}


def skladniki_druzyny(wagi_rynku: dict, cechy: dict) -> dict:
    """Wpływ grup cech na λ drużyny + liczby, z których powstał (do opisu)."""
    sch = {"log": wagi_rynku.get("log") or [], "med": wagi_rynku.get("med") or {},
           "flagi": wagi_rynku.get("flagi") or [], "lin": wagi_rynku.get("lin")}
    x = macierz([cechy], sch)[0]
    nazwy = nazwy_cech(sch)
    # odniesienie: mediana z treningu, połowa drogi dom/wyjazd, trend 0
    ref = {f"log_{c}": math.log(max(float(sch["med"][c]), 0.0) + 0.5) for c in sch["log"]}
    ref["dom"] = 0.5
    mn = _rozklad(wagi_rynku.get("beta") or [], nazwy, x, ref)
    styl = []
    for b, n, v in zip(wagi_rynku.get("beta") or [], nazwy, x):
        if n.startswith("log_p_"):
            styl.append((n[6:], float(b) * (float(v) - ref.get(n, 0.0))))
    styl.sort(key=lambda t: -abs(t[1]))
    return {
        "mn": mn,
        "x": {k: (round(float(cechy[k]), 2) if cechy.get(k) is not None else None)
              for k in ("w6", "w12", "w_dom", "opp12", "liga", "dom", "sila")},
        # odniesienie czynnika (mediana z treningu) – opis porównuje z nim,
        # bo kierunek `mn` jest liczony względem niego, nie względem linii
        "ref": {k: round(float(sch["med"][k]), 2)
                for k in ("w6", "w12", "w_dom", "opp12", "liga") if k in sch["med"]},
        "styl": [[_STYL_PL.get(k, k), round(math.exp(v), 3)] for k, v in styl[:2]
                 if abs(v) >= 0.02],
    }


def skladniki_zawodnika(wagi_rynku: dict, cechy: dict,
                        oczekiwane_minuty: float | None = None) -> dict:
    """Wpływ grup cech na λ zawodnika (z minutami) + liczby do opisu."""
    sch = {"log": wagi_rynku.get("log") or [], "med": wagi_rynku.get("med") or {}}
    x = macierz_zaw([cechy], sch)[0]
    nazwy = nazwy_cech_zaw(sch)
    ref = {f"log_{c}": math.log(max(float(sch["med"][c]), 0.0) + 0.1) for c in sch["log"]}
    ref["dom"] = 0.5
    ref["udzial_startow"] = 1.0
    mn = _rozklad(wagi_rynku.get("beta") or [], nazwy, x, ref)
    minuty = float(oczekiwane_minuty or cechy.get("min6") or 90.0)
    # minuty to też offset log(min/90) – pełny mecz = 1,0
    mn["minuty"] = round(mn.get("minuty", 1.0) * max(minuty, 1.0) / 90.0, 3)
    return {
        "mn": mn,
        "x": {"t3": cechy.get("t3"), "t6": cechy.get("t6"), "t12": cechy.get("t12"),
              "min": round(minuty, 0), "liga": cechy.get("liga"),
              "rywal": cechy.get("rywal"), "dom": cechy.get("dom")},
        "ref": {k: round(float(sch["med"][k]), 2)
                for k in ("t3", "t6", "t12") if k in sch["med"]},
    }


# ------------------------------------------------------------------ trening --
def schemat(wiersze: list[dict]) -> dict:
    """Schemat cech USTALONY NA TRENINGU: mediany do imputacji i flagi braków.

    ⚑ Bez tego produkcja miałaby inny zestaw kolumn niż trening (flaga braku
    powstaje tylko wtedy, gdy braków jest dużo). Pierwsza wersja eksperymentu
    wywaliła się dokładnie na tym i to jest najłatwiejszy błąd do popełnienia
    przy każdej zmianie cech.
    """
    uzyte, med, flagi = [], {}, []
    for c in CECHY_LOG:
        sur = np.array([w.get(c) if w.get(c) is not None else np.nan
                        for w in wiersze], dtype=float)
        if np.isnan(sur).all():
            continue
        uzyte.append(c)
        med[c] = float(np.nanmedian(sur))
        if float(np.isnan(sur).mean()) > 0.02:
            flagi.append(c)
    return {"log": uzyte, "med": med, "flagi": flagi, "lin": list(CECHY_LIN)}


def _lin(sch: dict) -> list[str]:
    """Cechy liniowe schematu — wagi sprzed `lin` znają tylko listę dawną."""
    return list(sch.get("lin") or CECHY_LIN_DAWNE)


def nazwy_cech(sch: dict) -> list[str]:
    return (["const"] + [f"log_{c}" for c in sch["log"]]
            + [f"brak_{c}" for c in sch["flagi"]] + _lin(sch))


def macierz(wiersze: list[dict], sch: dict) -> np.ndarray:
    """X według schematu — kolejność kolumn MUSI zgadzać się z `nazwy_cech`."""
    n = len(wiersze)
    kolumny = [np.ones(n)]
    for c in sch["log"]:
        sur = np.array([w.get(c) if w.get(c) is not None else np.nan
                        for w in wiersze], dtype=float)
        sur[np.isnan(sur)] = sch["med"][c]
        kolumny.append(np.log(np.maximum(sur, 0.0) + 0.5))
    for c in sch["flagi"]:
        kolumny.append(np.array([1.0 if w.get(c) is None else 0.0
                                 for w in wiersze]))
    for c in _lin(sch):
        kolumny.append(np.array([float(w.get(c) or 0) for w in wiersze]))
    return np.column_stack(kolumny)


def _irls(X: np.ndarray, y: np.ndarray, ridge: float = RIDGE,
          iteracji: int = 30, offset: np.ndarray | None = None) -> np.ndarray:
    """Regresja Poissona metodą Newtona z karą L2 (stała bez kary).

    `offset` to znany z góry składnik `log λ`, którego nie szacujemy — przy
    zawodnikach jest to `log(minuty/90)`. Bez niego model próbowałby
    wytłumaczyć cechami to, że ktoś raz zagrał 20, a raz 90 minut.
    """
    off = np.zeros(len(y)) if offset is None else np.asarray(offset, dtype=float)
    beta = np.zeros(X.shape[1])
    beta[0] = math.log(max(float(y.mean()), 1e-3))
    kara = np.eye(X.shape[1]) * float(ridge)
    kara[0, 0] = 0.0
    for _ in range(iteracji):
        mu = np.exp(np.clip(off + X @ beta, -8.0, 8.0))
        grad = X.T @ (y - mu) - kara @ beta
        H = (X * mu[:, None]).T @ X + kara
        try:
            krok = np.linalg.solve(H, grad)
        except np.linalg.LinAlgError:
            break
        nowe = beta + krok
        if not np.all(np.isfinite(nowe)):
            break
        if float(np.max(np.abs(nowe - beta))) < 1e-7:
            return nowe
        beta = nowe
    return beta


def naddyspersja(y: np.ndarray, mu: np.ndarray) -> float:
    """Ile razy wariancja przewyższa Poissona (1,0 = dokładnie Poisson)."""
    mu = np.maximum(mu, 1e-6)
    return float(np.mean((y - mu) ** 2 / mu))


def kształt_nb(y: np.ndarray, mu: np.ndarray) -> float | None:
    """Parametr `r` rozkładu ujemnego dwumianowego (None = zostajemy przy Poissonie).

    ⚑ POISSON JEST ZA WĄSKI I TO JEST ZMIERZONE (2026-08-17): naddyspersja
    wyszła 1,56 na rożnych i 1,90 na strzałach, czyli realna wariancja jest
    o połowę do dwóch razy większa, niż zakłada Poisson. Skutek nie jest
    teoretyczny: przy zbyt wąskim rozkładzie szansa na skrajnych liniach
    (rożne 9,5+, kartki 3,5+) wychodzi za NISKA po stronie „powyżej" i za
    wysoka po „poniżej" — a to jest dokładnie liczba, którą sprzedajemy.

    NB2: Var = μ + μ²/r, więc r = mean(μ²) / (mean((y−μ)²) − mean(μ)).
    Gdy mianownik ≤ 0, dane nie są nadmiernie rozproszone i Poisson wystarcza.
    """
    mu = np.maximum(np.asarray(mu, dtype=float), 1e-6)
    y = np.asarray(y, dtype=float)
    nadwyzka = float(np.mean((y - mu) ** 2) - np.mean(mu))
    if nadwyzka <= 1e-9:
        return None
    r = float(np.mean(mu ** 2) / nadwyzka)
    # r poniżej 1 znaczy rozkład skrajnie rozlany — przy naszych liczbach
    # zdarzeń to bardziej objaw złego dopasowania niż własność zjawiska
    return r if 0.5 <= r <= 500.0 else None


def trenuj_rynek(wiersze: list[dict], ridge: float = RIDGE) -> dict | None:
    """Wagi jednego rynku albo None, gdy próba za mała."""
    if len(wiersze) < MIN_WIERSZY_RYNKU:
        return None
    sch = schemat(wiersze)
    X = macierz(wiersze, sch)
    y = np.array([w["y"] for w in wiersze], dtype=float)
    beta = _irls(X, y, ridge)
    mu = np.exp(np.clip(X @ beta, -8.0, 8.0))
    r = kształt_nb(y, mu)
    return {
        "beta": [round(float(b), 6) for b in beta],
        "cechy": nazwy_cech(sch),
        "log": sch["log"], "med": {k: round(v, 4) for k, v in sch["med"].items()},
        "flagi": sch["flagi"],
        "lin": _lin(sch),
        "n": len(wiersze),
        "sr_y": round(float(y.mean()), 4),
        "naddyspersja": round(naddyspersja(y, mu), 4),
        # kształt rozkładu: None = Poisson wystarcza dla tego rynku
        "r_nb": round(r, 3) if r is not None else None,
        "od": int(min(w.get("t") or 0 for w in wiersze)),
        "do": int(max(w.get("t") or 0 for w in wiersze)),
    }


def trenuj(mag: dict, ridge: float = RIDGE, lib: dict | None = None) -> dict:
    """Wagi wszystkich rynków + metryczka do zapisania w Supabase.

    `mag` to magazyn drużynowy, `lib` — bank trendów zawodniczych. Oba
    strumienie idą jednym modelem i jedną wersją, żeby nie powtórzyła się
    historia, w której jeden rynek jechał na innym zestawie warstw niż resztа.
    """
    rynki = {}
    for rynek, grp in sorted(wiersze_treningowe(mag).items()):
        w = trenuj_rynek(grp, ridge)
        if w is not None:
            rynki[rynek] = w
    out = {
        "wersja": WERSJA_MODELU_UCZONEGO,
        "trenowano_ts": int(time.time()),
        "ridge": float(ridge),
        "rynki": rynki,
    }
    out["rynki_sum"] = trenuj_sumy(mag, ridge)
    if lib:
        out["rynki_zaw"] = trenuj_zawodnikow(lib, ridge)
    return out


# ---------------------------------------------------------------- predykcja --
def lam(wagi_rynku: dict, cechy: dict) -> float | None:
    """Oczekiwana liczba zdarzeń dla jednego (mecz, drużyna, rynek)."""
    if not wagi_rynku or not cechy:
        return None
    sch = {"log": wagi_rynku.get("log") or [],
           "med": wagi_rynku.get("med") or {},
           "flagi": wagi_rynku.get("flagi") or [],
           "lin": wagi_rynku.get("lin")}
    X = macierz([cechy], sch)
    beta = np.array(wagi_rynku.get("beta") or [], dtype=float)
    if X.shape[1] != beta.shape[0]:
        # ⚑ Rozjazd schematu z wagami: NIE zgadujemy, bo prognoza z niepełnym
        # zestawem cech wygląda jak każda inna. Cisza znaczy „nie wiemy".
        return None
    return float(np.exp(np.clip(X @ beta, -8.0, 8.0))[0])


def p_powyzej(lambda_: float | None, linia: float,
              r_nb: float | None = None) -> float | None:
    """P(liczba zdarzeń > linia). Poisson, a przy `r_nb` — ujemny dwumianowy.

    Linia bukmachera jest połówkowa (4,5 / 12,5), więc „powyżej 4,5" znaczy
    „co najmniej 5" — bez remisów na linii.

    `r_nb` bierze się z pomiaru rozrzutu na danych treningowych
    (`kształt_nb`). Przy rożnych i strzałach Poisson jest za wąski, a to psuje
    szansę dokładnie na tych liniach, na których zakład jest ciekawy.
    """
    if lambda_ is None or lambda_ <= 0:
        return None
    prog = math.floor(float(linia))
    if r_nb and r_nb > 0:
        # NB2 z μ i r: p = r/(r+μ), P(X=k) = C(k+r−1,k) p^r (1−p)^k
        p0 = r_nb / (r_nb + lambda_)
        skladnik = p0 ** r_nb
        suma = skladnik
        for k in range(1, prog + 1):
            skladnik *= (r_nb + k - 1.0) / k * (1.0 - p0)
            suma += skladnik
    else:
        skladnik = math.exp(-lambda_)
        suma = skladnik
        for k in range(1, prog + 1):
            skladnik *= lambda_ / k
            suma += skladnik
    return float(min(max(1.0 - suma, 1e-6), 1.0 - 1e-6))


def rozklad_liczby(lambda_: float, r_nb: float | None = None,
                   tol: float = 1e-9, k_max: int = 400) -> list[float]:
    """P(X=k) dla k = 0, 1, … — Poisson, a przy `r_nb` ujemny dwumianowy
    (ta sama parametryzacja co `p_powyzej`). Ucięty, gdy ogon < `tol`."""
    lam_ = max(float(lambda_), 1e-9)
    if r_nb and r_nb > 0:
        p0 = r_nb / (r_nb + lam_)
        sk = p0 ** r_nb
        krok = lambda k: (r_nb + k - 1.0) / k * (1.0 - p0)
    else:
        sk = math.exp(-lam_)
        krok = lambda k: lam_ / k
    out, suma = [sk], sk
    for k in range(1, k_max):
        sk *= krok(k)
        out.append(sk)
        suma += sk
        if 1.0 - suma < tol and k > lam_:
            break
    return out


# ⚑ „KTO WIĘCEJ" NA MODELU UCZONYM (2026-10-05, właściciel: „kto więcej
# przenosimy na nowy model"). Do dziś ten rynek liczył WYŁĄCZNIE stary
# rachunek (`counts.porownanie_druzyn`) — bez stempla, bez warstw, jako jedyny
# strumień „uczony" w `ZRODLO_SZANSY` nie liczony modelem.
#
# Dwie λ drużyn z `prognoza` (SUROWE, bez ściągania do linii — tu nie ma
# linii), rozkład NB każdej, P(gospodarz > gość), remis, P(gość > gospodarz).
# Test historyczny na 292 rozliczonych typach (λ obu drużyn zapisane PRZED
# meczem przy ich typach drużynowych): Brier 0,2210 — stary rachunek 0,2212,
# cena 0,2208; deklaracja 60,3% przy trafieniach 64,4% (stary 70,3%).
# Ściąganie λ ku sobie (0,2 / 0,35 / 0,5) psuło Brier (0,2239 / 0,2278 /
# 0,2333), mniejszy rozrzut (r × 1,5–3, Poisson) nie zmieniał nic (±0,0005)
# — zostaje czysty rozkład modelu. Selekcja po tej liczbie: p ≥ 0,70 → 83,6%
# trafień (n=55), p ≥ 0,65 → 73,6% (n=106).
def porownanie(lam_h: float | None, r_h: float | None,
               lam_a: float | None, r_a: float | None
               ) -> tuple[float, float, float] | None:
    """(P(gospodarz więcej), P(remis), P(gość więcej)) albo None."""
    if not lam_h or not lam_a or lam_h <= 0 or lam_a <= 0:
        return None
    ph = rozklad_liczby(lam_h, r_h)
    pa = rozklad_liczby(lam_a, r_a)
    cdf_a, c = [], 0.0
    for v in pa:
        cdf_a.append(c)          # P(A < k)
        c += v
    cdf_h, c = [], 0.0
    for v in ph:
        cdf_h.append(c)
        c += v
    p_h = sum(ph[k] * (cdf_a[k] if k < len(cdf_a) else 1.0) for k in range(len(ph)))
    p_a = sum(pa[k] * (cdf_h[k] if k < len(cdf_h) else 1.0) for k in range(len(pa)))
    p_r = max(0.0, 1.0 - p_h - p_a)
    return round(p_h, 4), round(p_r, 4), round(p_a, 4)


def p_strony(lambda_: float | None, linia: float, strona: str,
             r_nb: float | None = None) -> float | None:
    """Szansa WYBRANEJ strony zakładu — jedna λ, dwie strony, suma równa 1.

    ⚑ To jest CZYSTY ROZKŁAD, bez polityki — dostajesz dokładnie tę λ, którą
    podałeś. Wycena zakładu idzie przez `wycena()` niżej i to ona ściąga λ.
    Nie wołać tej funkcji wprost do wyceny typu (pilnuje tego test
    `test_wycena_jest_jedyna_droga_do_szansy`).
    """
    p = p_powyzej(lambda_, linia, r_nb)
    if p is None:
        return None
    return p if strona == "powyzej" else 1.0 - p


# ⚑⚑⚑⚑ MODEL ZA MOCNO UFA WŁASNYM ODCHYLENIOM (2026-08-23).
#
# Zmierzone na 3003 rozliczeniach modelu uczonego: λ jest ZAWYŻONA o 13% tam,
# gdzie gramy „powyżej" (iloraz faktyczna/λ = 0,869), i ZANIŻONA o 5% przy
# „poniżej" (1,050). To nie jest wada strony ani skali λ — w TYM SAMYM rynku
# i tym samym paśmie λ strony i tak się rozjeżdżają, w 9 z 9 sprawdzonych
# przypadków:
#
#     rynek           pasmo λ   „poniżej"   „powyżej"   różnica
#     team_corners      3–5       1,072       0,715      +0,357
#     team_corners      5–8       1,219       0,821      +0,399
#     team_sot          3–5       1,089       0,778      +0,311
#     team_goals        1–2       1,164       0,889      +0,274
#
# MECHANIZM: λ ma duży rozrzut błędu, a wybór strony ten rozrzut SELEKCJONUJE.
# Gdy λ wypadnie przypadkiem za wysoko — gramy „powyżej" i zdarzeń jest mniej.
# Gdy za nisko — gramy „poniżej" i jest ich więcej. Model nie myli się w jedną
# stronę; myli się w tę, którą właśnie obstawiliśmy. Lekarstwem nie jest
# korekta po stronie (przestrzeliwuje, patrz niżej), tylko mniejsze zaufanie
# do samego odchylenia.
#
# ZYSK BRIER wobec stanu sprzed zmiany, każdy wycinek próby osobno:
#
#     wycinek              w=0,90   w=0,80   w=0,70   w=0,60
#     CAŁOŚĆ (3003)       -0,0015  -0,0025  -0,0030  -0,0029
#     I połowa            -0,0021  -0,0039  -0,0051  -0,0057
#     II połowa           -0,0009  -0,0012  -0,0010  -0,0001
#     pierwsza trzecia    -0,0018  -0,0031  -0,0039  -0,0041
#     środkowa trzecia    -0,0013  -0,0022  -0,0025  -0,0022
#     ostatnia trzecia    -0,0014  -0,0023  -0,0027  -0,0024
#
# Znak trzyma WSZĘDZIE. Luka deklaracji spada z −7,2 do −5,0 pp; na „powyżej"
# z −10,1 do −7,7 pp, a „poniżej" zostaje nietknięte (+0,0003, czyli zero).
# Przy mocniejszym ściąganiu „poniżej" zaczyna tracić (w=0,6: +0,0027), więc
# 0,80 jest wartością BEZPIECZNĄ, a nie optymalną na papierze.
#
# ⚑ CZEGO NIE ROBIĆ: ściągania do ŚREDNIEJ RYNKU zamiast do linii. Zmierzone
# na tej samej próbie, baza z I połowy: Brier 0,2267 → 0,2360 przy w=0,5.
# Baza własna nie zastępuje linii. Nie wracać bez nowego pomysłu.
#
# ⚑ NIEROZSTRZYGNIĘTE: efekt na TRAFNOŚĆ półki. Model ma 6 dób produkcji,
# wymiana po ściągnięciu dotyczy 5–8 typów i wynik siedzi w zerze. Poprawa
# kalibracji jest pewna, zysk trafności NIE JEST udowodniony — nie cytować.
# ⚑ 0,80 → 0,60 (2026-09-14): na 6798 rozliczeniach drużynowych modelu
# uczonego nachylenie (fakt−linia)~(λ−linia) po ściągnięciu 0,80 nadal
# 0,59–0,88, Brier kandydatów OOS 0,2305 → 0,2293 przy 0,60, 0,2322 przy 0,40.
# Trafności listy NIE zmienia (symulacja 24 dób) — to porządek w liczbie,
# nie naprawa.
SCIAGANIE_LAMBDY_DO_LINII = 0.60   # 1,0 = wyłączone; powrót jedną wartością
# ⚑ ZAWODNICY BEZ ŚCIĄGANIA (2026-09-15). 0,60 dobrano na rynkach DRUŻYNOWYCH,
# gdzie linia leży blisko λ. U zawodników linia drabinki bywa daleko NAD λ
# („3+ strzały" przy λ 1,5) i ściągnięcie λ w stronę linii PODNOSI szansę
# każdego wysokiego szczebla — stąd pozorna „wartość" na kursach 2,5+.
# Zmierzone na dwóch niezależnych próbach, znak ten sam:
#   * księga, 4868 rozliczonych kandydatów zawodniczych „powyżej":
#       kurs 2,5–4: deklaracja 38,8% (0,6) / 35,7% (1,0), trafia 21,2%, cena 30,7%
#       kurs 4+:    deklaracja 28,3% (0,6) / 17,7% (1,0), trafia 11,9%, cena 19,3%
#       AUC modelu ponad cenę 0,353 → 0,499
#   * 188 szczebli ekspertów BET EKIPA rozliczonych naszymi danymi:
#       AUC ponad cenę 0,478 → 0,639, Brier 0,1758 → 0,1695;
#       „model ponad cenę" przy 1,0: 40,7% trafień przy cenie 27,1% (n=81)
# Stempel `p_sciag` (liczba przy 0,60) jedzie obok do księgi — porównanie na
# nowych rozliczeniach rozstrzygnie, czy zostaje.
SCIAGANIE_LAMBDY_ZAW = 1.0


def lambda_do_wyceny(lambda_: float | None, linia: float,
                     sila: float | None = None) -> float | None:
    """λ po ściągnięciu do linii — `linia + w·(λ − linia)`.

    `sila = 1,0` zwraca λ bez zmian i tak wygląda wyłączenie warstwy.
    """
    if lambda_ is None:
        return None
    w = SCIAGANIE_LAMBDY_DO_LINII if sila is None else float(sila)
    lam_ = float(lambda_)
    if w >= 1.0:
        return lam_
    return max(float(linia) + w * (lam_ - float(linia)), 1e-6)


def wycena(lambda_: float | None, linia: float, strona: str,
           r_nb: float | None = None, sila: float | None = None) -> dict | None:
    """JEDYNA droga od λ do szansy zakładu — wspólna dla wszystkich strumieni.

    Zwraca `{"p", "lam", "r_nb", "odl", "sciag"}` albo None, gdy nie wiemy.

    ⚑ DLACZEGO JEDNA FUNKCJA, A NIE TRZY WYWOŁANIA. Drużyny, zawodnicy i sumy
    liczyły to samo w trzech miejscach oddalonych o setki linii. Dokładnie ten
    układ kosztował nas już dwa razy cichy rozjazd — `ujemna_po_korekcie`
    z dwoma wejściami i `kal_strony`, której stempel nie dojeżdżał czterema
    białymi listami. Nowa ścieżka wyceny ma tędy przechodzić albo nie istnieć.
    Test `test_wycena_jest_jedyna_droga_do_szansy` pilnuje, że nikt nie zawoła
    `p_strony` z pominięciem tej funkcji.
    ⚑ `lam` i `odl` zostają liczone na SUROWEJ λ — świadomie. `odl` niesie
    regułę zasięgu (`MAX_ODLEGLOSC_LINII`), która pyta „czy model ma tu
    pokrycie". Liczona po ściągnięciu zmalałaby o jedną piątą i po cichu
    rozluźniła bramę, czyli zmieniła PODAŻ przy okazji zmiany kalibracji —
    a tego nikt nie mierzył. Jedna zmiana naraz.
    """
    if lambda_ is None:
        return None
    lam_ = float(lambda_)
    w = SCIAGANIE_LAMBDY_DO_LINII if sila is None else float(sila)
    p = p_strony(lambda_do_wyceny(lam_, linia, w), linia, strona, r_nb)
    if p is None:
        return None
    return {"p": round(float(p), 4), "lam": round(lam_, 3), "r_nb": r_nb,
            "odl": round(abs(float(linia) - lam_), 2),
            "sciag": w}


# ------------------------------------------------------- zasięg i widełki ----
#
# ⚑ GDZIE MODEL MA POKRYCIE, A GDZIE ZGADUJE (zmierzone 2026-08-17 na 4470
# rozliczonych typach). Luka deklaracji wobec odległości linii od λ:
#
#     |linia − λ|    n      udział   deklaruje   trafia    luka
#     0–1          2730      61%      50,8%     50,5%    −0,3 pp
#     1–2          1182      26%      50,8%     49,6%    −1,2 pp
#     2–3           423       9%      53,4%     52,2%    −1,1 pp
#     3–4            95       2%      65,0%     60,0%    −5,0 pp
#     4+             40       1%      85,5%     70,0%   −15,5 pp
#
# Trzy procent typów niesie CAŁĄ lukę na górze rozkładu. Model liczy λ
# poprawnie — myli się dopiero w skrajnym ogonie, gdzie „poniżej 8,5 rożnych"
# przy λ = 4 deklaruje 85%, a wchodzi 70%.
#
# ⚑ PRÓBOWAŁEM TEGO KALIBRACJĄ I NIE DZIAŁA (nie wracać bez nowego pomysłu).
# Krzywa Platta uczona out-of-fold na 18 tys. par syntetycznych linii wyszła
# b ≈ 1,00–1,05, Brier bez zmian, a na realnych typach nawet gorzej
# (0,2276 → 0,2284). Powód: w typowym zakresie model jest dobrze skalibrowany,
# więc jedna krzywa nie ma czego naprawiać — problem jest LOKALNY, w ogonie.
#
# ⚑⚑⚑⚑ TA REGUŁA JEST MARTWA I MA TAKA ZOSTAĆ (sprawdzone 2026-08-23).
#
# `w_zasiegu` i `dopuszczony` NIE SĄ wołane z pipeline'u — pipeline bierze
# z `POLKI` wyłącznie `limit_dobowy`. Zdanie „nie gramy tam, gdzie nie mamy
# pokrycia", które stało tu wcześniej, opisywało regułę bez odbiorcy.
#
# Sprawdziłem, czy podłączyć — NIE. Tabela wyżej mierzy LUKĘ i jest
# prawdziwa: kalibracja w ogonie faktycznie się sypie. Ale celem produktu
# jest od 20.08 TRAFNOŚĆ ([[cel-produktu-to-trafnosc]]), a w tej mierze ogon
# jest NAJLEPSZY, nie najgorszy (księga, 3334 rozliczenia modelu):
#
#     |linia − λ|    n      udział   deklaruje   trafia    luka
#     0–1          2125     63,7%     55,1%     48,0%    −7,1 pp
#     1–2           842     25,3%     67,6%     61,0%    −6,6 pp
#     2–2,5         164      4,9%     74,7%     64,0%   −10,7 pp
#     2,5–3         109      3,3%     75,3%     69,7%    −5,6 pp
#     3–4            69      2,1%     79,0%     65,2%   −13,8 pp
#     4+             25      0,7%     84,7%     68,0%   −16,7 pp
#
# Trafność ROŚNIE z odległością. Symulacja półki: próg 2,5 daje 0,0 / −1,0 /
# −0,7 pp przy limitach 12/15/20, a próg 1,5 już −6,0 / −6,7 / −7,1 pp.
# Podłączenie bramy wycięłoby pasmo o najwyższej trafności — dokładnie ten
# sam błąd co bramy wartości ([[bramy-wartosci-vs-cel-trafnosci]]): filtr
# dobrany pod inną miarę niż cel.
#
# ⚑ Kto chce to podłączyć, musi najpierw pokazać, że cel wrócił do ZYSKU.
# Stałą i funkcje zostawiam, bo niosą ten pomiar i `POLKI` się do nich
# odwołują — ale to jest wiedza, nie brama.
MAX_ODLEGLOSC_LINII = 2.5


def w_zasiegu(lambda_: float | None, linia: float,
              max_odl: float = MAX_ODLEGLOSC_LINII) -> bool:
    """Czy linia leży blisko λ. ⚑ NIE JEST BRAMĄ — patrz nota wyżej.

    Nic w produkcji tego nie woła i tak ma zostać: pasmo, które ta reguła
    odcina, trafia LEPIEJ niż pasmo, które przepuszcza.
    """
    if lambda_ is None:
        return False
    return abs(float(linia) - float(lambda_)) <= float(max_odl)


# WIDEŁKI PÓŁEK — cztery liczby i jedno kryterium kolejności (szansa modelu).
# Decyzja właściciela 17.08: „wyższe kursy realnie przeanalizowane przez model,
# bez zbędnych widełek", cel to TRAFNOŚĆ w obu zakładkach.
#
# Zmierzone (4470 typów, 22 dni):
#   wysoka szansa, limit 15/d, z regułą zasięgu   trafność 75,1%
#   wyższe kursy,  limit  6/d, BEZ reguły         trafność 53,4%, kurs 1,93
#
# ⚑ GÓRNE 2,20 NIE JEST WIDEŁKĄ Z BIURKA. Powyżej model jest ANTY-SYGNAŁEM:
# przy kursach 2,40–2,80 typy z najwyższą szansą trafiają 30,8%, a z najniższą
# 46,7% (górna tercja wobec dolnej, n=360). Bez tej granicy zakładka „wyższe
# kursy" pokazywałaby najpewniejsze typy o trafności 31%.
#
# ⚑ POLE `zasieg` NIE MA ODBIORCY (sprawdzone 23.08). Pipeline czyta stąd sam
# `limit_dobowy`; `dopuszczony()`, które jako jedyne patrzy na `zasieg`, nie
# jest wołane znikąd. Liczba 75,1% wyżej opisuje więc symulację z regułą,
# a nie to, co robi produkt — i tak ma zostać, bo na księdze reguła
# POGARSZA trafność półki (pełny pomiar przy `MAX_ODLEGLOSC_LINII`).
# Zostawiam pole, żeby nie udawać, że tej symulacji nie było.
# ⚑ 2026-09-14, decyzja właściciela po pomiarze „czy model się uczy":
# żadna reguła wyboru nie zmienia trafności listy poza szumem (72–75% przy
# każdej), bo kurs porządkuje typy lepiej niż model. Jedyną dźwignią
# trafności jest PRÓG KURSU (pomiar 20.08: do 1,45 → 76,5%, do 1,30 → 78,6%).
# Stąd: pewniaki drużynowe do 1,45 (`KURS_MAX_PEWNIAKA`), półka wyższych
# kursów (trafia 55%, ściąga średnią doby o ~5 pp) z 6 do 3, a zwolnione
# miejsca idą do pewniaków (15 → 18), żeby podaż 21 została.
# Zawodnicy zostają na 1,80: 33 z 63 ich typów na liście stoi w 1,45–1,80,
# sufit 1,45 zostawiłby osobny limit 21 w połowie pusty.
# ⚑ 2026-09-15, decyzja właściciela: 15 wysokiej szansy + 5 wyższych kursów NA
# DOBĘ, osobno dla drużyn i zawodników. Wyższe kursy trafiają ~55–58%, więc
# 3 → 5 obniża średnią obu zakładek łącznie o ~1,5 pp — to świadomy wybór
# (osobna podzakładka, osobna obietnica). Wybór w półkach: patrz
# `build_wc_fast.szansa_z_ceną` (wysoka) i `moc_listy` (wyższe).
POLKI = {
    "wysoka_szansa": {
        "kurs_min": 1.20, "kurs_max": 1.80,
        "limit_dobowy": 12, "zasieg": MAX_ODLEGLOSC_LINII,
    },
    "wyzsze_kursy": {
        "kurs_min": 1.80, "kurs_max": 2.20,
        "limit_dobowy": 8, "zasieg": None,
    },
}

# ⚑ LIMITY PER STRUMIEŃ I PÓŁKA (decyzja właściciela 2026-09-21, cel:
# TRAFNOŚĆ, nie przewaga nad ceną). Pomiar na kandydatach z księgi
# 20.08–21.09 (25 185 rozliczeń, ranking jak na liście, per doba i półka,
# skumulowana trafność do miejsca N, obie połowy września zgodne):
#   drużyny  wysoka szansa 1,20–1,45: ~75% do 15. miejsca (nie spada),
#            wyższe kursy  1,80–2,00: ~56% do 15., spadek od 16.;
#   zawodnicy wysoka szansa 1,20–1,80: ~65% do 15., 63% przy 20,
#            wyższe kursy  1,80–2,20: ~58% do 12., 54% przy 20.
# Do 21.09 obie półki miały 15 + 5 dla obu strumieni: lista to 15 tanich
# i 5 droższych, a droższe były jedyną półką z przewagą nad ceną (+4…+7 pp).
# Teraz 12 + 8 (drużyny, ~67% listy) i 10 + 8 (zawodnicy, ~62%). Kolejność
# w półce bez zmian — zmierzona: dzisiejsze klucze wygrały albo zremisowały
# (zawodnicy po najniższym kursie dawaliby 70%, ale przy śr. kursie 1,26).
# `POLKI[...]["limit_dobowy"]` zostaje jako wartość dla drużyn (i zapas dla
# typu bez strumienia); Skuteczność pokazuje limit per strumień.
LIMITY_POLEK = {
    "druzyna": {"wysoka_szansa": 12, "wyzsze_kursy": 8},
    "zawodnik": {"wysoka_szansa": 10, "wyzsze_kursy": 8},
}

# ⚑⚑ PRÓG JAKOŚCI PÓŁKI WYSOKIEJ SZANSY (2026-10-05, właściciel: „cel 80%+,
# docelowo 90%+ trafionych typów na stronie"). Limit półki jest od teraz
# MAKSIMUM, nie liczbą do zapełnienia: nowy typ wchodzi tylko, gdy model daje
# ≥ 0,80 I cena bukmachera mówi ≥ 0,75 (kurs ~1,27 i niżej). Reszta liczy się
# w tle (`poza_publikacja = "ponizej_progu_jakosci"`).
#
# Symulacja na księdze, z zapełnianiem półki tak jak w produkcji (typ raz
# pokazany zostaje, kandydaci przychodzą cyklami), okres 18.08 / 14.09 / 22.09:
#   zawodnicy  bez progu   50,9% / 52,3% / 50,0%   ~6–8 typów na dobę
#              z progiem   81,6% / 79,4% / 88,9%   ~1–1,6 na dobę
#   drużyny    bez progu   73,1% / 71,2% / 74,4%   ~3–8 na dobę
#              z progiem   85,4% / 83,8% / 77,8%   ~2–3 na dobę
# Przyczyna 50% u zawodników (B1, 05.10): półka zapełnia się pierwszymi
# kandydatami (średnio 34 h przed domknięciem doby), a lepsi przychodzą
# później i trafiają do „poza listą dnia" — symulacja „kto pierwszy" daje
# dokładnie 50,0% przy kursie 1,48, jak lista. Próg nie wpuszcza słabych
# wczesnych typów, więc miejsca czekają na lepsze.
PROG_JAKOSCI_POLKI = {"wysoka_szansa": {"p": 0.80, "cena": 0.75}}

# ⚑⚑ DRUGA ŚCIEŻKA NA PÓŁKĘ WYSOKIEJ SZANSY (2026-10-06, właściciel: „wysoka
# trafialność, ale też jak najbardziej korzystne kursy"). Próg wyżej wpuszcza
# praktycznie tylko kursy do ~1,24 („cena" 0,75 to cena PO marży 7%). Druga
# ścieżka: typ DRUŻYNOWY z kursem 1,25–1,45, gdy jego rynek (rynek|strona)
# w pomiarze `rozliczanie.przewaga_rynkow` (model, ostatnie 30 dni) BIJE CENĘ
# (`przewaga > 0`) i model daje co najmniej tyle, ile kurs (p ≥ 1/kurs).
#
# Test dzień po dniu na księdze 18.08–06.10, rynki bijące cenę liczone tą samą
# funkcją wyłącznie z meczów sprzed danego dnia (bez zaglądania w przyszłość),
# kandydaci = wszystkie rozliczone wyceny modelu z liniami bukmachera:
#   reguła                                   trafia   n    /dobę  śr. kurs
#   rynek bije cenę + model ≥ kurs           81,1%   106    2,1    1,37
#     I połowa / II połowa                   81,7% / 80,4%
#   KONTROLA: rynek NIE bije + model ≥ kurs  69,7%   715   14,3    1,35
#   rynek bije cenę bez warunku modelu       76,3%   190
#   (zawodnicy tą samą regułą: 52% — dlatego tylko drużyny)
# Najwięcej niosą kartki „poniżej" (drużyny 85%, n=52; mecz 79%, n=24), reszta
# rynków razem 78% (n=54). Rynki NIE są wybrane ręcznie — lista zmienia się
# z pomiarem, więc rynek, który przestanie bić cenę, sam wypada.
# Powrót jedną wartością: pusty słownik wyłącza ścieżkę.
DRUGA_SCIEZKA_POLKI = {"wysoka_szansa": {"druzyna": {"kurs_min": 1.25, "kurs_max": 1.45}}}

# ⚑⚑ NAJTAŃSZE TYPY DRUŻYNOWE (2026-10-18, właściciel: „ok", cel: jak
# największa trafność i jak najwięcej takich typów). Drużyny po kursie
# 1,20–1,25 trafiają ~80%, a nasz model daje im średnio ~72% — kurs ocenia
# je trafniej niż my. Przez zaniżoną szansę wycinały je dwie bramy naraz:
# okno zgody (p < ceny po marży → „rozjazd_z_rynkiem", ~32 typy/dobę)
# i próg jakości wyżej (p ≥ 0,80). Na stronę trafiały ~2 z ~50 dziennie.
#
# Księga 14.09–17.10 (rozliczone, bez dubli), drużyny 1,19–1,25:
#   okres                 p ≥ 0,65 trafia    n
#   14–30.09              78,0%             404
#   01–10.10              81,1%             244
#   11–17.10              79,8%             549
#   każdy rynek osobno    78–84% (rożne, gole, celne, strzały, kartki)
#   szansa modelu < 0,65  72–75% (n=53) — stąd weto „model nie wyraźnie przeciw"
# Symulacja półki z limitami (20.09–17.10, 26 dni, dziś stoi średnio 4,5
# typu/dobę przy limicie 12, więc limit nie wiąże): +3,7 typu/dobę przy
# 83,3%, półka 4,5 → 8,2/dobę, trafność 79,7% → 81,3%. Jeden taki typ na
# mecz (`na_mecz`) — kilka linii tego samego meczu to jeden scenariusz.
# Powrót jedną wartością: pusty słownik wyłącza ścieżkę.
#
# ⚑ PRÓG 0,65 → 0,75 (2026-10-26, właściciel: „ok"). Tydzień na żywo 19–25.10
# (po korekcie rynek|strona) — księga, drużyny 1,20–1,25, szansa `p_model`:
#   0,65–0,70  67%   0,70–0,75  75%   ≥ 0,75  83% (n=111)
# 01–18.10 ≥ 0,75: 81–85% (stabilnie); pokazane 19–25.10: < 0,75 33/51,
# ≥ 0,75 27/33. Półka drużyn wysoka szansa trafiała 71–76% zamiast ~80%.
TANIE_DRUZYNY_POLKI = {"kurs_min": 1.20, "kurs_max": 1.25, "p_min": 0.75, "na_mecz": 1}

# ⚑ ZAWODNICY: ŚCIEŻKA „LOGIKA TYPERA” NA WYSOKĄ SZANSĘ (2026-10-26,
# właściciel: „model ma się opierać też na logice… sensowna ilość typów
# zawodniczych”). Dziś zawodnik wchodzi tylko przy modelu ≥ 0,80 i cenie
# ≥ 0,75 — w dni z małą liczbą meczów to 0–2 typy. Druga droga dla typu
# z pełnym uzasadnieniem, jak u typera:
#   * pewny w składzie — model zakłada ≥ `min_minut` minut gry,
#   * nic przeciw — żadnego argumentu przeciw (model/argumenty.py),
#   * co najmniej `min_powodow` z trzech: forma ≥ 4/5 i pokrycie ≥ 8/10,
#     średnia na 90 min ≥ linia + 1, rywal w górnych 35% ligi w oddawaniu,
#   * model „za” (≥ `p_min`), strona „powyżej”, kurs < `kurs_max`.
# Księga 18–25.10 (linie „powyżej” 1,19–1,45, bez dubli): logika + model
# ≥ 0,75 → 79,4% (n=97, połowy 81 / 78), dzisiejsza reguła model ≥ 0,80 →
# 77,0% (n=100) — ta sama trafność, drugie tyle kandydatów. Przy 1,45–1,80
# próba za mała (n=4), stąd sufit kursu. Omija okno zgody i próg jakości jak
# najtańsze drużyny; reszta bram (skład, weto, bilans opisu, limity) bez zmian.
LOGIKA_ZAWODNIKOW = {"kurs_max": 1.45, "p_min": 0.75, "min_minut": 80.0,
                     "forma": 4, "pokrycie": 0.80, "na_90_ponad_linie": 1.0,
                     "rywal_gora": 0.35, "min_powodow": 2}

# ⚑⚑ ZEJŚCIE PÓŁKI „WYŻSZE KURSY" DO 1,45 U DRUŻYN (2026-10-06, właściciel:
# „naszym celem jest, żeby te kursy się pojawiały, czy to wysoka szansa, czy
# wyższe kursy"). Typ drużynowy 1,45–1,80 nie miał żadnej półki (wysoka szansa
# kończy się dla drużyn na 1,45, wyższe kursy zaczynają od 1,80) — na stronie
# nie było go wcale. Wchodzi na „wyższe kursy" tą samą regułą co druga ścieżka
# (rynek bije cenę w pomiarze modelu z 30 dni, p ≥ 1/kurs), z OSOBNYM limitem
# dobowym, żeby nie wypychał typów 1,80–2,20 (cel: różne kursy na stronie).
#
# Test dzień po dniu, księga 18.08–06.10 (rynki bijące cenę tylko z meczów
# sprzed dnia), doba produktowa, kolejność listy p·√kurs:
#   limit 3/dobę   70,7%  n=99   śr. kurs 1,64
#   limit 4/dobę   74,8%  n=127
#   limit 6/dobę   73,3%  n=176  (3,5/d)   <- wybrany
#   limit 8/dobę   72,2%  n=216
#   bez limitu     65,7%  n=647  (I/II poł. 64,2/67,0); cena uczciwa ~57%
#   KONTROLA: rynek nie bije + model ≥ kurs 57,6%
# Zawodnicy w tym paśmie: najlepsza reguła 50% przy cenie 58% — bez zejścia.
#
# ⚑⚑ ZEJŚCIE TAKŻE U ZAWODNIKÓW (2026-11-28, właściciel: „możemy je wprowadzić,
# ale nie możemy zlikwidować wyższych kursów… jak największa trafialność, bez
# redukcji typów”). Zawodnik 1,45–1,80 formalnie stał na wysokiej szansie
# (1,20–1,80), ale próg jakości (cena ≥ 0,75 → kurs ≲ 1,33) i logika typera
# (kurs < 1,45) zostawiały to pasmo puste – na stronie nie było go wcale.
# Teraz wchodzi na „wyższe kursy” z OSOBNYM limitem 8, bez warunku „rynek bije
# cenę” (u zawodników nie działał: 06.10 50% przy cenie 58%), za to tymi samymi
# bramami co 1,80–2,20: okno zgody, skład, weto argumentu przeciw, bilans opisu.
# W liście idzie PO wszystkich innych typach (`wybierz_liste_publikowana`),
# więc nie zabiera miejsca żadnej półce ani zawodnikowi z innym typem.
# Symulacja na księdze 26.10–28.11 (kandydaci po oknie zgody, 33 doby, doba
# 6:00–6:00, 1 typ na zawodnika, 3 na mecz, kolejność szansa z ceną):
#   najlepsi z doby, limit 8   62,0%  6,9/d  (połowy 64 / 60), cena 65%
#   „kto pierwszy”, limit 8    60,1%  6,9/d  (realistycznie: miejsca zajmują
#                                              typy z wcześniejszych cykli)
#   + model ≥ 0,60 / + rdzeń    60,7% / 60,9% przy 6,4 / 4,9 na dobę – bez zysku
#   dla porównania 1,80–2,20 na stronie od 29.10: 22/58 = 38%
# Walk-forward 02–29.11 (top-8/d): po cenie 51,9%, po modelu 55,8% – pasmo
# trafia ~55–62% zależnie od bram, 1,80–2,20 ~38–44%.
ZEJSCIE_WYZSZYCH_KURSOW = {
    "druzyna": {"kurs_min": 1.45, "kurs_max": 1.80, "limit_dobowy": 6},
    "zawodnik": {"kurs_min": 1.45, "kurs_max": 1.80, "limit_dobowy": 8,
                 "rynek_bije_cene": False},
}


def limit_polki(polka: str | None, podmiot_typ: str | None) -> int | None:
    """Limit dobowy półki w danym strumieniu (None = półka nieznana)."""
    if not polka or polka not in POLKI:
        return None
    return int(LIMITY_POLEK.get(str(podmiot_typ or ""), {}).get(
        polka, POLKI[polka]["limit_dobowy"]))

# Sufit pewniaków PER STRUMIEŃ (patrz nota wyżej). Brak wpisu = widełki półki.
# zawodnicy 1,45–1,80 schodzą na „wyższe kursy” (ZEJSCIE_WYZSZYCH_KURSOW, 28.11)
KURS_MAX_PEWNIAKA = {"druzyna": 1.45, "zawodnik": 1.45}


# ⚑ SUFIT KURSU PER STRUMIEŃ — wytyczna właściciela 2026-08-20.
#
# Drużynowe i zawodnicze mają różny materiał, więc różny sufit: 2,00 dla
# drużyn, 2,20 dla zawodników. To jest OSTRZEJSZE niż wspólne 2,20 wyżej
# i celowo — pomiar z 17.08 pokazał, że powyżej 2,20 model jest ANTY-SYGNAŁEM,
# a granica dla drużyn wypada niżej.
#
# ⚑ DRABINKI NIE PODLEGAJĄ TEMU SUFITOWI. Stoją na innym rachunku (pokrycie
# Wilsona × mnożniki kontekstu), mają własny ekran i własny cel — kursy
# 1,5–6 (decyzja właściciela). Sufit dotyczy LISTY DNIA, nie produktu.
KURS_MAX_PODMIOTU = {"druzyna": 2.00, "zawodnik": 2.20}


def sufit_kursu(podmiot_typ: str | None) -> float:
    """Najwyższy kurs, jaki ten strumień może pokazać na liście dnia."""
    return KURS_MAX_PODMIOTU.get(str(podmiot_typ or ""), 2.20)


def polka_dla(kurs: float | None, podmiot_typ: str | None = None) -> str | None:
    """Na której półce stoi typ o tym kursie (None = poza zakresem produktu).

    `podmiot_typ` nakłada dodatkowy sufit strumienia (`KURS_MAX_PODMIOTU`).
    Bez niego działa jak dotąd — wspólne widełki z `POLKI`.
    """
    if not kurs:
        return None
    k = float(kurs)
    if podmiot_typ is not None and k > sufit_kursu(podmiot_typ):
        return None
    for nazwa, p in POLKI.items():
        if p["kurs_min"] <= k < p["kurs_max"]:
            if nazwa == "wysoka_szansa" and podmiot_typ is not None:
                sufit = KURS_MAX_PEWNIAKA.get(str(podmiot_typ))
                if sufit is not None and k > sufit:
                    return None
            return nazwa
    return None


def dopuszczony(kurs: float | None, lambda_: float | None,
                linia: float,
                podmiot_typ: str | None = None) -> tuple[bool, str | None]:
    """Czy typ wchodzi na którąkolwiek półkę. Zwraca (czy, powód odrzucenia).

    Powód jest zwracany zawsze, gdy typ odpada — cichych odrzuceń nie ma
    ([[ciche-odrzucenia-zasada]]).
    """
    polka = polka_dla(kurs, podmiot_typ)
    if polka is None:
        return False, "kurs_poza_polkami"
    zasieg = POLKI[polka]["zasieg"]
    if zasieg is not None and not w_zasiegu(lambda_, linia, zasieg):
        return False, "linia_poza_zasiegiem_modelu"
    return True, None


# ------------------------------------------------------------------ pomiary --
def zdanie_stanu(wagi: dict | None) -> str:
    """Jedna linia do logu cyklu — wagi bez licznika są nieodróżnialne od braku."""
    r = (wagi or {}).get("rynki") or {}
    zaw = (wagi or {}).get("rynki_zaw") or {}
    # ⚑ WARUNEK MUSI ZNAĆ WSZYSTKIE GRUPY. Dwa razy z rzędu (zawodnicy 17.08,
    # potem sumy) dopisanie nowej grupy zostawiało tu stary warunek, więc log
    # mówił „BRAK WAG", choć wagi były — i nikt by nie sprawdził, czy cykl
    # liczy nowym rachunkiem. Test na to jest.
    if not r and not zaw and not ((wagi or {}).get("rynki_sum") or {}):
        return ("Model uczony: BRAK WAG — cykl liczy starą formułą "
                "(uruchom scripts/trenuj_model.py)")
    wiek = (int(time.time()) - int((wagi or {}).get("trenowano_ts") or 0)) / 3600.0
    czesci = []
    if r:
        czesci.append(f"{len(r)} drużynowych (" + ", ".join(
            f"{k.replace('team_', '')} n={v['n']}" for k, v in sorted(r.items())
        ) + ")")
    else:
        # ⚑ brak jednego strumienia nie może wyglądać jak brak wag ani jak
        # komplet — cykl liczyłby wtedy drużyny starą formułą po cichu
        czesci.append("⚑ ZERO drużynowych")
    if zaw:
        czesci.append(f"{len(zaw)} zawodniczych ({', '.join(sorted(zaw))})")
    else:
        czesci.append("⚑ ZERO zawodniczych")
    sumy = (wagi or {}).get("rynki_sum") or {}
    czesci.append(f"{len(sumy)} sum meczowych" if sumy
                  else "⚑ ZERO sum meczowych")
    return (f"Model uczony: wersja {(wagi or {}).get('wersja')}, "
            + ", ".join(czesci) + f", wagi sprzed {wiek:.0f} h")


# ===========================================================================
# ZAWODNICY — ten sam model, trzy różnice
# ===========================================================================
#
# ⚑ MINUTY. Zawodnik grający 60 minut ma inną szansę niż grający 90, więc model
# uczy się TEMPA na 90 minut: `log λ = log(minuty/90) + β·cechy`. Offset nie
# jest szacowany — jest znany. Bez niego model próbowałby wytłumaczyć cechami
# to, że ktoś raz zagrał 20, a raz pełny mecz.
#
# ⚑ POZYCJA. Napastnik strzela więcej niż obrońca, a pozycja zmienia się
# z meczu na mecz (bank trzyma `game_positions` per mecz). Wchodzi jako trzy
# grupy, DEF jako odniesienie.
#
# ⚑ ŹRÓDŁO. Nie magazyn drużynowy, a bank `trend_lib` (176 718 obserwacji,
# 4997 serii). Ten istniał od dawna i właśnie dlatego strumień zawodniczy się
# POPRAWIAŁ, gdy drużynowy się psuł ([[model-nie-ma-pamieci-druzyn]]).
#
# Zmierzone 17.08 na 260 rozliczonych typach zawodniczych (model widział tylko
# historię sprzed meczu, minuty z oczekiwanych):
#
#                        deklaruje   weszło    luka      Brier   log-loss
#     DZIŚ (produkcja)     49,4%    36,9%   −12,5 pp   0,2305    0,6559
#     MODEL UCZONY         43,6%    36,9%    −6,7 pp   0,2263    0,6494
#
# Czego się nauczył: strzały — własne tempo +0,52, napastnik +0,45, środkowy
# +0,29; faule — tempo +0,42, środkowy +0,15; odbiory — napastnik −0,16.
# Minuty mają współczynnik UJEMNY (−0,09…−0,14): kto gra pełne mecze, ma niższe
# tempo na 90 minut, bo to częściej obrońcy i gracze bez rotacji.

# Rynki zawodnicze, które bank realnie niesie.
# ⚑ 2026-09-14: dołożone zza pola, celne zza pola, głową, celne głową i spalone.
# Do tego dnia bank miał „zero serii" tych rynków nie dlatego, że danych nie
# ma, tylko dlatego, że zapis banku szedł PRZED ich utworzeniem (365Scores
# i mapy strzałów statshub) — patrz `build_wc_fast._bank_lib`. Eksperci BET
# EKIPY grają zza pola najczęściej ze wszystkiego (22 z 45 typów Miłosza);
# u nas te rynki jechały starym rachunkiem bez pokrycia (565 wycen/cykl).
# Odbiory zostają w celach dla treningu, choć rynek jest WYCOFANY z produktu.
CELE_ZAW = ("shots", "sot", "fouls_committed", "fouls_won", "tackles",
            "shots_outside_box", "sot_outside_box", "headed_shots",
            "headed_sot", "offsides")
# Mecz krótszy niż to nic nie mówi o tempie: 5 minut z jednym strzałem dałoby
# tempo 18 na 90 minut.
MIN_MINUT_ZAW = 15.0
# ⚑ `rywal` ZAMIAST `opp` (2026-09-14). `opp` brał `opponent_average` z feedu
# statshub — jedną liczbę na CAŁĄ serię (nadchodzący rywal), którą trening
# przyklejał do każdego historycznego meczu. Model uczył się jej ze szumu:
# wagi produkcyjne log_opp wynosiły +0,013 / +0,017 / −0,002 / −0,048 / −0,011,
# czyli zawodnik nie miał rywala w rachunku. `rywal` to koncesja liczona PER
# MECZ z banku: ile ten rywal dopuszczał zawodnikom tej grupy pozycji na tym
# rynku w ostatnich `OKNO_RYWALA` meczach PRZED danym meczem, względem normy
# ligi do tej chwili. Ta sama funkcja w treningu (rywal meczu i) i w produkcji
# (rywal nadchodzący). Pomiar 14.09 (bank 70/30, test = najnowsze 30%): znak
# dodatni w 5/5 rynków (β +0,13…+0,20), Brier OOS −0,12…−0,43%. Na typach
# PUBLIKOWANYCH efekt jest w szumie (AUC w pasmach kursu 0,50) — bukmacher ma
# rywala w cenie. Wpięte jako naprawa usterki, nie jako dźwignia trafności;
# `p_bez_rywala` w `p_uczony` pozwala to sprawdzić na księdze.
CECHY_LOG_ZAW = ["t3", "t6", "t12", "min6", "liga", "rywal"]
OKNO_RYWALA = 10          # ostatnich meczów rywala
MIN_MECZY_RYWALA = 4      # mniej = brak profilu (None → mediana w macierzy)
TOLERANCJA_MECZU_S = 4 * 3600
CECHY_LIN_ZAW = ["dom", "udzial_startow"]
GRUPY_POZYCJI = ("DEF", "MID", "FWD")     # DEF = odniesienie, bez kolumny
_POZ_MAPA = {
    "G": "GK",
    "D": "DEF", "CB": "DEF", "LB": "DEF", "RB": "DEF", "LWB": "DEF", "RWB": "DEF",
    "M": "MID", "CM": "MID", "DM": "MID", "AM": "MID", "LM": "MID", "RM": "MID",
    "F": "FWD", "ST": "FWD", "CF": "FWD", "LW": "FWD", "RW": "FWD",
}


def grupa_pozycji(poz) -> str:
    """Pozycja z feedu na jedną z trzech grup (`NIE` = nie wiemy)."""
    p = str(poz or "").upper().strip()
    if not p:
        return "NIE"
    if p in _POZ_MAPA:
        return _POZ_MAPA[p]
    for ostatnia, grupa in (("G", "GK"), ("B", "DEF"), ("D", "DEF"),
                            ("M", "MID"), ("W", "FWD"), ("F", "FWD"),
                            ("S", "FWD"), ("T", "FWD")):
        if p.endswith(ostatnia):
            return grupa
    return "NIE"


def _chronologicznie(czasy: list) -> list[int]:
    """Indeksy serii od najstarszego. ⚑ Bank trzyma je MALEJĄCO."""
    n = len(czasy)
    idx = list(range(n))
    if n > 1 and (czasy[0] or 0) > (czasy[-1] or 0):
        idx = idx[::-1]
    return idx


def _jako_slownik(seria) -> dict | None:
    """Seria z banku jako słownik — także obiekt `StatshubTrend` z cyklu.

    ⚑ 2026-10-05: cykl podawał tu obiekty, a funkcje banku brały wyłącznie
    słowniki i resztę pomijały BEZ ŚLADU. Od wdrożenia rywala (14.09) tabela
    rywali w produkcji była pusta („0 drużyn, 0 profili"), więc model
    zawodników liczył każdy typ z neutralnym rywalem, choć trening go znał.
    """
    if isinstance(seria, dict):
        return seria
    d = getattr(seria, "__dict__", None)
    return d if isinstance(d, dict) else None


def tabela_rywali(lib: dict) -> dict:
    """Koncesje rywali z banku: {(rywal, rynek, grupa): (ts↑, Σc, Σmin)} + normy.

    Sumy są skumulowane, więc okno „ostatnie N meczów przed t" to dwie
    różnice. Obserwacja = jeden zawodnik-mecz (≥ 20 minut); mecz rywala
    to suma obserwacji wszystkich zawodników tej grupy w tym meczu.
    Bank może trzymać słowniki (magazyn, trening) albo obiekty `StatshubTrend`
    (cykl) — patrz `_jako_slownik`.
    """
    obs: dict = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    norm: dict = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for seria in (lib or {}).values():
        seria = _jako_slownik(seria)
        if seria is None:
            continue
        mk = str(seria.get("market_code") or "")
        if mk not in CELE_ZAW:
            continue
        counts = seria.get("counts") or []
        minuty = seria.get("minutes") or []
        czasy = seria.get("timestamps") or []
        rywale = seria.get("game_opponent_ids") or []
        pozycje = seria.get("game_positions") or []
        for i in range(min(len(counts), len(minuty), len(czasy), len(rywale))):
            m = float(minuty[i] or 0)
            if m < 20.0 or not czasy[i] or not rywale[i]:
                continue
            grp = grupa_pozycji(pozycje[i] if i < len(pozycje) and pozycje[i]
                                else seria.get("position"))
            if grp in ("NIE", "GK"):
                continue
            c = float(counts[i] or 0)
            o = obs[(int(rywale[i]), mk, grp)][int(czasy[i])]
            o[0] += c; o[1] += m
            nn = norm[(mk, grp)][int(czasy[i])]
            nn[0] += c; nn[1] += m

    def _skum(d):
        ts = sorted(d)
        return (ts, np.cumsum([d[t][0] for t in ts]), np.cumsum([d[t][1] for t in ts]))

    return {"prof": {k: _skum(d) for k, d in obs.items()},
            "norma": {k: _skum(d) for k, d in norm.items()}}


def profil_rywala(tabela: dict | None, rywal_id, rynek: str, grupa: str,
                  do_ts: int, okno: int = OKNO_RYWALA) -> dict | None:
    """Ile rywal dopuszczał tej grupie na tym rynku (ostatnie `okno` meczów
    PRZED `do_ts`): `{"stosunek", "per90", "norma", "n"}` albo None.

    `per90` = zdarzenia na 90 minut JEDNEGO zawodnika tej grupy (suma zdarzeń
    wszystkich zawodników grupy / suma ich minut · 90), `norma` — to samo dla
    całego banku do tej chwili, `stosunek` = per90 / norma.
    """
    if not tabela or not rywal_id or grupa in ("NIE", "GK", ""):
        return None
    try:
        p = tabela["prof"].get((int(rywal_id), rynek, grupa))
    except (TypeError, ValueError):
        return None
    if not p:
        return None
    ts, cc, cm = p
    j = bisect.bisect_left(ts, int(do_ts) - TOLERANCJA_MECZU_S)
    if j < MIN_MECZY_RYWALA:
        return None
    lo = j - min(okno, j)
    c = float(cc[j - 1] - (cc[lo - 1] if lo else 0.0))
    m = float(cm[j - 1] - (cm[lo - 1] if lo else 0.0))
    n = tabela["norma"].get((rynek, grupa))
    if not n or m <= 0:
        return None
    nts, nc, nm = n
    jn = bisect.bisect_left(nts, int(do_ts) - TOLERANCJA_MECZU_S)
    if jn < 1 or nm[jn - 1] <= 0 or nc[jn - 1] <= 0:
        return None
    norma = float(nc[jn - 1]) / float(nm[jn - 1]) * 90.0
    per90 = c / m * 90.0
    return {"stosunek": per90 / norma, "per90": per90, "norma": norma, "n": j - lo}


def koncesja_rywala(tabela: dict | None, rywal_id, rynek: str, grupa: str,
                    do_ts: int, okno: int = OKNO_RYWALA) -> float | None:
    """Stosunek koncesji rywala do normy (patrz `profil_rywala`); None = brak."""
    pr = profil_rywala(tabela, rywal_id, rynek, grupa, do_ts, okno)
    return None if pr is None else pr["stosunek"]


GRUPY_PL = {"DEF": "obrońcy", "MID": "pomocnicy", "FWD": "napastnicy"}


def cechy_zawodnika(seria: dict, do_ts: int | None = None,
                    oczekiwane_minuty: float | None = None,
                    tabela_rywali: dict | None = None,
                    rywal_id=None) -> dict | None:
    """Cechy zawodnika z jego serii w banku — tylko z meczów sprzed `do_ts`.

    `tabela_rywali` + `rywal_id` — koncesja rywala per mecz (patrz
    `CECHY_LOG_ZAW`); bez nich cecha `rywal` jest None (mediana = 1,0, czyli
    neutralnie). `rywal_id` domyślnie z `seria["opponent_id"]` (produkcja);
    trening podaje rywala KAŻDEGO meczu z `game_opponent_ids`.

    ⚑ JEDNA FUNKCJA DLA TRENINGU I PRODUKCJI (jak przy drużynach). W treningu
    `do_ts` to czas meczu, którego wynik jest celem; w produkcji — godzina
    nadchodzącego meczu.
    """
    counts = seria.get("counts") or []
    minuty = seria.get("minutes") or []
    czasy = seria.get("timestamps") or []
    n = min(len(counts), len(minuty), len(czasy))
    if n < MIN_HISTORII:
        return None
    prog = int(do_ts) if do_ts else int(time.time())
    idx = [j for j in _chronologicznie(czasy[:n]) if int(czasy[j] or 0) < prog]
    tempa = [float(counts[j] or 0) / float(minuty[j]) * 90.0
             for j in idx if float(minuty[j] or 0) >= MIN_MINUT_ZAW]
    if len(tempa) < MIN_HISTORII:
        return None
    min_hist = [float(minuty[j] or 0) for j in idx]
    started = seria.get("started") or []
    ostatnie = idx[-10:]
    pozycje = seria.get("game_positions") or []
    poz = grupa_pozycji(
        (pozycje[idx[-1]] if idx and idx[-1] < len(pozycje) and pozycje[idx[-1]]
         else None) or seria.get("position"))
    rywal = koncesja_rywala(
        tabela_rywali, rywal_id if rywal_id is not None else seria.get("opponent_id"),
        str(seria.get("market_code") or ""), poz, prog,
    ) if tabela_rywali else None
    return {
        "t3": _sr(tempa[-3:]), "t6": _sr(tempa[-6:]), "t12": _sr(tempa[-12:]),
        "min6": (float(oczekiwane_minuty) if oczekiwane_minuty
                 else (_sr(min_hist[-6:]) or 90.0)),
        "udzial_startow": (
            sum(1 for j in ostatnie if j < len(started) and started[j])
            / max(len(ostatnie), 1)
        ),
        "liga": float(seria.get("league_average") or 0) or None,
        "rywal": rywal,
        "dom": 1 if seria.get("is_home") else 0,
        "poz": poz,
        "n_hist": len(tempa),
    }


def wiersze_zawodnicze(lib: dict, tabela: dict | None = None
                       ) -> dict[str, list[dict]]:
    """{rynek: wiersze} z banku — cel, minuty i cechy z przeszłości."""
    out: dict[str, list[dict]] = defaultdict(list)
    if tabela is None:
        tabela = tabela_rywali(lib)
    for _, seria in (lib or {}).items():
        seria = _jako_slownik(seria)
        if seria is None:
            continue
        mk = str(seria.get("market_code") or "")
        if mk not in CELE_ZAW:
            continue
        counts = seria.get("counts") or []
        minuty = seria.get("minutes") or []
        czasy = seria.get("timestamps") or []
        rywale = seria.get("game_opponent_ids") or []
        n = min(len(counts), len(minuty), len(czasy))
        if n < MIN_HISTORII + 1:
            continue
        for i in _chronologicznie(czasy[:n]):
            m_i = float(minuty[i] or 0)
            if m_i < MIN_MINUT_ZAW:
                continue
            # rywal TEGO meczu (nie nadchodzący) — to jest cała naprawa
            c = cechy_zawodnika(seria, do_ts=int(czasy[i] or 0),
                                tabela_rywali=tabela,
                                rywal_id=(rywale[i] if i < len(rywale) else None) or 0)
            if c is None:
                continue
            out[mk].append({**c, "y": float(counts[i] or 0), "minuty": m_i,
                            "t": int(czasy[i] or 0),
                            "gracz": str(seria.get("player_id") or "")})
    return dict(out)


def schemat_zaw(wiersze: list[dict]) -> dict:
    uzyte, med = [], {}
    for c in CECHY_LOG_ZAW:
        sur = np.array([w.get(c) if w.get(c) is not None else np.nan
                        for w in wiersze], dtype=float)
        if np.isnan(sur).all():
            continue
        uzyte.append(c)
        med[c] = float(np.nanmedian(sur))
    return {"log": uzyte, "med": med}


def nazwy_cech_zaw(sch: dict) -> list[str]:
    return (["const"] + [f"log_{c}" for c in sch["log"]] + list(CECHY_LIN_ZAW)
            + [f"poz_{p}" for p in GRUPY_POZYCJI[1:]])


def macierz_zaw(wiersze: list[dict], sch: dict) -> np.ndarray:
    n = len(wiersze)
    kol = [np.ones(n)]
    for c in sch["log"]:
        sur = np.array([w.get(c) if w.get(c) is not None else np.nan
                        for w in wiersze], dtype=float)
        sur[np.isnan(sur)] = sch["med"][c]
        kol.append(np.log(np.maximum(sur, 0.0) + 0.1))
    for c in CECHY_LIN_ZAW:
        kol.append(np.array([float(w.get(c) or 0) for w in wiersze]))
    for p in GRUPY_POZYCJI[1:]:
        kol.append(np.array([1.0 if w.get("poz") == p else 0.0 for w in wiersze]))
    return np.column_stack(kol)


def trenuj_rynek_zaw(wiersze: list[dict], ridge: float = RIDGE) -> dict | None:
    """Wagi jednego rynku zawodniczego albo None, gdy próba za mała."""
    if len(wiersze) < MIN_WIERSZY_RYNKU:
        return None
    sch = schemat_zaw(wiersze)
    X = macierz_zaw(wiersze, sch)
    y = np.array([w["y"] for w in wiersze], dtype=float)
    off = np.log(np.maximum(
        np.array([w["minuty"] for w in wiersze], dtype=float), 1.0) / 90.0)
    beta = _irls(X, y, ridge, offset=off)
    mu = np.exp(np.clip(off + X @ beta, -8.0, 8.0))
    r = kształt_nb(y, mu)
    return {
        "beta": [round(float(b), 6) for b in beta],
        "cechy": nazwy_cech_zaw(sch),
        "log": sch["log"], "med": {k: round(v, 4) for k, v in sch["med"].items()},
        "n": len(wiersze),
        "sr_y": round(float(y.mean()), 4),
        "naddyspersja": round(naddyspersja(y, mu), 4),
        "r_nb": round(r, 3) if r is not None else None,
        "od": int(min(w.get("t") or 0 for w in wiersze)),
        "do": int(max(w.get("t") or 0 for w in wiersze)),
    }


def trenuj_zawodnikow(lib: dict, ridge: float = RIDGE) -> dict:
    """Wagi rynków zawodniczych z banku trendów."""
    out = {}
    for rynek, grp in sorted(wiersze_zawodnicze(lib).items()):
        w = trenuj_rynek_zaw(grp, ridge)
        if w is not None:
            out[rynek] = w
    return out


def lam_zaw(wagi_rynku: dict, cechy: dict,
            oczekiwane_minuty: float | None = None) -> float | None:
    """Oczekiwana liczba zdarzeń zawodnika, przeskalowana o minuty."""
    if not wagi_rynku or not cechy:
        return None
    sch = {"log": wagi_rynku.get("log") or [], "med": wagi_rynku.get("med") or {}}
    X = macierz_zaw([cechy], sch)
    beta = np.array(wagi_rynku.get("beta") or [], dtype=float)
    if X.shape[1] != beta.shape[0]:
        return None       # rozjazd schematu z wagami — cisza, nie zgadywanie
    minuty = float(oczekiwane_minuty or cechy.get("min6") or 90.0)
    off = math.log(max(minuty, 1.0) / 90.0)
    return float(np.exp(np.clip(off + X @ beta, -8.0, 8.0))[0])


def prognoza_zawodnika(wagi: dict | None, seria: dict, rynek: str,
                       linia: float, strona: str,
                       oczekiwane_minuty: float | None = None,
                       do_ts: int | None = None,
                       tabela_rywali: dict | None = None) -> dict | None:
    """Pełna prognoza dla zakładu zawodniczego — albo None, gdy nie wiemy.

    `tabela_rywali` (z `tabela_rywali(bank)`) włącza cechę `rywal` dla
    nadchodzącego rywala (`seria["opponent_id"]`); stempel `rywal` (stosunek
    do normy) i `p_bez_rywala` idą do księgi, żeby dało się zmierzyć, co ta
    cecha robi na PUBLIKOWANYCH typach (pomiar 14.09: w szumie).
    """
    wr = ((wagi or {}).get("rynki_zaw") or {}).get(rynek)
    if not wr or not seria:
        return None
    seria = {**seria, "market_code": seria.get("market_code") or rynek}
    cechy = cechy_zawodnika(seria, do_ts=do_ts,
                            oczekiwane_minuty=oczekiwane_minuty,
                            tabela_rywali=tabela_rywali)
    if cechy is None:
        return None
    lm = lam_zaw(wr, cechy, oczekiwane_minuty)
    if lm is None:
        return None
    out = wycena(lm, linia, strona, wr.get("r_nb"), sila=SCIAGANIE_LAMBDY_ZAW)
    if out is None:
        return None
    # liczba przy dawnym ściąganiu — pomiar obok (patrz SCIAGANIE_LAMBDY_ZAW)
    if SCIAGANIE_LAMBDY_ZAW != SCIAGANIE_LAMBDY_DO_LINII:
        _w06 = wycena(lm, linia, strona, wr.get("r_nb"))
        if _w06 is not None:
            out["p_sciag"] = _w06["p"]
    out["min"] = round(float(oczekiwane_minuty or cechy.get("min6") or 90.0), 1)
    try:
        out["skl"] = skladniki_zawodnika(wr, cechy, oczekiwane_minuty)
    except Exception:  # noqa: BLE001 – opis nie może kosztować wyceny
        pass
    if cechy.get("rywal") is not None and "rywal" in (wr.get("log") or []):
        lm0 = lam_zaw(wr, {**cechy, "rywal": None}, oczekiwane_minuty)
        w0 = (wycena(lm0, linia, strona, wr.get("r_nb"), sila=SCIAGANIE_LAMBDY_ZAW)
              if lm0 else None)
        if w0 is not None:
            out["rywal"] = round(float(cechy["rywal"]), 3)
            out["p_bez_rywala"] = w0["p"]
    pkw = pokrycie_zawodnika(seria, linia, do_ts)
    if pkw is not None:
        out["pkw"] = round(float(pkw), 3)
        out["pkn"] = meczow_w_pokryciu_zaw(seria, do_ts)
        p_mix, pokr = zmieszaj_z_pokryciem(out["p"], pkw, None, strona,
                                           waga=WAGA_POKRYCIA_ZAW)
        if pokr is not None:
            out["p_bez_pokrycia"] = round(float(out["p"]), 4)
            out["p"] = p_mix
            out["pokr"] = round(float(pokr), 3)
    return out


# ------------------------------------ POKRYCIE U ZAWODNIKÓW (24.08) ---------
#
# ⚑⚑ ZMIERZONE 24.08 I ODRZUCONE — WAGA ZOSTAJE ZEROWA. Nie sprawdzać drugi raz.
#
# Kryterium ustalone PRZED pomiarem: Brier lepszy o >= 2% out-of-sample, waga
# dobrana na I połowie próby. Wynik na 658 rozliczeniach zawodniczych:
#
#   sygnał                  AUC     górna 1/3   dolna 1/3
#   pokrycie zawodnika     0,556      56,0%       43,1%    (+12,8 pp)
#   szansa modelu          0,576      58,3%       44,0%    (+14,2 pp)
#
#   waga dobrana na I połowie: 0,2  ->  na II połowie -0,26% przy progu -2,0%
#
# ⚑ POKRYCIE ZAWODNICZE DZIAŁA SAMO (AUC 0,556, wyraźnie lepiej niż u drużyn,
# gdzie własne pokrycie dawało 0,499) — ale NIE DODAJE NIC PONAD MODEL, bo
# model zawodniczy uczy się z TEGO SAMEGO banku i już tę informację niesie.
# To jest inna sytuacja niż u drużyn: tam sygnał niósł RYWAL, którego cechy
# modelu opisywały tylko średnią, a nie częstość przekroczeń tej linii.
#
# Kod zostaje wpięty i STEMPLUJE `pkw`/`pkn` mimo zerowej wagi — dzięki temu
# karta może pokazać „przekroczył w 7 z 10", a księga zbiera próbę na wypadek,
# gdyby model zawodniczy się zmienił. Włączać wyłącznie po ponownym pomiarze
# `scripts/pomiar_pokrycia_zaw.py`, na NOWEJ próbie.
#
# ⚑ POKRYCIE LICZY SIĘ TYLKO Z MECZÓW REALNIE ROZEGRANYCH (>= `MIN_MINUT_ZAW`).
# Dwadzieścia minut na boisku to inny zakład niż pełne 90, a pokrycie liczone
# razem z takimi meczami zaniża się samo i myliłoby „słaby zawodnik" z „mało
# grał". Ta sama poprawka, którą model stosuje przy `tempa`.
# ⚑ SUMY MECZOWE — TEŻ ZMIERZONE 24.08 I ODRZUCONE. Pokrycie sumy (ile razy
# suma OBU drużyn przekroczyła linię, liczona z `s`+`sp` w magazynie) policzyło
# się dla 1681 z 1691 typów (99%), ale poprawa Briera wyszła poniżej progu:
#
#   sygnał                  AUC     górna 1/3   dolna 1/3
#   pokrycie sumy          0,545      58,6%       51,3%    (+7,3 pp)
#   szansa modelu          0,558      58,8%       49,3%    (+9,5 pp)
#
#   waga dobrana na I połowie: 0,6  ->  na II połowie -0,75% przy progu -2,0%
#
# ⚑ Poprawa JEST i jest konsekwentna (każda waga od 0,2 do 0,6 daje minus na
# obu połowach, najlepsza 0,4 daje -0,95%) — tylko za mała. Progu NIE zmieniamy
# po zobaczeniu wyniku: był ustalony przed pomiarem i to jest jedyne, co go
# broni przed dopasowaniem do tego, co akurat wyszło. Wracać z NOWĄ próbą,
# nie z nowym progiem.

WAGA_POKRYCIA_ZAW = 0.0


def _mecze_zawodnika(seria: dict | None, do_ts: int | None,
                     n: int = OKNO_POKRYCIA) -> list[float]:
    """Liczby zdarzeń z `n` ostatnich meczów, w których zawodnik realnie grał.

    Jedno miejsce decydujące, CO wchodzi do pokrycia — licznik i mianownik nie
    mogą się rozjechać.
    """
    if not isinstance(seria, dict):
        return []
    counts = seria.get("counts") or []
    minuty = seria.get("minutes") or []
    czasy = seria.get("timestamps") or []
    k = min(len(counts), len(minuty), len(czasy))
    if k < MIN_MECZOW_POKRYCIA:
        return []
    prog = int(do_ts) if do_ts else int(time.time())
    idx = [j for j in range(k)
           if int(czasy[j] or 0) < prog
           and float(minuty[j] or 0) >= MIN_MINUT_ZAW]
    idx.sort(key=lambda j: int(czasy[j] or 0))
    return [float(counts[j] or 0) for j in idx[-int(n):]]


def pokrycie_zawodnika(seria: dict | None, linia: float,
                       do_ts: int | None = None,
                       n: int = OKNO_POKRYCIA) -> float | None:
    """W ilu z `n` ostatnich rozegranych meczów zawodnik przekroczył `linię`."""
    if linia is None:
        return None
    wart = _mecze_zawodnika(seria, do_ts, n)
    if len(wart) < MIN_MECZOW_POKRYCIA:
        return None
    return sum(1 for w in wart if w > float(linia)) / len(wart)


def meczow_w_pokryciu_zaw(seria: dict | None, do_ts: int | None = None,
                          n: int = OKNO_POKRYCIA) -> int:
    """Mianownik dla karty — ile meczów realnie stoi za pokryciem."""
    return len(_mecze_zawodnika(seria, do_ts, n))


# ===========================================================================
# SUMY MECZOWE — cel liczony BEZPOŚREDNIO, nie splotem dwóch drużyn
# ===========================================================================
#
# ⚑ DLACZEGO NIE SPLOT. Sumę można by policzyć jako Poisson(λ_gosp + λ_gość)
# z modelu drużynowego, ale to zakłada NIEZALEŻNOŚĆ zdarzeń obu drużyn, a ona
# nie istnieje: korelacja rożnych między drużynami jest zmierzona i wynosi
# −0,127 ([[korelacja-druzyn]]). Magazyn ma w każdym rekordzie statystyki
# NASZE (`s`) i RYWALA (`sp`) z tego samego meczu, więc suma jest po prostu
# w danych i można się jej nauczyć wprost.
#
# ⚑ KAŻDY MECZ JEST W MAGAZYNIE DWA RAZY (raz z perspektywy każdej drużyny).
# Wiersz budujemy tylko z perspektywy GOSPODARZA i deduplikujemy po `event_id`
# — bez tego ta sama suma wchodziłaby do treningu podwójnie.
#
# Zmierzone 17.08 na 900 rozliczonych typach `match_*`:
#
#                        deklaruje   weszło    luka      Brier   log-loss
#     DZIŚ (produkcja)     65,5%    55,3%   −10,2 pp   0,2232    0,6401
#     MODEL UCZONY         53,8%    55,3%    +1,5 pp   0,2173    0,6237
#
# ⚑⚑ ALE NIE NA KAŻDYM RYNKU — przy przełączaniu patrzeć PER RYNEK:
#
#     match_corners  n=459   luka −11,5 → +0,4   Brier 0,2188 → 0,2054  lepszy
#     match_shots    n= 81   luka −28,6 → −16,9  Brier 0,2936 → 0,2490  lepszy
#     match_cards    n=201   luka  −5,1 → +6,5   Brier 0,2074 → 0,2213  GORSZY
#     match_sot      n=124   luka  −3,7 → +7,3   Brier 0,2187 → 0,2259  GORSZY
#
# Na kartkach i celnych meczowych model ZANIŻA — odwrotnie niż wszędzie
# indziej. Globalna średnia to ukrywa, więc decyzja o przełączeniu tych dwóch
# rynków musi mieć własny pomiar.

CELE_SUM = {"cor": "match_corners", "sh": "match_shots", "sot": "match_sot",
            "crd": "match_cards", "fol": "match_fouls"}
RYNEK_SUM_NA_KOD = {v: k for k, v in CELE_SUM.items()}
CECHY_LOG_SUM = ["suma6", "suma12", "gosp6", "gosc6", "kon_gosp", "kon_gosc",
                 "liga"]
MIN_WIERSZY_SUMY = 500     # rynków sum jest mniej niż drużynowych (mecz ≠ para)


def _suma_meczu(m: dict, kod: str) -> float | None:
    a = (m.get("s") or {}).get(kod)
    b = (m.get("sp") or {}).get(kod)
    if a is None or b is None:
        return None
    return float(a) + float(b)


def srednie_ligowe_sum(serie: dict[str, list], min_n: int = 20) -> dict:
    """{(liga, kod): średnia SUMY} — liczona z perspektywy gospodarza."""
    zbior: dict = defaultdict(list)
    for mecze in serie.values():
        for m in mecze:
            if int(m.get("h") or 0) != 1:
                continue
            for kod in CELE_SUM:
                v = _suma_meczu(m, kod)
                if v is not None:
                    zbior[(m.get("l"), kod)].append(v)
    return {k: float(np.mean(v)) for k, v in zbior.items() if len(v) >= min_n}


def cechy_sumy(kod: str, hist_gosp: list[dict], hist_gosc: list[dict],
               liga_sr: float | None) -> dict | None:
    """Cechy sumy meczowej — z historii OBU drużyn, tylko sprzed meczu."""
    sumy_g = [v for v in (_suma_meczu(h, kod) for h in hist_gosp) if v is not None]
    sumy_a = [v for v in (_suma_meczu(h, kod) for h in hist_gosc) if v is not None]
    if len(sumy_g) < MIN_HISTORII or len(sumy_a) < MIN_HISTORII:
        return None
    return {
        # ile pada W MECZACH obu drużyn — to jest istota tego rynku
        "suma6": _sr(sumy_g[-6:] + sumy_a[-6:]),
        "suma12": _sr(sumy_g[-12:] + sumy_a[-12:]),
        # ile notuje każda z nich i ile dopuszcza
        "gosp6": _sr([(h.get("s") or {}).get(kod) for h in hist_gosp[-6:]]),
        "gosc6": _sr([(h.get("s") or {}).get(kod) for h in hist_gosc[-6:]]),
        "kon_gosp": _sr([(h.get("sp") or {}).get(kod) for h in hist_gosp[-6:]]),
        "kon_gosc": _sr([(h.get("sp") or {}).get(kod) for h in hist_gosc[-6:]]),
        "liga": liga_sr,
    }


def wiersze_sum(mag: dict) -> dict[str, list[dict]]:
    """{rynek sumy: wiersze} — jeden wiersz na MECZ, nie na parę (mecz, drużyna)."""
    serie = _serie(mag)
    liga_sr = srednie_ligowe_sum(serie)
    out: dict[str, list[dict]] = defaultdict(list)
    widziane: set = set()
    for _tid, mecze in serie.items():
        for i, m in enumerate(mecze):
            if int(m.get("h") or 0) != 1 or i < MIN_HISTORII:
                continue
            ev = m.get("e")
            if ev in widziane:
                continue
            widziane.add(ev)
            czas = int(m.get("t") or 0)
            hist_g = mecze[:i]
            hist_a = [h for h in serie.get(str(m.get("o")), [])
                      if int(h.get("t") or 0) < czas]
            if len(hist_a) < MIN_HISTORII:
                continue
            for kod, rynek in CELE_SUM.items():
                y = _suma_meczu(m, kod)
                if y is None:
                    continue
                c = cechy_sumy(kod, hist_g, hist_a,
                               liga_sr.get((m.get("l"), kod)))
                if c is None:
                    continue
                out[rynek].append({**c, "y": y, "t": czas})
    return dict(out)


def schemat_sum(wiersze: list[dict]) -> dict:
    uzyte, med = [], {}
    for c in CECHY_LOG_SUM:
        sur = np.array([w.get(c) if w.get(c) is not None else np.nan
                        for w in wiersze], dtype=float)
        if np.isnan(sur).all():
            continue
        uzyte.append(c)
        med[c] = float(np.nanmedian(sur))
    return {"log": uzyte, "med": med}


def nazwy_cech_sum(sch: dict) -> list[str]:
    return ["const"] + [f"log_{c}" for c in sch["log"]]


def macierz_sum(wiersze: list[dict], sch: dict) -> np.ndarray:
    kol = [np.ones(len(wiersze))]
    for c in sch["log"]:
        sur = np.array([w.get(c) if w.get(c) is not None else np.nan
                        for w in wiersze], dtype=float)
        sur[np.isnan(sur)] = sch["med"][c]
        kol.append(np.log(np.maximum(sur, 0.0) + 0.5))
    return np.column_stack(kol)


def trenuj_rynek_sum(wiersze: list[dict], ridge: float = RIDGE) -> dict | None:
    if len(wiersze) < MIN_WIERSZY_SUMY:
        return None
    sch = schemat_sum(wiersze)
    X = macierz_sum(wiersze, sch)
    y = np.array([w["y"] for w in wiersze], dtype=float)
    beta = _irls(X, y, ridge)
    mu = np.exp(np.clip(X @ beta, -8.0, 8.0))
    r = kształt_nb(y, mu)
    return {
        "beta": [round(float(b), 6) for b in beta],
        "cechy": nazwy_cech_sum(sch),
        "log": sch["log"], "med": {k: round(v, 4) for k, v in sch["med"].items()},
        "n": len(wiersze),
        "sr_y": round(float(y.mean()), 4),
        "naddyspersja": round(naddyspersja(y, mu), 4),
        "r_nb": round(r, 3) if r is not None else None,
        "od": int(min(w.get("t") or 0 for w in wiersze)),
        "do": int(max(w.get("t") or 0 for w in wiersze)),
    }


def trenuj_sumy(mag: dict, ridge: float = RIDGE) -> dict:
    out = {}
    for rynek, grp in sorted(wiersze_sum(mag).items()):
        w = trenuj_rynek_sum(grp, ridge)
        if w is not None:
            out[rynek] = w
    return out


def przygotuj_sumy(mag: dict, ctx: dict | None = None) -> dict:
    """Kontekst sum — dokłada średnie ligowe SUM do kontekstu drużynowego."""
    ctx = dict(ctx or przygotuj(mag))
    ctx["liga_sr_sum"] = srednie_ligowe_sum(ctx["serie"])
    return ctx


def powod_braku_sumy(wagi: dict | None, ctx: dict, gospodarz_id, gosc_id,
                     rynek: str, do_ts: int | None = None) -> str:
    """To samo co `powod_braku`, dla sum meczowych (patrz tam)."""
    if not wagi:
        return "brak_wag"
    if not ctx:
        return "brak_kontekstu"
    if not ((wagi.get("rynki_sum") or {}).get(rynek)):
        return "rynek_nietrenowany"
    kod = RYNEK_SUM_NA_KOD.get(rynek)
    if kod is None:
        return "rynek_nieznany"
    serie = ctx.get("serie") or {}
    prog = int(do_ts or time.time())
    braki = [nazwa for nazwa, tid in (("gospodarz", gospodarz_id), ("gosc", gosc_id))
             if str(tid) not in serie]
    if braki:
        return "nie_ma_w_magazynie_" + "_".join(braki)
    for nazwa, tid in (("gospodarz", gospodarz_id), ("gosc", gosc_id)):
        hist = [h for h in serie.get(str(tid), []) if int(h.get("t") or 0) < prog]
        sumy = [v for v in (_suma_meczu(h, kod) for h in hist) if v is not None]
        if len(sumy) < MIN_HISTORII:
            return f"{nazwa}_sumy_{len(sumy)}_z_{MIN_HISTORII}"
    return "inne"


def prognoza_sumy(wagi: dict | None, ctx: dict, gospodarz_id, gosc_id,
                  liga, rynek: str, linia: float, strona: str,
                  do_ts: int | None = None) -> dict | None:
    """Prognoza sumy meczowej — albo None, gdy którejś drużyny nie znamy."""
    wr = ((wagi or {}).get("rynki_sum") or {}).get(rynek)
    kod = RYNEK_SUM_NA_KOD.get(rynek)
    if not wr or not kod or not ctx:
        return None
    serie = ctx.get("serie") or {}
    prog = int(do_ts or time.time())
    hist_g = [h for h in serie.get(str(gospodarz_id), [])
              if int(h.get("t") or 0) < prog]
    hist_a = [h for h in serie.get(str(gosc_id), [])
              if int(h.get("t") or 0) < prog]
    # ⚑ LIGA Z HISTORII, GDY WOŁAJĄCY JEJ NIE ZNA. Ścieżka sum meczowych nie ma
    # pod ręką id rozgrywek, a średnia ligowa jest najmocniejszą cechą tego
    # modelu (log_liga +0,36…+0,77). Bez tego fallbacku wchodziłaby mediana
    # WSZYSTKICH lig, czyli liczba z innego poziomu rozgrywek.
    if liga is None and hist_g:
        liga = hist_g[-1].get("l")
    cechy = cechy_sumy(kod, hist_g, hist_a,
                       (ctx.get("liga_sr_sum") or {}).get((liga, kod)))
    if cechy is None:
        return None
    sch = {"log": wr.get("log") or [], "med": wr.get("med") or {}}
    X = macierz_sum([cechy], sch)
    beta = np.array(wr.get("beta") or [], dtype=float)
    if X.shape[1] != beta.shape[0]:
        return None
    lm = float(np.exp(np.clip(X @ beta, -8.0, 8.0))[0])
    return wycena(lm, linia, strona, wr.get("r_nb"))
