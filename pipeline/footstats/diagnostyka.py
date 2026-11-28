"""Licznik CICHYCH BŁĘDÓW — jedno miejsce, w którym widać, co przepadło.

PO CO TO POWSTAŁO (2026-08-04). Przegląd całego backendu policzył **79 miejsc**,
w których wyjątek jest łapany i zamieniany na `pass` / `continue` / `return []`
— bez jednej linii logu. Rozkład: `build_wc_fast` 13, `scores365` 13,
`statshub` 8, `sofa_worker` 7, `betclic` 4, reszta rozsypana.

Każde takie miejsce to potencjalny cichy ubytek danych. Nie jest to teoria:
WSZYSTKIE cztery błędy znalezione 03–04.08 miały ten sam podpis — kartki
gubione u obu bukmacherów, historia ucięta do 10 meczów, mecze znikające
z terminarza, sumy meczowe omijające bramy. Każdy z nich znaleźliśmy
przypadkiem, bo nic o nich nie mówiło.

ZASADA (feedback usera 04.08): „każde miejsce, które coś odrzuca, ma licznik
z powodem". Ten moduł jest najtańszym sposobem, żeby ją spełnić bez pisania
79 osobnych logów: `except Exception as e: diagnostyka.cichy("statshub",
"trendy", e)` i na koniec cyklu jedna linia zbiorcza.

CZEGO TO NIE ROBI: nie zmienia zachowania. Wyjątek dalej jest połykany, dane
dalej przepadają — ale przestaje to być niewidzialne. Naprawa konkretnego
miejsca to osobna decyzja, podjęta wtedy, gdy licznik pokaże, że boli.
"""

from __future__ import annotations

from collections import Counter

# klucz: "modul:powod" -> ile razy w BIEŻĄCYM przebiegu
_licznik: Counter = Counter()
# pierwszy komunikat per klucz — żeby dało się zacząć diagnozę bez powtarzania
# przebiegu; treść wyjątku bywa jedyną wskazówką, co się stało
_pierwszy: dict[str, str] = {}


def cichy(modul: str, powod: str, blad: BaseException | None = None) -> None:
    """Odnotuj, że coś zostało po cichu odrzucone.

    `modul` — skąd (np. "statshub"), `powod` — co robiliśmy (np. "trendy_meczu").
    Wołane w bloku `except`; NIE przerywa i nie zmienia przepływu.
    """
    klucz = f"{modul}:{powod}"
    _licznik[klucz] += 1
    if blad is not None and klucz not in _pierwszy:
        # WŁASNE `try` NIE JEST OSTROŻNOŚCIĄ NA WYROST. `str(wyjątek)` potrafi
        # rzucić (własna klasa z `__str__`, biblioteka z leniwym repr), a to
        # jest kod wołany WEWNĄTRZ bloku `except`. Bez tego narzędzie do
        # łapania cichych błędów samo zamieniłoby połknięty błąd w wywalony
        # cykl — złapane własnym testem przy pisaniu tego modułu.
        try:
            tresc = str(blad).strip() or blad.__class__.__name__
            _pierwszy[klucz] = f"{blad.__class__.__name__}: {tresc[:160]}"
        except Exception:
            _pierwszy[klucz] = blad.__class__.__name__


# RENTGEN PRZEBIEGU: nazwa pomiaru -> liczby {klucz: wartość}. To NIE są
# błędy, tylko rozkłady, które i tak liczymy i drukujemy — lejek drabinek,
# stan budżetów, powody odrzucenia kandydatów.
_rentgen: dict[str, dict] = {}


