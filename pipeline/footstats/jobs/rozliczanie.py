"""Automatyczne rozliczanie publikowanych typów + baza pod uczenie modelu.

Przepływ (wywoływane na końcu każdego cyklu):
  1. każdy publikowany typ (okazja i sugestia) trafia do logu `typy_log`
     w Supabase — z ZAMROŻONYM p_model i kursem z chwili pierwszej publikacji,
  2. po zakończonym meczu (kickoff + ~105 min) cykl szuka faktycznej wartości
     — wszystko liczone w REGULARNYM czasie gry (bez dogrywki, jak u buka):
       * rynki strzałowe — z 365Scores (chartEvents per strzał, minuta <= 90),
       * faule/wywalczone/przechwyty — z pełnych statystyk meczu 365Scores
         (od razu po meczu; przy dogrywce NIE używamy — obejmują 120 min),
         fallback: bank trendów statshub (parowanie po timestampie),
       * odbiory — tylko bank trendów (365 ich nie podaje),
       * zawodnik nie zagrał (brak w statystykach meczu / 0 minut) -> "zwrot",
       * brak danych źródłowych po 48 h -> "zwrot" (nic nie wisi "w grze"),
       * SUPERZMIANA (Superbet): gdy zawodnik zszedł, a jego zmiennik dołożył
         brakującą statystykę, leg "powyżej" rozliczamy z sumy (patrz
         SUPERZMIANA_RYNKI); rewizja wsteczna naprawia też stare przegrane,

  3. podsumowanie `typy_wyniki` (trafienia, ROI flat, per rynek) idzie na
     stronę Skuteczności. Odchylenie trafień od średniego p_model per rynek
     (bias) to surowiec do dokręcenia kalibracji — STOSUJEMY je w modelu
     dopiero od n>=25 rozliczonych typów na rynku (na razie tylko raport).
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# STREFA PRODUKTU, NIE STREFA SERWERA (2026-08-03).
#
# Dni w Skuteczności były grupowane przez `time.localtime()`, czyli strefą
# maszyny — a cykl chodzi na GitHub Actions, gdzie jest UTC. Cała reszta
# produktu myśli po polsku (`kluczDnia`, `fmtDzien`, nawet zapytania do
# 365Scores lecą z `timezoneName=Europe/Warsaw`), więc mecz o 00:30 czasu
# polskiego trafiał do rozliczeń DZIEŃ WCZEŚNIEJ.
#
# To nie jest drobiazg: zmierzone na księdze — 107 z 987 rozliczonych typów,
# czyli 11%, siedziało pod złą datą. Dotyczy dokładnie tego, co gramy najwięcej
# nocą: Ameryki Południowej i MLS. Zgłoszenie usera: „wczoraj było 10 typów
# w drabinkach, a nie widzę dziś 10 w rozliczeniach" — cztery karty wylądowały
# w poprzednim dniu.
# Brak bazy IANA nie może położyć cyklu: wtedy zostajemy przy strefie maszyny
# (czyli dawnym zachowaniu) i mówimy o tym głośno, zamiast cicho przesuwać doby.
try:
    STREFA = ZoneInfo("Europe/Warsaw")
except Exception as _e:                                    # pragma: no cover
    STREFA = None
    print(f"UWAGA: brak bazy stref czasowych ({_e}) — doby liczone strefą "
          f"maszyny, mecze nocne mogą trafić do poprzedniego dnia")


def dzien_pl(ts: float | int | None) -> str:
    """Data „YYYY-MM-DD" w czasie POLSKIM — jedna definicja doby w całym logu."""
    if STREFA is None:                                     # pragma: no cover
        return time.strftime("%Y-%m-%d", time.localtime(int(ts or 0)))
    return datetime.fromtimestamp(int(ts or 0), timezone.utc).astimezone(
        STREFA
    ).strftime("%Y-%m-%d")

from .. import diagnostyka, rozgrywki, supa
from ..model import betting
from ..model import kupony as kupony_model
from ..sources import rotowire, scores365, statshub

# =========================================================================
# STAN WARSTW UCZENIA — czy model faktycznie się uczy, czy tylko nie krzyczy
# =========================================================================
#
# POWÓD (audyt 2026-08-05). Każde wywołanie warstwy uczenia w cyklu siedziało
# w `try/except`, który łykał wyjątek, drukował jedną linijkę i leciał dalej
# z pustym słownikiem. Dwanaście takich miejsc, dziewięć warstw. Skutek awarii:
# cykl kończy się ZIELONO, strona działa, typy się publikują — a model przestaje
# się uczyć. Jedyny ślad to linia w logu GitHub Actions, do którego nikt nie
# zagląda.
#
# To nie jest hipoteza. 2026-08-01 cała warstwa uczenia leżała PÓŁTOREJ DOBY,
# bo `print` z polskim znakiem rzucał UnicodeEncodeError wewnątrz `try`
# (patrz komentarz przy korekcie strumienia w build_wc_fast). Wykryliśmy to
# przypadkiem, po tym jak strona pokazywała 26 typów zamiast 99.
#
# ROZWIĄZANIE to NIE usunięcie `try/except` — cykl ma prawo dokończyć pracę,
# gdy padnie warstwa poboczna. Rozwiązaniem jest PODNIESIENIE AWARII DO DANYCH,
# dokładnie tak jak przy cichych błędach źródeł (`diagnostyka.cichy`):
#   * stan każdej warstwy ląduje w `meta.uczenie_stan` i w tabeli w logu cyklu,
#   * warstwa KRYTYCZNA, która padnie, kładzie cykl błędem — bo praca bez niej
#     jest gorsza niż brak przeliczenia (patrz WARSTWY_KRYTYCZNE).

# Warstwy, bez których cykl NIE MA PRAWA opublikować typów.
#
# Obie decydują o liczbie, którą user czyta przy typie. `korekta_strumienia`
# działa PRZED bramą zgody z rynkiem — bez niej model wchodzi na bramę
# nieskorygowany i brama odrzuca prawie wszystko (to był dokładnie incydent
# z 01.08). `szansa_pokazywana` jest ostatnią warstwą na wyjściu: bez niej
# strona pokazuje szansę, o której wiemy, że jest zawyżona.
WARSTWY_KRYTYCZNE = frozenset({"korekta_strumienia", "szansa_pokazywana"})

# Pełny rejestr warstw — używany przez raport i przez test. Dopisanie nowej
# warstwy uczenia BEZ dopisania jej tutaj wywala `test_stan_uczenia.py`; to
# celowe, bo warstwa spoza rejestru może paść niezauważona.
WARSTWY_UCZENIA = (
    "korekta_strumienia",
    "korekta_strony",
    "szansa_pokazywana",
    "kwarantanna_rynkow",
    "kwarantanna_kategorii",
    "kwarantanna_stron",
    "przewaga_rynkow",
    "waga_rynku",
    "wagi_zaufania",
    "kalibracja_kuponow",
    "sciaganie_karty",
    # korekta modelu drużyn per rynek|strona (2026-10-18, uczony.korekty_rynku_strony)
    "korekta_rynku_strony",
)

# CO LICZY `n` W KAŻDEJ WARSTWIE. Bez tego panel podpisywał każdą liczbę
# słowem „rozliczeń" — a `kwarantanna_rynkow` raportuje RYNKI, `wagi_zaufania`
# KUBEŁKI, i tylko `korekta_strumienia` faktycznie rozliczenia. Jedna liczba
# z niewłaściwą nazwą jest gorsza niż liczba bez nazwy.
JEDNOSTKI_WARSTW = {
    "korekta_strumienia": ("rozliczenie", "rozliczenia", "rozliczeń"),
    "korekta_strony": ("strona rynku", "strony rynku", "stron rynku"),
    "szansa_pokazywana": ("strumień", "strumienie", "strumieni"),
    "kwarantanna_rynkow": ("rynek", "rynki", "rynków"),
    "kwarantanna_kategorii": ("powód", "powody", "powodów"),
    "kwarantanna_stron": ("strona linii", "strony linii", "stron linii"),
    "przewaga_rynkow": ("segment", "segmenty", "segmentów"),
    "waga_rynku": ("segment", "segmenty", "segmentów"),
    "wagi_zaufania": ("kubełek pewności", "kubełki pewności", "kubełków pewności"),
    "kalibracja_kuponow": ("horyzont", "horyzonty", "horyzontów"),
    "sciaganie_karty": ("waga karty", "wagi karty", "wag karty"),
    "korekta_rynku_strony": ("strona rynku", "strony rynku", "stron rynku"),
}

_STAN_UCZENIA: dict[str, dict] = {}


def reset_stanu_uczenia() -> None:
    """Czyści rejestr — wołane na starcie cyklu, żeby stan był z TEGO przebiegu."""
    _STAN_UCZENIA.clear()


class _Warstwa:
    """Uchwyt warstwy: pozwala dopisać, ILE danych realnie miała."""

    def __init__(self, stan: dict) -> None:
        self._stan = stan

    def opisz(self, n: int | None = None, opis: str | None = None) -> None:
        """`n` = rozmiar próby, na której warstwa policzyła wynik.

        Bez tego nie da się odróżnić „warstwa działa" od „warstwa działa, ale
        na czterdziestu rekordach i zaraz spadnie poniżej progu" — a to była
        druga rzecz, którą audyt wskazał jako niewidoczną.
        """
        if n is not None:
            self._stan["n"] = int(n)
        if opis is not None:
            self._stan["opis"] = str(opis)


@contextlib.contextmanager
def warstwa_uczenia(nazwa: str):
    """Odpal warstwę uczenia, zapamiętując, czy się udała.

    Wyjątek jest ŁYKANY (cykl leci dalej), ale zostaje zapisany w rejestrze
    i wydrukowany w sposób, którego nie da się przeoczyć. Zmienną wynikową
    trzeba zainicjować PRZED blokiem — inaczej po awarii poleci NameError:

        korekta = {}
        with rozliczanie.warstwa_uczenia("korekta_strumienia") as w:
            korekta = rozliczanie.korekta_strumienia()
            w.opisz(n=len(korekta))
    """
    stan = {"ok": True, "blad": None, "n": None, "opis": None,
            "krytyczna": nazwa in WARSTWY_KRYTYCZNE,
            # co liczy `n` — front podpisuje nim liczbę, patrz JEDNOSTKI_WARSTW
            "jednostka": list(JEDNOSTKI_WARSTW.get(nazwa) or ())}
    _STAN_UCZENIA[nazwa] = stan
    try:
        yield _Warstwa(stan)
    except Exception as e:                                   # noqa: BLE001
        stan["ok"] = False
        stan["blad"] = f"{type(e).__name__}: {e}"
        print(f"[uczenie] WARSTWA PADŁA: {nazwa} — {stan['blad']}", flush=True)


def stan_uczenia() -> dict[str, dict]:
    """Kopia rejestru — do `meta.uczenie_stan` i do raportu."""
    return {k: dict(v) for k, v in _STAN_UCZENIA.items()}


def krytyczne_padniete() -> list[str]:
    """Nazwy warstw krytycznych, które padły w tym cyklu."""
    return sorted(
        n for n, s in _STAN_UCZENIA.items()
        if s.get("krytyczna") and not s.get("ok")
    )


def raport_stanu_uczenia() -> str:
    """Tabela stanu warstw — drukowana w KAŻDYM cyklu, nie tylko przy awarii.

    Drukujemy zawsze, bo cisza jest nieodróżnialna od sukcesu: log bez linii
    o warstwie może znaczyć „warstwa poszła gładko" albo „nikt jej nie wołał".
    """
    if not _STAN_UCZENIA:
        return "Warstwy uczenia: BRAK POMIARU (rejestr pusty)"
    zywe = sum(1 for s in _STAN_UCZENIA.values() if s.get("ok"))
    linie = [f"Warstwy uczenia: {zywe}/{len(WARSTWY_UCZENIA)} działa"]
    for nazwa in WARSTWY_UCZENIA:
        s = _STAN_UCZENIA.get(nazwa)
        if s is None:
            linie.append(f"   {nazwa:<24} NIE WOŁANA w tym cyklu")
            continue
        znacznik = "ok " if s["ok"] else "PADŁA"
        kryt = " [krytyczna]" if s.get("krytyczna") else ""
        szczegol = s.get("blad") or s.get("opis") or ""
        n = ""
        if s.get("n") is not None:
            jed = tuple(s.get("jednostka") or ())
            n = odmien(s["n"], *jed) if len(jed) == 3 else f"n={s['n']}"
        linie.append(f"   {nazwa:<24} {znacznik} {n:<26}{szczegol}{kryt}")
    return "\n".join(linie)

# rynek -> pole w agregacie 365Scores (classify_event)
MARKETY_365 = {
    "shots": "shots", "sot": "sot",
    "headed_shots": "headed", "headed_sot": "headed_sot",
    "shots_outside_box": "outside", "sot_outside_box": "sot_outside",
    "shots_blocked": "blocked", "shots_off_target": "off_target",
}
# rynki, które umie domknąć shotmapa statshub (`player_shots_from_shotmap`):
# strzały i celne od zawsze, zza pola / głową od 2026-09-16 (patrz tam)
RYNKI_SHOTMAPY = frozenset({"shots", "sot", *statshub.SHOTMAP_DERIVED})
# rynki z pełnych statystyk meczowych 365Scores (lineups.members[].stats) —
# dostępne od razu po meczu, bez czekania na odświeżenie banku trendów
MARKETY_365_STATY = {"fouls_committed", "fouls_won", "interceptions", "offsides"}
# rynki rozliczane z banku trendów statshub (odbiory nie występują w 365)
MARKETY_LIB = {"fouls_committed", "tackles", "fouls_won", "interceptions",
               "offsides"}
# rynki DRUŻYNOWE -> pole w statystykach drużynowych 365 (game_team_stats).
# Rozliczane osobną, prostszą ścieżką: bez modelu minut, bez superzmiany;
# mecz z dogrywką NIE rozlicza się z tych statystyk (obejmują 120 min,
# a rynek dotyczy 90) — po terminie zamyka się jako zwrot
MARKETY_DRUZYNOWE = {
    "team_shots": "shots", "team_sot": "sot",
    "team_fouls": "fouls", "team_cards": "kartki",
    "team_corners": "corners",
    # gole nie występują w game_team_stats — rozliczane z wyniku meczu
    # (scores365.game_scores), pole tu tylko znacznikiem przynależności
    "team_goals": "gole",
}

# ⚑ RYNKI, KTÓRE UMIEMY ODCZYTAĆ Z REGULAMINOWEGO CZASU MIMO DOGRYWKI
# (2026-08-18). Zakład liczy 90 minut, więc dogrywka NIE POWINNA go zawieszać
# — a do dziś zawieszała każdy rynek drużynowy, bo `game/stats/` podaje sumy
# za 120 minut. Te dwa da się odzyskać dokładnie:
#   * `team_goals`  — `game.stages` ma osobny wpis „End of 90 Minutes" (id 9)
#     z wynikiem skumulowanym do 90. minuty,
#   * `team_cards`  — `game.events` mają `stageId` przy każdym zdarzeniu,
#     więc żółte i czerwone z etapów 7 i 9 to komplet kartek regulaminowych.
# Reszta (rożne, strzały, celne, faule) ZOSTAJE nierozliczalna: sprawdzone
# 18.08 — endpoint statystyk nie ma ANI JEDNEGO pola dzielącego na okresy.
#
# Kontrola poprawności przed wdrożeniem: na siedmiu meczach BEZ dogrywki obie
# nowe drogi dały wynik identyczny ze starą (7/7 gole, 7/7 kartki).
MARKETY_DRUZYNOWE_90 = {"team_goals", "team_cards"}

# --- DWA NOWE RODZAJE ZAKŁADU (2026-07-30): NAJPIERW ROZLICZANIE ---
#
# Kolejność jest celowa. Cała ta sesja to były błędy rozliczeń — typy, których
# nie umieliśmy zamknąć, znikały userowi ze strony i nie trafiały do
# Skuteczności. Wystawienie rynku, którego nie potrafimy rozliczyć, dołożyłoby
# czwarty rodzaj tego samego problemu. Zasada: NIE PUBLIKUJEMY RYNKU, KTÓREGO
# NIE POTRAFIMY ZAMKNĄĆ.
#
# SUMA MECZOWA: obie drużyny razem, linia i strony jak przy pojedynczej
# drużynie (powyżej/poniżej).
MARKETY_SUMY = {
    "match_shots": "shots", "match_sot": "sot",
    "match_fouls": "fouls", "match_cards": "kartki",
    "match_corners": "corners",
}
# „KTO WIĘCEJ": trzy wyniki zamiast dwóch stron linii. `podmiot` trzyma ZAWSZE
# gospodarza (żeby dało się odtworzyć, która drużyna jest która), a `strona`
# mówi, na co postawiliśmy.
MARKETY_WIECEJ = {
    "wiecej_shots": "shots", "wiecej_sot": "sot",
    "wiecej_fouls": "fouls", "wiecej_cards": "kartki",
    "wiecej_corners": "corners",
}
# REMISU NIE GRAMY — decyzja usera 2026-07-30. Publikujemy wyłącznie „ta
# drużyna więcej", nigdy remisu.
#
# ALE MUSIMY GO LICZYĆ, i to nie jest sprzeczność. Remis zabiera część
# prawdopodobieństwa naszej stronie: przy kartkach aż 18,8% meczów kończy się
# tym samym wynikiem obu drużyn, przy strzałach 5,3%. Gdyby pominąć remis
# w rachunku, szansa gospodarza wyszłaby zawyżona nawet o 19 punktów, a kurs
# fair z 2,28 zrobiłby się 1,85 — i cała „przewaga" byłaby zmyślona.
#
# I DRUGA KONSEKWENCJA: remis to dla naszego typu PRZEGRANA, nie zwrot.
# Obstawiamy „gospodarz więcej", mecz kończy się 11:11 — zakład przepada.
# Dlatego rozliczanie niżej porównuje `strona` ze zwycięzcą, a nie sprawdza
# samej różnicy.
#
# GDZIE TEN RYNEK MA SENS: strzały (remis 5%) i faule (5%) są czyste,
# kartki (19%) to inna gra — tam remis zabiera co piąty zakład.
STRONY_WIECEJ = ("gospodarz", "gosc")
STRONA_REMIS = "remis"          # tylko jako wynik rozliczenia, nie do gry
# strzały NIECELNE i ZABLOKOWANE liczymy CAŁKOWICIE OSOBNO — nie wchodzą do
# zbiorczej skuteczności modelu (podsumowanie trafień/ROI ani tabela per rynek).
# Rynek "shots" (strzały ogółem) zostaje bez zmian = wszystkie strzały, zgodnie
# z regulaminem bukmachera; osobność dotyczy tylko raportu skuteczności.
RYNKI_OSOBNE = {"shots_off_target", "shots_blocked"}

# --- Superzmiana (Superbet): gdy wytypowany zawodnik zostanie zmieniony,
# statystyki jego zmiennika doliczają się do zakładu. Objęte rynki wg
# regulaminu (potwierdzone przez usera). Stosujemy WYŁĄCZNIE na korzyść
# gracza: upgrade przegrany -> wygrany na stronie "powyżej". Dla "poniżej"
# dolewka zmiennika mogłaby typ pogrążyć — takich legów nie ruszamy.
SUPERZMIANA_RYNKI = {
    "shots", "sot", "shots_outside_box", "sot_outside_box",
    "tackles", "fouls_committed", "fouls_won",
}


# próbuj rozliczać już ~105 min po kickoffie (źródła i tak wymagają statusu
# "zakończony") — status kuponu odświeża się tuż po końcowym gwizdku
# Kiedy NAJWCZEŚNIEJ wolno próbować rozliczyć mecz. Było 105 minut — a mecz
# trwa 90 minut gry, 15 minut przerwy i doliczony czas obu połów, czyli kończy
# się zwykle po 115–125 minutach od pierwszego gwizdka (Górnik–Fenerbahçe
# 29.07: doliczone 10 + 4, koniec po ~119 minutach). Przy 105 minutach cykl
# pytał źródła w trakcie gry. Pierwszą linią obrony jest status meczu
# u źródła (`statshub.fetch_event_result`), to jest druga: nie zawracamy
# głowy API, dopóki mecz na pewno się nie skończył.
MECZ_KONIEC_PO_S = 130 * 60
OKNO_PAROWANIA_S = 36 * 3600
# po tym czasie bez danych źródłowych typ zamyka się jako "zwrot" (brak
# rozstrzygnięcia) — kupony nie mogą wisieć "w grze" w nieskończoność
#
# TERMIN WYDŁUŻONY 48 h -> 7 DNI (2026-08-02). Zamknięcie na "zwrot" jest
# NIEODWRACALNE i kasuje typ z pomiaru: ani trafiony, ani nietrafiony, po
# prostu znika. Zmierzone na księdze: 115 typów już tak zniknęło, 54 z nich
# BYŁY na stronie. Sprawdzone u źródła, że to nie brak danych, tylko nasze
# dopasowanie nazw meczu (Bodø/Glimt, Aalesunds FK, AGF) — 365Scores miał
# komplet statystyk dla wszystkich pięciu wtedy wiszących meczów.
#
# Dwie doby nie były wyliczone z niczego — to zapas dla KUPONU, żeby nie
# wisiał "w grze". Ale kupon i tak zamyka się od pierwszego przegranego lega
# (`_rozlicz_kupony`), więc termin blokuje wyłącznie zestawy, w których
# brakujący leg jest ostatnią niewiadomą: w chwili zmiany dwa kupony, oba
# POMINIĘTE (mierzone, nie grane). Za tę cenę księga dostaje pięć dni więcej
# na doczekanie się danych — a to ona uczy model.
TERMIN_BRAK_DANYCH_S = 7 * 24 * 3600
# Okno DOLEWKI świeżych trendów (`_dolej_swieze_trendy`) zostaje na dwóch
# dobach i celowo NIE idzie za terminem wyżej: to budżet zapytań, nie polityka
# rozliczania. Pytamy o maks. 60 meczów posortowanych po id, więc szersze okno
# wpychałoby tam stare, nierozwiązywalne mecze kosztem świeżych.
OKNO_DOLEWKI_TRENDOW_S = 48 * 3600
# Ile czekamy, zanim uznamy, że 365Scores POWINNO już mieć mecz w wynikach.
# Poniżej tego progu brak meczu u źródła jest normalny (statystyki dochodzą
# przez kilkadziesiąt minut po gwizdku) i nie uruchamiamy drogiego szukania
# po drużynie — patrz `_gid_365_z_druzyny`.
OKNO_SWIEZOSCI_365_S = 3 * 3600


# --- STRUMIENIE TYPÓW W LOGU ---
# Log trzyma typy o RÓŻNYM rodowodzie, z różnym znaczeniem pola p_model:
#   * typy modelu (brak `zrodlo`) — p z silnika NB; uczą kalibrację, bias
#     i kwarantannę rynków,
#   * DRABINKI (`zrodlo="drabinka"`) — p z pokrycia linii skorygowanego
#     kontekstem meczu, liczone CAŁKIEM poza silnikiem (jobs/radar.py).
# To dwa różne estymatory tej samej rzeczy, więc muszą się rozliczać osobno:
# wpuszczenie drabinek do kalibracji modelu zatruwałoby ją cudzymi błędami,
# a modelu do skuteczności drabinek — odwrotnie. Rozdziela je ten predykat.
ZRODLO_DRABINKA = "drabinka"


def _zwrot_typu(r: dict) -> float:
    """Ile realnie wraca z 1 j. postawionej na ten typ — PO PODATKU.

    Jedno miejsce dla wszystkich rachunków bilansu (dzień, strumień,
    podsumowanie), żeby nie dało się policzyć raz tak, a raz inaczej.

    TRYB PODATKOWY z rekordu; brak pola = „standard". Rekordy sprzed
    2026-07-31 nie mają go wcale, a wszystkie szły z Superbetu i STS, więc
    domyślny standard odtwarza ich prawdziwy wynik — historia liczy się od
    teraz NETTO (decyzja usera 2026-07-31). To nie jest poprawianie
    przeszłości: zamrożone są `p_model` i kurs, a nie sposób liczenia zysku.
    """
    if r.get("wynik") != "wygrany":
        return 0.0
    return betting.kurs_netto(float(r.get("kurs") or 0.0), r.get("tryb_podatku"))


def _z_modelu(r: dict) -> bool:
    """Typ policzony przez silnik — tylko takie uczą kalibrację i kwarantannę."""
    return not r.get("zrodlo")


def _stary_rachunek(r: dict) -> bool:
    """Czy `p_model` tego typu pochodzi ze STAREJ maszynerii.

    ⚑ PO CO TO ISTNIEJE (2026-08-18). Warstwy uczenia mierzą JEDNO: o ile
    rachunek zawyża, i o tyle ściągają. Od przełączenia części strumieni na
    model uczony (`uczony.ZRODLO_SZANSY`) księga trzyma DWA różne rachunki —
    stary, który zawyża o ~14 pp, i model, którego luka jest bliska zeru.
    Policzone razem dałyby średnią z dwóch światów: dla drabinek (które
    ZOSTAJĄ na warstwach) korekta byłaby za słaba, bo rozwodniona typami,
    które korekty nie potrzebują.

    To ta sama klasa błędu co pomiar bez filtra epoki, który w tym repo DWA
    RAZY dał zły wniosek ([[wersjonowanie-i-martwe-epoki]]).

    Rekordy sprzed 18.08 nie mają stempla `zrodlo_p` i są z definicji stare.

    ⚑ REKORD BEZ STEMPLA, A Z LICZBĄ MODELU (2026-10-05). Typ pomiarowy
    zawodnika (odrzucony przy progu) szedł do księgi bez `zrodlo_p`, a gdy
    później przechodził bramy, rekord tylko „awansował" — stempla nie
    dostawał nigdy. Zmierzone na księdze 05.10: 4560 rekordów zawodników
    i 689 drużyn (18–24.08, biała lista `rec_pewniaka`) po przełączeniu bez
    stempla, a z `p_model` RÓWNYM `p_uczony.p` co do czwartego miejsca —
    czyli liczonych modelem. Warstwy starego rachunku uczyły się na nich jak
    na starym rachunku. Rozpoznajemy je po tej równości: przed 18.08 nie
    zachodzi ani razu (0 z 7033), a „stary_bez_pokrycia" nigdy nie ma
    `p_uczony`. Źródło stempluje od 05.10 (`odrzucone_pomiar`).
    """
    zrodlo = str(r.get("zrodlo_p") or "")
    if zrodlo:
        return zrodlo != "uczony"
    pu, pm = r.get("p_uczony"), r.get("p_model")
    if isinstance(pu, dict) and pu.get("p") is not None and pm is not None:
        try:
            if abs(float(pu["p"]) - float(pm)) < 5e-4:
                return False
        except (TypeError, ValueError):
            pass
    return True


# ⚑⚑ STARY MODEL ODCIĘTY OD BRAM NOWEGO (2026-10-05, właściciel: „trzeba
# wszystko ze starego modelu odciąć, z głową"). Bramy i warstwy, które
# decydują o typach MODELU UCZONEGO — ukrywanie rynków, kwarantanny rynków /
# stron / powodów, wagi zaufania kuponów — liczyły się na całej księdze,
# razem ze starym rachunkiem (sprzed 18.08 i zapasem „stary_bez_pokrycia").
# Zmierzone 05.10: gole drużyny powyżej ukryte przez historię starego
# rachunku (cała księga se −5,4, sam model 30 dni −0,7), team_corners /
# team_shots „poniżej" w kwarantannie tylko przez 20–30% starych typów w oknie.
# Warstwy STAREGO rachunku (`korekta_*`, `szansa_pokazywana`) mają filtr
# odwrotny — każdy rachunek uczy się na sobie.
PRZEWAGA_OKNO_S = 30 * 86400   # ukrywanie rynków: ostatnie 30 dni modelu


def _nowy_model(r: dict) -> bool:
    """Typ policzony modelem uczonym (patrz `_stary_rachunek`)."""
    return not _stary_rachunek(r)


def _strumien(r: dict) -> str:
    """Strumień skuteczności typu: pewniaki / druzyny / drabinki.

    Lista przedrostków drużynowych siedzi w `betting` — patrz komentarz przy
    `betting.PRZEDROSTKI_DRUZYNOWE`; do 2026-08-01 to miejsce znało tylko
    `team_`, a kupony znały wszystkie trzy.
    """
    ekran = r.get("ekran")
    if ekran:
        # stempel z chwili publikacji ma pierwszeństwo przed zgadywaniem
        # (patrz betting.ekran_typu). „poza_lista" to nadal typ ZAWODNICZY —
        # strumień uczenia dzieli produkty, nie ekrany, więc oba warianty
        # zawodnicze zostają jednym strumieniem i korekta liczy się z tej
        # samej próby co dotąd.
        return {"drabinki": "drabinki", "druzyny": "druzyny"}.get(
            ekran, "pewniaki"
        )
    if r.get("zrodlo") == ZRODLO_DRABINKA:
        return "drabinki"
    if str(r.get("rynek_kod") or "").startswith(betting.PRZEDROSTKI_DRUZYNOWE):
        return "druzyny"
    return "pewniaki"


def _klucz(b: dict) -> str:
    # klucz po ZNORMALIZOWANYM NAZWISKU, nie player_id: syntetyczne id
    # (bank/365) może się różnić między źródłami, a w erze randomizowanego
    # hash() zmieniało się co cykl i dublowało typy w logu (do 25 kopii)
    podmiot = rotowire._norm(str(b["podmiot"]))
    k = f"{b['mecz_id']}:{podmiot}:{b['rynek_kod']}:{b['linia']}:{b['strona']}"
    # drabinka trafia w tę samą linię co typ modelu zaskakująco często —
    # bez sufiksu jeden rekord obsługiwałby oba strumienie i pierwszy z brzegu
    # decydowałby, do którego licznika trafi wynik. Stare klucze (bez `zrodlo`)
    # zostają nietknięte, więc log nie wymaga migracji.
    return f"{k}:{b['zrodlo']}" if b.get("zrodlo") else k


_RANGA_WYNIKU = {"wygrany": 2, "przegrany": 2, "zwrot": 1, None: 0}


def _migruj_log(log: dict) -> dict:
    """Przeklucz stary log (klucze z player_id) na klucze po nazwisku,
    scalając duplikaty: kurs/p_model z PIERWSZEJ publikacji (zamrożone),
    wynik z któregokolwiek rozliczonego duplikatu."""
    nowy: dict = {}
    for r in log.values():
        k = _klucz(r)
        a = nowy.get(k)
        if a is None:
            nowy[k] = r
            continue
        if r.get("opublikowano_ts", 0) < a.get("opublikowano_ts", 0):
            a, r = r, a
            nowy[k] = a
        if _RANGA_WYNIKU.get(r.get("wynik"), 0) > _RANGA_WYNIKU.get(a.get("wynik"), 0):
            for f in ("wynik", "faktyczna", "rozliczono_ts", "powod"):
                if f in r:
                    a[f] = r[f]
    return nowy


def _kupon_leg_do_logu(l: dict) -> dict:
    """Rzutuje leg kuponu (kupony.py:_leg_dict) na rekord dla _dopisz_nowe.

    Leg kuponu jest CZĘSTO jedynym miejscem, w którym dany typ w ogóle
    trafia do typy_log — value_bets trzyma tylko best-per-side, a spora
    część legów z legi_pool nigdy nie zostaje osobno opublikowaną okazją.
    Musi więc przenosić WSZYSTKIE pola, które _dopisz_nowe zapisuje/aktualizuje
    (patrz tam), inaczej te legi są ślepą plamą dla diagnostyki per kategoria.

    `poza_publikacja="leg_kuponu"` (2026-08-07, decyzja usera „w Skuteczności
    tylko typy ukazane na liście"): typ widoczny wyłącznie jako leg kuponu NIE
    stał na liście typów, więc nie liczy się do bilansu zakładki — rozlicza
    się i uczy w tle, a wynik kuponu i tak mierzy osobno `kupony_log`.
    Bez tej flagi leg co cykl przechodził przez `_dopisz_nowe` jak świeża
    publikacja: zakładał rekord „opublikowany" (stąd 82 ze 131 żywych rekordów
    księgi było legami, pomiar 01.08) i — po wejściu odrodzenia — zdejmował
    znacznik tła z rekordów oznaczonych przy sprzątaniu 06.08 (zmierzone:
    134 → 124 w jedną noc). Rekordu typu NAPRAWDĘ opublikowanego flaga nie
    tyka: `_dopisz_nowe` nigdy nie degraduje (patrz tam), a `value_bets`
    idzie do księgi PRZED kuponami."""
    return {
        "poza_publikacja": "leg_kuponu",
        "mecz_id": l["mecz_id"], "mecz": l["mecz"],
        "kickoff_ts": l["kickoff_ts"],
        "podmiot_id": l.get("podmiot_id", 0),
        "podmiot": l["podmiot"], "rynek_kod": l.get("rynek_kod", ""),
        "rynek": l["rynek"], "linia": l["linia"], "strona": l["strona"],
        "kurs": l["kurs"], "bukmacher": l.get("bukmacher"),
        "kurs_ref": l.get("kurs_ref"),
        "p_model": l["p_model"], "pewnosc": l.get("pewnosc"),
        "sugestia": False,
        "matchup": l.get("matchup"), "rotacja": l.get("rotacja"),
        "matchup_styl": l.get("matchup_styl"),
        "wyzsza_linia": l.get("wyzsza_linia"),
        "miekka_linia": l.get("miekka_linia"),
        "xi_sygnal": l.get("xi_sygnal"),
        "gral_w_ostatnim": l.get("gral_w_ostatnim"),
        "udzial_startow": l.get("udzial_startow"),
        "kal_tau": l.get("kal_tau"),
        # STEMPEL KOLEJNOŚCI (2026-08-17) — leg kuponu bywa pierwszym
        # rekordem typu w księdze, a rekord, który rodzi się bez stempla,
        # zostaje bez niego także po awansie na listę (`_dopisz_nowe` nowych
        # pól nie dopisuje). Zmierzone: 0% legów miało `kolejnosc`.
        **({"kolejnosc": l["kolejnosc"]}
           if isinstance(l.get("kolejnosc"), dict) and l["kolejnosc"] else {}),
        # na czym stała prognoza — patrz stempel w `_dopisz_nowe`
        "ess": l.get("ess"), "udzial_priora": l.get("udzial_priora"),
        # ...i cały rachunek (betting.stempel_rachunku). Leg kuponu to
        # TRZECIA biała lista pól na drodze typu do księgi — obok
        # `rec_pewniaka` i `_dopisz_nowe`. Rekord urodzony z lega bywa
        # jedynym śladem po typie, który nie wszedł na listę, więc bez tego
        # stempla cały strumień kuponowy byłby dla pomiaru ślepy.
        **({"rachunek": l["rachunek"]}
           if isinstance(l.get("rachunek"), dict) and l["rachunek"] else {}),
        # ...oraz delta korekty strony (2026-08-17). Bez niej warstwa nie
        # widzi własnego efektu na rekordach urodzonych z lega — a to bywa
        # jedyny ślad po typie, który nie wszedł na listę. Skutek byłby
        # dokładnie taki, jak przy braku stempla w `rec_pewniaka`: korekta
        # naliczana drugi raz w każdym cyklu.
        **({"kal_strony": l["kal_strony"]} if l.get("kal_strony") else {}),
        # ...i druga liczba z modelu uczonego (2026-08-17) — leg kuponu bywa
        # jedynym rekordem typu w księdze, a to on ma domknąć porównanie
        # dwóch rachunków
        **({"p_uczony": l["p_uczony"]}
           if isinstance(l.get("p_uczony"), dict) and l["p_uczony"] else {}),
        # ⚑ KTÓRY RACHUNEK POSZEDŁ NA STRONĘ (2026-08-18). Bez tego pola nie
        # da się odróżnić typu policzonego modelem od typu, który spadł na
        # stary rachunek przez brak pokrycia — a wtedy pomiar przełączenia
        # miesza dwa rachunki i wychodzi średnia z niczego.
        **({"zrodlo_p": l["zrodlo_p"]} if l.get("zrodlo_p") else {}),
        **({"p_stary": l["p_stary"]}
           if isinstance(l.get("p_stary"), (int, float)) else {}),
    }


def _delta_stempla(b: dict) -> float:
    """Delta korekty strumienia UŻYTA dla tego typu — jako liczba.

    Korekta bywa skalarem albo rozkładem po przedziałach `p`. Do księgi ma
    trafić jedna liczba: ta, o którą faktycznie przesunięto ten typ. Bin
    rozwiązujemy na `p_over`, bo tam korekta jest nakładana i stamtąd lustrzy
    się na „poniżej" (patrz `_p_surowe`).

    ZASTRZEŻENIE, świadome: bin czytamy z `p` JUŻ skorygowanego, a nakładano
    go na surowym. Przedziały są szerokie (0,55 / 0,70 / 0,85), a korekta
    przesuwa `p` o kilka pp, więc pokrywają się prawie zawsze — ale typ tuż
    przy granicy binu może dostać stempel z sąsiedniego. Silnik może podać
    deltę wprost (pole `kal_strumien` na typie) i wtedy bierzemy ją bez
    zgadywania.
    """
    d = b.get("kal_strumien")
    if isinstance(d, (int, float)):
        return round(float(d), 4)
    p = float(b.get("p_model") or 0.0)
    p_over = p if b.get("strona") != "ponizej" else 1.0 - p
    return round(betting.delta_dla_p(_KOREKTA_CYKLU.get(_strumien(b)), p_over), 4)


POWOD_BRAK_DANYCH = "brak danych źródła"
POWOD_MECZ_ODWOLANY = "mecz przełożony lub odwołany"

# Statusy statshub, po których meczu w tym terminie NIE BYŁO i nie będzie.
# `suspended` i `interrupted` świadomie POZA listą — mecz przerwany bywa
# dokończony i wtedy statystyki dochodzą normalnie.
_STATUSY_BEZ_MECZU = ("postponed", "canceled", "cancelled", "abandoned")
# Bezpiecznik kosztu: tyle meczów pytamy o status w jednym przebiegu.
LIMIT_PYTAN_O_STATUS = 40

# ⚑ PRZEŁOŻONY TO JESZCZE NIE ODWOŁANY (2026-10-05). CE Sabadell – FC Andorra
# miał grać 03.10 o 18:30, statshub dał „postponed", a my po 2,5 h
# zamknęliśmy 29 typów jako zwrot. Mecz rozegrano 04.10 o 21:00 pod TYM SAMYM
# numerem — a u bukmacherów zakłady były ważne:
#   * Superbet (centrum pomocy): zwrot, gdy mecz „nie zostanie rozegrany przed
#     północą następnego dnia od pierwotnej daty rozpoczęcia" (czas polski;
#     regulamin mówi o 48 h — bierzemy wcześniejszy termin, bo tak rozlicza
#     obsługa),
#   * Betclic (regulamin): 48 h od pierwotnego terminu.
# Do terminu bukmachera typ czeka (i pytamy o status dalej); po terminie,
# jeśli meczu dalej nie ma, zamyka się zwrotem. Rozegrany w terminie rozlicza
# się normalnie, wynikiem.
TERMIN_BETCLIC_S = 48 * 3600


def termin_przelozonego(rec: dict) -> int:
    """Do kiedy przełożony mecz może się odbyć, żeby zakład był ważny (ts)."""
    ko = int(rec.get("kickoff_ts") or 0)
    bukm = rec.get("bukmacher_szczebla") or rec.get("bukmacher") or "Superbet"
    if bukm == "Betclic":
        return ko + TERMIN_BETCLIC_S
    if STREFA is None:                                     # pragma: no cover
        return ko + TERMIN_BETCLIC_S
    lok = datetime.fromtimestamp(ko, timezone.utc).astimezone(STREFA)
    # północ po „następnym dniu" = początek dnia +2 od daty pierwotnej
    nastepny = (lok.replace(hour=0, minute=0, second=0, microsecond=0)
                .date().toordinal() + 2)
    d = datetime.fromordinal(nastepny).replace(tzinfo=STREFA)
    return int(d.timestamp())


def _zamknij_odwolane_mecze(log: dict, now: int) -> None:
    """Typ na mecz, którego NIE BYŁO, zamyka się od razu — nie po tygodniu.

    ⚑ ZNALEZIONE 17.08. Celta Vigo – Osasuna: typy powstały 12.08 na mecz
    z 16.08, mecz został PRZEŁOŻONY, a w całym kodzie nie było ani jednego
    miejsca rozpoznającego przełożenie. Skutek: typ wisiał klientowi na
    stronie do gwizdka, którego nie było, przez siedem dni ciągnął się
    w „typach czekających na dane", a potem zamykał się jako „brak danych
    źródła" — czyli w statystyce nie do odróżnienia od meczu, którego
    statystyk nie umieliśmy pobrać.

    Pytamy RAZ na mecz i stemplujemy rekordy (`status_zrodla_spr`), żeby nie
    dokładać zapytania w każdym cyklu. Stempel stawiamy wyłącznie przy
    statusie OSTATECZNYM — dla `notstarted` (mecz się opóźnia) pytamy dalej.

    Nie rusza `mecze_przyszle`: mecz przełożony NA NOWY TERMIN i ponownie
    typowany zamknie się tu jako zwrot dla starego wpisu, a nowy typ ma
    własny `mecz_id` i własny kickoff.
    """
    czekaja: dict[int, list[dict]] = {}
    for rec in log.values():
        if rec.get("wynik") or not rec.get("kickoff_ts"):
            continue
        if now - int(rec["kickoff_ts"]) < MECZ_KONIEC_PO_S:
            continue
        if rec.get("status_zrodla_spr") or not rec.get("mecz_id"):
            continue
        czekaja.setdefault(int(rec["mecz_id"]), []).append(rec)
    if not czekaja:
        return
    pominiete = max(0, len(czekaja) - LIMIT_PYTAN_O_STATUS)
    zamkniete = 0
    mecze = 0
    czeka_dalej = 0
    for mid in list(czekaja)[:LIMIT_PYTAN_O_STATUS]:
        st = statshub.status_meczu(mid)
        if st is None:
            continue
        if st in _STATUSY_BEZ_MECZU:
            # bez stempla do terminu bukmachera — następny przebieg zapyta
            # znowu, a rozegrany w terminie mecz rozliczy się wynikiem
            po_terminie = [r for r in czekaja[mid] if now >= termin_przelozonego(r)]
            czeka_dalej += len(czekaja[mid]) - len(po_terminie)
            for rec in po_terminie:
                rec.update(wynik="zwrot", faktyczna=None, rozliczono_ts=now,
                           powod=POWOD_MECZ_ODWOLANY, status_zrodla_spr=True)
            zamkniete += len(po_terminie)
            mecze += 1 if po_terminie else 0
        elif st == "finished":
            for rec in czekaja[mid]:
                rec["status_zrodla_spr"] = True
    if czeka_dalej:
        print(f"Mecze przełożone: {czeka_dalej} typów czeka na nowy termin "
              f"(zwrot dopiero po terminie bukmachera)")
    if zamkniete or pominiete:
        print(
            f"Mecze, których nie było: {mecze} meczów, {zamkniete} typów "
            f"zamkniętych jako zwrot"
            + (f"; meczów niesprawdzonych w tym przebiegu: {pominiete}"
               if pominiete else "")
        )


def _nierozstrzygniete(log: dict, lista_dnia: dict[str, set] | None = None,
                       pokazane: dict | None = None) -> dict:
    """Typy zamknięte jako „zwrot" z braku danych — i ile z nich BYŁO na stronie.

    Rozliczony rekord jest zamrożony, więc takie zamknięcie jest nieodwracalne:
    typ nie liczy się ani do trafień, ani do straty, po prostu przestaje
    istnieć w pomiarze. Bez tej liczby w UI kolejna dziura w źródłach znowu
    będzie cicha — a poprzednia zjadła 115 typów, zanim ktokolwiek zauważył.

    Rozbicie po rynku pokazuje OD RAZU, gdzie jest dziura: 50 rożnych
    drużynowych i 5 sum meczowych to inna diagnoza niż 12 fauli wywalczonych.
    """
    # ⚑ TYLKO TO, CO BYŁO NA STRONIE, I OD DATY STARTU (2026-09-13). Licznik
    # stoi w Skuteczności, a liczył całą księgę razem z tłem (13.09: 928
    # typów) — dokładnie to, czego właściciel nie chce tam widzieć.
    braki = [
        r for r in (log or {}).values()
        if r.get("wynik") == "zwrot" and r.get("powod") == POWOD_BRAK_DANYCH
        and not r.get("odrzucony") and w_oknie_statystyk(r)
        and opublikowany(r, lista_dnia, pokazane)
    ]
    per_rynek: Counter = Counter(str(r.get("rynek_kod") or "?") for r in braki)
    return {
        "n": len(braki),
        # te, których user nie widział, bolą mniej — ale nadal są luką w nauce
        "byly_na_stronie": sum(
            1 for r in braki
            if not r.get("poza_publikacja") and not r.get("odrzucony")
        ),
        "per_rynek": dict(per_rynek.most_common(6)),
        "ostatni_ts": max((r.get("rozliczono_ts") or 0) for r in braki)
        if braki else None,
    }


# ⚑ WERYFIKACJE ZAMKNIĘĆ PO FAKCIE (2026-10-05, audyt 05.10 pkt 15). Dwa
# rodzaje zwrotu zapadały na podstawie jednego źródła i nikt ich potem nie
# sprawdzał: „mecz przełożony" (Sabadell – Andorra 03.10: zwrot, a mecz zagrano
# nazajutrz pod tym samym id) i „nie zagrał" (22–30.09: fałszywe zwroty, gdy
# 365 znało mecz, a nie znało nazwiska). Rozliczenia NIE zmieniamy (rekord
# zamrożony) — stemplujemy wynik weryfikacji, a `kontrola_produktu` zapala
# alarm. Zapytania z budżetem, każdy rekord sprawdzany do skutku raz.
WERYFIKACJA_OKNO_S = 7 * 86400
WERYFIKACJA_PRZELOZONYCH_NA_PRZEBIEG = 10
WERYFIKACJA_NIE_ZAGRAL_NA_PRZEBIEG = 8
WERYFIKACJA_NIE_ZAGRAL_BRAK_PO_S = 3 * 86400   # pusta historia tyle po meczu = koniec prób
# zwroty sprzed poprawki terminu (e04d93c, 05.10 12:47 PL) to znane przypadki
# (Sabadell – Andorra, decyzja właściciela: zostają) — stempel tak, alarm nie
PRZELOZONE_ALARM_OD_TS = 1_791_197_252
_WER_PRZELOZONY = "spr_przelozony"
_WER_NIE_ZAGRAL = "spr_nie_zagral"


def weryfikuj_przelozone(log: dict, now: int,
                         limit: int = WERYFIKACJA_PRZELOZONYCH_NA_PRZEBIEG) -> int:
    """Stempluje zwroty „mecz przełożony" z ostatnich 7 dni: czy mecz jednak
    odbył się w terminie bukmachera. Zwraca liczbę zapytań."""
    po_meczu: dict[int, list[dict]] = {}
    for r in log.values():
        if (r.get("powod") != POWOD_MECZ_ODWOLANY or r.get(_WER_PRZELOZONY)
                or not r.get("mecz_id")
                or now - int(r.get("rozliczono_ts") or 0) > WERYFIKACJA_OKNO_S):
            continue
        po_meczu.setdefault(int(r["mecz_id"]), []).append(r)
    zapytan = 0
    for mid, recs in list(po_meczu.items())[:limit]:
        st, start = statshub.status_i_start(mid)
        zapytan += 1
        if st == "finished" and start:
            for r in recs:
                r[_WER_PRZELOZONY] = ("rozegrany_w_terminie"
                                      if start < termin_przelozonego(r)
                                      else "rozegrany_po_terminie")
        elif st in _STATUSY_BEZ_MECZU and all(
                now > termin_przelozonego(r) + 3 * 86400 for r in recs):
            for r in recs:
                r[_WER_PRZELOZONY] = "potwierdzony"
    return zapytan


def weryfikuj_nie_zagral(log: dict, now: int,
                         limit: int = WERYFIKACJA_NIE_ZAGRAL_NA_PRZEBIEG) -> int:
    """Próbka zwrotów „nie zagrał" z ostatnich 7 dni sprawdzana w historii
    zawodnika statshub (trzyma tylko mecze z minutami). Najpierw typy ze
    strony. Zwraca liczbę zapytań."""
    kandydaci = [
        r for r in log.values()
        if r.get("powod") == "nie zagrał" and not r.get(_WER_NIE_ZAGRAL)
        and isinstance(r.get("podmiot_id"), int)
        and 0 < r["podmiot_id"] < 900_000_000 and r.get("mecz_id")
        and now - int(r.get("rozliczono_ts") or 0) <= WERYFIKACJA_OKNO_S
    ]
    kandydaci.sort(key=lambda r: (bool(r.get("poza_publikacja")),
                                  -(r.get("rozliczono_ts") or 0)))
    historie: dict[int, list] = {}
    for r in kandydaci:
        pid = r["podmiot_id"]
        if pid not in historie:
            if len(historie) >= limit:
                continue
            historie[pid] = statshub.fetch_player_performance(pid, limit=20) or []
        wiersze = historie[pid]
        wiersz = next((w for w in wiersze
                       if str((w.get("events") or {}).get("id")) == str(r["mecz_id"])),
                      None)
        if wiersz is not None:
            minuty = ((wiersz.get("player_statistics_event") or {})
                      .get("minutesPlayed") or 0)
            r[_WER_NIE_ZAGRAL] = "gral" if minuty > 0 else "potwierdzony"
        elif wiersze:
            r[_WER_NIE_ZAGRAL] = "potwierdzony"
        elif now - int(r.get("kickoff_ts") or 0) > WERYFIKACJA_NIE_ZAGRAL_BRAK_PO_S:
            r[_WER_NIE_ZAGRAL] = "brak_danych"
    return len(historie)


# ⚑⚑ KONTROLA PRODUKTU (2026-09-13, zgłoszenie właściciela: „mam dość").
#
# Każda usterka ostatnich tygodni była odkrywana przez właściciela, patrzącego
# na stronę: Drabinki liczone jako „próby" od 11.09, 21 typów ze strony bez
# rekordu w księdze od przeprowadzki 10.09, faule zawodników ginące na zwrotach.
# Wszystkie dawały się wykryć prostą regułą na danych, które mamy w każdym
# przebiegu. Ta funkcja je sprawdza i ląduje w `typy_wyniki.kontrola`
# (panel admina w Skuteczności; klientowi wycinane).
KONTROLA_ZALEGLOSC_H = 48          # mecz ze strony bez wyniku dłużej = alarm
KONTROLA_BEZ_DANYCH_MAX = 0.10     # udział zwrotów „brak danych" wśród pokazanych
KONTROLA_WAGI_MAX_H = 30           # nocny trening + zapas
# transfer z Supabase w 24 h, wszystkie joby razem (`supa.zapisz_dziennik_transferu`).
# Norma 11.10: cykl ~8 MB × 24 + rozliczanie ~1,8 MB × 20 ≈ 230 MB; licznik
# mierzy bajty PO rozpakowaniu, więc panel Supabase pokazuje ok. 11× mniej.
# Próg = trzykrotność normy: regresja (09.09 było 476 MB na JEDEN cykl) świeci
# na czerwono w panelu, zanim limit 5 GB/mies. padnie.
KONTROLA_TRANSFER_DOBA_MB = 700.0


def kontrola_produktu(log: dict, pokazane: dict | None, now: int,
                      wagi_ts: float | None,
                      log_kuponow: dict | None = None,
                      transfer: dict | None = None) -> dict:
    """Dziesięć sprawdzeń: {"policzono_ts", "sprawdzenia": [{kod, ok, liczba, opis}]}.

    Cykl żyje sprawdza FRONT (po `meta.wygenerowano_ts`), bo job rozliczania
    nie wie, kiedy cykl ostatnio doszedł — tu zostaje pięć pozostałych.
    """
    out: list[dict] = []

    def dodaj(kod: str, ok: bool, liczba, opis: str) -> None:
        out.append({"kod": kod, "ok": bool(ok), "liczba": liczba, "opis": opis})

    klucze = (pokazane or {}).get("klucze") or {}
    dodaj("zapis_pokazanych", bool(pokazane and pokazane.get("od_ts")),
          len(klucze),
          f"zapisanych typów ze strony: {len(klucze)}" if pokazane
          else "brak zapisu „co było na stronie” — Skuteczność liczy po staremu")

    tydzien = now - 7 * 86400
    bez_rekordu = sorted(k for k, ko in klucze.items()
                         if ko >= tydzien and ko <= now and k not in log)
    dodaj("strona_bez_rekordu", not bez_rekordu, len(bez_rekordu),
          "każdy typ ze strony ma zapis do rozliczenia" if not bez_rekordu
          else f"{len(bez_rekordu)} typów ze strony NIE ROZLICZY SIĘ nigdy, "
               f"np. {', '.join(bez_rekordu[:3])}")

    zalegle = [
        k for k, ko in klucze.items()
        if k in log and log[k].get("wynik") is None
        and now - ko > KONTROLA_ZALEGLOSC_H * 3600
    ]
    # PO RYNKU, bo zaległość jednego rynku to inna diagnoza niż padnięte
    # źródło: Hellebrand (zza pola, Ekstraklasa 15.09) wisiał, bo rynek nie
    # miał ścieżki poza 365 — sama liczba tego nie mówiła
    zalegle_rynki = Counter(str(log[k].get("rynek_kod") or "?") for k in zalegle)
    dodaj("zaleglosc_rozliczen", not zalegle, len(zalegle),
          "brak zaległych rozliczeń" if not zalegle
          else f"{len(zalegle)} typów ze strony czeka na wynik ponad "
               f"{KONTROLA_ZALEGLOSC_H} h od meczu: "
               + ", ".join(f"{m} {n}" for m, n in zalegle_rynki.most_common(4)))

    # ⚑ KAŻDY TYP ZE STRONY MA WIERSZ W SKUTECZNOŚCI (2026-09-16, zgłoszenie
    # właściciela: „zniknęły typy w rozliczeniach — Hellebrand, drabinki
    # 15.09"). Od tego dnia wygrana, przegrana, zwrot (każdy powód) i typ
    # czekający na dane mają swój wiersz w liście dnia. Zostają cztery drogi,
    # którymi pokazany typ może NIE mieć wiersza — i to sprawdzenie łapie
    # każdą: brak rekordu, `odrzucony`, rynek osobny (`RYNKI_OSOBNE`), inna
    # epoka. Okno: mecze skończone (po `MECZ_KONIEC_PO_S`) od daty startu.
    bez_wiersza: Counter = Counter()
    for k, ko in klucze.items():
        if ko + MECZ_KONIEC_PO_S > now or not w_oknie_statystyk({"kickoff_ts": ko}):
            continue
        r = log.get(k)
        if r is None:
            bez_wiersza["brak_rekordu"] += 1
        elif r.get("odrzucony"):
            bez_wiersza["odrzucony"] += 1
        elif r.get("rynek_kod") in RYNKI_OSOBNE:
            bez_wiersza["rynek_osobny"] += 1
        elif not _do_skutecznosci(r):
            bez_wiersza["inna_epoka"] += 1
    n_bw = sum(bez_wiersza.values())
    dodaj("strona_bez_wiersza", n_bw == 0, n_bw,
          "każdy typ ze strony ma wiersz w Skuteczności" if not n_bw
          else f"{n_bw} typów ze strony NIE MA wiersza w Skuteczności: "
               + ", ".join(f"{p} {n}" for p, n in bez_wiersza.most_common()))

    # ⚑ OKNO 7–14 DNI WSTECZ, nie ostatnie 7: zwrot „brak danych" zapada
    # dopiero po `TERMIN_BRAK_DANYCH_S`, więc w świeższych meczach go nie ma
    # z definicji i sprawdzenie świeciłoby zielono zawsze
    od, do = now - 7 * 86400 - TERMIN_BRAK_DANYCH_S, now - TERMIN_BRAK_DANYCH_S
    rozliczone = [log[k] for k, ko in klucze.items()
                  if k in log and od <= ko < do and log[k].get("wynik")]
    braki = [r for r in rozliczone if r.get("powod") == POWOD_BRAK_DANYCH]
    udzial = len(braki) / len(rozliczone) if rozliczone else 0.0
    dodaj("bez_danych", udzial <= KONTROLA_BEZ_DANYCH_MAX, len(braki),
          f"zamknięte bez danych: {len(braki)} z {len(rozliczone)} "
          f"rozliczonych typów ze strony z meczów sprzed 7–14 dni ({udzial:.0%})")

    wiek_h = (now - wagi_ts) / 3600.0 if wagi_ts else None
    dodaj("wagi_modelu", wiek_h is not None and wiek_h <= KONTROLA_WAGI_MAX_H,
          round(wiek_h, 1) if wiek_h is not None else None,
          f"model trenowany {wiek_h:.0f} h temu" if wiek_h is not None
          else "brak wag modelu — nocny trening nie zapisał wyniku")

    # --- 2026-10-05: trzy sprawdzenia z audytu 05.10 (pkt 15) ---
    okno = now - WERYFIKACJA_OKNO_S
    w_oknie = [r for r in log.values() if int(r.get("rozliczono_ts") or 0) >= okno]
    przel = [r for r in w_oknie if r.get(_WER_PRZELOZONY) == "rozegrany_w_terminie"
             and int(r.get("rozliczono_ts") or 0) >= PRZELOZONE_ALARM_OD_TS]
    przel_mecze = sorted({str(r.get("mecz") or r.get("mecz_id")) for r in przel})
    n_przel_spr = sum(1 for r in w_oknie if r.get(_WER_PRZELOZONY))
    dodaj("przelozony_rozegrany", not przel, len(przel),
          f"zwroty „mecz przełożony” potwierdzone (sprawdzonych w 7 dni: {n_przel_spr})"
          if not przel
          else f"{len(przel)} typów zamkniętych jako „mecz przełożony”, a mecz "
               f"odbył się w terminie bukmachera: {', '.join(przel_mecze[:3])}")

    schowane = [
        r for r in (log_kuponow or {}).values()
        if r.get("pominiety") and r.get("pominiety_przez") == "konfiguracja"
        and int(r.get("opublikowano_ts") or 0) >= now - 2 * 86400
    ]
    sloty_sch = sorted({str(r.get("slot")) for r in schowane})
    dodaj("kupony_schowane", not schowane, len(schowane),
          "żaden świeży kupon nie zniknął przez konfigurację slotów"
          if not schowane
          else f"{len(schowane)} kuponów z ostatnich 48 h schowanych przez "
               f"konfigurację (slot spoza listy): {', '.join(sloty_sch[:4])}")

    nz = [r for r in w_oknie if r.get(_WER_NIE_ZAGRAL)]
    gral = [r for r in nz if r[_WER_NIE_ZAGRAL] == "gral"]
    przyklady = ", ".join(f"{r.get('podmiot')} ({r.get('mecz')})" for r in gral[:3])
    dodaj("nie_zagral_probka", not gral, len(gral),
          f"„nie zagrał” zgodne ze statshubem: {len(nz) - len(gral)} z {len(nz)} "
          f"sprawdzonych w 7 dni" if not gral
          else f"{len(gral)} z {len(nz)} sprawdzonych zwrotów „nie zagrał” – "
               f"zawodnik GRAŁ wg statshub, np. {przyklady}")

    # --- 2026-10-11: transfer z Supabase w 24 h (audyt 11.10, pkt 7c) ---
    if transfer is None:
        dodaj("transfer_supabase", True, None,
              "dziennik transferu nieodczytany — liczba wróci w następnym przebiegu")
    else:
        doba = now - 86400
        per_job = {job: sum(float(w[1]) for w in (wpisy or [])
                            if isinstance(w, list) and len(w) >= 2 and int(w[0]) > doba)
                   for job, wpisy in transfer.items()}
        mb = sum(per_job.values())
        rozklad = ", ".join(f"{j} {v:.0f} MB" for j, v in per_job.items() if v)
        dodaj("transfer_supabase", mb <= KONTROLA_TRANSFER_DOBA_MB, round(mb, 1),
              f"pipeline przeczytał z Supabase {mb:.0f} MB w 24 h"
              + (f" ({rozklad})" if rozklad else "")
              + f", próg {KONTROLA_TRANSFER_DOBA_MB:.0f} MB; ruch strony widać "
                "tylko w panelu Supabase"
              if mb <= KONTROLA_TRANSFER_DOBA_MB
              else f"TRANSFER POZA NORMĄ: {mb:.0f} MB w 24 h ({rozklad}) przy "
                   f"progu {KONTROLA_TRANSFER_DOBA_MB:.0f} MB — któryś klucz "
                   "czyta się za często; rozkład po kluczach w logu joba")

    return {"policzono_ts": now, "sprawdzenia": out}


def _uzupelnij_ekrany(log: dict) -> int:
    """Dopisz `ekran` rekordom sprzed wprowadzenia stempla (2026-08-02).

    Nie przepisujemy historii — rekonstruujemy pole, którego wtedy nie było,
    z danych, które w rekordzie SĄ (`zrodlo`, `rynek_kod`, `pewniak`), i od
    razu oznaczamy je jako odtworzone. Dzięki temu dzień sprzed wdrożenia może
    powiedzieć „podział odtworzony wstecz" zamiast udawać pewność: gdyby reguła
    przypisania kiedyś się zmieniła, po tej fladze widać, których rekordów
    dotyczyła rekonstrukcja, a nie zapis w chwili publikacji.

    Idempotentne — rekord ze stemplem zostaje nietknięty, także rozliczony.
    """
    n = 0
    for rec in log.values():
        if rec.get("ekran"):
            continue
        rec["ekran"] = betting.ekran_typu(rec)
        rec["ekran_odtworzony"] = True
        n += 1
    return n


def _znak_podmiotu(b: dict) -> int | None:
    """`podmiot_id` drużyny ZAWSZE dodatni — jeden klub, jeden numer.

    Minus rodzi się w pomiarze progów (`build_wc_fast._odrzuc_druzyne` odróżnia
    nim drużynę od zawodnika w swoim kluczu diagnostycznym) i przez `typy_log`
    wyciekał do rekordów NORMALNIE OPUBLIKOWANYCH: typ pomiarowy trafiał do
    księgi pierwszy, a gdy w kolejnym cyklu przechodził progi, aktualizacja
    zdejmowała `odrzucony`, ale numer zostawał ujemny. Zmierzone 2026-08-03:
    162 z 465 opublikowanych typów drużynowych w księdze (35%) miało minus,
    ten sam klub siedział pod dwoma numerami (AGF jako 1291 i −1291).

    Kosztowało to dwie rzeczy naraz:
    * strona szuka formy drużyny PO NUMERZE (`DruzynyTablica.formaById`), więc
      typ wznowiony z księgi nie miał jak pokazać kroku „jak było ostatnio" —
      zmierzone tego dnia: 0 z 18 typów na stronie,
    * kupon pilnuje „jeden leg na podmiot" też po numerze, więc ta sama drużyna
      mogła wejść do kuponu dwa razy jako dwa różne podmioty.

    Rozróżnienie drużyna/zawodnik niesie `rynek_kod` (PRZEDROSTKI_DRUZYNOWE) —
    znak liczby nigdy nie był do tego potrzebny.
    """
    pid = b.get("podmiot_id")
    if pid is None or not isinstance(pid, int) or pid >= 0:
        return None
    if not str(b.get("rynek_kod") or "").startswith(betting.PRZEDROSTKI_DRUZYNOWE):
        return None
    return abs(pid)


def _uzupelnij_znak_id(log: dict) -> int:
    """Zdejmij minus z numerów drużyn w istniejącej księdze (2026-08-03).

    Idempotentne i bezpieczne dla rekordów rozliczonych: numer podmiotu nie
    jest wynikiem rozliczenia, tylko kluczem do formy i do puli kuponów, a klucz
    rekordu (`_klucz`) idzie po NAZWIE, więc nic się tu nie skleja ani nie gubi.
    Bez tego 162 zamrożone rekordy zostałyby kalekie na zawsze — patrz
    `_znak_podmiotu`.
    """
    n = 0
    for rec in log.values():
        dodatni = _znak_podmiotu(rec)
        if dodatni is not None:
            rec["podmiot_id"] = dodatni
            n += 1
    return n


# Powody `poza_publikacja` nadawane przez SELEKCJĘ LISTY (limit dnia, ukrycie
# rynku, domknięta lista dnia) albo przez ścieżkę legów kuponów — nie przez
# bramy jakości. Tylko te powody uprawniają do odrodzenia rekordu przy
# prawdziwej publikacji (patrz `_dopisz_nowe`): typ spod nich NIGDY nie stał
# na liście typów, więc jego zamrożona cena nie jest ceną, którą ktokolwiek
# widział.
#
# ⚑ `dzien_zamkniety` dopisany 14.08 razem z zamrożoną listą dnia. Bez tego
# typ, który nie wszedł, bo dzień był już domknięty, zostawałby w księdze
# z ceną z cyklu, w którym NIKT go nie widział — i nie odrodziłby się nazajutrz,
# gdy naprawdę trafi na listę. Zmierzone w dry-runie z domkniętym dniem:
# 20 typów w jednym przebiegu.
POZA_LISTA_POWODY = ("poza_lista_dnia", "rynek_ukryty", "leg_kuponu",
                     "dzien_zamkniety")

# --- SKUTECZNOŚĆ LICZY ZAMROŻONĄ LISTĘ DNIA, NIE CAŁĄ KSIĘGĘ (2026-08-13) ---
#
# Zgłoszenie właściciela: „w Skuteczności tylko to, co się pojawia na stronie,
# wszystko to, co jest w limicie".
#
# Do dziś do bilansu wchodził KAŻDY rekord bez `poza_publikacja`. Problem
# w tym, że typ raz pokazany, który potem wypadł z listy — bo dzień się
# domknął albo zmieniła się wersja kalibracji — takiego znacznika NIE dostaje.
# Świadomie: `_dopisz_nowe` nigdy nie degraduje opublikowanego rekordu
# („historii nie przepisujemy"), a `build_wc_fast` pomija wznowione przy
# oznaczaniu. Obie zasady są słuszne i zostają.
#
# Skutek był taki, że bilans dnia opisywał coś innego niż lista. Zmierzone
# 13.08 na produkcji: doba 13.08 miała 24 typy w zamrożonej liście,
# a Skuteczność liczyła 146 rekordów (93 poprzeczki na stronie).
#
# Naprawa jest po stronie ODCZYTU, nie księgi: gdy dzień ma zamrożony skład,
# do bilansu wchodzi dokładnie ten skład. Rekord w księdze zostaje nietknięty
# i dalej się rozlicza oraz uczy model — przenosi się tylko do licznika
# „policzone na próbę", tak jak wszystko inne, czego user nie widział.
#
# Dzień BEZ zamrożonego składu (sprzed wdrożenia listy dnia) liczy się jak
# dotąd — nie ma podstawy, żeby cokolwiek z niego odsiewać.
LISTA_DNIA_KLUCZ = "lista_dnia"
GODZINA_DOMKNIECIA_LISTY = 6


def _doba_produktowa(ts, godzina: int = GODZINA_DOMKNIECIA_LISTY) -> str:
    """Doba PRODUKTOWA („YYYY-MM-DD"), 6:00 -> 6:00.

    Kopia `build_wc_fast.dzien_listy` — świadoma, bo import w tę stronę
    byłby cykliczny (`build_wc_fast` importuje `rozliczanie`). Pilnuje jej
    `test_skutecznosc_lista_dnia.py`.
    """
    if not ts:
        return ""
    d = _lokalnie(ts) if "_lokalnie" in globals() else None
    if d is None:
        import datetime as _d
        d = _d.datetime.fromtimestamp(int(ts), STREFA) if STREFA else \
            _d.datetime.fromtimestamp(int(ts))
    if d.hour < godzina:
        import datetime as _d
        d -= _d.timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _klucz_listy(r: dict) -> str:
    """Klucz w zamrożonej liście dnia (`build_wc_fast._klucz_publikacji`).

    BEZ sufiksu `zrodlo` — lista dnia zapisuje klucze publikacji, a te go
    nie niosą.
    """
    podmiot = rotowire._norm(str(r.get("podmiot") or ""))
    return (f"{r.get('mecz_id')}:{podmiot}:{r.get('rynek_kod')}"
            f":{r.get('linia')}:{r.get('strona')}")


def wczytaj_liste_dnia() -> dict[str, set]:
    """Zamrożone składy dni: {dzień: zbiór kluczy publikacji}."""
    man = supa.get_key(LISTA_DNIA_KLUCZ) or {}
    out: dict[str, set] = {}
    for dzien, wpis in (man or {}).items():
        klucze = wpis.get("klucze") if isinstance(wpis, dict) else wpis
        if klucze:
            out[str(dzien)] = set(klucze)
    return out


def poza_zamrozona_lista(r: dict, lista_dnia: dict[str, set] | None) -> bool:
    """Czy typ wypadł z zamrożonego składu swojego dnia.

    False także wtedy, gdy dzień nie ma zamrożonego składu — wtedy nie ma
    czego porównywać i rekord liczy się jak dotąd.
    """
    if not lista_dnia:
        return False
    klucze = lista_dnia.get(_doba_produktowa(r.get("kickoff_ts")))
    if not klucze:
        return False
    return _klucz_listy(r) not in klucze


# ⚑⚑⚑ POKAZANE NA STRONIE — JEDYNE ŹRÓDŁO PRAWDY SKUTECZNOŚCI (2026-09-13).
#
# Zgłoszenie właściciela: „w Skuteczności mają być tylko typy, które realnie
# pojawiły się na stronie w zakładkach Zawodnicy i Drużyny, reszta ma być
# w tle". Skład listy dnia (manifest z 6:00) okazał się złym świadkiem
# i gubił w obie strony. Zmierzone na produkcji 13.09:
#
#   * DRABINKI NIGDY nie stoją w składzie listy dnia (mają własną ścieżkę),
#     więc od 11.09 KAŻDA karta z zakładki Drabinki szła do „prób" — strumień
#     drabinek miał 0 rozliczeń i 24 „próby", choć karty były na stronie;
#   * typ pokazany na liście kilka dni przed swoją dobą, a zdjęty przed 6:00,
#     w składzie nie stoi — rejestr publikacji dowodzi 12 takich na dobę 13.09;
#   * na liście liczyliśmy „próby" w setkach (12.09: 1655), co w widoku
#     wyglądało jak typy z sufitu.
#
# Dlatego cykl zapisuje teraz WPROST, co poszło na stronę (`value_bets.json`
# i dziesięć kart Drabinek, które widzi front), jako sumę ze wszystkich
# cykli — klucz raz pokazany nie znika. Dla meczów od `od_ts` rozstrzyga
# wyłącznie ten zapis; starsze liczą się po staremu (skład + znacznik).
POKAZANE_KLUCZ = "pokazane_na_stronie"


def wczytaj_pokazane(log: dict | None = None) -> dict | None:
    """`{"od_ts": int, "klucze": {klucz_ksiegi: kickoff_ts}}` albo None.

    None także przy nieudanym odczycie — wtedy odczyt wraca do starej reguły
    zamiast uznać, że NIC nie było na stronie. Z `log` dochodzi `_pomin` —
    patrz `dublety_pokazanych`.
    """
    stan, ok = supa.get_key_ok(POKAZANE_KLUCZ)
    if not ok or not isinstance(stan, dict) or not stan.get("od_ts"):
        return None
    if log:
        stan["_pomin"] = dublety_pokazanych(log, stan)
    return stan


def dublety_pokazanych(log: dict, pokazane: dict) -> set[str]:
    """⚑ TEN SAM TYP POD DWIEMA NAZWAMI (2026-10-19). Zmiana zapisu nazwisk ze
    statshub („Oosting, Thijs” → „Thijs Oosting”, 18.10) dała dwa klucze księgi
    dla jednego typu (ten sam mecz, numer zawodnika, rynek, linia, strona) —
    oba w zapisie pokazanych, więc Skuteczność liczyła Oostinga 18.10 jako dwie
    przegrane. Zostaje rekord opublikowany NAJWCZEŚNIEJ, pozostałe klucze
    pomijamy przy odczycie. Księgi ani zapisu pokazanych nie ruszamy.
    Nowych dubli nie będzie: lista dnia liczy od 18.10 zawodnika po numerze."""
    klucze = (pokazane or {}).get("klucze") or {}
    grupy: dict[tuple, list[tuple[int, str]]] = {}
    for k in klucze:
        r = (log or {}).get(k)
        if not r or not isinstance(r.get("podmiot_id"), int) or r["podmiot_id"] <= 0:
            continue
        g = (r.get("mecz_id"), r["podmiot_id"], r.get("rynek_kod"), r.get("linia"),
             r.get("strona"), r.get("zrodlo"))
        grupy.setdefault(g, []).append((int(r.get("opublikowano_ts") or 0), k))
    out: set[str] = set()
    for v in grupy.values():
        if len(v) > 1:
            out.update(k for _, k in sorted(v)[1:])
    return out


def opublikowany(r: dict, lista_dnia: dict[str, set] | None,
                 pokazane: dict | None = None) -> bool:
    """Czy user widział ten typ na stronie.

    Dla meczów objętych zapisem `pokazane_na_stronie` decyduje wyłącznie ten
    zapis (patrz `POKAZANE_KLUCZ`). Niżej reguła dla dni sprzed niego.

    ⚑ ZAMROŻONY SKŁAD ROZSTRZYGA W OBIE STRONY (2026-09-11, zgłoszenie usera:
    „chodzi mi o te typy z 10.09, które BYŁY pokazane na stronie").

    Do dziś skład działał wyłącznie na NIEKORZYŚĆ: typ bez znacznika, którego
    w składzie nie ma, schodził do „policzonych na próbę" — ale typ, który
    w składzie JEST, a w księdze nosi stary znacznik `poza_publikacja`, dalej
    liczył się jak niepokazany. A znacznik bywa starszy niż publikacja: rekord
    rodzi się np. jako leg kuponu albo odpada na `za_pozno`, a dopiero kolejny
    cykl wpuszcza go na listę. Awans (`_dopisz_nowe`) zdejmuje wtedy znacznik,
    ale tylko jeśli ten cykl w ogóle dowiezie księgę — gdy padnie na wysyłce
    albo typ już nie wróci (mecz ruszył), w księdze zostaje znacznik sprzed
    publikacji.

    Zmierzone na produkcji 11.09: doba 10.09 miała ogłoszony skład 13 typów,
    a Skuteczność pokazywała dla niej ZERO okazji — 7 z tych 13 leżało pod
    znacznikami `leg_kuponu` (4), `za_pozno`, `rynek_ukryty`,
    `rozjazd_z_rynkiem`. Dzień, który user widział na stronie, wyglądał
    w produkcie jak dzień bez ani jednego typu.

    Księgi NIE ruszamy (historii nie przepisujemy) — jak przy poprzedniej
    naprawie tej samej klasy, decyduje ODCZYT: dla dnia z ogłoszonym składem
    źródłem prawdy jest skład, a nie znacznik.

    ⚑ DRABINKI TYLKO PO ZNACZNIKU (2026-09-13). Karta Drabinek nie przechodzi
    przez listę dnia, więc skład jej nie zna — porównanie ze składem zsyłało
    do „prób" każdą kartę, która stała na stronie.
    """
    if pokazane and int(r.get("kickoff_ts") or 0) >= int(pokazane["od_ts"]):
        k = _klucz(r)
        return k in (pokazane.get("klucze") or {}) and k not in (pokazane.get("_pomin") or ())
    if r.get("zrodlo") == ZRODLO_DRABINKA:
        return not r.get("poza_publikacja")
    if lista_dnia:
        klucze = lista_dnia.get(_doba_produktowa(r.get("kickoff_ts")))
        if klucze:
            return _klucz_listy(r) in klucze
    return not r.get("poza_publikacja")


def _stempel_awansu(rec: dict, b: dict) -> None:
    """RUCH KURSU (2026-10-18, plan „90%”): rekord urodzony jako pomiar albo
    „poza publikacją” trzyma `kurs` z chwili PIERWSZEGO zapisu (dla szerokiego
    zapisu to praktycznie otwarcie), `kurs_zamkniecia` — ostatnią cenę przed
    meczem. Brakowało ceny z chwili wejścia na stronę: ten stempel ją dokłada
    (raz, przy pierwszym awansie). `kurs` zostaje — historii nie przepisujemy."""
    if "kurs_pub" in rec:
        return
    if isinstance(b.get("kurs"), (int, float)) and b["kurs"]:
        rec["kurs_pub"] = float(b["kurs"])
        rec["pub_ts"] = int(time.time())


def _dopisz_nowe(log: dict, value_bets: list[dict]) -> None:
    for b in value_bets:
        # ⚑ RYNEK WYCOFANY NIE WCHODZI DO KSIĘGI ŻADNĄ DROGĄ (2026-08-19).
        #
        # Brama z 18.08 stanęła na ścieżce PUBLIKACJI (`zdjete_klucze` w
        # `build_wc_fast`), więc zatrzymywała typy, które mogłyby trafić na
        # stronę. Ale typ POMIAROWY — odrzucony przy progu (`ev_ponizej_progu`,
        # `niska_pewnosc`) albo drabinkowy spod progu pokrycia — idzie do
        # księgi INNĄ drogą, prosto stąd, i tamtej bramy nie mijał.
        #
        # Zmierzone 19.08, dobę po wycofaniu odbiorów: 14 nowych typów
        # `tackles` w księdze, wszystkie z `odrzucony=True`. Skutek jest
        # dokładnie ten, przed którym wycofanie miało chronić — 25 z 73
        # „typów czekających na dane" (34%) to odbiory, których NIE MA CZYM
        # ZAMKNĄĆ, bo 365Scores ich nie oddaje. Wiszą do siedmiodniowego
        # terminu zwrotu, a w tym czasie co cykl dochodzą nowe.
        #
        # Rekordów, które już są w księdze, NIE RUSZAMY: historii nie
        # przepisujemy, a rozliczanie i tak domknie je zwrotem.
        if betting.rynek_wycofany(b.get("rynek_kod")):
            continue
        k = _klucz(b)
        # ODRODZENIE TYPU SPOZA LISTY DNIA (2026-08-06). Typ odcięty selekcją
        # listy (`poza_lista_dnia`/`rynek_ukryty`) nigdy nie był na stronie,
        # więc jego rekord niesie cenę z cyklu, w którym NIKT go nie widział.
        # Gdy typ naprawdę wchodzi na listę, rekord rodzi się od nowa — z ceną,
        # szansą i stemplami z chwili PRAWDZIWEJ publikacji. Zwykły awans
        # (`pop` niżej) by tu nie wystarczył: zostawiałby w bilansie kurs,
        # którego user nie mógł wziąć. Kwarantann celowo NIE ruszamy — ich
        # awans działa po staremu od 08.01 i ma za sobą rozliczone pomiary.
        rec0 = log.get(k)
        if (rec0 is not None and rec0.get("wynik") is None
                and rec0.get("poza_publikacja") in POZA_LISTA_POWODY
                and not b.get("poza_publikacja") and not b.get("odrzucony")):
            del log[k]
        # ⚑ SZEROKI ZAPIS KANDYDATÓW (2026-10-18) — tak samo: linia zapisana
        # w tle (`pomiar_szeroki`) i potem pokazana rodzi się od nowa z ceną
        # i szansą z chwili publikacji (Wyniki i kalibracja jadą po cenie, którą
        # user mógł wziąć). Cena z pierwszego zapisu zostaje jako `kurs_otw`.
        _kurs_otw = None
        if (rec0 is not None and rec0.get("wynik") is None
                and rec0.get("odrzucenie_powod") == POWOD_POMIARU_SZEROKIEGO
                and not b.get("odrzucony")):
            _kurs_otw = (rec0.get("kurs"), rec0.get("opublikowano_ts"))
            del log[k]
        if k in log:
            # flagi kategorii potrafią pojawić się PO pierwszej publikacji
            # (miękka linia w dniu meczu, matchup gdy urośnie profil rywala,
            # świeży skład) — bez aktualizacji stare klucze byłyby na zawsze
            # "bezkategoriowe" i diagnostyka per kategoria nie miałaby danych.
            # Aktualizujemy OR-em wyłącznie wpisy jeszcze nierozliczone;
            # kurs/p_model zostają z pierwszej publikacji (dataset kalibracji).
            rec = log[k]
            if rec.get("wynik") is None:
                # CIEŃ WYCENY — świeże `p` policzone, gdy skład jest już
                # potwierdzony. Leży OBOK zamrożonego `p_model`, nie zamiast:
                # karta i rozliczenie dalej jadą po cenie i szansie z chwili
                # publikacji. To jest wyłącznie pomiar (patrz `raport_cieni`).
                cien = _CIENIE_CYKLU.get(k)
                if cien is not None:
                    rec["p_cien"] = round(float(cien), 4)
                    rec["p_cien_ts"] = int(time.time())
                for f in ("matchup", "matchup_styl", "rotacja", "wyzsza_linia",
                          "pewniak", "miekka_linia"):
                    if b.get(f):
                        rec[f] = True
                if b.get("xi_sygnal") is not None:
                    rec["xi_sygnal"] = b["xi_sygnal"]  # najświeższy przed meczem
                # przebieg meczu z 1X2 — też najświeższy przed meczem
                # (patrz `_stempel_tempa`)
                rec.update(_stempel_tempa(b))
                # argumenty typu: pierwszy stempel także dla rekordów sprzed
                # 18.10 (dalej stan sprzed meczu — rekord jest nierozliczony)
                if isinstance(b.get("argumenty"), dict) and "argumenty" not in rec:
                    rec["argumenty"] = b["argumenty"]
                # kalendarz drużyny (odpoczynek, puchar, następny mecz) — ten sam
                # pierwszy stempel dla rekordów sprzed 18.10 (stan sprzed meczu)
                if isinstance(b.get("kalendarz"), dict) and "kalendarz" not in rec:
                    rec["kalendarz"] = b["kalendarz"]
                # braki kadrowe (2026-10-18) — tak samo: pierwszy stempel
                # pewność startu (model/sklad.py, w cieniu): przy narodzinach
                # `p_start`, a do meczu najświeższa `p_start_ost` (źródła
                # składów zbliżają się do prawdy tuż przed meczem)
                if isinstance(b.get("p_start"), dict):
                    rec["p_start_ost"] = b["p_start"]
                for _pole in ("braki", "niedostepny", "sedzia_sh", "p_start", "krycie"):
                    if isinstance(b.get(_pole), dict) and _pole not in rec:
                        rec[_pole] = b[_pole]
                # typ pomiarowy (odrzucony przy progu), który PÓŹNIEJ przeszedł
                # progi i został opublikowany — przestaje być pomiarowy (wraca
                # do kalibracji/skuteczności); w drugą stronę NIGDY nie
                # degradujemy opublikowanego typu do pomiarowego
                if rec.get("odrzucony") and not b.get("odrzucony"):
                    rec["odrzucony"] = False
                    rec.pop("odrzucenie_powod", None)
                    _stempel_awansu(rec, b)
                # typ spoza publikacji (kwarantanna/limit meczu), który w
                # kolejnym cyklu WSZEDŁ do publikacji — awansuje; w drugą
                # stronę nigdy nie degradujemy opublikowanego typu
                if rec.get("poza_publikacja") and not b.get("poza_publikacja"):
                    rec.pop("poza_publikacja", None)
                    _stempel_awansu(rec, b)
            continue
        log[k] = {
            **({"kurs_otw": _kurs_otw[0], "kurs_otw_ts": _kurs_otw[1]}
               if _kurs_otw and _kurs_otw[0] else {}),
            "mecz_id": b["mecz_id"], "mecz": b["mecz"],
            "kickoff_ts": b["kickoff_ts"],
            # numer drużyny bez minusa — patrz `_znak_podmiotu`
            "podmiot_id": _znak_podmiotu(b) or b["podmiot_id"],
            "podmiot": b["podmiot"],
            "rynek_kod": b["rynek_kod"], "rynek": b["rynek"],
            "linia": b["linia"], "strona": b["strona"],
            "kurs": b.get("kurs"), "bukmacher": b.get("bukmacher"),
            # konsensus UK (mediana buków) — do KALIBRACJI marży UK z rozliczeń:
            # po zebraniu próby porównujemy 1/kurs_ref do realnej częstości trafień
            # i stąd wyliczamy prawdziwą UK_CONSENSUS_MARGIN (dziś założona 0.045)
            "kurs_ref": b.get("kurs_ref"),
            "p_model": b["p_model"], "pewnosc": b.get("pewnosc"),
            "sugestia": bool(b.get("sugestia")),
            # EKRAN, NA KTÓRYM TYP SIĘ POKAZAŁ — zapisany w chwili publikacji,
            # nie zgadywany później po kodzie rynku (patrz betting.ekran_typu).
            # Bez tego Skuteczność wrzucała rożne całych meczów do zakładki
            # „Zawodnicy", bo `match_corners` nie zaczyna się od `team_`.
            "ekran": betting.ekran_typu(b),
            # ROZGRYWKI, z których był typ (2026-08-03). Bez tego każdy pomiar
            # szedł po samym rynku, a poziom bywa zupełnie inny: kartki to
            # 1,05 na drużynę-mecz w Superlidze duńskiej i 2,56 w Brasileirão B.
            # Puste, gdy publikacja go nie znała — nie zgadujemy po fakcie.
            **({"liga": b["liga"]} if b.get("liga") else {}),
            # EPOKA PRODUKTU (mundial/liga) — decyduje, czy ten rekord ma
            # prawo uczyć dzisiejszy model. Stemplujemy przy publikacji;
            # rekordy sprzed stempla rozpoznaje `epoka()` po nazwach drużyn.
            "epoka": epoka(b),
            # PRZEWIDYWANA LICZBA ZDARZEŃ (2026-08-03). Próg `λ ≥ 0,35` wycina
            # setki kandydatów na cykl i nikt go nigdy nie zweryfikował — a nie
            # dało się tego zrobić, bo księga λ NIE ZAPISYWAŁA. Bez stempla
            # pytanie „czy typy z niską λ trafiają gorzej" jest niemierzalne
            # wstecz, a zgadywanie nowego progu to majstrowanie. Za dwa
            # tygodnie będzie z czego liczyć.
            **({"lambda": round(float(b["lambda"]), 3)}
               if isinstance(b.get("lambda"), (int, float)) and b["lambda"]
               else {}),
            # NA CZYM STAŁA TA PROGNOZA (2026-08-11) — dokładnie ten sam powód
            # co przy `lambda` wyżej. `ess` to efektywna liczba meczów własnej
            # historii (wagi wykładnicze, tau 180 dni), `udzial_priora` — jaka
            # część wyniku pochodzi ze średniej rozgrywek zamiast z tej drużyny.
            # Zmierzone przy wprowadzeniu: mediana ESS 10,3, ale Boca Juniors
            # 1,97 (67% prognozy z priora). Bez stempla pytanie „czy typy
            # stojące na średniej ligi trafiają gorzej" jest niemierzalne
            # wstecz — a od odpowiedzi zależy, czy próg
            # `counts.MIN_EFFECTIVE_MATCHES` ma sens jako brama.
            **({"ess": round(float(b["ess"]), 2)}
               if isinstance(b.get("ess"), (int, float)) else {}),
            **({"udzial_priora": round(float(b["udzial_priora"]), 3)}
               if isinstance(b.get("udzial_priora"), (int, float)) else {}),
            # DELTA KALIBRACJI RYNKU użyta przy publikacji (2026-08-11).
            # Razem z `kal_strumien` daje pełny rachunek tego, co nałożono na
            # surowe `p_over` — bez tego `_p_surowe` odwraca połowę korekty,
            # a regulator `compute_bias_full` uczy się na `p`, z którego nie
            # potrafi zdjąć własnej poprzedniej delty (stąd zamrożenie mapy,
            # patrz KALIBRACJA_ZAMROZONA).
            **({"kal_rynek": round(float(b["kal_rynek"]), 4)}
               if isinstance(b.get("kal_rynek"), (int, float)) else {}),
            # ...i ten sam rachunek w JEDNYM słowniku, wspólnym dla wszystkich
            # klas typów (betting.stempel_rachunku, 2026-08-12). `kal_rynek`
            # wyżej zostaje dla rekordów zapisanych 11-12.08, zanim stempel
            # objął zawodników, drabinki i rynki match_*/wiecej_*.
            **({"rachunek": b["rachunek"]}
               if isinstance(b.get("rachunek"), dict) and b["rachunek"] else {}),
            # NA JAKIEJ PODSTAWIE TEN TYP WSZEDŁ NA LISTĘ I W JAKIEJ STANĄŁ
            # KOLEJNOŚCI (2026-08-14). `moc` to liczba z `build_wc_fast.moc_listy`,
            # `kandydatow` — ilu typów model dorobił się w tym meczu PRZED
            # bramami. Tego drugiego nie da się odtworzyć wstecz: księga zna
            # tylko to, co przez bramy przeszło. Bez stempla pytania „czy
            # dzisiejsze kryterium porządkuje" i „czy nowe jest lepsze"
            # zostają bez odpowiedzi, tak samo jak przed stemplem `lambda`.
            **({"kolejnosc": b["kolejnosc"]}
               if isinstance(b.get("kolejnosc"), dict) and b["kolejnosc"]
               else {}),
            # historia predykcji typów DRUŻYNOWYCH — patrz kalibracja_tau.py
            **({"kal_tau": b["kal_tau"]} if b.get("kal_tau") else {}),
            # KOREKTA STRUMIENIA użyta przy publikacji — bez tego stempla
            # następny pomiar liczyłby się z już skorygowanego p i regulator
            # by oscylował (patrz `korekta_strumienia`)
            #
            # STEMPLUJEMY LICZBĘ, NIE CAŁY OBIEKT KOREKTY (2026-08-01).
            # Od wprowadzenia przedziałów (31.07) korekta bywa słownikiem
            # `{"global":…, "bins":[…]}`, a tu leciał on do księgi w całości —
            # więc stempel mówił „skorygowano o CAŁY rozkład" zamiast „o tyle".
            # `_p_surowe` odwraca stempel odejmowaniem, co na słowniku wywala
            # się TypeError-em i kładzie `korekta_strumienia` oraz
            # `szansa_pokazywana` (obie są w cyklu w try/except, więc uczenie
            # cicho przestawało działać zamiast krzyczeć). Zapisujemy deltę
            # rozwiązaną dla `p` TEGO typu — dokładnie tę, którą nałożono.
            **({"kal_strumien": _delta_stempla(b)}
               if _KOREKTA_CYKLU.get(_strumien(b)) else {}),
            # DELTA KOREKTY STRONY (2026-08-16) — jedyna warstwa nałożona na
            # `p` WYBRANEGO zakładu, więc jej stempel jest osobny od
            # `kal_strumien` (tamten opisuje deltę na `p_over`). Bez tego pola
            # `korekta_strony` uczyłaby się na własnym efekcie i oscylowała —
            # ta sama pułapka, która trzyma `compute_bias_full` na zamrożonej
            # mapie.
            **({"kal_strony": round(float(b["kal_strony"]), 4)}
               if isinstance(b.get("kal_strony"), (int, float))
               and b.get("kal_strony") else {}),
            # DRUGA LICZBA: model uczony liczony obok starego rachunku
            # (2026-08-17). Nie wpływa na nic w produkcie — jest wyłącznie po
            # to, żeby po ~100 rozliczeniach porównać oba rachunki paired
            # Brierem na ŻYWYCH meczach, a nie na backteście.
            **({"p_uczony": b["p_uczony"]}
               if isinstance(b.get("p_uczony"), dict) and b["p_uczony"] else {}),
            # ⚑ ŹRÓDŁO SZANSY (2026-08-18) — patrz `uczony.ZRODLO_SZANSY`.
            # Od przełączenia `p_model` bywa liczbą MODELU, więc bez tego
            # stempla księga nie wie, czym mierzy, a `p_stary` jest jedynym
            # zachowanym punktem odniesienia do porównania parowanego.
            **({"zrodlo_p": b["zrodlo_p"]} if b.get("zrodlo_p") else {}),
            **({"p_stary": round(float(b["p_stary"]), 4)}
               if isinstance(b.get("p_stary"), (int, float)) else {}),
            # PRZEBIEG MECZU Z KURSÓW 1X2 (2026-10-15) — patrz `_stempel_tempa`
            **_stempel_tempa(b),
            # ARGUMENTY TYPU „jak u typera" (2026-10-18, model/argumenty.py):
            # stan sprzed meczu, zamrożony przy publikacji — za dwa tygodnie
            # pomiar na żywych meczach, zanim argumenty zaczną decydować
            **({"argumenty": b["argumenty"]}
               if isinstance(b.get("argumenty"), dict) else {}),
            # KALENDARZ DRUŻYNY (2026-10-18, model/argumenty.kalendarz): dni od
            # ostatniego meczu, mecze w 14 dniach, rozgrywki meczu i liga domowa
            # (puchar = różne), dni do następnego meczu — materiał dla selektora
            **({"kalendarz": b["kalendarz"]}
               if isinstance(b.get("kalendarz"), dict) else {}),
            # BRAKI KADROWE (2026-10-18, statshub `unavailability`): udział minut
            # i strzałów nieobecnych w drużynie typu i u rywala, brak lidera;
            # `niedostepny` — wątpliwy stan samego zawodnika
            **{_p: b[_p] for _p in ("braki", "niedostepny", "sedzia_sh", "p_start", "krycie")
               if isinstance(b.get(_p), dict)},
            # WKŁAD KAŻDEJ ZALEŻNOŚCI, ZAMROŻONY PRZY PUBLIKACJI (2026-08-07).
            #
            # Do dziś księga zapisywała sam WYNIK rachunku (`p_model`), więc po
            # rozliczeniu dało się powiedzieć tylko „przeszacowaliśmy o 12 pp" —
            # nigdy „bo czynnik rywala był za mocny". Uczenie mogło więc
            # przesunąć całą prognozę naraz i nic ponadto: pięć mnożników
            # (rywal, sędzia, dom/wyjazd, tempo, matchup) jest wpisanych ręcznie
            # i ŻADEN nigdy nie został porównany z wynikiem.
            #
            # Ten stempel to brakujące ogniwo sprzężenia zwrotnego: mając przy
            # każdym rozliczonym typie wkład poszczególnych czynników, da się
            # policzyć, który z nich systematycznie pcha prognozę w złą stronę,
            # i stroić je OSOBNO zamiast zgadywać. Pięć liczb na rekord —
            # księga rośnie o ~40 bajtów na typ.
            **({"czynniki": {
                k: round(float(v), 3)
                for k, v in (b.get("czynniki") or {}).items()
                if isinstance(v, (int, float))
            }} if b.get("czynniki") else {}),
            # kategorie typu — do diagnostyki per kategoria (Brier/log-loss)
            "matchup": bool(b.get("matchup")),
            "matchup_styl": bool(b.get("matchup_styl")),
            "rotacja": bool(b.get("rotacja")),
            "wyzsza_linia": bool(b.get("wyzsza_linia")),
            # mocna wyższa linia listy dnia (18.09) — pomiar za ~2 tyg.
            "mocna_linia": bool(b.get("mocna_linia")),
            # PÓŁKA LISTY DNIA (2026-09-21) — osobnym polem, nie tylko
            # w `kolejnosc`: Skuteczność liczy limity per półka
            **({"polka": b["polka"]} if b.get("polka") else {}),
            **({"sila_linii": b["sila_linii"]} if b.get("sila_linii") is not None else {}),
            "pewniak": bool(b.get("pewniak")),
            "miekka_linia": bool(b.get("miekka_linia")),
            # sygnał składu przy publikacji — do kalibracji p_start z rozliczeń
            "xi_sygnal": b.get("xi_sygnal"),
            # rotacja (2026-09-14): „grał w ostatnim meczu drużyny" i udział
            # startów względem JEJ meczów — do pomiaru zwrotów per szczebel
            "gral_w_ostatnim": b.get("gral_w_ostatnim"),
            "udzial_startow": b.get("udzial_startow"),
            # POMIAR PROGÓW: typ odrzucony tuż przy progu (betting.NEAR_*) —
            # rozlicza się w tle, POZA kalibracją/skutecznością/UI; diagnostyka
            # porównuje jego hit-rate z przepuszczonymi (kategoria
            # odrzucone_pomiar), zanim ktokolwiek ruszy same progi
            "odrzucony": bool(b.get("odrzucony")),
            "odrzucenie_powod": b.get("odrzucenie_powod"),
            # ⚑ POMIAR POKRYCIA (05.11) – znacznik ginął TUTAJ do 08.11 (w księdze
            # 0 rekordów z nim); starsze linie pomiaru rozpoznaje się po
            # kryteriach `build_wc_fast.do_pomiaru_pokrycia` (kurs, pokrycie)
            **({"pomiar_pokrycia": True} if b.get("pomiar_pokrycia") else {}),
            # POZA PUBLIKACJĄ: "kwarantanna_rynku" (rynek trafia poniżej
            # deklaracji) albo "limit_meczu" (nadmiar typów z jednego meczu).
            # Rozlicza się i UCZY kalibrację, ale nie wchodzi do
            # skuteczności/kalendarza/UI — w odróżnieniu od `odrzucony`,
            # który jest też poza kalibracją.
            "poza_publikacja": b.get("poza_publikacja"),
            # STRUMIEŃ: brak = typ modelu. "drabinka" = karta z zakładki
            # Drabinki; `klasa` i `edge` zamrożone przy publikacji, żeby dało
            # się potem sprawdzić, czy klasa „top" faktycznie trafia lepiej
            # niż „solidny" (inaczej progi PROG_KLASY zostaną na zawsze
            # nieweryfikowalnym założeniem)
            **({"zrodlo": b["zrodlo"]} if b.get("zrodlo") else {}),
            **({"klasa": b["klasa"]} if b.get("klasa") else {}),
            **({"edge": b["edge"]} if b.get("edge") is not None else {}),
            # KTÓRY SZCZEBEL DRABINKI (2026-08-13): 1 = ten z nagłówka karty
            # (`hero`), 2 = drugi szczebel, czyli cel polowania. Do dziś księga
            # znała wyłącznie hero, więc zdanie „drugi szczebel bardzo często
            # siada", na którym stoi cała zakładka, nie miało ANI JEDNEGO
            # rozliczenia — a strumień drabinek ma ROI −25%. Bez stempla nie da
            # się rozdzielić wstecz, który poziom karty traci.
            **({"szczebel": int(b["szczebel"])}
               if isinstance(b.get("szczebel"), int) else {}),
            # ⚑⚑ CHARAKTERYSTYKA DRABINKI (2026-08-18) — CZWARTA biała lista
            # na drodze tych pól, po `_charakter_drabinki`, `_STEMPLE_PUBLIKACJI`
            # i `_POLA_LEGA`. Bez niej stempel powstaje i ginie tutaj.
            #
            # Zgłoszenie właściciela: „musimy patrzeć na pokrycia, na
            # charakterystykę i dobierać takie drabinki, które mają sens".
            # Zmierzone 18.08: na 171 rozliczeniach drabinkowych pola
            # `matchup`, `xi_sygnal`, `rotacja`, `pewnosc`, `miekka_linia` były
            # PUSTE w 171 na 171 rekordów — więc pytanie „które drabinki mają
            # sens" było wprost NIEROZSTRZYGALNE, a analiza mogła dotyczyć
            # tylko gołej szansy wobec ceny.
            **{
                _p: b[_p] for _p in (
                    "pokrycie", "pokrycie_traf", "pokrycie_z",
                    "p_bazowe", "korekta",
                    "minuty_sr6", "udzial_startow",
                    "rodzaj_karty", "kategoria_karty", "klasa_karty",
                    "pozycja", "xi", "sito",
                    # obie ceny i miejsce karty (2026-09-15) — patrz
                    # `_charakter_drabinki` w cyklu
                    "kurs_superbet", "kurs_betclic", "rozjazd_pp",
                    "lepsza_cena", "bukmacher_szczebla", "miejsce_karty",
                    # ⚑ STEMPLE SITA (17–18.09) GINĘŁY TU DO 21.09: forma 5,
                    # krótkie występy, wyjątek sita, siła, składniki pakietu
                    # i powód szczebla powstawały w `_charakter_drabinki`
                    # i wypadały na tej liście — w księdze `forma5_traf` był
                    # pusty w 18 z 18 weekendowych kart. „Progi przeliczyć
                    # z księgi" (sito v3) nie miało z czego. Od 21.09 idzie
                    # też `sito_wersja` — Skuteczność rozlicza v4 vs v3.
                    "forma5_traf", "forma5_z", "krotkie_wystepy5",
                    "sito_wyjatek", "sito_wersja", "sila", "p_sila",
                    "wartosc_pakietu", "ocena_modelu", "sila_skladniki",
                    "powod_szczebla", "rozjazd_iloraz", "ostatni_wystep_min",
                    # półka listy dnia (2026-09-21) — patrz `_polki_strumienia`
                    "polka",
                ) if b.get(_p) is not None
            },
            "opublikowano_ts": int(time.time()),
            # WERSJE ZAMROŻONE PRZY TYPIE (2026-08-01) — model / kalibracja /
            # polityka selekcji / dane. Bez tego każdy pomiar na tym logu
            # miesza epoki i wychodzą z niego wnioski, które trzeba odwoływać
            # (zdarzyło się dwa razy w tygodniu — patrz betting.WERSJA_*).
            # Historia typów NIE jest przepisywana wstecz: rekord bez pola
            # znaczy „sprzed wersjonowania" i tak ma zostać.
            "wersje": betting.wersje_publikacji(),
            # CZAS ODCZYTU KURSU — osobno od czasu publikacji. Kurs bywa
            # czytany raz na cykl i użyty do kilku typów, a typ wznowiony
            # niesie cenę sprzed godzin; bez tego pola nie da się zmierzyć,
            # jak stara była cena, którą pokazaliśmy (punkt 10 z listy usera:
            # wskaźnik świeżości).
            "kurs_ts": b.get("kurs_ts") or int(time.time()),
            # TRYB PODATKOWY ZAMROŻONY PRZY TYPIE (2026-07-31). Bez tego pola
            # `_zwrot_typu` zawsze czytałby None i rozliczał wszystko jako
            # „standard" — czyli zamrożenie trybu byłoby pozorne, a przyszły
            # typ z oferty „bez podatku" policzyłby się źle. Kurs i p_model są
            # zamrażane z tego samego powodu: rekord ma pamiętać, w czym był
            # liczony, a nie zależeć od dzisiejszej konfiguracji.
            "tryb_podatku": b.get("tryb_podatku")
                            or betting.tryb_podatku(b.get("bukmacher")),
            "wynik": None, "faktyczna": None,
        }


KOPIA_LOGU_KLUCZ = "typy_log_kopia"
KOPIA_LOGU_CO_S = 24 * 3600


def _kopia_zapasowa_logu(log: dict, now: int) -> None:
    """Raz na dobę odkładamy migawkę księgi typów pod osobny klucz.

    Bezpieczniki przy zapisie bronią przed skasowaniem historii przez własny
    kod, ale nie przed pomyłką po stronie bazy ani ręcznym błędem. Doba to
    kompromis: kopia kosztuje jeden zapis dziennie, a najgorszy przypadek to
    utrata jednego dnia rozliczeń zamiast wszystkiego.
    """
    kopia, ok = supa.get_key_ok(KOPIA_LOGU_KLUCZ)
    if not ok:
        return
    if kopia and now - int((kopia or {}).get("ts") or 0) < KOPIA_LOGU_CO_S:
        return
    if supa.put_key(KOPIA_LOGU_KLUCZ, {"ts": now, "log": log}):
        print(f"Kopia zapasowa księgi typów: {len(log)} wpisów")


def _gid_365_z_druzyny(rec: dict, teams: list[str], cache: dict) -> int | None:
    """Zapas dla `_gid_365`: mecz szukany po DRUŻYNIE, nie po rozgrywkach.

    `/games/results?competitions=` oddaje wyłącznie ostatnią kolejkę, więc
    mecz sprzed dwóch kolejek znika z puli i typ czeka na dane, których już
    nikt nie znajdzie. `/games/results?competitors=` jako jedyny sięga w głąb
    sezonu (patrz `scores365.recent_finished_games_z_rozgrywkami`).

    BEZPIECZEŃSTWO. Nie zgadujemy tu nazw meczu: bierzemy competitorId naszej
    drużyny przez `dopasuj_druzyne` (zbiory słów, wyłącznie dopasowanie
    jednoznaczne), a potem pytamy o mecze TEJ drużyny. Cokolwiek wróci w oknie
    ±3 h wokół naszego gwizdka, jest meczem tej drużyny o tej porze — jedna
    drużyna nie gra dwóch meczów naraz.

    DWA BEZPIECZNIKI KOSZTU, bo mapa nazw to ~34 zapytania, a nieudane `_get`
    śpi 2 s i 4 s przed poddaniem się (czyli przy padniętym źródle ta jedna
    linijka potrafi kosztować przebieg trzy minuty):

      * tylko RYNKI DRUŻYNOWE — typ zawodniczy z ligi spoza zakresu (MLS,
        Meksyk, Szkocja) rozlicza się z trendów statshub i gid nie jest mu
        do niczego potrzebny; bez tego warunku te typy ciągnęłyby budowę mapy
        w KAŻDYM przebiegu co 20 minut, do skutku, którego nigdy nie będzie,
      * tylko mecze starsze niż `OKNO_SWIEZOSCI_365_S` — świeżo zakończonego
        meczu źródło jeszcze nie opublikowało i to normalne, nie awaria.
    """
    if not str(rec.get("rynek_kod") or "").startswith(
        betting.PRZEDROSTKI_DRUZYNOWE
    ):
        return None
    if int(time.time()) - int(rec.get("kickoff_ts") or 0) < OKNO_SWIEZOSCI_365_S:
        return None
    if "_mapa_druzyn" not in cache:
        try:
            cache["_mapa_druzyn"] = scores365.competitor_ids_z_rozgrywek(
                rozgrywki.comp365_druzynowe()
            )
        except Exception as e:
            # ⚑ TO NIE MOŻE BYĆ CICHE (2026-08-17). Ta mapa jest JEDYNĄ drogą
            # do meczu starszego niż ostatnia kolejka (`/games/results` głębiej
            # nie sięga), więc jej brak oznacza, że wszystkie starsze typy
            # w tym przebiegu nie mają jak się rozliczyć — i po siedmiu dniach
            # znikną jako „zwrot". Pusta mapa siedzi potem w cache do końca
            # przebiegu, więc jedna nieudana próba kosztuje CAŁY cykl.
            # Do 17.08 wyjątek był łykany bez śladu ([[ciche-odrzucenia-zasada]]).
            diagnostyka.cichy("rozliczanie", "mapa_druzyn_365", e)
            cache["_mapa_druzyn"] = {}
    mapa = cache["_mapa_druzyn"]
    if not mapa:
        return None
    for nazwa in teams:
        cid = scores365.dopasuj_druzyne(mapa, nazwa)
        if not cid:
            continue
        if cid not in cache.setdefault("_mecze_druzyny", {}):
            try:
                cache["_mecze_druzyny"][cid] = (
                    scores365.recent_finished_games_z_rozgrywkami(cid, n=12)
                )
            except Exception:
                cache["_mecze_druzyny"][cid] = []
        for gid_k, ts_k, _comp in cache["_mecze_druzyny"][cid]:
            if abs(ts_k - rec["kickoff_ts"]) < 3 * 3600:
                return gid_k
    return None


def _gid_365(rec: dict, cache: dict) -> int | None:
    """Znajdź id zakończonego meczu w 365Scores (cache per mecz).

    Multi-liga: wyniki z rozgrywek ZAKRESU DRUŻYNOWEGO (rozgrywki.comp365)
    plus MŚ (stare typy w logu). Mecze spoza tych rozgrywek (globalne propsy)
    nie mają gid — rozliczają się z banku/feedu trendów statshub.
    Endpoint /games/results per rozgrywki — /games/current ignoruje filtr
    dat i nie zawiera wczorajszych meczów.

    DWA ŹRÓDŁA MECZU, TRZY STOPNIE DOPASOWANIA (przebudowa 2026-08-02).
    Poprzednia wersja porównywała nazwy jak NAPISY (`{home, away} == {...}`)
    i przez to nie znajdowała meczów, których statystyki leżały u źródła
    gotowe: 45 typów w pięciu meczach jednego weekendu, wcześniej 115 typów
    zamkniętych jako „brak danych źródła". Nazwy różniły się o sufiks („FK"),
    o ukośnik („Bodø/Glimt" vs „Bodo Glimt”) albo o jedną literę („Aalesunds”
    vs „Aalesund”).

      1. napis w napis — najtańsze, zostaje jako pierwsze podejście,
      2. `scores365.ta_sama_druzyna` w oknie ±3 h wokół gwizdka, OBIE strony
         i wymóg JEDNOZNACZNOŚCI (dokładnie jeden mecz w oknie pasuje),
     2b. JEDNA strona ostro (po tej samej roli) + wspólny człon drugiej,
         dalej w oknie ±3 h i dalej z wymogiem jednoznaczności — bo „RB
         Bragantino" i „Red Bull Bragantino" to ten sam klub, a zbiory słów
         tego nie widzą (2026-08-17: 66 typów w jednym meczu Brasileirão),
      3. endpoint PER DRUŻYNA — jako jedyny sięga w głąb sezonu; ten per
         rozgrywki oddaje wyłącznie ostatnią kolejkę, więc mecz sprzed dwóch
         kolejek przestawał istnieć i typ czekał na dane, których nikt już
         nie miał skąd wziąć.

    Stopień 2 NIE używa `resolve_team_key` (max wspólnych słów): przy szukaniu
    wśród setek meczów wskazałby „Deportivo Recoleta" dla „Deportivo Riestra".
    Tamta reguła jest bezpieczna dopiero, gdy mecz jest już znany.
    """
    mid = rec["mecz_id"]
    if mid in cache:
        return cache[mid]
    teams = [t.strip() for t in str(rec["mecz"]).replace("—", "–").split("–")]
    if len(teams) != 2:
        cache[mid] = None
        return None
    home, away = rotowire._norm(teams[0]), rotowire._norm(teams[1])
    if "_wyniki" not in cache:
        wyniki: list[dict] = []
        for c in [None] + rozgrywki.comp365_druzynowe():
            try:
                wyniki += (
                    scores365.finished_games_by_competition(c)
                    if c else scores365.finished_games_by_competition()
                )
            except Exception as e:
                # bez id meczu w 365 typ NIE MA JAK się rozliczyć — po siedmiu
                # dniach idzie na „zwrot", czyli znika z wyniku bez śladu
                diagnostyka.cichy("rozliczanie", "szukanie_meczu_365", e)
                continue
        cache["_wyniki"] = wyniki
    gid = None
    # ⚑ STOPIEŃ 1 TEŻ W OKNIE CZASU (2026-09-17). Do tej pory porównywał sam
    # ZBIÓR nazw, bez godziny i bez ról. W dwumeczu pucharowym pierwszy mecz
    # (Palmeiras – LDU, 10.09) leży jeszcze w wynikach i pasuje do rewanżu
    # (LDU – Palmeiras, 17.09) co do nazw — rozliczenie wzięło statystyki
    # sprzed tygodnia: Gómez „90 min, 2 strzały", choć w rewanżu nie grał;
    # ~80 typów z meczu (drużynowe też) zamknęło się cudzym wynikiem,
    # nieodwracalnie. Jedna drużyna nie gra dwóch meczów w 3 h, więc okno
    # ±3 h (to samo, co w stopniach 2 i 2b) usuwa dwuznaczność bez straty.
    for g in cache["_wyniki"]:
        if ({g["home"], g["away"]} == {home, away}
                and abs(g["ts"] - rec["kickoff_ts"]) < 3 * 3600):
            gid = g["id"]
            break
    if gid is None:
        # jednoznaczność liczona na CAŁYM oknie, nie „pierwszy z brzegu":
        # dwa mecze „Estudiantes" tego samego wieczoru mają się wykluczyć,
        # a nie rozstrzygnąć kolejnością w liście
        pasujace = {
            g["id"] for g in cache["_wyniki"]
            if abs(g["ts"] - rec["kickoff_ts"]) < 3 * 3600
            and scores365.ta_sama_druzyna(g["home"], home)
            and scores365.ta_sama_druzyna(g["away"], away)
        }
        if len(pasujace) == 1:
            gid = next(iter(pasujace))
    if gid is None:
        # ⚑ STOPIEŃ 2b: JEDNA STRONA OSTRO, DRUGA NA POTWIERDZENIE (2026-08-17).
        # Athletico – Red Bull Bragantino (Brasileirão): 66 typów wisiało po
        # gwizdku, choć mecz LEŻAŁ W PULI. Gospodarz pasował („athletico" ⊆
        # „athletico paranaense"), ale gość już nie — u źródła „RB Bragantino",
        # u nas „Red Bull Bragantino", a to ani równe, ani zawierające się
        # zbiory słów. Stopień 2 wymaga OBU stron naraz, więc cały mecz przepadał.
        #
        # Trzy warunki naraz, każdy potrzebny:
        #   * jedna strona dopasowana OSTRO (`ta_sama_druzyna`) i po TEJ SAMEJ
        #     roli — gospodarz z gospodarzem, gość z gościem (kolejność mamy
        #     z nazwy meczu). Bez roli „Estudiantes" trafiałoby w cudzy mecz,
        #   * druga strona ma wspólny człon nazwy — słabo, ale niepusto,
        #   * JEDNOZNACZNOŚĆ na całym oknie ±3 h, jak wyżej.
        #
        # Bezpieczeństwo stoi na tej samej zasadzie co `_gid_365_z_druzyny`:
        # jedna drużyna nie gra dwóch meczów naraz, więc drużyna + godzina
        # identyfikują mecz. Wspólny człon drugiej strony jest asekuracją na
        # wypadek nazwy jednoczłonowej („Athletico", „Santos").
        pasujace = {
            g["id"] for g in cache["_wyniki"]
            if abs(g["ts"] - rec["kickoff_ts"]) < 3 * 3600
            and (
                (scores365.ta_sama_druzyna(g["home"], home)
                 and scores365.maja_wspolny_czlon(g["away"], away))
                or (scores365.ta_sama_druzyna(g["away"], away)
                    and scores365.maja_wspolny_czlon(g["home"], home))
            )
        }
        if len(pasujace) == 1:
            gid = next(iter(pasujace))
    if gid is None:
        gid = _gid_365_z_druzyny(rec, teams, cache)
    cache[mid] = gid
    return gid


def _dolej_swieze_trendy(log: dict, lib: dict, now: int) -> None:
    """Multi-liga: dolej do banku (IN-MEMORY) trendy rozegranych meczów
    z nierozliczonych typów zawodniczych.

    mecz_id w logu to event id statshub, a props/player-trends dla
    ROZEGRANEGO meczu zwraca historię z tym meczem w recentGames — jeden
    batchowy request rozlicza strzały/celne/faule/odbiory w KAŻDEJ lidze
    świata, także tam, gdzie 365Scores nie zna rozgrywek (brak comp365).
    Nie zapisujemy trend_lib (to robi cykl budowy) — dolewka żyje tylko
    na czas tego rozliczenia.
    """
    mids = sorted({
        r["mecz_id"] for r in log.values()
        if not r.get("wynik")
        and str(r.get("podmiot_typ", "zawodnik")) == "zawodnik"
        and MECZ_KONIEC_PO_S < now - r["kickoff_ts"] < OKNO_DOLEWKI_TRENDOW_S
        and r.get("mecz_id")
    })
    if not mids:
        return
    try:
        trendy = statshub.fetch_event_trends(mids[:60])
    except Exception:
        return
    n_dolane = 0
    for t in trendy:
        key = f"{t.player_id}:{t.market_code}"
        prev = lib.get(key)
        ts_new = t.timestamps[0] if t.timestamps else 0
        ts_old = (prev.get("timestamps") or [0])[0] if prev else -1
        if ts_new >= ts_old:
            lib[key] = {
                "timestamps": list(t.timestamps),
                "counts": list(t.counts),
                "minutes": list(t.minutes),
            }
            n_dolane += 1
    if n_dolane:
        print(f"Rozliczanie: dolano świeże trendy {len(mids[:60])} meczów "
              f"({n_dolane} rekordów) do rozliczeń spoza 365")


def _minuty_z_banku(rec: dict, lib: dict) -> float | None:
    """Minuty zawodnika w rozliczanym meczu (z banku trendów, rynek shots)."""
    t = lib.get(f"{rec['podmiot_id']}:shots")
    if not t:
        return None
    for i, ts in enumerate(t.get("timestamps", [])):
        if abs(ts - rec["kickoff_ts"]) < OKNO_PAROWANIA_S:
            mins = t.get("minutes", [])
            return float(mins[i]) if i < len(mins) else None
    return None


def _wartosc_z_banku(rec: dict, lib: dict) -> float | None:
    t = lib.get(f"{rec['podmiot_id']}:{rec['rynek_kod']}")
    if not t:
        return None
    for i, ts in enumerate(t.get("timestamps", [])):
        if abs(ts - rec["kickoff_ts"]) < OKNO_PAROWANIA_S:
            cnts = t.get("counts", [])
            return float(cnts[i]) if i < len(cnts) else None
    return None


def _wartosc_zmiennika(
    nazwisko_norm: str, mk: str, gid: int | None, staty: dict | None,
    lib: dict, rec: dict,
) -> float | None:
    """Statystyka zmiennika w rozliczanym meczu (cały jego czas gry jest
    z definicji PO wejściu, więc pełnomeczowa wartość = wkład po zmianie)."""
    if mk in MARKETY_365 and gid is not None:
        try:
            gra = scores365.game_player_shots(gid)
        except Exception:
            gra = None
        if gra is not None:
            skey = scores365.resolve_player_key(set(gra), nazwisko_norm)
            if skey:
                return float(gra[skey].get(MARKETY_365[mk], 0))
            return 0.0  # wszedł, a nie ma go w mapie strzałów = 0 zdarzeń
    if (
        mk in MARKETY_365_STATY and staty
        and gid is not None and not scores365.after_extra_time(gid)
    ):
        skey = scores365.resolve_player_key(set(staty), nazwisko_norm)
        if skey:
            w = staty[skey].get(mk)
            if w is not None:
                return float(w)
    # bank trendów (jedyne źródło odbiorów) — zmiennika szukamy po nazwisku,
    # bo nie znamy jego statshubowego id
    kandydaci = {
        rotowire._norm(str(t.get("player_name", ""))): t
        for t in lib.values()
        if t.get("market_code") == mk
    }
    tkey = scores365.resolve_player_key(set(kandydaci), nazwisko_norm)
    if tkey:
        t = kandydaci[tkey]
        for i, ts in enumerate(t.get("timestamps", [])):
            if abs(ts - rec["kickoff_ts"]) < OKNO_PAROWANIA_S:
                cnts = t.get("counts", [])
                return float(cnts[i]) if i < len(cnts) else None
    return None


def _superzmiana_statshub(
    rec: dict, wartosc: float | None, perf_ctx: tuple | None,
) -> tuple[float, str] | None:
    """Superzmiana w meczu BEZ 365 — z historii statshub po numerach.

    ⚑ DODANE 2026-09-30 (właściciel: „jak schodzi w trakcie meczu i wchodzi
    zmiennik, to jest superzmiana"). Dotąd superzmiana działała wyłącznie na
    danych 365 (`gid is None` → nie dotyczy), więc w reprezentacjach i ligach
    bez 365 typ, który uratował zmiennik, szedł jako przegrany: od 14.09 49
    takich typów, 6 z nich wygranych (Nusa i Pedro Neto — Norwegia–Portugalia,
    Screciu — Rumunia–Bośnia, Buurmeester — Leganés–Castellón).
    W statshub `substitutedIn` w wierszu zawodnika to numer zmiennika, który
    za niego wszedł (sprawdzone 30.09 na składzie Węgry–Ukraina).
    """
    wlasne = statshub.wlasne_zrodlo()
    # rynki z mapy strzałów (zza pola, głową) – tylko na własnym źródle, które
    # ma je per zawodnik w meczu (statshub ich w historii nie rozbijał)
    pochodny = wlasne is not None and rec.get("rynek_kod") in statshub.SHOTMAP_DERIVED
    if not perf_ctx or (rec.get("rynek_kod") not in pola_perf() and not pochodny):
        return None
    ps, cache_perf, budzet_perf, cache_sh = perf_ctx
    if ps is None:
        ps = _perf_w_meczu(rec, cache_perf, budzet_perf)
    if not ps or ps.get("substitutedOut") is not None:
        return None                     # brak danych albo sam był zmiennikiem
    try:
        zid = int(ps.get("substitutedIn") or 0)
    except (TypeError, ValueError):
        return None
    if zid <= 0:
        return None                     # grał do końca
    ps_z = _perf_w_meczu({"podmiot_id": zid, "mecz_id": rec["mecz_id"]},
                         cache_perf, budzet_perf)
    if pochodny:
        sr = _statshub_wynik(rec["mecz_id"], cache_sh)
        dodatek = (wlasne.rynek_mapy_w_meczu(zid, int(rec["mecz_id"]), rec["rynek_kod"])
                   if sr is not None and not sr["extra_time"] else None)
    else:
        dodatek = _wartosc_z_perf(rec, ps_z, cache_sh)
    if not dodatek:
        return None
    suma = float(wartosc or 0.0) + dodatek
    if suma > rec["linia"]:
        return suma, (f"superzmiana: zmiennik (statshub {zid}) dołożył "
                      f"{dodatek:g} po zejściu {rec['podmiot']}")
    return None


def _superzmiana(
    rec: dict, gid: int | None, staty: dict | None, lib: dict,
    wartosc: float | None,
    perf_ctx: tuple | None = None,
) -> tuple[float, str] | None:
    """Superzmiana Superbetu: dolicz statystyki zmiennika, jeśli ratują lega.

    Zwraca (nowa_wartość, powód) tylko gdy suma przebija linię — nigdy nie
    pogarsza wyniku. None = nie dotyczy / brak danych / suma dalej za niska.

    `perf_ctx` = (wiersz_zawodnika | None, cache_perf, budzet_perf, cache_sh)
    — ścieżka statshub dla meczów bez 365 (patrz `_superzmiana_statshub`).
    """
    if (
        rec.get("strona") != "powyzej"
        or rec.get("rynek_kod") not in SUPERZMIANA_RYNKI
        or "superbet" not in str(rec.get("bukmacher") or "").lower()
    ):
        return None
    if gid is None:
        return _superzmiana_statshub(rec, wartosc, perf_ctx)
    try:
        subs = scores365.game_substitutions(gid)
    except Exception as e:
        diagnostyka.cichy("rozliczanie", "zmiany_w_meczu", e)
        return None
    klucz = scores365.resolve_player_key(set(subs), str(rec["podmiot"]))
    if not klucz:
        return None  # grał do końca albo brak danych o zmianie
    zmiennik = subs[klucz]["wszedl"]
    dodatek = _wartosc_zmiennika(
        zmiennik, rec["rynek_kod"], gid, staty, lib, rec
    )
    if not dodatek:
        return None
    suma = float(wartosc or 0.0) + dodatek
    if suma > rec["linia"]:
        return suma, (
            f"superzmiana: {zmiennik} dołożył {dodatek:g} po wejściu "
            f"za {rec['podmiot']} ({subs[klucz]['minuta']:.0f}')"
        )
    return None


MIN_N_KALIBRACJI = 25          # od tylu rozliczonych typów na rynek korygujemy
BIAS_CAP = (0.85, 1.15)        # (stary format mnożnikowy — compute_bias/raport)
# kalibracja w PRZESTRZENI LOGITÓW: p' = sigmoid(logit(p) + b) — mnożnik
# psuł ogony (p=95% ściągał za mocno, p=50% za słabo); delta logitowa
# koryguje równomiernie. Cap w dół poszerzony do −0.80 (2026-07-19): zmierzone
# błędy realnych rynków wymagały delty −0.58 (shots) i −1.1 (fouls_committed),
# a cap −0.40 ucinał korektę w połowie — model NIE MÓGŁ się skalibrować mimo
# danych. Przed przestrzeleniem chroni shrinkage (waga n/(n+25)), nie cap.
#
# ⚑ GÓRNA GRANICA SYMETRYZOWANA 0.40 -> 0.80 (2026-08-11), z tego samego
# powodu i tym samym argumentem co dolna półtora miesiąca wcześniej.
#
# Asymetria była pozostałością po czasach, gdy KAŻDA zmierzona korekta szła
# w dół — dolną poszerzono pod realne pomiary, górnej nikt nie ruszał, bo nic
# w nią nie uderzało. Po naprawie orientacji kalibracji
# (`w_orientacji_over`) delty rynków drużynowych zmieniły znak na dodatni
# i cap zaczął ucinać dokładnie tam, gdzie błąd jest największy. Zmierzone
# tego dnia na migawce księgi — pomiar kontra to, co przechodziło:
#
#     team_corners  +0,909  ucinane do +0,40   (n=554)
#     team_shots    +0,844  ucinane do +0,40   (n= 74)
#     team_cards    +0,579  ucinane do +0,40   (n=121)
#     team_goals    +0,360  mieściło się
#
# Cztery rynki na progu i 19 delt na capie (wobec 10 przed naprawą) — to nie
# jest bezpiecznik chroniący przed szumem, tylko systematyczne publikowanie
# połowy zmierzonej korekty. Przed przestrzeleniem przy chudej próbie dalej
# chroni shrinkage n/(n+25), a te rynki mają setki rozliczeń.
BIAS_CAP_LOGIT = (-0.80, 0.80)
# sugestie STS (bez kursu, bez bezpieczników rynkowych) kalibrują się OSOBNO
# i mylą się dużo mocniej niż typy z kursem — cap w dół musi być szerszy
SUGESTIA_BIAS_CAP_LOGIT = (-1.0, 0.40)
# kalibracja PRZEDZIAŁOWA: bias liczony osobno per przedział szansy (model
# może przeszacowywać longshoty, a pewniaki mieć dobrze)
# przedział 0.70-1.01 sklejał dobrze skalibrowane 0.75-0.85 (hit ~ p) z
# przeszacowanym 0.85+ (hit 70% vs p 89%) — korekta się uśredniała; osobny
# bin góry pozwala kalibracji dociskać tam, gdzie faktycznie przeszacowuje
BIAS_PRZEDZIALY = [(0.0, 0.55), (0.55, 0.70), (0.70, 0.85), (0.85, 1.01)]
MIN_N_PRZEDZIAL = 15

# ⚑⚑⚑ PRIOR PRZEDZIAŁU: ZERO, NIE WARTOŚĆ RYNKU (2026-08-12).
#
# Do 12.08 przedział bez własnej próby dostawał `g` — bias całego rynku — a
# przedział z próbą był do `g` ŚCIĄGANY. Brzmi to jak zwykły shrinkage i przy
# równomiernym materiale nim jest. Nasz materiał równomierny nie jest.
#
# `g` liczy się PO OBSERWACJACH, a te siedzą prawie wyłącznie w jednym
# przedziale: do 11.08 produkt typował „poniżej" (83% rozliczeń), więc `p_over`
# tych rekordów było NISKIE. Zmierzone na księdze 12.08:
#
#   team_corners   p_over 0,00-0,55  n=513   model ZANIŻA o +16,1 pp
#                  p_over 0,70-0,85  n= 27   model ZAWYŻA o -22,6 pp
#                  p_over 0,85-1,01  n= 14   model ZAWYŻA o -17,2 pp
#
# Błąd ZMIENIA ZNAK wzdłuż skali, a 86% obserwacji jest po jednej jej stronie.
# `g` = +0,80 (górny cap) było więc wartością przedziału niskiego, wpisywaną
# w przedziały wysokie — te same, w których model zawyża. Po naprawie znaku
# (11.08) produkt przeskoczył na stronę „powyżej", czyli DOKŁADNIE w te
# przedziały: 89% rozliczeń V2 stoi w `p_over` ≥ 0,55.
#
# To ta sama rodzina błędu co odwrócony znak: liczba zmierzona w jednym
# reżimie stosowana w przeciwnym.
#
# ZMIERZONE OUT-OF-SAMPLE (mapa uczona tylko na V1, sprawdzona na 100
# rozliczeniach V2 z 11-12.08, w skali `p_over`):
#
#   prior = wartość rynku (dawniej)   Brier 0,2774   log-loss 0,7632   -24,1 pp
#   prior = 0 (dziś)                  Brier 0,2625   log-loss 0,7192   -18,9 pp
#
# Sprawdzone i ODRZUCONE warianty (gorsze albo bez różnicy): wartość z
# najbliższego zmierzonego przedziału (Brier +0,8%), prior jako średnia PO
# przedziałach zamiast po obserwacjach (+0,7%), zerowanie wyłącznie
# przedziałów bez próby (-0,6%, bo nie rusza tych ŚCIĄGANYCH do `g`).
#
# UCZCIWIE: to zmniejsza szkodę, nie leczy. Luka -18,9 pp zostaje, więc główna
# przyczyna przeszacowania leży poza kalibracją.
#
# Przedział z próbą dostaje `k * własny bias`, gdzie k = n/(n+MIN_N_PRZEDZIAL)
# — przy chudej próbie korekta jest przytłumiona, przy grubej pełna. Ochrona
# przed szumem została, zniknęło tylko przenoszenie liczby między reżimami.

# SKĄD SIĘ WZIĘŁA LICZBA W PRZEDZIALE (2026-08-05).
#
# Raport pokazywał cztery liczby w rzędzie i wyglądało to jak cztery pomiary,
# choć trzy z nich były jedną liczbą powtórzoną. Zmierzone tego dnia: na
# 12 rynków tylko trzy miały jakikolwiek przedział policzony z własnych danych.
#
# UWAGA: zdanie „przedział bez próby dostaje wartość rynku i to jest poprawne,
# bo lepiej korygować przybliżeniem niż nie korygować wcale" stało tu do
# 12.08 i było BŁĘDNE — przybliżenie brało się z przedziału o przeciwnym
# znaku błędu. Powód i pomiar: PRIOR PRZEDZIAŁU wyżej. Etykiety zostają, bo
# dopiero dzięki nim dało się to policzyć.
#
# Etykieta jedzie OBOK `bins`, w osobnym polu, a nie jako czwarty element
# przedziału — `[lo, hi, b]` jest rozpakowywane krotką w sześciu miejscach
# (engine, betting, cykl), więc poszerzenie wiersza wywaliłoby je wszystkie.
# Kto etykiety nie zna, po prostu ich nie widzi.
ZRODLO_WLASNA = "wlasna"          # przedział miał swoją próbę
ZRODLO_GLOBALNA = "globalna"      # za mało danych, wpisana wartość rynku
ZRODLO_OBCA_EPOKA = "obca_epoka"  # połowa korekty z poprzedniego produktu
ZRODLO_BEZ_PROBY = "bez_proby"    # za mało danych i nie zgadujemy — patrz niżej
# WAŻENIE ŚWIEŻOŚCI kalibracji: rozliczenie sprzed 14 dni waży połowę
# najnowszego (półokres). Warunki gry zmieniają się (faza grupowa vs
# pucharowa, klub vs turniej) — bez wygaszania stara prawda przykrywa nową
# i korekta reaguje z tygodniowym opóźnieniem. Punktem "teraz" jest
# najnowsze rozliczenie w logu (nie zegar) — przerwa w cyklach nie
# wyzerowuje kalibracji.
KALIBRACJA_POLOWICZNY_DNI = 14.0
# pokrewne rynki dzielą błąd modelu (shots i sot mylą się razem) — shrinkage
# rodzinny: rynek z małą próbą jest ściągany do biasu swojej rodziny;
# mapa wspólna z kuponami (dywersyfikacja) — mieszka w model/betting.py
RODZINY_RYNKOW = betting.RODZINY_RYNKOW


def _bias_surowy(grp: list[dict]) -> float:
    """(trafienia + 2) / (suma zamrożonych p_model + 2): >1 = model
    niedoszacowuje, <1 = przeszacowuje (pseudozliczenia +2 stabilizują)."""
    traf = sum(1 for r in grp if r["wynik"] == "wygrany")
    return (traf + 2.0) / (sum(r["p_model"] for r in grp) + 2.0)


def _cap_bias(b: float, cap: tuple[float, float] = BIAS_CAP) -> float:
    return round(max(cap[0], min(cap[1], b)), 3)


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1.0 - 1e-6)
    return math.log(p / (1.0 - p))


def _bias_logit(grp: list[dict], wagi: list[float] | None = None) -> float:
    """Delta logitowa b: rozwiązanie Σ w·sigmoid(logit(p_i)+b) = Σ w·trafienia.

    Pseudozliczenia stabilizujące jak w _bias_surowy: dwie wirtualne
    obserwacje p=0.5 (jedna trafiona, jedna nie, waga 1). Opcjonalne wagi =
    ważenie świeżości. Bisekcja — bez zależności.
    """
    ps = [min(max(float(r["p_model"]), 1e-6), 1 - 1e-6) for r in grp]
    w = list(wagi) if wagi is not None else [1.0] * len(grp)
    traf = sum(wi for r, wi in zip(grp, w) if r["wynik"] == "wygrany") + 1.0
    ps += [0.5, 0.5]
    w += [1.0, 1.0]

    def f(b: float) -> float:
        return sum(
            wi / (1.0 + math.exp(-(_logit(p) + b))) for p, wi in zip(ps, w)
        ) - traf

    lo, hi = -3.0, 3.0
    if f(lo) > 0:
        return lo
    if f(hi) < 0:
        return hi
    for _ in range(40):
        mid = (lo + hi) / 2.0
        if f(mid) > 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2.0


def w_orientacji_over(grp: list[dict]) -> list[dict]:
    """Rekordy sprowadzone do JEDNEJ strony linii: `p_over` i wynik „powyżej".

    ⚑ NAPRAWA ODWRÓCONEGO ZNAKU KALIBRACJI (2026-08-11). To jest najcięższy
    błąd, jaki wyszedł w tym modelu, i mieszkał w nim od początku rynków
    drużynowych.

    KAŻDA delta, którą liczy `compute_bias_full` i `korekta_strumienia`, jest
    nakładana na `p_over` — `engine.apply_bias(bias, pred.p_over(linia))` —
    a „poniżej" powstaje dopiero potem jako `1 − p_over`. Ale UCZONE były na
    `r["p_model"]`, czyli na `p` SAMEGO TYPU: dla „poniżej" to `p_under`.
    Ponieważ 89–97% typów drużynowych to „poniżej", korekta uczyła się prawie
    wyłącznie po jednej stronie skali i lądowała po przeciwnej.

    Zmierzone 2026-08-11 na 1583 rozliczeniach epoki ligowej — delta obecna
    kontra delta w orientacji „powyżej":

        team_corners  n=554  93% poniżej   −0,904  vs  +0,909
        team_goals    n=485  89%           −0,607  vs  +0,360
        team_cards    n=121  97%           −0,552  vs  +0,579
        team_shots    n= 74  82%           −0,831  vs  +0,844
        team_sot      n= 97  96%           −0,336  vs  +0,241

    Siedem rynków na osiem z odwróconym znakiem. Skutek na team_corners dla
    typu „poniżej" z szansą 0,75: obecny kod PODNOSIŁ ją do 0,881, zamiast
    ściągnąć do 0,547 — przy realnej trafialności 60,8% na tym rynku. Warstwa
    lecząca przeszacowanie pogłębiała je o 13 punktów procentowych.

    Stąd rosnąca luka mimo dziewięciu warstw uczenia i stąd `szansa_pokazywana`
    z dodatnią deltą dla drużyn: ona kompensowała bałagan piętro niżej.

    DLA STRUMIENI CAŁKOWICIE „POWYŻEJ" (zawodnicy, drabinki) TA FUNKCJA JEST
    TOŻSAMOŚCIĄ — `p` typu jest tam `p_over`, więc nic nie przestawia. To
    celowe: jedno wywołanie obsługuje wszystkie strumienie, a różnicę robi
    wyłącznie tam, gdzie strony linii są mieszane.

    NIE UŻYWAĆ w `szansa_pokazywana` — tamta delta jest uczona i nakładana na
    `p` WYBRANEGO ZAKŁADU (`urealnij_p(p_model, d)`), więc jej orientacja
    typu jest poprawna. Dwie różne semantyki, dwie różne transformacje.
    """
    out: list[dict] = []
    for r in grp:
        if r.get("strona") != "ponizej":
            out.append(r)
            continue
        p = float(r.get("p_model") or 0.0)
        out.append({
            **r,
            "p_model": 1.0 - p,
            # wynik też się odbija: „poniżej trafione" znaczy „powyżej pudło"
            "wynik": (
                "przegrany" if r.get("wynik") == "wygrany" else "wygrany"
            ),
        })
    return out


def compute_bias(log: dict, min_n: int = MIN_N_KALIBRACJI) -> dict[str, float]:
    """Płaski bias per rynek (stary format) — zachowany dla raportu i testów."""
    log = widok_nauki(log)
    grupy: dict[str, list[dict]] = {}
    for r in log.values():
        if (r.get("wynik") in ("wygrany", "przegrany")
                and not r.get("odrzucony") and _z_modelu(r)):
            grupy.setdefault(r["rynek_kod"], []).append(r)
    return {
        mk: _cap_bias(_bias_surowy(grp))
        for mk, grp in grupy.items()
        if len(grp) >= min_n
    }


def compute_bias_full(
    log: dict,
    min_n: int = MIN_N_KALIBRACJI,
    sugestie: bool = False,
    cap: tuple[float, float] = BIAS_CAP_LOGIT,
    _surowo: bool = False,
) -> dict[str, dict]:
    """Kalibracja przedziałowa z shrinkage: rodzina -> rynek -> przedział.

    Wartości to DELTY LOGITOWE (p' = sigmoid(logit(p) + b)) — równomierna
    korekta w całej skali szans, w przeciwieństwie do mnożnika.
    Trzy poziomy (każdy ściągany do nadrzędnego proporcjonalnie do próby):
      1. rodzina rynków (strzelanie/faule/defensywa) — od min_n rozliczeń,
      2. rynek — bias ściągany do rodziny wagą n/(n+min_n),
      3. przedział szansy — ściągany do biasu rynku wagą n/(n+MIN_N_PRZEDZIAL).

    Zwraca {rynek: {"logit": True, "global": b, "bins": [[lo, hi, b], ...]}}
    — format rozumiany przez engine (stary mnożnikowy dalej wspierany).
    """
    log = widok_nauki(log)
    # sugestie STS trafiają fatalnie względem typów z kursem (inne progi, brak
    # bezpieczników) — mieszanie ich z typami zaniżało bias całych rodzin.
    # Typy POMIAROWE (odrzucone przy progu) też zostają poza kalibracją —
    # nie były publikowane i z definicji łamią któryś bezpiecznik.
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and bool(r.get("sugestia")) == sugestie
        and not r.get("odrzucony")
        # drabinki mają własne p (pokrycie + kontekst), nie p silnika —
        # kalibracja modelu musi je pomijać, inaczej uczy się cudzych błędów
        and _z_modelu(r)
        # mundial to archiwum, nie nauczyciel — patrz `_z_biezacej_epoki`.
        # Na mieszance kalibracja strzałów wychodziła −0,604, na samej lidze
        # −0,144: cztery razy za mocno, i to na rynku, który w lidze trafia
        # co do punktu. `_surowo` = liczymy PODANY zbiór bez filtrowania:
        # tylko dolewka z poprzedniej epoki (`_dolej_z_innej_epoki`).
        and (_surowo or _z_biezacej_epoki(r))
    ]
    # ważenie świeżości względem najnowszego rozliczenia w logu — świeże
    # błędy ważą więcej, stare wygasają (półokres KALIBRACJA_POLOWICZNY_DNI)
    ts_max = max(
        (float(r.get("kickoff_ts") or 0) for r in settled), default=0.0
    )

    def _w(r: dict) -> float:
        dni = max(ts_max - float(r.get("kickoff_ts") or 0), 0.0) / 86400.0
        return 0.5 ** (dni / KALIBRACJA_POLOWICZNY_DNI)

    rodziny: dict[str, list[dict]] = {}
    for r in settled:
        fam = RODZINY_RYNKOW.get(r["rynek_kod"])
        if fam:
            rodziny.setdefault(fam, []).append(r)
    # ⚑ ORIENTACJA „POWYŻEJ" NA KAŻDYM POZIOMIE (rodzina/rynek/przedział) —
    # patrz `w_orientacji_over`. Wagi liczymy z rekordu ORYGINALNEGO: świeżość
    # nie zależy od strony linii, a transformacja kopiuje `kickoff_ts`.
    fam_bias = {
        f: _bias_logit(w_orientacji_over(g), [_w(r) for r in g])
        for f, g in rodziny.items() if len(g) >= min_n
    }
    grupy: dict[str, list[dict]] = {}
    for r in settled:
        grupy.setdefault(r["rynek_kod"], []).append(r)
    out: dict[str, dict] = {}
    for mk, grp in grupy.items():
        fb = fam_bias.get(RODZINY_RYNKOW.get(mk, ""))
        # shrink liczony na EFEKTYWNEJ próbie (suma wag świeżości): stare
        # rozliczenia nie tylko mniej znaczą w biasie, ale i słabiej
        # emancypują rynek od rodziny
        n_eff = sum(_w(r) for r in grp)
        raw = _bias_logit(w_orientacji_over(grp), [_w(r) for r in grp])
        if fb is not None:
            g = fb + (n_eff / (n_eff + min_n)) * (raw - fb)
        elif len(grp) >= min_n:
            g = raw
        else:
            continue  # za mało danych i brak rozliczonej rodziny
        bins = []
        zrodla = []
        for lo, hi in BIAS_PRZEDZIALY:
            # po `p_over`, nie po `p` typu — patrz `_p_over_rekordu`
            bgrp = [r for r in grp if lo <= _p_over_rekordu(r) < hi]
            # ⚑ PRZEDZIAŁ NIE JEST ŚCIĄGANY DO WARTOŚCI RYNKU (2026-08-12) —
            # patrz PRIOR PRZEDZIAŁU niżej przy MIN_N_PRZEDZIAL. Prior zerowy
            # znaczy „nie wiem", a nie „zachowaj się jak najliczniejszy
            # przedział tego rynku".
            bb = 0.0
            zr = ZRODLO_BEZ_PROBY
            if len(bgrp) >= MIN_N_PRZEDZIAL:
                b_eff = sum(_w(r) for r in bgrp)
                k = b_eff / (b_eff + MIN_N_PRZEDZIAL)
                bb = k * _bias_logit(
                    w_orientacji_over(bgrp), [_w(r) for r in bgrp]
                )
                zr = ZRODLO_WLASNA
            bins.append([lo, hi, _cap_bias(bb, cap)])
            zrodla.append(zr)
        out[mk] = {"logit": True, "global": _cap_bias(g, cap),
                   "bins": bins, "zrodla": zrodla}
    if _surowo:
        return out
    return _dolej_z_innej_epoki(out, log, min_n, sugestie, cap)


# ile zostaje z korekty policzonej na INNYM produkcie
KOREKTA_OBCEJ_EPOKI = 0.5


def _dolej_z_innej_epoki(
    out: dict[str, dict], log: dict, min_n: int, sugestie: bool,
    cap: tuple[float, float],
) -> dict[str, dict]:
    """Rynek bez własnej kalibracji dostaje przytłumioną z drugiej epoki.

    PO CO (2026-08-03). Odcięcie mundialu od uczenia było słuszne, ale twardy
    filtr wyrzuca informację zamiast ją ważyć. Dla strzałów to bez znaczenia —
    mają 66 ligowych rozliczeń i własne zdanie. Dla fauli zawodniczych już nie:
    zostały z 15 i 8 rozliczeniami, czyli BEZ kalibracji i bez osłony
    kwarantanny, a w lidze wypadają fatalnie (20% i 25% trafień przy deklaracji
    44% i 64%).

    Obie epoki wskazują ten sam KIERUNEK (mundial: 45% przy deklaracji 72%),
    różnią się siłą — stąd połowa, a nie pełna kara. To jest przyznanie się do
    niewiedzy, nie pomiar.

    WYGASA SAM: gdy rynek uzbiera własne ligowe rozliczenia, wchodzi normalną
    ścieżką i ta dolewka przestaje go dotyczyć. Nikt nie musi o niej pamiętać.
    """
    obce = [r for r in log.values() if not _z_biezacej_epoki(r)]
    if not obce:
        return out
    zapas = compute_bias_full(
        {i: r for i, r in enumerate(obce)}, min_n, sugestie, cap, _surowo=True,
    )
    dolane = []
    for mk, wpis in zapas.items():
        if mk in out:
            continue                       # własne dane zawsze wygrywają
        # DOLEWKA JEST JEDNĄ LICZBĄ NA RYNEK, nie czterema (doprecyzowane
        # 12.08 przy zmianie priora przedziału). Wcześniej wychodziło to samo
        # ubocznie — przedział bez próby dostawał `global`, więc kopiowanie
        # `bins` kopiowało tę samą liczbę. Odkąd pusty przedział zostaje
        # zerem, kopiowanie `bins` skasowałoby dolewkę dla rynków, które
        # dostały ją właśnie dlatego, że własnych rozliczeń NIE MAJĄ
        # (faule, przechwyty, strzały głową). Bierzemy więc wprost `global`:
        # przyznanie się do niewiedzy nie ma przedziałów.
        _dol = _cap_bias(wpis["global"] * KOREKTA_OBCEJ_EPOKI, cap)
        out[mk] = {
            "logit": True,
            "global": _dol,
            "bins": [[lo, hi, _dol] for lo, hi, _ in wpis["bins"]],
            # cała dolewka to przyznanie się do niewiedzy, więc żaden z jej
            # przedziałów nie jest pomiarem w TEJ epoce — nawet ten, który
            # w poprzedniej miał własną próbę
            "zrodla": [ZRODLO_OBCA_EPOKA] * len(wpis["bins"]),
        }
        dolane.append(mk)
    if dolane:
        print(f"Kalibracja: {len(dolane)} rynków bez własnych rozliczeń "
              f"w tej epoce jedzie na połowie korekty z poprzedniej "
              f"({', '.join(sorted(dolane)[:6])})")
    return out


# KWARANTANNA RYNKU: rynek, który w oknie ostatnich rozliczeń TRACI PIENIĄDZE,
# wypada z PUBLIKACJI (pewniaki, pula kuponów), ale dalej jest scorowany
# i logowany (poza_publikacja="kwarantanna_rynku") — kalibracja mierzy go nadal
# i rynek wraca sam, gdy okno rozliczeń się poprawi.
#
# KRYTERIUM TO ROI, NIE KALIBRACJA. Wcześniej bramą był bias (trafienia vs
# deklaracja) — mierzyliśmy jedno, a karaliśmy czym innym: rynek źle
# skalibrowany bywa dochodowy (wysokie kursy niosą pudła) i odwrotnie, rynek
# trafiający zgodnie z deklaracją potrafi tracić przy kursach poniżej fair.
# Skoro karą jest zdjęcie z publikacji, mierzyć trzeba to, co publikacja
# realnie kosztuje: zwrot z jednostkowej stawki.
KWARANTANNA_ROI_WEJSCIE = -0.10   # wejście: strata > 10 gr na złotówce stawki
KWARANTANNA_ROI_WYJSCIE = -0.02   # wyjście: dopiero gdy strata prawie znika
KWARANTANNA_MIN_N = 15            # od tylu rozliczonych typów oceniamy rynek
KWARANTANNA_OKNO = 40             # okno kroczące: tylko ostatnie N rozliczeń

# OKNO MUSI OBEJMOWAĆ KILKA DNI MECZOWYCH, NIE TYLKO KILKADZIESIĄT REKORDÓW
# (2026-08-03, zgłoszenie usera: „znowu przestały się generować kupony").
#
# Okna liczone w SZTUKACH powstały, gdy rozliczaliśmy 5-10 typów dziennie —
# czterdzieści rekordów było wtedy „ostatnim tygodniem". Dziś jedna niedziela
# potrafi rozliczyć 41 typów na samym `team_goals`, więc okno po cichu zmieniło
# znaczenie na „wczoraj". Zmierzone tego dnia:
#
#     team_goals   ostatnie 40 (okno):  trafień 38%   ROI −34,5%   <- kwarantanna
#                  ostatnie 120:        trafień 54%   ROI  −1,3%
#                  całość (169):        trafień 58%   ROI  −1,2%
#     dni: 31.07 ROI +26%, 01.08 +42%, 02.08 −44% (n=41), 03.08 +39%
#
# Rynek praktycznie na zero wpadł do kwarantanny za JEDEN zły dzień, a że stoi
# na nim 12 z 20 typów strony, pula kuponów została z jednym legiem i kupony
# przestały powstawać. To dokładnie ten przypadek, przed którym zabezpiecza
# reguła ukrywania rynków („jeden zły dzień nie wystarcza") — tyle że tam
# warunek jest, a tutaj go nie było.
#
# Dla porównania `team_corners` przegrywa w KAŻDYM oknie (−24%, −15%, −14%),
# więc jego kwarantanna zostaje. O to chodzi: reguła ma odróżniać złą passę
# od złego rynku.
KWARANTANNA_MIN_DNI = 5           # tyle różnych dni meczowych minimum


def okno_kroczace(
    rek: list[dict], sztuk: int, min_dni: int = KWARANTANNA_MIN_DNI,
) -> list[dict]:
    """Ostatnie `sztuk` rozliczeń, ale rozszerzone do `min_dni` dni meczowych.

    `rek` musi być posortowane rosnąco po `kickoff_ts`. Gdy historia jest
    krótsza niż `min_dni` dni, zwraca ile ma — brak danych nie jest wyrokiem,
    a od minimalnej próby jest osobny próg (`*_MIN_N`).
    """
    if not rek:
        return []
    i = max(len(rek) - sztuk, 0)
    dni = {dzien_pl(r.get("kickoff_ts") or 0) for r in rek[i:]}
    # SUFIT ROZSZERZANIA. Gdy rynek gra rzadko (albo cała historia zmieściła się
    # w jednym dniu), szukanie pięciu dni cofałoby się przez całą księgę i okno
    # przestałoby być kroczące — a to ono pozwala rynkowi wrócić po poprawie.
    minimum = max(len(rek) - sztuk * 3, 0)
    while i > minimum and len(dni) < min_dni:
        i -= 1
        dni.add(dzien_pl(rek[i].get("kickoff_ts") or 0))
    return rek[i:]
# ile ostatnich rozliczeń oglądamy w poszukiwaniu flagi z poprzedniego cyklu
# (patrz `_byl_w_kwarantannie`)
KWARANTANNA_HISTEREZA_OKNO = 5


def _byl_w_kwarantannie(grp: list[dict]) -> bool:
    """Czy rynek stał w kwarantannie w poprzednim cyklu — odczytane z logu.

    Rynek w kwarantannie oznacza flagą WSZYSTKIE swoje typy, więc wystarczy
    zajrzeć w najświeższe rozliczenia. Patrzymy na kilka ostatnich, a nie na
    jedno, bo typy wystawione po wejściu do kwarantanny rozliczą się dopiero
    za dzień–dwa i przez ten czas najświeższy rekord jest jeszcze sprzed
    wstrzymania.
    """
    return any(
        r.get("poza_publikacja") == "kwarantanna_rynku"
        for r in grp[-KWARANTANNA_HISTEREZA_OKNO:]
    )


def rynki_kwarantanna(log: dict | None = None) -> dict[str, dict]:
    """Rynki chwilowo poza publikacją: ROI flat z okna ostatnich rozliczeń
    poniżej progu, z histerezą (wejście −10%, wyjście −2%) żeby rynek nie
    migotał na granicy. Zwraca {rynek: {roi, n, hit, sr_p, bias}}."""
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and _z_modelu(r)   # kwarantanna dotyczy DEKLARACJI MODELU, nie drabin
        and _nowy_model(r)   # bez starego rachunku (patrz `_nowy_model`)ek
        # bez kursu nie ma ROI — typ jest wtedy niemierzalny tą bramą
        and r.get("kurs") and float(r["kurs"]) > 1.0
        # TRZECIA BLOKADA NA TYM SAMYM RYNKU (2026-08-03). Okno tej kwarantanny
        # sięga wstecz, więc na mieszance epok trzymało `shots` na ROI −14%
        # (hit 55% vs deklaracja 70%) — a to jest obraz MUNDIALU. W lidze ten
        # sam rynek trafia 58% przy deklaracji 58% i ma ROI +9,7%.
        and _z_biezacej_epoki(r)
    ]
    out: dict[str, dict] = {}
    for mk in {r["rynek_kod"] for r in settled}:
        grp = okno_kroczace(sorted(
            (r for r in settled if r["rynek_kod"] == mk),
            key=lambda r: r.get("kickoff_ts") or 0,
        ), KWARANTANNA_OKNO)
        if len(grp) < KWARANTANNA_MIN_N:
            continue
        traf = sum(1 for r in grp if r["wynik"] == "wygrany")
        sr_p = sum(r["p_model"] for r in grp) / len(grp)
        bias = (traf + 2.0) / (sr_p * len(grp) + 2.0)
        # ROI BRUTTO, ŚWIADOMIE (2026-07-31): kwarantanna to BRAMA, a bramy
        # zostają na brutto do czasu pomiaru — inaczej podatek przestawiłby
        # naraz i rachunek, i selekcję, i w rozliczeniach nie dałoby się
        # rozdzielić jednego od drugiego. Progi KWARANTANNA_ROI_* były
        # kalibrowane na brutto; ich przeliczenie to osobna decyzja.
        roi = sum(
            (float(r["kurs"]) - 1.0) if r["wynik"] == "wygrany" else -1.0
            for r in grp
        ) / len(grp)
        if roi < KWARANTANNA_ROI_WEJSCIE:
            wstrzymany = True
        elif roi > KWARANTANNA_ROI_WYJSCIE:
            wstrzymany = False
        else:
            wstrzymany = _byl_w_kwarantannie(grp)   # strefa histerezy: bez ruchu
        if wstrzymany:
            out[mk] = {
                "roi": round(roi, 3), "bias": round(bias, 3), "n": len(grp),
                "hit": round(traf / len(grp), 3), "sr_p": round(sr_p, 3),
            }
    return out


# KWARANTANNA STRONY LINII (2026-07-30). Ta sama mechanika co przy rynkach,
# ale bramą jest STRONA zakładu na danym rynku: „gole drużyny powyżej" osobno
# od „gole drużyny poniżej".
#
# POWÓD — pomiar na 108 rozliczonych typach drużynowych:
#     „powyżej"  mówiliśmy 74%, weszło 59%  ROI −15%
#     „poniżej"  mówiliśmy 72%, weszło 69%  ROI  +8%
# Różnica 23 punktów ROI na tym samym rynku. Kwarantanna rynkowa tego nie
# widziała, bo miesza obie strony w jeden licznik i wychodzi jej średnia —
# rynek albo wypada cały (razem z dobrą stroną), albo zostaje cały (razem
# ze złą). Żadna z tych dwóch odpowiedzi nie jest prawdziwa.
#
# Świadomie NIE wpisujemy na sztywno „gramy tylko poniżej": 108 rozliczeń to
# za mało na taką decyzję, a mechanizm z histerezą sam to wybierze z danych
# i sam odkręci, gdy strona się poprawi.
STRONA_MIN_N = 15
STRONA_OKNO = 50


def _byla_wstrzymana_strona(grp: list[dict]) -> bool:
    return any(
        r.get("poza_publikacja") == "kwarantanna_strony"
        for r in grp[-KWARANTANNA_HISTEREZA_OKNO:]
    )


def _grupy_stron(log: dict | None = None) -> dict[tuple[str, str], list[dict]]:
    """Rozliczenia w podziale na (rynek, strona) — jedna próba dla obu bram.

    `strony_kwarantanna` orzeka z niej, kogo wstrzymać, a `strony_ocenione`
    — o kim w ogóle miała prawo orzec. Muszą liczyć z TEJ SAMEJ próby,
    inaczej strona mogłaby jednocześnie „mieć własny werdykt" i nie mieć go.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and _z_modelu(r) and _nowy_model(r)
        and r.get("kurs") and float(r["kurs"]) > 1.0
        # STRONY, KTORE ZNAMY: linia ma dwie („powyzej"/„ponizej"), a rynek
        # „kto wiecej" — dwie druzynowe („gospodarz"/„gosc"). Bez dopisania
        # tych drugich nowy rynek wchodzilby BEZ zabezpieczenia, ktore
        # 2026-07-30 okazalo sie najskuteczniejsze: to ono pokazalo, ze
        # wszystkie tracace strony to „powyzej".
        and r.get("strona") in ("powyzej", "ponizej", *STRONY_WIECEJ)
        # MUNDIAL TO ARCHIWUM, NIE NAUCZYCIEL (dopisane 2026-08-04, zgłoszenie
        # usera). Ta brama była JEDYNYM miejscem w całym pipelinie, które nadal
        # liczyło z mieszanki epok — mają ten filtr kalibracja, kwarantanna
        # rynków, kwarantanna kategorii, korekta strumienia, szansa pokazywana
        # i pomiar wagi rynku. A to ona trzymała 7 z 9 dzisiejszych blokad.
        #
        # Zmierzone: próba 978 rozliczeń, z czego 251 (26%) to mundial. Cztery
        # z siedmiu wstrzymanych stron stały WYŁĄCZNIE na nim:
        #
        #   tackles|powyzej          −18%  20 z 20 rekordów to mundial (liga: 0)
        #   fouls_committed|powyzej  −28%  20 z 22                     (liga: 2)
        #   fouls_won|powyzej        −12%  20 z 24                     (liga: 4)
        #   shots|powyzej            − 5%  24 z 50 -> sama liga −2%, czyli WOLNA
        #
        # `tackles` blokowaliśmy więc na podstawie turnieju, w którym model nie
        # miał historii drużyn ani składów — i ani jednego meczu ligowego.
        # `shots|powyzej` to przy tym jedyny segment, w którym nasza liczba bije
        # cenę bukmachera (`waga_rynku_pomiar`: w*=1,00).
        #
        # Trzy pozostałe blokady (team_goals|powyzej, match_corners|ponizej,
        # team_corners|ponizej) mają ZERO rekordów mundialowych i zostają.
        and _z_biezacej_epoki(r)
    ]
    out: dict[tuple[str, str], list[dict]] = {}
    for mk, strona in {(r["rynek_kod"], r["strona"]) for r in settled}:
        out[(mk, strona)] = okno_kroczace(sorted(
            (r for r in settled
             if r["rynek_kod"] == mk and r["strona"] == strona),
            key=lambda r: r.get("kickoff_ts") or 0,
        ), STRONA_OKNO)
    return out


def strony_ocenione(log: dict | None = None) -> set[str]:
    """Strony z WŁASNYM werdyktem: `{"team_corners:powyzej", ...}`.

    Strona, która ma dość własnych rozliczeń, jest oceniana wyłącznie swoim
    wynikiem — kwarantanna rynku jej nie dotyczy.

    POWÓD (zmierzone 2026-08-04, 727 rozliczeń bieżącej epoki). Kwarantanna
    rynku zamykała rynek W CAŁOŚCI, razem ze stroną, która zarabia:

        team_corners | powyzej   n=34   ROI  +9,4%   trafień 68%
        team_corners | ponizej   n=246  ROI −11,6%   trafień 54%

    Licznik rynku miesza te dwie kolumny i wychodzi mu −16,5%, więc „rożne
    drużyny" stały wstrzymane w komplecie. A strona „powyżej" trzymała się
    w każdym kolejnym oknie czasu (−11,7% → +16,8% → +22,1%) i jest jednym
    z trzech segmentów, w których nasza liczba bije cenę bukmachera
    (`waga_rynku_pomiar`: w*=0,65, Brier 0,2453 wobec 0,2485 z kursu).

    Kwarantanna stron powstała 30.07 dokładnie po to, żeby rynek „nie wypadał
    cały razem z dobrą stroną" — ale rynkowa brama stała PRZED nią i orzekała
    pierwsza, więc drobniejszy pomiar nie miał czego rozstrzygać.

    Strona bez własnej próby (poniżej `STRONA_MIN_N`) dalej podlega rynkowi:
    brak danych nie jest ułaskawieniem.
    """
    return {
        f"{mk}:{strona}"
        for (mk, strona), grp in _grupy_stron(log).items()
        if len(grp) >= STRONA_MIN_N
    }


def strony_kwarantanna(log: dict | None = None) -> dict[str, dict]:
    """Strony linii chwilowo poza publikacją: {"team_goals:powyzej": {...}}.

    ROI z okna ostatnich rozliczeń danej pary (rynek, strona), z tą samą
    histerezą wejścia/wyjścia co kwarantanna rynków.
    """
    out: dict[str, dict] = {}
    for (mk, strona), grp in _grupy_stron(log).items():
        if len(grp) < STRONA_MIN_N:
            continue
        traf = sum(1 for r in grp if r["wynik"] == "wygrany")
        # ROI BRUTTO, ŚWIADOMIE (2026-07-31): kwarantanna to BRAMA, a bramy
        # zostają na brutto do czasu pomiaru — inaczej podatek przestawiłby
        # naraz i rachunek, i selekcję, i w rozliczeniach nie dałoby się
        # rozdzielić jednego od drugiego. Progi KWARANTANNA_ROI_* były
        # kalibrowane na brutto; ich przeliczenie to osobna decyzja.
        roi = sum(
            (float(r["kurs"]) - 1.0) if r["wynik"] == "wygrany" else -1.0
            for r in grp
        ) / len(grp)
        if roi < KWARANTANNA_ROI_WEJSCIE:
            wstrzymana = True
        elif roi > KWARANTANNA_ROI_WYJSCIE:
            wstrzymana = False
        else:
            wstrzymana = _byla_wstrzymana_strona(grp)
        if wstrzymana:
            out[f"{mk}:{strona}"] = {
                "roi": round(roi, 3), "n": len(grp),
                "hit": round(traf / len(grp), 3),
                "sr_p": round(
                    sum(float(r["p_model"]) for r in grp) / len(grp), 3),
                "rynek": grp[0].get("rynek") or mk,
                "strona": strona,
            }
    return out


def brama_kwarantanny(
    rynki: dict[str, dict],
    strony: dict[str, dict],
    ocenione: set[str],
    blokuje: bool = True,
):
    """Zwraca funkcję `rec -> powód wstrzymania albo None`.

    JEDNA DEFINICJA REGUŁY DLA WSZYSTKICH ŚCIEŻEK PUBLIKACJI (2026-08-04).
    Powstała po tym, jak sumy meczowe i „kto więcej" — dopisujące się do listy
    z pominięciem głównej pętli — okazały się nie widzieć kwarantanny w ogóle.
    Dziura była niewidoczna, dopóki okno zgody stało na +12 pp i zdejmowało te
    typy wcześniej; po rozszerzeniu na +16 pp od razu weszły trzy świeże
    „rożne w meczu poniżej" z rynku, który stoi w kwarantannie (ROI −24%).

    Kolejność ma znaczenie: rynek NIE zdejmuje strony z własnym werdyktem
    (patrz `strony_ocenione`), więc pytamy o niego pierwszy i tylko po to,
    żeby go w takim wypadku pominąć.

    `blokuje=False` (od 2026-08-14 tak stoi lista typów) — funkcja zawsze
    zwraca `None`, czyli kwarantanna niczego nie zdejmuje. Rozdzielenie jest
    celowe: ta sama brama, wywołana z `blokuje=True`, dalej służy jako POMIAR
    i jako źródło etykiety „sami przestaliśmy ten rynek polecać", a pula
    kuponów dalej z niej korzysta jako z bramy. Powód decyzji i liczby:
    `build_wc_fast.KWARANTANNA_ZDEJMUJE_Z_LISTY`.
    """
    def _powod(rec: dict) -> str | None:
        if not blokuje:
            return None
        mk = rec.get("rynek_kod")
        klucz = f"{mk}:{rec.get('strona')}"
        if mk in rynki and klucz not in ocenione:
            return "kwarantanna_rynku"
        if klucz in strony:
            return "kwarantanna_strony"
        return None
    return _powod


def kwarantanna() -> dict[str, dict]:
    """Kwarantanna rynków z logu w Supabase (pusta, gdy brak danych/env)."""
    log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    return rynki_kwarantanna(log)


# KWARANTANNA KATEGORII — ta sama mechanika co przy rynkach, ale bramą jest
# POWÓD, dla którego typ w ogóle wszedł na listę, a nie rynek, na którym stoi.
#
# Pomiar 2026-07-27 na 296 rozliczonych typach (próg opłacalności 62,9%):
#   zwykłe        65,6%  (n=183)  -> nad kreską
#   matchup       54,3%  (n=35)
#   matchup_styl  45,7%  (n=46)
#   wyższa linia  47,0%  (n=66)
#   miękka linia  41,2%  (n=17)
# Czyli: model zarabia dokładnie wtedy, gdy typuje "nudno". Każda ścieżka
# dołożona po to, żeby znaleźć COŚ WIĘCEJ niż rynek (profil rywala, analogia
# stylu, ambitniejsza linia, rzekomy błąd tradera), oddaje pieniądze. Skoro
# rynki mają za to karę, kategorie muszą mieć taką samą — inaczej wystarczy
# przekleić stratny typ na inny rynek i brama go przepuszcza.
#
# Typ z kategorii w kwarantannie NIE znika: liczy się, uczy kalibrację
# i widać go w Skuteczności "w tle" (poza_publikacja="kwarantanna_kategorii").
#
# DZIURA ZAŁATANA 2026-07-29: brakowało tu `pewniak` — a to NAJWIĘKSZA
# kategoria ze wszystkich. Pomiar na 259 rozliczonych typach zawodniczych:
#   pewniak        n=136  weszło 51%  deklarował 71%  ROI −22%
#   z tego bez żadnej innej flagi  n=46  weszło 57%   ROI −21%
# Czyli ponad połowa typów stała poza bramą, która miała pilnować dokładnie
# tego: „każda ścieżka dołożona po to, żeby znaleźć COŚ WIĘCEJ niż rynek,
# oddaje pieniądze". `pewniak` jest taką ścieżką — wpuszcza typ na listę BEZ
# wymogu wartości, na samej wysokiej szansie.
#
# Powód, dla którego to widać dopiero teraz: raport uczenia pokazał, że model
# przestał typować „nudno". Udział typów bez żadnej flagi spadł ze 100%
# w pierwszej paczce do 5% w ostatniej, a liczba flag na typ urosła z 0,00
# do 1,89 — i dokładnie tym torem szła luka (−6 pp -> −20 pp).
KATEGORIE_KWARANTANNY = (
    "wyzsza_linia", "matchup_styl", "matchup", "miekka_linia", "rotacja",
    "pewniak",
)
KATEGORIE_NAZWY_PL = {
    "wyzsza_linia": "Ambitniejsza linia",
    "matchup_styl": "Podobny rywal w przeszłości",
    "matchup": "Słaby rywal na tym rynku",
    "miekka_linia": "Zaniżony kurs bukmachera",
    "rotacja": "Wraca do składu",
    "pewniak": "Najwyższa szansa w meczu",
}
# progi jak przy rynkach, tylko próba mniejsza: kategoria zbiera typy ze
# WSZYSTKICH rynków naraz, więc 12 rozliczeń mówi tu tyle, co 15 na rynku
KATEGORIA_MIN_N = 12
KATEGORIA_OKNO = 60


def _byla_w_kwarantannie(grp: list[dict]) -> bool:
    """Czy kategoria stała w kwarantannie w poprzednim cyklu (histereza)."""
    return any(
        r.get("poza_publikacja") == "kwarantanna_kategorii"
        for r in grp[-KWARANTANNA_HISTEREZA_OKNO:]
    )


def kategorie_kwarantanna(log: dict | None = None) -> dict[str, dict]:
    """Kategorie typów chwilowo poza publikacją (ROI okna poniżej progu).

    Zwraca {flaga: {roi, n, hit, sr_p, nazwa}} — dokładnie jak
    `rynki_kwarantanna`, z tą samą histerezą wejścia/wyjścia.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and _z_modelu(r) and _nowy_model(r)
        and r.get("kurs") and float(r["kurs"]) > 1.0
        and _z_biezacej_epoki(r)   # mundial to archiwum, nie nauczyciel
    ]
    out: dict[str, dict] = {}
    for flaga in KATEGORIE_KWARANTANNY:
        grp = okno_kroczace(sorted(
            (r for r in settled if r.get(flaga)),
            key=lambda r: r.get("kickoff_ts") or 0,
        ), KATEGORIA_OKNO)
        if len(grp) < KATEGORIA_MIN_N:
            continue
        traf = sum(1 for r in grp if r["wynik"] == "wygrany")
        sr_p = sum(float(r["p_model"]) for r in grp) / len(grp)
        # ROI BRUTTO, ŚWIADOMIE (2026-07-31): kwarantanna to BRAMA, a bramy
        # zostają na brutto do czasu pomiaru — inaczej podatek przestawiłby
        # naraz i rachunek, i selekcję, i w rozliczeniach nie dałoby się
        # rozdzielić jednego od drugiego. Progi KWARANTANNA_ROI_* były
        # kalibrowane na brutto; ich przeliczenie to osobna decyzja.
        roi = sum(
            (float(r["kurs"]) - 1.0) if r["wynik"] == "wygrany" else -1.0
            for r in grp
        ) / len(grp)
        if roi < KWARANTANNA_ROI_WEJSCIE:
            wstrzymana = True
        elif roi > KWARANTANNA_ROI_WYJSCIE:
            wstrzymana = False
        else:
            wstrzymana = _byla_w_kwarantannie(grp)
        if wstrzymana:
            out[flaga] = {
                "roi": round(roi, 3), "n": len(grp),
                "hit": round(traf / len(grp), 3), "sr_p": round(sr_p, 3),
                "nazwa": KATEGORIE_NAZWY_PL.get(flaga, flaga),
            }
    return out


# --- KOREKTA STRUMIENIA: uczenie tego, czego kalibracja rynkowa NIE łapie ---
#
# Pomiar 2026-07-27 (patrz notatka „czy model robi postępy"): przez cały
# miesiąc opublikowane typy DEKLAROWAŁY 68–75% i trafiały 58%, a luka ani
# drgnęła — mimo że kalibracja rynkowa co cykl ściągała `p` mocno w dół
# (strzały −0,71 w logitach). Powód nie jest błędem średniej, tylko EFEKTEM
# SELEKCJI: korekta obniża szanse WSZYSTKICH kandydatów, po czym brama
# publikacji wybiera czub nowego rozkładu — czyli znowu najbardziej
# optymistyczne oszacowania. Kalibracja goni własny ogon.
#
# Ta korekta mierzy to, co ZOSTAJE PO całej kalibracji, na tym, co faktycznie
# opublikowaliśmy, i domyka pętlę: gdy strumień przeszacowuje, wszystkie jego
# szanse jadą w dół, więc przez bramę przechodzi mniej typów — i to tych
# naprawdę mocnych.
#
# STABILNOŚĆ PĘTLI: gdyby liczyć korektę z p_model już skorygowanego, po
# jednym cyklu luka zniknęłaby i korekta wyzerowałaby się, wracając do
# przeszacowania (klasyczne oscylowanie regulatora). Dlatego przy publikacji
# stemplujemy typ polem `kal_strumien` (użyta delta), a tutaj ODEJMUJEMY ją,
# żeby zawsze mierzyć na SUROWYM p.
KOREKTA_STRUMIENIA_OKNO = 120     # ostatnie N rozliczeń strumienia
KOREKTA_STRUMIENIA_MIN_N = 40     # poniżej tego nie ruszamy niczego
# CAP PODNIESIONY -0,80 -> -1,05 (2026-07-30). Pomiar na 120 ostatnich
# rozliczeniach: pełna potrzebna korekta pewniaków to −0,955, czyli STARY CAP
# BYŁ WIĄŻĄCY — świadomie publikowaliśmy typy zawyżone o kilka punktów, bo
# bezpiecznik nie pozwalał korekcie dojść tam, gdzie wskazują dane.
#
# Cap miał chronić przed wyzerowaniem listy i to była słuszna obawa w chwili,
# gdy powstawał. Dziś tę rolę pełnią dwie inne rzeczy, których wtedy nie było:
# osobna szansa pokazywana (`szansa_pokazywana`, liczona PO selekcji) oraz
# brama „ujemna po korekcie", która zdejmuje typ, gdy przestaje mieć wartość.
# Cap nie musi już udawać obu naraz — zostaje tylko bezpiecznikiem na absurdy.
#
# CO TO ZMIENIA W PRAKTYCE: typ, któremu model daje 70%, po pełnej korekcie
# pokazuje 47%. Przy kursie 1,50 to nie jest zakład i wypadnie; przy 2,30 —
# jest. Typy zawodnicze przesuwają się więc z niskich kursów na wyższe.
# To nie jest zawężenie produktu, tylko przeniesienie go tam, gdzie liczby
# się bronią.
KOREKTA_STRUMIENIA_CAP = (-1.05, 0.20)
# TŁUMIENIE: stosujemy POŁOWĘ zmierzonej reszty błędu, nie całość.
# Pomiar na żywym logu 2026-07-27 dał od razu −0,80 dla pewniaków (szansa 70%
# spada na 51%), co w jednym cyklu wyzerowałoby listę typów zawodniczych —
# a user postawił sprawę jasno: „nie może być tak, żeby było 6 typów".
# Ze stemplem `kal_strumien` korekta i tak dochodzi do pełnej wartości, tylko
# przez kilka cykli: każdy dokłada połowę tego, co ZOSTAŁO. Dzięki temu widać
# po drodze, ile typów kosztuje uczciwość, i można się zatrzymać.
KOREKTA_STRUMIENIA_TLUMIENIE = 0.5

# --- KOREKTA STRONY ZAKŁADU (2026-08-16) -----------------------------------
#
# ⚑ PO CO OSOBNA WARSTWA, SKORO MAMY JUŻ DWIE.
#
# Kalibracja rynku i korekta strumienia nakładają delty na `p_over`, a
# „poniżej" powstaje dopiero jako `1 − p_over`. Taka delta jest TRANSFEREM
# między stronami, nie redukcją: ściągnięcie `p_over` automatycznie PODNOSI
# `p` typu „poniżej". Jedną liczbą nie da się obniżyć obu stron naraz.
#
# A obie są przeszacowane. Zmierzone 16.08 na 1197 rekordach drużynowych ze
# stemplem `rachunek`, na `p` SUROWYM (przed obiema warstwami):
#
#     poniżej   n=813   deklaruje 57,9%   trafia 54,5%   luka  −3,5 pp
#     powyżej   n=384   deklaruje 54,8%   trafia 40,1%   luka −14,7 pp
#     delta potrzebna: poniżej −0,165, powyżej −0,654
#
# Skutek dzisiejszej architektury: korekta strumienia (−0,4 na `p_over`)
# pomaga stronie „powyżej", ale psuje „poniżej" — a to 2/3 publikowanych
# typów. Zmierzone na tych samych rekordach: „poniżej" luka −4,1 pp przed
# warstwami, −10,7 pp po nich. Pełny opis: `docs/warstwy-uczenia-szkodza.md`.
#
# Ta warstwa działa INACZEJ niż tamte dwie i to jest cały sens:
#   * uczy się i nakłada na `p` WYBRANEGO ZAKŁADU, nie na `p_over`;
#   * ma osobną deltę dla każdej pary (RYNEK, STRONA) — to ta sama jednostka
#     decyzji, którą wymusiły kwarantanny;
#   * wchodzi w `betting.assess`, czyli PRZED liczeniem wartości i przed
#     bramami — inaczej poprawiłaby liczbę na karcie, a nie selekcję.
#
# ⚑ UCZYMY TAM, GDZIE NAKŁADAMY: na `p_model` po zdjęciu WŁASNEJ delty ze
# stempla `kal_strony` (patrz `_p_typu_przed_ta_warstwa`). Pierwsza wersja
# liczyła to na `rachunek.p_over_raw`, czyli na liczbie sprzed wszystkich
# warstw — a nakładała deltę na `p` już przez nie przetworzone, więc korekta
# wchodziłaby dwa razy. Test out-of-sample to złapał.
#
# ⚑ CAŁA TA KONSTRUKCJA STOI NA STEMPLU. Bez `kal_strony` w rekordzie warstwa
# zdejmuje zero, czyli liczy deltę od nowa na liczbie, którą sama już
# ściągnęła, i nakłada ją drugi raz w każdym cyklu — dryf do capa. Zmierzone
# 17.08: 0 z 302 typów zapisanych po wdrożeniu miało stempel, bo pole ginęło
# na białych listach pól (`rec_pewniaka`, `_kupon_leg_do_logu`, `_typ_z_logu`,
# typy pomiarowe). Czujnik siedzi w części 2 `audyt_uczenia.py` — pokazuje
# udział rozliczeń ze stemplem obok każdej pary.
KOREKTA_STRONY_OKNO = 300      # ostatnie N rozliczeń pary (rynek, strona)
# Od kiedy typ MÓGŁ dostać deltę (wdrożenie warstwy, commit 0c56f16).
# Rozliczenia starszych typów nie mają stempla i mieć go nie mogą — bez tej
# granicy czujnik pokrycia świeciłby fałszywym alarmem przez cały czas,
# aż okno 300 się wymieni.
KOREKTA_STRONY_WDROZONA_TS = 1786899780   # 2026-08-16 19:03 czasu polskiego
KOREKTA_STRONY_MIN_N = 30      # poniżej — para jedzie na delcie rynku
KOREKTA_STRONY_MIN_N_RYNEK = 60  # ...a bez tego rynek nie ma własnej delty
KOREKTA_STRONY_CAP = (-1.20, 0.30)
# Ta sama ostrożność co przy korekcie strumienia: bierzemy POŁOWĘ zmierzonej
# reszty. Warstwa dochodzi do pełnej wartości przez kilka cykli, a po drodze
# widać, ile typów kosztuje uczciwość.
KOREKTA_STRONY_TLUMIENIE = 0.5

# PRZEDZIAŁY SZANSY W KOREKCIE STRUMIENIA (2026-07-31).
#
# Do dziś korekta była JEDNĄ liczbą na strumień. Pomiar na 536 rozliczeniach
# pokazał, że to za mało, bo błąd modelu ZMIENIA ZNAK:
#
#   segment (w oknie zgody)        n    weszło  obiecywał     luka
#   powyżej zawodnicze  <1,9     118    68,6%    74,3%      −5,6 pp
#   powyżej drużynowe   <1,9      30    63,3%    74,3%     −11,0 pp
#   poniżej drużynowe   <1,9      43    81,4%    80,4%      +1,0 pp
#   poniżej drużynowe   >=1,9     24    62,5%    45,8%     +16,7 pp  <- w drugą stronę
#
# Jedna delta na strumień uśrednia przeszacowanie z niedoszacowaniem i psuje
# oba naraz. Przedziały liczone są po `p` modelu — tych samych, których używa
# kalibracja rynkowa (BIAS_PRZEDZIALY), żeby dało się je zsumować bin po binie
# (patrz build_wc_fast._dodaj_delte).
#
# Próg jest WYŻSZY niż przy kalibracji rynkowej (MIN_N_PRZEDZIAL=15), bo
# przedział strumienia dzieli i tak niewielką próbę na cztery. Poniżej progu
# przedział dostaje wartość globalną — czyli zachowuje się dokładnie jak
# dotąd. Dzięki temu zmiana rusza WYŁĄCZNIE tam, gdzie naprawdę zmierzyliśmy.
KOREKTA_PRZEDZIAL_MIN_N = 20

# DRABINKI mają własne, ostrzejsze warunki — z dwóch powodów:
#
# 1. PRÓBA. Strumień wystawia kilka kart dziennie, nie kilkadziesiąt typów:
#    na 29.07 miał 12 rozliczeń wobec 276 pewniaków. Przy wspólnym progu 40
#    „drabinki nie uczą się w ogóle" ([[czy-model-robi-postepy]]) byłoby
#    prawdą jeszcze przez wiele tygodni.
# 2. SKUTEK. Korekta wchodzi do `p_final`, a `p_final` jest jedyną bramą
#    karty (MIN_EDGE_KARTY). Pomiar z 29.07 (deklaracja 50%, trafienia 17%)
#    dałby po stłumieniu −0,80 logita, czyli szansę 50% -> 31% — przy takich
#    liczbach NIC nie przeszłoby przez bramę i zakładka Drabinki zgasłaby na
#    dobre. Przy n=12 przedział ufności trafień sięga jednak 48%, więc
#    zerowanie strumienia byłoby wnioskiem mocniejszym niż dane.
#
# Dlatego: niższy próg wejścia i węższy cap. Korekta i tak dochodzi do niego
# przez kilka cykli (tłumienie), więc widać po drodze, ile kart kosztuje.
# DO REWIZJI, gdy strumień uzbiera ~60 rozliczeń: wtedy cap ma iść w stronę
# tego, co mają typy modelu (−0,80).
KOREKTA_DRABINEK_MIN_N = 25
KOREKTA_DRABINEK_CAP = (-0.40, 0.20)

# --- ZADANIE 2 PLANU (ZDJĘCIE WARSTW) — ZMIERZONE 24.08 I ODRZUCONE ---------
#
# ⚑⚑ WARSTWY ZOSTAJĄ. Plan z 18.08 zakładał, że po przełączeniu na model uczony
# korekty poprawiają liczbę, która już NIE KŁAMIE, czyli ją psują. Zmierzone na
# 8691 rozliczeniach — jest DOKŁADNIE ODWROTNIE, a na modelu uczonym warstwy
# pomagają MOCNIEJ niż na starym rachunku:
#
#   warstwa          n      z warstwą   bez niej    zmiana Briera
#   kal_strumien   8528       0,24177    0,25224      +4,33%   (bez niej gorzej)
#   kal_strony      308       0,25092    0,26731      +6,53%
#   kal_rynek      3484       0,24787    0,24563      -0,90%   <- jedyna ujemna
#   komplet        8691       0,24232    0,24866      +2,61%
#
#   TYLKO typy modelu uczonego (tam warstwy miały być zbędne):
#   kal_strumien   3545       0,23706    0,26197     +10,50%
#   komplet        3558       0,23741    0,26327     +10,89%
#
# ⚑ PUŁAPKA, KTÓRA PRZY TYM POMIARZE KOSZTOWAŁA PIERWSZY, BŁĘDNY WYNIK:
# odejmowanie delty WPROST od `p_model` dawało +26…+49% i wyglądało, jakby
# warstwy były zbawienne. Delta jest w LOGICIE i nakładana na `p_over`, więc
# dla typów „poniżej" proste odejmowanie ma złą skalę i zły znak. Odwracać
# WYŁĄCZNIE tak, jak robi to `_p_surowe` niżej — to nie jest drobiazg
# metodologiczny, tylko różnica między „zdejmujemy warstwy" a „zostawiamy".
#
# ⚑ `kal_rynek` — NIESPÓJNOŚĆ WYJAŚNIONA TEGO SAMEGO DNIA. Wyglądała na jedyną
# ujemną warstwę (-0,90% na całości), ale po rozbiciu na rachunek, który liczył
# typ, obraz jest czysty:
#
#   na MODELU uczonym    n=1471   +3,17%   POMAGA
#   na STARYM rachunku   n=2013   -3,56%   SZKODZI  (tercje -4,83 / -0,77 / -4,97)
#
# Całość wyszła ujemnie, bo MIESZAŁA DWA RACHUNKI — a od 18.08 trzy z czterech
# strumieni liczą modelem, więc warstwa działa dobrze wszędzie tam, gdzie dziś
# realnie decyduje. Ujemna połowa opisuje typy sprzed przełączenia.
#
# ZOSTAJE BEZ ZMIAN. Gdyby drabinki (jedyny strumień wciąż na starym rachunku)
# miały kiedyś przejść na model, ten pomiar trzeba powtórzyć — ale osobno dla
# nich, nie na wymieszanej próbie.
#
# ⚑ ZASTRZEŻENIE UCZCIWE: mierzymy, czy warstwa poprawiła KALIBRACJĘ tego, co
# wyszło. Nie mówi to, jak wyglądałby model dostrojony od początku bez warstw —
# tego z księgi wyczytać się nie da.
#
# ustawiane raz na cykl przez build_wc_fast (patrz `ustaw_korekte_strumienia`)
# — potrzebne, żeby zapisać przy typie deltę, z jaką został opublikowany
_KOREKTA_CYKLU: dict[str, float] = {}


def ustaw_korekte_strumienia(korekta: dict[str, float]) -> None:
    """Zapamiętaj korektę użytą w TYM cyklu (stempel na publikowanych typach)."""
    global _KOREKTA_CYKLU
    _KOREKTA_CYKLU = dict(korekta or {})


# --- CIEŃ WYCENY: ile naprawdę dają potwierdzone składy (2026-08-01) --------
#
# CZEGO NIE DA SIĘ ODPOWIEDZIEĆ DZIŚ. Chcemy wiedzieć, czy warto budować model
# na potwierdzonych składach — to najgrubsza pozycja z listy rzeczy, które
# bukmacher wycenia, a my nie. Pole `xi_sygnal` tego NIE mierzy: stempluje się
# przy pierwszej publikacji, a ta wypada medianowo 60 h przed meczem, czyli
# grubo przed ogłoszeniem składów (zmierzone 2026-08-01, n=153).
#
# JAK TO MIERZYMY, NIE RUSZAJĄC PRODUKTU. Typ zostaje zamrożony: cena i szansa
# z chwili publikacji, tak jak obiecuje karta. Ale gdy mecz startuje niedługo
# i skład jest już potwierdzony, silnik i tak przelicza tego zawodnika — więc
# tę świeżą liczbę zapisujemy OBOK, jako `p_cien`. Nic jej nie publikuje i nic
# po niej nie rozlicza.
#
# Po rozliczeniu mamy na TYM SAMYM zdarzeniu dwie prognozy: naszą sprzed dwóch
# dni i tę ze znanym składem. Porównanie Brierem odpowiada wprost, czy
# potwierdzony skład czyni nas lepszymi i o ile — patrz `raport_cieni`.
_CIENIE_CYKLU: dict[str, float] = {}


def ustaw_cienie_skladow(cienie: dict[str, float]) -> None:
    """Świeże `p` dla typów z meczów, gdzie skład jest już potwierdzony."""
    global _CIENIE_CYKLU
    _CIENIE_CYKLU = dict(cienie or {})


# --- PRZEBIEG MECZU Z KURSÓW 1X2 PRZY TYPIE (2026-10-15) --------------------
#
# Model uczony nie wie, kto jest faworytem. Zmierzone 15.10 na księdze: typy
# ataku „pod prąd" przebiegu meczu (strzały underdoga powyżej, faworyta
# poniżej) model wycenia na 59%, a wchodzi 50% (n=6655); w pucharach 62% →
# 47%. Jedyny ślad przebiegu w księdze to mnożnik starego silnika
# `czynniki.scenariusz_meczu` — obcięty do 0,85–1,20 (w pucharach 44% typów
# ataku stoi na obcięciu) i bez korekty fauli faworyta. Backtest na nim
# poprawia kalibrację ataku, ale nie rozstrzyga trafności listy, a fauli
# w ogóle nie widzi. Tempo z kursów 1X2/goli cykl liczy (`tempo_cache`)
# i wyrzucało — od dziś zostaje przy KAŻDYM typie, surowe: różnica goli
# gospodarz−gość, suma goli, szanse wygranej obu. Najświeższe przed meczem
# (aktualizowane, dopóki typ czeka na wynik), bo kursy 1X2 żyją do gwizdka.
# NIC nie zmienia w produkcie — to dane do pomiaru
# [[puchary-i-scenariusz-meczu-15-10]].
_TEMPO_CYKLU: dict[int, dict] = {}


def ustaw_tempo_cyklu(tempo_by_mid: dict | None) -> None:
    """Tempo meczów z TEGO cyklu (mecz_id -> wynik `tempo.tempo_from_match_odds`)."""
    global _TEMPO_CYKLU
    _TEMPO_CYKLU = {
        int(k): v for k, v in (tempo_by_mid or {}).items()
        if isinstance(v, dict) and v.get("spread") is not None
    }


def _gospodarz_typu(b: dict) -> bool | None:
    """Czy drużyna typu gra u siebie — z nazwy meczu „Gospodarz – Gość".

    Zawodnik niesie drużynę w `druzyna`, typ drużynowy — w `podmiot`.
    None, gdy nie da się tego stwierdzić (suma meczowa, inna pisownia):
    cisza znaczy „nie wiemy", nie zgadujemy.
    """
    mecz = str(b.get("mecz") or "")
    if "–" not in mecz:
        return None
    dom, wyj = (s.strip() for s in mecz.split("–", 1))
    druz = str(b.get("druzyna") or "").strip()
    if (not druz or "–" in druz) and str(b.get("rynek_kod") or "").startswith("team_"):
        druz = str(b.get("podmiot") or "").strip()
    if druz and druz == dom:
        return True
    if druz and druz == wyj:
        return False
    return None


def sila_z_kursu(tempo: dict | None, gosp: bool | None) -> float | None:
    """Siła drużyny wobec rywala z kursów 1X2 — w JEDNOSTCE cechy `sila`
    modelu (różnica rankingu / 400, z przewagą domu, obcięta do ±1).

    Wynik oczekiwany gospodarza E = P(wygrana) + ½·P(remis) przechodzi
    w różnicę punktów tym samym wzorem, którym ranking (`sila_klubow`)
    przewiduje wynik. Ranking jest skalibrowany do wyników (nachylenie
    1,05, w pucharach 0,9 – pomiar 15.10), więc kurs i ranking mówią
    w tej samej skali i model uczony na rankingu może wziąć liczbę z kursu.
    """
    if not tempo or gosp is None or tempo.get("ph") is None or tempo.get("pa") is None:
        return None
    ph, pa = float(tempo["ph"]), float(tempo["pa"])
    e = min(max(ph + 0.5 * max(0.0, 1.0 - ph - pa), 0.01), 0.99)
    s = math.log10(e / (1.0 - e))          # = różnica/400
    s = max(-1.0, min(1.0, s))
    return s if gosp else -s


_EURO = re.compile(r"Mistrz|Europy|Konferencji|Champions League$|Europa League|Conference League", re.I)
_ATAK_ZAW = ("shots", "sot", "headed_shots", "headed_sot", "shots_outside_box", "sot_outside_box")
# zawodnicy: model nie ma kolumny siły – w pomiarze 15.10 (księga, test od
# 12.09, n=4701) najlepiej działało obniżenie ataku TYLKO słabszej drużyny,
# λ·exp(0,4·min(siła, 0)); silniejszej model nie zaniża (58% vs 61%)
GAMMA_ZAW_SLABSZA = 0.4


def raport_sily_z_kursu(log: dict, wagi: dict | None) -> dict:
    """POMIAR W TLE (2026-10-15, właściciel: kurs 1X2 może wejść do modelu,
    „z głową, upewnij się, że realnie rozwiązuje problem”).

    Na rozliczonych typach ze stemplem `tempo` liczy drugą szansę: drużyny –
    ta sama λ z siłą wziętą z kursu zamiast z rankingu (waga `sila` z wag
    modelu), zawodnicy (atak) – λ obniżona przy słabszej drużynie. Ta sama
    droga do szansy co produkcja (`uczony.wycena` + pokrycie u drużyn).
    Nic nie publikuje — porównanie Brierem obu liczb rozstrzyga przełączenie.
    """
    from ..model import uczony
    rynki = (wagi or {}).get("rynki") or {}
    grupy: dict = defaultdict(lambda: {"n": 0, "traf": 0, "b0": 0.0, "b1": 0.0, "p0": 0.0, "p1": 0.0})
    for r in log.values():
        if r.get("wynik") not in ("wygrany", "przegrany"):
            continue
        pu = r.get("p_uczony") or {}
        lam = pu.get("lam")
        s_k = sila_z_kursu(r.get("tempo"), r.get("gosp"))
        if not lam or s_k is None or r.get("linia") is None:
            continue
        kod, linia, strona = r.get("rynek_kod"), float(r["linia"]), r.get("strona")
        wr = rynki.get(kod)
        if wr and "sila" in (wr.get("cechy") or []):
            s_e = ((pu.get("skl") or {}).get("x") or {}).get("sila")
            if s_e is None:
                continue
            beta = float(wr["beta"][wr["cechy"].index("sila")])
            sciag = pu.get("sciag")
            lam1 = float(lam) * math.exp(beta * (s_k - float(s_e)))
            w0 = uczony.wycena(float(lam), linia, strona, wr.get("r_nb"), sila=sciag)
            w1 = uczony.wycena(lam1, linia, strona, wr.get("r_nb"), sila=sciag)
            if not w0 or not w1:
                continue
            p0, p1 = w0["p"], w1["p"]
            if pu.get("pokr") is not None:
                p0 = 0.6 * p0 + 0.4 * float(pu["pokr"])
                p1 = 0.6 * p1 + 0.4 * float(pu["pokr"])
            strumien = "druzyny"
        elif kod in _ATAK_ZAW:
            sciag = pu.get("sciag") or 1.0
            w0 = uczony.wycena(float(lam), linia, strona, pu.get("r_nb"), sila=sciag)
            w1 = uczony.wycena(float(lam) * math.exp(GAMMA_ZAW_SLABSZA * min(s_k, 0.0)),
                               linia, strona, pu.get("r_nb"), sila=sciag)
            if not w0 or not w1:
                continue
            p0, p1 = w0["p"], w1["p"]
            strumien = "zawodnicy_atak"
        else:
            continue
        y = 1.0 if r["wynik"] == "wygrany" else 0.0
        puchar = "puchary" if _EURO.search(str(r.get("liga") or "")) else "ligi"
        for klucz in ((strumien, puchar), (strumien, "razem")):
            g = grupy[klucz]
            g["n"] += 1
            g["traf"] += y
            g["b0"] += (p0 - y) ** 2
            g["b1"] += (p1 - y) ** 2
            g["p0"] += p0
            g["p1"] += p1
    out = {}
    for k, g in grupy.items():
        n = g["n"]
        out[f"{k[0]}/{k[1]}"] = {
            "n": n, "weszlo": round(g["traf"] / n, 4),
            "model": round(g["p0"] / n, 4), "z_kursu": round(g["p1"] / n, 4),
            "brier_model": round(g["b0"] / n, 4), "brier_z_kursu": round(g["b1"] / n, 4),
        }
    return out


def _stempel_tempa(b: dict) -> dict:
    """`{"tempo": {...}, "gosp": bool}` dla rekordu księgi albo {}."""
    try:
        t = _TEMPO_CYKLU.get(int(b.get("mecz_id") or 0))
    except (TypeError, ValueError):
        return {}
    if not t:
        return {}
    out = {"tempo": {
        "s": round(float(t["spread"]), 3),
        "t": round(float(t.get("total") or 0.0), 3),
        **({"ph": round(float(t["p_home"]), 4)} if t.get("p_home") is not None else {}),
        **({"pa": round(float(t["p_away"]), 4)} if t.get("p_away") is not None else {}),
        "ts": int(time.time()),
    }}
    g = _gospodarz_typu(b)
    if g is not None:
        out["gosp"] = g
    return out


def raport_cieni(log: dict | None = None) -> dict:
    """Czy prognoza ze znanym składem bije naszą zamrożoną?

    Liczy na rozliczonych rekordach, które mają OBIE liczby. `lepszy_cien`
    dodatni = potwierdzone składy poprawiają prognozę, czyli etap 3 warto
    zacząć właśnie od nich.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    pary = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and r.get("p_model") and r.get("p_cien")
        and not r.get("sugestia") and not r.get("odrzucony")
    ]
    if not pary:
        return {"n": 0, "gotowy": False}
    b_zamrozone = b_cien = 0.0
    for r in pary:
        trafil = 1.0 if r["wynik"] == "wygrany" else 0.0
        b_zamrozone += (float(r["p_model"]) - trafil) ** 2
        b_cien += (float(r["p_cien"]) - trafil) ** 2
    n = len(pary)
    return {
        "n": n,
        "gotowy": n >= 100,          # niżej to jeszcze nie jest odpowiedź
        "brier_zamrozone": round(b_zamrozone / n, 4),
        "brier_ze_skladem": round(b_cien / n, 4),
        "lepszy_cien": round((b_zamrozone - b_cien) / n, 4),
    }


def _p_over_rekordu(r: dict) -> float:
    """`p_over` linii, na której stał ten typ — a NIE `p` samego typu.

    PO CO TO ISTNIEJE (błąd znaleziony 2026-07-31): przedziały kalibracji są
    WYSZUKIWANE po `p_over` (engine._select_bias dostaje `p_over`, ścieżka
    drużynowa woła `apply_bias(..., pred.p_over(linia))`), a MIERZONE były po
    `p` typu. Dla typu „poniżej" te dwie liczby są swoimi lustrami, więc
    rekord lądował w binie po przeciwnej stronie skali niż ten, do którego
    zostanie potem przyłożony.

    Czemu nikt tego nie zauważył: typy zawodnicze to w 100% strona „powyżej",
    gdzie `p` typu JEST `p_over` — więc na propsach błąd nie istnieje. Wychodzi
    dopiero na rynkach drużynowych, gdzie 76% typów to „poniżej" — czyli
    dokładnie tam, gdzie siedzi jedyny zyskowny segment.
    """
    p = _p_surowe(r)
    return 1.0 - p if r.get("strona") == "ponizej" else p


def _delta_zapisana(r: dict) -> float:
    """Stempel `kal_strumien` rekordu ZAWSZE jako liczba.

    NAPRAWA 2026-08-01. Od 31.07 korekta bywa rozkładem po przedziałach, a do
    księgi trafiał CAŁY ten słownik (patrz `_delta_stempla`). Każde miejsce,
    które robiło na stempu `float(...)`, wywalało się wtedy TypeError-em —
    a że `korekta_strumienia` i `szansa_pokazywana` stoją w cyklu w
    `try/except`, uczenie CICHO się wyłączało zamiast krzyczeć. W księdze
    zostało 87 takich rekordów, więc tolerancja dla starego kształtu musi
    zostać na stałe, nie „do czasu migracji".
    """
    d = r.get("kal_strumien")
    if isinstance(d, dict):
        p = float(r.get("p_model") or 0.0)
        p_over = p if r.get("strona") != "ponizej" else 1.0 - p
        d = betting.delta_dla_p(d, p_over)
    try:
        return float(d or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _p_surowe(r: dict) -> float:
    """p_model sprzed korekty strumienia — na tym mierzymy, żeby nie oscylować.

    ODWRACAMY TAM, GDZIE NAŁOŻONO (poprawka 2026-07-31). Korekta idzie na
    `p_over` i dopiero stamtąd lustrzy się na „poniżej" (p_under = 1 − p_over).
    Odejmowanie delty wprost od `p` typu „poniżej" NIE jest odwrotnością tej
    operacji — przesunięcie w logicie nie zachowuje się symetrycznie przy
    odbiciu. Skutek: dla rynków drużynowych, gdzie 76% typów to „poniżej",
    surowe `p` wychodziło błędne, a że to na nim mierzymy kolejną korektę,
    błąd wracał do modelu przy każdym cyklu.
    """
    p = float(r.get("p_model") or 0.0)
    d = _delta_zapisana(r)
    if not d:
        return p
    over = r.get("strona") != "ponizej"
    p_over = p if over else 1.0 - p
    p_over_sur = 1.0 / (1.0 + math.exp(-(_logit(p_over) - d)))
    return p_over_sur if over else 1.0 - p_over_sur


# --- ODCIĘCIE MARTWEJ EPOKI (2026-08-01) ---
#
# Nowe rynki (`match_`, `wiecej_`) były publikowane od 30.07 przez JEDNĄ bramę
# (EV ≥ 1%) — bez widełek kursu, bez progu pewności, bez przedziału i bez okna
# zgody z rynkiem. Bramy dopięto 31.07 o 15:37. Rekordy sprzed tej chwili
# opisują więc politykę, której już nie ma.
#
# Czemu to nie jest kosmetyka: te 18 rozliczeń trafiło 83,3% przy deklarowanych
# 57,6% (mediana kursu 1,87). Wpuszczone do korekty strumienia drużynowego
# przesuwają ją z −0,324 na −0,179 — czyli podnoszą szansę POKAZYWANĄ userowi
# przy każdym typie drużynowym, na podstawie osiemnastu rekordów z martwej
# reguły. Dokładnie ten błąd (mieszanie epok) kazał odwołać wniosek z 31.07.
#
# ROZPOZNANIE PO STEMPLU, nie po dacie: od 2026-08-01 każdy publikowany typ
# niesie `wersje` (patrz betting.wersje_publikacji). Nowy rynek BEZ stempla
# jest z martwej epoki. Reguła wygasa sama — gdy nowe rynki uzbierają własne
# rozliczenia pod dzisiejszymi bramami, wszystkie będą ostemplowane i warunek
# przestanie cokolwiek odrzucać.
#
# ZAKRES: wyłącznie warstwy UCZENIA, które sterują liczbą pokazywaną userowi
# (korekta strumienia i szansa pokazywana). Rozliczenie, ROI i skuteczność
# ZOSTAJĄ nietknięte — user te typy widział i wynik jest jego wynikiem.
def _z_martwej_epoki(r: dict) -> bool:
    """Nowy rynek opublikowany, zanim dopięto mu bramy jakości."""
    return (
        str(r.get("rynek_kod") or "").startswith(("match_", "wiecej_"))
        and not r.get("wersje")
    )


# --- MUNDIAL TO ARCHIWUM, NIE NAUCZYCIEL (2026-08-03) ----------------------
#
# Mistrzostwa były testem silnika; produktem jest faza ligowa. Do dziś jednak
# WSZYSTKIE warstwy uczące liczyły się z całej księgi, a mundial to 27% jej
# rozliczeń — i mówił coś zupełnie innego niż liga:
#
#     strzały zawodnicze   MUNDIAL  n=142  trafień 54%  deklaracja 69%  ROI −17,6%
#     strzały zawodnicze   LIGA     n= 66  trafień 58%  deklaracja 58%  ROI  +9,7%
#
# W lidze ten rynek jest skalibrowany CO DO PUNKTU i jako jedyny zarabia.
# Mieszanka kazała nam ukarać go dwa razy — kalibracją rynku (−0,604 zamiast
# −0,144 z samej ligi) i korektą strumienia „pewniaki" (−0,418, policzoną
# w 100% na mundialu, bo w lidze nie ma z czego). Kary się DODAJĄ: przy szansie
# surowej 70% pokazywaliśmy 45,6%, czyli poniżej progu publikacji 52%. Do tego
# kwarantanna ukryła `shots|powyzej` (se −2,91 na mieszance, +0,27 na lidze).
# Stąd „strumień zawodniczy stoi": nie z powodu modelu ani oferty, tylko dlatego,
# że karaliśmy ligę za turniej.
#
# ZAKRES: wyłącznie UCZENIE (kalibracja, korekty, przewaga, kwarantanna, wagi).
# Rozliczenia, ROI i Skuteczność zostają NIETKNIĘTE — user te typy widział
# i wynik jest jego wynikiem, tak samo jak przy martwej epoce.
EPOKA_BIEZACA = "liga"


# --- OD KIEDY LICZYMY TO, CO POKAZUJEMY (2026-09-11) ------------------------
#
# Zgłoszenie właściciela: „w rozliczeniach mają się pokazywać tylko typy, które
# były pokazywane na stronie; typy w tle mają być w tle". Filtr zamrożonej
# listy dnia to zapewnia — ale tylko dla dni, które mają zapisany skład,
# a zapisy zaczęły przeżywać dłużej niż cztery doby dopiero 11.09
# (`build_wc_fast.RETENCJA_MANIFESTU_DNI`). Starszych manifestów NIE MA i nie
# da się ich odtworzyć: dla tamtych dni „co było na stronie" jest bezpowrotnie
# nie do ustalenia, a bilans liczy się z księgi, czyli z tłem.
#
# Dlatego produkt ma DATĘ STARTU. Werdykt, kalendarz i krzywa liczą wyłącznie
# dni od niej — czyli wyłącznie dni, dla których wiemy, co ogłosiliśmy.
#
# ⚑ CZEGO TO NIE RUSZA: uczenia. Warstwy korekt, kalibracja i trening modelu
# dalej czytają CAŁĄ księgę — one potrzebują próby, a nie „tego, co user
# widział". Reset widoku i reset pamięci to dwie różne rzeczy i tylko pierwsza
# jest tu zrobiona. Korekta strony uczy się na 300 rozliczeniach PARY
# (rynek, strona), więc wyzerowanie księgi uciszyłoby ją na tygodnie.
#
# Typy sprzed startu nie są kasowane ani ukrywane bez liczby: podsumowanie
# niesie `przed_startem_n`, żeby nie było cichego odrzucenia
# ([[ciche-odrzucenia-zasada]]).
#
# None = licz wszystko (zachowanie sprzed 11.09). Cofnięcie to jedna linia.
# ⚑ 14.09 (2026-09-13, decyzja właściciela „zacznijmy od zera"): pierwszy
# PEŁNY dzień zapisu `pokazane_na_stronie` (ruszył 13.09 wieczorem). Dni
# 11–13.09 liczyły się składem dnia — bez podziału kart Drabinek na widoczne
# i bez 21 typów, które nie mają rekordu w księdze.
START_STATYSTYK: str | None = "2026-09-14"


def w_oknie_statystyk(r: dict) -> bool:
    """Czy ten rekord ma prawo wejść do POKAZYWANYCH liczb."""
    if not START_STATYSTYK:
        return True
    dzien = dzien_pl(r.get("kickoff_ts"))
    return bool(dzien) and dzien >= START_STATYSTYK


def _kraje_reprezentacji() -> set[str]:
    """Nazwy reprezentacji (PL i EN) — import leniwy, bo to źródło, nie model."""
    global _KRAJE_CACHE
    if _KRAJE_CACHE is None:
        try:
            from footstats.sources.superbet import TEAM_PL_EN
            _KRAJE_CACHE = ({k.strip().lower() for k in TEAM_PL_EN}
                            | {v.strip().lower() for v in TEAM_PL_EN.values()})
        except Exception:                                  # pragma: no cover
            _KRAJE_CACHE = set()
    return _KRAJE_CACHE


_KRAJE_CACHE: set[str] | None = None


def epoka(r: dict) -> str:
    """„ms" albo „liga" — z jakiego PRODUKTU pochodzi ten typ.

    Nowe typy dostają stempel przy publikacji. Starym przypisujemy po nazwie
    meczu: obie strony są reprezentacjami = mundial. To rozpoznanie jest
    świadomie po DRUŻYNACH, nie po dacie — przerwa reprezentacyjna w środku
    sezonu to też inny produkt niż liga i ma się uczyć osobno.
    """
    stempel = str(r.get("epoka") or "").strip()
    if stempel:
        return stempel
    kraje = _kraje_reprezentacji()
    if not kraje:
        return EPOKA_BIEZACA
    strony = [
        s.strip().lower()
        for s in str(r.get("mecz") or "").replace("–", "-").split("-")
    ]
    return "ms" if len(strony) == 2 and all(s in kraje for s in strony) else "liga"


def widok_nauki(log: dict | None) -> dict | None:
    """Księga oczami WARSTW UCZENIA: `wynik_nauka` zamiast zamrożonego wyniku.

    ⚑ DLACZEGO (2026-09-30, decyzja właściciela). Rozliczony rekord jest
    zamrożony na zawsze — Skuteczność pokazuje dokładnie to, co zapadło.
    Ale warstwy korekt (kalibracja rynków, korekta strumienia i strony,
    kwarantanna, wagi) uczyły się na błędach rozliczenia sprzed 30.09:
    1206 typów Superbetu na zmienników jako przegrane (Superbet zwraca),
    zwroty „nie zagrał"/„brak danych" przy zawodnikach, którzy grali.
    Pomiar 30.09: kalibracja fauli wywalczonych −0,24 → −0,08 po poprawce,
    celnych −0,16 → −0,05 — model był ściągany w dół przez nasze pomyłki.

    `wynik_nauka` dopisuje jednorazowo `jobs/wyniki_nauki.py` (wąska reguła,
    tylko przypadki udowodnione historią statshub). Rekord bez tego pola
    uczy tym, co ma. Idempotentne — funkcje uczenia wołają się nawzajem.
    NIGDY nie podawać tego widoku Skuteczności ani kontroli produktu.
    """
    if not log:
        return log
    if not any("wynik_nauka" in r for r in log.values()):
        return log
    out = {}
    for k, r in log.items():
        if r.get("wynik_nauka") and r.get("wynik_nauka") != r.get("wynik"):
            r = {**r, "wynik": r["wynik_nauka"],
                 "faktyczna": r.get("faktyczna_nauka", r.get("faktyczna"))}
        out[k] = r
    return out


def _do_skutecznosci(r: dict) -> bool:
    """Czy rekord wolno POKAZAĆ w Skuteczności (niezależnie od epoki uczenia).

    ⚑ SKUTECZNOŚĆ GUBIŁA REPREZENTACJE (2026-09-30, zgłoszenie właściciela:
    „było więcej w zawodnikach w poszczególnych dniach, a jest mniej
    w Skuteczności"). Mecz dwóch reprezentacji dostaje epokę „ms" (patrz
    `epoka`) i słusznie uczy się osobno — ale ten sam filtr stał w liczbach
    POKAZYWANYCH, więc typ, który user widział na liście, znikał z bilansu.
    Od 24.09 do 30.09: 25 typów (Serbia–Grecja, Węgry–Ukraina, Polska–Bośnia,
    Norwegia–Portugalia, Rumunia–Bośnia…), w tym karta Joveljicia; kontrola
    `strona_bez_wiersza` świeciła „inna_epoka 25".

    Mundial sprzed `START_STATYSTYK` odcina sama data, więc w oknie statystyk
    epoka nie ma tu nic do powiedzenia. Uczenie, kalibracja i raporty modelu
    dalej filtrują `_z_biezacej_epoki`.
    """
    if _z_martwej_epoki(r):
        return False
    return _z_biezacej_epoki(r) or (bool(START_STATYSTYK) and w_oknie_statystyk(r))


def _z_biezacej_epoki(r: dict) -> bool:
    """Czy ten rekord ma prawo UCZYĆ dzisiejszy produkt."""
    return epoka(r) == EPOKA_BIEZACA


# --- STEMPEL MODELU SPÓŹNIONY O DOBĘ (2026-08-14) ---------------------------
#
# Naprawa priora weszła na produkcję 13.08 o 15:06 (betting.WERSJA_MODELU,
# nota z tego dnia), ale samą WERSJĘ podbito dopiero przy kontroli startowej
# 14.08. Przez tę dobę cykl liczył NOWYM rachunkiem i stemplował go STARĄ
# wersją — zmierzone na księdze: 115 rozliczeń drużynowych.
#
# Bez rozpoznania po czasie te 115 rekordów zaliczyłoby się do poprzedniego
# produktu i zapowiedziana ocena naprawy („po ~100 rozliczeniach, paired
# Brier") zaczynałaby zbieranie próby od zera. Rozpoznajemy więc tak samo jak
# `epoka()` rozpoznaje rekordy sprzed wersjonowania: po tym, co o rekordzie
# wiadomo skądinąd, a nie po stemplu, którego wtedy nie było.
#
# Granica jest ostrożna w JEDNĄ stronę: 17:00 zamiast 15:06, bo cykl podnosi
# kod dopiero przy następnym przebiegu (co ~1-1,5 h, patrz cron w Actions).
# Typy z okna 15:06-17:00 zostają przy starej wersji — wolimy stracić 37
# rekordów z próby niż wpuścić do niej stary rachunek.
NAPRAWA_PRIORA_TS = int(
    datetime(2026, 8, 13, 17, 0, tzinfo=ZoneInfo("Europe/Warsaw")).timestamp()
)
_WERSJA_PRZED_PRIOREM = "2026-08-11-orientacja-over"


def wersja_modelu_rekordu(r: dict) -> str | None:
    """Jakim RACHUNKIEM `p` policzono ten typ — z poprawką na spóźniony stempel.

    Zwraca to samo co `r["wersje"]["model"]`, poza jednym wyjątkiem opisanym
    wyżej: rekord ostemplowany wersją sprzed naprawy priora, ale opublikowany
    już po jej wdrożeniu, dostaje wersję bieżącą. `None` = rekord sprzed
    wersjonowania, tak jak było.
    """
    stempel = (r.get("wersje") or {}).get("model")
    if (stempel == _WERSJA_PRZED_PRIOREM
            and (r.get("opublikowano_ts") or 0) >= NAPRAWA_PRIORA_TS):
        return betting.WERSJA_MODELU
    return stempel


def _p_typu_przed_ta_warstwa(r: dict) -> float | None:
    """`p` WYBRANEGO ZAKŁADU sprzed TEJ warstwy — czyli po wszystkich innych.

    ⚑ UCZYMY TAM, GDZIE NAKŁADAMY (2026-08-16). Pierwsza wersja uczyła się na
    `rachunek.p_over_raw`, czyli na `p` sprzed WSZYSTKICH warstw, a nakładała
    deltę na `p` już przez nie przetworzone. Test out-of-sample złapał tę
    niespójność: delta była liczona dla innej liczby niż ta, którą poprawia,
    więc nakładałaby korektę drugi raz.

    Teraz punktem odniesienia jest `p_model` (to, co realnie poszło na stronę)
    po zdjęciu WŁASNEJ delty ze stempla `kal_strony`. Dzięki temu warstwa
    mierzy „ile jeszcze brakuje po wszystkim" i nie widzi własnego efektu —
    to samo zabezpieczenie, które `korekta_strumienia` ma w `_p_surowe`.

    Rekord bez `p_model` zwraca None (nie zgadujemy).
    """
    p = r.get("p_model")
    if p is None:
        return None
    try:
        p = float(p)
    except (TypeError, ValueError):
        return None
    d = _delta_strony_zapisana(r)
    if not d:
        return p
    x = min(max(p, 1e-6), 1.0 - 1e-6)
    return 1.0 / (1.0 + math.exp(-(math.log(x / (1.0 - x)) - d)))


def korekta_strony(log: dict | None = None) -> dict[str, float]:
    """Delta logitowa na `p` WYBRANEGO ZAKŁADU, osobno per (rynek, strona).

    Zwraca {"team_corners|ponizej": -0.165, "team_sot|powyzej": -0.65, ...}.
    Klucz jest tym samym napisem, którego używają kwarantanny i pomiary bram,
    więc da się je zestawiać bez tłumaczenia.

    ⚑ CZEMU TO NIE JEST TRZECIA KOPIA TEGO SAMEGO: pełne uzasadnienie i liczby
    przy `KOREKTA_STRONY_OKNO`. Skrót: tamte dwie warstwy nakładają deltę na
    `p_over`, więc naprawiając jedną stronę psują drugą — a przeszacowane są
    obie. Ta liczy się i nakłada na stronie, którą naprawdę publikujemy.

    Para bez własnej próby (< MIN_N) dziedziczy deltę swojego RYNKU, a rynek
    bez próby (< MIN_N_RYNEK) nie dostaje nic — cisza znaczy „nie wiemy",
    nie „zero" ([[ciche-odrzucenia-zasada]]).
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia")
        and r.get("rynek_kod") not in RYNKI_OSOBNE
        and r.get("strona") in ("powyzej", "ponizej")
        and r.get("p_model")
        and _z_modelu(r)
        # ⚑ UCZY SIĘ TAM, GDZIE JEST NAKŁADANA (2026-10-05, audyt pkt 10).
        # Na liczbę modelu uczonego korekty nie nakładamy (`_zrodlo_t`,
        # `_zrodlo_p_zaw` w cyklu), a uczyła się na wszystkich typach — w ~94%
        # właśnie jego. Poza próbą (uczone do 10.09 / 20.09, test na starym
        # rachunku po nich, n=851 / 679): luka −5,2 / −4,2 pp → −0,3 / +0,3,
        # Brier 0,2386 → 0,2342 / 0,2392 → 0,2360.
        and _stary_rachunek(r)
        and _z_biezacej_epoki(r) and not _z_martwej_epoki(r)
        # ⚑ typy POMIAROWE też uczą — to dwie trzecie próby zawodniczej,
        # a odrzucenie przy progu nie zmienia tego, czy zdarzenie zaszło
        and _p_typu_przed_ta_warstwa(r) is not None
    ]
    if not settled:
        return {}

    def _delta(grp: list[dict]) -> float | None:
        """Delta sprowadzająca surowe `p` typu do zmierzonej częstości."""
        if not grp:
            return None
        b = _bias_logit(
            [{**r, "p_model": _p_typu_przed_ta_warstwa(r)} for r in grp]
        )
        juz = [_delta_strony_zapisana(r) for r in grp]
        srednia_juz = sum(juz) / len(juz)
        b = srednia_juz + KOREKTA_STRONY_TLUMIENIE * (b - srednia_juz)
        return max(KOREKTA_STRONY_CAP[0], min(KOREKTA_STRONY_CAP[1], b))

    po_rynku: dict[str, list[dict]] = defaultdict(list)
    po_parze: dict[str, list[dict]] = defaultdict(list)
    for r in sorted(settled, key=lambda r: r.get("kickoff_ts") or 0):
        po_rynku[r["rynek_kod"]].append(r)
        po_parze[f'{r["rynek_kod"]}|{r["strona"]}'].append(r)

    delty_rynkow: dict[str, float] = {}
    for mk, grp in po_rynku.items():
        okno = grp[-KOREKTA_STRONY_OKNO:]
        if len(okno) >= KOREKTA_STRONY_MIN_N_RYNEK:
            d = _delta(okno)
            if d is not None:
                delty_rynkow[mk] = d

    out: dict[str, float] = {}
    for klucz, grp in po_parze.items():
        mk = klucz.split("|", 1)[0]
        okno = grp[-KOREKTA_STRONY_OKNO:]
        if len(okno) >= KOREKTA_STRONY_MIN_N:
            d = _delta(okno)
        else:
            d = delty_rynkow.get(mk)
        if d is None:
            continue
        # strona idealnie skalibrowana ma MILCZEĆ — patrz `korekta_strumienia`
        if abs(d) < 0.02:
            continue
        out[klucz] = round(d, 3)
    return out


def _delta_strony_zapisana(r: dict) -> float:
    """Stempel `kal_strony` rekordu jako liczba (0,0 = nie było warstwy)."""
    try:
        return float(r.get("kal_strony") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def korekta_strumienia(log: dict | None = None) -> dict[str, float]:
    """Delta logitowa per strumień: o ile ściągnąć szanse, żeby deklaracja
    zgadzała się z trafieniami. Zwraca {"pewniaki": -0.42, "druzyny": -0.11}.

    DRABINKI liczą się tą samą maszynerią, ale z własnym progiem i capem
    (patrz KOREKTA_DRABINEK_*) — mimo że stoją poza kalibracją modelu
    (`_z_modelu`). To jedyne sprzężenie zwrotne, jakie ten strumień ma:
    ich `p` pochodzi z pokrycia linii, a nie z silnika, więc kalibracja
    rynkowa nie ma czego w nich poprawiać.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and r.get("p_model")
        and not _z_martwej_epoki(r)   # patrz komentarz przy `_z_martwej_epoki`
        and _z_biezacej_epoki(r)      # mundial uczy tylko mundial
        # typy modelu ORAZ drabinki — każdy mierzony na SWOICH rozliczeniach,
        # nigdy wymieszany (pętla niżej rozdziela je po strumieniu)
        and (_z_modelu(r) or r.get("zrodlo") == ZRODLO_DRABINKA)
        # ...i WYŁĄCZNIE stary rachunek — patrz `_stary_rachunek`
        and _stary_rachunek(r)
    ]
    out: dict[str, float] = {}
    for strumien in STRUMIENIE:
        drabinki = strumien == "drabinki"
        min_n = (
            KOREKTA_DRABINEK_MIN_N if drabinki else KOREKTA_STRUMIENIA_MIN_N
        )
        cap = KOREKTA_DRABINEK_CAP if drabinki else KOREKTA_STRUMIENIA_CAP
        grp = sorted(
            (r for r in settled if _strumien(r) == strumien),
            key=lambda r: r.get("kickoff_ts") or 0,
        )[-KOREKTA_STRUMIENIA_OKNO:]
        if len(grp) < min_n:
            continue
        # ⚑ ORIENTACJA „POWYŻEJ" — patrz `w_orientacji_over`. Ta delta ląduje
        # na `p_over` (build_wc_fast: `_dodaj_delte(bias_t, korekta["druzyny"])`
        # → `apply_bias(..., pred_t.p_over(l_t))`), więc uczyć ją trzeba tam,
        # gdzie działa. Dla „pewniaków" i „drabinek" transformacja jest
        # tożsamością — te strumienie są w 100% „powyżej".
        b = _bias_logit(
            w_orientacji_over([{**r, "p_model": _p_surowe(r)} for r in grp])
        )
        # dochodzimy do pełnej korekty przez kilka cykli, nie w jednym skoku
        juz = [_delta_zapisana(r) for r in grp]
        srednia_juz = sum(juz) / len(juz)
        b = srednia_juz + KOREKTA_STRUMIENIA_TLUMIENIE * (b - srednia_juz)
        b = max(cap[0], min(cap[1], b))
        # DRABINKI zostają skalarem: ich `p` pochodzi z pokrycia linii, a nie
        # z silnika, więc przedziały `p` modelu nic tam nie znaczą — a próba
        # jest najmniejsza ze wszystkich strumieni.
        biny, zrodla = ([], []) if drabinki else _biny_korekty(grp, b, cap)
        # PRÓG SZUMU OBEJMUJE CAŁĄ STRUKTURĘ: strumień idealnie skalibrowany
        # ma MILCZEĆ, a nie zwracać słownik zer. Delty 0,0 byłyby nieszkodliwe
        # w rachunku, ale znaczą co innego niż brak wpisu — a na braku wpisu
        # opiera się „cisza, gdy model trafia".
        istotna = abs(b) >= 0.02 or any(abs(x) >= 0.02 for _, _, x in biny)
        if not istotna:
            continue
        if biny:
            out[strumien] = {"logit": True, "global": round(b, 3),
                             "bins": biny, "zrodla": zrodla}
        else:
            out[strumien] = round(b, 3)
    return out


# O ile procent nad progiem strumień jeszcze uchodzi za „na styk".
KOREKTA_STRUMIENIA_MARGINES = 0.20


def proby_strumieni(log: dict | None = None) -> dict[str, dict]:
    """Ile rozliczeń ma KAŻDY strumień i jak blisko jest swojego progu.

    Po co osobna funkcja, skoro `korekta_strumienia` liczy to samo: bo ona
    zwraca WYNIK, a nie próbę. Strumień, który spadnie pod próg, wypada z jej
    słownika bez śladu i wygląda dokładnie tak samo jak strumień idealnie
    skalibrowany (oba są nieobecne — patrz „PRÓG SZUMU" wyżej). Audyt z 05.08
    złapał zawodników na 41 rozliczeniach przy progu 40: jedno rozliczenie
    mniej i cała warstwa dla tego strumienia znika po cichu.

    Zwraca {"pewniaki": {"n": 41, "prog": 40, "dziala": True, "na_styk": True}}.
    `na_styk` = jest nad progiem, ale w promieniu 20% nad nim.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and r.get("p_model")
        and not _z_martwej_epoki(r)
        and _z_biezacej_epoki(r)
        and (_z_modelu(r) or r.get("zrodlo") == ZRODLO_DRABINKA)
        # ...i WYŁĄCZNIE stary rachunek — patrz `_stary_rachunek`
        and _stary_rachunek(r)
    ]
    out: dict[str, dict] = {}
    for strumien in STRUMIENIE:
        prog = (KOREKTA_DRABINEK_MIN_N if strumien == "drabinki"
                else KOREKTA_STRUMIENIA_MIN_N)
        n = min(
            sum(1 for r in settled if _strumien(r) == strumien),
            KOREKTA_STRUMIENIA_OKNO,   # okno i tak przycina próbę do ostatnich N
        )
        out[strumien] = {
            "n": n,
            "prog": prog,
            "dziala": n >= prog,
            "na_styk": prog <= n < prog * (1 + KOREKTA_STRUMIENIA_MARGINES),
        }
    return out


def sklad_wersji_okna(log: dict | None = None) -> dict[str, dict]:
    """Ile z okna korekty strumienia pochodzi z BIEŻĄCEJ wersji produktu.

    PO CO (2026-08-12, warunek wdrożenia V2 z audytu). Audyt zapisał, że trzy
    warstwy uczenia — ta, `szansa_pokazywana` i `compute_wagi_zaufania` — nie
    filtrują wersji, tylko epokę, i zalecił dołożenie filtra. Zmierzone przed
    zmianą, na księdze 12.08:

        korekta strumienia (drużyny)   wszystko -0,439   tylko V2 -0,428
                                       bez V2   +0,174
        rozliczeń bieżącej wersji      drużyny 128   zawodnicy 0   drabinki 2

    Wniosek jest odwrotny do oczekiwanego i dlatego filtra NIE MA: okno
    ostatnich 120 rozliczeń samo już izoluje wersję tam, gdzie strumień żyje
    (drużyny — różnica 0,011 logita, poniżej progu istotności warstwy), a tam,
    gdzie nie żyje, twardy filtr skasowałby korektę do zera. Zawodnicy
    zostaliby BEZ warstwy uczenia w ogóle, a nie z gorszą warstwą.

    Zamiast filtra jest więc licznik: cykl ma powiedzieć wprost, na czym stoi
    korekta, tak samo jak `zrodla` mówią to o przedziałach kalibracji. Gdy
    udział bieżącej wersji spadnie, będzie to widać w logu, a nie dopiero
    w audycie.

    Zwraca {"druzyny": {"n": 120, "biezaca": 118, "udzial": 0.98}}.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    biezaca = betting.WERSJA_KALIBRACJI
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and r.get("p_model")
        and not _z_martwej_epoki(r)
        and _z_biezacej_epoki(r)
        and (_z_modelu(r) or r.get("zrodlo") == ZRODLO_DRABINKA)
        # ...i WYŁĄCZNIE stary rachunek — patrz `_stary_rachunek`
        and _stary_rachunek(r)
    ]
    out: dict[str, dict] = {}
    for strumien in STRUMIENIE:
        grp = sorted(
            (r for r in settled if _strumien(r) == strumien),
            key=lambda r: r.get("kickoff_ts") or 0,
        )[-KOREKTA_STRUMIENIA_OKNO:]
        if not grp:
            out[strumien] = {"n": 0, "biezaca": 0, "udzial": 0.0}
            continue
        ile = sum(1 for r in grp
                  if (r.get("wersje") or {}).get("kalibracja") == biezaca)
        # RACHUNEK `p` osobno od kalibracji (2026-08-14). Warstwa uczy się na
        # obu, a rozjeżdżają się niezależnie: 13.08 zmienił się sam prior,
        # kalibracja stała. Licznik na samą kalibrację pokazywał wtedy 100%
        # bieżącej wersji, choć połowa okna liczyła się innym rachunkiem.
        ile_m = sum(1 for r in grp
                    if wersja_modelu_rekordu(r) == betting.WERSJA_MODELU)
        out[strumien] = {
            "n": len(grp), "biezaca": ile,
            "udzial": round(ile / len(grp), 3),
            "biezacy_model": ile_m,
            "udzial_modelu": round(ile_m / len(grp), 3),
        }
    return out


def zdanie_skladu_wersji(sklad: dict[str, dict] | None = None) -> str:
    """Jedno zdanie do logu cyklu — patrz `sklad_wersji_okna`."""
    sklad = sklad if sklad is not None else sklad_wersji_okna()
    czesci, czesci_m = [], []
    for strumien, s in sorted(sklad.items()):
        if not s["n"]:
            czesci.append(f"{strumien}: brak rozliczeń")
            continue
        czesci.append(f"{strumien}: {s['biezaca']}/{s['n']} ({s['udzial']:.0%})")
        czesci_m.append(f"{strumien}: {s.get('biezacy_model', 0)}/{s['n']} "
                        f"({s.get('udzial_modelu', 0):.0%})")
    return ("Korekta strumienia — ile z okna liczy BIEŻĄCA wersja: "
            + ", ".join(czesci)
            + ("; ten sam rachunek `p`: " + ", ".join(czesci_m)
               if czesci_m else ""))


def ostrzezenia_prob(proby: dict[str, dict] | None = None) -> list[str]:
    """Zdania po ludzku o strumieniach na styku progu i pod progiem.

    Drukowane w cyklu, żeby zniknięcie warstwy dla strumienia było
    zapowiedziane, a nie odkryte tydzień później przy audycie.
    """
    proby = proby if proby is not None else proby_strumieni()
    zdania = []
    for strumien, s in sorted(proby.items()):
        ile = odmien(s["n"], "rozliczenie", "rozliczenia", "rozliczeń")
        if not s["dziala"]:
            zdania.append(
                f"{strumien}: {ile} przy progu {s['prog']} — "
                f"BRAK własnej korekty, strumień jedzie na wartości globalnej")
        elif s["na_styk"]:
            zapas = odmien(s["n"] - s["prog"] + 1,
                           "rozliczenie", "rozliczenia", "rozliczeń")
            zdania.append(
                f"{strumien}: {ile} przy progu {s['prog']} — "
                f"NA STYK, {zapas} od zniknięcia korekty")
    return zdania


def pokrycie_przedzialow(*mapy: dict | None) -> dict[str, int]:
    """Ile przedziałów korekty stoi na WŁASNYCH danych, a ile na przybliżeniu.

    Przyjmuje dowolną liczbę map korekt (kalibracja rynkowa, korekta
    strumienia — każda w kształcie {klucz: {"bins": [...], "zrodla": [...]}}).
    Skalary i wpisy bez przedziałów pomija: nie mają czego udawać.

    `bez_etykiet` to wpisy zapisane przed 05.08, jeszcze bez `zrodla`. Nie
    zgadujemy za nie — mają własny licznik, żeby stara korekta nie wliczała
    się po cichu do „na własnych danych".
    """
    out = {ZRODLO_WLASNA: 0, ZRODLO_GLOBALNA: 0, ZRODLO_OBCA_EPOKA: 0,
           ZRODLO_BEZ_PROBY: 0, "bez_etykiet": 0, "razem": 0}
    for mapa in mapy:
        for wpis in (mapa or {}).values():
            if not isinstance(wpis, dict):
                continue
            biny = wpis.get("bins") or []
            if not biny:
                continue
            zrodla = wpis.get("zrodla") or []
            out["razem"] += len(biny)
            for i in range(len(biny)):
                zr = zrodla[i] if i < len(zrodla) else None
                out[zr if zr in out else "bez_etykiet"] += 1
    return out


def zdanie_pokrycia(pokrycie: dict[str, int]) -> str:
    """Jedno zdanie do logu cyklu: ile przedziałów to pomiar, ile przybliżenie."""
    razem = pokrycie.get("razem", 0)
    if not razem:
        return "przedziały korekty: żaden rynek nie ma jeszcze przedziałów"
    czesci = [f"{pokrycie.get(ZRODLO_WLASNA, 0)} z {razem} na własnych danych"]
    for klucz, opis in (
        (ZRODLO_BEZ_PROBY, "bez próby w przedziale — nie korygujemy"),
        (ZRODLO_GLOBALNA, "wartość globalna rynku"),
        (ZRODLO_OBCA_EPOKA, "połowa korekty z poprzedniej epoki"),
        ("bez_etykiet", "zapisane przed wprowadzeniem etykiet"),
    ):
        if pokrycie.get(klucz):
            czesci.append(f"{pokrycie[klucz]} × {opis}")
    return "przedziały korekty: " + ", ".join(czesci)


def odmien(n: int, jeden: str, kilka: str, wielu: str) -> str:
    """Polska odmiana liczebnika: 1 typ, 4 typy, 5 typów, 22 typy, 25 typów."""
    n = abs(int(n))
    if n == 1:
        return f"{n} {jeden}"
    reszta10, reszta100 = n % 10, n % 100
    if 2 <= reszta10 <= 4 and not 12 <= reszta100 <= 14:
        return f"{n} {kilka}"
    return f"{n} {wielu}"


def rynki_bez_kalibracji(
    opublikowane: list[dict], log: dict | None = None
) -> list[dict]:
    """Rynki, które SPRZEDAJEMY, choć nie mamy z czego ich skalibrować.

    Audyt z 05.08 pokazał rozjazd, którego nikt nie widział: 78% materiału do
    uczenia dawały dwa rynki, a jeden z nich (`team_corners`, 287 rozliczeń)
    siedział w kwarantannie i miał ZERO typów na stronie. Jednocześnie rynki
    realnie publikowane — `match_cards` (1 rozliczenie), `team_sot` (9) —
    jechały na korekcie z poprzedniej epoki, udając, że wiedzą o sobie tyle
    samo co `team_goals` (253).

    Kwarantanna nie jest tu problemem, ona ma powód. Problemem jest cisza.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    rozliczen: dict[str, int] = {}
    for r in log.values():
        if (r.get("wynik") in ("wygrany", "przegrany")
                and not r.get("sugestia") and not r.get("odrzucony")
                and _z_biezacej_epoki(r) and not _z_martwej_epoki(r)):
            kod = r.get("rynek_kod")
            if kod:
                rozliczen[kod] = rozliczen.get(kod, 0) + 1
    publikacji: dict[str, int] = {}
    for b in opublikowane or ():
        if b.get("sugestia"):
            continue
        kod = b.get("rynek_kod")
        if kod:
            publikacji[kod] = publikacji.get(kod, 0) + 1
    return sorted(
        (
            {"rynek": kod, "publikacji": n, "rozliczen": rozliczen.get(kod, 0)}
            for kod, n in publikacji.items()
            if rozliczen.get(kod, 0) < MIN_N_KALIBRACJI
        ),
        key=lambda d: -d["publikacji"],
    )


# --- TEST W PRZÓD: drużynowe „poniżej", kurs 1,9+ (zarejestrowany 2026-08-01) ---
#
# PRE-REJESTRACJA LEŻY W REPO: docs/forward-test-druzynowe-ponizej.md.
# Tam są kryteria, reguła stopu i to, czego do zamknięcia testu nie wolno
# ruszać. Tutaj jest tylko licznik — celowo, żeby zmiana zasad wymagała
# edycji dokumentu, a nie cichej poprawki w kodzie.
#
# Krótko, po co to jest: segment „poniżej / drużynowe / kurs ≥1,9" jako jedyny
# w całym pomiarze 31.07 wyszedł na plus (n=24, ROI +48,8%, luka +16,7 pp).
# Dwie rzeczy nie pozwalają zrobić z tego zasady: próba jest mała ORAZ jedna
# warstwa modelu już się na niej uczyła (bin korekty `drużyny 0,00–0,55` to
# dokładnie ten segment). Dlatego liczymy WYŁĄCZNIE rekordy ze stemplem
# `wersje`, czyli opublikowane po 2026-08-01 — na tych model już się nie uczył.
FORWARD_TEST_CEL_N = 40
FORWARD_TEST_MIN_KURS = 1.90


def forward_test(log: dict | None = None) -> dict:
    """Licznik pre-zarejestrowanego testu w przód (patrz docs/ i komentarz).

    Zwraca kształt gotowy dla zakładki „Czy się uczymy": ile już mamy, ile
    trzeba, trafienia vs deklaracja i ROI po podatku. `gotowy=False` znaczy
    „za wcześnie na wnioski" — i tak ma być raportowane na stronie.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    grp = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and not r.get("poza_publikacja")
        and r.get("wersje")                      # tylko epoka po pre-rejestracji
        and _strumien(r) == "druzyny"
        and r.get("strona") == "ponizej"
        and float(r.get("kurs") or 0.0) >= FORWARD_TEST_MIN_KURS
        and r.get("p_model")
        and betting.w_oknie_zgody(
            float(r["p_model"]), float(r.get("kurs") or 0.0)
        )
    ]
    n = len(grp)
    if not n:
        return {"n": 0, "cel": FORWARD_TEST_CEL_N, "gotowy": False,
                "dokument": "docs/forward-test-druzynowe-ponizej.md"}
    trafione = sum(1 for r in grp if r["wynik"] == "wygrany")
    deklaracja = sum(float(r["p_model"]) for r in grp) / n
    zwrot = sum(_zwrot_typu(r) for r in grp)
    return {
        "n": n,
        "cel": FORWARD_TEST_CEL_N,
        "gotowy": n >= FORWARD_TEST_CEL_N,
        "trafione": trafione,
        "hit": round(trafione / n, 4),
        "deklaracja": round(deklaracja, 4),
        "luka_pp": round((trafione / n - deklaracja) * 100.0, 1),
        "roi": round(zwrot / n - 1.0, 4),
        "bilans_j": round(zwrot - n, 2),
        "dokument": "docs/forward-test-druzynowe-ponizej.md",
    }


# --- SKUTECZNOŚĆ PER ZDARZENIE, NIE PER WIERSZ (2026-08-01) ---
#
# Zgłoszenie usera: „czemu tu jest miliard typów?". Odpowiedź: bo ta sama
# rzecz siedziała w kilku liniach naraz.
#
#   Wisła Płock  rożne w meczu poniżej   6,5 / 7,5 / 13,5 / 14,5 / 15,5
#
# Padło 11 rożnych — „poniżej 13,5", „poniżej 14,5" i „poniżej 15,5" wchodzą
# RAZEM. To jeden wynik meczu, nie trzy zakłady. Publikacja została naprawiona
# (build_wc_fast: jedna linia na stronę), ale KSIĘGA ma już takie skupiska
# i będzie je miała zawsze — więc statystyka musi umieć je policzyć uczciwie.
#
# Zmierzone na 471 opublikowanych rozliczeniach:
#   per wiersz     n=471   trafia 57,1%   bilans −106,79u
#   per zdarzenie  n=349   trafia 53,0%   bilans  −86,07u
# Czyli zakładka pokazywała skuteczność ZAWYŻONĄ o 4 pp (zagnieżdżone
# „poniżej" dokładają tanie pewniaki) i jednocześnie bilans zaniżony, bo
# liczyła stawkę kilka razy tam, gdzie ryzyko było jedno.
#
# METODA: nie wybieramy „reprezentanta" (każdy wybór byłby arbitralny), tylko
# dzielimy JEDNĄ STAWKĘ na wszystkie linie zdarzenia — rekord ze skupiska
# o k liniach waży 1/k. Zdarzenie zawsze waży dokładnie jedną jednostkę,
# a informacja ze wszystkich linii zostaje wykorzystana.
def _zdarzenie(r: dict) -> tuple:
    """Ta sama rzecz: mecz + rynek + podmiot + strona. Różne tylko linie."""
    return (r.get("mecz_id"), r.get("rynek_kod"),
            rotowire._norm(str(r.get("podmiot") or "")), r.get("strona"))


def skutecznosc_zdarzen(recs: list[dict]) -> dict:
    """Trafienia i bilans liczone RAZ NA ZDARZENIE (patrz komentarz wyżej)."""
    grupy: dict[tuple, list[dict]] = {}
    for r in recs:
        grupy.setdefault(_zdarzenie(r), []).append(r)
    if not grupy:
        return {"n": 0, "wierszy": len(recs), "trafione": 0.0, "hit": None,
                "bilans_j": 0.0, "roi": None, "skupisk": 0}
    trafione = zwrot = 0.0
    for czlony in grupy.values():
        w = 1.0 / len(czlony)
        trafione += w * sum(1 for r in czlony if r.get("wynik") == "wygrany")
        zwrot += w * sum(_zwrot_typu(r) for r in czlony)
    n = len(grupy)
    return {
        "n": n,
        "wierszy": len(recs),
        "trafione": round(trafione, 2),
        "hit": round(trafione / n, 4),
        "bilans_j": round(zwrot - n, 2),
        "roi": round(zwrot / n - 1.0, 4),
        "skupisk": sum(1 for v in grupy.values() if len(v) > 1),
    }


def _biny_korekty(
    grp: list[dict], globalna: float, cap: tuple,
) -> tuple[list, list]:
    """Delty per przedział szansy, ściągane do globalnej przy małej próbie.

    Zwraca ([], []) gdy ŻADEN przedział nie ma własnego pomiaru — wtedy
    wołający zostaje przy jednej liczbie i nic się nie zmienia względem
    poprzedniej wersji. To jest celowe: przedziały mają włączać się same, gdy
    danych przybędzie, a nie od razu udawać wiedzę.

    Druga zwracana lista to etykiety `ZRODLO_*` — po jednej na przedział,
    w tej samej kolejności. Bez nich przedział bez próby jest w zapisie nie do
    odróżnienia od zmierzonego (patrz komentarz przy `ZRODLO_WLASNA`).
    """
    biny = []
    zrodla = []
    wlasne = 0
    for lo, hi in BIAS_PRZEDZIALY:
        bgrp = [r for r in grp if lo <= _p_over_rekordu(r) < hi]
        bb = globalna
        zr = ZRODLO_GLOBALNA
        if len(bgrp) >= KOREKTA_PRZEDZIAL_MIN_N:
            k = len(bgrp) / (len(bgrp) + KOREKTA_PRZEDZIAL_MIN_N)
            surowy = _bias_logit(
                w_orientacji_over(
                    [{**r, "p_model": _p_surowe(r)} for r in bgrp]
                )
            )
            bb = globalna + k * (surowy - globalna)
            zr = ZRODLO_WLASNA
            wlasne += 1
        biny.append([lo, hi, round(max(cap[0], min(cap[1], bb)), 3)])
        zrodla.append(zr)
    return (biny, zrodla) if wlasne else ([], [])


# --- SZANSA POKAZYWANA: co piszemy userowi na stronie (2026-07-29) ---
#
# Zgłoszenie usera: „skoro przy deklarowanych 71% trafiamy 58%, pokazywanie
# 71% jest nieuczciwe". Racja — i żadna z warstw uczenia tego nie naprawia,
# bo wszystkie działają PRZED bramą publikacji: obniżamy szanse wszystkich
# kandydatów, a brama i tak wybiera czub nowego rozkładu, więc opublikowany
# zbiór wraca do ~71% (efekt selekcji, patrz `korekta_strumienia`).
#
# Ta korekta jest inna w jednym kluczowym punkcie: działa PO selekcji i NIE
# WRACA do modelu. Mierzy dokładnie to, co user widzi — deklarację przy
# opublikowanych typach — i porównuje z tym, co weszło. Ponieważ nie zamyka
# pętli, nie ma czym oscylować: żadnego tłumienia i żadnego stempla nie
# potrzebuje (w odróżnieniu od korekty strumienia, gdzie jedno i drugie jest
# konieczne).
#
# Czego NIE dotyka:
#   * księgi typów — `p_model` w logu zostaje surowe, inaczej następny pomiar
#     liczyłby się z już poprawionej liczby i korekta zjadłaby własny ogon,
#   * puli legów kuponów — to WEJŚCIE do beam-searcha z progami bezwzględnymi
#     (kupony.py), więc przesunięcie szans zmieniłoby SKŁAD kuponów, a nie
#     tylko wyświetlaną liczbę; kupony mają zresztą własne urealnienie,
#     zmierzone na rozliczonych kuponach,
#   * kart Drabinek — te uczą się u źródła (radar `korekta_logit`), a karta
#     pokazuje jawnie rachunek „pokrycie × kontekst = szansa"; przesunięcie
#     samego wyniku rozjechałoby go z jego własnym uzasadnieniem.
SZANSA_POKAZ_MIN_N = 40      # poniżej tego nie ruszamy pokazywanej liczby
SZANSA_POKAZ_OKNO = 200      # okno kroczące rozliczeń
SZANSA_POKAZ_CAP = (-1.0, 0.30)


def szansa_pokazywana(
    log: dict | None = None,
    korekta_przed_brama: dict[str, float] | None = None,
) -> dict[str, float]:
    """Delta logitowa: o ile jeszcze ściągnąć liczbę pokazywaną na stronie.

    Liczona na OPUBLIKOWANYCH, rozliczonych typach — ale na `p` SUROWYM
    (sprzed korekty strumienia, patrz `_p_surowe`), a od wyniku odejmujemy to,
    co korekta strumienia robi JUŻ TERAZ, przed bramą publikacji.
    Bez tego odjęcia liczylibyśmy jedną rzecz dwa razy.

    Pomiar 2026-07-29 pokazuje, dlaczego to nie jest teoretyczna ostrożność:
    w księdze nie ma ANI JEDNEGO rozliczonego pewniaka ze stemplem
    `kal_strumien` (korekta ruszyła 27.07, a rynki zawodnicze stoją od tego
    czasu w kwarantannie). Surowy pomiar dawał −0,80, korekta przed bramą
    stoi na −0,48 — złożone naiwnie zrobiłyby −1,28 i z typu na 70% zostałoby
    39%. Po odjęciu wychodzi −0,33, czyli 70% -> 62%.

    Zwraca {"pewniaki": -0.33, "druzyny": -0.20}.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    if korekta_przed_brama is None:
        korekta_przed_brama = korekta_strumienia(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and not r.get("poza_publikacja")     # user ich nie widział
        and r.get("rynek_kod") not in RYNKI_OSOBNE
        and r.get("p_model")
        and not _z_martwej_epoki(r)   # patrz komentarz przy `_z_martwej_epoki`
        and _z_biezacej_epoki(r)      # mundial uczy tylko mundial
        and _stary_rachunek(r)        # patrz `_stary_rachunek` — dwa rachunki
    ]                                 # w jednej próbie dają średnią z niczego
    out: dict[str, float] = {}
    for strumien in STRUMIENIE:
        grp = sorted(
            (r for r in settled if _strumien(r) == strumien),
            key=lambda r: r.get("kickoff_ts") or 0,
        )[-SZANSA_POKAZ_OKNO:]
        if len(grp) < SZANSA_POKAZ_MIN_N:
            continue
        # cały rozjazd względem SUROWEGO wyjścia modelu...
        b = _bias_logit([{**r, "p_model": _p_surowe(r)} for r in grp])
        # ...minus ta jego część, którą przed bramą załatwia już korekta
        # strumienia (dla typów w oknie bywała inna — stąd pomiar na surowym)
        # korekta bywa binowana (2026-07-31); tu nie znamy `p` konkretnego
        # typu, bo liczymy jedną liczbę na cały strumień — bierzemy część
        # globalną, czyli dokładnie to, czym była ta korekta wcześniej
        b -= betting.delta_globalna(korekta_przed_brama.get(strumien))
        b = max(SZANSA_POKAZ_CAP[0], min(SZANSA_POKAZ_CAP[1], b))
        if abs(b) >= 0.02:
            out[strumien] = round(b, 3)
    return out


# --- CZY BIJEMY CENĘ BUKMACHERA (2026-08-01) -------------------------------
#
# JEDYNE PYTANIE, KTÓRE NAPRAWDĘ DECYDUJE o tym, czy rynek ma dla nas sens:
# czy nasza liczba jest lepszą prognozą niż liczba wyciągnięta z samego kursu.
# Zysk bierze się z przewagi informacyjnej, nie z ustawienia progów — pomiar
# 2026-08-01 na 576 rozliczeniach pokazał, że oba fakty idą w parze:
#
#   team_goals/poniżej   nasz Brier 0,2169  vs  z kursu 0,2308   -> ROI  +8,5%
#   shots/powyżej        nasz Brier 0,2498  vs  z kursu 0,2149   -> ROI −26,3%
#   ŁĄCZNIE (n=576)      nasz 0,2441        vs  z kursu 0,2237
#
# Bijemy cenę w 2 rynkach na 9 — i zarabiamy dokładnie w tym, w którym bijemy
# ją wyraźnie. Wszystkie inne objawy (odwrócona pewność, anty-predykcyjna
# przewaga, brama zgody odrzucająca wszystko) to skutki tego jednego faktu.
#
# CZEMU BRIER, A NIE ROI: ROI ma ogromną wariancję (jeden kurs 3,5 przewraca
# bilans dziesiątek zakładów), więc kwarantanna po ROI miota się po dwóch
# pechowych weekendach. Brier mierzy jakość prognozy, nie szczęście, i
# rozstrzyga na kilkukrotnie mniejszej próbie.
#
# TO NIE JEST BRAMA. Wynik służy do UKŁADANIA KOLEJNOŚCI listy — rynek nie
# znika, tylko czeka niżej, aż model się go nauczy, i wraca sam.
PRZEWAGA_MIN_N = 25      # poniżej tego nie orzekamy nic (przewaga = 0)


# --- ILE NASZEJ LICZBY WARTO MIESZAĆ Z CENĄ (pomiar, 2026-08-03) ----------
#
# `przewaga_rynkow` odpowiada „czy bijemy cenę". To jest pytanie następne
# i praktyczniejsze: ILE naszego zdania warto dołożyć do ceny, żeby wyszła
# najlepsza prognoza. Model mieszany:
#
#     logit(p) = logit(p_rynku) + w * [logit(p_model) - logit(p_rynku)]
#
# w = 0 -> ufamy wyłącznie cenie, w = 1 -> wyłącznie sobie (dzisiejszy stan).
# Szukamy w, przy którym Brier jest najniższy.
#
# PIERWSZY POMIAR (932 rozliczenia ligowe, 03.08) jest niewygodny i dlatego
# musi być widoczny w każdym cyklu, a nie raz w notatce:
#
#     całość                w*=0,00   Brier 0,2073 zamiast 0,2282 (-9,2%)
#     shots powyżej   n=37  w*=1,00   ROI +20,4%
#     team_corners powyżej n=67  w*=0,70   ROI  +8,5%
#     team_corners poniżej n=331 w*=0,00   ROI -12,2%
#     team_goals poniżej   n=227 w*=0,05   ROI  -7,6%
#
# Czyli: nasza liczba wnosi coś w trzech wąskich miejscach, a w reszcie —
# w tym w NAJWIĘKSZYM wolumenie — tylko psuje cenę. To pomiar, NIE brama:
# niczego jeszcze nie mieszamy w publikacji. Najpierw kilka cykli, żeby
# zobaczyć, czy w* per segment się ustala, czy skacze z próbką.
WAGA_MIN_N = 25          # poniżej tylu rozliczeń nie liczymy w* wcale
WAGA_KROK = 0.05         # rozdzielczość przeszukiwania w


def _wymieszaj(p_model: float, p_rynku: float, w: float) -> float:
    """Szansa po zmieszaniu z ceną — wspólny wzór dla pomiaru i (kiedyś) bramy."""
    lm = math.log(min(max(p_model, 1e-6), 1 - 1e-6) / (1 - min(max(p_model, 1e-6), 1 - 1e-6)))
    lr = math.log(min(max(p_rynku, 1e-6), 1 - 1e-6) / (1 - min(max(p_rynku, 1e-6), 1 - 1e-6)))
    return 1.0 / (1.0 + math.exp(-(lr + w * (lm - lr))))


# --- ŚCIĄGANIE LICZBY POKAZYWANEJ DO CENY (2026-08-12) -------------------
#
# DECYZJA WŁAŚCICIELA: ściągamy WYŁĄCZNIE liczbę na karcie. Selekcja, bramy
# i pula kuponów zostają na naszej liczbie, więc lista nie ginie.
#
# PO CO. Trzy niezależne pomiary mówią to samo — wartość jest w cenie, a nasze
# odchylenia od niej są w większości błędem:
#   * waga rynku wobec modelu wychodzi ~0 globalnie (`waga_rynku_pomiar`),
#   * model jest skalibrowany tam, gdzie zgadza się z ceną (przewaga ≤0 pp →
#     luka −1,6 pp), a psuje się proporcjonalnie do rozjazdu (+12…20 pp →
#     −22,5 pp),
#   * usunięcie ceny Z prognozy pogarsza ją o 3,1% Briera — cena niesie realną
#     informację (`docs/pomiar-cena-w-prognozie.md`).
#
# ZMIERZONE, WALIDACJA CZASOWA (waga uczona na starszych rozliczeniach,
# sprawdzana na nowszych — optymalne `w` in-sample zawsze wygląda świetnie
# i nic nie znaczy):
#
#     podział   40%    50%    60%    70%    80%
#     w*       0,00   0,10   0,10   0,10   0,10
#     zysk    +10,5% +11,2%  +9,9% +10,9% +10,2%   (Brier, out-of-sample)
#
# ⚑ CZEGO TO NIE ROBI: nie poprawia ROI. Na żadnym poziomie wagi zysk nie jest
# istotny — przy w=0,10 zostają 64 typy z ROI +8,2%, ale bootstrap daje
# przedział 90% od −27,8% do +47,1%. To jest naprawa UCZCIWOŚCI LICZBY
# (przestajemy pokazywać 74% tam, gdzie wchodzi 57%), nie sposób na zysk.
# Nie uzasadniać tym żadnej zmiany w selekcji.
WAGA_SCIAGANIA_MIN_N = 200   # poniżej tylu rozliczeń nie ruszamy karty
WAGA_SCIAGANIA_DOMYSLNA = 0.10
# `w` mniejsze niż to znaczyłoby „karta pokazuje samą cenę" — wtedy wolimy
# przyznać się, że nie mamy nic ponad rynek, niż udawać własną liczbę
WAGA_SCIAGANIA_PODLOGA = 0.05

# --- DO JAKIEJ CENY ŚCIĄGAMY (2026-08-13) --------------------------------
#
# ⚑ CENA, DO KTÓREJ ŚCIĄGAMY, BYŁA WZIĘTA Z SUFITU, NIE ZE ZMIERZENIA.
# Ściągaliśmy do `implied_prob_one_sided`, czyli ceny po zdjęciu ZAŁOŻONYCH
# 7% marży, a wartość, uczciwy kurs i odznakę liczyliśmy wobec kursu Z marżą.
# Pierwszy cykl z aktywnym ściąganiem dał 0 z 31 typów z dodatnią wartością.
# Zmierzony próg przewagi, przy którym karta w ogóle pokazuje plus (w=0,10,
# przeszukiwanie w logicie — wzór liniowy daje tu zły wynik):
#
#     kurs        1,40   1,75   2,10   2,45   3,25
#     marża 7%    23,9   28,0   27,7   26,1   22,2  pp
#     marża 3,5%  16,6   16,3   14,8   13,3   10,5  pp
#
# Nasze typy mają medianę przewagi ~10 pp, więc przy 7% na plus nie wychodził
# ŻADEN — karta ogłaszała „kurs poniżej wartości" przy każdym typie.
#
# ZMIERZONE (2451 rozliczeń epoki ligowej): cena zawyża o 1,8 pp, czyli
# relatywnie 3,2% — nie 7%.
#
#     sama cena 1/kurs   deklaruje 57,0%   trafia 55,2%   Brier 0,2094
#     cena minus 7%      deklaruje 53,0%   trafia 55,2%   Brier 0,2097
#     nasza liczba       deklaruje 69,0%   trafia 55,2%   Brier 0,2336
#
# Brier dla marż 0,03–0,07 jest nie do rozróżnienia (0,2110 vs 0,2111
# out-of-sample), więc jakości prognozy to nie zmienia — zmienia to, czy karta
# mówi prawdę o cenie. Walidacja czasowa (marża ze starszej połowy, sprawdzana
# na nowszej): cena po zdjęciu 3,9% daje 55,4% przy 55,8% realnych trafień,
# luka +0,4 pp.
#
# ⚑ CZEGO TO NIE ROBI — I TO JEST WAŻNIEJSZE OD TEGO, CO ROBI. Nie robi
# z typów okazji i NIE naprawia komunikatu karty. Zmierzone na liście z 13.08:
# przy marży z pomiaru waga schodzi z 0,10 na 0,05 (podłoga — pod uczciwą ceną
# nasza liczba nie wnosi już nic ponad rynek), szansa na karcie rośnie
# o medianę 1,1 pp, a dodatnią wartość ma nadal 0 z 31 typów.
#
# To NIE jest usterka do dalszego strojenia: dopóki karta pokazuje szansę
# ściągniętą do uczciwej ceny, „wartość" liczona wobec kursu Z marżą jest
# z definicji ujemna i równa mniej więcej marży. Ta liczba mówi wtedy o
# cenniku Superbetu, nie o typie — rozrzut na całej liście to −1,0…−3,3%.
# Decyzja, czy „wartość" ma w ogóle zostać na karcie typu, jest produktowa
# i należy do właściciela. Ta warstwa odpowiada wyłącznie za to, żeby liczba,
# do której ściągamy, pochodziła z rozliczeń, a nie z założenia.
#
# Realny zwrot epoki to −3,9% brutto i ta liczba się nie zmienia.
#
# CO TO ZAWIERA POZA MARŻĄ BUKMACHERA: błąd naszej SELEKCJI. Mierzymy
# „ile realnie wchodzi z tego, co wybieramy przy danej cenie", a nie marżę
# w oderwaniu — i to jest właściwa liczba na kartę, bo karta ma mówić, ile
# realnie wchodzi. Widać to per pasmo kursu (1,0–1,6: 2,2% · 1,6–1,9: 5,1% ·
# 1,9–2,3: 12,5% · 2,3+: −0,2%): pasmo 1,9–2,3 to nasza słabość selekcji,
# nie cennik Superbetu. Globalna liczba jest świadomym kompromisem —
# rozbicie per pasmo dopiero po tym, jak zobaczymy, czy się utrzymuje.
MARZA_SCIAGANIA_MIN_N = 200      # poniżej tylu rozliczeń zostaje domyślna
MARZA_SCIAGANIA_DOMYSLNA = betting.DEFAULT_ONE_SIDED_MARGIN
MARZA_SCIAGANIA_SHRINK_N0 = 200  # siła ciągnięcia do domyślnej przy małej próbie
MARZA_SCIAGANIA_SUFIT = 0.10     # wyżej niż to znaczyłoby błąd danych, nie marżę
# ⚑⚑ OSOBNO DRUŻYNY I ZAWODNICY (2026-10-18). Jedna marża na oba strumienie
# zakładała, że cennik jest ten sam — a nie jest. Księga uczony (rozliczone):
#   drużyny    n=19 759  marża 4,7%   (najlepszy Brier: 5%, w=0,05)
#   zawodnicy  n=25 581  marża 18,5%  (najlepszy Brier: 19%, w=0,30)
# Wspólna liczba wychodziła 10% (i siedziała na sufocie), więc karta
# zawodnika pokazywała 60,7% przy 54,6% trafień, a drużyny 60,0% przy 65,4%
# (pokazane od 14.09). Po rozbiciu: zawodnicy 56,9%, drużyny 62,3%, Brier
# lepszy w obu. 18,5% to NIE błąd danych: overy zawodników trafiają
# ~10–13 pp poniżej kursu w każdym paśmie — taki jest cennik propsów.
# Wybór typów się nie zmienia: półki i kolejność liczą `p_przed_sciagnieciem`.
MARZA_SCIAGANIA_SUFIT_STRUMIENIA = {"zawodnicy": 0.25}
STRUMIENIE_SCIAGANIA = ("druzyny", "zawodnicy")


def _strumien_sciagania(r: dict) -> str:
    """drużyny / zawodnicy — po kodzie rynku (stempel `ekran` nie dzieli
    strumieni: drużyna z „wysokich szans" ma ekran zawodniczy)."""
    return ("druzyny"
            if str(r.get("rynek_kod") or "").startswith(betting.PRZEDROSTKI_DRUZYNOWE)
            else "zawodnicy")


def sciaganie_uczony_strumieni(log: dict | None = None) -> dict[str, tuple[float, float]]:
    """{strumień: (waga, marża)} ściągania karty modelu uczonego — osobno
    drużyny i zawodnicy (patrz MARZA_SCIAGANIA_SUFIT_STRUMIENIA). Strumień bez
    własnej próby nie ma wpisu, czyli jego karta pokazuje liczbę modelu."""
    out: dict[str, tuple[float, float]] = {}
    for s in STRUMIENIE_SCIAGANIA:
        m = marza_sciagania(log, "uczony", s)
        w = waga_sciagania(log, m, "uczony", s)
        if w:
            out[s] = (w, m)
    return out


def _proba_ceny(log: dict | None = None,
                rachunek: str = "stary",
                strumien: str | None = None) -> list[tuple[float, float, float]]:
    """(p_model, kurs, wynik) z rozliczeń, na których uczy się ściąganie karty.

    Jedna próba dla marży i dla wagi — inaczej waga dobrałaby się pod inną
    skalę ceny, niż ta, do której faktycznie ściągamy.

    ⚑⚑ SEGMENTOWANE PO RACHUNKU (2026-08-18). Waga `w` odpowiada na pytanie
    „ile NASZEJ liczby warto zostawić obok ceny" — a to zależy od tego, CZYJA
    to liczba. Zmierzone na starym rachunku wyszło `w = 0,05`, czyli karta
    pokazywała w 95% cenę bukmachera; nic dziwnego, skoro stary rachunek
    zawyżał o 14 pp. Model uczony ma lukę −0,7 pp, więc jego waga jest INNYM
    pomiarem i mieszanie obu prób dałoby liczbę nieprawdziwą dla żadnego z nich.

    `rachunek="stary"` — typy starej maszynerii (domyślnie; tak liczy się waga
    dla nich). `"uczony"` — typy policzone modelem.
    `strumien` — "druzyny" / "zawodnicy" (patrz MARZA_SCIAGANIA_SUFIT_STRUMIENIA);
    None = oba razem, jak przed 18.10.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    chce_uczony = rachunek == "uczony"
    dane = []
    for r in log.values():
        if r.get("wynik") not in ("wygrany", "przegrany"):
            continue
        if r.get("sugestia") or r.get("zrodlo") or _z_martwej_epoki(r):
            continue
        if not r.get("kurs") or r.get("p_model") is None:
            continue
        if not _z_biezacej_epoki(r):
            continue
        if (not _stary_rachunek(r)) != chce_uczony:
            continue
        if strumien is not None and _strumien_sciagania(r) != strumien:
            continue
        dane.append((float(r["p_model"]), float(r["kurs"]),
                     1.0 if r["wynik"] == "wygrany" else 0.0))
    return dane


def marza_sciagania(log: dict | None = None,
                    rachunek: str = "stary",
                    strumien: str | None = None) -> float:
    """O ile cena bukmachera jest zawyżona wobec realnych trafień.

    Zwraca marżę jednostronną z rozliczeń, ściągniętą do domyślnej przy małej
    próbie. Przy braku danych zwraca domyślną, czyli zachowanie sprzed pomiaru.
    """
    log = widok_nauki(log)
    dane = _proba_ceny(log, rachunek, strumien)
    if not dane:
        return MARZA_SCIAGANIA_DOMYSLNA
    n = len(dane)
    sr_cena = sum(1.0 / kurs for _, kurs, _ in dane) / n
    if sr_cena <= 0:
        return MARZA_SCIAGANIA_DOMYSLNA
    traf = sum(y for *_, y in dane) / n
    m = 1.0 - traf / sr_cena
    # shrink do domyślnej: przy 200 rozliczeniach pomiar waży połowę, przy
    # 2000 — dziewięć dziesiątych. Bez tego marża skakałaby z tygodnia na
    # tydzień razem z serią wyników, a ona ma opisywać cennik, nie passę.
    m = ((n * m + MARZA_SCIAGANIA_SHRINK_N0 * MARZA_SCIAGANIA_DOMYSLNA)
         / (n + MARZA_SCIAGANIA_SHRINK_N0))
    sufit = MARZA_SCIAGANIA_SUFIT_STRUMIENIA.get(strumien or "", MARZA_SCIAGANIA_SUFIT)
    return round(min(max(m, 0.0), sufit), 4)


def waga_sciagania(log: dict | None = None,
                   marza: float | None = None,
                   rachunek: str = "stary",
                   strumien: str | None = None) -> float | None:
    """Ile NASZEJ liczby zostaje w szansie pokazywanej na karcie.

    Zwraca `w` z przedziału [PODLOGA, 1] albo None, gdy próba jest za mała —
    wtedy karta pokazuje liczbę bez zmian, jak dotąd.

    `marza` — cena, do której ściągamy (patrz `marza_sciagania`). Podajemy ją
    jawnie, żeby waga dobrała się pod TĘ SAMĄ cenę, do której karta zostanie
    ściągnięta w tym cyklu.
    """
    log = widok_nauki(log)
    if marza is None:
        marza = marza_sciagania(log, rachunek, strumien)
    dane = [
        (p, betting.implied_prob_one_sided(kurs, marza), y)
        for p, kurs, y in _proba_ceny(log, rachunek, strumien)
    ]
    if len(dane) < WAGA_SCIAGANIA_MIN_N:
        return None

    def _brier(w: float) -> float:
        return sum((_wymieszaj(pm, pr, w) - y) ** 2 for pm, pr, y in dane) / len(dane)

    kroki = [i * WAGA_KROK for i in range(int(1 / WAGA_KROK) + 1)]
    _, w_naj = min((_brier(w), w) for w in kroki)
    return round(max(w_naj, WAGA_SCIAGANIA_PODLOGA), 2)


def sciagnij_do_ceny(p_model: float, kurs: float, w: float,
                     marza: float | None = None) -> float:
    """Szansa pokazywana klientowi: nasza liczba ściągnięta do ceny.

    `marza` — cena, do której ściągamy. Cykl podaje ją z pomiaru rozliczeń
    (`marza_sciagania`); bez niej zostaje domyślna, czyli zachowanie sprzed
    pomiaru. Funkcja NIE czyta księgi sama — inaczej każde wywołanie w środku
    pętli typów byłoby osobnym zapytaniem do Supabase.

    Ta sama marża musi jechać do wszystkich pochodnych karty (wartość, uczciwy
    kurs, przewaga), inaczej karta ściąga się do jednej ceny, a ocenia wobec
    innej — patrz nota przy `MARZA_SCIAGANIA_MIN_N`.
    """
    if marza is None:
        marza = MARZA_SCIAGANIA_DOMYSLNA
    return _wymieszaj(
        float(p_model),
        betting.implied_prob_one_sided(float(kurs), float(marza)),
        float(w),
    )


def waga_rynku_pomiar(log: dict | None = None) -> dict[str, dict]:
    """Per (rynek, strona): jaka waga NASZEJ liczby dałaby najlepszą prognozę.

    Zwraca {"team_corners|ponizej": {"n":.., "w":.., "brier_w":.., "brier_model":..,
    "brier_kurs":.., "roi":..}}. `w` bliskie 0 = cena wie lepiej; bliskie 1 =
    nasza liczba wnosi informację.

    POMIAR, NIE BRAMA. Typy pomiarowe (odrzucone przy progu) wchodzą do próby
    świadomie: bez nich mierzylibyśmy wyłącznie to, co sami wybraliśmy, czyli
    czub własnego rozkładu — a to jest dokładnie ten błąd selekcji, który od
    miesiąca zawyża deklarację.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    grupy: dict[str, list] = {}
    for r in log.values():
        if r.get("wynik") not in ("wygrany", "przegrany"):
            continue
        if r.get("sugestia") or r.get("zrodlo") or _z_martwej_epoki(r):
            continue
        if not r.get("kurs") or r.get("p_model") is None:
            continue
        if not _z_biezacej_epoki(r):
            continue
        grupy.setdefault(f"{r.get('rynek_kod')}|{r.get('strona')}", []).append(r)

    out: dict[str, dict] = {}
    kroki = [i * WAGA_KROK for i in range(int(1 / WAGA_KROK) + 1)]
    for klucz, grp in grupy.items():
        if len(grp) < WAGA_MIN_N:
            continue
        dane = [
            (float(r["p_model"]),
             betting.implied_prob_one_sided(float(r["kurs"])),
             1.0 if r["wynik"] == "wygrany" else 0.0,
             float(r["kurs"]))
            for r in grp
        ]
        def _brier(w: float) -> float:
            return sum((_wymieszaj(pm, pr, w) - y) ** 2 for pm, pr, y, _ in dane) / len(dane)
        brier_w, w_naj = min((_brier(w), w) for w in kroki)
        out[klucz] = {
            "n": len(grp),
            "w": round(w_naj, 2),
            "brier_w": round(brier_w, 4),
            "brier_model": round(_brier(1.0), 4),
            "brier_kurs": round(_brier(0.0), 4),
            "roi": round(sum((k - 1.0) if y else -1.0 for _, _, y, k in dane) / len(dane), 3),
        }
    return out


def przewaga_rynkow(log: dict | None = None,
                    teraz: int | None = None) -> dict[str, dict]:
    """Per (rynek, strona): o ile nasza prognoza bije prognozę z kursu.

    Zwraca `{"team_goals|ponizej": {"n":.., "brier_model":.., "brier_kurs":..,
    "przewaga":..}}`. `przewaga` dodatnia = wiemy więcej niż bukmacher.

    Wynik jest TŁUMIONY wielkością próby (`n/(n+MIN_N)`), żeby rynek z 26
    rozliczeniami nie przeskakiwał rynku ze 130 na jednym dobrym tygodniu.
    Rynki poniżej progu nie trafiają do wyniku wcale — czyli w sortowaniu
    dostają zero i lądują MIĘDZY tymi, które biją cenę, a tymi, które
    przegrywają. Brak danych nie jest winą.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    od_ts = (teraz or int(time.time())) - PRZEWAGA_OKNO_S
    grupy: dict[tuple, list] = {}
    for r in log.values():
        if r.get("wynik") not in ("wygrany", "przegrany"):
            continue
        if r.get("sugestia") or r.get("odrzucony") or r.get("zrodlo"):
            continue
        # tylko model uczony z ostatnich 30 dni — patrz `_nowy_model`
        if not _nowy_model(r) or int(r.get("kickoff_ts") or 0) < od_ts:
            continue
        if not r.get("kurs") or not r.get("p_model"):
            continue
        if _z_martwej_epoki(r) or not _z_biezacej_epoki(r):
            continue
        try:
            kurs = float(r["kurs"])
        except (TypeError, ValueError):
            continue
        if kurs <= 1.0:
            continue
        grupy.setdefault((r.get("rynek_kod"), r.get("strona")), []).append(r)

    out: dict[str, dict] = {}
    for (rynek, strona), v in grupy.items():
        if len(v) < PRZEWAGA_MIN_N:
            continue
        b_model = b_kurs = 0.0
        for r in v:
            trafil = 1.0 if r["wynik"] == "wygrany" else 0.0
            b_model += (float(r["p_model"]) - trafil) ** 2
            b_kurs += (
                betting.implied_prob_one_sided(float(r["kurs"])) - trafil
            ) ** 2
        n = len(v)
        b_model /= n
        b_kurs /= n
        # RÓŻNICA PER ZAKŁAD I JEJ BŁĄD STANDARDOWY. Bez tego nie da się
        # odróżnić „rynek jest gorszy" od „mieliśmy pechowy tydzień": ta sama
        # różnica 0,03 przy 20 rozliczeniach to szum, a przy 150 to wyrok.
        roznice = []
        for r in v:
            trafil = 1.0 if r["wynik"] == "wygrany" else 0.0
            roznice.append(
                (betting.implied_prob_one_sided(float(r["kurs"])) - trafil) ** 2
                - (float(r["p_model"]) - trafil) ** 2
            )
        srednia = sum(roznice) / n
        war = (sum((x - srednia) ** 2 for x in roznice) / (n - 1)) if n > 1 else 0.0
        se = math.sqrt(war / n) if war > 0 else 0.0
        out[f"{rynek}|{strona}"] = {
            "rynek_kod": rynek, "strona": strona, "n": n,
            "brier_model": round(b_model, 4),
            "brier_kurs": round(b_kurs, 4),
            # dodatnia = nasza prognoza lepsza; tłumiona próbą
            "przewaga": round((b_kurs - b_model) * (n / (n + PRZEWAGA_MIN_N)), 4),
            "roznica": round(srednia, 4),
            "blad_std": round(se, 4),
            # ile błędów standardowych od zera — to jest liczba, na której
            # opiera się decyzja o ukryciu (patrz `rynki_do_ukrycia`)
            "se": round(srednia / se, 2) if se else 0.0,
        }
    return out


# --- KIEDY RYNEK ZNIKA ZE STRONY (decyzja usera 2026-08-01) ----------------
#
# User: „jak coś tragicznie nie wchodzi to ma być ukryte do czasu dopracowania,
# ale jak coś raz na jakiś czas nie wejdzie to ma się pokazywać".
#
# To są DWA RÓŻNE PYTANIA i do 01.08 mierzyliśmy oba jednym, złym narzędziem —
# ROI, który skacze po dwóch pechowych weekendach. Tutaj decyduje ISTOTNOŚĆ
# STATYSTYCZNA różnicy wobec ceny bukmachera, więc próg sam się dostosowuje,
# gdy próba rośnie: przy 20 rozliczeniach nie ukryje nic, przy 150 wystarczy
# umiarkowana różnica.
#
# CZEMU 2,5 A NIE 2,0 BŁĘDU: testujemy kilkanaście rynków naraz, więc przy
# progu 2,0 mniej więcej co drugi miesiąc ukrywalibyśmy coś przez przypadek.
# Ukrycie jest kierunkiem szkodliwym (zabiera produkt), więc kosztuje więcej
# niż zostawienie słabego rynku na liście.
#
# WYJŚCIE TRUDNIEJSZE NIŻ POWRÓT — histereza. Rynek wraca, gdy tylko podniesie
# się do −1 błędu; nie musi udowadniać przewagi. Dzięki temu nie miota się.
#
# UKRYTY RYNEK DALEJ SIĘ UCZY: typy z niego lecą do księgi jako
# `poza_publikacja`, rozliczają się i zasilają ten sam pomiar — więc ma jak
# udowodnić poprawę. To była największa wada starej kwarantanny po ROI.
UKRYCIE_SE = -2.5           # poniżej tylu błędów standardowych -> ukryj
POWROT_SE = -1.0            # powyżej tylu -> wróć na stronę
UKRYCIE_MIN_N = 60          # przy mniejszej próbie sam błąd std jest niestabilny
UKRYCIE_DNI = 3             # tyle dni z rzędu musi się utrzymać

# SAMA ISTOTNOŚĆ NIE WYSTARCZY — DRUGI WARUNEK, NA ROZMIAR RÓŻNICY (2026-08-03).
#
# `se` to różnica podzielona przez jej błąd standardowy, a ten maleje jak √n.
# Przy STAŁEJ, choćby maleńkiej stracie do ceny bukmachera `se` rośnie więc
# z próbą bez końca i KAŻDY rynek, który nie bije kursu, prędzej czy później
# przekroczy −2,5. To nie jest hipoteza, tylko arytmetyka — a jej skutkiem jest
# strona, która z miesiąca na miesiąc pustoszeje sama z siebie, choć nic się
# nie pogorszyło.
#
# Zmierzone 2026-08-03, i to zmierzone w ostatniej chwili:
#     shots|powyzej         n=156  se −2,91  różnica −0,026   (już ukryty)
#     team_corners|ponizej  n=216  se −2,78  różnica −0,025   <-- KWALIFIKUJE SIĘ
#     team_goals|ponizej    n=164  se −0,65  różnica −0,005
# Rożne „poniżej" to dziś 7 z 18 typów na stronie i 178 publikacji w historii.
# Dzieliły je od automatycznego zniknięcia najwyżej trzy dni, a jego powodem
# byłoby „jesteśmy o 0,025 Briera gorsi od kursu, za to bardzo dokładnie".
#
# User prosił o ukrywanie tego, co „TRAGICZNIE nie wchodzi". Tragedia to rozmiar,
# nie precyzja pomiaru — więc rynek musi być jednocześnie istotnie gorszy
# I WYRAŹNIE gorszy. Próg 0,05 to dwukrotność strat, które dziś widzimy na
# rynkach roboczych; przy Brierze rzędu 0,22 oznacza „gorsi o ponad 20%".
#
# Świadomie NIE dotykamy warunku POWROTU: rynek już ukryty wychodzi na starych
# zasadach (histereza), więc ta zmiana nikomu nagle nie przywraca produktu —
# tylko przestaje go zabierać bez powodu.
UKRYCIE_MIN_ROZNICA = -0.05  # o tyle Briera trzeba być gorszym, żeby zniknąć


def rynki_do_ukrycia(
    teraz: dict[str, dict] | None = None, hist: dict | None = None,
    juz_ukryte: set[str] | None = None,
) -> set[str]:
    """Klucze `rynek|strona`, które schodzą ze strony. Patrz komentarz wyżej.

    `juz_ukryte` włącza histerezę: rynek raz ukryty zostaje, dopóki nie
    poprawi się do `POWROT_SE`.
    """
    if teraz is None:
        teraz = przewaga_rynkow()
    juz_ukryte = set(juz_ukryte or ())
    out: set[str] = set()
    for klucz, v in (teraz or {}).items():
        se = float(v.get("se") or 0.0)
        if klucz in juz_ukryte:
            # histereza: wychodzi dopiero po realnej poprawie
            if se < POWROT_SE:
                out.add(klucz)
            continue
        if v.get("n", 0) < UKRYCIE_MIN_N or se > UKRYCIE_SE:
            continue
        # ...i musi być gorszy WYRAŹNIE, nie tylko wiarygodnie —
        # patrz UKRYCIE_MIN_ROZNICA (bez tego strona pustoszeje sama)
        if float(v.get("roznica") or 0.0) > UKRYCIE_MIN_ROZNICA:
            continue
        # ...i musi się utrzymać: jeden dzień to za mało na wyrok
        dni_zle = 1
        for dzien in sorted(hist or {}, reverse=True)[1:UKRYCIE_DNI]:
            wpis = ((hist[dzien] or {}).get("rynki") or {}).get(klucz)
            if wpis and float(wpis.get("se") or 0.0) <= UKRYCIE_SE:
                dni_zle += 1
        if hist and dni_zle >= UKRYCIE_DNI:
            out.add(klucz)
        elif not hist:
            # brak historii (pierwsze dni po wdrożeniu) — nie ukrywamy w ciemno
            continue
    return out


# PASMA CENY — drugi wymiar tego samego pytania (2026-08-01, zgłoszenie usera:
# „model ma znajdować pewne typy przy kursach 1,3 / 1,5 / 1,9 / 2,5 / 3").
#
# Zmierzone na 570 rozliczeniach: przewaga NIE rozkłada się równo po cenie.
#     1,19-1,35   cena mówi 74,1%, wchodzi 73,5%  -> bukmacher trafia CO DO
#                 PUNKTU; my mówimy 82,4% i tylko dokładamy szum
#     3,00-6,00   cena mówi 28,7%, wchodzi 44,8%  -> TU bijemy cenę (+25,6% ROI)
# Na drużynowych w paśmie 3,0+ cena mówi 29%, a wchodzi 52,6%.
#
# Stąd zasada: pasmo ceny wchodzi na listę wtedy, gdy UDOWODNI, że jesteśmy
# w nim lepsi od bukmachera — dokładnie tak samo jak rynek. Dziś to 3,0+;
# gdy model się poprawi, dojdą niższe. Nic nie jest zamknięte na stałe.
#
# CZEMU OSOBNO, A NIE JAKO TRZECI WYMIAR OBOK RYNKU I STRONY: rynek × strona
# × pasmo to ~54 komórki na 570 rozliczeń, czyli prawie wszystkie poniżej progu
# istotności. Mierzymy więc dwa sygnały niezależnie i sumujemy je przy
# układaniu listy.
PASMA_CENY = ((1.19, 1.35), (1.35, 1.60), (1.60, 1.90),
              (1.90, 2.30), (2.30, 3.00), (3.00, 6.01))


def przewaga_pasm(log: dict | None = None,
                  teraz: int | None = None) -> dict[str, dict]:
    """To samo co `przewaga_rynkow`, ale w przekroju PASM CENY.

    Klucz to `"1.9-2.3"`. Dodatnia `przewaga` = w tym przedziale kursowym
    nasza liczba jest lepsza od ceny bukmachera.
    """
    if log is None:
        log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    od_ts = (teraz or int(time.time())) - PRZEWAGA_OKNO_S
    rek = []
    for r in log.values():
        if r.get("wynik") not in ("wygrany", "przegrany"):
            continue
        if r.get("sugestia") or r.get("odrzucony") or r.get("zrodlo"):
            continue
        if not _nowy_model(r) or int(r.get("kickoff_ts") or 0) < od_ts:
            continue
        if not r.get("kurs") or not r.get("p_model") or _z_martwej_epoki(r):
            continue
        if not _z_biezacej_epoki(r):
            continue
        try:
            kurs = float(r["kurs"])
        except (TypeError, ValueError):
            continue
        if kurs > 1.0:
            rek.append((r, kurs))

    out: dict[str, dict] = {}
    for lo, hi in PASMA_CENY:
        v = [r for r, k in rek if lo <= k < hi]
        if len(v) < PRZEWAGA_MIN_N:
            continue
        b_model = b_kurs = 0.0
        trafione = 0
        for r in v:
            trafil = 1.0 if r["wynik"] == "wygrany" else 0.0
            trafione += int(trafil)
            b_model += (float(r["p_model"]) - trafil) ** 2
            b_kurs += (
                betting.implied_prob_one_sided(float(r["kurs"])) - trafil
            ) ** 2
        n = len(v)
        b_model /= n
        b_kurs /= n
        out[f"{lo}-{hi}"] = {
            "od": lo, "do": hi, "n": n,
            "hit": round(trafione / n, 4),
            "brier_model": round(b_model, 4),
            "brier_kurs": round(b_kurs, 4),
            "przewaga": round((b_kurs - b_model) * (n / (n + PRZEWAGA_MIN_N)), 4),
        }
    return out


# --- HISTORIA POMIARU: bez niej etap 3 jest zgadywanką ------------------
#
# Sam pomiar „czy bijemy cenę" mówi, gdzie jesteśmy DZIŚ. Do roboty na
# najbliższy miesiąc potrzebny jest KIERUNEK: dołożyliśmy potwierdzone składy —
# czy `shots|powyzej` drgnęło? Bez zapisanej historii pytanie jest bez
# odpowiedzi, bo nie ma z czym porównać, a pamięć ludzka po tygodniu
# podpowiada to, w co chcemy wierzyć.
#
# Stempel jest DZIENNY, nie na cykl: cykl chodzi kilkanaście razy dziennie,
# a pomiar rusza się o ułamki promila między przebiegami — szesnaście prawie
# identycznych wpisów dziennie tylko zaśmieciłoby klucz.
PRZEWAGA_HISTORIA_KLUCZ = "przewaga_historia"
PRZEWAGA_HISTORIA_DNI = 180


def zapisz_przewage(
    rynki: dict[str, dict], pasma: dict[str, dict], dzien: str | None = None,
    ukryte: set[str] | None = None,
) -> bool:
    """Dopisz dzienny stempel pomiaru przewagi. True = zapisano.

    Odczyt-modyfikacja-zapis przez `get_key_ok`: przy nieudanym odczycie NIE
    zapisujemy, żeby jeden timeout nie skasował historii (patrz supa).
    """
    if not rynki and not pasma:
        return False
    dzien = dzien or time.strftime("%Y-%m-%d")
    stary, ok = get_key_ok_przewagi()
    if not ok:
        print("Historia przewagi: odczyt padł, nie zapisuję")
        return False
    hist = dict(stary or {})
    hist[dzien] = {
        "ts": int(time.time()),
        "rynki": {k: {"n": v["n"], "przewaga": v["przewaga"],
                      "brier_model": v["brier_model"],
                      "brier_kurs": v["brier_kurs"],
                      # `se` jest tu OBOWIAZKOWE: na nim opiera sie warunek
                      # „utrzymuje sie od 3 dni" w `rynki_do_ukrycia`
                      "se": v.get("se", 0.0)}
                  for k, v in (rynki or {}).items()},
        "pasma": {k: {"n": v["n"], "hit": v["hit"], "przewaga": v["przewaga"],
                      "brier_model": v["brier_model"],
                      "brier_kurs": v["brier_kurs"]}
                  for k, v in (pasma or {}).items()},
        # ktore rynki byly ukryte tego dnia — stad histereza bierze stan
        # poprzedni, zeby rynek nie wracal i nie znikal co cykl
        "ukryte": sorted(ukryte or ()),
    }
    # przytnij do ostatnich N dni — klucz ma rosnąć liniowo i wolno
    for stary_dzien in sorted(hist)[:-PRZEWAGA_HISTORIA_DNI]:
        del hist[stary_dzien]
    return supa.put_key(PRZEWAGA_HISTORIA_KLUCZ, hist)


def get_key_ok_przewagi():
    """Wydzielone, żeby test mógł podmienić samo źródło historii."""
    return supa.get_key_ok(PRZEWAGA_HISTORIA_KLUCZ)


def trend_przewagi(dni: int = 7, hist: dict | None = None) -> dict[str, dict]:
    """Porównanie dzisiejszego pomiaru z pomiarem sprzed `dni` dni.

    Zwraca `{"team_goals|ponizej": {"teraz":.., "bylo":.., "zmiana":..,
    "n_teraz":.., "n_bylo":..}}` — dla rynków i pasm razem, bo w tym pytaniu
    („czy idzie w dobrą stronę") jedno i drugie czyta się tak samo.
    """
    if hist is None:
        hist = get_key_ok_przewagi()[0] or {}
    if not hist:
        return {}
    dni_lista = sorted(hist)
    teraz_klucz = dni_lista[-1]
    # najbliższy wpis NIE NOWSZY niż `dni` wstecz; gdy historia jest krótsza,
    # bierzemy najstarszy, jaki mamy — lepiej porównać z czymkolwiek niż milczeć
    prog = time.strftime(
        "%Y-%m-%d", time.localtime(time.time() - dni * 86400)
    )
    starsze = [d for d in dni_lista if d <= prog]
    bylo_klucz = starsze[-1] if starsze else dni_lista[0]
    if bylo_klucz == teraz_klucz:
        return {}
    out: dict[str, dict] = {}
    for sekcja in ("rynki", "pasma"):
        teraz = (hist[teraz_klucz] or {}).get(sekcja) or {}
        bylo = (hist[bylo_klucz] or {}).get(sekcja) or {}
        for k, v in teraz.items():
            b = bylo.get(k)
            out[k] = {
                "sekcja": sekcja,
                "teraz": v.get("przewaga"),
                "n_teraz": v.get("n"),
                "bylo": (b or {}).get("przewaga"),
                "n_bylo": (b or {}).get("n"),
                "zmiana": (round(v["przewaga"] - b["przewaga"], 4)
                           if b and v.get("przewaga") is not None
                           and b.get("przewaga") is not None else None),
                "od": bylo_klucz, "do": teraz_klucz,
            }
    return out


def przewaga_pasma_dla(kurs, pasma: dict[str, dict] | None) -> float:
    """Przewaga pasma, w którym leży ten kurs (0.0 = nie wiemy)."""
    if not pasma or not kurs:
        return 0.0
    try:
        k = float(kurs)
    except (TypeError, ValueError):
        return 0.0
    for v in pasma.values():
        if float(v["od"]) <= k < float(v["do"]):
            return float(v.get("przewaga") or 0.0)
    return 0.0


def urealnij_p(p: float, delta: float) -> float:
    """Szansa po korekcie pokazywanej (delta w skali logitowej)."""
    if not delta:
        return float(p)
    p = min(max(float(p), 1e-6), 1.0 - 1e-6)
    return 1.0 / (1.0 + math.exp(-(_logit(p) + delta)))


def kupon_do_pokazania(
    k: dict,
    urealnienie: dict[str, float] | None = None,
    sciaganie: tuple[float, float] | None = None,
    sciaganie_uczony: tuple[float, float] | None = None,
) -> dict:
    """Kupon z logu przygotowany do POKAZANIA — wartość przeliczona od nowa.

    JEDNA FUNKCJA DLA WSZYSTKICH PISARZY KLUCZA `kupony` (2026-08-01).
    Wcześniej mieszkała jako funkcja zagnieżdżona w `build_wc_fast`, więc
    stosował ją WYŁĄCZNIE duży cykl — a klucz `kupony` zapisuje też lekki job
    rozliczeniowy (`rozlicz_only`), co 20 minut, prosto z logu. Skutek zmierzony
    na produkcji: naprawa wartości netto z `d6df2d8` żyła na stronie około
    półtorej godziny, po czym lekki job przywracał kłamiące liczby (kupon 18–25
    znów pokazywał netto **+72,8%** przy wartości brutto −10,6%).

    Reguła, która z tego wynika: klucz widoku ma jedną funkcję normalizującą,
    nie jedną na job. Kto zapisuje `kupony`, woła to.

    Co robi:
    * WARTOŚĆ OD NOWA Z ZAMROŻONYCH LICZB. Kupony żyją w logu tygodniami, więc
      obok siebie leżą rekordy zamrożone przez różne wersje kodu. Jedna z nich
      korygowała `ev_pct`, ale zostawiała `ev_netto` policzone ze surowej
      szansy. Przeliczenie z `p_model` i `kurs_laczny` gwarantuje, że trzy
      liczby na karcie (szansa, kurs, wartość) zawsze się zgadzają.
    * SZANSA LEGÓW jak na liście typów — żeby ten sam typ nie pokazywał dwóch
      różnych szans dwa kliknięcia od siebie. Sam kupon ma WŁASNE urealnienie
      (`kupony._urealnij_szanse`), więc jego `p_model` zostaje nietknięte.

    ⚑ LICZBA POKAZYWANA IDZIE W OSOBNYM POLU (2026-08-13). Do dziś nadpisywała
    `p_model` lega, a od 12.08 lista typów przeszła jeszcze jedną warstwę
    (ściągnięcie do ceny, `sciagnij_do_ceny`), której kupon nie miał — więc
    obietnica z punktu wyżej przestała być prawdziwa. Teraz leg niesie OBIE
    liczby: `p_model` (surowa, na niej składa się kupon — tu i w generatorze
    na żądanie, parytet z `build_kupony`) oraz `p_pokaz` (to, co widzi user).
    `sciaganie` to (waga, marża) z tego samego cyklu; bez niej `p_pokaz`
    kończy się na urealnieniu, czyli na zachowaniu sprzed tej zmiany.

    Dotyczy WYŁĄCZNIE tego, co pokazujemy — log kuponów zostaje surowy.

    ⚑ LEG MODELU UCZONEGO JAK NA LIŚCIE (2026-10-05). Lista typów nie nakłada
    na liczbę modelu `urealnienie` (uczone na STARYM rachunku, patrz
    `build_wc_fast._urealnij_do_pokazania`) i ściąga ją do ceny WŁASNĄ wagą
    (`sciaganie_uczony`; None = bez ściągania). Leg kuponu robił oba kroki
    starymi liczbami — ten sam typ miał dwie różne szanse dwa kliknięcia od
    siebie. Rozpoznanie rachunku: `_stary_rachunek`.
    """
    p_k = k.get("p_model")
    kurs_k = k.get("kurs_laczny")
    if p_k and kurs_k:
        k = {
            **k,
            "ev_pct": round((float(p_k) * float(kurs_k) - 1.0) * 100.0, 1),
            "ev_netto": round(betting.ev_pct(
                float(p_k), float(kurs_k), k.get("tryb_podatku")), 1),
        }
    if not urealnienie and not sciaganie and not sciaganie_uczony:
        return k

    def _pokaz(l: dict) -> dict:
        if not l.get("p_model"):
            return l
        stary = _stary_rachunek(l)
        p = float(l["p_model"])
        if stary:
            p = urealnij_p(p, (urealnienie or {}).get(_strumien(l), 0.0))
        sc = sciaganie if stary else sciaganie_uczony
        if isinstance(sc, dict):     # model uczony: osobno drużyny i zawodnicy
            sc = sc.get(_strumien_sciagania(l))
        if sc and l.get("kurs"):
            waga, marza = sc
            p = sciagnij_do_ceny(p, float(l["kurs"]), float(waga), float(marza))
        return {**l, "p_pokaz": round(p, 4)}

    return {**k, "legi": [_pokaz(l) for l in k.get("legi", [])]}


# ⚑ MAPA KALIBRACJI ZAMROŻONA (2026-08-11, warunek wdrożenia V2) ------------
#
# `compute_bias_full` jest regulatorem ze sprzężeniem zwrotnym, który NIE
# ODEJMUJE WŁASNEJ POPRZEDNIEJ KOREKTY. Uczy się na `p_model` zamrożonym
# w księdze, a to `p` już zawiera deltę z chwili publikacji — w odróżnieniu
# od `korekta_strumienia`, gdzie `_p_surowe` tę deltę zdejmuje. Stempla
# `kal_rynek` do niedawna nie było, więc nie dało się jej odjąć nawet chcąc.
#
# Objaw, po którym to widać: w wersji sprzed naprawy znaku WSZYSTKIE duże
# rynki drużynowe siedziały dokładnie na dolnym capie (team_corners −0,800,
# team_shots −0,800). Regulator piął się do sufitu, bo mierzył błąd resztkowy
# po własnej korekcie i publikował go jako korektę pełną.
#
# Do czasu przebudowy tej pętli mapa jest ZAMROŻONA na wartościach
# z zatwierdzonego replayu. Cykl ją czyta, ale nie przelicza — regulator nie
# może więc narastać na własnym ogonie, a każdy typ V2 dostaje deltę, którą
# da się wskazać palcem w pliku.
#
# ODMROŻENIE: skasować plik albo ustawić KALIBRACJA_ZAMROZONA=False — wtedy
# wraca liczenie co cykl. Nie robić tego przed naprawą pętli.
KALIBRACJA_ZAMROZONA = True
_PLIK_KALIBRACJI = (
    Path(__file__).resolve().parent.parent / "kalibracja_zamrozona.json"
)


def kalibracja_zamrozona() -> dict[str, dict] | None:
    """Zatwierdzona mapa kalibracji z pliku — albo None, gdy jej nie ma.

    Zwraca tylko mapę zgodną z BIEŻĄCĄ `WERSJA_KALIBRACJI`: plik z innej
    wersji jest po cichu ignorowany, żeby podbicie wersji nie odziedziczyło
    delt policzonych dla innego rachunku.
    """
    if not KALIBRACJA_ZAMROZONA:
        return None
    # ⚑ FAIL-CLOSED, NIE FAIL-OPEN (audyt 2026-08-11).
    #
    # Pierwsza wersja tej funkcji przy braku/uszkodzeniu pliku wracała `None`,
    # a `market_bias` szło wtedy dalej do `compute_bias_full` — czyli awaria
    # pliku PO CICHU przywracała regulator, który zamrożenie miało wyłączyć,
    # i to bez śladu w logu poza jednym zdaniem. Skutek byłby dokładnie
    # odwrotny do zamiaru: im gorzej z artefaktem, tym większa swoboda
    # mechanizmu, któremu nie ufamy.
    #
    # Odkąd tryb jest włączony, brak poprawnej mapy PRZERYWA cykl. Cykl ubity
    # nic nie publikuje, więc strona zostaje przy poprzednich danych — to jest
    # bezpieczniejsze niż wypuszczenie listy policzonej regulatorem, który
    # uczy się na `p` zawierającym jego własną poprzednią korektę.
    if not _PLIK_KALIBRACJI.exists():
        raise RuntimeError(
            f"kalibracja zamrożona (KALIBRACJA_ZAMROZONA=True), a pliku "
            f"{_PLIK_KALIBRACJI.name} nie ma — cykl przerwany, żeby nie "
            "wrócić po cichu do regulatora dynamicznego"
        )
    try:
        dane = json.loads(_PLIK_KALIBRACJI.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError(
            f"kalibracja zamrożona: {_PLIK_KALIBRACJI.name} nieczytelny ({e})"
        ) from e
    if dane.get("wersja_kalibracji") != betting.WERSJA_KALIBRACJI:
        raise RuntimeError(
            f"kalibracja zamrożona: plik z wersji "
            f"{dane.get('wersja_kalibracji')}, a produkt jedzie na "
            f"{betting.WERSJA_KALIBRACJI} — przeliczyć mapę i podmienić plik"
        )
    bias = dane.get("bias")
    if not bias:
        raise RuntimeError(
            f"kalibracja zamrożona: {_PLIK_KALIBRACJI.name} nie zawiera mapy "
            "`bias` — pusta mapa znaczy „brak korekt”, a tego nie chcemy "
            "opublikować przez przypadek"
        )
    return bias


def market_bias() -> dict[str, dict]:
    """Korekty kalibracyjne (puste, gdy brak danych/env).

    Najpierw zamrożona mapa z pliku — patrz `kalibracja_zamrozona`. Dopiero
    gdy jej nie ma, liczymy z księgi.
    """
    zamrozona = kalibracja_zamrozona()
    if zamrozona is not None:
        print(f"Kalibracja: mapa ZAMROŻONA z pliku ({len(zamrozona)} rynków, "
              f"wersja {betting.WERSJA_KALIBRACJI}) — regulator nie przelicza "
              "jej co cykl (patrz KALIBRACJA_ZAMROZONA)")
        return zamrozona
    log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    return compute_bias_full(log)


def market_bias_sugestie() -> dict[str, dict]:
    """Osobna kalibracja sugestii STS — liczona wyłącznie z rozliczonych
    sugestii, z szerszym capem w dół (przeszacowania rzędu 20 pp)."""
    log = _migruj_log(supa.get_key("typy_log") or {})
    log = widok_nauki(log)
    return compute_bias_full(log, sugestie=True, cap=SUGESTIA_BIAS_CAP_LOGIT)


def compute_wagi_zaufania(log: dict) -> dict[str, dict]:
    """Pomiar zaufania do p_model per KUBEŁEK PEWNOŚCI (wysoka/średnia).

    Dla rozliczonych, publikowanych typów z kursem porównujemy: średnie
    p_model (deklarację modelu), średnią cenę rynku po devigu i realny
    hit-rate. Składanie kuponów miesza p_model z ceną rynku log-liniowo
    (kupony._p_skladania: p^w * r^(1-w)), więc DOCELOWĄ wagę w — taką, przy
    której mieszanka średnio trafiałaby w realny hit — wyznacza wprost:

        w* = (ln hit − ln r̄) / (ln p̄ − ln r̄)

    Zwraca surowy pomiar per kubełek {n, sr_p, sr_rynek, hit, w_cel};
    shrink do wag bazowych i cap stosuje kupony.wagi_zaufania_z_pomiaru
    (ten sam wzorzec co kary korelacji z diagnostyki).
    """
    log = widok_nauki(log)
    out: dict[str, dict] = {}
    for kubelek in ("wysoka", "srednia"):
        grp = [
            r for r in log.values()
            if r.get("wynik") in ("wygrany", "przegrany")
            and not r.get("sugestia") and not r.get("odrzucony")
            and _z_modelu(r)   # waga zaufania dotyczy p_model, nie drabinek
            and _nowy_model(r)   # składa kupony z liczby modelu
            and r.get("kurs") and float(r["kurs"]) > 1.0
            and (r.get("pewnosc") or "srednia") == kubelek
            and _z_biezacej_epoki(r)   # mundial to archiwum, nie nauczyciel
        ]
        n = len(grp)
        if n < 5:
            continue
        sr_p = sum(float(r["p_model"]) for r in grp) / n
        sr_rynek = sum(
            betting.implied_prob_one_sided(float(r["kurs"])) for r in grp
        ) / n
        hit = sum(1 for r in grp if r["wynik"] == "wygrany") / n
        rec = {
            "n": n, "sr_p": round(sr_p, 3),
            "sr_rynek": round(sr_rynek, 3), "hit": round(hit, 3),
        }
        mianownik = math.log(max(sr_p, 1e-6)) - math.log(max(sr_rynek, 1e-6))
        if abs(mianownik) > 1e-3 and 0.0 < hit < 1.0:
            w = (math.log(hit) - math.log(max(sr_rynek, 1e-6))) / mianownik
            # w>1 = model lepszy niż sam deklaruje (rzadkie), w<0 = gorszy
            # niż rynek; sensowny zakres ucinamy, resztę robi shrink+cap
            rec["w_cel"] = round(min(max(w, 0.0), 1.2), 3)
        out[kubelek] = rec
    return out


def compute_diagnostyka(log: dict) -> dict:
    """Samokontrola modelu z rozliczeń: Brier / log-loss per kategoria typów.

    Kategorie nie wykluczają się (typ bywa matchup i pewniak naraz);
    "zwykle" = bez żadnej flagi specjalnej. Dodatkowo skuteczność sygnałów
    składu — P(zagrał | sygnał XI) — do przyszłej kalibracji modelu minut
    (od n>=40 na sygnał można zastąpić ręczne wagi zmierzonymi).
    """
    # typy pomiarowe (odrzucone przy progu) NIE wchodzą do kategorii jakości
    # modelu — mają własną kategorię porównawczą niżej
    wszystkie_settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany") and _z_modelu(r)
    ]
    settled = [r for r in wszystkie_settled if not r.get("odrzucony")]

    def _stats(grp: list[dict]) -> dict | None:
        n = len(grp)
        if not n:
            return None
        brier = ll = 0.0
        traf = 0
        for r in grp:
            p = min(max(float(r["p_model"]), 1e-6), 1.0 - 1e-6)
            y = 1.0 if r["wynik"] == "wygrany" else 0.0
            brier += (p - y) ** 2
            ll += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
            traf += int(y)
        sr_p = sum(float(r["p_model"]) for r in grp) / n
        return {
            "n": n, "trafione": traf, "hit": round(traf / n, 3),
            "sr_p": round(sr_p, 3),
            "brier": round(brier / n, 4), "logloss": round(ll / n, 4),
        }

    FLAGI = ("sugestia", "matchup", "matchup_styl", "rotacja",
             "wyzsza_linia", "miekka_linia")
    kategorie = {
        "wszystkie": settled,
        "zwykle": [r for r in settled if not any(r.get(f) for f in FLAGI)],
        "matchup": [r for r in settled if r.get("matchup")],
        # pełne matchupy STYLU (model/styl.py + matchup.py) — mierzone osobno
        # od "matchup" (profil koncesji rywala); wdrożone 2026-07-14, ocena
        # czy analogie stylu zarabiają możliwa dopiero od n>=~25
        "matchup_styl": [r for r in settled if r.get("matchup_styl")],
        "rotacja": [r for r in settled if r.get("rotacja")],
        "wyzsza_linia": [r for r in settled if r.get("wyzsza_linia")],
        # mocna wyższa linia (18.09): ≥1,5 z siłą historii ≥0,76, weto modelu
        # zamiast okna zgody — czy trafia względem ceny, rozstrzyga ta kategoria
        "mocna_linia": [r for r in settled if r.get("mocna_linia")],
        "miekka_linia": [r for r in settled if r.get("miekka_linia")],
        "sugestie": [r for r in settled if r.get("sugestia")],
        # POMIAR PROGÓW: jak trafiają typy odrzucone tuż przy progu vs
        # przepuszczone — dopiero ta para liczb uzasadnia ruszanie progów
        "odrzucone_pomiar": [
            r for r in wszystkie_settled if r.get("odrzucony")
        ],
    }
    out: dict = {"kategorie": {}}
    for nazwa, grp in kategorie.items():
        s = _stats(grp)
        if s:
            out["kategorie"][nazwa] = s
    # pomiar wag zaufania per kubełek pewności — raport w typy_wyniki
    # (stosowanie: kupony.wagi_zaufania_z_pomiaru w build_wc_fast)
    out["wagi_zaufania"] = compute_wagi_zaufania(log)
    sklady: dict[str, list[int]] = {}
    for r in log.values():
        if r.get("zagral") is None:
            continue
        s = r.get("xi_sygnal") or "brak"
        d = sklady.setdefault(str(s), [0, 0])
        d[1] += 1
        d[0] += int(bool(r["zagral"]))
    out["sklady"] = {
        k: {"zagral": a, "n": b, "pct": round(a / b, 3)}
        for k, (a, b) in sklady.items()
    }
    # KALIBRACJA marży konsensusu UK (betting.UK_CONSENSUS_MARGIN, dziś założona):
    # dla rozliczonych okazji „powyżej" z kursem UK porównaj implikowane p rynku
    # (1/kurs_ref) do realnej częstości trafień. marża_est = 1 − hit/implied_sr.
    # Gdy marza_est zauważalnie różni się od używanej przy n>=~30 — podmień stałą.
    uk = [
        r for r in settled
        if r.get("kurs_ref") and float(r["kurs_ref"]) > 1.0
        and not r.get("sugestia") and r.get("strona") == "powyzej"
    ]
    if uk:
        n_uk = len(uk)
        hit_uk = sum(1 for r in uk if r["wynik"] == "wygrany") / n_uk
        implied_sr = sum(1.0 / float(r["kurs_ref"]) for r in uk) / n_uk
        marza_est = round(1.0 - hit_uk / implied_sr, 3) if implied_sr > 0 else None
        out["marza_uk"] = {
            "n": n_uk,
            "hit": round(hit_uk, 3),
            "implied_sr": round(implied_sr, 3),
            "marza_est": marza_est,
            "marza_uzywana": betting.UK_CONSENSUS_MARGIN,
        }
    return out


# pomin_powod TECHNICZNE: stary kupon żyje dalej jako NOWY rekord w tym samym
# slocie (wymiana lega) albo zostanie zastąpiony w tym samym cyklu (przebudowa
# po składach) — jego legi i tak trafią do nauki przez ten nowy wariant, więc
# licząc OBA (stary+nowy) podwójnie ważylibyśmy te same/prawie te same legi.
_POMIN_POWOD_TECHNICZNE = ("wymiana lega", "przebudowa po składach")


def _kupon_liczy_sie_do_nauki(k: dict) -> bool:
    """Czy kupon wchodzi do korelacji/kalibracji per-kupon (nauka).

    Kupony NIGDY nie pominięte oczywiście się liczą. Z pominiętych liczą się
    user-pominięte ("nie zagrałem") i WŁASNE (generator „ucz model") — obie
    mają realne, rozliczone wyniki i są PO TO, żeby zasilać ten mechanizm
    (patrz kupony_wlasne wyżej — user explicite godzi się uczyć model).
    NIE liczą się: stare sloty po zmianie konfiguracji (nie odzwierciedlają
    żadnej realnej decyzji) i techniczne pominięcia (patrz wyżej)."""
    if not k.get("pominiety"):
        return True
    if k.get("pominiety_przez") == "konfiguracja":
        return False
    if k.get("pomin_powod") in _POMIN_POWOD_TECHNICZNE:
        return False
    return True


def compute_kupony_diagnostyka(log_kuponow: dict) -> dict:
    """Uczenie KUPONÓW z rozliczeń (domyka pętlę, której nie zamyka kalibracja
    per-typ):

    1. KALIBRACJA — czy kupon o deklarowanej szansie X% trafia ~X% (per horyzont).
       Rozjazd hit << sr_p oznacza, że kara korelacji za słabo tnie szansę
       (kupony systematycznie przeszacowane) — i odwrotnie.
    2. Zmierzona KORELACJA legów z jednego meczu: czy padają razem CZĘŚCIEJ
       (wsp > 1) czy RZADZIEJ (wsp < 1) niż niezależność (iloczyn p_model).
       To dane pod zastąpienie ZGADYWANYCH kar (0.92 / 0.95 / 0.97) zmierzonymi:
       wsp < 1 potwierdza karę w dół, wsp > 1 mówi, że karzemy w złą stronę.

    Włącza user-pominięte i WŁASNE kupony (mają realne rozliczone wyniki —
    to one najbardziej cierpią na agresywne pomijanie, więc wykluczenie ich
    tu osłabiałoby dokładnie ten mechanizm, który ma naprawić przeszacowanie
    kuponów). Wyklucza tylko stare sloty po zmianie konfiguracji i techniczne
    pominięcia (wymiana lega / przebudowa po składach) — patrz
    _kupon_liczy_sie_do_nauki.
    """
    settled = [
        k for k in log_kuponow.values()
        if isinstance(k, dict) and _kupon_liczy_sie_do_nauki(k)
        and k.get("wynik") in ("wygrany", "przegrany")
    ]

    per_h: dict[str, dict] = {}
    for k in settled:
        h = k.get("horyzont") or "value"
        d = per_h.setdefault(h, {"n": 0, "traf": 0, "sp": 0.0, "brier": 0.0})
        y = 1.0 if k["wynik"] == "wygrany" else 0.0
        p = min(max(float(k.get("p_model") or 0.0), 1e-6), 1.0 - 1e-6)
        d["n"] += 1
        d["traf"] += int(y)
        d["sp"] += p
        d["brier"] += (p - y) ** 2
    kalibracja = {
        h: {
            "n": d["n"], "hit": round(d["traf"] / d["n"], 3),
            "sr_p": round(d["sp"] / d["n"], 3),
            "brier": round(d["brier"] / d["n"], 4),
        }
        for h, d in per_h.items() if d["n"]
    }

    # pary legów z tego samego meczu: [oba_wygrane, n_par, suma_iloczynu_p]
    grp = {"ta_sama": [0, 0, 0.0], "przeciwne": [0, 0, 0.0], "nieznane": [0, 0, 0.0]}
    kary = {
        "ta_sama": kupony_model.KARA_TA_SAMA_DRUZYNA,
        "przeciwne": kupony_model.KARA_PRZECIWNE_DRUZYNY,
        "nieznane": kupony_model.KARA_KORELACJI,
    }
    for k in settled:
        legi = [
            l for l in k.get("legi", [])
            if l.get("wynik") in ("wygrany", "przegrany")
        ]
        for i in range(len(legi)):
            for j in range(i + 1, len(legi)):
                a, b = legi[i], legi[j]
                if a.get("mecz_id") != b.get("mecz_id"):
                    continue
                da, db = str(a.get("druzyna") or ""), str(b.get("druzyna") or "")
                if da and db and da == db:
                    rel = "ta_sama"
                elif da and db and da != db:
                    rel = "przeciwne"
                else:
                    rel = "nieznane"
                g = grp[rel]
                g[0] += int(a["wynik"] == "wygrany" and b["wynik"] == "wygrany")
                g[1] += 1
                g[2] += float(a.get("p_model") or 0) * float(b.get("p_model") or 0)
    korelacja = {}
    for rel, (oba, n, sexp) in grp.items():
        if n < 1:
            continue
        obs = oba / n
        exp = sexp / n
        korelacja[rel] = {
            "n_par": n, "obs_oba": round(obs, 3), "exp_indep": round(exp, 3),
            "wsp": round(obs / exp, 3) if exp > 0 else None,
            "kara_uzywana": kary[rel],
        }
    return {"kalibracja": kalibracja, "korelacja": korelacja}


def _snapshot_zamkniecia(
    log: dict, value_bets: list[dict], kupony_list: list[dict], now: int
) -> None:
    """CLV: kurs zamknięcia = ostatni kurs widziany PRZED startem meczu.

    Cykl chodzi co ~30 min, więc nadpisujemy snapshot do kickoffu — po meczu
    zostaje ostatnia wycena rynku. Porównanie "kurs wzięty przy publikacji vs
    zamknięcie" to najszybszy miernik, czy typy biją rynek (dodatnie CLV
    wygrywa długoterminowo, nawet gdy krótka seria jest na minusie).
    """
    kursy_teraz: dict[str, float] = {}
    for b in value_bets:
        if b.get("kurs"):
            kursy_teraz[_klucz(b)] = float(b["kurs"])
    for k in kupony_list:
        for l in k["legi"]:
            if l.get("kurs"):
                kursy_teraz.setdefault(_klucz(l), float(l["kurs"]))
    for kk, rec in log.items():
        if not rec.get("wynik") and rec["kickoff_ts"] > now and kk in kursy_teraz:
            rec["kurs_zamkniecia"] = kursy_teraz[kk]


def _sloty_aktualne() -> set[str]:
    """Sloty wynikające z AKTUALNEJ konfiguracji przedziałów kursowych —
    na stronie wisi maks. jeden kupon na przedział (user: razem max 4
    dzienne i max 4 długoterminowe)."""
    et = kupony_model.etykieta_celu
    return (
        {f"dzienny:{et(a, b)}" for a, b in kupony_model.PRZEDZIALY_DZIENNE}
        | {f"dlugoterminowy:{et(a, b)}"
           for a, b in kupony_model.PRZEDZIALY_DLUGOTERMINOWE}
        | {f"value:{et(a, b)}" for a, b in kupony_model.PRZEDZIALY_VALUE}
        # ⚑ 2026-10-05: kupony zawodnicze i hybrydy mają własne sloty — bez
        # nich krok 1c chował każdy nowy kupon jako „konfiguracja"
        | {f"{kupony_model.HORYZONT_ZAWODNICY}:{et(a, b)}"
           for a, b in kupony_model.PRZEDZIALY_ZAWODNICZE}
        | {f"{kupony_model.HORYZONT_HYBRYDA}:{et(a, b)}"
           for a, b in kupony_model.PRZEDZIALY_HYBRYDA}
    )


def _sygnatura_legow(legi: list[dict]) -> frozenset:
    return frozenset(
        (l["mecz_id"], l["podmiot"], l.get("rynek_kod", ""), l["linia"], l["strona"])
        for l in legi
    )


# capy wariantów kluczy per slot/dzień — bez nich seryjne pomijanie/wymiany
# rozdymały log (#2/#3/... bez końca) i koszt skanów Jaccard przy publikacji
MAX_WARIANTOW_DNIA = 10
# zapas na obstawienie — jedno źródło prawdy (model/kupony.py)
MARGINES_STARTU_S = kupony_model.MARGINES_STARTU_S
MAX_WYMIAN_DNIA = 5


def _kupon_do_logu(
    log_kuponow: dict,
    kupony_list: list[dict],
    now: int,
    niedostepni: set[int] | None = None,
    pominiete: set[str] | None = None,
    powody: dict[str, str] | None = None,
    wymiany: set[str] | None = None,
    przebudowy: set[str] | None = None,
    conf_mids: set[int] | None = None,
    legi_pool: list[dict] | None = None,
) -> None:
    """Cykl życia kuponu — przemyślany raz, potem ZAMROŻONY.

    Zasady (decyzja usera):
      * kupon po pierwszej publikacji się NIE zmienia (koniec z typami
        znikającymi między cyklami),
      * jedyny powód unieważnienia: potwierdzone składy wywróciły lega
        (zawodnik poza XI, a jego mecz jeszcze się nie zaczął) -> stary kupon
        dostaje wynik "anulowany" z powodem, a slot się zwalnia,
      * nowy kupon w danym slocie (horyzont+przedział) powstaje TYLKO, gdy
        poprzedni jest rozliczony (wygrany/przegrany), anulowany albo
        POMINIĘTY przez usera (przycisk w UI — klucz w `kupony_pominiete`);
        pominięty kupon znika z aktywnych, ale rozlicza się dalej w tle,
        żeby model uczył się także z niezagranych kuponów,
      * do zwolnionego przez pominięcie slotu nie wraca IDENTYCZNY zestaw
        legów — czekamy, aż pula da inny kupon,
      * nie publikujemy kuponu, którego pierwszy mecz już trwa.
    """
    niedostepni = niedostepni or set()
    pominiete = pominiete or set()
    dzien = time.strftime("%Y-%m-%d", time.localtime(now))

    # migracja starych rekordów (klucz = "horyzont:przedział:data")
    for key, rec in log_kuponow.items():
        rec.setdefault("slot", ":".join(key.split(":")[:2]))
        rec.setdefault("klucz", key)

    # 1) unieważnij aktywne kupony, którym ogłoszone składy wywróciły lega
    for rec in log_kuponow.values():
        if rec.get("wynik"):
            continue
        poza = [
            l for l in rec["legi"]
            if l.get("podmiot_id") in niedostepni and l["kickoff_ts"] > now
        ]
        if poza:
            rec.update(
                wynik="anulowany", rozliczono_ts=now,
                powod="zmiana składu: " + ", ".join(l["podmiot"] for l in poza),
            )

    # 1b) kupony pominięte przez usera: zwalniają slot, ale wynik zostaje
    # pusty — legi i kupon rozliczą się normalnie (dane do nauki modelu)
    for rec in log_kuponow.values():
        if rec.get("klucz") in pominiete and not rec.get("pominiety"):
            rec["pominiety"] = True
            rec["pominieto_ts"] = now
            rec["pominiety_przez"] = "user"
            rec["pomin_powod"] = (powody or {}).get(rec.get("klucz"))

    # 1b2) PRZYWRACANIE: user cofnął pominięcie (klucz zniknął z
    # kupony_pominiete) — wraca, o ile slot nie został już zajęty nowszym
    zajete_teraz = {
        r["slot"] for r in log_kuponow.values()
        if not r.get("wynik") and not r.get("pominiety")
    }
    # kolejność DETERMINISTYCZNA: przy dwóch kandydatach do tego samego slotu
    # wraca najdawniej pominięty (potem tie-break po kluczu) — wcześniej
    # decydowała przypadkowa kolejność iteracji po dict
    do_przywrocenia = sorted(
        (
            rec for rec in log_kuponow.values()
            if rec.get("pominiety")
            and rec.get("pominiety_przez") == "user"
            and not rec.get("wynik")
            and rec.get("klucz") not in pominiete
            and rec.get("pomin_powod")
            not in ("wymiana lega", "przebudowa po składach")
        ),
        key=lambda r: (r.get("pominieto_ts") or 0, r.get("klucz") or ""),
    )
    for rec in do_przywrocenia:
        if rec.get("slot") in zajete_teraz:
            continue
        rec["pominiety"] = False
        rec.pop("pominieto_ts", None)
        rec.pop("pominiety_przez", None)
        rec.pop("pomin_powod", None)
        zajete_teraz.add(rec["slot"])

    # 1b3) WYMIANA LEGA jednym klikiem: pomiń bieżący kupon i opublikuj
    # w jego slocie wariant z alternatywą rentgena (kurs_po / p_po już
    # policzone z karą korelacyjną)
    for rec in list(log_kuponow.values()):
        kl = rec.get("klucz")
        if (
            kl not in (wymiany or set())
            or rec.get("wynik") or rec.get("pominiety")
            or not rec.get("alternatywa")
        ):
            continue
        alt = rec["alternatywa"]
        idx = int(alt.get("zamiast_idx") or 0)
        alt_leg = {
            k2: v for k2, v in alt.items()
            if k2 not in ("zamiast_idx", "kurs_po", "p_po")
        }
        kurs_po = float(alt.get("kurs_po") or 0) or None
        p_po = float(alt.get("p_po") or 0) or None
        # ŚWIEŻA wycena wymienianego lega z bieżącej puli — alternatywa była
        # liczona przy publikacji i jej kurs/p potrafią być nieaktualne.
        # Kara korelacji zależy tylko od zestawu, więc skalowanie zamrożonych
        # kurs_po/p_po ilorazem świeżych i zamrożonych wartości lega jest
        # dokładne. Gdy lega nie ma już w ofercie, wymiana jest niewykonalna
        # i kupon zostaje bez zmian (zamiast pominięcia w ciemno).
        if legi_pool is not None:
            fresh = next(
                (
                    b for b in legi_pool
                    if b.get("mecz_id") == alt_leg.get("mecz_id")
                    and b.get("podmiot_id") == alt_leg.get("podmiot_id")
                    and b.get("rynek_kod") == alt_leg.get("rynek_kod")
                    and abs(float(b.get("linia") or 0)
                            - float(alt_leg.get("linia") or 0)) < 1e-6
                    and b.get("strona") == alt_leg.get("strona")
                ),
                None,
            )
            if fresh is None:
                continue
            if kurs_po and float(alt_leg.get("kurs") or 0) > 0:
                kurs_po = kurs_po * float(fresh["kurs"]) / float(alt_leg["kurs"])
            if p_po and float(alt_leg.get("p_model") or 0) > 0:
                p_po = p_po * float(fresh["p_model"]) / float(alt_leg["p_model"])
            alt_leg = {**alt_leg, "kurs": fresh["kurs"],
                       "p_model": fresh["p_model"]}
        legi = [dict(l) for i, l in enumerate(rec["legi"]) if i != idx]
        legi.append(alt_leg)
        legi.sort(key=lambda l: (l["kickoff_ts"], l["mecz_id"], -l["p_model"]))
        if min(l["kickoff_ts"] for l in legi) <= now + MARGINES_STARTU_S:
            continue  # pierwszy mecz za chwilę — za późno na wymianę
        if not kurs_po or not p_po:
            continue  # bez wyceny nie publikujemy — kupon zostaje bez zmian
        klucz_n, n = f"{rec['slot']}:{dzien}#w", 2
        while klucz_n in log_kuponow:
            klucz_n, n = f"{rec['slot']}:{dzien}#w{n}", n + 1
        if n > MAX_WYMIAN_DNIA + 2:
            continue  # cap wariantów wymiany na slot/dzień — log nie puchnie
        rec.update(pominiety=True, pominieto_ts=now,
                   pominiety_przez="user", pomin_powod="wymiana lega")
        log_kuponow[klucz_n] = {
            **{k2: rec[k2] for k2 in ("cel", "cel_label", "styl", "horyzont")
               if k2 in rec},
            "kurs_laczny": round(kurs_po, 2), "p_model": round(p_po, 4),
            "fair_kurs": round(1.0 / max(p_po, 1e-9), 2),
            "ev_pct": round((p_po * kurs_po - 1.0) * 100.0, 1),
            # wariant po wymianie lega musi nieść to samo, co kupon oryginalny
            # — inaczej jedyny kupon w logu bez trybu rozliczyłby się inaczej
            "ev_netto": round(betting.ev_pct(p_po, kurs_po), 1),
            "tryb_podatku": rec.get("tryb_podatku")
                            or betting.TRYB_PODATKU_DOMYSLNY,
            "legi": legi, "slot": rec["slot"], "klucz": klucz_n,
            "dzien": dzien, "opublikowano_ts": now, "wynik": None,
            "z_wymiany": True,
        }

    # 1b4) PRZEBUDOWA PO SKŁADACH (opt-in): pomiń, gdy WSZYSTKIE mecze legów
    # mają potwierdzone XI — builder w tym samym cyklu złoży nowy kupon już
    # na pewnych składach
    for rec in log_kuponow.values():
        if (
            rec.get("klucz") in (przebudowy or set())
            and not rec.get("wynik") and not rec.get("pominiety")
        ):
            mids = {l["mecz_id"] for l in rec["legi"]}
            if mids and mids <= (conf_mids or set()):
                rec.update(pominiety=True, pominieto_ts=now,
                           pominiety_przez="user",
                           pomin_powod="przebudowa po składach")

    # 1c) sloty wycofane (zmiana konfiguracji przedziałów): aktywny kupon ze
    # starego przedziału schodzi z widoku jak pominięty i rozlicza się w tle
    # — na stronie zostaje maks. JEDEN kupon na każdy aktualny przedział
    aktualne_sloty = _sloty_aktualne()
    for rec in log_kuponow.values():
        if (
            not rec.get("wynik")
            and not rec.get("pominiety")
            and rec.get("slot") not in aktualne_sloty
        ):
            rec["pominiety"] = True
            rec["pominieto_ts"] = now
            rec["pominiety_przez"] = "konfiguracja"
    # 1c2) POWRÓT Z „KONFIGURACJI" (2026-10-05): slot, który znowu jest
    # w konfiguracji, odzyskuje swój aktywny kupon — o ile nie zajął go już
    # nowszy. Tak wraca hybryda z 05.10, schowana przez brak slotu.
    zajete_teraz = {
        r["slot"] for r in log_kuponow.values()
        if not r.get("wynik") and not r.get("pominiety")
    }
    for rec in sorted(
        (r for r in log_kuponow.values()
         if r.get("pominiety") and r.get("pominiety_przez") == "konfiguracja"
         and not r.get("wynik") and r.get("slot") in aktualne_sloty),
        key=lambda r: -(r.get("opublikowano_ts") or 0),
    ):
        if rec["slot"] in zajete_teraz:
            continue
        # był już opublikowany — wraca także w trakcie meczu (historia „w grze")
        rec["pominiety"] = False
        rec.pop("pominieto_ts", None)
        rec.pop("pominiety_przez", None)
        zajete_teraz.add(rec["slot"])

    # 2) nowe kupony wyłącznie do wolnych slotów
    zajete = {
        r["slot"] for r in log_kuponow.values()
        if not r.get("wynik") and not r.get("pominiety")
    }
    # zestawy legów pominiętych, jeszcze nierozliczonych kuponów per slot —
    # user właśnie je odrzucił, nie publikujemy ich ponownie 1:1; pominięcia
    # TECHNICZNE (wymiana/przebudowa/zmiana konfiguracji) nie blokują puli
    odrzucone: dict[str, set[frozenset]] = {}
    for r in log_kuponow.values():
        if (
            r.get("pominiety") and not r.get("wynik")
            and r.get("pominiety_przez") != "konfiguracja"
            and r.get("pomin_powod")
            not in ("wymiana lega", "przebudowa po składach")
        ):
            odrzucone.setdefault(r["slot"], set()).add(_sygnatura_legow(r["legi"]))
    for k in kupony_list:
        if not k.get("legi"):
            continue
        slot = f"{k.get('horyzont', '?')}:{k.get('cel_label', k.get('cel'))}"
        if slot in zajete:
            continue  # poprzedni kupon wciąż w grze — nie podmieniamy go
        if min(l["kickoff_ts"] for l in k["legi"]) <= now + MARGINES_STARTU_S:
            continue  # pierwszy mecz startuje za mało czasu na obstawienie
        if any(l.get("podmiot_id") in niedostepni for l in k["legi"]):
            continue  # leg z zawodnikiem poza składem — czekaj na kolejny cykl
        sygn = _sygnatura_legow(k["legi"])
        # user właśnie pominął ten zestaw — nie wraca ani identyczny, ani
        # prawie identyczny (Jaccard >= 0.7, np. 7 legów z 1 zamianą)
        if any(
            len(sygn & odrz) / max(len(sygn | odrz), 1) >= 0.7
            for odrz in odrzucone.get(slot, set())
        ):
            continue
        klucz, n = f"{slot}:{dzien}", 2
        while klucz in log_kuponow:
            klucz, n = f"{slot}:{dzien}#{n}", n + 1
        if n > MAX_WARIANTOW_DNIA + 2:
            continue  # cap publikacji na slot/dzień — chroni log i skan Jaccard
        log_kuponow[klucz] = {
            **k, "slot": slot, "klucz": klucz, "dzien": dzien,
            "opublikowano_ts": now, "wynik": None,
        }
        zajete.add(slot)


def _rozlicz_kupony(log_kuponow: dict, typy_log: dict, now: int) -> list[dict]:
    """Wynik kuponu z wyników legów: przegrany od pierwszego pudła; wygrany,
    gdy wszystkie legi trafione (zwrot wyłącza lega z kursu, jak u buka)."""
    for rec in log_kuponow.values():
        statusy = []
        for l in rec["legi"]:
            tk = (f"{l['mecz_id']}:{rotowire._norm(str(l['podmiot']))}:"
                  f"{l.get('rynek_kod', '')}:{l['linia']}:{l['strona']}")
            s = (typy_log.get(tk) or {}).get("wynik")
            # status lega zapisany w kuponie — podgląd kuponu w historii
            # pokazuje, które legi siadły (także dla już rozliczonych)
            l["wynik"] = s
            statusy.append((l, s))
        rec["legi_trafione"] = sum(1 for _, s in statusy if s == "wygrany")
        rec["legi_rozliczone"] = sum(1 for _, s in statusy if s)
        # superzmiana potrafi odwrócić lega PO rozliczeniu kuponu: gdy po
        # rewizji wszystkie legi siadły, przegrany kupon wraca do wygranego
        if (
            rec.get("wynik") == "przegrany"
            and statusy
            and all(s in ("wygrany", "zwrot") for _, s in statusy)
        ):
            kurs = 1.0
            for l, s in statusy:
                if s == "wygrany" and l.get("kurs"):
                    kurs *= l["kurs"]
            rec.update(wynik="wygrany", kurs_rozliczony=round(kurs, 2),
                       rozliczono_ts=now,
                       powod="superzmiana odwróciła przegranego lega")
            continue
        if rec.get("wynik"):
            continue
        if any(s == "przegrany" for _, s in statusy):
            rec.update(wynik="przegrany", rozliczono_ts=now)
        elif all(s in ("wygrany", "zwrot") for _, s in statusy):
            kurs = 1.0
            for l, s in statusy:
                if s == "wygrany":
                    kurs *= l["kurs"]
            # same zwroty = stawka wraca (kurs 1.0), nie "wygrany"
            wynik = "wygrany" if any(s == "wygrany" for _, s in statusy) else "zwrot"
            rec.update(wynik=wynik, kurs_rozliczony=round(kurs, 2),
                       rozliczono_ts=now)
    return sorted(
        log_kuponow.values(),
        key=lambda r: (-(r.get("opublikowano_ts") or 0)),
    )[:40]


def _typ_dnia(r: dict) -> dict:
    """Odchudzony typ do listy dziennej (co siadło danego dnia)."""
    return {
        "mecz": r.get("mecz"), "kickoff_ts": r.get("kickoff_ts"),
        "podmiot": r.get("podmiot"), "rynek_kod": r.get("rynek_kod"),
        "rynek": r.get("rynek"), "linia": r.get("linia"),
        "strona": r.get("strona"), "kurs": r.get("kurs"),
        "p_model": r.get("p_model"), "wynik": r.get("wynik"),
        "faktyczna": r.get("faktyczna"), "clv_pct": r.get("clv_pct"),
        # klasa karty drabinki zamrożona przy publikacji (top/mocny/solidny) —
        # bez niej lista rozliczonych kart nie mówi, czy przegrała karta
        # oznaczona jako najlepsza, czy ta z końca rankingu. Typy modelu
        # klasy nie mają, więc pole zostaje puste
        "klasa": r.get("klasa"),
        # typ poza publikacją (kwarantanna/limit meczu) — w liście dnia
        # widoczny z oznaczeniem, ale poza licznikami skuteczności
        "poza_publikacja": r.get("poza_publikacja"),
        # EKRAN i czy stempel jest odtworzony — Skuteczność pokazuje dzięki
        # temu dokładnie to, co stało na danej zakładce, zamiast zgadywać
        # po kodzie rynku; `ekran_odtworzony` jest po to, żeby dzień sprzed
        # wdrożenia mógł się do rekonstrukcji przyznać
        "ekran": r.get("ekran"),
        "ekran_odtworzony": r.get("ekran_odtworzony"),
        # czemu zwrot („nie zagrał", „brak danych źródła", „mecz przełożony…")
        # — bez tego wiersz zwrotu nic nie tłumaczy
        "powod": r.get("powod"),
        # SZCZEBEL DRABINKI (2026-09-17): 1/None = hero (liczy się do bilansu),
        # 2 i 3 = cel polowania i „za drobne" — wiersz w tym samym zakładzie,
        # osobne liczniki (`szczebel2_n`…), poza trafieniami/ROI hero
        "szczebel": r.get("szczebel"),
        # PÓŁKA i MOCNA LINIA (2026-09-21) — front rozbija dzień po półkach
        "polka": r.get("polka") or (r.get("kolejnosc") or {}).get("polka"),
        "mocna_linia": bool(r.get("mocna_linia")),
        # NUMERY MECZU I ZAWODNIKA (redesign 7B, 2026-10-01): strona zawodnika
        # pokazuje „nasze typy na niego”, a 404 rozegranego meczu – jego typy.
        # Po samych nazwach (`mecz`, `podmiot`) to zgadywanie: ten sam zawodnik
        # bywa pisany różnie w 365 i statshubie, drużyna i zawodnik mogą się
        # nazywać tak samo
        "mecz_id": r.get("mecz_id"),
        "podmiot_id": r.get("podmiot_id"),
    }


def _polki_strumienia(settled: list[dict],
                      podmiot_typ: str | None = None) -> dict[str, dict]:
    """Skuteczność per PÓŁKA listy dnia (2026-09-21, właściciel: „limity
    muszą być w Skuteczności"). Klucze: `wysoka_szansa`, `wyzsze_kursy`,
    `poza_polkami` (typ bez stempla — sprzed naprawy albo spoza półek) oraz
    `mocna_linia` (nakłada się na półki kursu — to osobny kanał z 18.09).
    Każda: n, trafione, skuteczność, cena (średnia 1/kurs), bilans i limit
    dobowy z `uczony.POLKI`."""
    from ..model import uczony
    polki: dict[str, dict] = {}

    def _dodaj(nazwa: str, r: dict) -> None:
        k = polki.setdefault(nazwa, {"n": 0, "trafione": 0, "okazje": 0,
                                     "_zwrot": 0.0, "_cena": 0.0})
        k["n"] += 1
        if r["wynik"] == "wygrany":
            k["trafione"] += 1
        if r.get("kurs") and not r.get("sugestia"):
            k["okazje"] += 1
            k["_zwrot"] += _zwrot_typu(r)
            k["_cena"] += 1.0 / float(r["kurs"])

    for r in settled:
        _dodaj(r.get("polka") or (r.get("kolejnosc") or {}).get("polka")
               or "poza_polkami", r)
        if r.get("mocna_linia"):
            _dodaj("mocna_linia", r)
    out: dict[str, dict] = {}
    for nazwa, k in polki.items():
        out[nazwa] = {
            "n": k["n"], "trafione": k["trafione"],
            "skutecznosc": round(k["trafione"] / k["n"], 3) if k["n"] else None,
            "cena": round(k["_cena"] / k["okazje"], 3) if k["okazje"] else None,
            "roi_flat": round(k["_zwrot"] - k["okazje"], 2),
            # limit PER STRUMIEŃ (21.09) — to on ma być widoczny w Skuteczności
            "limit_dobowy": uczony.limit_polki(nazwa, podmiot_typ),
        }
    return out


def _szczeble_dnia(log: dict, hero: list[dict]) -> list[dict]:
    """Drugi i trzeci szczebel kart, których HERO stał na stronie.

    ⚑ DRABINKA W SKUTECZNOŚCI TO CAŁA DRABINKA (2026-09-17, właściciel:
    Openda 16.09 — „weszły 3 szczeble", a Skuteczność pokazała jeden wiersz).
    Szczeble 2 i 3 rozliczają się od 13.08 / 15.09 jako rekordy `odrzucony`
    z powodem `drugi_szczebel` / `trzeci_szczebel` (pomiar w tle), więc
    żadna lista dnia ich nie widziała. Tu wracają jako wiersze TEGO SAMEGO
    zakładu (front zwija po meczu/rynku/zawodniku/stronie w jeden wiersz
    z poprzeczkami), ale NIE wchodzą do trafień ani bilansu hero — cel
    polowania trafia ~21% przy cenie ~30% i wymieszany z hero zamieniłby
    Skuteczność drabinek w inną miarę. Liczą się w `szczebel2_n`/`szczebel3_n`.

    Para = ten sam mecz, zawodnik i rynek co hero (jak w `pomiar_drugiego_
    szczebla`); szczebel bez hero na stronie zostaje pomiarem w tle.
    """
    def _para(r: dict) -> tuple:
        return (r.get("mecz_id"), rotowire._norm(str(r.get("podmiot") or "")),
                r.get("rynek_kod"))

    na_stronie = {_para(r) for r in hero}
    if not na_stronie:
        return []
    return [
        r for r in log.values()
        if r.get("szczebel") in (2, 3)
        and r.get("odrzucenie_powod") in (POWOD_POMIARU_DRUGIEGO,
                                          POWOD_POMIARU_TRZECIEGO)
        and r.get("wynik") in ("wygrany", "przegrany", "zwrot")
        and _do_skutecznosci(r)
        and w_oknie_statystyk(r)
        and _para(r) in na_stronie
    ]


# typ ze strony bez wyniku tyle czasu po gwizdku = „czeka na dane" w Skuteczności
# (mecz na pewno skończony; źródła bywają wolniejsze i pytamy je co przebieg)
CZEKA_NA_DANE_PO_S = MECZ_KONIEC_PO_S


def _zwroty_dnia(log: dict, lista_dnia, pokazane) -> list[dict]:
    """Typy ze strony zamknięte jako „zwrot" — KAŻDY powód, nie tylko brak danych.

    ⚑ ZWROT „NIE ZAGRAŁ" ZNIKAŁ BEZ ŚLADU (2026-09-16, zgłoszenie właściciela:
    „zniknęły typy w rozliczeniach, na pewno Hellebrand w drabinkach z 15.09").
    Karta Saki (Ipswich–Arsenal 15.09) zamknęła się jako „zwrot, nie zagrał",
    a lista dnia znała tylko wygrane i przegrane; licznik `brak_danych_n`
    liczył wyłącznie zwroty ze źródła. W starej księdze 22 z ~200 rozliczonych
    kart drabinek to „nie zagrał" — jedna dziewiąta produktu bez żadnej ścieżki
    na stronie. To ta sama zasada co [[ciche-odrzucenia-zasada]]: co stało na
    stronie, ma mieć wiersz w Skuteczności, choćby z wynikiem „zwrot".
    """
    return [
        r for r in log.values()
        if r.get("wynik") == "zwrot"
        and r.get("rynek_kod") not in RYNKI_OSOBNE and not r.get("odrzucony")
        and _do_skutecznosci(r)
        and w_oknie_statystyk(r)
        and opublikowany(r, lista_dnia, pokazane)
    ]


def _czekajace_dnia(log: dict, lista_dnia, pokazane, now: int) -> list[dict]:
    """Typy ze strony po skończonym meczu, wciąż bez wyniku (źródło nie podało
    jeszcze statystyk). Karta Hellebranda (Korona–Górnik 15.09) czekała tak
    na 365Scores, którego Ekstraklasa nie ma — i w Skuteczności nie istniała."""
    return [
        r for r in log.values()
        if r.get("wynik") is None
        and int(r.get("kickoff_ts") or 0) + CZEKA_NA_DANE_PO_S < now
        and r.get("rynek_kod") not in RYNKI_OSOBNE and not r.get("odrzucony")
        and not r.get("sugestia")
        and _do_skutecznosci(r)
        and w_oknie_statystyk(r)
        and opublikowany(r, lista_dnia, pokazane)
    ]


def skutecznosc_per_dzien(
    settled: list[dict], dni: int = 21, poza: list[dict] | None = None,
    braki: list[dict] | None = None, czekajace: list[dict] | None = None,
    szczeble: list[dict] | None = None,
) -> list[dict]:
    """Skuteczność realnych typów pogrupowana po DNIU meczu (kickoff).

    Zwraca ostatnie `dni` dni (od najnowszego): trafienia, ROI flat (stawka
    1 j./okazję), liczbę okazji ORAZ listę typów tego dnia (`typy` — realne
    typy, które siadły/nie siadły), żeby dzień można było rozwinąć. ROZLICZONE
    typy tylko — `settled` powinno być już bez rynków osobnych.

    `poza` = typy poza publikacją (kwarantanna rynku / limit meczu): zasilają
    TYLKO liczniki dnia (poza_n/poza_trafione), NIE wchodzą do trafień/ROI
    i NIE dostają wiersza w `typy` — user ich nie widział na liście typów.

    ⚑ TŁO NIE JEDZIE W `typy` (2026-09-21). Do dziś każdy typ „na próbę"
    dostawał wiersz z etykietą `poza_publikacja`, a strona wycinała te
    wiersze KAŻDEJ roli (`bezTla`, decyzja właściciela 13.09). Dzień 20.09
    miał 68 typów pokazanych i 3979 w tle: 1,4 MB w jednym elemencie listy,
    więcej niż kawałek Supabase, i `typy_wyniki` urosło z 1 do 8,8 MB, czyli
    ~2 GB transferu miesięcznie z limitu 5 GB. Wiersze, których nikt nie
    czyta, nie mają prawa ważyć więcej niż cały produkt.

    `braki` = typy ze strony zamknięte jako „zwrot" (od 16.09 KAŻDY powód:
    brak danych źródła, nie zagrał, mecz przełożony). Dostają wiersz w liście
    dnia z `wynik="zwrot"` i `powod` oraz licznik `zwrot_n`; zwroty ze źródła
    liczą się dodatkowo w `brak_danych_n`. Do trafień/ROI NIE wchodzą — o nich
    nie wiemy nic: ani że weszły, ani że nie. Bez tego dzień, w którym źródło
    padło albo zawodnik nie wszedł, wyglądał jak dzień z mniejszym terminarzem.

    `czekajace` = typy ze strony po skończonym meczu, wciąż bez wyniku —
    wiersz z `wynik=None` i licznik `czeka_n` (patrz `_czekajace_dnia`).
    """
    dzienne: dict[str, dict] = {}

    def _agg(r: dict) -> dict:
        d = dzien_pl(r.get("kickoff_ts"))
        return dzienne.setdefault(d, {
            "dzien": d, "rozliczone": 0, "trafione": 0,
            "okazje": 0, "_zwrot_j": 0.0, "typy": [],
            "poza_n": 0, "poza_trafione": 0, "brak_danych_n": 0,
            "zwrot_n": 0, "czeka_n": 0,
            "szczebel2_n": 0, "szczebel2_trafione": 0,
            "szczebel3_n": 0, "szczebel3_trafione": 0,
        })

    for r in settled:
        agg = _agg(r)
        agg["rozliczone"] += 1
        if r.get("wynik") == "wygrany":
            agg["trafione"] += 1
        if not r.get("sugestia") and r.get("kurs"):
            agg["okazje"] += 1
            agg["_zwrot_j"] += _zwrot_typu(r)
        t = _typ_dnia(r)
        # ⚑ ZNACZNIK SPRZED PUBLIKACJI NIE MOŻE ZOSTAĆ NA TYPIE, KTÓRY LICZY
        # SIĘ DO BILANSU (2026-09-11). Typ z ogłoszonego składu dnia bywa
        # w księdze podpisany starym `poza_publikacja` (patrz `opublikowany`).
        # Gdyby znacznik jechał dalej, ten sam typ byłby w bilansie, a na
        # liście miałby etykietę „na próbę" — a u klienta zniknąłby zupełnie,
        # bo `okrojDlaKlienta` wycina typy z tym polem, i suma na jego ekranie
        # przestałaby się zgadzać z listą.
        # (kasujemy WARTOŚĆ, nie pole — payload dnia ma stały kształt)
        if t.get("poza_publikacja"):
            t["poza_publikacja"] = None
        agg["typy"].append(t)
    for r in poza or []:
        # same liczniki — wiersz tła nie idzie do `typy` (patrz docstring);
        # to zamyka też dawną pułapkę etykiety (2026-08-16): typ spoza
        # zamrożonego składu bez znacznika w księdze nie ma jak trafić do UI
        # jako zwykły typ, bo do UI nie trafia wcale
        agg = _agg(r)
        agg["poza_n"] += 1
        if r.get("wynik") == "wygrany":
            agg["poza_trafione"] += 1
    # ⚑ ZWROT DOSTAJE WIERSZ, NIE TYLKO LICZNIK (2026-09-16). Do dziś zwrot
    # „brak danych" był samą liczbą, a zwrot „nie zagrał" nie istniał wcale —
    # karta Saki z 15.09 (0 minut) zniknęła ze Skuteczności bez śladu, a
    # właściciel zgłosił „zniknęły typy w rozliczeniach". Wiersz z wynikiem
    # „zwrot" i powodem mówi wprost, co się stało; do trafień ani bilansu
    # nadal NIE wchodzi (o zwrocie nie wiemy, czy wszedł). `brak_danych_n`
    # zostaje jako licznik samych zwrotów ze źródła (patrz `_zwroty_dnia`).
    for r in braki or []:
        agg = _agg(r)
        agg["zwrot_n"] += 1
        if r.get("powod") == POWOD_BRAK_DANYCH:
            agg["brak_danych_n"] += 1
        t = _typ_dnia(r)
        if t.get("poza_publikacja"):
            t["poza_publikacja"] = None
        agg["typy"].append(t)
    # typ ze strony po skończonym meczu, wciąż bez wyniku — „czeka na dane".
    # Karta Hellebranda z 15.09 czekała tak na źródło, którego jej liga nie
    # ma, i przez to nie było jej nigdzie (patrz `_czekajace_dnia`)
    # DRUGI I TRZECI SZCZEBEL DRABINEK (2026-09-17) — patrz `_szczeble_dnia`:
    # wiersz w zakładzie hero, własne liczniki, poza trafieniami/ROI
    for r in szczeble or []:
        agg = _agg(r)
        nr = 2 if r.get("szczebel") == 2 else 3
        if r.get("wynik") in ("wygrany", "przegrany"):
            agg[f"szczebel{nr}_n"] += 1
            if r.get("wynik") == "wygrany":
                agg[f"szczebel{nr}_trafione"] += 1
        t = _typ_dnia(r)
        t["poza_publikacja"] = None
        agg["typy"].append(t)
    for r in czekajace or []:
        agg = _agg(r)
        agg["czeka_n"] += 1
        t = _typ_dnia(r)
        if t.get("poza_publikacja"):
            t["poza_publikacja"] = None
        agg["typy"].append(t)
    out = []
    for d in sorted(dzienne, reverse=True)[:dni]:
        agg = dzienne[d]
        agg["roi_flat"] = round(agg.pop("_zwrot_j") - agg["okazje"], 2)
        # trafione na górze, potem przegrane, na końcu zwroty i czekające,
        # w obrębie grupy po nazwie (tła w `typy` nie ma — patrz docstring)
        agg["typy"].sort(
            key=lambda t: (
                {"wygrany": 0, "przegrany": 1, "zwrot": 2}.get(t.get("wynik"), 3),
                str(t.get("podmiot")),
            )
        )
        out.append(agg)
    return out


STRUMIENIE = ("pewniaki", "druzyny", "drabinki")


def skutecznosc_strumieni(log: dict, dni: int = 21,
                          lista_dnia: dict[str, set] | None = None,
                          pokazane: dict | None = None,
                          now: int | None = None) -> dict[str, dict]:
    """Skuteczność rozbita na strumienie: pewniaki / drużyny / drabinki.

    Jeden wspólny licznik mówił o wszystkim naraz i o niczym konkretnie:
    typ zawodniczy z silnika, rynek drużynowy i karta z drabinki to trzy
    różne produkty, o różnym ryzyku i różnym pochodzeniu prawdopodobieństwa.
    Dopiero osobne liczniki odpowiadają na pytanie „czy TO działa".

    Każdy strumień dostaje ten sam kształt co `skutecznosc_dzienna`
    (dni + lista typów) plus własne podsumowanie, a drabinki dodatkowo
    rozbicie po KLASIE karty — to jedyny sposób sprawdzić, czy „top"
    naprawdę trafia lepiej niż „solidny", zamiast wierzyć progom.
    """
    out: dict[str, dict] = {}
    # zamrożone składy dni — wczytane RAZ, nie per strumień i nie per typ.
    # Payload Skuteczności podaje je gotowe, żeby widok zbiorczy i zakładki
    # strumieni liczyły z DOKŁADNIE tego samego składu (i żeby nie robić
    # drugiego odczytu Supabase w tym samym przebiegu).
    _lista_dnia = lista_dnia if lista_dnia is not None else wczytaj_liste_dnia()
    _na_stronie = pokazane if pokazane is not None else wczytaj_pokazane(log)
    _now = now if now is not None else int(time.time())
    # zwroty i typy czekające na dane — te same reguły co w widoku zbiorczym
    # (patrz `_zwroty_dnia` / `_czekajace_dnia`), rozdzielone po strumieniu
    _zwroty = _zwroty_dnia(log, _lista_dnia, _na_stronie)
    _czeka = _czekajace_dnia(log, _lista_dnia, _na_stronie, _now)
    for nazwa in STRUMIENIE:
        w_strumieniu = [
            r for r in log.values()
            if r.get("wynik") in ("wygrany", "przegrany")
            and r.get("rynek_kod") not in RYNKI_OSOBNE
            and not r.get("odrzucony")
            # tylko obecny produkt — patrz komentarz przy `settled`
            # w budowie payloadu Skuteczności
            and _do_skutecznosci(r)
            # pokazywane liczby liczą się od daty startu (patrz W_OKNIE...)
            and w_oknie_statystyk(r)
            and _strumien(r) == nazwa
        ]
        # ⚑ BILANS OPISUJE LISTĘ, KTÓRĄ USER WIDZIAŁ — patrz
        # `poza_zamrozona_lista`. Typ bez znacznika, którego nie ma
        # w zamrożonym składzie dnia, schodzi do „policzonych na próbę".
        settled = [r for r in w_strumieniu if opublikowany(r, _lista_dnia, _na_stronie)]
        poza = [r for r in w_strumieniu if not opublikowany(r, _lista_dnia, _na_stronie)]
        okazje = [r for r in settled if not r.get("sugestia") and r.get("kurs")]
        trafione = sum(1 for r in settled if r["wynik"] == "wygrany")
        roi = sum(_zwrot_typu(r) - 1.0 for r in okazje)
        _braki_s = [r for r in _zwroty if _strumien(r) == nazwa]
        _czeka_s = [r for r in _czeka if _strumien(r) == nazwa]
        # cała drabinka w strumieniu drabinek — patrz `_szczeble_dnia`
        _szczeble_s = (
            _szczeble_dnia(log, settled + _braki_s + _czeka_s)
            if nazwa == "drabinki" else []
        )
        rec: dict = {
            "dni": skutecznosc_per_dzien(
                settled, dni=dni, poza=poza, braki=_braki_s,
                czekajace=_czeka_s, szczeble=_szczeble_s,
            ),
            "podsumowanie": {
                "rozliczone": len(settled),
                "trafione": trafione,
                "skutecznosc": (
                    round(trafione / len(settled), 3) if settled else None
                ),
                "okazje_rozliczone": len(okazje),
                "roi_flat": round(roi, 2),
                # typy rozliczone POZA publikacją (kwarantanna rynku / limit
                # meczu): nie wchodzą do trafień ani ROI wyżej, bo user ich
                # nie widział na liście — ale muszą mieć swoją liczbę.
                # Bez tego wygrana w kwarantannie nie istnieje w UI nigdzie
                # poza rozwinięciem konkretnego dnia i wygląda na zgubioną.
                "poza_n": len(poza),
                "poza_trafione": sum(1 for r in poza if r["wynik"] == "wygrany"),
                # 2. i 3. szczebel kart ze strony — osobno od hero
                **({
                    f"szczebel{nr}_{k}": v
                    for nr in (2, 3)
                    for k, v in (
                        ("n", sum(1 for r in _szczeble_s
                                  if r.get("szczebel") == nr
                                  and r["wynik"] in ("wygrany", "przegrany"))),
                        ("trafione", sum(1 for r in _szczeble_s
                                         if r.get("szczebel") == nr
                                         and r["wynik"] == "wygrany")),
                    )
                } if nazwa == "drabinki" else {}),
            },
        }
        klasy: dict[str, dict] = {}
        for r in settled:
            if not r.get("klasa"):
                continue
            k = klasy.setdefault(r["klasa"], {"n": 0, "trafione": 0})
            k["n"] += 1
            if r["wynik"] == "wygrany":
                k["trafione"] += 1
        if klasy:
            for k in klasy.values():
                k["skutecznosc"] = round(k["trafione"] / k["n"], 3)
            rec["klasy"] = klasy
        # PÓŁKI listy dnia (2026-09-21) — dla strumieni z listą dnia
        if nazwa in ("pewniaki", "druzyny") and settled:
            rec["polki"] = _polki_strumienia(
                settled, "druzyna" if nazwa == "druzyny" else "zawodnik")
        out[nazwa] = rec
    return out


# --- RAPORT UCZENIA: czy model robi postępy (2026-07-29) ---
#
# Zamówienie usera z 27.07: „user ma widzieć postęp sam, bez pytania mnie".
# Do dziś odpowiedź na „czy to się poprawia" wymagała ode mnie ręcznej sondy
# po księdze — a odpowiedź brzmiała NIE ([[czy-model-robi-postepy]]:
# deklaracja stała na 68–75% przez siedem paczek z rzędu, trafienia na 58%).
#
# CZEMU PACZKI PO N ROZLICZEŃ, A NIE TYGODNIE. Tydzień to od 3 do 90 typów
# zależnie od kalendarza, więc „ostatni tydzień gorszy" mówiłoby głównie
# o tym, ile było meczów. Paczka stałej wielkości ma ten sam ciężar
# statystyczny w każdym wierszu — i dopiero wtedy porównanie wiersz do
# wiersza cokolwiek znaczy.
#
# GRANICE PACZEK LICZYMY OD NAJSTARSZEJ. Dzięki temu raz pokazany wiersz już
# się nie zmienia, a rośnie tylko ostatni (oznaczony `pelna: False`). Gdyby
# ciąć od końca, każde nowe rozliczenie przesuwałoby wszystkie granice i
# tabela wyglądałaby co dzień inaczej, mimo że historia jest ta sama.
PACZKA_UCZENIA = 40         # rozliczeń na wiersz raportu
PACZKA_UCZENIA_MIN = 10     # krótszy ogon nie jest osobnym wierszem
PACZEK_W_RAPORCIE = 10      # ile ostatnich wierszy trzymamy w payloadzie
TREND_PACZEK = 3            # po tylu pierwszych/ostatnich liczymy kierunek

# ALARM POGORSZENIA (2026-08-05). Kierunek liczyliśmy i pokazywali na stronie
# od 04.08, ale cykl milczał — pogorszenie dało się zobaczyć wyłącznie wtedy,
# gdy ktoś sam wszedł w zakładkę „Czy się uczymy".
#
# 3 pp, bo tyle mniej więcej dzieli nas od progu opłacalności ([[prog-
# oplacalnosci-63]]). To jest jednak tylko PODŁOGA progu: prawdziwy próg liczy
# się z rozrzutu samych paczek (`trend.szum`), bo 3 pp okazało się mniejsze niż
# naturalne wahanie strumienia — patrz komentarz przy `szum` w `raport_uczenia`.
# Próba 100 rozliczeń: przy 40 na paczkę trzy ostatnie dają 120, więc alarm
# z definicji nie odpali na doklejonym ogonie.
ALARM_TRENDU_PP = 0.03
ALARM_TRENDU_MIN_N = 100


def raport_uczenia(
    log: dict, rozmiar: int = PACZKA_UCZENIA,
) -> dict[str, dict]:
    """Postęp modelu w paczkach po `rozmiar` rozliczeń, per strumień.

    Każdy wiersz: od–do (daty meczów), ile weszło, ile model DEKLAROWAŁ,
    luka między jednym a drugim i ROI. Plus `trend`: średnia luka z trzech
    pierwszych paczek wobec trzech ostatnich — czyli jednozdaniowa odpowiedź
    na „czy się uczymy".

    Liczone na tych samych typach, co pokazywana skuteczność: bez sugestii,
    bez typów pomiarowych, bez typów spoza publikacji i bez rynków osobnych.

    TYLKO BIEŻĄCA EPOKA (2026-08-06). Ten raport nie filtrował po epoce, więc
    odpowiadał na „czy się uczymy" danymi z produktu, którego już nie ma.
    Zmierzone tego dnia na zawodnikach: okno alarmu to 104 typy mundialowe
    i 16 ligowych, a okno porównawcze — 120 mundialowych w całości. Alarm
    „luka pogłębiła się o 14,2 pp" mówił więc o mistrzostwach świata.
    To trzeci raz, gdy pomiar bez filtra epoki daje zły wniosek (patrz
    komentarz przy `_z_martwej_epoki` i przy stemplu `wersje`).

    CENA JEST ŚWIADOMA: strumień, który po odcięciu mundialu ma mniej niż
    sześć pełnych paczek, traci `trend` i zakładka mówi „za krótka historia".
    Puste miejsce jest uczciwsze niż wykres cudzego produktu.
    """
    log = widok_nauki(log)
    out: dict[str, dict] = {}
    for nazwa in STRUMIENIE:
        settled = sorted(
            (
                r for r in log.values()
                if r.get("wynik") in ("wygrany", "przegrany")
                and r.get("rynek_kod") not in RYNKI_OSOBNE
                and not r.get("odrzucony") and not r.get("poza_publikacja")
                and not r.get("sugestia") and r.get("p_model")
                and not _z_martwej_epoki(r) and _z_biezacej_epoki(r)
                and _strumien(r) == nazwa
            ),
            key=lambda r: r.get("kickoff_ts") or 0,
        )
        if not settled:
            continue
        paczki: list[dict] = []
        for i in range(0, len(settled), rozmiar):
            grp = settled[i:i + rozmiar]
            if len(grp) < PACZKA_UCZENIA_MIN and paczki:
                # ogon krótszy niż minimum doklejamy do poprzedniego wiersza,
                # zamiast pokazywać paczkę „3 typy, 33%" jako pełnoprawną
                paczki.pop()
                grp = settled[max(0, i - rozmiar):i + rozmiar]
            z_kursem = [r for r in grp if r.get("kurs") and float(r["kurs"]) > 1.0]
            traf = sum(1 for r in grp if r["wynik"] == "wygrany")
            hit = traf / len(grp)
            sr_p = sum(float(r["p_model"]) for r in grp) / len(grp)
            # NA ILU MECZACH STOI TA PACZKA (2026-08-14). Paczka to 40
            # ROZLICZEŃ, a jeden mecz potrafi ich dać czterdzieści — 14.08
            # okno alarmu drużyn (120 rozliczeń) to były CZTERY mecze z jednej
            # nocy, z czego jeden dawał 33% okna. Wynik w obrębie meczu jest
            # silnie zgodny (rożne albo padają, albo nie — dla wszystkich
            # typów naraz), więc „luka pogłębiła się o 11,5 pp przy szumie
            # 6,0" opisywało wtedy trzy mecze, a nie sto dwadzieścia
            # niezależnych obserwacji. Bez tej liczby alarm nie ma jak
            # powiedzieć, że jest zrobiony z jednego wieczoru.
            mecze_paczki = Counter(r.get("mecz_id") for r in grp)
            paczki.append({
                # ta sama doba co w kalendarzu Skuteczności (patrz `dzien_pl`)
                "od": dzien_pl(grp[0].get("kickoff_ts")),
                "do": dzien_pl(grp[-1].get("kickoff_ts")),
                "n": len(grp), "trafione": traf,
                "meczow": len(mecze_paczki),
                "najwiekszy_mecz": (mecze_paczki.most_common(1)[0][1]
                                    if mecze_paczki else 0),
                "hit": round(hit, 3),
                "deklaracja": round(sr_p, 3),
                "luka": round(hit - sr_p, 3),
                "roi": (
                    round(sum(
                        (float(r["kurs"]) - 1.0) if r["wynik"] == "wygrany"
                        else -1.0 for r in z_kursem
                    ) / len(z_kursem), 3) if z_kursem else None
                ),
                "pelna": len(grp) >= rozmiar,
            })
        rec: dict = {"paczki": paczki[-PACZEK_W_RAPORCIE:]}
        # KIERUNEK liczymy z PEŁNEJ historii, nie z przyciętej listy — inaczej
        # „od początku" znaczyłoby „od dziesiątej paczki wstecz" i trend
        # zmieniałby sens w miarę, jak rośnie księga. I tylko z paczek PEŁNYCH:
        # ostatni, niedokończony wiersz potrafi mieć 12 typów i skakać o 30 pp
        # z dnia na dzień — wpuszczony do trendu robiłby z niego alarm.
        pelne = [p for p in paczki if p["pelna"]]
        if len(pelne) >= 2 * TREND_PACZEK:
            start = pelne[:TREND_PACZEK]
            teraz = pelne[-TREND_PACZEK:]
            l_start = sum(p["luka"] for p in start) / len(start)
            l_teraz = sum(p["luka"] for p in teraz) / len(teraz)
            # OKNO DO OKNA, OSOBNO OD „OD POCZĄTKU" (2026-08-05).
            # `zmiana` mierzy się do PIERWSZYCH paczek w historii i to jest
            # dobre na stronie: odpowiada na „czy przez ten miesiąc coś się
            # poprawiło". Ale jako alarm nie nadaje się zupełnie — raz
            # przekroczony próg zostaje przekroczony do końca istnienia
            # produktu, bo punkt odniesienia się nie rusza. Alarm, który
            # świeci codziennie, przestaje być alarmem po tygodniu.
            # Dlatego `zmiana_ostatnio` porównuje trzy ostatnie paczki
            # z trzema POPRZEDNIMI — mówi „psuje się TERAZ", nie „jest gorzej
            # niż w lipcu".
            poprzednio = pelne[-2 * TREND_PACZEK:-TREND_PACZEK]
            l_poprzednio = sum(p["luka"] for p in poprzednio) / len(poprzednio)
            # ILE WYNOSI SAM SZUM (2026-08-05). Zmierzone tego dnia na
            # drużynach: luka kolejnych paczek to −6, −18, −21, +1, +4, −9,
            # −18, −27, −18 pp. Odchylenie rzędu 10 pp na paczkę oznacza, że
            # różnica dwóch trzypaczkowych okien waha się o ~8 pp SAMA Z SIEBIE.
            # Alarm z progiem 3 pp odpalałby więc niemal co cykl i po tygodniu
            # nikt by go nie czytał. `szum` to błąd standardowy tej różnicy —
            # alarm musi go przekroczyć, żeby w ogóle się odezwać.
            luki = [p["luka"] for p in pelne]
            sr = sum(luki) / len(luki)
            wariancja = sum((x - sr) ** 2 for x in luki) / len(luki)
            szum = (wariancja * 2.0 / TREND_PACZEK) ** 0.5
            rec["trend"] = {
                "luka_start": round(l_start, 3),
                "luka_teraz": round(l_teraz, 3),
                "zmiana": round(l_teraz - l_start, 3),
                "paczek": len(pelne),
                "luka_poprzednio": round(l_poprzednio, 3),
                "zmiana_ostatnio": round(l_teraz - l_poprzednio, 3),
                "szum": round(szum, 3),
                # ROZLICZENIA POD KOŃCEM TRENDU — nie liczba paczek. Alarm
                # potrzebuje próby, a paczka bywa doklejona (patrz wyżej), więc
                # „3 paczki" nie zawsze znaczy 3 × `rozmiar`.
                "n_teraz": sum(p["n"] for p in teraz),
                "n_start": sum(p["n"] for p in start),
            }
        out[nazwa] = rec
    return out


def ostrzezenia_trendu(uczenie: dict[str, dict]) -> list[str]:
    """Zdania o strumieniach, które trafiają WYRAŹNIE gorzej niż na starcie.

    Alarm, nie diagnoza: mówi, że luka między deklaracją a trafieniami rośnie,
    a nie dlaczego. Przyczyna bywa poza modelem (zmiana podaży rynków, inna
    liga w terminarzu) — dlatego to linia w logu, a nie brama.

    Mierzy `zmiana_ostatnio` (okno do okna), NIE `zmiana` (od początku
    historii) — patrz komentarz w `raport_uczenia`. Milczy przy poprawie,
    przy próbie mniejszej niż `ALARM_TRENDU_MIN_N` i wtedy, gdy spadek mieści
    się w zmierzonym szumie tego strumienia.
    """
    zdania = []
    for nazwa, rec in sorted(uczenie.items()):
        t = rec.get("trend") or {}
        n_teraz = int(t.get("n_teraz") or 0)
        zmiana = float(t.get("zmiana_ostatnio") or 0.0)
        prog = max(ALARM_TRENDU_PP, float(t.get("szum") or 0.0))
        if zmiana <= -prog and n_teraz >= ALARM_TRENDU_MIN_N:
            zdania.append(
                f"{nazwa}: luka pogłębiła się o {abs(zmiana) * 100:.1f} pp "
                f"({t['luka_poprzednio'] * 100:+.1f} -> "
                f"{t['luka_teraz'] * 100:+.1f} pp) na "
                f"{odmien(n_teraz, 'rozliczeniu', 'rozliczeniach', 'rozliczeniach')}"
                f", przy szumie {prog * 100:.1f} pp"
            )
    return zdania


# POMIAR PROGU POKRYCIA DRABINEK (2026-07-29). Próg 0,5 (radar.
# PROG_POKRYCIA_KARTY) był od początku ZAŁOŻENIEM: raz zszedł z 0,6, raz go
# nie podnieśliśmy, ale nigdy nie zmierzyliśmy, czy szczeble tuż pod nim
# faktycznie trafiają gorzej. Od tej wersji radar dopisuje najlepszy szczebel
# z pokryciem 0,40–0,50 do księgi jako typ POMIAROWY (`odrzucony`), czyli poza
# publikacją, poza Skutecznością i poza korektą strumienia. Ta funkcja
# zestawia obie grupy — dopiero ona odpowiada, czy próg jest w dobrym miejscu.
POWOD_POMIARU_POKRYCIA = "pokrycie_pod_progiem"
# linia rynku bez karty (faule popełnione), która przeszła całe sito — mierzona
# w tle od 21.09, zanim ban zejdzie (radar.POWOD_POMIARU_RYNKU, test zgodności)
POWOD_POMIARU_RYNKU = "rynek_bez_karty"
# linia 6/10 z siłą ≥ 0,70 po sicie v3 — mierzona w tle od 21.09, odkąd próg
# karty to 7/10 (radar.POWOD_POMIARU_POKRYCIA6, test zgodności)
POWOD_POMIARU_POKRYCIA6 = "pokrycie_6_z_10"
# DRUGI SZCZEBEL KARTY jako typ pomiarowy (2026-08-13) — patrz
# `pomiar_szczebli_drabinek`. Ta sama mechanika co przy progu pokrycia:
# rozlicza się w tle, poza Skutecznością i poza korektą strumienia.
POWOD_POMIARU_DRUGIEGO = "drugi_szczebel"
# szczebel „za drobne" (2026-09-15) — trzeci, pokazywany bez szansy
POWOD_POMIARU_TRZECIEGO = "trzeci_szczebel"


def _stat_drabinek(grp: list[dict]) -> dict:
    """n / trafione / hit / średnie deklarowane p / ROI dla grupy rekordów."""
    n = len(grp)
    z_kursem = [r for r in grp if r.get("kurs") and float(r["kurs"]) > 1.0]
    traf = sum(1 for r in grp if r["wynik"] == "wygrany")
    return {
        "n": n,
        "trafione": traf,
        "hit": round(traf / n, 3) if n else None,
        "sr_p": (
            round(sum(float(r["p_model"] or 0) for r in grp) / n, 3)
            if n else None
        ),
        "roi": (
            round(sum(
                (float(r["kurs"]) - 1.0) if r["wynik"] == "wygrany"
                else -1.0 for r in z_kursem
            ) / len(z_kursem), 3) if z_kursem else None
        ),
    }


def _p_przed_strumieniem(r: dict) -> float | None:
    """Szansa szczebla PRZED korektą strumienia — z rachunku publikacji."""
    rach = r.get("rachunek")
    if isinstance(rach, dict) and isinstance(rach.get("p_over_raw"), (int, float)):
        return float(rach["p_over_raw"])
    return None


def pomiar_szczebli_drabinek(log: dict) -> dict:
    """PIERWSZY szczebel karty (hero) wobec DRUGIEGO — osobno rozliczane.

    Zakładka Drabinki stoi na zdaniu usera „drugi szczebel bardzo często siada
    i jest jakby głównym celem, żeby go upolować". Do 13.08 księga zapisywała
    wyłącznie hero, więc to zdanie nie miało ani jednego rozliczenia, a cała
    ocena karty (`_oceń_karte` uśrednia przewagę OBU szczebli) opierała się na
    liczbie, której nikt nigdy nie sprawdził.

    Zwraca `{"hero": …, "drugi": …, "pary": …, "korekta_strumienia": …}`:

      * `hero` / `drugi` — statystyki obu poziomów (patrz `_stat_drabinek`),
      * `pary` — karty, w których rozliczone są OBA szczeble; `oba` liczy te,
        gdzie wszedł także drugi. To jedyna liczba odpowiadająca wprost na
        „jak często udaje się upolować cel", bo grupy niezależne mieszałyby
        karty z różnych dni i różnych rynków,
      * `korekta_strumienia` — deklaracja drugiego szczebla PRZED i PO ścięciu
        wspólną deltą, obie wobec tej samej częstości trafień. Kolejka pyta,
        czy korektę zmierzoną na hero wolno nakładać na drugi szczebel; ta
        para liczb jest odpowiedzią, gdy uzbiera się próba.

    `min_n` w wyniku mówi wprost, od ilu rozliczeń warto to czytać — bez tego
    pierwsze trzy karty wyglądają jak wniosek.
    """
    dr = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and r.get("zrodlo") == ZRODLO_DRABINKA
        and _z_biezacej_epoki(r) and not _z_martwej_epoki(r)
    ]
    drugie = [r for r in dr if r.get("szczebel") == 2]
    # hero: stempel 1 albo rekord bez stempla, ale NIE pomiarowy spod progu
    # pokrycia — tamten mierzy zupełnie co innego i ma własną funkcję
    hero = [
        r for r in dr
        if r.get("szczebel") != 2
        and r.get("odrzucenie_powod") != POWOD_POMIARU_POKRYCIA
    ]

    # PARY: ten sam mecz, ten sam zawodnik, ten sam rynek. Drugi szczebel jest
    # wyżej z definicji, więc jego wejście implikuje wejście pierwszego —
    # rozjazd w tej relacji znaczy błąd rozliczenia, nie ciekawy wynik.
    def _para(r: dict) -> tuple:
        return (r.get("mecz_id"), rotowire._norm(str(r.get("podmiot") or "")),
                r.get("rynek_kod"))

    po_parze: dict[tuple, dict] = {}
    for r in hero:
        po_parze.setdefault(_para(r), {})["hero"] = r
    for r in drugie:
        po_parze.setdefault(_para(r), {})["drugi"] = r
    pelne = [v for v in po_parze.values() if "hero" in v and "drugi" in v]
    oba = sum(1 for v in pelne
              if v["hero"]["wynik"] == "wygrany"
              and v["drugi"]["wynik"] == "wygrany")
    tylko_hero = sum(1 for v in pelne
                     if v["hero"]["wynik"] == "wygrany"
                     and v["drugi"]["wynik"] != "wygrany")
    niespojne = sum(1 for v in pelne
                    if v["drugi"]["wynik"] == "wygrany"
                    and v["hero"]["wynik"] != "wygrany")

    surowe = [p for p in (_p_przed_strumieniem(r) for r in drugie)
              if p is not None]
    traf_drugie = sum(1 for r in drugie if r["wynik"] == "wygrany")
    return {
        "hero": _stat_drabinek(hero),
        "drugi": _stat_drabinek(drugie),
        "pary": {
            "n": len(pelne),
            "oba": oba,
            "tylko_hero": tylko_hero,
            # rozliczenie, w którym wyższy szczebel wszedł, a niższy nie —
            # arytmetycznie niemożliwe, więc alarm o rozliczaniu, nie o modelu
            "niespojne": niespojne,
            "udzial_oba": round(oba / len(pelne), 3) if pelne else None,
        },
        "korekta_strumienia": {
            "n": len(surowe),
            "deklaracja_przed": (
                round(sum(surowe) / len(surowe), 3) if surowe else None
            ),
            "deklaracja_po": (
                round(sum(float(r["p_model"] or 0) for r in drugie)
                      / len(drugie), 3) if drugie else None
            ),
            "faktycznie": (
                round(traf_drugie / len(drugie), 3) if drugie else None
            ),
        },
        "min_n": KOREKTA_DRABINEK_MIN_N,
    }


def pomiar_progu_drabinek(log: dict) -> dict:
    """Opublikowane drabinki vs szczeble tuż pod progiem pokrycia.

    Zwraca {"opublikowane": {...}, "pod_progiem": {...}} z n / trafione /
    hit / sr_p / roi.

    JAK TO CZYTAĆ — i czego to NIE mówi. Grupy nie są bliźniacze: szczebel
    spod progu ma z definicji niższe `p_final` (bo p rośnie z pokryciem),
    więc wpuszczamy go do pomiaru już przy przewadze >= 0, a nie +3 pp
    (radar.MIN_EDGE_POMIARU — inaczej grupa byłaby pusta). Dlatego:
      * porównujemy przede wszystkim ROI, nie sam hit-rate — ROI uwzględnia
        cenę, a to właśnie ceną te grupy się różnią;
      * gdy „pod progiem" wychodzi PODOBNIE albo LEPIEJ, wniosek jest mocny:
        próg 0,5 nie zarabia, mimo że gra słabszą ręką;
      * gdy wychodzi gorzej, wniosek jest słabszy — część różnicy może
        pochodzić z luźniejszej bramy przewagi, nie z samego pokrycia.
    """
    dr = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and r.get("zrodlo") == ZRODLO_DRABINKA
    ]
    return {
        # drugi szczebel (`szczebel == 2`) jest też `odrzucony`, ale mierzy co
        # innego i ma własną funkcję — do żadnej z tych grup nie należy
        "opublikowane": _stat_drabinek([
            r for r in dr if not r.get("odrzucony") and r.get("szczebel") != 2
        ]),
        "pod_progiem": _stat_drabinek([
            r for r in dr
            if r.get("odrzucony")
            and r.get("odrzucenie_powod") == POWOD_POMIARU_POKRYCIA
        ]),
        # RYNEK BEZ KARTY (faule popełnione, 21.09): linie po pełnym sicie,
        # rozliczane w tle. Gdy `hit` dogoni `sr_p` (cenę), ban schodzi.
        "rynek_bez_karty": _stat_drabinek([
            r for r in dr
            if r.get("odrzucony")
            and r.get("odrzucenie_powod") == POWOD_POMIARU_RYNKU
        ]),
        # 6/10 PO SICIE v3 (21.09): czy próg 7/10 słusznie je wyciął —
        # gdy `hit` dogoni `sr_p`, próg wraca na 6/10
        "pokrycie_6_z_10": _stat_drabinek([
            r for r in dr
            if r.get("odrzucony")
            and r.get("odrzucenie_powod") == POWOD_POMIARU_POKRYCIA6
        ]),
    }


# --- MUNDIAL vs LIGI: rozbicie epok per rynek ---
# Powód (pomiar 2026-07-27, 408 rozliczonych typów): sezon ligowy wystartował,
# ale kwarantanna rynków patrzy na OKNO 40 OSTATNICH ROZLICZEŃ, a nie na
# kalendarz — dla rynków o dużym wolumenie połowa tego okna to wciąż mecze
# reprezentacji. Naturalne pytanie „może w ligach jest już lepiej?" sprawdziliśmy
# i odpowiedź brzmi NIE:
#
#   mundial (mecz < 21.07)         292 typy   57,4% trafień   ROI −13,5%
#   ligi    (mecz >= 21.07)        116 typów  65,7% trafień   ROI  −4,8%
#     z tego drużynowe              84        66,2%           ROI  −2,4%
#     z tego ZAWODNICZE             32        64,0%           ROI −11,2%
#
# Cała poprawa siedzi w rynkach drużynowych, których na mundialu w ogóle nie
# było; typy zawodnicze w ligach tracą praktycznie tyle samo co na turnieju.
# Sprawdzone też ważenie świeżością (półzanik 14 i 7 dni): ŻADEN wstrzymany
# rynek się nie odblokowuje, a strzały wychodzą wtedy nawet gorzej
# (−10,7% -> −12,6%). Wycięcie mundialu zwolniłoby odbiory (0 rozliczeń z lig),
# faule popełnione (1) i wywalczone (4) — czyli na BRAKU DANYCH, nie na dowodzie
# poprawy. Dlatego kwarantanny nie ruszamy; zamiast tego pokazujemy rozbicie,
# żeby moment przełomu dało się zobaczyć, a nie zgadywać.
KONIEC_MUNDIALU_TS = 1784592000   # 2026-07-21 00:00 UTC


def epoki_per_rynek(log: dict) -> dict:
    """Trafienia i ROI per rynek w rozbiciu mundial / ligi.

    Liczone na tej samej próbie co kwarantanna (typy modelu z kursem), żeby
    liczby dało się zestawić z jej progiem wprost.
    """
    log = widok_nauki(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and not r.get("sugestia") and not r.get("odrzucony")
        and _z_modelu(r) and r.get("kurs") and float(r["kurs"]) > 1.0
    ]

    def _blok(grp: list[dict]) -> dict | None:
        if not grp:
            return None
        traf = sum(1 for r in grp if r["wynik"] == "wygrany")
        roi = sum(_zwrot_typu(r) - 1.0 for r in grp) / len(grp)
        return {"n": len(grp), "trafione": traf,
                "skutecznosc": round(traf / len(grp), 3), "roi": round(roi, 3)}

    out: dict = {}
    for mk in sorted({r["rynek_kod"] for r in settled}):
        grp = [r for r in settled if r["rynek_kod"] == mk]
        mundial = [r for r in grp
                   if int(r.get("kickoff_ts") or 0) < KONIEC_MUNDIALU_TS]
        ligi = [r for r in grp
                if int(r.get("kickoff_ts") or 0) >= KONIEC_MUNDIALU_TS]
        # etykieta z samego rekordu — rozliczanie nie zna map z build_demo,
        # a każdy typ i tak nosi swoją polską nazwę rynku
        out[mk] = {"mundial": _blok(mundial), "ligi": _blok(ligi),
                   "nazwa": next((r.get("rynek") for r in grp if r.get("rynek")), mk)}
    return out


def _statshub_wynik(event_id: int, cache: dict) -> dict | None:
    """Wynik meczu z otwartego API statshub; cache per przebieg rozliczania."""
    if event_id in cache:
        return cache[event_id]
    try:
        r = statshub.fetch_event_result(event_id)
    except Exception:
        r = None
    cache[event_id] = r
    return r


def _statshub_strzaly(event_id: int, cache: dict) -> dict | None:
    """Strzały/celne per zawodnik z shotmapy statshub; cache per przebieg."""
    if event_id in cache:
        return cache[event_id]
    try:
        r = statshub.player_shots_from_shotmap(event_id)
    except Exception:
        r = None
    cache[event_id] = r
    return r


# ⚑⚑ HISTORIA ZAWODNIKA ZE STATSHUB JAKO ŹRÓDŁO ROZLICZENIA (2026-09-13).
#
# Typy zawodników w ligach, których 365Scores nie obsługuje (Saudi Pro League,
# Serie B, Championship…), nie miały w chmurze ani fauli, ani minut — bank
# trendów zna tylko mecze z propsami, a Sofascore wymaga domowego workera.
# Po siedmiu dniach szły na „zwrot, brak danych". Zmierzone 13.09 na typach
# 25.08–05.09: faule popełnione domykały się w 60%, wywalczone w 61%.
#
# `player/{id}/performance` oddaje mecz po meczu minuty, faule, strzały
# i celne — w każdej lidze, po TYM SAMYM numerze zawodnika i meczu, którego
# używa księga. Walidacja 13.09:
#   * zasięg: z 120 typów zamkniętych bez danych 70 da się rozliczyć,
#     19 okazuje się „nie zagrał" (0 minut), 9 to dogrywki, 22 brak meczu;
#   * zgodność z 365 na 144 rozliczonych typach: ten sam wynik zakładu
#     w 141 (98%) — faule wywalczone 15/15, strzały 62/63, celne 20/21,
#     faule popełnione 44/45.
#
# Dlatego to OSTATNIE źródło przed zwrotem (po 365, banku i shotmapie), tylko
# dla czterech zwalidowanych rynków i tylko w meczu bez dogrywki.
POLA_PERF_ROZLICZENIA = {
    "shots": "shots",
    "sot": "onTargetScoringAttempt",
    "fouls_committed": "fouls",
    "fouls_won": "wasFouled",
}
# ⚑ SPALONE TYLKO NA WŁASNYM ŹRÓDLE (01.11, etap 6 planu FotMob): w bazie FotMob
# = statshub w 100% na 4776 meczach (bramka 4b). Historia statshub tego rynku
# nie przeszła walidacji z 365, więc tam zostaje poza listą; na FotMob bez tego
# rynek spoza 365 czekałby na bank, którego po 29.10 nikt nie dopisuje.
POLA_PERF_WLASNE = {**POLA_PERF_ROZLICZENIA, "offsides": "totalOffside"}


def pola_perf() -> dict:
    """Rynki rozliczane z wiersza historii zawodnika przy obecnym źródle."""
    return POLA_PERF_WLASNE if statshub.wlasne_zrodlo() is not None else POLA_PERF_ROZLICZENIA
# jedno zapytanie na zawodnika na przebieg; typy czekają na dane do 7 dni
# i są pytane w każdym przebiegu, więc bez sufitu przebieg mógłby puchnąć
BUDZET_PERF_NA_PRZEBIEG = 150
# rekordy szerokiego zapisu kandydatów (`build_wc_fast.POMIAR_SZEROKI_KURS`)
# sięgają po historię statshub dopiero, gdy w budżecie zostaje więcej niż tyle
POWOD_POMIARU_SZEROKIEGO = "pomiar_szeroki"
REZERWA_PERF_DLA_TYPOW = 75
PERF_ZERO_MINUT_PO_S = 6 * 3600


# ścieżka bez 365 (historia statshub / bank trendów) nie rozlicza wcześniej —
# świeże liczby bywają migawką z trwającego meczu (Słowenia–Szkocja 26.09)
PERF_WARTOSC_PO_S = 4 * 3600
# 365 zna mecz, a nie zna nazwiska, i nie ma historii statshub, która by to
# rozstrzygnęła — po tylu godzinach wracamy do reguły „nie ma go = nie grał"
NIEZNANY_W_365_PO_S = 24 * 3600
POWOD_Z_LAWKI = "nie wyszedł w pierwszym składzie"
# numery nadawane przez nas (bank/365/odkrywanie z oferty) — statshub ich nie zna
PID_SYNTETYCZNY = 900_000_000


def _perf_pobrana(rec: dict, cache: dict) -> bool:
    """Czy historia statshub zawodnika jest w pamięci (pobrana bez błędu).

    Odróżnia „w historii nie ma tego meczu" (nie grał) od „historii jeszcze
    nie mamy" (budżet zapytań, numer syntetyczny) — `_perf_w_meczu` zwraca
    None w obu przypadkach."""
    # ⚑ PUSTA HISTORIA NIE JEST DOWODEM (poprawka 30.09 wieczorem). Numer
    # syntetyczny (≥ PID_SYNTETYCZNY) statshub zwraca jako pustą listę, a pusta
    # lista czytana jak „pobrano, meczu nie ma" dała 12 fałszywych „nie
    # zagrał" w pierwszym cyklu na 402b92d (Román 90', Montaño 66', Franco
    # 90', Olivera 90' — wszyscy z numerem z odkrywania oferty).
    pid = rec.get("podmiot_id")
    wlasne = statshub.wlasne_zrodlo()
    if wlasne is not None:
        # ⚑ WŁASNY STATSHUB (etap 6 planu FotMob): dowodem jest MECZ ze
        # składami (z ławką – rezerwowy ma wiersz z 0 minut), w którym nie ma
        # zawodnika ani pod numerem, ani pod nazwiskiem (`_perf_w_meczu`) –
        # i tylko zawodnika, którego tożsamość FotMob znamy (ma wiersze w bazie;
        # patrz `wlasny_statshub._zna_zawodnika`). Mecz bez składów w FotMob
        # (część pucharów) niczego nie dowodzi.
        try:
            return (bool(rec.get("mecz_id")) and wlasne.mecz_ze_skladami(int(rec["mecz_id"]))
                    and wlasne.zna_zawodnika(pid))
        except Exception:                                   # noqa: BLE001
            return False
    return (isinstance(pid, int) and 0 < pid < PID_SYNTETYCZNY
            and bool(cache.get(pid)))


def _perf_w_meczu(rec: dict, cache: dict, budzet: list[int]) -> dict | None:
    """Wiersz statystyk zawodnika z TEGO meczu z historii statshub albo None."""
    pid = rec.get("podmiot_id")
    wlasne = statshub.wlasne_zrodlo()
    if wlasne is not None:
        # własne źródło nie kosztuje zapytań i zna też numery zastępcze FotMob
        # (≥ 4·10⁹) – najpierw wiersz po numerze, potem po nazwisku (zawodnik,
        # którego typ ma inny numer niż wiersz FotMob)
        if not rec.get("mecz_id"):
            return None
        try:
            if isinstance(pid, int) and pid > 0:
                for wiersz in wlasne.fetch_player_performance(pid, limit=20) or []:
                    if int(wiersz["events"].get("id") or 0) == int(rec["mecz_id"]):
                        return wiersz["player_statistics_event"]
            return wlasne.wiersz_meczu_po_nazwie(int(rec["mecz_id"]), str(rec.get("podmiot") or ""))
        except Exception as e:                              # noqa: BLE001
            diagnostyka.cichy("wlasny_statshub", "performance_rozliczenie", e)
            return None
    if (not isinstance(pid, int) or pid <= 0 or pid >= PID_SYNTETYCZNY
            or not rec.get("mecz_id")):
        # numer syntetyczny: statshub go nie zna, zapytanie tylko zjada budżet
        return None
    if pid not in cache:
        if budzet[0] <= 0:
            return None                  # spróbujemy w kolejnym przebiegu
        # szeroki zapis kandydatów (pomiar do selektora, 18.10) nie może
        # zjadać zapytań typom ze strony — bierze tylko nadwyżkę budżetu
        if (rec.get("odrzucenie_powod") == POWOD_POMIARU_SZEROKIEGO
                and budzet[0] <= REZERWA_PERF_DLA_TYPOW):
            return None
        budzet[0] -= 1
        try:
            cache[pid] = statshub.fetch_player_performance(pid, limit=20)
        except Exception as e:
            diagnostyka.cichy("statshub", "performance_rozliczenie", e)
            cache[pid] = None
    for wiersz in cache[pid] or []:
        ev = statshub._pierwszy(wiersz.get("events"))
        ps = statshub._pierwszy(wiersz.get("player_statistics_event"))
        if int(ev.get("id") or ps.get("eventId") or 0) == int(rec["mecz_id"]):
            return ps
    return None


def _wartosc_z_perf(rec: dict, ps: dict | None, cache_sh: dict) -> float | None:
    """Statystyka rynku z wiersza historii — tylko w meczu BEZ dogrywki.

    Historia obejmuje cały mecz, a zakład regularny czas; mecz, którego końca
    nie da się potwierdzić (brak wyniku), też czeka.
    """
    mk = rec.get("rynek_kod")
    pole = pola_perf().get(mk)
    # rynek pochodny strzałów (zza pola, głową) historia nie rozbija — ale
    # ZERO strzałów ogółem to zero w każdym podzbiorze; więcej niż zero
    # zostawiamy shotmapie (2026-09-16)
    if pole is None and mk in statshub.SHOTMAP_DERIVED:
        pole = "shots"
        if ps is not None and ps.get("minutesPlayed") and ps.get(pole) not in (0, 0.0):
            return None
    if ps is None or pole is None or not ps.get("minutesPlayed"):
        return None
    v = ps.get(pole)
    if v is None:
        return None
    sr = _statshub_wynik(rec["mecz_id"], cache_sh)
    if sr is None or sr["extra_time"]:
        return None
    return float(v)


def _sofa_gracz(sofa: dict, rec: dict) -> tuple[dict | None, dict | None]:
    """Staty zawodnika z cache Sofascore (`sofa_results`, worker domowy) —
    dopasowanie po nazwisku. Zwraca (staty_lub_None, wpis_meczu_lub_None)."""
    e = sofa.get(str(rec["mecz_id"]))
    if not e:
        return None, None
    players = e.get("players") or {}
    normed = {scores365._norm(n): v for n, v in players.items()}
    skey = scores365.resolve_player_key(set(normed), rec["podmiot"])
    return (normed.get(skey) if skey else None), e


def _sofa_druzyna(sofa: dict, rec: dict) -> tuple[dict | None, dict | None]:
    """Staty drużyny z cache Sofascore — po znormalizowanej nazwie."""
    e = sofa.get(str(rec["mecz_id"]))
    if not e:
        return None, None
    teams = e.get("teams") or {}
    normed = {rotowire._norm(n): v for n, v in teams.items()}
    return normed.get(rotowire._norm(str(rec["podmiot"]))), e


# ⚑ ZAPASOWE ŹRÓDŁO ROZLICZEŃ DRUŻYNOWYCH: STATSHUB (2026-10-05). Rynki
# drużynowe (poza golami), sumy meczowe i „kto więcej" znały tylko 365 — gdy 365
# nie miało meczu, po 7 dniach szedł zwrot „brak danych" (19–20.09: 42 typy,
# Lyon–Rennes, Auxerre–Brest, Marseille–PSG; statshub miał komplet). Statshub
# zgadza się z naszymi rozliczeniami z 365 w 185 na 187 próbek.
STATSHUB_POLA_DRUZYNY = {
    "shots": "totalShotsOnGoal", "sot": "shotsOnGoal",
    "fouls": "fouls", "corners": "cornerKicks",
}
BUDZET_TEAM_PERF_NA_PRZEBIEG = 40
ROZLICZONE_ZE_STATSHUB: Counter = Counter()


def _statshub_druzyna(rec: dict, cache: dict, budzet: list[int]
                      ) -> tuple[dict, dict] | None:
    """(statystyki drużyny `podmiot_id`, statystyki rywala) z meczu
    `rec["mecz_id"]` albo None — brak meczu, dogrywka (statshub sumuje
    120 minut, zakład liczy 90) albo wyczerpany budżet zapytań."""
    pid, mid = rec.get("podmiot_id"), rec.get("mecz_id")
    if not pid or not mid:
        return None
    if pid not in cache:
        # własne źródło (etap 6 planu FotMob) nie kosztuje zapytań – sufit
        # budżetu chronił statshub, tu zostawiłby typy drużynowe na kolejne
        # przebiegi bez powodu
        if statshub.wlasne_zrodlo() is None:
            if budzet[0] <= 0:
                return None
            budzet[0] -= 1
        try:
            cache[pid] = statshub.fetch_team_performance(int(pid), limit=10)
        except Exception:                                   # noqa: BLE001
            cache[pid] = []
    for row in cache.get(pid) or []:
        ev = row.get("event") or {}
        try:
            if int(ev.get("id") or 0) != int(mid):
                continue
        except (TypeError, ValueError):
            continue
        if (ev.get("homeScoreOvertime") is not None
                or ev.get("homeScorePenalties") is not None):
            return None
        return (row.get("statistics") or {}), (row.get("opponentStatistics") or {})
    return None


def kartki_superbet_statshub(st: dict) -> tuple[float, float] | None:
    """Kartki drużyny wg Superbetu z pól statshub: (dolna, górna) granica.

    Superbet (Oficjalny Komunikat nr 06/2022 z 13.02.2024, pkt 2): żółta = 1,
    czerwona = 2, wykluczenie za dwie żółte = 3. Z samych liczników statshub
    nie odróżni czerwonej bezpośredniej (Y + 2R) od wykluczenia za drugą
    żółtą, jeśli druga żółta wchodzi do `yellowCards` (wtedy Y + R) —
    prawda leży w [Y + R, Y + 2R], więc rozliczamy tylko, gdy obie granice
    dają ten sam wynik zakładu.
    """
    y = st.get("yellowCards")
    if y is None:
        return None
    r = float(st.get("redCards") or 0)
    y = float(y)
    return (y, y) if r == 0 else (y + r, y + 2 * r)


def _wartosc_statshub(st: dict, klucz: str) -> tuple[float, float] | None:
    """(dolna, górna) wartość statystyki — dla wszystkiego poza kartkami równe."""
    if klucz == "kartki":
        return kartki_superbet_statshub(st)
    v = st.get(STATSHUB_POLA_DRUZYNY.get(klucz, ""))
    return None if v is None else (float(v), float(v))


def rozlicz(
    value_bets: list[dict],
    kupony_list: list[dict] | None = None,
    niedostepni: set[int] | None = None,
    conf_mids: set[int] | None = None,
    legi_pool: list[dict] | None = None,
    drabinki: list[dict] | None = None,
) -> dict:
    """Dopisz nowe typy do logu, rozlicz zakończone, zwróć podsumowanie.

    `drabinki` — typy „hero" z kart zakładki Drabinki (jobs/radar.py). Idą do
    tego samego logu i rozliczają się tą samą maszynerią, ale z flagą
    `zrodlo="drabinka"`, która trzyma je poza kalibracją, biasem i kwarantanną
    modelu (patrz `_z_modelu`). Bez tego „najlepsze typy" byłyby deklaracją
    bez pokrycia — nikt by nie wiedział, czy trafiają.
    """
    # ODCZYT KSIĘGI JEST WARUNKIEM CAŁEGO ROZLICZANIA. Gdy zapytanie padnie,
    # `get_key` zwróciłby None nie do odróżnienia od pustej księgi — dopisalibyśmy
    # świeże typy i nadpisali nimi całą historię (dataset kalibracji, kwarantanny
    # i Skuteczności). Wyjątek łapie `_rozlicz_i_zapisz` i zostawia poprzednie
    # wyniki nietknięte.
    log_raw, odczyt_ok = supa.get_key_ok("typy_log")
    if not odczyt_ok:
        raise RuntimeError(
            "nie udało się odczytać typy_log — rozliczanie pominięte, "
            "żeby nie nadpisać historii"
        )
    log = _migruj_log(log_raw or {})
    _uzupelnij_ekrany(log)
    _uzupelnij_znak_id(log)
    _dopisz_nowe(log, value_bets)
    _dopisz_nowe(log, drabinki or [])
    # legi kuponów też muszą być w logu (pewniaki spoza publikowanych typów)
    for k in kupony_list or []:
        _dopisz_nowe(log, [_kupon_leg_do_logu(l) for l in k["legi"]])
    # WŁASNE kupony usera (generator „ucz model") — ich legi też do logu, żeby
    # się rozliczyły; sam kupon trafia do kupony_log jako pominięty (niżej)
    kupony_wlasne = supa.get_key("kupony_wlasne") or {}
    for wk in kupony_wlasne.values():
        _dopisz_nowe(log, [_kupon_leg_do_logu(l) for l in (wk.get("legi") or [])
                            if l.get("mecz_id") and l.get("podmiot")])
    lib = supa.get_key("trend_lib") or {}
    sofa = supa.get_key("sofa_results") or {}   # cache Sofascore (worker domowy)
    now = int(time.time())
    # multi-liga: świeże trendy rozegranych meczów prosto z feedu statshub —
    # rozliczają mecze, których 365Scores nie zna (globalne propsy)
    try:
        _dolej_swieze_trendy(log, lib, now)
    except Exception as e:
        print(f"Dolewka trendów pominięta ({e})")
    cache_365: dict = {}
    cache_sh: dict = {}      # wyniki meczów statshub (fallback egzotyki)
    cache_sh_sm: dict = {}   # shotmapy statshub (fallback strzałów egzotyki)
    cache_perf: dict = {}    # historia zawodników statshub (patrz POLA_PERF_ROZLICZENIA)
    budzet_perf = [BUDZET_PERF_NA_PRZEBIEG]
    cache_tp: dict = {}      # historia drużyn statshub (zapas rozliczeń drużynowych)
    budzet_tp = [BUDZET_TEAM_PERF_NA_PRZEBIEG]
    ROZLICZONE_ZE_STATSHUB.clear()
    rozliczone_z_perf = Counter()
    # mecze przełożone: jeśli mecz wciąż figuruje w nadchodzących typach,
    # deadline braku danych nie może zamknąć jego legów jako zwrot
    mecze_przyszle = {
        b["mecz"] for b in value_bets if (b.get("kickoff_ts") or 0) > now
    }
    for k in kupony_list or []:
        for l in k["legi"]:
            if (l.get("kickoff_ts") or 0) > now:
                mecze_przyszle.add(l["mecz"])

    _snapshot_zamkniecia(log, value_bets, kupony_list or [], now)
    # mecz, którego nie było, zamykamy ZANIM zaczniemy szukać jego statystyk
    _zamknij_odwolane_mecze(log, now)

    for rec in log.values():
        if rec.get("wynik") or now - rec["kickoff_ts"] < MECZ_KONIEC_PO_S:
            continue
        mk = rec["rynek_kod"]

        # SUMA MECZOWA i „KTO WIĘCEJ" — obie potrzebują statystyk OBU drużyn
        if mk in MARKETY_SUMY or mk in MARKETY_WIECEJ:
            gid_n = _gid_365(rec, cache_365)
            wartosci = None
            _aet_n = gid_n is not None and scores365.after_extra_time(gid_n)
            if gid_n is not None and not _aet_n:
                try:
                    st_n = scores365.game_team_stats(gid_n)
                except Exception:
                    st_n = None
                klucz_staty = MARKETY_SUMY.get(mk) or MARKETY_WIECEJ[mk]
                if st_n and len(st_n) == 2:
                    # gospodarz z `podmiot`, gość = ta druga drużyna meczu.
                    # Nazwy dopasowujemy tolerancyjnie (patrz resolve_team_key)
                    kh = scores365.resolve_team_key(
                        set(st_n), str(rec["podmiot"])
                    )
                    if kh:
                        ka = next(k for k in st_n if k != kh)
                        wh = (st_n[kh] or {}).get(klucz_staty)
                        wa = (st_n[ka] or {}).get(klucz_staty)
                        if wh is not None and wa is not None:
                            wartosci = (float(wh), float(wa))
            # ZAPAS: statshub (patrz STATSHUB_POLA_DRUZYNY) — dopiero po
            # PERF_WARTOSC_PO_S, żeby 365 miało pierwszeństwo. `podmiot` to
            # gospodarz, więc `statistics` = gospodarz, `opponentStatistics` = gość.
            if (wartosci is None and not _aet_n
                    and now - rec["kickoff_ts"] >= PERF_WARTOSC_PO_S):
                _sh = _statshub_druzyna(rec, cache_tp, budzet_tp)
                if _sh is not None:
                    _k = MARKETY_SUMY.get(mk) or MARKETY_WIECEJ[mk]
                    _gh, _ga = _wartosc_statshub(_sh[0], _k), _wartosc_statshub(_sh[1], _k)
                    if _gh is not None and _ga is not None:
                        if _gh[0] == _gh[1] and _ga[0] == _ga[1]:
                            wartosci = (_gh[0], _ga[0])
                        elif mk in MARKETY_SUMY:
                            # czerwona kartka: rozliczamy tylko, gdy obie
                            # granice sumy dają ten sam wynik zakładu
                            _lo, _hi = _gh[0] + _ga[0], _gh[1] + _ga[1]
                            _t = lambda x: (x > rec["linia"] if rec["strona"] == "powyzej"
                                            else x < rec["linia"])
                            if _t(_lo) == _t(_hi):
                                wartosci = (_gh[0], _ga[0])
                    if wartosci is not None:
                        rec["zrodlo_wyniku"] = "statshub"
                        ROZLICZONE_ZE_STATSHUB[mk] += 1
            if wartosci is None:
                if (
                    now - rec["kickoff_ts"] > TERMIN_BRAK_DANYCH_S
                    and rec.get("mecz") not in mecze_przyszle
                ):
                    rec.update(wynik="zwrot", faktyczna=None,
                               rozliczono_ts=now, powod=POWOD_BRAK_DANYCH)
                continue
            wh, wa = wartosci
            if mk in MARKETY_SUMY:
                suma = wh + wa
                traf_n = (suma > rec["linia"] if rec["strona"] == "powyzej"
                          else suma < rec["linia"])
                faktyczna_n = suma
            else:
                zwyciezca = ("gospodarz" if wh > wa
                             else "gosc" if wa > wh else "remis")
                traf_n = rec["strona"] == zwyciezca
                # zapisujemy OBIE liczby — bez nich nie da się później
                # sprawdzić, czy rozliczenie było słuszne
                faktyczna_n = f"{wh:g}:{wa:g}"
            rec.update(
                wynik="wygrany" if traf_n else "przegrany",
                faktyczna=faktyczna_n, rozliczono_ts=now, zagral=True,
            )
            continue

        # RYNKI DRUŻYNOWE — osobna, prosta ścieżka (statystyki drużynowe 365)
        if mk in MARKETY_DRUZYNOWE:
            gid_t = _gid_365(rec, cache_365)
            wartosc_t = None
            _po_dogrywce = (
                gid_t is not None and scores365.after_extra_time(gid_t)
            )
            if _po_dogrywce and mk in MARKETY_DRUZYNOWE_90:
                # DOGRYWKA NIE ZAWIESZA ZAKŁADU — czytamy regulaminowy czas
                # (patrz MARKETY_DRUZYNOWE_90). Pusty wynik znaczy „365 nie
                # podało etapów/zdarzeń", nie „zero" — wtedy typ czeka dalej.
                try:
                    _dane_90 = (
                        scores365.game_scores_90(gid_t) if mk == "team_goals"
                        else scores365.game_team_cards_90(gid_t)
                    )
                except Exception:
                    _dane_90 = None
                if _dane_90:
                    _kt90 = scores365.resolve_team_key(
                        set(_dane_90), str(rec["podmiot"])
                    )
                    if _kt90:
                        wartosc_t = float(_dane_90[_kt90])
            if gid_t is not None and not _po_dogrywce:
                # DOPASOWANIE NAZWY DRUŻYNY PO ZBIORACH SŁÓW, nie po
                # identycznym napisie (poprawka 2026-07-30). 365Scores nazywa
                # kluby inaczej niż my („qarabag" / „qarabag agdam",
                # „sarmiento" / „sarmiento junin"), przez co 26 z 46 wiszących
                # typów drużynowych nie rozliczało się nigdy — patrz
                # `scores365.resolve_team_key`.
                if mk == "team_goals":
                    # goli nie ma w game/stats — bierzemy wynik meczu
                    try:
                        wyniki_t = scores365.game_scores(gid_t)
                    except Exception:
                        wyniki_t = None
                    if wyniki_t:
                        kt = scores365.resolve_team_key(
                            set(wyniki_t), str(rec["podmiot"])
                        )
                        wartosc_t = wyniki_t.get(kt) if kt else None
                else:
                    try:
                        st_t = scores365.game_team_stats(gid_t)
                    except Exception:
                        st_t = None
                    kt = (scores365.resolve_team_key(
                        set(st_t), str(rec["podmiot"])) if st_t else None)
                    if kt:
                        w_t = st_t[kt].get(MARKETY_DRUZYNOWE[mk])
                        wartosc_t = float(w_t) if w_t is not None else None
            if wartosc_t is None and mk == "team_goals":
                # FALLBACK egzotyki: wynik z otwartego API statshub (dowolna
                # liga, także spoza comp365 — Kosowo/Islandia/niższe). mecz_id
                # = event_id statshub, więc adresujemy wprost, bez mapowania.
                sr = _statshub_wynik(rec["mecz_id"], cache_sh)
                if sr is not None and not sr["extra_time"]:
                    pid = rec.get("podmiot_id")
                    if pid and pid == sr.get("home_id"):
                        wartosc_t = sr["home_goals"]
                    elif pid and pid == sr.get("away_id"):
                        wartosc_t = sr["away_goals"]
                    else:  # brak/niepewne id — awaryjnie po nazwie
                        tkn = rotowire._norm(str(rec["podmiot"]))
                        if sr.get("home_name") and rotowire._norm(sr["home_name"]) == tkn:
                            wartosc_t = sr["home_goals"]
                        elif sr.get("away_name") and rotowire._norm(sr["away_name"]) == tkn:
                            wartosc_t = sr["away_goals"]
            if (wartosc_t is None and mk != "team_goals" and not _po_dogrywce
                    and now - rec["kickoff_ts"] >= PERF_WARTOSC_PO_S):
                # ZAPAS: statshub (patrz STATSHUB_POLA_DRUZYNY); dogrywka i brak
                # meczu dają None — typ czeka na kolejne źródło
                _sh = _statshub_druzyna(rec, cache_tp, budzet_tp)
                _w = (_wartosc_statshub(_sh[0], MARKETY_DRUZYNOWE[mk])
                      if _sh is not None else None)
                if _w is not None:
                    _t = lambda x: (x > rec["linia"] if rec["strona"] == "powyzej"
                                    else x < rec["linia"])
                    if _w[0] == _w[1] or _t(_w[0]) == _t(_w[1]):
                        wartosc_t = _w[0]
                        rec["zrodlo_wyniku"] = "statshub"
                        ROZLICZONE_ZE_STATSHUB[mk] += 1
            if wartosc_t is None:
                # FALLBACK egzotyki (Warstwa 2): staty drużynowe z cache
                # Sofascore (worker domowy) — rożne/kartki/faule/strzały drużyny.
                tg, e_sofa = _sofa_druzyna(sofa, rec)
                if tg is not None and e_sofa and not e_sofa.get("extra_time"):
                    v = tg.get(mk)
                    if v is not None:
                        wartosc_t = float(v)
            if wartosc_t is None:
                if (
                    now - rec["kickoff_ts"] > TERMIN_BRAK_DANYCH_S
                    and rec.get("mecz") not in mecze_przyszle
                ):
                    rec.update(wynik="zwrot", faktyczna=None,
                               rozliczono_ts=now, powod=POWOD_BRAK_DANYCH)
                continue
            traf_t = (
                wartosc_t > rec["linia"] if rec["strona"] == "powyzej"
                else wartosc_t < rec["linia"]
            )
            rec.update(
                wynik="wygrany" if traf_t else "przegrany",
                faktyczna=wartosc_t, rozliczono_ts=now, zagral=True,
            )
            if rec.get("kurs") and rec.get("kurs_zamkniecia"):
                rec["clv_pct"] = round(
                    (rec["kurs"] / rec["kurs_zamkniecia"] - 1.0) * 100.0, 1
                )
            continue

        # pełne statystyki meczu z 365 (minuty + faule/przechwyty) — dostępne
        # tuż po końcowym gwizdku, niezależnie od odświeżeń banku trendów
        gid = _gid_365(rec, cache_365)
        staty = None
        if gid is not None:
            try:
                staty = scores365.game_player_match_stats(gid)
            except Exception:
                staty = None
        pkey = scores365.resolve_player_key(set(staty), rec["podmiot"]) if staty else None
        # ⚑ 365 ZNA MECZ, A NIE ZNA NAZWISKA ≠ „NIE ZAGRAŁ" (2026-09-30).
        # 365 pomija w statystykach zawodników z zerem minut, więc brak klucza
        # czytaliśmy jako zero — ale tak samo wygląda nazwisko zapisane inaczej.
        # Zmierzone 30.09: 149 zwrotów „nie zagrał" dla zawodników, którzy wg
        # statshub grali (Artur 90', D'Avilla 90', Florentin 90', Geovany
        # Soares 78'), czyli przegrane i wygrane schowane jako zwroty. Teraz
        # rozstrzyga historia statshub po NUMERZE zawodnika.
        nieznany_w_365 = bool(staty) and not pkey
        z_365 = bool(staty) and bool(pkey)
        superbet_zaklad = "superbet" in str(rec.get("bukmacher") or "").lower()

        # ⚑ BEZ 365 CZEKAMY NA KOMPLET (2026-09-30). Słowenia–Szkocja 26.09
        # rozliczyła się 144 min po gwizdku początkowym z liczbami jak z trwającego
        # meczu: Ferguson 0 fauli (statshub: 4), McGinn 4 wywalczone (6),
        # Hendry 3 (4). Rozliczenie jest nieodwracalne, więc ścieżka bez 365
        # rusza dopiero po PERF_WARTOSC_PO_S.
        if not z_365 and now - rec["kickoff_ts"] < PERF_WARTOSC_PO_S:
            continue

        # minuty i pierwszy skład: najpierw 365 (gdy zna zawodnika), potem
        # historia statshub po numerze, bank trendów, Sofascore
        minuty = None
        wyszedl = None        # czy w pierwszym składzie (reguła Superbetu)
        if z_365:
            minuty = float(staty[pkey].get("minutes", 0))
            if "started" in staty[pkey]:
                wyszedl = bool(staty[pkey]["started"])
        ps_perf = None
        if not z_365:
            ps_perf = _perf_w_meczu(rec, cache_perf, budzet_perf)
        _sh_koniec = (ps_perf is not None or _perf_pobrana(rec, cache_perf)) \
            and _statshub_wynik(rec["mecz_id"], cache_sh) is not None
        if minuty is None and ps_perf is not None and _sh_koniec:
            m_perf = float(ps_perf.get("minutesPlayed") or 0)
            if m_perf > 0:
                minuty = m_perf
                # statshub: zmiennik ma w `substitutedOut` numer zawodnika,
                # którego zastąpił (sprawdzone 30.09 na Węgry–Ukraina: Drambaev,
                # Nazaryna, M. Tóth — zmiennicy, Sudakov — od pierwszej minuty)
                wyszedl = ps_perf.get("substitutedOut") is None
        # ⚑ „NIE ZAGRAŁ" JEST NIEODWRACALNY — zero minut bierzemy z historii
        # dopiero, gdy mecz jest potwierdzenie skończony i minęło kilka godzin
        # (świeży wiersz bywa niewypełniony, a pusty = 0 dałby fałszywy zwrot).
        # Brak wiersza meczu w POBRANEJ historii też znaczy zero: statshub
        # trzyma wyłącznie mecze, w których zawodnik wszedł na boisko.
        if (minuty is None and _sh_koniec
                and now - rec["kickoff_ts"] > PERF_ZERO_MINUT_PO_S):
            minuty = 0.0
            rozliczone_z_perf["nie_zagral"] += 1
        if minuty is None and not nieznany_w_365:
            minuty = _minuty_z_banku(rec, lib)
        if minuty is None:
            # FALLBACK egzotyki (Warstwa 2): minuty z cache Sofascore
            pg, _e = _sofa_gracz(sofa, rec)
            if pg is not None and pg.get("minutes") is not None:
                minuty = float(pg["minutes"])
        if minuty is None and nieznany_w_365:
            # historii statshub nie ma (numer syntetyczny, budżet zapytań) —
            # po terminie wracamy do starej reguły „nie ma go w 365 = nie grał"
            if now - rec["kickoff_ts"] < NIEZNANY_W_365_PO_S:
                continue
            minuty = 0.0
        if minuty is not None and minuty <= 0:
            rec.update(wynik="zwrot", faktyczna=0.0, rozliczono_ts=now,
                       powod="nie zagrał", zagral=False)
            continue
        # ⚑ REGUŁY BUKMACHERÓW (właściciel 30.09): Superbet zwraca zakład na
        # zawodnika, który NIE wyszedł w pierwszym składzie (także gdy wszedł
        # z ławki); Betclic liczy każdą minutę gry. Pomiar 30.09: 333 z ~4700
        # typów Superbetu rozliczyliśmy jak zwykłe, choć zawodnik wchodził
        # z ławki. Nieznany skład (tylko bank/Sofascore) = rozliczamy zwykle.
        if superbet_zaklad and wyszedl is False:
            rec.update(wynik="zwrot", faktyczna=None, rozliczono_ts=now,
                       powod=POWOD_Z_LAWKI, zagral=True)
            continue

        wartosc = None
        if mk in MARKETY_365:
            # PUSTA MAPA TO NIE ZERO ZDARZEŃ — najdroższy błąd rozliczania,
            # znaleziony 2026-07-30 na zgłoszeniu usera („Marcel Reguła
            # niezaliczony, a miał 6 strzałów").
            #
            # 365Scores dla części meczów oddaje mapę strzałów PUSTĄ ({}), a
            # jednocześnie w statystykach meczu pokazuje, że zawodnik zagrał
            # 90 minut. Stary kod czytał to jako „zagrał, nie ma go w mapie,
            # czyli oddał 0 strzałów", zapisywał `faktyczna=0` i NIE PYTAŁ już
            # żadnego innego źródła — bo `wartosc` przestawała być pusta.
            # Statshub miał wtedy komplet (Reguła: 6 strzałów, 1 celny).
            # Skutek: typ „powyżej" przegrywał z automatu, a księga uczyła
            # kalibrację na zmyślonych zerach.
            #
            # Teraz „zagrał, a nie ma go w mapie" jest OSTATNIM wnioskiem, po
            # przepytaniu wszystkich źródeł — i tylko wtedy, gdy mapa w ogóle
            # kogoś zawiera (patrz `mapa_pusta` niżej).
            gra = None
            if gid is not None:
                try:
                    gra = scores365.game_player_shots(gid)
                except Exception:
                    gra = None
            mapy_puste = True       # czy ŻADNE źródło nie miało danych o meczu
            if gra:                 # pusty słownik = brak danych, nie zero
                mapy_puste = False
                skey = scores365.resolve_player_key(set(gra), rec["podmiot"])
                if skey:
                    wartosc = float(gra[skey].get(MARKETY_365[mk], 0))
            if wartosc is None and mk in pola_perf():
                # ⚑ HISTORIA PO NUMERZE PRZED BANKIEM (2026-09-30): wiersz
                # meczu z `performance` to komplet po gwizdku, a bank bywał
                # migawką z trwającego meczu (Słowenia–Szkocja 26.09)
                wartosc = _wartosc_z_perf(rec, ps_perf, cache_sh)
                if wartosc is not None:
                    rozliczone_z_perf[mk] += 1
            if wartosc is None and mk in ("shots", "sot"):
                # multi-liga: mecz spoza rozgrywek z comp365 nie ma gid —
                # strzały/celne rozliczamy z banku trendów statshub
                # (te same dane Opta, na których stoi scoring)
                wartosc = _wartosc_z_banku(rec, lib)
            if wartosc is None and mk in RYNKI_SHOTMAPY:
                # shotmapa z otwartego API statshub. Tylko mecze bez dogrywki —
                # shotmapa nie oddziela regularnego czasu.
                # ⚑ TAKŻE ZZA POLA I GŁOWĄ (2026-09-16): te rynki miały tylko
                # ścieżkę 365, więc w lidze bez 365 (Ekstraklasa: Hellebrand,
                # Korona–Górnik 15.09) karta wisiała do zwrotu, choć shotmapa
                # statshub — ta sama, z której powstała — była gotowa.
                sr = _statshub_wynik(rec["mecz_id"], cache_sh)
                if sr is not None and not sr["extra_time"]:
                    counts = _statshub_strzaly(rec["mecz_id"], cache_sh_sm)
                    if counts:
                        mapy_puste = False
                        # id zawodników bywają w innej przestrzeni niż shotmapa
                        # — dopasowujemy po nazwisku, jak ścieżka 365
                        normed = {scores365._norm(n): v for n, v in counts.items()}
                        skey = scores365.resolve_player_key(set(normed), rec["podmiot"])
                        if skey is not None and normed[skey].get(mk) is not None:
                            wartosc = float(normed[skey][mk])
            if wartosc is None and mk in RYNKI_SHOTMAPY:
                wartosc = _wartosc_z_perf(rec, ps_perf, cache_sh)
                if wartosc is not None:
                    rozliczone_z_perf[mk] += 1
            if wartosc is None and mk in ("shots", "sot"):
                # FALLBACK egzotyki (Warstwa 2): strzały z cache Sofascore
                # (worker domowy) — np. liga bez shotmapy statshub.
                pg, e_sofa = _sofa_gracz(sofa, rec)
                if pg is not None and e_sofa and not e_sofa.get("extra_time"):
                    v = pg.get(mk)
                    if v is not None:
                        wartosc = float(v)
            if wartosc is None and minuty and not mapy_puste:
                # dopiero TERAZ: zagrał, źródła mecz znają i w żadnym go nie ma
                # przy tym rynku — czyli faktycznie zero zdarzeń
                wartosc = 0.0
        elif mk in MARKETY_LIB:
            # staty lineups obejmują CAŁY mecz — przy dogrywce nie nadają się
            # do rozliczenia rynku regularnego czasu (bank trendów zostaje)
            if (
                mk in MARKETY_365_STATY and staty and pkey
                and not scores365.after_extra_time(gid)
            ):
                w = staty[pkey].get(mk)
                wartosc = float(w) if w is not None else None
            # ⚑ historia po numerze PRZED bankiem (2026-09-30): Ferguson,
            # Słowenia–Szkocja 26.09 — bank 0 fauli, statshub 4 (patrz wyżej)
            if wartosc is None and mk in pola_perf():
                wartosc = _wartosc_z_perf(rec, ps_perf, cache_sh)
                if wartosc is not None:
                    rozliczone_z_perf[mk] += 1
            if wartosc is None:
                wartosc = _wartosc_z_banku(rec, lib)
            if wartosc is None:
                # FALLBACK egzotyki (Warstwa 2): faule/odbiory/przechwyty z
                # cache Sofascore (worker domowy) — jedyne źródło tych rynków
                # w egzotyce (statshub/365 ich nie mają).
                pg, e_sofa = _sofa_gracz(sofa, rec)
                if pg is not None and e_sofa and not e_sofa.get("extra_time"):
                    v = pg.get(mk)
                    if v is not None:
                        wartosc = float(v)
        if wartosc is None:
            # źródło nie ma jeszcze meczu — spróbujemy w kolejnym cyklu;
            # po terminie zamykamy jako zwrot, żeby nic nie wisiało "w grze"
            if (
                now - rec["kickoff_ts"] > TERMIN_BRAK_DANYCH_S
                and rec.get("mecz") not in mecze_przyszle
            ):
                rec.update(wynik="zwrot", faktyczna=None, rozliczono_ts=now,
                           powod=POWOD_BRAK_DANYCH)
            continue
        trafiony = (
            wartosc > rec["linia"] if rec["strona"] == "powyzej" else wartosc < rec["linia"]
        )
        if not trafiony:
            sz = _superzmiana(rec, gid, staty, lib, wartosc,
                              perf_ctx=(ps_perf, cache_perf, budzet_perf, cache_sh))
            if sz:
                wartosc, rec["powod"] = sz
                rec["superzmiana"] = True
                trafiony = True
            if gid is not None or ps_perf is not None:
                rec["superzmiana_spr"] = True  # sprawdzone — rewizja nie dubluje
        rec.update(
            wynik="wygrany" if trafiony else "przegrany",
            faktyczna=wartosc, rozliczono_ts=now, zagral=True,
        )
        if rec.get("kurs") and rec.get("kurs_zamkniecia"):
            rec["clv_pct"] = round(
                (rec["kurs"] / rec["kurs_zamkniecia"] - 1.0) * 100.0, 1
            )

    # ⚑ ILE TYPÓW CZEKA NA DANE I DLACZEGO (2026-08-17).
    #
    # Typ, którego nie umiemy zamknąć, po siedmiu dniach idzie na „zwrot" —
    # czyli znika z pomiaru bez śladu, choć klient go widział. Do dziś nikt
    # nie wiedział, ile ich jest: zmierzone jednorazowo 17.08 — 343 typy,
    # z tego 201 POKAZANYCH na stronie, najstarszy z 11.08. Rozbicie przyczyn
    # (na próbie 20 meczów): 142 typy po dogrywce (świadomie pomijane, bo
    # statystyki obejmują 120 minut), 32 na dopasowaniu nazwy drużyny
    # (naprawione tego dnia), 15 bez meczu u źródła.
    #
    # Ta linia ma to pokazywać W KAŻDYM cyklu, żeby narastająca kolejka nie
    # była znowu odkryciem po tygodniu ([[ciche-odrzucenia-zasada]]).
    if rozliczone_z_perf:
        print("Rozliczone z historii zawodników statshub (365 nie znało meczu): "
              + ", ".join(f"{k} {v}" for k, v in rozliczone_z_perf.most_common())
              + f" | zapytań {BUDZET_PERF_NA_PRZEBIEG - budzet_perf[0]}"
              f"/{BUDZET_PERF_NA_PRZEBIEG}")
    if ROZLICZONE_ZE_STATSHUB or budzet_tp[0] < BUDZET_TEAM_PERF_NA_PRZEBIEG:
        print("Rozliczone z historii drużyn statshub (365 nie miało statystyk): "
              + (", ".join(f"{k} {v}" for k, v in ROZLICZONE_ZE_STATSHUB.most_common())
                 or "0")
              + f" | zapytań {BUDZET_TEAM_PERF_NA_PRZEBIEG - budzet_tp[0]}"
              f"/{BUDZET_TEAM_PERF_NA_PRZEBIEG}")
    _czekaja = [
        r for r in log.values()
        if not r.get("wynik") and r.get("kickoff_ts")
        and now - int(r["kickoff_ts"]) > MECZ_KONIEC_PO_S
    ]
    if _czekaja:
        _bez_gid = sum(
            1 for r in _czekaja
            if r.get("mecz_id") in cache_365 and cache_365[r["mecz_id"]] is None
        )
        _pokazane = sum(
            1 for r in _czekaja
            if not r.get("odrzucony") and not r.get("poza_publikacja")
        )
        _dni = max(
            (now - int(r["kickoff_ts"])) / 86400.0 for r in _czekaja
        )
        print(
            f"Typy czekające na dane: {len(_czekaja)} "
            f"(pokazanych na stronie: {_pokazane}, "
            f"bez meczu u źródła: {_bez_gid}, "
            f"najstarszy {_dni:.1f} dnia; termin zwrotu "
            f"{TERMIN_BRAK_DANYCH_S // 86400} dni)"
        )

    # rewizja WSTECZ: legi przegrane przed wdrożeniem superzmiany (albo gdy
    # danych o zmianie jeszcze nie było) — każdy rekord sprawdzamy raz
    for rec in log.values():
        if (
            rec.get("wynik") != "przegrany"
            or rec.get("superzmiana_spr")
            or rec.get("strona") != "powyzej"
            or rec.get("rynek_kod") not in SUPERZMIANA_RYNKI
            or "superbet" not in str(rec.get("bukmacher") or "").lower()
        ):
            continue
        gid = _gid_365(rec, cache_365)
        if gid is None:
            # mecz bez 365 — superzmiana z historii statshub (30.09)
            sz = _superzmiana(rec, None, None, lib, rec.get("faktyczna"),
                              perf_ctx=(None, cache_perf, budzet_perf, cache_sh))
            if sz:
                wartosc, powod = sz
                rec.update(wynik="wygrany", faktyczna=wartosc, rozliczono_ts=now,
                           superzmiana=True, powod=powod, superzmiana_spr=True)
                continue
            # dane mogą dojść później — flagę "sprawdzone" wolno ustawić
            # dopiero, gdy mecz znaleziono (albo gdy szanse na dane minęły)
            if now - (rec.get("rozliczono_ts") or 0) > 72 * 3600:
                rec["superzmiana_spr"] = True
            continue
        rec["superzmiana_spr"] = True
        try:
            staty = scores365.game_player_match_stats(gid)
        except Exception:
            staty = None
        sz = _superzmiana(rec, gid, staty, lib, rec.get("faktyczna"))
        if sz:
            wartosc, powod = sz
            rec.update(wynik="wygrany", faktyczna=wartosc, rozliczono_ts=now,
                       superzmiana=True, powod=powod)

    # przycinanie: wpisy bez wyniku, których mecz był >30 dni temu, to śmieci
    # (nigdy się nie rozliczą); ROZLICZONE zostają — to dataset kalibracji
    log = {
        k: r for k, r in log.items()
        if r.get("wynik") or now - (r.get("kickoff_ts") or now) < 30 * 86400
    }
    # weryfikacje zwrotów po fakcie — stemple lądują w księdze tym samym zapisem
    for _wer in (weryfikuj_przelozone, weryfikuj_nie_zagral):
        try:
            _wer(log, now)
        except Exception as e:                               # noqa: BLE001
            print(f"Weryfikacja {_wer.__name__} pominięta ({e})")
    if supa.put_key_bezpiecznie("typy_log", log):
        _kopia_zapasowa_logu(log, now)
    # SIŁA Z KURSU 1X2 – pomiar w tle (patrz `raport_sily_z_kursu`)
    try:
        from ..model import uczony as _ucz
        _rs = raport_sily_z_kursu(log, supa.get_key(_ucz.KLUCZ_WAG) or {})
        print("Siła z kursu 1X2 (pomiar w tle, nie na stronie): " + (" | ".join(
            f"{k} n={v['n']} weszło {100*v['weszlo']:.1f}% model {100*v['model']:.1f}% "
            f"z kursu {100*v['z_kursu']:.1f}% Brier {v['brier_model']:.4f}→{v['brier_z_kursu']:.4f}"
            for k, v in sorted(_rs.items())) or "brak rozliczonych typów ze stemplem tempa"))
    except Exception as e:                                      # noqa: BLE001
        print(f"Siła z kursu 1X2: pomiar pominięty ({e})")

    # ---- historia kuponów ----
    # ten sam bezpiecznik co przy księdze typów: nieudany odczyt = pomijamy
    # całą sekcję kuponów zamiast nadpisać historię bieżącym cyklem
    log_kuponow_raw, kupony_odczyt_ok = supa.get_key_ok("kupony_log")
    if not kupony_odczyt_ok:
        raise RuntimeError(
            "nie udało się odczytać kupony_log — rozliczanie pominięte, "
            "żeby nie nadpisać historii kuponów"
        )
    log_kuponow = log_kuponow_raw or {}
    # wmerguj WŁASNE kupony (generator „ucz model") jako pominięte — rozliczą
    # się w tle i zasilą korelację/kalibrację (jak automatyczne pominięte)
    for wkey, wk in kupony_wlasne.items():
        klucz = f"wlasny:{wkey}"[:150]
        legi = wk.get("legi") or []
        if klucz in log_kuponow or len(legi) < 2:
            continue
        log_kuponow[klucz] = {
            "klucz": klucz, "slot": "wlasny", "horyzont": "wlasny", "styl": "wlasny",
            "cel": 0, "cel_label": "własny",
            "kurs_laczny": wk.get("kurs_laczny"), "p_model": wk.get("p_model"),
            "legi": legi, "pominiety": True, "pominiety_przez": "user",
            "opublikowano_ts": int(wk.get("zapisano_ts") or now), "wynik": None,
        }
    if kupony_wlasne:
        supa.put_key("kupony_wlasne", {})   # bufor przetworzony — czyścimy
    # kupony pominięte przyciskiem w UI (web zapisuje klucz -> ts albo
    # {ts, powod}); wpisy starsze niż 14 dni wypadają
    pominiete_raw = supa.get_key("kupony_pominiete") or {}

    def _pomin_ts(v) -> int:
        return int((v.get("ts") if isinstance(v, dict) else v) or 0)

    pominiete = {
        k: v for k, v in pominiete_raw.items()
        if now - _pomin_ts(v) < 14 * 86400
    }
    if len(pominiete) != len(pominiete_raw):
        supa.put_key("kupony_pominiete", pominiete)
    powody = {
        k: v.get("powod") for k, v in pominiete.items() if isinstance(v, dict)
    }
    # akcje z UI: wymiana lega (zastosuj alternatywę) i przebudowa po
    # składach (opt-in) — klucze z TTL 3 dni
    wymiany_raw = supa.get_key("kupony_wymiana") or {}
    wymiany = {
        k: ts for k, ts in wymiany_raw.items() if now - int(ts or 0) < 3 * 86400
    }
    if len(wymiany) != len(wymiany_raw):
        supa.put_key("kupony_wymiana", wymiany)
    przebudowy_raw = supa.get_key("kupony_przebudowa") or {}
    przebudowy = {
        k: ts for k, ts in przebudowy_raw.items()
        if now - int(ts or 0) < 3 * 86400
    }
    if len(przebudowy) != len(przebudowy_raw):
        supa.put_key("kupony_przebudowa", przebudowy)
    _kupon_do_logu(log_kuponow, kupony_list or [], now, niedostepni,
                   set(pominiete), powody=powody, wymiany=set(wymiany),
                   przebudowy=set(przebudowy), conf_mids=conf_mids,
                   legi_pool=legi_pool)
    kupony_hist = _rozlicz_kupony(log_kuponow, log, now)
    # ROI kuponów per horyzont (stawka 1 j./kupon; pominięte = niezagrane,
    # nie wchodzą) — liczone z PEŁNEGO logu przed przycinaniem
    kupony_roi: dict[str, dict] = {}
    for r in log_kuponow.values():
        if r.get("pominiety") or r.get("wynik") not in (
            "wygrany", "przegrany", "zwrot"
        ):
            continue
        h = r.get("horyzont") or "value"
        d = kupony_roi.setdefault(h, {"n": 0, "wygrane": 0, "zwrot_j": 0.0})
        d["n"] += 1
        if r["wynik"] == "wygrany":
            d["wygrane"] += 1
            # PODATEK OD STAWKI liczy się RAZ na kupon, nie od każdego typu —
            # kupon to jeden zakład o kursie łącznym (2026-07-31)
            d["zwrot_j"] += betting.kurs_netto(
                float(r.get("kurs_rozliczony") or r.get("kurs_laczny") or 0),
                r.get("tryb_podatku"),
            )
        elif r["wynik"] == "zwrot":
            # zakład anulowany: stawka wraca W CAŁOŚCI, razem z podatkiem
            d["zwrot_j"] += 1.0
    for d in kupony_roi.values():
        d["zwrot_j"] = round(d["zwrot_j"], 2)
        d["roi_j"] = round(d["zwrot_j"] - d["n"], 2)
    # WSZYSTKIE wygrane kupony — trwały log, który NIGDY nie znika (osobna
    # sekcja na Skuteczności). Zbierany z PEŁNEGO logu przed przycinaniem; raz
    # wygrany kupon zostaje na zawsze (superzmiana tylko dokłada wygrane).
    # Odchudzamy o pola doradcze aktywnego kuponu (rentgen), które w historii
    # są zbędne i tylko puchłyby payload.
    wygrane_log = supa.get_key("kupony_wygrane") or {}
    _POMIN_POLA = ("alternatywa", "wariant_b", "dolozenie", "najslabszy_idx")
    for r in log_kuponow.values():
        if r.get("wynik") != "wygrany" or not r.get("klucz"):
            continue
        wygrane_log[r["klucz"]] = {
            k: v for k, v in r.items() if k not in _POMIN_POLA
        }
    if wygrane_log:
        # log wygranych NIGDY nie maleje — nagły skurcz to znak, że odczyt
        # wyżej zwrócił pustkę po awarii, a nie że kupony zniknęły
        supa.put_key_bezpiecznie("kupony_wygrane", wygrane_log)
    kupony_wygrane = sorted(
        wygrane_log.values(),
        key=lambda r: -(r.get("rozliczono_ts") or r.get("opublikowano_ts") or 0),
    )
    # przycinanie: kupony rozliczone/anulowane starsze niż 21 dni wypadają
    # (UI i tak pokazuje top 40; payload nie może rosnąć bez końca)
    log_kuponow = {
        k: r for k, r in log_kuponow.items()
        if not r.get("wynik")
        or now - (r.get("rozliczono_ts") or now) < 21 * 86400
    }
    supa.put_key_bezpiecznie("kupony_log", log_kuponow)

    # ---- podsumowanie do UI ----
    # strzały niecelne/zablokowane (RYNKI_OSOBNE) NIE wchodzą do skuteczności
    # ani ROI — uczą się w tle (typy_log/kalibracja), ale nie są pokazywane.
    # Typy POMIAROWE (odrzucone przy progu) też zostają poza wszystkim —
    # nigdy nie były opublikowane, mierzy je tylko diagnostyka kategorii.
    #
    # ⚑ WIDOK ZBIORCZY LICZY TĘ SAMĄ LISTĘ CO ZAKŁADKI STRUMIENI (2026-08-16).
    # Filtr zamrożonej listy dnia wszedł 13.08 (`poza_zamrozona_lista`), ale
    # tylko do `skutecznosc_strumieni` — domyślna zakładka „wszystko" dalej
    # liczyła całą księgę. Zmierzone przy kontroli startowej 16.08:
    #
    #     widok zbiorczy   1307 typów   bilans −205,72 j.
    #     zamrożone listy   860 typów   bilans −120,52 j.
    #     13.08:  183 typy / −39,46 j.  wobec  22 typy / −0,55 j. na liście
    #
    # Czyli produkt pokazywał stratę o 85 jednostek większą od tej, którą
    # poniosła lista dnia, i robił to na typach, które z ogłoszonego składu
    # wypadły (zamknięta doba, zmiana wersji). To ta sama naprawa co 13.08,
    # dokończona po stronie widoku zbiorczego — historii nie ruszamy, typ
    # dalej rozlicza się i uczy model, przenosi się tylko do „policzonych
    # na próbę" (`poza_pub`), dokładnie jak w strumieniach.
    _lista_dnia = wczytaj_liste_dnia()
    # co REALNIE poszło na stronę — patrz `POKAZANE_KLUCZ` (bez dubli nazw)
    _na_stronie = wczytaj_pokazane(log)
    settled = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and r.get("rynek_kod") not in RYNKI_OSOBNE
        and not r.get("odrzucony")
        # BILANS OPISUJE LISTĘ, KTÓRĄ USER ZOBACZYŁ — dla dnia z ogłoszonym
        # składem rozstrzyga skład (w obie strony), dla starszych dni znacznik
        # `poza_publikacja`; patrz `opublikowany`
        and opublikowany(r, _lista_dnia, _na_stronie)
        # ⚑ DRABINKI TEŻ (2026-09-13, decyzja właściciela: „w Skuteczności
        # wszystko, co realnie było na stronie"). Do dziś widok „Wszystko"
        # pomijał karty Drabinek, choć stoją w zakładce Zawodnicy. Tabela
        # rynków (`po_rynku`) zostaje przy samym modelu — patrz niżej.
        # TYLKO OBECNY PRODUKT (2026-08-06). Skuteczność mieszała mistrzostwa
        # świata z ligą, czyli dwa różne silniki, dwa różne zakresy drużyn
        # i produkt sprzed zmiany zasad selekcji. Zmierzone tego dnia:
        #
        #     wszystko razem   779 typów   bilans −769 zł   57% trafień
        #     obecna liga      481 typów   bilans −352 zł   54%
        #     mistrzostwa      251 typów   bilans −395 zł   57%
        #
        # Ponad połowa liczby, którą pokazywaliśmy jako „nasz wynik", opisuje
        # więc silnik, którego nie ma w produkcie. To ta sama poprawka, co
        # w `raport_uczenia` (patrz tam) — pytanie „jak nam idzie" ma dotyczyć
        # tego, co dziś sprzedajemy.
        # ⚑ 30.09: filtr epoki zamieniony na `_do_skutecznosci` — reprezentacje
        # pokazane na stronie liczą się tak samo (patrz tam); mundial odcina data.
        and _do_skutecznosci(r)
        # OD DATY STARTU — dni sprzed niej nie mają zapisanego składu, więc
        # nie da się o nich powiedzieć, co było na stronie (patrz
        # `START_STATYSTYK`)
        and w_oknie_statystyk(r)
    ]
    okazje = [r for r in settled if not r["sugestia"] and r.get("kurs")]
    roi = sum(_zwrot_typu(r) - 1.0 for r in okazje)
    # typy poza publikacją (kwarantanna/limit meczu) ORAZ te, które wypadły
    # z zamrożonego składu dnia: w Skuteczności widoczne z oznaczeniem (pełna
    # transparentność), ale poza licznikami trafień/ROI — user ich na
    # ogłoszonej liście nie miał
    poza_pub = [
        r for r in log.values()
        if r.get("wynik") in ("wygrany", "przegrany")
        and r.get("rynek_kod") not in RYNKI_OSOBNE
        and not r.get("odrzucony")
        and not opublikowany(r, _lista_dnia, _na_stronie)
        and _do_skutecznosci(r)
        and w_oknie_statystyk(r)
    ]

    def _po_rynku(recs: list[dict]) -> list[dict]:
        out = []
        for mk in sorted({r["rynek_kod"] for r in recs}):
            grp = [r for r in recs if r["rynek_kod"] == mk]
            traf = sum(1 for r in grp if r["wynik"] == "wygrany")
            sr_p = sum(r["p_model"] for r in grp) / len(grp)
            out.append({
                "rynek_kod": mk, "rynek": grp[0]["rynek"], "n": len(grp),
                "trafione": traf,
                "sr_p_model": round(sr_p, 3),
                "czestosc": round(traf / len(grp), 3),
                # bias > 1 = model niedoszacowuje, < 1 = przeszacowuje;
                # stosowany w modelu dopiero od n>=25 (na razie raport)
                "bias": round((traf + 2.0) / (sr_p * len(grp) + 2.0), 3),
            })
        return out

    # sam model: drabinki mają inny rachunek szansy, a ta tabela porównuje
    # deklarację silnika z wynikiem
    po_rynku = _po_rynku([r for r in settled if _z_modelu(r)])

    # skuteczność DZIEŃ PO DNIU (realne typy, bez rynków osobnych) — z listą
    # typów danego dnia (co siadło); zasila przełącznik dnia na Skuteczności
    # typy zamknięte bez rozstrzygnięcia — osobny licznik dnia, żeby dzień
    # z padniętym źródłem nie wyglądał jak dzień z małym terminarzem
    # ⚑ TEŻ OD DATY STARTU (2026-09-11). Bez tego dzień sprzed startu
    # WRACAŁ do kalendarza przez sam licznik braków: `skutecznosc_per_dzien`
    # zakłada dzień dla każdego rekordu, także takiego, który do żadnej
    # liczby nie wchodzi. Zmierzone po wdrożeniu: werdykt liczył 7 typów
    # z 11.09, a kalendarz pokazywał 04.09, 03.09, 02.09, 01.09, 31.08…
    # ...i tylko typy ze strony (2026-09-13) — licznik dnia nie liczy tła.
    # Od 16.09 KAŻDY zwrot ze strony (nie tylko „brak danych") i typy
    # czekające na dane — patrz `_zwroty_dnia` / `_czekajace_dnia`.
    _braki_dni = _zwroty_dnia(log, _lista_dnia, _na_stronie)
    _czeka_dni = _czekajace_dnia(log, _lista_dnia, _na_stronie, now)
    # cała drabinka, nie tylko hero — patrz `_szczeble_dnia`
    _szczeble_dni = _szczeble_dnia(log, settled + _braki_dni + _czeka_dni)
    skutecznosc_dzienna = skutecznosc_per_dzien(
        settled, poza=poza_pub, braki=_braki_dni, czekajace=_czeka_dni,
        szczeble=_szczeble_dni,
    )
    # ...i to samo rozbite na strumienie (pewniaki / drużyny / drabinki),
    # bo „skuteczność" bez podziału mieszała trzy różne produkty
    strumienie = skutecznosc_strumieni(log, lista_dnia=_lista_dnia,
                                        pokazane=_na_stronie, now=now)
    for nazwa, s in strumienie.items():
        p_s = s["podsumowanie"]
        if p_s["rozliczone"]:
            print(
                f"Skuteczność [{nazwa}]: {p_s['trafione']}/{p_s['rozliczone']}"
                f" ({(p_s['skutecznosc'] or 0):.0%}), ROI flat"
                f" {p_s['roi_flat']:+.2f} j."
                + (
                    " | " + ", ".join(
                        f"{k}: {v['trafione']}/{v['n']}"
                        for k, v in sorted(s.get("klasy", {}).items())
                    ) if s.get("klasy") else ""
                )
            )

    # CZY MODEL ROBI POSTĘPY — paczki po 40 rozliczeń, automatycznie
    uczenie = raport_uczenia(log)
    for nazwa, rec in uczenie.items():
        t = rec.get("trend")
        if t:
            print(
                f"Uczenie [{nazwa}]: luka na starcie {t['luka_start']:+.3f}"
                f" -> teraz {t['luka_teraz']:+.3f}"
                f" (zmiana {t['zmiana']:+.3f}, paczek {t['paczek']})"
            )
    # ...a tu głośno, gdy kierunek jest zły. Linia wyżej drukuje się zawsze
    # i przy trzech strumieniach ginie w logu — pogorszenie musi mieć własne
    # zdanie, inaczej znowu trzeba je odkrywać ręcznie w zakładce.
    for _zdanie in ostrzezenia_trendu(uczenie):
        print(f"[uczenie] POGORSZENIE — {_zdanie}")

    # czy próg pokrycia drabinek (0,5) stoi w dobrym miejscu — pomiar w tle
    prog_drabinek = pomiar_progu_drabinek(log)
    if prog_drabinek["pod_progiem"]["n"]:
        o, pp = prog_drabinek["opublikowane"], prog_drabinek["pod_progiem"]
        print(
            f"Drabinki — próg pokrycia: opublikowane {o['trafione']}/{o['n']}"
            f" (ROI {o['roi']}), pod progiem {pp['trafione']}/{pp['n']}"
            f" (ROI {pp['roi']})"
        )

    try:
        _wagi_ts = float((supa.get_key("model_wagi") or {}).get("trenowano_ts") or 0) or None
    except Exception:
        _wagi_ts = None
    try:
        _transfer = supa.wczytaj_dzienniki_transferu()
    except Exception:
        _transfer = None
    _kontrola = kontrola_produktu(log, _na_stronie, now, _wagi_ts, log_kuponow,
                                  _transfer)
    for _spr in _kontrola["sprawdzenia"]:
        if not _spr["ok"]:
            print(f"⚑ KONTROLA [{_spr['kod']}]: {_spr['opis']}")

    ostatnie = sorted(
        settled + poza_pub + [
            r for r in log.values()
            if r.get("wynik") == "zwrot"
            and r.get("rynek_kod") not in RYNKI_OSOBNE
            and not r.get("odrzucony")
            # zwroty też tylko ze strony i od daty startu (2026-09-13) — bez
            # tego pasek wyników na stronie głównej dociągał tło
            and w_oknie_statystyk(r) and opublikowany(r, _lista_dnia, _na_stronie)
        ],
        key=lambda r: -(r.get("rozliczono_ts") or 0),
    )[:60]
    z_clv = [r for r in settled if r.get("clv_pct") is not None]
    diagnostyka = compute_diagnostyka(log)
    for nazwa, s in diagnostyka["kategorie"].items():
        print(
            f"Diag {nazwa}: n={s['n']} hit={s['hit']} śr.p={s['sr_p']} "
            f"Brier={s['brier']} logloss={s['logloss']}"
        )
    if diagnostyka["sklady"]:
        print("Sygnały XI: " + ", ".join(
            f"{k}: zagrał {v['zagral']}/{v['n']} ({v['pct']:.0%})"
            for k, v in diagnostyka["sklady"].items()
        ))
    kupony_diag = compute_kupony_diagnostyka(log_kuponow)
    for h, s in kupony_diag["kalibracja"].items():
        print(f"Kupony {h}: hit={s['hit']} vs śr.p={s['sr_p']} (n={s['n']}, Brier={s['brier']})")
    for rel, s in kupony_diag["korelacja"].items():
        print(
            f"Korelacja legów [{rel}]: obs={s['obs_oba']} vs indep={s['exp_indep']} "
            f"wsp={s['wsp']} (n_par={s['n_par']}, kara={s['kara_uzywana']})"
        )
    return {
        "diagnostyka": diagnostyka,
        "kupony_diag": kupony_diag,
        "podsumowanie": {
            # bez rynków osobnych (niecelne/zablokowane) — te są liczone osobno
            "opublikowane": sum(
                1 for r in log.values()
                if r.get("rynek_kod") not in RYNKI_OSOBNE
                and not r.get("odrzucony")
                and not r.get("poza_publikacja")
            ),
            "rozliczone": len(settled),
            "trafione": sum(1 for r in settled if r["wynik"] == "wygrany"),
            "roi_flat": round(roi, 2),
            "okazje_rozliczone": len(okazje),
            # OD KIEDY LICZYMY i ILE ZOSTAŁO PRZED TĄ DATĄ. Bez tej liczby
            # data startu byłaby cichym odrzuceniem kilku tysięcy rozliczeń
            # ([[ciche-odrzucenia-zasada]]); z nią strona może powiedzieć
            # wprost: „liczymy od 11 września, wcześniejsze 2643 typy zostają
            # w archiwum modelu".
            "start_statystyk": START_STATYSTYK,
            # ⚑ TA SAMA DEFINICJA CO `rozliczone` WYŻEJ, tylko po drugiej
            # stronie daty. Pierwsza wersja pomijała warunek `opublikowany`
            # i liczyła całą księgę — na produkcji dała 11 754 wobec 2643,
            # które user znał z werdyktu. Liczba, która ma tłumaczyć zniknięcie
            # dorobku, nie może być inna niż ten dorobek.
            "przed_startem_n": (
                sum(1 for r in log.values()
                    if r.get("wynik") in ("wygrany", "przegrany")
                    and r.get("rynek_kod") not in RYNKI_OSOBNE
                    and not r.get("odrzucony")
                    and opublikowany(r, _lista_dnia, _na_stronie)
                    and _z_biezacej_epoki(r) and not _z_martwej_epoki(r)
                    and not w_oknie_statystyk(r))
                if START_STATYSTYK else 0
            ),
            # CLV: dodatnie = braliśmy kursy lepsze niż zamknięcie rynku
            "clv_sr_pct": (
                round(sum(r["clv_pct"] for r in z_clv) / len(z_clv), 1)
                if z_clv else None
            ),
            "clv_n": len(z_clv),
            # TO SAMO POLICZONE RAZ NA ZDARZENIE — bo zagnieżdżone linie tego
            # samego zakładu („poniżej 13,5 / 14,5 / 15,5") wchodzą razem
            # i liczone osobno zawyżają trafienia. Patrz `skutecznosc_zdarzen`.
            "zdarzenia": skutecznosc_zdarzen(settled),
            # TYPY ZAMKNIĘTE BEZ ROZSTRZYGNIĘCIA (2026-08-02).
            #
            # Po `TERMIN_BRAK_DANYCH_S` typ bez danych ze źródła zamyka się
            # jako „zwrot" — ani trafiony, ani nietrafiony. Znika z każdego
            # licznika i z każdej krzywej. Zmierzone przy okazji naprawy
            # dopasowania nazw meczu: **115 typów** już tak zniknęło, 54 z nich
            # BYŁY na stronie — i nikt się o tym nie dowiedział, bo ta liczba
            # nie istniała nigdzie w UI.
            #
            # Dlatego wychodzi tu osobno, obok trafień. To jedyny licznik,
            # który mówi „tego nie wiemy" zamiast „to nie weszło", a różnica
            # jest zasadnicza: przy 115 sztukach to nie zaokrąglenie, tylko
            # jedna piąta wszystkiego, co kiedykolwiek pokazaliśmy.
            "nierozstrzygniete": _nierozstrzygniete(log, _lista_dnia, _na_stronie),
        },
        "po_rynku": po_rynku,
        "ostatnie": ostatnie,
        # skuteczność dzień po dniu (realne typy) — do przełącznika w UI
        "skutecznosc_dzienna": skutecznosc_dzienna,
        # ta sama skuteczność rozbita na strumienie: pewniaki / drużyny /
        # drabinki (każdy z własnym ROI i listą dni)
        "skutecznosc_strumienie": strumienie,
        # czy liczby się zgadzają — patrz `kontrola_produktu`
        "kontrola": _kontrola,
        # pomiar progu pokrycia drabinek (opublikowane vs tuż pod progiem) —
        # jedyna droga do odpowiedzi, czy 0,5 to dobra liczba
        "prog_drabinek": prog_drabinek,
        # postęp modelu w paczkach po 40 rozliczeń (deklaracja vs trafienia
        # vs ROI) — user ma to widzieć sam, bez pytania mnie
        "raport_uczenia": uczenie,
        # TEST W PRZÓD (pre-rejestracja w docs/forward-test-druzynowe-ponizej.md)
        # — jedyny zyskowny segment pomiaru 31.07, liczony od nowa na epoce,
        # na której model się jeszcze nie uczył. Do 40 rozliczeń CZYTAMY, ale
        # nie wyciągamy wniosków.
        "forward_test": forward_test(log),
        # mundial vs ligi per rynek — czy sezon klubowy zmienił obraz
        # (patrz `epoki_per_rynek`: na 27.07 NIE zmienił, poza drużynowymi)
        "epoki_per_rynek": epoki_per_rynek(log),
        "kupony": kupony_hist,
        "kupony_roi": kupony_roi,
        # WSZYSTKIE wygrane kupony (trwały log, nigdy nie znikają)
        "kupony_wygrane": kupony_wygrane,
    }
