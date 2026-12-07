# -*- coding: utf-8 -*-
"""Pobieranie oferty Betclica JAKO OSOBNE ZADANIE (2026-08-08, decyzja usera).

PO CO ODDZIELNY JOB. Główny cykl ma twardy limit 35 minut i robi w nim
wszystko: dane, typy, kupony, rozliczenia. Betclic dostawał z tego ~3 minuty
i zdążał pobrać 3 mecze z 60 — a że pamięć oferty wygasa po dobie, wpisy
przepadały szybciej, niż je dobieraliśmy. Pełne pokrycie było nieosiągalne.

Zmierzone koszty, które o tym zdecydowały:
    oferta meczu z propsami   ~71 s   (bogaty Estoril poszedł w 4 s)
    oferta meczu bez propsów  30-40 s i tak zwraca zero
    kalendarz() do parowania  ~150 s
⚑ 2026-09-18: to NIE był koszt Betclica, tylko zamykanie strumienia (patrz
`betclic._zapytaj`) — po naprawie mecz ~0,5 s, kalendarz 1,4 s. Job
zostaje osobny, ale jeden przebieg obejmuje już cały zakres.

Ten job robi TYLKO jedno i ma na to własny czas: pobiera oferty i odkłada je
pod `betclic_oferty` w Supabase. Cykl główny czyta gotowe, kosztem zera sekund
(patrz build_wc_fast.bc_z_pamieci). Gdy job padnie, cykl pracuje na ostatnim
zapisie albo bez Betclica — dokładnie jak przed tą zmianą.

Zakres bierzemy z klucza `matches`, czyli z tego, co cykl i tak zapisał: dzięki
temu nie powtarzamy tu jego logiki (rozgrywki, parowanie, okna czasu), a job
z definicji patrzy na te same mecze co produkt.

    PYTHONUTF8=1 python -m footstats.jobs.betclic_oferty
"""
from __future__ import annotations

import os
import time

from dotenv import load_dotenv

from .. import supa
from ..sources import betclic
from .build_wc_fast import (
    BETCLIC_KLUCZ, MAX_MECZOW_W_PAMIECI_BC, OKNO_ODSWIEZENIA_BC_S,
    SWIEZOSC_BETCLIC_S, ZAKRES_MECZOW_KLUCZ, bc_rotuj_pamiec, bc_z_pamieci,
)

# Ile czasu wolno zużyć na pobieranie. Job chodzi osobno, więc limit jest jego
# własny — 20 minut przy ~71 s na mecz daje ~17 meczów na przebieg, czyli pełne
# pokrycie 60 meczów po trzech–czterech uruchomieniach.
BUDZET_S = float(os.getenv("BETCLIC_BUDZET_S", "1200"))
# Jak daleko w przód pobieramy. Dalsze mecze i tak nie mają jeszcze pełnej
# oferty, a zajęłyby miejsce najbliższym.
# ⚑ 18.09: cały zakres analizy (tryb ligowy liczy 5 dni). Dawne 4 dni i okno
# 48 h dla meczów bez propsów Superbetu wynikały z kosztu ~71 s na mecz,
# który okazał się blokującym zamykaniem strumienia (patrz betclic._zapytaj).
HORYZONT_S = 6 * 86400


def _mecze_w_zakresie(matches, teraz: int) -> dict[int, int]:
    """{mecz_id: kickoff} — mecze przed gwizdkiem, w których Superbet kwotuje
    zawodników.

    Ten sam filtr co w cyklu i z tego samego powodu: rozkład jest
    zerojedynkowy (zmierzone 08.08 — 70 ze 140 meczów ma 0 propsów, reszta od
    razu 20+), a mecz bez propsów kosztuje 30-40 s i zwraca zero.
    """
    lista = matches if isinstance(matches, list) else list((matches or {}).values())
    out: dict[int, int] = {}
    for m in lista:
        try:
            mid = int(m.get("id"))
            kick = int(m.get("kickoff_ts") or 0)
        except (TypeError, ValueError):
            continue
        if not mid or kick <= teraz or kick - teraz > HORYZONT_S:
            continue
        # ⚑ 2026-09-14: odsiew „bez propsów Superbetu" ZDJĘTY — założenie z 08.08
        # sprawdzone na żywo i fałszywe (Midtjylland–Brøndby: SB 0, Betclic 49
        # zawodników × 3 rynki). Kolejność pobierania: najpierw mecze z propsami
        # Superbetu (`_z_propsami_superbetu`), potem reszta po kickoffie.
        out[mid] = kick
    return out


