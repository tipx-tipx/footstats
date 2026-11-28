"""Licznik cichych błędów — jedyna rzecz, która pokazuje, że dane przepadły.

Powód istnienia: przegląd 2026-08-04 policzył 79 miejsc w backendzie, gdzie
wyjątek jest łapany i zamieniany na `pass`/`continue`/`return []` bez logu.
Wszystkie cztery błędy znalezione 03–04.08 miały dokładnie ten podpis.
"""

from footstats import diagnostyka


def test_liczy_i_zeruje():
    diagnostyka.reset()
    assert diagnostyka.raport() == {}
    diagnostyka.cichy("statshub", "historia_druzyny")
    diagnostyka.cichy("statshub", "historia_druzyny")
    diagnostyka.cichy("365scores", "rozliczenie_statystyk")
    assert diagnostyka.raport() == {
        "statshub:historia_druzyny": 2,
        "365scores:rozliczenie_statystyk": 1,
    }
    diagnostyka.reset()
    assert diagnostyka.raport() == {}


def test_trzyma_pierwszy_komunikat_bledu(capsys):
    """Treść wyjątku bywa jedyną wskazówką, co się stało — bez niej diagnoza
    zaczyna się od powtarzania całego przebiegu."""
    diagnostyka.reset()
    diagnostyka.cichy("superbet", "linia_zawodnicza", ValueError("could not convert"))
    diagnostyka.cichy("superbet", "linia_zawodnicza", ValueError("inny komunikat"))
    diagnostyka.wypisz()
    out = capsys.readouterr().out
    assert "superbet:linia_zawodnicza=2" in out
    # pierwszy komunikat zachowany, drugi już nie nadpisuje
    assert "could not convert" in out
    assert "inny komunikat" not in out


def test_cichy_nigdy_nie_wybucha():
    """Wołane w bloku `except` — samo w sobie nie może rzucić, bo zamieniłoby
    połknięty błąd na wywalony cykl."""
    diagnostyka.reset()

    class Zlosliwy(Exception):
        def __str__(self):
            raise RuntimeError("nawet str() pada")

    try:
        diagnostyka.cichy("test", "zlosliwy", Zlosliwy())
    except Exception as e:  # pragma: no cover - to jest właśnie test
        raise AssertionError(f"licznik nie ma prawa rzucać: {e}") from e


def test_czysty_przebieg_nic_nie_pisze(capsys):
    diagnostyka.reset()
    diagnostyka.wypisz()
    assert capsys.readouterr().out == ""


# --------------------------------------------------------------- rentgen

def test_rentgen_przezywa_do_meta():
    """⚑ 2026-08-21. Lejek drabinek istniał tylko jako `print` w logu Actions,
    który znika po kilku dniach, a `/actions/runs/{id}/logs` wymaga praw
    admina do repo (403 nawet dla repo publicznego). Sesja 21.08 nie mogła
    przez to odczytać produkcyjnych liczb i musiała liczyć je dry-runem, który
    widzi połowę meczów. Rozkład ma trafiać do meta, tak jak `ciche_bledy`."""
    from collections import Counter

    diagnostyka.reset()
    diagnostyka.zapisz_rentgen("drabinki_lejek", Counter({"par": 1457}))
    diagnostyka.zapisz_rentgen("budzet_odkrywania", {"wyczerpany": "czas"})
    r = diagnostyka.rentgen()
    assert r["drabinki_lejek"] == {"par": 1457}
    assert r["budzet_odkrywania"]["wyczerpany"] == "czas"


def test_rentgen_pomija_pusty_rozklad():
    """Pusty rozkład to brak pomiaru, nie pomiar równy zeru — w meta nie ma
    po co trzymać pustych kluczy."""
    diagnostyka.reset()
    diagnostyka.zapisz_rentgen("nic", {})
    assert diagnostyka.rentgen() == {}


def test_reset_czysci_takze_rentgen():
    """Cykl woła `reset` na starcie; rozkład z poprzedniego przebiegu nie może
    udawać bieżącego — to ta sama pułapka co przy licznikach cichych błędów."""
    diagnostyka.reset()
    diagnostyka.zapisz_rentgen("drabinki_lejek", {"par": 1})
    diagnostyka.reset()
    assert diagnostyka.rentgen() == {}


