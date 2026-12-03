"""Lekki job TYLKO-ROZLICZANIE — bez przeliczania modelu.

Po co osobno: pełny cykl (build_league) odkrywa mecze, paruje Superbet i liczy
model — ciężki i odpalany rzadko (cron chmury bywa dławiony do co 1-3h). A
rozliczenia nie mogą czekać: zakończony mecz powinien zamknąć kupon szybko.
`rozliczanie.rozlicz()` jest samowystarczalny — czyta typy_log / trend_lib /
kupony_log z Supabase, dolewa świeże trendy statshub, rozlicza i ZAPISUJE
z powrotem typy_log/kupony_log do Supabase. Tu odpalamy go z pustymi wejściami
(nic nowego nie publikujemy) i odświeżamy dwa klucze widoku, które czyta
aplikacja: `kupony` (aktywne) i `typy_wyniki` (skuteczność).

Można odpalać CZĘSTO (np. co ~20 min) niezależnie od dużego cyklu. Ten sam
mechanizm rozliczania korzysta teraz z fallbacków statshub (wynik + shotmapa),
więc rozlicza także egzotykę, której 365Scores nie zna — w całości z chmury.
"""

from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

# lokalnie: sekrety z pipeline/.env (gitignorowany). W GitHub Actions zmienne
# przychodzą ze środowiska — dotenv ich nie nadpisze.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env")
except Exception:
    pass

from .. import supa
from ..sources import statshub
from . import rozliczanie


