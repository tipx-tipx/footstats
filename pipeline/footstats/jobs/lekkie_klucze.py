"""Lekkie klucze pod nową stronę (redesign, etap 7B, 2026-10-01).

Nowa strona czyta dokładnie to, co pokazuje – zamiast ciągnąć ciężkie klucze
i wycinać z nich u siebie (limit transferu Supabase, patrz nota przy
`push_supabase.KOSZYKI_PLAYERS`):

* `matches` dostaje numery drużyn i rozgrywek (herby z Sofascore dla KAŻDEJ
  drużyny, nie tylko z mapy w kodzie strony) i podsumowanie oferty meczu
  (ilu zawodników ma kurs, ile rynków, ile linii) – lista meczów nie musi
  pobierać całej siatki kursów, żeby to policzyć;
* `kursy_mNN` – kursy na zawodników per mecz, OSOBNO Superbet i Betclic.
  `odds_superbet` trzyma jedną liczbę (wyższą z dwóch) bez nazwy bukmachera,
  więc strona meczu podpisywała cenę Betclica jako Superbet;
* `zaw_kNN` + `zaw_indeks` – strona zawodnika: jeden koszyk po numerze
  zawodnika (10 ostatnich meczów na rynek + jego kursy) zamiast dwóch koszyków
  całych drużyn z 20 meczami, i lekki indeks do wyszukiwarki.

Same funkcje bez sieci i bez stanu cyklu – liczone z tego, co cykl i tak ma.
"""

from __future__ import annotations

from typing import Callable

KOSZYKI_KURSOW = 32
KOSZYKI_ZAWODNIKOW = 64
# okno historii na stronie zawodnika (kratki „X z 10”, dziennik mecz po meczu)
OKNO_ZAWODNIKA = 10


def dlugosc_okna_wystepow(minuty: list, okno: int = OKNO_ZAWODNIKA) -> int:
    """Ile pierwszych wpisów historii (od najnowszego) obejmuje okno `okno`
    WYSTĘPÓW (05.11): mecz „nie zagrał” (minuty 0) nie zajmuje miejsca, więc
    okno sięga dalej wstecz; mecz bez danych rynku (minuty < 0, kratka „?”)
    zajmuje. Wpisy „nie zagrał” w środku okna zostają (strona je liczy)."""
    zajete = 0
    for i, m in enumerate(minuty or []):
        if zajete >= okno:
            return i
        if (m or 0) != 0:
            zajete += 1
    return len(minuty or [])