def _z_propsami_superbetu(matches) -> set[int]:
    """Mecze, w których Superbet kwotuje zawodników — te pytamy PIERWSZE."""
    lista = matches if isinstance(matches, list) else list((matches or {}).values())
    out: set[int] = set()
    for m in lista:
        try:
            if int(m.get("propsy_superbet") or 0) > 0:
                out.add(int(m.get("id")))
        except (TypeError, ValueError):
            continue
    return out


def _main() -> int:
    load_dotenv(".env")
    supa.straz_odciecia("betclic")
    teraz = int(time.time())
    # ZAKRES = każdy mecz, który analizujemy (zapis cyklu); `matches` tylko
    # awaryjnie — tam są wyłącznie mecze, dla których cykl już miał dane
    matches = supa.get_key(ZAKRES_MECZOW_KLUCZ) or supa.get_key("matches")
    if not matches:
        print("Betclic: brak zakresu meczów — cykl jeszcze go nie zapisał")
        return 0
    kolejnosc = _mecze_w_zakresie(matches, teraz)
    if not kolejnosc:
        print("Betclic: brak meczów w zakresie (przed gwizdkiem, do 4 dni)")
        return 0

    pamiec_raw, odczyt_ok = supa.get_key_ok(BETCLIC_KLUCZ)
    if not odczyt_ok:
        # padnięty odczyt to NIE jest pusta pamięć — zapis z tak zbudowanego
        # stanu skasowałby dorobek poprzednich przebiegów
        print("Betclic: odczyt pamięci padł — kończę bez zapisu")
        return 1
    pamiec = dict(pamiec_raw or {})
    mamy = bc_z_pamieci(kolejnosc, pamiec, teraz,
                        SWIEZOSC_BETCLIC_S, OKNO_ODSWIEZENIA_BC_S)
    _sb = _z_propsami_superbetu(matches)
    # ⚑ KAŻDY PRZEBIEG ODŚWIEŻA CAŁY ZAKRES (2026-09-18). „Raz na mecz” (08.08)
    # stało na koszcie 71 s/mecz, którego już nie ma (~0,5 s). Pobrany raz mecz
    # czekał do doby na nowe rynki i ruchy kursu — Chery (zza pola 1,5 @3,9
    # rano) miał ofertę Betclica dopiero o 15:44. Cena OPUBLIKOWANEGO typu
    # zostaje zamrożona jak dotąd (kurs_ts), więc zmienia się tylko to, co
    # widzimy przy wyborze nowych typów.
    do_pobrania = sorted(
        kolejnosc.items(),
        key=lambda kv: (kv[0] not in _sb, kv[1]),
    )
    print(f"Betclic: {len(kolejnosc)} meczów w zakresie, {len(mamy)} już w pamięci, "
          f"{len(do_pobrania)} do pobrania (budżet {BUDZET_S:.0f} s)")
    if not do_pobrania:
        return 0

    nasze = []
    for mid, ts in do_pobrania:
        rec = next(
            (m for m in (matches if isinstance(matches, list)
                         else list(matches.values()))
             if str(m.get("id")) == str(mid)),
            None,
        )
        if not rec or not rec.get("gospodarz") or not rec.get("gosc"):
            continue
        nasze.append({"klucz": mid, "home": rec["gospodarz"],
                      "away": rec["gosc"], "kickoff_ts": ts})
    if not nasze:
        print("Betclic: żadnego meczu nie da się sparować (brak nazw drużyn)")
        return 0

    start = time.time()
    try:
        pary, luka = betclic.paruj_mecze(nasze)
    except (RuntimeError, OSError, ValueError) as e:
        print(f"Betclic: parowanie meczów padło ({e})")
        return 1
    print(f"Betclic: sparowano {len(pary)}/{len(nasze)} meczów "
          f"({time.time() - start:.0f} s na kalendarz)")

    pobrane = puste = bledy = 0
    czesc_meczu = konflikty = niespojne = 0
    for mid, ts in do_pobrania:
        bc = pary.get(mid)
        if not bc:
            continue
        if time.time() - start > BUDZET_S:
            print(f"Betclic: budżet czasu wyczerpany — pobrano {pobrane}, "
                  "reszta przy następnym uruchomieniu")
            break
        try:
            paczka = betclic.kursy_zawodnikow(int(bc["id"]))
        except Exception as e:
            # ⚑ SZEROKO, i to jest przemyślane (2026-08-08). Wąska lista
            # wyjątków przepuściła `AttributeError` z jednego zakładu i zabiła
            # CAŁY przebieg — razem z dwiema minutami parowania i szesnastoma
            # meczami, które czekały w kolejce. Jeden mecz nie ma prawa tyle
            # kosztować. Cisza się przy tym nie robi: liczymy błędy i piszemy
            # typ wyjątku, bo bez niego „mecz X — coś" jest bezużyteczne
            # ([[ciche-odrzucenia-zasada]]).
            bledy += 1
            print(f"Betclic: mecz {bc.get('nazwa') or mid} pominięty — "
                  f"{type(e).__name__}: {e}")
            continue
        gracze = paczka.get("players") or {}
        # zakładki „1. połowa" i dwie ceny jednej linii (2026-10-05) — licznik
        czesc_meczu += int(paczka.get("pominiete_czesc_meczu") or 0)
        konflikty += int(paczka.get("konflikty_cen") or 0)
        niespojne += int(paczka.get("niespojne_drabinki") or 0)
        if not gracze:
            # ⚑ 2026-09-14: pusty wynik ZAPAMIĘTUJEMY, ale na krótko
            # (`PUSTA_SWIEZOSC_BC_S` = 6 h w cyklu, nie dobę): pierwszy przebieg
            # po zdjęciu odsiewu Superbetu pobrał 10 meczów w 1200 s, 9 pustych,
            # i następna godzina pytałaby o te same. Spóźniona oferta Betclica
            # dostaje kolejną szansę po 6 h.
            puste += 1
            pamiec[str(mid)] = {"ts": int(time.time()), "players": {}}
            continue
        # nazwiska w oryginale jadą razem z ofertą: klucz `norm_name` ma człony
        # POSORTOWANE („avest hidde ter"), a odkrywanie szuka nim w statshubie
        # (patrz `build_wc_fast.odkryj_zawodnikow_z_oferty`)
        pamiec[str(mid)] = {"ts": int(time.time()), "players": gracze,
                            "player_names": paczka.get("player_names") or {}}
        pobrane += 1

    # ⚑ BEZPIECZNIK PORÓWNUJE Z ŻYWĄ CZĘŚCIĄ PAMIĘCI (07.12). Po przerwie
    # (cykl stał 01–07.12) w bazie leżało 1,6 MB wygasłej oferty i nowy,
    # poprawny zapis 0,5 MB był wstrzymywany w każdym przebiegu. Wpisy, które
    # rotacja i tak by wyrzuciła, nie są dorobkiem do ochrony.
    waga_zywych = supa.waga(bc_rotuj_pamiec(pamiec_raw or {}, kolejnosc, teraz,
                                            MAX_MECZOW_W_PAMIECI_BC))
    pamiec = bc_rotuj_pamiec(pamiec, kolejnosc, teraz, MAX_MECZOW_W_PAMIECI_BC)
    rynki = {
        mk
        for wpis in pamiec.values()
        for d in (wpis.get("players") or {}).values()
        for mk in d
    }
    print(f"Betclic: pobrane {pobrane}, bez oferty {puste}, błędy {bledy}; "
          f"w pamięci {len(pamiec)} meczów, rynków {len(rynki)}; "
          f"pominięte zakłady z części meczu (połowa/dogrywka) {czesc_meczu}, "
          f"rynki zawodników odrzucone: dwie ceny jednej linii {konflikty}, "
          f"kurs spada mimo wyższej linii {niespojne}")
    if (pobrane or puste) and not supa.put_key_bezpiecznie(
            BETCLIC_KLUCZ, pamiec, waga_poprzednia=waga_zywych):
        print("UWAGA: zapis oferty Betclica NIE POWIÓDŁ SIĘ")
        return 1
    return 0


def main() -> int:
    """Jak `_main`, ale zawsze drukuje licznik transferu z Supabase."""
    try:
        return _main()
    finally:
        print(supa.raport_egress(), flush=True)
        supa.zapisz_dziennik_transferu('betclic')


if __name__ == "__main__":
    raise SystemExit(main())