def main() -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    rozliczanie.reset_stanu_uczenia()
    print(f"[{stamp}] START rozliczania (lekki job, bez przeliczania modelu)",
          flush=True)
    ma_supabase = bool(
        os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_KEY")
    )
    if not ma_supabase:
        print(f"[{stamp}] Brak sekretów Supabase — nie ma czego rozliczać, koniec.",
              flush=True)
        return
    # przy odciętym projekcie (402) nie ma czego rozliczać ani gdzie zapisać
    # — patrz `supa.straz_odciecia`
    supa.straz_odciecia("rozliczanie")
    try:
        # ⚑ WŁASNY STATSHUB (etap 6 planu FotMob): zapas po 365 (wynik, mapa
        # strzałów, historia zawodnika, statystyki drużyny) czyta naszą bazę
        # zamiast statshub; mecze z typami dociągamy z FotMob przed rozliczeniem
        wlasne = None
        if statshub.ZRODLO_STATYSTYK == "fotmob":
            from ..sources import dostawca, wlasny_statshub
            fotmob = dostawca.modul()     # FotMob albo 365scores (od 03.12)
            wlasne = wlasny_statshub.zbuduj(dociagnij=wlasny_statshub.DOCIAGNIJ_ROZLICZ)
            statshub.ustaw_wlasne_zrodlo(wlasne)
        wyniki = rozliczanie.rozlicz([], [])
        if wlasne is not None:
            print(f"[{stamp}] Własny statshub: liczniki {dict(wlasne.licz)}; "
                  f"{dostawca.nazwa()} {fotmob.statystyki()}", flush=True)
        # TEN SAM KLUCZ PISZE TEŻ DUŻY CYKL — i musi go pisać tak samo.
        # Do 2026-08-01 lekki job wrzucał kupony SUROWO z logu, więc co 20 minut
        # cofał normalizację robioną przez `build_wc_fast`: na produkcji kupon
        # 18–25 wracał do netto +72,8% przy wartości brutto −10,6%. Naprawa
        # w dużym cyklu żyła około półtorej godziny, do najbliższego przebiegu
        # tego joba. Szczegóły: rozliczanie.kupon_do_pokazania.
        # TA WARSTWA JEST KRYTYCZNA (rozliczanie.WARSTWY_KRYTYCZNE). Gdy padnie,
        # NIE nadpisujemy klucza `kupony` — na stronie zostaje poprzednia,
        # urealniona lista. Do 05.08 wyjątek dawał pusty słownik i cicho
        # publikował kupony z surową deklaracją szansy, czyli dokładnie ten błąd,
        # który ten job kiedyś wprowadzał co 20 minut (patrz komentarz wyżej).
        urealnienie = {}
        with rozliczanie.warstwa_uczenia("szansa_pokazywana") as _w:
            urealnienie = rozliczanie.szansa_pokazywana()
            _w.opisz(n=len(urealnienie))
        # ⚑ TEN JOB PISZE `kupony` CO 20 MINUT, WIĘC MUSI ZNAĆ TE SAME WARSTWY
        # CO DUŻY CYKL (2026-08-13). Bez ściągnięcia leg kuponu pokazywałby
        # szansę wyższą niż ta sama pozycja na liście typów — a wystarczyłby
        # jeden przebieg tego joba, żeby cofnąć to, co ustawił cykl (ta sama
        # klasa błędu co przy wartości netto, patrz komentarz wyżej).
        # Księga jest już wczytana wewnątrz `rozlicz`, ale te dwie warstwy
        # czytają ją same — koszt to jeden dodatkowy odczyt na 20 minut.
        sciaganie = None
        sciaganie_uczony = None
        with rozliczanie.warstwa_uczenia("sciaganie_karty") as _w:
            _ksiega_s = rozliczanie._migruj_log(supa.get_key("typy_log") or {})
            _marza = rozliczanie.marza_sciagania(_ksiega_s)
            _waga = rozliczanie.waga_sciagania(_ksiega_s, _marza)
            sciaganie = (_waga, _marza) if _waga else None
            # leg modelu uczonego — własna waga, jak na liście typów
            # (patrz `rozliczanie.kupon_do_pokazania`)
            _marza_u = rozliczanie.marza_sciagania(_ksiega_s, "uczony")
            _waga_u = rozliczanie.waga_sciagania(_ksiega_s, _marza_u, "uczony")
            # osobno drużyny i zawodnicy, jak w dużym cyklu (18.10)
            sciaganie_uczony = (rozliczanie.sciaganie_uczony_strumieni(_ksiega_s)
                                or ((_waga_u, _marza_u) if _waga_u else None))
            _w.opisz(n=(1 if _waga else 0),
                     opis=(f"w={_waga:.2f} / cena minus {_marza:.1%}"
                           if _waga else "za mała próba — legi bez zmian"))
        # ⚑ POMIAR „CZY BIJEMY CENĘ” MUSI PRZEŻYĆ TEN JOB (2026-10-06).
        # Liczył go tylko duży cykl, a ten job co 20 minut nadpisywał
        # `typy_wyniki` bez niego — sekcja „Model a kurs” w Kontroli przez
        # większość doby pisała „brak pomiaru”. Księga jest już w pamięci
        # procesu, więc to tylko rachunek, bez dodatkowego transferu.
        try:
            _ksiega_p = rozliczanie._migruj_log(supa.get_key("typy_log") or {})
            _przewaga = rozliczanie.przewaga_rynkow(_ksiega_p)
            _pasma = rozliczanie.przewaga_pasm(_ksiega_p)
            if _przewaga:
                wyniki["przewaga_rynkow"] = _przewaga
            if _pasma:
                wyniki["przewaga_pasm"] = _pasma
        except Exception as ex:
            print(f"[{stamp}] Pomiar przewagi nad ceną pominięty ({ex})", flush=True)
        if rozliczanie.krytyczne_padniete():
            print(f"[{stamp}] Kupony NIE nadpisane — padła warstwa "
                  f"{', '.join(rozliczanie.krytyczne_padniete())}; "
                  f"na stronie zostaje poprzednia lista.", flush=True)
            supa.put_key("typy_wyniki", wyniki)
            return
        aktywne = [
            rozliczanie.kupon_do_pokazania(k, urealnienie, sciaganie, sciaganie_uczony)
            for k in wyniki["kupony"]
            if k.get("wynik") is None and not k.get("pominiety")
        ]
        ok_k = supa.put_key("kupony", aktywne)
        ok_t = supa.put_key("typy_wyniki", wyniki)
        p = wyniki["podsumowanie"]
        print(
            f"[{stamp}] Rozliczono: {p['rozliczone']}/{p['opublikowane']} typów, "
            f"{p['trafione']} trafionych, ROI flat {p['roi_flat']:+.2f} j.; "
            f"{len(aktywne)} aktywnych kuponów; "
            f"push kupony={ok_k} typy_wyniki={ok_t}",
            flush=True,
        )
        # cichy błąd pushu nie może udawać sukcesu (jak w cycle.py)
        if not (ok_k and ok_t):
            raise RuntimeError(
                "push kupony/typy_wyniki do Supabase nie powiódł się"
            )
        print(f"[{stamp}] OK", flush=True)
    except Exception:
        supa.straz_odciecia("rozliczanie", badaj=False)
        print(f"[{stamp}] BŁĄD:\n{traceback.format_exc()}", file=sys.stderr,
              flush=True)
        sys.exit(1)
    finally:
        # licznik transferu w KAŻDYM jobie — ten chodzi co 20 min i do 08.09
        # był jedynym, który nie mówił, ile czyta (patrz supa._pamiec)
        print(supa.raport_egress(), flush=True)
        poza = supa.raport_poza_supabase()
        if poza:
            print(poza, flush=True)
        supa.straz_budzetu('rozliczanie', podnies=False)
        supa.zapisz_dziennik_transferu('rozliczanie')


if __name__ == "__main__":
    main()