def zapisz_rentgen(nazwa: str, dane: dict) -> None:
    """Odłóż rozkład tego przebiegu do meta (obok `print` do logu).

    PO CO (2026-08-21). Rentgen lejka drabinek istniał WYŁĄCZNIE jako `print`
    w logu GitHub Actions — a ten znika po kilku dniach i wymaga tokena
    z prawami admina do repo (`/actions/runs/{id}/logs` oddaje 403 nawet dla
    repo publicznego). Skutek: sesja 21.08 nie mogła odczytać PRODUKCYJNYCH
    liczb lejka i musiała liczyć je dry-runem lokalnym, który widzi połowę
    meczów, bo wszystkie trzy budżety padają tam na czasie łącza. Czyli
    jedyne liczby, na których wolno ruszać progi drabinek, były niedostępne
    dokładnie wtedy, gdy były potrzebne.

    To ten sam wniosek, który zapadł 04.08 dla cichych błędów i jest tam
    zapisany wprost („w meta, a nie tylko w logu, bo log GitHub Actions
    znika po kilku dniach") — tyle że rentgen powstał później i tego kroku
    nie dostał.

    CZEGO TO NIE ROBI: nie liczy niczego nowego i nie zmienia zachowania.
    Bierze rozkład, który już powstał na potrzeby `print`, i odkłada go tam,
    gdzie przeżyje do następnej sesji.
    """
    if dane:
        _rentgen[nazwa] = {str(k): v for k, v in dane.items()}


# CZAS ETAPÓW CYKLU (2026-09-18): cykl trwa 43–48 min przy cronie co 15,
# a log Actions jest niedostępny bez tokena — więc sekundy per etap idą do
# meta jak każdy rentgen. `etap(nazwa)` zapisuje czas OD POPRZEDNIEGO
# znacznika pod nazwą etapu, który właśnie się skończył.
_etap_t: list[float] = []


# ⚑ PAMIĘĆ ETAPÓW (2026-11-28, etap 0 – sam pomiar, logika bez zmian). Od 22.11
# cykle padają z „The hosted runner lost communication with the server” po
# 74–91 min (12, 22, 24, 25, 26, 27.11), bez logu. Podejrzany brak pamięci
# runnera (16 GB): typy_log 339 MB, trend_lib 345 MB, players 83 MB i kopie
# tekstów w `supa._pamiec`. Zanim cokolwiek przytniemy, liczymy: przy każdym
# znaczniku etapu pamięć procesu teraz (VmRSS), szczyt od startu (ru_maxrss)
# i pamięć dostępna na całej maszynie (MemAvailable) – w MB, do logu i do meta.
# Tylko Linux (Actions); lokalnie na Windowsie zwraca None i nic nie pisze.
def pamiec() -> dict | None:
    """{"rss", "szczyt", "wolne", "swap"} w MB albo None poza Linuksem."""
    try:
        import resource
        szczyt = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0  # KB na Linuksie
    except Exception:  # noqa: BLE001 – brak modułu (Windows) albo błąd systemu
        return None
    out = {"szczyt": int(round(szczyt))}
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as f:
            for wiersz in f:
                if wiersz.startswith("VmRSS:"):
                    out["rss"] = int(round(int(wiersz.split()[1]) / 1024.0))
                    # ru_maxrss jądro aktualizuje z opóźnieniem – szczyt bywał
                    # o 1 MB niższy od bieżącej (test w Actions 28.11: 163 < 164)
                    out["szczyt"] = max(out["szczyt"], out["rss"])
                    break
        info: dict[str, int] = {}
        with open("/proc/meminfo", encoding="ascii", errors="replace") as f:
            for wiersz in f:
                czesci = wiersz.split()
                if len(czesci) >= 2 and czesci[1].isdigit():
                    info[czesci[0].rstrip(":")] = int(czesci[1])
        if "MemAvailable" in info:
            out["wolne"] = int(round(info["MemAvailable"] / 1024.0))
        if info.get("SwapTotal"):
            out["swap"] = int(round((info["SwapTotal"] - info.get("SwapFree", 0)) / 1024.0))
    except Exception:  # noqa: BLE001 – pomiar nie ma prawa wywalić cyklu
        pass
    return out


