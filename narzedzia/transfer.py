r"""Gdzie idzie transfer proxy (Evomi): suma dzień po dniu z logów Snipera i analyzera - bez sieci, tylko odczyt.

Źródła (każde opcjonalne - brakujące pomija):
  * Sniper:   <logi Snipera>\traffic.csv i traffic_<proxy>.csv (wiersz co heartbeat: bajty katalogu / szczegółów /
              przeglądarki w oknie),
  * analyzer: analyzer.log obok bazy (linie „[TRANSFER] …” po każdym cyklu watch / komendzie),
  * analyzer: tabela crawl_runs w bazie (bajty stron katalogu każdego przejścia - kontrola).

Użycie (na serwerze, w folderze analyse_data):
  python narzedzia\transfer.py
  python narzedzia\transfer.py --dni 7 --sniper-logi C:\Users\szymo\unreachable_sniper\sniper\logs
"""
import argparse
import csv
import os
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

KINDS = ("catalog", "details", "browser")
LABEL = {"catalog": "katalog", "details": "szczegóły", "browser": "przeglądarka"}
TRANSFER_PART = re.compile(r"\b(catalog|details|browser) ([\d.]+) (MB|KB) \((\d+) zap\.")
LOG_DATE = re.compile(rb"^(\d{4}-\d{2}-\d{2}) ")


def _env_file_value(path, key):
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def empty():
    return {k: 0.0 for k in KINDS} | {k + "_n": 0 for k in KINDS}


def parse_transfer_line(text):
    """'[TRANSFER] Transfer (…): … = catalog 1.20 MB (30 zap., …); details 400.0 KB (25 zap., …)' → {rodzaj: (bajty, n)}."""
    found = {}
    head = text.split("|", 1)[0]          # za „|” jest „od startu” - nie liczymy dwa razy
    for kind, value, unit, n in TRANSFER_PART.findall(head):
        found[kind] = (float(value) * (1024 * 1024 if unit == "MB" else 1024), int(n))
    return found


def _date_at(f, offset):
    """Data pierwszej linii z datą od pozycji `offset` (po urwanej linii); None = brak do końca pliku / 200 linii."""
    f.seek(offset)
    if offset:
        f.readline()
    for _ in range(200):
        line = f.readline()
        if not line:
            return None
        m = LOG_DATE.match(line)
        if m:
            return m.group(1).decode()
    return None


def start_offset(f, size, since):
    """Log jest chronologiczny → bisekcja po bajtach: pozycja, od której są wpisy z `since` (bez czytania całego
    wielogigabajtowego pliku na 4 GB RAM / starym dysku)."""
    lo, hi = 0, size
    while hi - lo > 1 << 20:
        mid = (lo + hi) // 2
        d = _date_at(f, mid)
        if d is None or d >= since:
            hi = mid
        else:
            lo = mid
    return lo


def read_analyzer_log(path, since, days, say):
    size = path.stat().st_size
    say(f"analyzer.log ({size / 1024 / 1024:.0f} MB) - czytam linie [TRANSFER]...")
    with path.open("rb") as f:
        start = start_offset(f, size, since)
        f.seek(start)
        done = start
        for i, line in enumerate(f):
            done += len(line)
            if i % 2_000_000 == 0 and i:
                say(f"  {done * 100 // max(size, 1)}%")
            if b"[TRANSFER]" not in line:
                continue
            m = LOG_DATE.match(line)
            if not m or m.group(1).decode() < since:
                continue
            day = days[m.group(1).decode()]
            for kind, (b, n) in parse_transfer_line(line.decode("utf-8", "replace")).items():
                day[kind] += b
                day[kind + "_n"] += n