# ---------------------------------------------------------------- pamięć ----
import sys

import pytest


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="pomiar tylko na Linuksie (Actions)")
def test_pamiec_etapow_trafia_do_rentgenu_i_logu(capsys):
    """⚑ 2026-11-28: cykle padają z „runner lost communication” bez logu –
    pamięć przy każdym znaczniku etapu ma być w meta (przeżyje padnięcie
    następnego cyklu) i w logu, w MB, z szczytem nie mniejszym niż bieżąca."""
    diagnostyka.reset()
    diagnostyka.etap("start")
    diagnostyka.etap("feed_trendow")
    pm = diagnostyka.rentgen()["pamiec_etapow"]["feed_trendow"]
    assert pm["szczyt"] > 0 and pm["rss"] > 0 and pm["wolne"] > 0
    assert pm["szczyt"] >= pm["rss"]
    assert "[pamięć] po etapie feed_trendow: proces" in capsys.readouterr().out
    # pierwszy znacznik nie zamyka żadnego etapu – nie ma czego mierzyć
    assert "start" not in diagnostyka.rentgen()["pamiec_etapow"]


def test_pamiec_czyta_proc_jak_na_linuksie(monkeypatch, capsys):
    """Parsowanie /proc sprawdzalne także lokalnie: podstawiony `resource`
    (ru_maxrss w KB, jak na Linuksie) i treść /proc/self/status, /proc/meminfo."""
    import builtins
    import io
    import types

    falszywy = types.SimpleNamespace(
        RUSAGE_SELF=0, getrusage=lambda _kto: types.SimpleNamespace(ru_maxrss=12_582_912))
    monkeypatch.setitem(sys.modules, "resource", falszywy)
    pliki = {
        "/proc/self/status": "Name:\tpython\nVmPeak:\t13000000 kB\nVmRSS:\t 9437184 kB\n",
        "/proc/meminfo": ("MemTotal:       16384000 kB\nMemFree:  100 kB\n"
                          "MemAvailable:    2097152 kB\nSwapTotal:       4194304 kB\n"
                          "SwapFree:        3145728 kB\nHugePages_Total:       0\n"),
    }
    prawdziwy = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: io.StringIO(pliki[p])
                        if p in pliki else prawdziwy(p, *a, **k))
    assert diagnostyka.pamiec() == {"szczyt": 12288, "rss": 9216, "wolne": 2048, "swap": 1024}
    assert diagnostyka.opis_pamieci("po etapie x") == (
        "[pamięć] po etapie x: proces 9216 MB, szczyt 12288 MB, "
        "wolne na maszynie 2048 MB, swap 1024 MB")
    diagnostyka.reset()
    diagnostyka.etap("start")
    diagnostyka.etap("oferta_superbet")
    assert diagnostyka.rentgen()["pamiec_etapow"]["oferta_superbet"]["szczyt"] == 12288
    assert "[pamięć] po etapie oferta_superbet" in capsys.readouterr().out


def test_pamiec_poza_linuksem_nic_nie_psuje(monkeypatch, capsys):
    """Lokalnie (Windows) brak modułu `resource`: pomiar milknie, a czas
    etapów liczy się jak dotąd."""
    import builtins

    prawdziwy = builtins.__import__

    def bez_resource(name, *a, **k):
        if name == "resource":
            raise ImportError("brak na Windowsie")
        return prawdziwy(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", bez_resource)
    diagnostyka.reset()
    assert diagnostyka.pamiec() is None
    assert diagnostyka.opis_pamieci("gdziekolwiek") == ""
    diagnostyka.etap("start")
    diagnostyka.etap("feed_trendow")
    r = diagnostyka.rentgen()
    assert "pamiec_etapow" not in r
    assert "feed_trendow" in r["czas_etapow"]
    assert capsys.readouterr().out == ""


def test_oddaj_pamiec_nigdy_nie_wybucha():
    """Wołane w środku cyklu po zwolnieniu kopii księgi – na Windowsie (brak
    glibc) i na Linuksie ma przejść bez wyjątku i bez zmiany rentgenu."""
    diagnostyka.reset()
    diagnostyka.oddaj_pamiec()
    diagnostyka.oddaj_pamiec()
    assert diagnostyka.rentgen() == {}