def _f(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def uzupelnij_mecze(mecze: dict, ev_by_id: dict, odds_grid: dict) -> None:
    """Dopisuje do rekordów `matches` numery drużyn/rozgrywek i podsumowanie
    oferty. Zmienia `mecze` w miejscu; brak danych = brak pola (strona ma
    wtedy zapas), nigdy wymyślona wartość."""
    for mid, rec in mecze.items():
        ev = ev_by_id.get(mid) or ev_by_id.get(rec.get("id")) or {}
        for pole, zrodlo in (("gospodarz_id", "homeTeamId"),
                             ("gosc_id", "awayTeamId"),
                             ("turniej_id", "uniqueTournamentId")):
            v = ev.get(zrodlo)
            if v is None and zrodlo == "uniqueTournamentId":
                v = (ev.get("tournament") or {}).get("uniqueTournamentId")
            if v:
                rec[pole] = int(v)
        siatka = odds_grid.get(mid) or odds_grid.get(str(mid)) or {}
        rynki: set = set()
        linie = 0
        for rynki_z in siatka.values():
            for mk, l in (rynki_z or {}).items():
                rynki.add(mk)
                linie += len(l or {})
        rec["oferta"] = {"zawodnicy": len(siatka), "rynki": len(rynki),
                         "linie": linie}


def siatka_dwoch_kursow(
    odds_grid: dict,
    zrodla_grid: dict,
    nazwy: dict,
    sb_cache: dict,
    bc_cache: dict,
    znajdz_sb: Callable[[dict, str], dict],
    znajdz_bc: Callable[[dict, str], dict],
    brama_bc: Callable[[dict, dict], object] | None = None,
    rozjazd_cen: frozenset = frozenset(),
) -> dict:
    """{mecz_id: {zawodnik_id: {rynek: {linia: [superbet, betclic]}}}} – kurs
    „powyżej” u każdego bukmachera osobno (None = nie kwotuje tej linii).

    Szkielet (które linie) bierzemy z `odds_grid`, czyli dokładnie z tego, co
    cykl pokazał. Ceny – z pełnych ofert obu bukmacherów, tą samą funkcją
    wyszukiwania zawodnika co scoring. Gdy oferty zawodnika nie da się
    odnaleźć (np. inna pisownia w odkrywaniu), zostaje cena z siatki u tego
    bukmachera, którego wskazuje `zrodla_grid` – wiadomo przynajmniej, czyja
    jest, a drugi kurs zostaje pusty zamiast zgadniętego.

    `brama_bc(linie_sb, linie_bc) -> linie_bc_przyjete` (2026-10-05, w cyklu
    `betclic.linie_do_scalenia`): rynek Betclica niezgodny z Superbetem (inna
    statystyka – np. strzały Kabasakala 1,38 vs 3,10) traci cenę Betclica,
    a linia dostaje trzeci element `1` = „Betclic liczy inaczej” (front pisze
    „–” z podpowiedzią). Ta sama brama co w typach – strona nie może
    pokazywać „lepszego kursu” na inną statystykę.

    05.11: brama może oddać parę `(linie_przyjete, powod)` (`betclic.
    linie_do_scalenia`). Powód z `rozjazd_cen` (ceny mocno się różnią, ta sama
    statystyka) NIE chowa ceny – linia dostaje trzeci element `2` = „ceny
    bukmacherów mocno się różnią” i cena Betclica zostaje (właściciel: kurs
    12,00 Martino musi być widoczny). Pozostałe powody – jak dotąd `1`.
    """
    wynik: dict = {}
    for mid, gracze in (odds_grid or {}).items():
        sb_gracze = ((sb_cache or {}).get(mid) or {}).get("players") or {}
        bc_gracze = ((bc_cache or {}).get(mid) or {}).get("players") or {}
        for pid, rynki in (gracze or {}).items():
            nazwa = nazwy.get(pid) or nazwy.get(str(pid)) or ""
            sb_z = (znajdz_sb(sb_gracze, nazwa) if sb_gracze and nazwa else {}) or {}
            bc_z = (znajdz_bc(bc_gracze, nazwa) if bc_gracze and nazwa else {}) or {}
            obce = ((zrodla_grid or {}).get(mid) or {}).get(pid) or {}
            for mk, linie in (rynki or {}).items():
                sb_l = {_f(l): (v or {}).get("over") for l, v in (sb_z.get(mk) or {}).items()}
                bc_l = {_f(l): (v or {}).get("over") for l, v in (bc_z.get(mk) or {}).items()}
                bc_inaczej = bc_rozjazd = False
                if brama_bc is not None and bc_l:
                    _wynik = brama_bc(sb_z.get(mk) or {}, bc_z.get(mk) or {})
                    _przyjete, _powod = (_wynik if isinstance(_wynik, tuple)
                                         else (_wynik, None))
                    if not _przyjete:
                        if _powod in rozjazd_cen:
                            bc_rozjazd = True
                        else:
                            bc_l, bc_inaczej = {}, True
                kto = obce.get(mk) or {}
                cele: dict = {}
                for l, najlepszy in (linie or {}).items():
                    sb = sb_l.get(_f(l))
                    bc = bc_l.get(_f(l))
                    if sb is None and bc is None:
                        # oferty nie znaleźliśmy – cena z siatki u jej właściciela
                        if kto.get(l) == "Betclic":
                            if not bc_inaczej:
                                bc = najlepszy
                        else:
                            sb = najlepszy
                    para = [round(float(sb), 2) if sb else None,
                            round(float(bc), 2) if bc else None]
                    if bc_inaczej:
                        para.append(1)
                    elif bc_rozjazd and para[1] is not None:
                        para.append(2)
                    cele[str(l)] = para
                if cele:
                    wynik.setdefault(int(mid), {}).setdefault(int(pid), {})[mk] = cele
    return wynik


def stempluj_ceny_bukmacherow(typy: list[dict], kursy_dwa: dict) -> int:
    """Dopisuje typom zawodniczym `kursy_bukmacherow = {"Superbet": x,
    "Betclic": y}` z tej samej siatki co strona meczu (właściciel 06.10: po
    rozwinięciu karty cena u drugiego bukmachera).

    Stempel TYLKO, gdy znamy OBIE ceny tej samej linii – inaczej nie ma czego
    porównać, a karta nie pokazuje nic (właściciel: „jak nie da się sczytać,
    to się nie wyświetla”). Bez stempla zostają też: linia „Betclic liczy
    inaczej” (inna statystyka; trzeci element 1 – element 2, „ceny mocno się
    różnią”, to ta sama statystyka i stempel jest), typy „poniżej” (siatka zna
    tylko „powyżej”) i drużynowe. Zwraca liczbę ostemplowanych typów."""
    n = 0
    for t in typy or []:
        t.pop("kursy_bukmacherow", None)
        if (t.get("sugestia") or t.get("podmiot_typ") == "druzyna"
                or t.get("strona") != "powyzej"):
            continue
        try:
            linie = (((kursy_dwa or {}).get(int(t["mecz_id"])) or {})
                     .get(int(t["podmiot_id"])) or {}).get(t["rynek_kod"]) or {}
        except (KeyError, TypeError, ValueError):
            continue
        para = next((linie[k] for k in (str(t.get("linia")), str(_f(t.get("linia"))))
                     if k in linie), None)
        if not para or len(para) < 2 or (len(para) > 2 and para[2] == 1):
            continue
        sb, bc = _f(para[0]), _f(para[1])
        if not sb or not bc or sb <= 1.0 or bc <= 1.0:
            continue
        t["kursy_bukmacherow"] = {"Superbet": round(sb, 2), "Betclic": round(bc, 2)}
        n += 1
    return n


def stempluj_ceny_drabinek(wpisy: list[dict], kursy_dwa: dict) -> int:
    """Kartom drabinek `linie_betclic = {linia: kurs}` przy każdym rynku – cena
    TEJ SAMEJ linii u Betclica (właściciel 11.10: „w każdej drabince kursy na
    obu bukmacherach, a jak nie ma jednego – po prostu nie pisać”).

    Te same zasady co `stempluj_ceny_bukmacherow`: siatka strony meczu, tylko
    linie, które karta pokazuje (`linie_pelne`), bez linii „Betclic liczy
    inaczej” (trzeci element pary) i bez pustych cen. Zwraca liczbę szczebli
    z drugą ceną. Stempel liczony od nowa w każdym cyklu (cena na teraz)."""
    n = 0
    for w in wpisy or []:
        try:
            gracz = ((kursy_dwa or {}).get(int(w["mecz_id"])) or {}).get(int(w["podmiot_id"])) or {}
        except (KeyError, TypeError, ValueError):
            gracz = {}
        for r in w.get("rynki") or []:
            r.pop("linie_betclic", None)
            linie = gracz.get(r.get("rynek_kod")) or {}
            if not linie:
                continue
            out = {}
            for l in (r.get("linie_pelne") or {}):
                para = linie.get(str(l)) or linie.get(str(_f(l)))
                if not para or len(para) < 2 or (len(para) > 2 and para[2] == 1):
                    continue
                bc = _f(para[1])
                if bc and bc > 1.0:
                    out[str(l)] = round(bc, 2)
            if out:
                r["linie_betclic"] = out
                n += len(out)
    return n


def klucze_kursow_meczow(kursy_dwa: dict) -> dict:
    """`kursy_m00`..`kursy_m31` – mecz w koszyku `id % 32`. Wszystkie koszyki
    zawsze (także puste), żeby po meczu nie zostawała stara oferta."""
    koszyki: list[dict] = [{} for _ in range(KOSZYKI_KURSOW)]
    for mid, gracze in (kursy_dwa or {}).items():
        koszyki[int(mid) % KOSZYKI_KURSOW][str(mid)] = gracze
    return {f"kursy_m{i:02d}": k for i, k in enumerate(koszyki)}


def _forma_okna(forma: dict) -> dict:
    """Forma rynku przycięta do okna 10 WYSTĘPÓW (patrz `dlugosc_okna_wystepow`)."""
    out = {}
    for mk, f in (forma or {}).items():
        f = f or {}
        n = dlugosc_okna_wystepow(f.get("minuty") or [90] * len(f.get("ostatnie") or []))
        out[mk] = {k: (v[:n] if isinstance(v, list) else v)
                   for k, v in f.items()}
    return out


def klucze_zawodnikow(players: list, kursy_dwa: dict, value_bets: list,
                      mecze: list) -> dict:
    """`zaw_k00`..`zaw_k63` (zawodnik w koszyku `id % 64`) i `zaw_indeks`.

    Tylko zawodnicy, którzy mają kurs albo typ – reszta i tak nie ma strony.
    Najbliższy mecz zawodnika: ten z kursem/typem, który zaczyna się
    najwcześniej.
    """
    # z pliku JSON klucze są tekstem – w pamięci cyklu liczbami
    kursy_dwa = {int(m): {int(p): r for p, r in (g or {}).items()}
                 for m, g in (kursy_dwa or {}).items()}
    start = {int(m["id"]): int(m.get("kickoff_ts") or 0)
             for m in mecze or [] if m.get("id") is not None}
    mecz_zaw: dict[int, int] = {}

    def _dopisz(pid, mid):
        if pid is None or mid is None:
            return
        pid, mid = int(pid), int(mid)
        stary = mecz_zaw.get(pid)
        if stary is None or start.get(mid, 1 << 62) < start.get(stary, 1 << 62):
            mecz_zaw[pid] = mid

    for mid, gracze in (kursy_dwa or {}).items():
        for pid in gracze or {}:
            _dopisz(pid, mid)
    for b in value_bets or []:
        if (b.get("podmiot_typ") or "zawodnik") == "zawodnik" and not b.get("sugestia"):
            _dopisz(b.get("podmiot_id"), b.get("mecz_id"))

    koszyki: list[list] = [[] for _ in range(KOSZYKI_ZAWODNIKOW)]
    indeks = []
    for z in players or []:
        pid = z.get("id")
        if pid is None or int(pid) not in mecz_zaw:
            continue
        pid = int(pid)
        mid = mecz_zaw[pid]
        rec = {
            "id": pid, "nazwa": z.get("nazwa"), "pozycja": z.get("pozycja"),
            "druzyna": z.get("druzyna"), "xi": bool(z.get("xi")),
            "minuty_lacznie": z.get("minuty_lacznie"), "mecz_id": mid,
            "forma": _forma_okna(z.get("forma")),
            "kursy": ((kursy_dwa or {}).get(mid) or {}).get(pid) or {},
        }
        koszyki[pid % KOSZYKI_ZAWODNIKOW].append(rec)
        indeks.append({"id": pid, "n": z.get("nazwa"), "d": z.get("druzyna"),
                       "m": mid})
    out = {f"zaw_k{i:02d}": k for i, k in enumerate(koszyki)}
    out["zaw_indeks"] = indeks
    return out


# ⚑ LINIE DNIA (15.10) – zakładka Mecze › „Najlepsze linie”: linie ze
# WSZYSTKICH meczów naraz, z pokryciem i najlepszą ceną (właściciel: „żeby dało
# się znaleźć jak najszybciej najlepsze kursy z najlepszymi pokryciami”).
# Strona nie może liczyć tego sama – kursy + forma wszystkich meczów to ~29 MB
# w 96 koszykach. Tu zostaje tylko to, co da się pokazać: cena ≥ 1,30 (niżej
# nie ma czego szukać – właściciel: „bez sensu, żebyśmy 1,05 mieli”) i
# pokrycie od progu w oknie 10 albo 5 meczów.
#
# 05.11 (właściciel: „w przypadku 10 meczów nawet może być 50%”): próg 50%
# (5/10; w oknie 5 najniższy możliwy to 3/5). Pomiar 05.11: 1150 linii / 172 KB
# przy 70% → 3996 linii / 526 KB przy 50%, z rywalami do dymka kratek ~850 KB.
# Strona czyta klucz z Data Cache Next, który NIE zapisuje wpisu > 2 MB po
# base64 (×4/3) – przy granicy wpis wisi godzinami (01.11, kursy sprzed 4 h).
# Dlatego bezpiecznik: za duży klucz → wyższy próg (60%, potem 70%); próg,
# przy którym klucz powstał, idzie w polu `prog` i strona nie proponuje niższego.
PROG_KURSU_LINII = 1.30
PROGI_POKRYCIA_LINII = (0.5, 0.6, 0.7)
# ⚑ 08.11: BEZPIECZNIK WAGI STRONY, NIE DATA CACHE. Do 08.11 było tu 1,3 MB
# (limit Data Cache 2 MB po base64), więc w piątek i sobotę (1,66 MB przy
# 50%) próg rósł do 60–70% i na stronie znikały progi 5/10 i 6/10. Od 08.11
# klucz tnie się na części od 0,8 MB (`supa.PROG_SZARDU_KLUCZY`), każda
# w Data Cache osobno. Zostaje waga strony Mecze – przeglądarka dostaje cały
# klucz. Zmierzone 08.11 (build lokalny): 1,0 MB → HTML 1,8 MB (333 KB gzip),
# 1,73 MB → 2,7 MB (508 KB), 2,54 MB → 3,6 MB (704 KB). 2,2 MB ≈ 3,3 MB HTML.
MAX_BAJTOW_LINII = 2_200_000
# okno 10: co najmniej 7 rozegranych; okno 5: co najmniej 4 – inaczej
# „5/5 przy pięciu meczach bez gry” udaje pewniaka (właściciel 15.10 przyjął
# 80% / od 1,40 / min. 7: pomiar 10–58 linii na dzień przy 13–54 meczach)
MIN_ZAGRANYCH = {10: 7, 5: 4}
# wersja kształtu klucza – strona po niej poznaje listę meczów przy zawodniku
WERSJA_LINII = 2


def _pokrycie(ostatnie: list, minuty: list, linia: float, okno: int) -> float:
    # okno WYSTĘPÓW (05.11) – jak strona (`liniePomiar.oknoWystepow`)
    n = dlugosc_okna_wystepow(minuty, okno)
    zagrane = [v for v, m in zip(ostatnie[:n], minuty[:n]) if (m or 0) > 0]
    if len(zagrane) < MIN_ZAGRANYCH[okno]:
        return 0.0
    return sum(1 for v in zagrane if (_f(v) or 0) > linia) / len(zagrane)


def _linie_przy_progu(gracze: dict, kursy_dwa: dict, przyszle: set,
                      prog: float) -> tuple[dict, dict, list]:
    zaw: dict = {}
    forma: dict = {}
    linie: list = []
    for mid, g in (kursy_dwa or {}).items():
        if int(mid) not in przyszle:
            continue
        for pid, rynki in (g or {}).items():
            z = gracze.get(int(pid))
            if not z:
                continue
            for mk, ceny in (rynki or {}).items():
                f = (z.get("forma") or {}).get(mk) or {}
                ost = list(f.get("ostatnie") or [])
                mins = list(f.get("minuty") or [90] * len(ost))
                _n_okna = dlugosc_okna_wystepow(mins)
                ost, mins = ost[:_n_okna], mins[:_n_okna]
                if not ost:
                    continue
                for l, para in (ceny or {}).items():
                    linia = _f(l)
                    if linia is None or not para:
                        continue
                    sb = _f(para[0])
                    bc = _f(para[1]) if len(para) > 1 else None
                    # 1 = Betclic liczy inaczej (cena ukryta), 2 = ceny mocno
                    # się różnią, ta sama statystyka (cena prawdziwa, 05.11)
                    flaga = para[2] if len(para) > 2 else None
                    inaczej = flaga == 1
                    najlepszy = max([c for c in (sb, None if inaczej else bc) if c] or [0])
                    if najlepszy < PROG_KURSU_LINII:
                        continue
                    # 1e-9: 3/5 = 0,6 liczone na liczbach zmiennoprzecinkowych
                    if max(_pokrycie(ost, mins, linia, 10),
                           _pokrycie(ost, mins, linia, 5)) < prog - 1e-9:
                        continue
                    wpis = [int(mid), int(pid), mk, linia, sb, None if inaczej else bc]
                    if inaczej:
                        wpis.append(1)
                    elif flaga == 2 and bc:
                        wpis.append(2)
                    linie.append(wpis)
                    zaw[str(pid)] = [z.get("nazwa"), z.get("pozycja"),
                                     z.get("druzyna"), bool(z.get("xi"))]
                    forma[f"{pid}|{mk}"] = [ost, mins]
    return zaw, forma, linie


def _rywale_linii(gracze: dict, zaw: dict, forma: dict) -> list:
    """Dymek kratki (05.11, właściciel: „żeby było pokazane, na kogo grali”).

    Każdy zawodnik dostaje piąte pole: swoje mecze `[dzień UTC, numer rywala]`
    od najnowszego (rywale w jednej liście `druzyny` – nazwy nie powtarzają się
    tysiące razy). Rynek, którego mecze nie są początkiem tej listy (np. kartki
    mają inną historię), trzecim polem w `forma` wskazuje swoje pozycje; `None`
    = długości się nie zgadzają, kratki bez dymka – nic nie zgadujemy.
    Minuty zostają przy rynku: w 20% wpisów różnią się między rynkami
    (pomiar 05.11), więc wspólnej listy minut nie ma."""
    druzyny: list = []
    nr_druzyny: dict = {}
    rynki_zaw: dict = {}
    for k in forma:
        pid, mk = k.split("|", 1)
        rynki_zaw.setdefault(pid, []).append(mk)
    for pid, mks in rynki_zaw.items():
        fz = (gracze.get(int(pid)) or {}).get("forma") or {}
        rywal_ts: dict = {}
        for mk in mks:
            f = fz.get(mk) or {}
            ryw = list(f.get("rywale") or [])
            _n = len((forma.get(f"{pid}|{mk}") or [[]])[0])
            for i, t in enumerate(list(f.get("ts") or [])[:_n]):
                if t is None:
                    continue
                r = str(ryw[i] or "") if i < len(ryw) else ""
                if r or int(t) not in rywal_ts:
                    rywal_ts[int(t)] = r
        kolejne = sorted(rywal_ts, reverse=True)
        poz = {t: i for i, t in enumerate(kolejne)}
        mecze = []
        for t in kolejne:
            r = rywal_ts[t]
            if r not in nr_druzyny:
                nr_druzyny[r] = len(druzyny)
                druzyny.append(r)
            mecze.append([t // 86400, nr_druzyny[r]])
        zaw[pid] = zaw[pid][:4] + [mecze]
        for mk in mks:
            wpis = forma[f"{pid}|{mk}"]
            ts = list((fz.get(mk) or {}).get("ts") or [])[:len(wpis[0])]
            if len(ts) != len(wpis[0]) or any(t is None for t in ts):
                wpis.append(None)
                continue
            idx = [poz[int(t)] for t in ts]
            if idx != list(range(len(idx))):
                wpis.append(idx)
    return druzyny


def klucz_linii_dnia(players: list, kursy_dwa: dict, mecze: list,
                     teraz: float) -> dict:
    """`linie_dnia` = {"w": 2, "prog": 0.5,
    "zaw": {id: [nazwa, pozycja, drużyna, xi, mecze]},
    "forma": {"id|rynek": [ostatnie10, minuty10(, pozycje meczów)]},
    "druzyny": [rywale],
    "linie": [[mecz, zawodnik, rynek, linia, superbet, betclic(, 1)]]};
    `mecze` zawodnika – patrz `_rywale_linii`.

    Tylko mecze, które się jeszcze nie zaczęły. Trzeci element pary
    `kursy_dwa` (Betclic liczy statystykę inaczej) przechodzi jako siódmy
    element linii, a cena Betclica nie bierze udziału w progu – ta sama
    zasada co na stronie meczu. Kolejność, progi okna i wybór jednej linii na
    zawodnika robi strona (filtry gracza)."""
    import json

    przyszle = {int(m["id"]) for m in mecze or []
                if m.get("id") is not None and (m.get("kickoff_ts") or 0) > teraz}
    gracze = {int(z["id"]): z for z in players or [] if z.get("id") is not None}
    out: dict = {}
    for prog in PROGI_POKRYCIA_LINII:
        zaw, forma, linie = _linie_przy_progu(gracze, kursy_dwa, przyszle, prog)
        druzyny = _rywale_linii(gracze, zaw, forma)
        out = {"w": WERSJA_LINII, "prog": prog, "zaw": zaw, "forma": forma,
               "druzyny": druzyny, "linie": linie}
        bajty = len(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
        if bajty <= MAX_BAJTOW_LINII:
            break
        print(f"Linie dnia: {bajty} B przy pokryciu od {prog:.0%} – ponad "
              f"{MAX_BAJTOW_LINII} B (waga strony Mecze), biorę wyższy próg",
              flush=True)
    print(f"Linie dnia: {len(out.get('linie') or [])} linii, {bajty} B, pokrycie "
          f"od {out.get('prog', 0):.0%}", flush=True)
    return out