def read_sniper_csv(path, since, days):
    with path.open(encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            t = row.get("time") or ""
            if t == "time" or t[:10] < since:
                continue
            day = days[t[:10]]
            for kind in KINDS:
                try:
                    day[kind] += float(row.get(f"{kind}_bytes") or 0)
                    day[kind + "_n"] += int(float(row.get(f"{kind}_requests") or 0))
                except ValueError:
                    pass


LOG_LINE = re.compile(rb"^(\d{4}-\d{2}-\d{2}) (\d{2}):\d{2}:\d{2},\d+ \[(\w+)\] ([\w.]+): (\[[^\]]{1,20}\])?")


def activity(path, day, say, top=4):
    """Co program robił danego dnia: liczba linii logu na godzinę wg „moduł [ZNACZNIK]” (np. crawler [CRAWL],
    session [AUTH] = odświeżanie sesji przeglądarką) + błędy/ostrzeżenia. Tylko ten dzień (bisekcja po dacie)."""
    hours = defaultdict(lambda: defaultdict(int))
    warn = defaultdict(int)
    size = path.stat().st_size
    say(f"analyzer.log: aktywność {day}...")
    with path.open("rb") as f:
        f.seek(start_offset(f, size, day))
        for line in f:
            m = LOG_LINE.match(line)
            if not m:
                continue
            d = m.group(1).decode()
            if d < day:
                continue
            if d > day:
                break
            h, level = m.group(2).decode(), m.group(3).decode()
            key = m.group(4).decode().split(".")[-1] + ((" " + m.group(5).decode()) if m.group(5) else "")
            hours[h][key] += 1
            if level in ("WARNING", "ERROR"):
                warn[h] += 1
    out = [f"== analyzer.log {day}: linie na godzinę (moduł [znacznik]) =="]
    for h in sorted(hours):
        keys = sorted(hours[h].items(), key=lambda kv: -kv[1])[:top]
        out.append(f"{h}: " + ", ".join(f"{k} {n}" for k, n in keys) + (f" | ostrz./błędy {warn[h]}" if warn[h] else ""))
    if not hours:
        out.append("(brak wpisów z tego dnia - program nie działał albo nie pisał do analyzer.log)")
    return out


def mb(b):
    return f"{b / 1024 / 1024:8.1f} MB" if b < 1024 ** 3 else f"{b / 1024 ** 3:8.2f} GB"


def table(name, days):
    lines = [f"== {name} =="]
    grand = 0.0
    for d in sorted(days):
        v = days[d]
        total = sum(v[k] for k in KINDS)
        grand += total
        parts = [f"{LABEL[k]} {mb(v[k]).strip()} ({v[k + '_n']} zap.)" for k in KINDS if v[k] or v[k + "_n"]]
        lines.append(f"{d}: razem {mb(total).strip():>9} = " + "; ".join(parts))
    lines.append(f"suma: {mb(grand).strip()}")
    return lines, grand


def main(argv=None):
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description="Transfer proxy dzień po dniu (Sniper + analyzer).")
    ap.add_argument("--dni", type=int, default=5)
    ap.add_argument("--aktywnosc", metavar="RRRR-MM-DD", help="zamiast transferu: co analyzer robił tego dnia")
    ap.add_argument("--baza", default=os.environ.get("ANALYZER_DB") or _env_file_value(root / "sniper" / ".env",
                                                                                        "ANALYZER_DB")
                    or str(root / "data" / "analyzer.db"))
    sniper_dir = os.environ.get("SNIPER_DIR") or _env_file_value(root / "sniper" / ".env", "SNIPER_DIR")
    ap.add_argument("--sniper-logi", default=os.environ.get("SNIPER_LOG_DIR")
                    or str(Path(sniper_dir or root.parent / "unreachable_sniper") / "sniper" / "logs"))
    args = ap.parse_args(argv)
    say = lambda s: print(s, file=sys.stderr, flush=True)   # postęp osobno od wyniku do wklejenia
    if args.aktywnosc:
        log_path = Path(args.baza).parent / "analyzer.log"
        print("\n".join(activity(log_path, args.aktywnosc, say) if log_path.exists() else [f"brak {log_path}"]))
        return
    since = (date.today() - timedelta(days=args.dni - 1)).isoformat()
    out = [f"Transfer od {since} (ostatnie {args.dni} dni)"]
    total = 0.0

    logs = Path(args.sniper_logi)
    files = sorted(logs.glob("traffic*.csv")) if logs.is_dir() else []
    if not files:
        out.append(f"Sniper: brak traffic*.csv w {logs} (podaj --sniper-logi)")
    for path in files:
        say(f"Sniper: {path.name}...")
        days = defaultdict(empty)
        read_sniper_csv(path, since, days)
        lines, t = table(f"Sniper {path.stem}", days)
        out += lines
        total += t

    db_path = Path(args.baza)
    log_path = db_path.parent / "analyzer.log"
    if log_path.exists():
        days = defaultdict(empty)
        read_analyzer_log(log_path, since, days, say)
        lines, t = table("analyzer (analyzer.log)", days)
        out += lines
        total += t
    else:
        out.append(f"analyzer: brak {log_path}")

    if db_path.exists():
        say("analyzer: crawl_runs...")
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        out.append("== analyzer: przejścia katalogu (crawl_runs, kontrola) ==")
        for d, cat, req, b, err, seen in conn.execute(
                "SELECT substr(started_at, 1, 10) d, catalog_id, SUM(requests), SUM(bytes), SUM(errors), SUM(seen) "
                "FROM crawl_runs WHERE started_at >= ? GROUP BY d, catalog_id ORDER BY d, catalog_id", (since,)):
            out.append(f"{d} kat. {cat}: {mb(b or 0).strip()}, zapytań {req}, błędów {err}, widziane {seen}")
        conn.close()

    out.append(f"RAZEM (Sniper + analyzer.log): {mb(total).strip()}")
    print("\n".join(out))


if __name__ == "__main__":
    main()