def opis_pamieci(gdzie: str) -> str:
    """Jedna linia do logu („[pamięć] …”) albo "" poza Linuksem."""
    pm = pamiec()
    if not pm:
        return ""
    czesci = [f"proces {pm['rss']} MB" if "rss" in pm else None,
              f"szczyt {pm['szczyt']} MB",
              f"wolne na maszynie {pm['wolne']} MB" if "wolne" in pm else None,
              f"swap {pm['swap']} MB" if "swap" in pm else None]
    return f"[pamięć] {gdzie}: " + ", ".join(c for c in czesci if c)


def oddaj_pamiec() -> None:
    """Oddaj systemowi pamięć po zwolnionej kopii księgi (2026-11-28, etap 1).

    Rekordy księgi to słowniki bez cykli – licznik referencji zwalnia je od
    razu po `x = None`, ale glibc trzyma zwolnione bloki u siebie i RSS
    procesu nie spada; `malloc_trim(0)` oddaje je maszynie. Poza Linuksem
    (Windows lokalnie) nic nie robi. Nie zmienia żadnych danych."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001 – brak glibc albo inny system
        pass


def etap(nazwa: str) -> None:
    import time as _t
    teraz = _t.monotonic()
    if _etap_t:
        cz = _rentgen.setdefault("czas_etapow", {})
        cz[nazwa] = round(cz.get(nazwa, 0.0) + teraz - _etap_t[0], 1)
        pm = pamiec()
        if pm:
            _rentgen.setdefault("pamiec_etapow", {})[nazwa] = pm
            print(opis_pamieci(f"po etapie {nazwa}"), flush=True)
    _etap_t[:] = [teraz]


def podetap(nazwa: str, sekundy: float) -> None:
    """Sekundy jednej części etapu – osobno od `czas_etapow` (05.11, analiza
    czasu cyklu). `etap()` dzieli cykl na kolejne odcinki; tu mierzymy części
    w środku odcinka bez zmiany jego granic, więc `czas_etapow` porównuje się
    dalej ze starymi cyklami. Nic nie zmienia w zachowaniu cyklu."""
    cz = _rentgen.setdefault("czas_podetapow", {})
    cz[nazwa] = round(cz.get(nazwa, 0.0) + float(sekundy), 1)


def rentgen_z_etapem(nazwa: str) -> dict[str, dict]:
    """rentgen() z domknięciem ostatniego etapu (użycie w literale meta)."""
    etap(nazwa)
    cz = _rentgen.get("czas_etapow")
    if cz:
        cz["_razem"] = round(sum(v for k, v in cz.items() if not k.startswith("_")), 1)
    return rentgen()


def rentgen() -> dict[str, dict]:
    """Wszystkie rozkłady tego przebiegu — do zapisania w meta cyklu."""
    return dict(_rentgen)


def reset() -> None:
    """Wyzeruj przed przebiegiem (cykl woła to na starcie)."""
    _licznik.clear()
    _pierwszy.clear()
    _rentgen.clear()
    _etap_t.clear()


def raport() -> dict[str, int]:
    """Ile czego przepadło — do zapisania w diagnostyce cyklu."""
    return dict(_licznik)


def wypisz(prog: int = 1) -> None:
    """Jedna linia zbiorcza na koniec cyklu (nic, gdy było czysto).

    `prog` — pomijaj klucze rzadsze niż tyle. Domyślnie pokazuj wszystko:
    pojedynczy cichy błąd w źródle historii to dokładnie ten przypadek,
    którego szukaliśmy tygodniami.
    """
    istotne = {k: v for k, v in _licznik.items() if v >= prog}
    if not istotne:
        return
    razem = sum(istotne.values())
    szczegoly = ", ".join(
        f"{k}={v}" for k, v in sorted(istotne.items(), key=lambda x: -x[1])
    )
    print(f"Ciche błędy: {razem} w tym przebiegu — {szczegoly}", flush=True)
    for k, v in sorted(istotne.items(), key=lambda x: -x[1])[:5]:
        if k in _pierwszy:
            print(f"   {k} (x{v}) pierwszy: {_pierwszy[k]}", flush=True)
