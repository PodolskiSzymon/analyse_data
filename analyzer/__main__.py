"""CLI analizatora: python -m analyzer <polecenie>  (z katalogu głównego repozytorium).

  probe  --catalog 3580 [--item ID ...]   etap 0: odpowiedzi Vinted do sprawdzenia założeń -> data/probe/
  crawl  --catalog 3580                   pełne przejście kategorii -> data/analyzer.db (wznawia przerwane)
  probe-show [folder]                     wyciąg z plików probe do wklejenia (bez sieci)
  watch  [--catalog 3580]                 bez końca: crawl + resolve, między przejściami details (5-7 h)
  details [--limit N]                     szczegóły ofert (opis, atrybuty, „Dodane”) raz na ofertę
  resolve [--limit N]                     zniknięte z katalogu -> sold / deleted / unlisted (1 zapytanie/ofertę)
  classify-report / reclassify            klasyfikacja ofert z kategorii mieszanych (bez sieci)
  classify-ai [--limit N]                 RAM + inna kategoria w tytule -> AI ocenia zdjęcie główne (bez proxy)
  recheck [--states deleted] [--limit N]  naprawa: 'deleted' od nowa przez /services + sidebar (sold/deleted/active)
  html-details [--states sold] [--limit N] opisy sprzedanych ze strony HTML (gdy API ich już nie poda)
  extract [--again] / extract-report      parametry ofert regułami + pokrycie i konfiguracje z cenami (bez sieci)
  ntfy-test                               testowe powiadomienie na telefon (ntfy)
  api-test [--kategoria 3661] [--bez-ntfy] test API Vinted na żywo (~10 zapytań): zmiany katalogu / szczegółów /
                                          zdjęć -> <folder bazy>/api_test/<czas>/; watch sprawdza to sam co cykl
  check <link|ID> [...]                   czy oferta jest sprzedana (/services + sidebar przez proxy) + co wie baza
  resolve-report                          dlaczego 0 sprzedanych: zapisane odpowiedzi resolvera + próbka do wysłania
  suspicious-report [--photo-flag]        flagi podejrzanych ofert (oszustwa, kontakt poza Vinted) -> analysis.db
  suspicious-diag                         rozkład photo.is_suspicious (i innych pól logicznych) wg stanu
  relist-report                           ponowne wystawienia (usunięta + wystawiona od nowa) -> analysis.db
  report [--age-days 14] [--photo-flag]   raport rynku: flagi + relisty + statystyki -> reports/<data>/summary.md,
                                          configs.csv, report.html (bez sieci, baza tylko do odczytu)
  export-analysis [--with-descriptions] [--split]
                                          eksport do analizy w czacie (csv.gz, sprzedawca jako hash) -> export/<data>/;
                                          --split = osobny folder na kategorię
  ai-condition [--scope flagged] [--photos 3] [--limit N] [--estimate] [--yes]
                                          stan techniczny przez AI (opis + zdjęcia) -> analysis.db; najpierw koszt
  sniper-guide [--promo 26] [--ship 20]   wytyczne dla Snipera z danych (ceny, max zakup wg reguły zysku) -> guides/
  szukaj <kategoria> [słowa...] [--max N]  najtańsze aktywne oferty z bazy, np. „szukaj ram ddr4 dimm 16 --max 200”
  auto [--force]                          automat (AI stanu nowych ofert, raport, wytyczne Snipera) - jak w watch
  photos [--limit N]                      archiwum zdjęć ofert (bez proxy) - jak w watch
  photos-clean [--stan deleted] [--starsze-niz 14] [--tak]   usuwa zdjęcia usuniętych ofert (pyta o potwierdzenie)
  remote                                  pilot z telefonu (ntfy): start/stop watch i Snipera, status, logi (PILOT.md)
  vision-sample --szukaj a17 [--kategoria phone] / vision-test --plik P [--model qwen2.5vl:3b]
                                          test modelu wizyjnego (pudełko, napisy, 5G, pamięć ze zdjęć; Ollama na PC)
  sample [--per-category N]               próbka ofert z opisami (bez danych sprzedawcy) -> data/sample_*.jsonl
  diag                                    zmiany cen i braki pokrycia w ostatnim przejściu (bez sieci)
  sold-report [--od ISO]                  F0: ciągłość watch, zwłoka resolvera, sold vs deleted wg zwłoki, tempo
  flips [--szablon] [--plik P]            rejestr flipów (flips.csv obok bazy): realny zysk, marża, dni, rabat δ
  slim-db                                 lekka kopia bazy dla Claude (bez raw) -> export/<data>/analyzer_slim.zip
  status                                  podsumowanie bazy (oferty, stany, partycje, przejścia, transfer)
"""
import argparse
import asyncio
import json
import re
import time
import logging
import sqlite3
from pathlib import Path

from . import db
from .config import AnalyzerConfig, build_session, catalog_label

log = logging.getLogger("analyzer")


def _quiet_connection_resets(loop, context):
    """Zerwane połączenie od proxy (WinError 10054 na Windowsie) to nie błąd programu - pętla Proactor loguje je jako
    ERROR z tracebackiem przy zamykaniu gniazda (31.10), choć zapytanie i tak jest ponawiane. Jak w Sniperze:
    tylko DEBUG."""
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        logging.getLogger("analyzer.net").debug("[NET] Zdalna strona zerwała połączenie: %r", exc)
        return
    loop.default_exception_handler(context)


def run_async(coro):
    """asyncio.run z wyciszonymi zerwanymi połączeniami (_quiet_connection_resets)."""
    async def main():
        asyncio.get_running_loop().set_exception_handler(_quiet_connection_resets)
        return await coro
    return asyncio.run(main())


def setup_logging(db_path):
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    handlers = [console]
    if str(db_path) != ":memory:":
        path = Path(db_path).parent / "analyzer.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            to_file = logging.FileHandler(path, encoding="utf-8")
            to_file.setFormatter(fmt)
            handlers.append(to_file)
        except OSError as exc:
            # 2026-11-19: PC bez ANALYZER_DB → domyślna ścieżka serwera (C:\Users\szymo\...) - brak dostępu; polecenia
            # bez bazy (vision-test / vision-porownaj) mają działać dalej, log tylko w konsoli.
            print(f"(log tylko w konsoli - nie da się pisać do {path}: {exc.strerror})", flush=True)
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    for noisy in ("httpx", "httpcore", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def cmd_crawl(cfg, catalogs):
    from .crawler import Crawler

    conn = db.connect(cfg.db_path)
    session = build_session()
    try:
        crawler = Crawler(cfg, session, conn)
        for catalog_id in catalogs:
            await crawler.run(catalog_id)
        log.info("[TRANSFER] %s", session.traffic.window_report()[0])
    finally:
        await session.close()
        conn.close()


async def cmd_watch(cfg, catalogs, resolve_limit, with_details=True):
    """Bez końca: pełne przejście każdej kategorii + resolve, potem do następnego przejścia (ANALYZER_WATCH_HOURS,
    losowo) spokojne pobieranie szczegółów ofert, które ich jeszcze nie mają."""
    import random
    from datetime import datetime, timedelta, timezone

    from .crawler import Crawler
    from .details import fetch_details
    from .resolver import resolve

    from .sold_report import cycle_line

    while True:
        # Zaległy automat (mediany / wytyczne Snipera) od razu - restart albo przerwane przejście nie mogą odsuwać go
        # o kolejne ~3 h przejścia (prośba użytkownika 2026-10-30: mediany co 2 dni niezależnie od przerw).
        await auto_if_due(cfg)
        started = datetime.now(timezone.utc)
        next_start = started + timedelta(hours=random.uniform(*cfg.watch_hours))
        conn = db.connect(cfg.db_path)
        session = build_session()
        from .health import Health
        health = Health()               # kontrola zmian API Vinted w tym cyklu (ntfy przy odchyleniu)
        try:
            crawler = Crawler(cfg, session, conn, health=health)
            for catalog_id in catalogs:
                await crawler.run(catalog_id)
            await health_report(cfg, health.evaluate_catalog(conn))
            await run_ai_classify(cfg, conn)
            # Świeże zniknięcia od razu (sprzedane strony znikają z Vinted po kilku dniach), ponowne sprawdzenia
            # niewidocznych / ukrytych w tle do następnego przejścia - nie blokują już cyklu (27.10).
            await resolve(cfg, session, conn, resolve_limit, only="fresh")
            log.info("[WATCH] %s", cycle_line(conn, started.isoformat(timespec="milliseconds")))
            await watch_extras(cfg, conn)
            for line in status_lines(conn):
                log.info("[STATUS] %s", line)
            log.info("[WATCH] Do następnego przejścia (%s UTC): %s.", next_start.strftime("%H:%M"),
                     " + ".join(x for x in ("ponowne sprawdzenia niewidocznych (proxy)",
                                            "szczegóły ofert (proxy)" if with_details else "",
                                            "archiwum zdjęć (bez proxy)" if cfg.photos else "") if x))
            jobs = [resolve(cfg, session, conn, resolve_limit, only="due", deadline=next_start)]
            if with_details:
                jobs.append(fetch_details(cfg, session, conn, deadline=next_start, health=health))
            if cfg.photos:
                from .photos import archive
                jobs.append(archive(cfg, conn, deadline=next_start))
            for result in await asyncio.gather(*jobs, return_exceptions=True):
                if isinstance(result, Exception):
                    log.error("[WATCH] Sprawdzenia / szczegóły / zdjęcia przerwane błędem: %r", result)
                elif isinstance(result, dict) and "photos" in result:
                    health.photos(result)
            await health_report(cfg, health.evaluate_background())
            log.info("[TRANSFER] %s", session.traffic.window_report()[0])
        except Exception:
            log.exception("[WATCH] Cykl przerwany błędem - spróbuję przy następnym.")
        finally:
            await session.close()
            conn.close()
        wait = (next_start - datetime.now(timezone.utc)).total_seconds()
        log.info("[WATCH] Następne przejście za %.1f h (Ctrl+C = koniec; przerwane przejście zostanie wznowione).",
                 max(wait, 0) / 3600)
        if wait > 0:
            await asyncio.sleep(wait)


async def health_report(cfg, problems):
    """Problemy z API Vinted → log + ntfy (health.py). Błąd nigdy nie przerywa watch."""
    if not problems:
        log.info("[HEALTH] API Vinted bez zmian w tym etapie cyklu.")
        return
    from . import analysis, health

    try:
        aconn = analysis.open_analysis(cfg.db_path)
        try:
            await health.report(cfg, problems, aconn)
        finally:
            aconn.close()
    except Exception:
        log.exception("[HEALTH] Błąd wysyłania raportu.")


async def auto_if_due(cfg):
    """Automat (AI stanu nowych ofert, raport, wytyczne i mediany Snipera), gdy minęło ANALYZER_AUTO_DAYS od ostatniego
    udanego (termin w analysis.db - przeżywa restart). Błąd nie przerywa watch - ponowna próba w następnym cyklu."""
    from . import auto

    try:
        await auto.run(cfg)
    except Exception:
        log.exception("[AUTO] Automat przerwany błędem - spróbuję w następnym cyklu.")


async def watch_extras(cfg, conn):
    """Po resolve w każdym cyklu watch: ekstrakcja, alarm „brak sprzedaży”, automat (co ANALYZER_AUTO_DAYS: AI stanu
    nowych ofert, raport, wytyczne Snipera). Błąd żadnego z nich nie przerywa watch."""
    from . import analysis, auto

    try:
        from . import extract
        log.info("[EXTRACT] Nowe / zmienione oferty: %d.", extract.run(conn))
    except Exception:
        log.exception("[EXTRACT] Błąd ekstrakcji - spróbuję w następnym cyklu.")
    try:
        aconn = analysis.open_analysis(cfg.db_path)
        try:
            await auto.sold_alarm(cfg, conn, aconn)
        finally:
            aconn.close()
    except Exception:
        log.exception("[ALARM] Błąd sprawdzania sprzedaży.")
    await auto_if_due(cfg)


async def run_ai_classify(cfg, conn, limit=None, retry_failed=False):
    """Kategoria ze zdjęcia (AI) dla ofert „RAM + inna kategoria w tytule”. Błąd AI nie przerywa cyklu watch."""
    if not cfg.ai_classify:
        return None
    from .ai_classify import classify_photos
    try:
        return await classify_photos(cfg, conn, limit=limit, retry_failed=retry_failed)
    except Exception:
        log.exception("[AI] Sprawdzanie zdjęć przerwane błędem - kategorie z reguł zostają, ponowię w kolejnym cyklu.")
        return None


async def cmd_classify_ai(cfg, limit, retry_failed):
    conn = db.connect(cfg.db_path)
    try:
        stats = await run_ai_classify(cfg, conn, limit, retry_failed)
        if stats is None:
            print("Wyłączone (ANALYZER_AI_CLASSIFY=false) albo błąd - patrz log.")
        left = conn.execute("SELECT category_check, COUNT(*) FROM listings WHERE category_check IS NOT NULL "
                            "GROUP BY category_check").fetchall()
        print("Stan sprawdzania zdjęć: " + (", ".join(f"{r[0]} {r[1]}" for r in left) or "nic do sprawdzenia"))
    finally:
        conn.close()


def recheck_links(conn, since, show=("sold", "hidden"), per_state=50):
    """Linki do ofert, którym recheck (od `since`) ustawił jeden ze stanów `show` - do sprawdzenia w przeglądarce."""
    lines = []
    for state in show:
        rows = conn.execute("SELECT id, category, price_now, sold_price, seller_price, seller_currency, title "
                            "FROM listings WHERE services_at >= ? AND state = ? ORDER BY id DESC LIMIT ?",
                            (since, state, per_state)).fetchall()
        if not rows:
            continue
        lines.append(f"{state} ({len(rows)}{'+' if len(rows) == per_state else ''}):")
        for r in rows:
            price = r["sold_price"] if state == "sold" and r["sold_price"] is not None else r["price_now"]
            seller = f" ({r['seller_price']:g} {r['seller_currency']})" if r["seller_price"] else ""
            lines.append(f"  https://www.vinted.pl/items/{r['id']}  {r['category']:<8} {price or 0:>9.2f} zł{seller}  "
                         f"{(r['title'] or '')[:50]}")
    return lines


async def cmd_recheck(cfg, states, limit, again, human=False, delay=(0.6, 1.5), show=("sold", "hidden")):
    import time

    from . import notify
    from .pacing import HumanPacer
    from .progress import ConsoleBar
    from .resolver import recheck, recheck_candidates

    bar = ConsoleBar()
    console = [h for h in logging.getLogger().handlers if type(h) is logging.StreamHandler]
    for handler in console:
        handler.addFilter(bar)          # wpisy logu nie rozjeżdżają paska
    pacer = HumanPacer(base=delay) if human else None
    log.info("[RECHECK] Tempo: odstęp losowo %g-%g s%s. Cały ruch do Vinted przez proxy (SNIPER_PROXY_*).", *delay,
             ", mniej więcej co pół godziny przerwa 10-120 s, po 12 h pracy odpoczynek 8 h" if human
             else " bez przerw (--pauses: przerwy co ~pół godziny i 8 h po 12 h); przy 429 czekam 5/15/30/60 min")
    cfg.page_delay = delay
    conn = db.connect(cfg.db_path)
    session = build_session()
    since = db.utcnow()
    started = time.monotonic()
    try:
        try:
            counts = await recheck(cfg, session, conn, states, limit, again, pacer=pacer, progress=bar)
        except Exception as exc:
            bar.finish()
            await notify.send("Analyzer: recheck przerwany błędem", [repr(exc)[:300]], priority=4, tags=("warning",))
            raise
        bar.finish()
        links = recheck_links(conn, since, show)
        if links:
            print("\nDo sprawdzenia w przeglądarce (wyniki tego uruchomienia):\n" + "\n".join(links) + "\n", flush=True)
        transfer = session.traffic.window_report()[0]
        log.info("[TRANSFER] %s", transfer)
        left = len(recheck_candidates(conn, states))
        hours = (time.monotonic() - started) / 3600
        await notify.send(
            f"Analyzer: recheck {'skończony' if not left else 'zatrzymany'} ({sum(counts.values())} ofert, "
            f"{hours:.1f} h)",
            [", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nic do zrobienia",
             f"zostało do sprawdzenia: {left}", transfer.split("|")[0].strip()])
        for row in conn.execute("SELECT category, state, COUNT(*) AS n FROM listings WHERE services_at IS NOT NULL "
                                "GROUP BY category, state ORDER BY category, n DESC"):
            log.info("[RECHECK] sprawdzone przez /services: %-8s %-10s %d", row["category"], row["state"], row["n"])
    finally:
        bar.finish()
        for handler in console:
            handler.removeFilter(bar)
        await session.close()
        conn.close()


async def cmd_check(cfg, items):
    from .check import check

    conn = db.connect(cfg.db_path) if Path(cfg.db_path).exists() else None
    session = build_session()
    try:
        print("\n".join(await check(session, conn, items)))
    finally:
        await session.close()
        if conn is not None:
            conn.close()


async def cmd_html_dump(cfg, items):
    """Zapisuje fragment strony, który program pobiera (do baneru wysyłki - bez nazwy sprzedawcy) do pliku + wynik
    parsera - do sprawdzenia, czemu parser czegoś nie znalazł."""
    import json as _json

    from .check import parse_id
    from .html_details import fetch_sidebar_html, parse_page

    session = build_session()
    try:
        for text in items:
            item_id = parse_id(text)
            status, html = await fetch_sidebar_html(session, item_id)
            path = Path(cfg.db_path).parent / f"html_dump_{item_id}.html"
            path.write_text(html, encoding="utf-8")
            parsed = parse_page(html) if html else None
            print(f"{item_id}: HTTP {status}, pobrano {len(html.encode()) / 1000:.0f} KB (po rozpakowaniu), "
                  f"panel boczny: {'jest' if '<aside id="sidebar"' in html else 'BRAK'} -> {path}")
            print("  parser: " + _json.dumps(parsed, ensure_ascii=False)[:600])
        log.info("[TRANSFER] %s", session.traffic.window_report()[0])
    finally:
        await session.close()


async def cmd_html_details(cfg, states, limit, delay, random_order=False):
    from . import notify
    from .html_details import fetch_html_details
    from .progress import ConsoleBar

    cfg.page_delay = delay
    bar = ConsoleBar()
    console = [h for h in logging.getLogger().handlers if type(h) is logging.StreamHandler]
    for handler in console:
        handler.addFilter(bar)
    conn = db.connect(cfg.db_path)
    session = build_session()
    try:
        counts = await fetch_html_details(cfg, session, conn, states, limit, progress=bar, random_order=random_order)
        bar.finish()
        transfer = session.traffic.window_report()[0]
        log.info("[TRANSFER] %s", transfer)
        await notify.send(f"Analyzer: html-details skończony ({sum(counts.values())} ofert)",
                          [", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nic do zrobienia",
                           transfer.split("|")[0].strip()])
    finally:
        bar.finish()
        for handler in console:
            handler.removeFilter(bar)
        await session.close()
        conn.close()


async def cmd_details(cfg, limit):
    from .details import fetch_details

    conn = db.connect(cfg.db_path)
    session = build_session()
    try:
        await fetch_details(cfg, session, conn, limit)
        log.info("[TRANSFER] %s", session.traffic.window_report()[0])
    finally:
        await session.close()
        conn.close()


async def cmd_resolve(cfg, limit):
    from .resolver import resolve

    conn = db.connect(cfg.db_path)
    session = build_session()
    try:
        await resolve(cfg, session, conn, limit)
        log.info("[TRANSFER] %s", session.traffic.window_report()[0])
    finally:
        await session.close()
        conn.close()


async def cmd_api_test(cfg, catalog_id, pages, notify_problems):
    from . import apitest

    conn = db.connect(cfg.db_path)
    session = build_session()
    try:
        await apitest.run(cfg, session, conn, catalog_id, pages, notify_problems=notify_problems)
    finally:
        await session.close()
        conn.close()


async def cmd_probe(cfg, catalog_id, items):
    from .probe import Probe

    session = build_session()
    try:
        await Probe(session, catalog_id).run(items)
    finally:
        await session.close()


def coverage_lines(conn, tolerance=1.0, tolerance_pct=1.5, progress=None):
    """Kontrola kompletności: dla każdej partycji ile ofert z bazy (bieżąca cena ± max(tolerance zł, tolerance_pct %))
    vs total_entries z Vinted. Tolerancja procentowa - filtr Vinted liczy oferty zagraniczne po swoim kursie
    (diag 2026-10-12), więc ich cena w zł bywa poza przedziałem o ułamek procenta.
    Ceny jednej kategorii wczytywane raz i liczone bisekcją (wcześniej jedno zapytanie na partycję - minuty na
    słabym komputerze przy tysiącu partycji)."""
    from bisect import bisect_left, bisect_right

    say = progress or (lambda _text: None)
    lines = []
    rows = conn.execute("SELECT * FROM partitions WHERE active=1 AND last_total IS NOT NULL ORDER BY catalog_id, "
                        "price_from").fetchall()
    by_catalog, prices = {}, {}
    for row in rows:
        key = (row["catalog_id"], row["done_run_id"])
        if key not in prices:
            say(f"  kontrola pokrycia: {catalog_label(row['catalog_id'])}...")
            prices[key] = sorted(r[0] for r in conn.execute(
                "SELECT price_now FROM listings WHERE catalog_id=? AND last_run_id=? AND price_now IS NOT NULL", key))
        lo = row["price_from"] - max(tolerance, row["price_from"] * tolerance_pct / 100)
        hi = (row["price_to"] + max(tolerance, row["price_to"] * tolerance_pct / 100)
              if row["price_to"] is not None else 1e12)
        have = bisect_right(prices[key], hi) - bisect_left(prices[key], lo)
        stats = by_catalog.setdefault(row["catalog_id"], {"parts": 0, "short": 0, "missing": 0, "worst": []})
        stats["parts"] += 1
        if have < row["last_total"]:
            stats["short"] += 1
            stats["missing"] += row["last_total"] - have
            stats["worst"].append((row["last_total"] - have, row["price_from"], row["price_to"], row["last_total"], have))
    for catalog_id, st in by_catalog.items():
        tol = f"±max({tolerance:g} zł, {tolerance_pct:g}%)" if tolerance_pct else f"±{tolerance:g} zł"
        lines.append(f"kategoria {catalog_label(catalog_id)}: kontrola pokrycia - partycji z brakami {st['short']}/{st['parts']}, "
                     f"brakuje łącznie ~{st['missing']} ofert (tolerancja ceny {tol})")
        for miss, lo, hi, total, have in sorted(st["worst"], reverse=True)[:5]:
            lines.append(f"    {lo:g}-{'∞' if hi is None else format(hi, 'g')} zł: Vinted {total}, w bazie {have} "
                         f"(brak {miss})")
    return lines


def status_lines(conn, progress=None):
    say = progress or (lambda _text: None)
    lines = []
    say("  liczę oferty według kategorii i stanu...")
    for row in conn.execute("SELECT COALESCE(category, '?') AS category, state, COUNT(*) AS n FROM listings "
                            "GROUP BY category, state ORDER BY category, n DESC"):
        lines.append(f"przedmiot {row['category']:<8}: {row['state']:<13} {row['n']}")
    say("  liczę pobrane szczegóły...")
    for row in conn.execute("SELECT COALESCE(category, '?') AS category, COUNT(*) AS n, SUM(details_at IS NOT NULL) AS d "
                            "FROM listings WHERE state IN ('active', 'reserved', 'unlisted') GROUP BY category"):
        lines.append(f"przedmiot {row['category']:<8}: szczegóły pobrane dla {row['d']}/{row['n']} śledzonych ofert")
    for row in conn.execute(
            "SELECT catalog_id, COUNT(*) AS n, SUM(last_total) AS total, SUM(last_items) AS items, "
            "SUM(oversize) AS oversize FROM partitions WHERE active=1 GROUP BY catalog_id"):
        lines.append(f"kategoria {catalog_label(row['catalog_id'])}: partycji {row['n']}, suma total_entries "
                     f"{row['total'] if row['total'] is not None else '?'}, zebrano {row['items'] or 0}, "
                     f"oversize {row['oversize'] or 0}")
    say("  partycje i ostatnie przejścia...")
    for row in conn.execute("SELECT * FROM crawl_runs ORDER BY id DESC LIMIT 5"):
        lines.append(f"przejście #{row['id']} kat. {row['catalog_id']}: start {row['started_at']}, koniec "
                     f"{row['finished_at'] or '(niedokończone)'}, zapytań {row['requests']}, "
                     f"{(row['bytes'] or 0) / 1024 / 1024:.2f} MB, widziane {row['seen']}, nowe {row['new_ids']}, "
                     f"zmienione {row['changed']}, zniknięte {row['gone']}, błędy {row['errors']}")
    if not lines:
        return ["Baza pusta - uruchom: python -m analyzer crawl"]
    return lines + coverage_lines(conn, progress=say)


def data_size_line(db_path):
    """Rozmiar plików bazy (analyzer.db + -wal + -shm) i folderu danych."""
    base = Path(db_path)
    files = [base, base.with_name(base.name + "-wal"), base.with_name(base.name + "-shm")]
    db_mb = sum(f.stat().st_size for f in files if f.exists()) / 1e6
    folder_mb = sum(f.stat().st_size for f in base.parent.rglob("*") if f.is_file()) / 1e6
    return f"Baza: {db_mb:,.1f} MB ({base}), cały folder {base.parent}: {folder_mb:,.1f} MB"



def basal_v2_family(name):
    from . import basal_poc
    return bool((basal_poc.FAMILIES.get(name) or {}).get("v2"))

def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m analyzer", description="Category Analyzer (Vinted)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_crawl = sub.add_parser("crawl", help="pełne przejście kategorii")
    p_crawl.add_argument("--catalog", type=int, action="append", help="catalog_id (domyślnie ANALYZER_CATALOGS)")
    p_watch = sub.add_parser("watch", help="bez końca: crawl + resolve co ANALYZER_WATCH_HOURS (domyślnie 5-7 h)")
    p_watch.add_argument("--catalog", type=int, action="append")
    p_watch.add_argument("--resolve-limit", type=int, default=None)
    p_watch.add_argument("--no-details", action="store_true", help="bez pobierania szczegółów między przejściami")
    p_details = sub.add_parser("details", help="szczegóły ofert (opis, atrybuty) - raz na ofertę")
    p_details.add_argument("--limit", type=int, default=None)
    p_resolve = sub.add_parser("resolve", help="etap 2: zniknięte oferty -> sprzedana / usunięta / niewidoczna")
    p_resolve.add_argument("--limit", type=int, default=None, help="najwyżej tyle ofert w jednym uruchomieniu")
    p_api = sub.add_parser("api-test", help="test API Vinted na żywo (~10 zapytań przez proxy): czy Vinted czegoś nie "
                                            "zmienił; przy problemie ntfy")
    p_api.add_argument("--kategoria", type=int, default=3661, help="ID katalogu (domyślnie 3661 - telefony)")
    p_api.add_argument("--strony", type=int, default=5)
    p_api.add_argument("--bez-ntfy", action="store_true")
    p_probe = sub.add_parser("probe", help="etap 0: zapis odpowiedzi Vinted do sprawdzenia założeń")
    p_probe.add_argument("--catalog", type=int, default=None)
    p_probe.add_argument("--item", type=int, action="append", default=[], help="ID oferty do details/sidebar")
    p_show = sub.add_parser("probe-show", help="wyciąg z zapisanych plików probe (bez sieci)")
    p_show.add_argument("folder", nargs="?", default=None, help="domyślnie najnowszy data/probe/*")
    sub.add_parser("status", help="podsumowanie bazy")
    sub.add_parser("slim-db", help="lekka kopia bazy do analizy przez Claude (bez surowych odpowiedzi API) -> "
                                   "export/<data>/analyzer_slim.db + .zip")
    sub.add_parser("diag", help="diagnostyka bazy (zmiany cen, braki pokrycia) - bez sieci")
    p_sold = sub.add_parser("sold-report", help="F0: zdrowie danych o sprzedaży (ciągłość watch, zwłoka resolvera, "
                                                 "sold vs deleted wg zwłoki, tempo sprzedaży) - bez sieci")
    p_sold.add_argument("--od", default=None, help="od kiedy (ISO, domyślnie 2026-10-24T12:00 - po recheck)")
    p_flips = sub.add_parser("flips", help="rejestr flipów (flips.csv obok bazy): realny zysk, marża, dni, rabat δ")
    p_flips.add_argument("--szablon", action="store_true", help="zapisz flips.csv z nagłówkiem i zakupami z 26.10")
    p_flips.add_argument("--plik", default=None, help="inny plik niż <folder bazy>/flips.csv")
    p_recheck = sub.add_parser("recheck", help="naprawa stanów: oferty 'deleted' sprawdzone od nowa (/services + "
                                                "sidebar) -> sold / deleted / active ...; można przerwać i wznowić")
    p_recheck.add_argument("--states", default="deleted",
                           help="stany do sprawdzenia, po przecinku (domyślnie deleted; np. deleted,unlisted,hidden)")
    p_recheck.add_argument("--limit", type=int, default=None)
    p_recheck.add_argument("--again", action="store_true", help="także oferty już sprawdzone przez /services")
    p_recheck.add_argument("--delay", default="0.6-1.5", help="odstęp między ofertami w s, losowo z zakresu "
                                                             "(domyślnie 0.6-1.5)")
    p_recheck.add_argument("--show", default="sold,hidden",
                           help="po zakończeniu wypisz linki ofert z tymi wynikami (domyślnie sold,hidden; np. "
                                "sold,hidden,deleted,active)")
    p_recheck.add_argument("--links-only", action="store_true",
                           help="bez sprawdzania - tylko linki z dotychczasowych wyników recheck (--show)")
    p_recheck.add_argument("--pauses", action="store_true",
                           help="„ludzkie” przerwy: co ~pół godziny 10-120 s i 8 h odpoczynku po 12 h (domyślnie bez)")
    p_html = sub.add_parser("html-details", help="opisy i atrybuty ze strony oferty (HTML, ~35 KB/ofertę) dla ofert "
                                                "bez szczegółów - domyślnie sprzedanych")
    p_html.add_argument("--states", default="sold", help="stany ofert, po przecinku (domyślnie sold)")
    p_html.add_argument("--limit", type=int, default=None)
    p_html.add_argument("--delay", default="0.6-1.5", help="odstęp między ofertami w s (domyślnie 0.6-1.5)")
    p_html.add_argument("--random", action="store_true", help="losowa kolejność (próbka, np. --states deleted "
                                                              "--limit 200 do sprawdzenia, czy 'deleted' są usunięte)")
    p_html.add_argument("--dump", nargs="+", metavar="LINK_LUB_ID",
                        help="tylko zapisz pobrany fragment strony tych ofert do data/html_dump_<ID>.html (diagnoza)")
    p_extract = sub.add_parser("extract", help="parametry ofert regułami (CPU, GPU, RAM, dysk, model, bateria, stan) - "
                                               "bez sieci")
    p_extract.add_argument("--again", action="store_true", help="wszystkie oferty od nowa")
    sub.add_parser("extract-report", help="pokrycie pól i najczęstsze konfiguracje z cenami - bez sieci")
    sub.add_parser("ntfy-test", help="testowe powiadomienie na telefon (temat z ANALYZER_NTFY_TOPIC / SNIPER_NTFY_TOPIC)")
    p_check = sub.add_parser("check", help="czy oferta jest sprzedana: link(i) albo ID - jedno zapytanie na ofertę")
    p_check.add_argument("items", nargs="+", help="link https://www.vinted.pl/items/... albo samo ID")
    sub.add_parser("resolve-report", help="diagnostyka rozpoznawania sprzedaży (zapisane odpowiedzi) - bez sieci")
    p_susp = sub.add_parser("suspicious-report", help="flagi podejrzanych ofert -> analysis.db + raport (bez sieci, "
                                                      "baza tylko do odczytu)")
    p_susp.add_argument("--photo-flag", action="store_true",
                        help="także flaga is_suspicious (photo.is_suspicious=true) - po sprawdzeniu suspicious-diag")
    p_sdiag = sub.add_parser("suspicious-diag", help="rozkład photo.is_suspicious i innych pól logicznych pozycji "
                                                     "katalogu w stanach blocked/sold/deleted/active (bez sieci)")
    p_sdiag.add_argument("--per-state", type=int, default=2000)
    sub.add_parser("relist-report", help="ponowne wystawienia (usunięta oferta wystawiona od nowa z nowym ID) -> "
                                         "analysis.db + raport (bez sieci, baza tylko do odczytu)")
    p_report = sub.add_parser("report", help="raport rynku per konfiguracja -> reports/<data>/ (summary.md, "
                                             "configs.csv, report.html) - bez sieci, baza tylko do odczytu")
    p_report.add_argument("--age-days", type=int, default=14,
                          help="aktywne starsze niż tyle dni liczą się do mianownika sell-through (domyślnie 14)")
    p_report.add_argument("--photo-flag", action="store_true", help="wykluczaj też is_suspicious (po suspicious-diag)")
    p_export = sub.add_parser("export-analysis", help="oferty, parametry, prawdziwe zmiany cen, przejścia (+ flagi, "
                                                      "relisty) -> export/<data>/*.csv.gz - bez sieci, sprzedawca "
                                                      "tylko jako hash")
    p_export.add_argument("--with-descriptions", action="store_true",
                          help="także opisy (e-mail/telefon/link zamaskowane, max 2000 znaków) -> descriptions.jsonl.gz")
    p_export.add_argument("--split", action="store_true",
                          help="osobny folder na kategorię (listings, features, observations, opisy) - mniejsze paczki")
    p_aic = sub.add_parser("ai-condition", help="stan techniczny (sprawna / usterka / na części, zbity ekran, "
                                                "blokada) przez AI z opisu i zdjęć -> analysis.db; przed wywołaniami "
                                                "szacunek kosztu")
    p_aic.add_argument("--scope", default="flagged",
                       help="flagged (reguły: usterka albo wzmianka o usterce - domyślnie), sold (sprzedane / blocked "
                            "/ usunięte), all (wszystkie z opisem); po przecinku")
    p_aic.add_argument("--photos", type=int, default=3,
                       help="najwyżej tyle zdjęć na ofertę (domyślnie 3; 0 = sam tekst; 99 = wszystkie)")
    p_aic.add_argument("--limit", type=int, default=None, help="najwyżej tyle ofert (np. 50 na próbę)")
    p_aic.add_argument("--concurrency", type=int, default=None, help="zapytań naraz (domyślnie 48)")
    p_aic.add_argument("--rpm", type=int, default=None,
                       help="najwyżej tyle zapytań na minutę (domyślnie 900 - 90%% limitu Tier 1; 0 = bez limitu)")
    p_aic.add_argument("--tpm", type=int, default=None,
                       help="najwyżej tyle tokenów wejścia na minutę (domyślnie 1800000; 0 = bez limitu)")
    p_aic.add_argument("--estimate", action="store_true", help="tylko policz oferty i koszt, bez wywołań AI")
    p_aic.add_argument("--yes", action="store_true", help="bez pytania o zgodę na koszt")
    p_aic.add_argument("--again", action="store_true", help="także oferty już ocenione")
    p_aic.add_argument("--show", action="store_true", help="tylko raport z dotychczasowych wyników")
    p_guide = sub.add_parser("sniper-guide", help="wytyczne oceny okazji dla Snipera per kategoria (ceny z rynku, "
                                                  "max cena zakupu wg reguły zysku) -> reports/<data>/guides/*.md")
    p_guide.add_argument("--promo", type=float, default=26.0, help="koszt Podbicia (zł, domyślnie 26)")
    p_guide.add_argument("--ship", type=float, default=20.0, help="koszt wysyłki (zł, domyślnie 20)")
    p_guide.add_argument("--min-offers", type=int, default=8, help="grupa w tabeli od tylu aktywnych ofert")
    p_find = sub.add_parser("szukaj", help="najtańsze aktywne oferty z bazy (bez sieci), np. "
                                           "szukaj ram ddr4 dimm 16 --max 200")
    p_find.add_argument("kategoria", choices=("laptop", "phone", "tablet", "console", "gpu", "ram", "storage"))
    p_find.add_argument("slowa", nargs="*", help="słowa z klucza konfiguracji albo tytułu (ram: dimm = do PC, "
                                                 "sodimm = do laptopa)")
    p_find.add_argument("--max", type=float, default=None, help="cena najwyżej (zł)")
    p_find.add_argument("--limit", type=int, default=25)
    p_auto = sub.add_parser("auto", help="automat: flagi, relisty, AI stanu nowych ofert, raport, wytyczne Snipera "
                                          "(watch robi to sam co ANALYZER_AUTO_DAYS)")
    p_auto.add_argument("--force", action="store_true", help="teraz, nawet jeśli nie minęło ANALYZER_AUTO_DAYS")
    p_photos = sub.add_parser("photos", help="archiwum zdjęć ofert z CDN Vinted, bez proxy (watch robi to sam)")
    p_photos.add_argument("--limit", type=int, default=None)
    p_pclean = sub.add_parser("photos-clean", help="usuwa zdjęcia ofert usuniętych (deleted) z archiwum - najpierw "
                              "pokazuje ile GB i pyta o potwierdzenie")
    p_pclean.add_argument("--stan", nargs="+", default=["deleted"],
                          help="stany ofert (domyślnie deleted; np. deleted hidden). Sprzedanych (sold) nie podawaj, "
                               "chyba że naprawdę chcesz je stracić")
    p_pclean.add_argument("--starsze-niz", type=int, default=14, help="tylko oferty w tym stanie od tylu dni "
                          "(domyślnie 14 - czasem „usunięta” wraca)")
    p_pclean.add_argument("--tak", action="store_true", help="bez pytania (np. w harmonogramie)")
    sub.add_parser("remote", help="pilot z telefonu przez ntfy: start / stop / status watch i Snipera (PILOT.md)")
    p_sample = sub.add_parser("sample", help="próbka ofert z opisami do projektu ekstrakcji -> data/sample_*.jsonl")
    p_sample.add_argument("--per-category", type=int, default=150)
    p_vs = sub.add_parser("vision-sample", help="test modelu wizyjnego, krok 1 (serwer): oferty z tytułem pasującym do "
                          "--szukaj + adresy zdjęć -> data/vision/*.jsonl (bez sieci)")
    p_vs.add_argument("--szukaj", required=True, help="fragment tytułu, np. a17, \"iphone 13\", remarkable")
    p_vs.add_argument("--kategoria", default=None, help="phone, tablet, console, laptop ... (kilka po przecinku)")
    p_vs.add_argument("--uzywane", action="store_true", help="tylko używane (bez „Nowy z metką / bez metki”)")
    p_vs.add_argument("--nazwa", default=None, help="nazwa pliku próbki (domyślnie z --szukaj)")
    p_vs.add_argument("--limit", type=int, default=40)
    p_vs.add_argument("--zdjecia", type=int, default=4, help="ile zdjęć na ofertę zapisać")
    p_vs.add_argument("--zdjecia-dir", default=None, help="lokalne archiwum zdjęć (np. D:\\photos): tylko oferty ze "
                      "zdjęciami na dysku, także sprzedane / usunięte")
    p_vs.add_argument("--stany", default=None, help="active,reserved,sold,... albo 'wszystkie' (domyślnie: żywe; "
                      "z --zdjecia-dir: wszystkie)")
    p_vt = sub.add_parser("vision-test", help="test modelu wizyjnego, krok 2 (PC z kartą): zdjęcia z CDN -> Ollama -> "
                          "pudełko, napisy, pamięć, 5G vs tytuł -> raport obok próbki")
    p_vt.add_argument("--plik", required=True, help="plik z vision-sample")
    p_vt.add_argument("--model", default="qwen2.5vl:3b", help="model Ollamy z obsługą obrazów (qwen2.5vl:3b, gemma3:4b)")
    p_vt.add_argument("--url", default=None, help="domyślnie Ollama :11434; z --api openai: llama-server :8081")
    p_vt.add_argument("--api", choices=("ollama", "openai"), default="ollama",
                      help="openai = llama.cpp llama-server (/v1/chat/completions) - gdy Ollama nie widzi karty")
    p_vt.add_argument("--zdjecia", type=int, default=4)
    p_vt.add_argument("--limit", type=int, default=None)
    p_vt.add_argument("--zdjecia-dir", default=None, help="lokalne archiwum zdjęć (np. D:\\photos) - najpierw dysk, "
                      "potem CDN")
    p_vt.add_argument("--rozmiar", type=int, default=None, help="rozmiar zdjęć w px (domyślnie 1024, z "
                      "--tylko-pudelko 512)")
    p_vt.add_argument("--przenies", choices=("pudelka", "wszystkie"), default="pudelka",
                      help="z --tylko-pudelko: co przenieść z pełnego testu bez pytania (domyślnie oferty z pudełkiem; "
                      "wszystkie = nie powtarzać już ocenionych)")
    # 2026-11-20: baza modeli laptopów (analyzer/specdb.py)
    p_sl = sub.add_parser("specdb-learn", help="baza modeli: kody modeli z własnych ogłoszeń z podanym procesorem "
                          "-> data/specdb.sqlite (bez sieci)")
    p_sl.add_argument("--min", type=int, default=3, help="minimum ofert z kodem")
    p_sc = sub.add_parser("specdb-crawl", help="baza modeli: spokojne pobieranie stron ze specyfikacjami (jedna strona "
                          "naraz, przerwy 25-90 s, robots.txt; wznawia się)")
    p_sc.add_argument("--strona", required=True, help="parser strony (analyzer/specdb.py: SITES)")
    p_sc.add_argument("--start", default="", help="adresy startowe (listy modeli), po przecinku")
    p_sc.add_argument("--max", type=int, default=200, help="najwięcej stron w tym przebiegu")
    p_sc.add_argument("--przerwa", default="25-90", help="przerwa między stronami w sekundach, np. 25-90")
    p_sp = sub.add_parser("specdb-parse", help="baza modeli: test parsera na zapisanym pliku HTML (bez sieci)")
    p_sp.add_argument("--strona", required=True)
    p_sp.add_argument("--plik", required=True)
    sub.add_parser("specdb-status", help="baza modeli: ile kodów, stron, konfiguracji")
    p_vc = sub.add_parser("vision-porownaj", help="porównanie trybu „tylko pudełko” (rozmiary zdjęć) z pełnym testem "
                          "na ofertach, w których pełny test widział pudełko + z tekstem „bez pudełka”")
    p_vc.add_argument("--plik", required=True)
    p_vc.add_argument("--model", default="qwen")
    p_vc.add_argument("--url", default=None)
    p_vc.add_argument("--api", choices=("ollama", "openai"), default="openai")
    p_vc.add_argument("--rozmiary", default="512,384,320")
    p_vc.add_argument("--zdjecia", type=int, default=6)
    p_vc.add_argument("--ile", type=int, default=100, help="ofert z pudełkiem")
    p_vc.add_argument("--bez", type=int, default=40, help="ofert z tekstem „bez pudełka”")
    p_vc.add_argument("--zdjecia-dir", default=None)
    p_vc.add_argument("--pelne", action="store_true", help="pełne pytanie (z tytułem, wszystkie pola) zamiast samego "
                      "pudełka - czy to polecenie, a nie rozdzielczość, daje trafność")
    p_vc.add_argument("--po-jednym", action="store_true", help="każde zdjęcie osobnym pytaniem (koniec na „yes”)")
    p_vt.add_argument("--po-jednym", action="store_true", help="z --tylko-pudelko: każde zdjęcie osobnym pytaniem, "
                      "koniec na pierwszym „yes”")
    p_vt.add_argument("--tylko-pudelko", action="store_true", help="samo pudełko (bez tytułu w poleceniu, zdjęcia "
                      "512 px, krótka odpowiedź) -> plik *_<model>_pudelko.jsonl; oferty, w których pełny test już "
                      "widział pudełko, przenosi bez pytania")
    p_bs = sub.add_parser("basal-sample", help="test basal, krok 2: oferty jednej rodziny (np. s23) z opisem -> "
                          "data/basal/*.jsonl + wydruk (bez sieci)")
    p_bs.add_argument("--rodzina", default="s23", help="rodzina (s23, gtx1060 ... albo v2: iphone_13, ps5 ...)")
    p_bs.add_argument("--wszystkie", action="store_true", help="wszystkie rodziny v2 (BASAL_RODZINY.md) jednym "
                      "przejściem bazy -> osobny plik na rodzinę w --katalog")
    p_bs.add_argument("--rodziny", default="", help="z --wszystkie: tylko te rodziny (po przecinku)")
    p_bs.add_argument("--katalog", default=None, help="folder próbek v2 (domyślnie data/basal_v2)")
    p_bs.add_argument("--limit", type=int, default=40)
    p_bs.add_argument("--zwykle", action="store_true", help="dawne losowanie warstwowe zamiast trudnych przypadków "
                      "językowych (zaprzeczenia, cena za sztukę, zestawy, inny model w opisie, obcy język...)")
    p_bt = sub.add_parser("basal-test", help="test basal, krok 3: próbka -> lokalny basal (POST /v1/systemone) -> "
                          "etykieta, pewność, czas, VRAM (BASAL_GPU.md)")
    p_bt.add_argument("--plik", default=None, help="plik z basal-sample")
    p_bt.add_argument("--katalog", default=None, help="zamiast --plik: wszystkie próbki *.jsonl z folderu, po kolei")
    p_bt.add_argument("--pomin-gotowe", action="store_true", help="z --katalog: pomiń próbki, które mają już plik "
                      "wyników z tą samą --etykieta (wznawianie przerwanego testu)")
    p_bt.add_argument("--rodzina", default=None, help="domyślnie z nazwy pliku (gtx1060_20261107_1225.jsonl -> gtx1060)")
    p_bt.add_argument("--url", default="http://127.0.0.1:8000", help="adres basal-serve / llama-server --systemone")
    p_bt.add_argument("--bez-testowych", action="store_true", help="bez dopisanych przypadków z zaprzeczeniami")
    p_bt.add_argument("--tylko-testowe", action="store_true",
                      help="tylko przypadki testowe rodziny, bez ofert z próbki (szybki sprawdzian poprawek instrukcji)")
    p_bt.add_argument("--rodziny", default=None,
                      help="z --katalog: tylko te rodziny, po przecinku (np. iphone_11,ps5,gpu_gtx1060)")
    p_bt.add_argument("--rownolegle", type=int, default=1,
                      help="ile ofert naraz (llama-server -np N i basal-serve --http-parallel N); domyślnie 1")
    p_bt.add_argument("--etykieta", default="", help="np. mini / 45b - trafia do nazwy pliku wyników i podsumowania")
    sub.add_parser("basal-rodziny", help="lista rodzin basala v2 (warianty, pytania) - tabela do BASAL_RODZINY.md")
    p_br = sub.add_parser("basal-raport", help="podsumowanie wyników basal-test z folderu (trafność per rodzina i pytanie, "
                          "pewne błędy) -> raport_<etykieta>.txt / .json")
    p_br.add_argument("--katalog", required=True)
    p_br.add_argument("--etykieta", default="", help="tylko wyniki z tą etykietą (np. 45b)")
    sub.add_parser("classify-report", help="klasyfikacja ofert z kategorii mieszanych - bez sieci")
    sub.add_parser("reclassify", help="ponowna klasyfikacja zapisanych ofert po poprawce reguł - bez sieci")
    p_ai = sub.add_parser("classify-ai", help="kategoria ze zdjęcia głównego (AI) dla ofert 'RAM + coś innego' w tytule")
    p_ai.add_argument("--limit", type=int, default=None, help="najwyżej tyle ofert (domyślnie ANALYZER_AI_CLASSIFY_LIMIT)")
    p_ai.add_argument("--retry-failed", action="store_true", help="ponów też oferty z błędem AI")
    args = parser.parse_args(argv)

    cfg = AnalyzerConfig()
    from .progress import disable_quickedit
    disable_quickedit()                     # kliknięcie w okno cmd nie wstrzymuje już programu
    setup_logging(cfg.db_path)
    if args.command == "crawl":
        run_async(cmd_crawl(cfg, args.catalog or list(cfg.catalogs)))
    elif args.command == "watch":
        try:                                             # 13.12: jednorazowo podmienia starego pilota na nowego
            from . import remote
            note = remote.upgrade_old_pilot(cfg)
            if note:
                log.info("[PILOT] %s", note)
        except Exception as exc:
            log.warning("[PILOT] Podmiana starego pilota nie wyszła: %r", exc)
        run_async(cmd_watch(cfg, args.catalog or list(cfg.catalogs), args.resolve_limit, not args.no_details))
    elif args.command == "classify-ai":
        run_async(cmd_classify_ai(cfg, args.limit, args.retry_failed))
    elif args.command == "details":
        run_async(cmd_details(cfg, args.limit))
    elif args.command == "resolve":
        run_async(cmd_resolve(cfg, args.limit))
    elif args.command == "probe":
        run_async(cmd_probe(cfg, args.catalog or cfg.catalogs[0], args.item))
    elif args.command == "api-test":
        run_async(cmd_api_test(cfg, args.kategoria, args.strony, not args.bez_ntfy))
    elif args.command == "probe-show":
        from .probe import show
        show(args.folder)
    elif args.command in ("classify-report", "reclassify"):
        from . import classify
        print(f"Otwieram bazę {cfg.db_path} ...", flush=True)
        try:
            conn = db.connect(cfg.db_path)
            if args.command == "reclassify":
                changes = classify.reclassify(conn, cfg.category_min, progress=lambda t: print(t, flush=True))
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            raise SystemExit("Baza zajęta przez inny proces (pewnie watch w trakcie zapisu) - spróbuj za chwilę "
                             "albo zatrzymaj watch (Ctrl+C) i uruchom ponownie.")
        if args.command == "reclassify":
            print("Zmiany kategorii: " + (", ".join(f"{a} → {b}: {n}" for (a, b), n in sorted(changes.items()))
                                          or "brak"))
        print("\n".join(classify.report(conn)))
        conn.close()
    elif args.command == "recheck":
        states = tuple(x.strip() for x in args.states.split(",") if x.strip())
        from .config import parse_range
        delay = parse_range(args.delay, (0.6, 1.5))
        show = tuple(x.strip() for x in args.show.split(",") if x.strip())
        if args.links_only:
            conn = db.connect(cfg.db_path)
            print("\n".join(recheck_links(conn, "", show, per_state=200)) or "Brak wyników recheck w tych stanach.")
            conn.close()
            return
        run_async(cmd_recheck(cfg, states, args.limit, args.again, human=args.pauses, delay=delay, show=show))
    elif args.command == "html-details":
        from .config import parse_range
        states = tuple(x.strip() for x in args.states.split(",") if x.strip())
        if args.dump:
            run_async(cmd_html_dump(cfg, args.dump))
        else:
            run_async(cmd_html_details(cfg, states, args.limit, parse_range(args.delay, (0.6, 1.5)), args.random))
    elif args.command in ("extract", "extract-report"):
        from . import extract
        print(f"Otwieram bazę {cfg.db_path} ...", flush=True)
        conn = db.connect(cfg.db_path)
        if args.command == "extract":
            extract.run(conn, args.again, progress=lambda t: print(t, flush=True))
        print("\n".join(extract.report(conn)))
        conn.close()
    elif args.command == "ntfy-test":
        from . import notify
        ok = run_async(notify.send("Analyzer: test powiadomienia", ["Tak będzie wyglądać powiadomienie o końcu "
                                                                     "pracy recheck."]))
        print("Wysłano - sprawdź telefon." if ok else "Nie wysłano - patrz komunikat wyżej.")
    elif args.command == "check":
        run_async(cmd_check(cfg, args.items))
    elif args.command == "resolve-report":
        from .resolve_diag import report
        print(f"Otwieram bazę {cfg.db_path} ...", flush=True)
        conn = db.connect(cfg.db_path)
        print("\n".join(report(conn, Path(cfg.db_path).parent, progress=lambda t: print(t, flush=True))))
        conn.close()
    elif args.command in ("suspicious-report", "suspicious-diag"):
        from . import analysis, suspicious
        say = lambda text: print(text, flush=True)  # noqa: E731
        say(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...")
        conn = analysis.open_ro(cfg.db_path)
        if args.command == "suspicious-diag":
            lines = suspicious.photo_diag(conn, args.per_state, progress=say)
            name = "suspicious_diag.txt"
        else:
            aconn = analysis.open_analysis(cfg.db_path)
            say(f"Liczę flagi -> {analysis.analysis_path(cfg.db_path)}")
            suspicious.run(conn, aconn, args.photo_flag, progress=say)
            lines = suspicious.report(conn, aconn)
            aconn.close()
            name = "suspicious.txt"
        conn.close()
        path = analysis.out_dir(cfg.db_path) / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        say("")
        print("\n".join(lines))
        say(f"\nZapisano też do {path}")
    elif args.command == "relist-report":
        from . import analysis, relist
        say = lambda text: print(text, flush=True)  # noqa: E731
        say(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...")
        conn, aconn = analysis.open_ro(cfg.db_path), analysis.open_analysis(cfg.db_path)
        say(f"Szukam relistów -> {analysis.analysis_path(cfg.db_path)}")
        relist.run(conn, aconn, progress=say)
        lines = relist.report(conn, aconn)
        conn.close()
        aconn.close()
        path = analysis.out_dir(cfg.db_path) / "relists.txt"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        say("")
        print("\n".join(lines))
        say(f"\nZapisano też do {path}")
    elif args.command == "report":
        from . import analysis, report
        say = lambda text: print(text, flush=True)  # noqa: E731
        started = time.monotonic()
        say(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...")
        conn, aconn = analysis.open_ro(cfg.db_path), analysis.open_analysis(cfg.db_path)
        out = analysis.out_dir(cfg.db_path)
        paths, lines, _ = report.build(conn, aconn, out, args.age_days, args.photo_flag, progress=say)
        conn.close()
        aconn.close()
        say("")
        print("\n".join(lines))
        say(f"\nGotowe w {(time.monotonic() - started) / 60:.1f} min. Pliki:")
        for path in paths.values():
            say(f"  {path}  ({path.stat().st_size / 1e6:.2f} MB)")
        say("Wklej summary.md do czatu (albo wyślij plik); report.html otwórz w przeglądarce.")
    elif args.command == "export-analysis":
        from . import analysis, export
        say = lambda text: print(text, flush=True)  # noqa: E731
        say(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...")
        conn = analysis.open_ro(cfg.db_path)
        aconn = analysis.open_analysis(cfg.db_path) if analysis.analysis_path(cfg.db_path).exists() else None
        out = analysis.out_dir(cfg.db_path, "export")
        result = export.run(conn, out, aconn, args.with_descriptions, say=say, split=args.split)
        hashed, total = conn.execute("SELECT COUNT(seller_hash), COUNT(*) FROM listings").fetchone()
        say(f"  sprzedawca (hash) znany w {hashed}/{total} ofert - aktywne uzupełni kolejne przejście watch/crawl")
        conn.close()
        if aconn is not None:
            aconn.close()
        print("\n".join(export.size_lines(result, out)))
    elif args.command == "ai-condition":
        from . import ai_condition, analysis
        from .ai_classify import DEFAULT_MODELS, Backend
        from sniper.config import AiConfig
        say = lambda text: print(text, flush=True)  # noqa: E731
        say(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...")
        conn, aconn = analysis.open_ro(cfg.db_path), analysis.open_analysis(cfg.db_path)
        try:
            if not args.show:
                ai_cfg = AiConfig()
                model = cfg.ai_model or DEFAULT_MODELS.get(ai_cfg.provider, ai_cfg.model)
                scopes = tuple(x.strip() for x in args.scope.split(",") if x.strip())
                photos_label = "wszystkie" if args.photos is None else args.photos
                say(f"Szukam ofert ({', '.join(scopes)}, zdjęcia: {photos_label})...")
                items = ai_condition.candidates(conn, aconn, scopes, args.limit, args.photos, args.again, say)
                say(f"Dostawca {ai_cfg.provider}, model {model}.")
                print("\n".join(ai_condition.estimate(items, ai_cfg.provider, ai_condition.prices(ai_cfg, model))))
                go = bool(items) and not args.estimate
                if go and not ai_cfg.api_key:
                    say("Brak klucza AI (SNIPER_AI_API_KEY w sniper\\.env) - nic nie wysyłam.")
                    go = False
                if go and not args.yes:
                    go = input(f"Wysłać {len(items)} ofert do AI (zdjęcia: {photos_label})? [t/N] ").strip().lower() \
                        in ("t", "tak", "y", "yes")
                if go:
                    async def call():
                        backend = Backend(ai_cfg, model)
                        try:
                            return await ai_condition.run(
                                aconn, items, backend,
                                args.concurrency or ai_condition.CONCURRENCY,
                                rpm=ai_condition.RPM if args.rpm is None else args.rpm,
                                tpm=ai_condition.TPM if args.tpm is None else args.tpm)
                        finally:
                            await backend.close()
                    st = run_async(call())
                    price = ai_condition.prices(ai_cfg, model)
                    cost = (f", koszt ~${(st['tokens_in'] * price[0] + st['tokens_out'] * price[1]) / 1e6:.2f}"
                            if price else "")
                    say(f"Ocenione {st['done']}, błędy {st['failed']}, ponowienia {st['retried']}; "
                        f"tokeny {st['tokens_in']}/{st['tokens_out']} "
                        f"(śr. {st['tokens_in'] / max(st['done'], 1):.0f}/{st['tokens_out'] / max(st['done'], 1):.0f} "
                        f"na ofertę){cost}")
                    if st["stopped"]:
                        say(f"PRZERWANE po serii błędów (ostatni: {st['stopped']}). Pewnie skończyły się środki na "
                            "koncie API albo limit zapytań - doładuj / odczekaj i uruchom tę samą komendę ponownie.")
            lines = ai_condition.report(conn, aconn)
        finally:
            conn.close()
            aconn.close()
        path = analysis.out_dir(cfg.db_path) / "ai_condition.txt"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n" + "\n".join(lines))
        say(f"\nZapisano też do {path}")
    elif args.command == "sniper-guide":
        from . import analysis, guide
        say = lambda text: print(text, flush=True)  # noqa: E731
        say(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...")
        conn, aconn = analysis.open_ro(cfg.db_path), analysis.open_analysis(cfg.db_path)
        if not aconn.execute("SELECT COUNT(*) FROM flags").fetchone()[0]:
            say("UWAGA: brak flag w analysis.db - najpierw: python -m analyzer report (inaczej oszustwa zostaną w cenach)")
        out = analysis.out_dir(cfg.db_path) / "guides"
        result = guide.build(conn, aconn, out, args.promo, args.ship, args.min_offers, progress=say)
        conn.close()
        aconn.close()
        print("\n".join(guide.summary_lines(result)))
        say(f"\nWytyczne: {out}  (po jednym pliku na kategorię - przyślij je albo wklej podgląd)")
        if result:
            say(f"Katalogi Snipera (catalogs.json, SNIPER_CATALOGS=auto): {guide.catalogs_line(result)}")
        if result and cfg.sniper_guides_dir:
            from .auto import publish
            copied = publish(cfg, result)
            say(f"Skopiowano do Snipera ({cfg.sniper_guides_dir}): " + ", ".join(Path(c).name for c in copied))
        elif result:
            say("Do Snipera: ustaw ANALYZER_SNIPER_GUIDES_DIR=C:\\Users\\szymo\\unreachable_sniper\\sniper\\guides"
                " w sniper\\.env - wtedy wytyczne i catalogs.json kopiują się same.")
    elif args.command == "szukaj":
        from . import analysis, find
        print(f"Szukam w {cfg.db_path} (tylko do odczytu) ...", flush=True)
        conn, aconn = analysis.open_ro(cfg.db_path), analysis.open_analysis(cfg.db_path)
        found, med, total = find.search(conn, aconn, args.kategoria, args.slowa, args.max, args.limit)
        conn.close()
        aconn.close()
        print("\n".join(find.lines(found, med, total, args.kategoria)))
    elif args.command == "auto":
        from . import auto
        result = run_async(auto.run(cfg, force=args.force, progress=lambda t: print(t, flush=True)))
        print("Nie minęło jeszcze ANALYZER_AUTO_DAYS - użyj --force." if result is None else "Gotowe.")
    elif args.command == "photos":
        from .photos import archive, status_line
        conn = db.connect(cfg.db_path)
        run_async(archive(cfg, conn, limit=args.limit))
        conn.close()
        print(status_line(cfg))
    elif args.command == "photos-clean":
        from . import analysis
        from .photos import clean_apply, clean_plan, photos_dir, status_line
        root = photos_dir(cfg)
        say = lambda text: print(text, flush=True)          # noqa: E731
        print(status_line(cfg))
        print(f"Szukam zdjęć ofert w stanie {', '.join(args.stan)} od ≥ {args.starsze_niz} dni ...", flush=True)
        conn = analysis.open_ro(cfg.db_path)
        plan, total = clean_plan(conn, root, tuple(args.stan), args.starsze_niz, progress=say)
        conn.close()
        print(f"Do usunięcia: {len(plan)} ofert, {total / 1e9:.1f} GB")
        if not plan:
            return
        if "sold" in args.stan:
            print("UWAGA: w stanach jest 'sold' - stracisz zdjęcia sprzedanych ofert.")
        if not args.tak and input("Wpisz TAK, żeby usunąć: ").strip().upper() != "TAK":
            print("Nic nie usunięto.")
            return
        from .photos import ALIVE
        alive = [st for st in args.stan if st in ALIVE]
        if alive:
            print(f"Stany {', '.join(alive)} watch uważa za żywe - zdjęcia nie zostaną pobrane ponownie.")
        # Osobno: stany „żywe” z blokadą ponownego pobrania, reszta bez (wróci jako aktywna → zdjęcia od nowa).
        conn = analysis.open_ro(cfg.db_path)
        state_of = {}
        for chunk in range(0, len(plan), 900):
            ids = [i for i, _s in plan[chunk:chunk + 900]]
            state_of.update(conn.execute(f"SELECT id, state FROM listings WHERE id IN ({','.join('?' * len(ids))})",
                                         ids).fetchall())
        conn.close()
        done, freed = clean_apply(root, [x for x in plan if state_of.get(x[0]) not in ALIVE], progress=say)
        d2, f2 = clean_apply(root, [x for x in plan if state_of.get(x[0]) in ALIVE], progress=say, keep_marker=True)
        done, freed = done + d2, freed + f2
        print(f"Usunięto zdjęcia {done} ofert, zwolniono {freed / 1e9:.1f} GB.")
        print(status_line(cfg))
    elif args.command == "remote":
        from . import remote
        run_async(remote.main(cfg))
    elif args.command == "vision-sample":
        from . import analysis, vision
        print(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...", flush=True)
        conn = analysis.open_ro(cfg.db_path)
        stany = args.stany or ("wszystkie" if args.zdjecia_dir else "active,reserved")
        states = None if stany == "wszystkie" else tuple(x.strip() for x in stany.split(",") if x.strip())
        rows = vision.sample(conn, args.szukaj, args.kategoria, args.limit, args.zdjecia,
                             progress=lambda t: print(t, flush=True), used_only=args.uzywane, states=states,
                             photos_root=Path(args.zdjecia_dir) if args.zdjecia_dir else None)
        name = args.nazwa or re.sub(r"[^\w-]+", "_", args.szukaj.strip().lower()) or "probka"
        path = vision.save_sample(rows, name, Path(cfg.db_path).parent / "vision")
        print(f"Zapisano {len(rows)} ofert -> {path}")
        print(f"Krok 2 (PC z kartą, llama-server :8081): python -m analyzer vision-test --plik \"{path}\" "
              f"--model qwen --api openai --zdjecia 3" + (f" --zdjecia-dir \"{args.zdjecia_dir}\""
                                                         if args.zdjecia_dir else ""))
    elif args.command in ("specdb-learn", "specdb-crawl", "specdb-parse", "specdb-status"):
        from . import specdb
        spec_path = specdb.default_path(cfg.db_path)
        spec_conn = specdb.open_db(spec_path)
        say = lambda t: print(t, flush=True)  # noqa: E731
        if args.command == "specdb-learn":
            from . import analysis
            conn = analysis.open_ro(cfg.db_path)
            n = specdb.learn(conn, spec_conn, args.min, progress=say)
            print(f"Kodów z ogłoszeń: {n} → {spec_path}")
        elif args.command == "specdb-crawl":
            low, _, high = args.przerwa.partition("-")
            fetcher = specdb.Fetcher(spec_conn, args.strona, pause=(float(low), float(high or low)), say=say)
            starts = [u.strip() for u in args.start.split(",") if u.strip()]
            pages, configs = specdb.crawl(spec_conn, args.strona, starts, args.max, fetcher, say)
            print(f"Pobrane strony: {pages}, konfiguracji: {configs} → {spec_path}")
        elif args.command == "specdb-parse":
            html = Path(args.plik).read_text(encoding="utf-8", errors="replace")
            parser = specdb.SITES[args.strona]
            links = parser["list"](html, "https://example.invalid/")
            print(f"Adresy modeli: {len(links)}" + "".join(f"\n  {u}" for u in links[:20]))
            for c in parser["model"](html):
                print(f"  {c}")
        print(specdb.status(spec_conn))
    elif args.command == "vision-porownaj":
        from . import vision
        url = args.url or ("http://127.0.0.1:8081" if args.api == "openai" else "http://127.0.0.1:11434")
        _t, text, out = vision.compare_box_modes(
            args.plik, args.model, tuple(int(x) for x in args.rozmiary.split(",") if x.strip()), args.zdjecia,
            args.ile, args.bez, url, args.api, Path(args.zdjecia_dir) if args.zdjecia_dir else None,
            say=lambda t: print(t, flush=True), per_photo=args.po_jednym, full_prompt=args.pelne)
        print("\n" + text + f"\n\nRaport: {out}")
    elif args.command == "vision-test":
        from . import vision
        rows = vision.load_sample(args.plik)[:args.limit] if args.limit else vision.load_sample(args.plik)
        url = args.url or ("http://127.0.0.1:8081" if args.api == "openai" else "http://127.0.0.1:11434")
        print(f"Test {args.model} na {len(rows)} ofertach ({url}, {args.api}) ...", flush=True)
        box = args.tylko_pudelko
        results, summary = vision.run_test(rows, args.model, url, args.zdjecia,
                                           say=lambda t: print(t, flush=True), api=args.api,
                                           progress_path=vision.results_path(args.plik, args.model, box),
                                           photos_root=Path(args.zdjecia_dir) if args.zdjecia_dir else None,
                                           box_only=box, earlier_path=vision.results_path(args.plik, args.model),
                                           carry="all" if args.przenies == "wszystkie" else "boxes",
                                           size=args.rozmiar, per_photo=args.po_jednym)
        path, text = vision.save_results(results, summary, args.plik, args.model + (f"_{vision.BOX_TAG}" if box
                                                                                    else ""))
        print("\n" + "\n".join(text.split("\n")[:11]))
        print(f"\nRaport: {path}")
    elif args.command == "basal-sample" and (args.wszystkie or basal_v2_family(args.rodzina)):
        from . import analysis, basal_families
        folder = Path(args.katalog) if args.katalog else Path(cfg.db_path).parent / "basal_v2"
        only = [x.strip() for x in args.rodziny.split(",") if x.strip()] or (None if args.wszystkie else [args.rodzina])
        print(f"Otwieram bazę {cfg.db_path} (tylko do odczytu), rodziny: {', '.join(only) if only else 'wszystkie'} ...",
              flush=True)
        conn = analysis.open_ro(cfg.db_path)
        samples = basal_families.sample_all(conn, args.limit, only=only, say=lambda t: print(t, flush=True))
        conn.close()
        paths = basal_families.save_all(samples, folder)
        for fid, (rows, counts) in sorted(samples.items()):
            print(f"  {fid:<28} {len(rows):>3} ofert (pułapek w bazie: {sum(counts.values())})")
        print(f"\nZapisano {sum(len(r) for r, _ in samples.values())} ofert w {len(paths)} plikach -> {folder}")
        print(f"Krok 3: python -m analyzer basal-test --katalog \"{folder}\" --etykieta 45b --pomin-gotowe")
    elif args.command == "basal-sample":
        from . import analysis, basal_poc
        print(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...", flush=True)
        conn = analysis.open_ro(cfg.db_path)
        rows, counts = basal_poc.sample(conn, args.rodzina, args.limit, hard=not args.zwykle)
        conn.close()
        basal_poc.print_sample(rows, counts)
        path = basal_poc.save_sample(rows, args.rodzina, Path(cfg.db_path).parent)
        print(f"\nZapisano {len(rows)} ofert -> {path}")
        print(f"Krok 3: python -m analyzer basal-test --plik \"{path}\"")
    elif args.command == "basal-test":
        import httpx
        from . import basal_poc
        if args.katalog:
            files = sorted(Path(args.katalog).glob("*.jsonl"))
        elif args.plik:
            files = [Path(args.plik)]
        else:
            print("Podaj --plik albo --katalog.")
            return
        started = time.time()
        only = {x.strip() for x in args.rodziny.split(",") if x.strip()} if args.rodziny else None
        for n, path in enumerate(files, 1):
            family = args.rodzina or basal_poc.family_from_path(path)
            if family is None or family not in basal_poc.FAMILIES:
                print(f"Pomijam {path.name} - nie rozpoznaję rodziny (podaj --rodzina).")
                continue
            if only and family not in only:
                continue
            tag = f"_wyniki_{args.etykieta}_" if args.etykieta else "_wyniki_"
            if args.pomin_gotowe and list(path.parent.glob(f"{path.stem}{tag}*.json")):
                print(f"[{n}/{len(files)}] {path.name} - już są wyniki, pomijam")
                continue
            rows = [] if args.tylko_testowe else basal_poc.load_sample(path)
            print(f"\n[{n}/{len(files)}] {len(rows)} ofert z {path} (rodzina {family}) -> basal {args.url}", flush=True)
            try:
                results, summary = basal_poc.run_test(rows, family, args.url,
                                                      with_tricky=not args.bez_testowych,
                                                      parallel=args.rownolegle,
                                                      say=lambda text: print(text, flush=True))
            except httpx.HTTPError as exc:
                print(f"Basal niedostępny pod {args.url}: {exc!r} - uruchom serwer (BASAL_GPU.md, krok 1). "
                      f"Wznowisz tą samą komendą z --pomin-gotowe.")
                return
            if len(files) == 1:
                print("\n" + json.dumps(summary, ensure_ascii=False, indent=1))
            else:
                print(f"  czas: {summary['czas_ms']}, minęło {(time.time() - started) / 60:.0f} min")
            if args.etykieta:
                summary = {"model": args.etykieta, **summary}
            print(f"Wyniki: {basal_poc.save_results(results, summary, path, args.etykieta)}", flush=True)
    elif args.command == "basal-rodziny":
        from . import basal_families, basal_poc
        print(basal_families.catalog_markdown(basal_poc.FAMILIES))
    elif args.command == "basal-raport":
        from . import basal_report
        text, path = basal_report.write(Path(args.katalog), args.etykieta)
        print(text)
        print(f"\nRaport: {path}")
    elif args.command == "sample":
        from .sample import export
        print(f"Otwieram bazę {cfg.db_path} ...", flush=True)
        conn = db.connect(cfg.db_path)
        path, counts = export(conn, Path(cfg.db_path).parent, args.per_category,
                              progress=lambda text: print(text, flush=True))
        conn.close()
        print(f"Zapisano {sum(counts.values())} ofert ({', '.join(f'{k} {v}' for k, v in counts.items())}) -> {path}")
        print(f"Rozmiar: {path.stat().st_size / 1e6:.1f} MB")
    elif args.command == "sold-report":
        from . import analysis, sold_report
        print(f"Otwieram bazę {cfg.db_path} (tylko do odczytu) ...", flush=True)
        conn = analysis.open_ro(cfg.db_path)
        print("\n".join(sold_report.report(conn, args.od or sold_report.DEFAULT_SINCE)))
        conn.close()
    elif args.command == "flips":
        from . import flips
        path = Path(args.plik) if args.plik else flips.path_for(cfg.db_path)
        if args.szablon:
            print(f"Zapisano szablon {path} - uzupełnij w Excelu (średnik, przecinek dziesiętny)." if
                  flips.write_template(path) else f"{path} już istnieje - nie nadpisuję.")
        elif not path.exists():
            print(f"Brak {path} - utwórz: python -m analyzer flips --szablon")
        else:
            print("\n".join(flips.report(flips.load(path))))
    elif args.command == "diag":
        from .diag import report
        conn = db.connect(cfg.db_path)
        print("\n".join(report(conn)))
        conn.close()
    elif args.command == "slim-db":
        from . import analysis, slim
        out = analysis.out_dir(cfg.db_path, "export") / "analyzer_slim.db"
        print(f"Kopiuję {cfg.db_path} bez tabeli raw -> {out} (baza tylko do odczytu, watch może działać) ...",
              flush=True)
        counts = slim.build(cfg.db_path, analysis.analysis_path(cfg.db_path), out, say=lambda t: print(t, flush=True))
        print("Wiersze: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
        for path in (out, out.with_suffix(".zip")):
            print(f"  {path}  {path.stat().st_size / 1e6:.0f} MB")
        print("Na Dysk Google wrzuć plik .zip (instrukcja w STAN_PROJEKTU.md, sekcja 0).")
    elif args.command == "status":
        say = lambda text: print(text, flush=True)  # noqa: E731
        say(f"Otwieram bazę {cfg.db_path} ...")
        conn = db.connect(cfg.db_path)
        lines = status_lines(conn, progress=say)
        conn.close()
        say("")
        print("\n".join(lines))
        say("")
        say(data_size_line(cfg.db_path))
        from .photos import status_line as photos_line
        say(photos_line(cfg))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Przerwane ręcznie - `python -m analyzer crawl` wznowi przejście.")
