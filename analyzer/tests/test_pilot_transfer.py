"""Pilot: polecenie „transfer” i samoczynny restart po aktualizacji (2026-12-13); narzedzia/transfer.py."""
import asyncio
import importlib.util
import sqlite3
import sys
from datetime import date
from pathlib import Path

from analyzer import remote
from analyzer.remote import Controller, PilotLock, Program, parse, split_lines

ROOT = Path(__file__).resolve().parents[2]


def load_transfer():
    spec = importlib.util.spec_from_file_location("transfer_tool", ROOT / "narzedzia" / "transfer.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Proc:
    n = 0

    def __init__(self):
        Proc.n += 1
        self.pid, self.code = 3000 + Proc.n, None

    def poll(self):
        return self.code


def kill_fn(proc):
    if proc is not None:
        proc.code = -9


def test_parse_transfer():
    assert parse("transfer") == ("transfer", remote.TRANSFER_DAYS)
    assert parse("1234 transfer 7", pin="1234") == ("transfer", 7)
    assert parse("zużycie 99") == ("transfer", 30)


def test_split_lines_fits_ntfy():
    chunks = split_lines(["x" * 1000] * 7)
    assert len(chunks) == 4 and all(sum(len(l) + 1 for l in c) <= remote.CHUNK for c in chunks)
    assert split_lines([]) == [["(brak wyniku)"]]


def test_controller_transfer_sends_chunks(tmp_path):
    sent = []

    async def send(title, lines, **kw):
        sent.append((title, lines))

    async def transfer_fn(days):
        return [f"dzień {i}: " + "y" * 900 for i in range(days)]

    c = Controller({}, send, transfer_fn=transfer_fn)
    asyncio.run(c.handle("transfer 5"))
    assert len(sent) == 2 and sent[0][0] == "Pilot: transfer 5 dni (1/2)" and len(sent[0][1]) == 3


def test_update_with_own_code_restarts_pilot(tmp_path):
    sent, restarted = [], []
    programs = {n: Program(n, ["python"], str(tmp_path), tmp_path / f"{n}.log") for n in ("watch", "sniper")}

    async def send(title, lines, **kw):
        sent.append((title, lines))

    results = [(["analyse_data: zaktualizowane"], True, True), (["sniper: zaktualizowane"], True, False)]

    async def update_fn():
        return results.pop(0)

    c = Controller(programs, send, spawn_fn=lambda p: Proc(), kill_fn=kill_fn, clock=lambda: 0.0,
                   update_fn=update_fn, restart_fn=restarted.append)

    async def scenario():
        await c.handle("start watch")
        pid = programs["watch"].proc.pid
        await c.handle("aktualizuj")
        # nowy kod pilota: programy zostawia nowej kopii, sam się nie restartuje w miejscu
        assert restarted == [["watch"]] and programs["watch"].proc.pid == pid
        assert any("ponownie z nowym kodem" in line for line in sent[-1][1])
        await c.handle("aktualizuj")                       # tylko Sniper - jak dawniej: restart programów
        assert restarted == [["watch"]] and programs["watch"].proc.pid != pid

    asyncio.run(scenario())


def test_pilot_lock_and_handoff(tmp_path):
    a, b = PilotLock(tmp_path / "pilot.lock"), PilotLock(tmp_path / "pilot.lock")
    assert a.try_acquire()
    if sys.platform != "win32":       # flock: druga kopia w tym samym procesie też czeka (osobny deskryptor)
        assert not b.try_acquire()
    a.file.close()
    assert b.try_acquire()
    b.file.close()

    class Cfg:
        db_path = str(tmp_path / "analyzer.db")

    calls = []
    remote.spawn_pilot(Cfg, ["watch", "sniper"], popen=lambda *a, **kw: calls.append((a, kw)))
    assert calls and calls[0][0][0][-2:] == ["analyzer", "remote"]
    assert remote.read_handoff(remote.handoff_path(Cfg)) == ["watch", "sniper"]
    assert remote.read_handoff(remote.handoff_path(Cfg)) == []           # jednorazowy


def test_run_transfer_reports_errors(monkeypatch, tmp_path):
    lines = remote.run_transfer(3)
    assert lines and lines[0].startswith("Transfer od")                  # prawdziwy skrypt, brak danych = pomija


def test_transfer_tool_sums_days(tmp_path, capsys):
    t = load_transfer()
    today = date.today().isoformat()
    logs, data = tmp_path / "logs", tmp_path / "data"
    logs.mkdir()
    data.mkdir()
    (logs / "traffic_p2.csv").write_text(
        "time;catalog_bytes;details_bytes;browser_bytes;catalog_requests;details_requests;browser_requests\n"
        f"{today} 01:00:00;1048576;0;9437184;10;0;1\n2000-01-01 01:00:00;99999999;0;0;1;0;0\n", encoding="utf-8")
    old = "".join(f"2000-01-01 00:00:00,1 [INFO] x: {'z' * 100}\n" for _ in range(30000))   # > 1 MB → bisekcja
    (data / "analyzer.log").write_text(
        old + "2000-01-02 00:00:00,1 [INFO] analyzer: [TRANSFER] Transfer (1s): 5.00 MB = catalog 5.00 MB (1 zap.)\n"
        + f"{today} 06:00:00,1 [INFO] analyzer: [TRANSFER] Transfer (3600s): 3.00 MB = catalog 2.00 MB (50 zap., "
          "śr. 40 KB); details 1024.0 KB (70 zap., śr. 14 KB) | od startu 999.00 MB\n", encoding="utf-8")
    conn = sqlite3.connect(data / "analyzer.db")
    conn.execute("CREATE TABLE crawl_runs (id, started_at, finished_at, kind, catalog_id, requests, bytes, new_ids, "
                 "changed, gone, errors, seen)")
    conn.execute("INSERT INTO crawl_runs VALUES (1, ?, NULL, 'full', 3580, 50, 2097152, 0, 0, 0, 0, 4000)",
                 (today + "T06:00",))
    conn.commit()
    conn.close()
    t.main(["--dni", "2", "--baza", str(data / "analyzer.db"), "--sniper-logi", str(logs)])
    out = capsys.readouterr().out
    assert "przeglądarka 9.0 MB (1 zap.)" in out and "katalog 2.0 MB (50 zap.)" in out
    assert "szczegóły 1.0 MB (70 zap.)" in out and "kat. 3580: 2.0 MB" in out
    assert "RAZEM (Sniper + analyzer.log): 13.0 MB" in out                 # 10 MB Sniper + 3 MB analyzer
    with (data / "analyzer.log").open("rb") as f:
        assert t.start_offset(f, (data / "analyzer.log").stat().st_size, today) > 1 << 20


def test_upgrade_old_pilot(tmp_path):
    """watch uruchomiony przez STAREGO pilota (brak blokady) → nowa kopia pilota, stary zakończony; w innych
    przypadkach nic."""
    class Cfg:
        db_path = str(tmp_path / "analyzer.db")

    logs = tmp_path / "remote"
    logs.mkdir()
    (logs / "watch.pid").write_text("111")
    (logs / "sniper.pid").write_text("222")

    class NewPilot:
        pid, code = 333, None

        def poll(self):
            return self.code

    spawned, killed = [], []

    def spawn_fn(cfg, wanted):
        spawned.append(wanted)
        return NewPilot()

    kw = dict(spawn_fn=spawn_fn, alive_fn=lambda pid: pid == 222, kill_fn=killed.append, sleep=lambda s: None)
    assert remote.upgrade_old_pilot(Cfg, pid=999, ppid=50, **kw) is None          # watch nie z pilota
    note = remote.upgrade_old_pilot(Cfg, pid=111, ppid=50, **kw)
    assert spawned == [["watch", "sniper"]] and killed == [50] and "zastąpiony" in note
    held = PilotLock(logs / "pilot.lock")                                         # nowy pilot trzyma blokadę
    assert held.try_acquire()
    if sys.platform != "win32":
        assert remote.upgrade_old_pilot(Cfg, pid=111, ppid=50, **kw) is None and killed == [50]
    held.file.close()
    NewPilot.code = 1                                                             # nowa kopia padła → stary zostaje
    note = remote.upgrade_old_pilot(Cfg, pid=111, ppid=50, **kw)
    assert "zostaje stary pilot" in note and killed == [50]


def test_activity_by_hour(tmp_path, capsys):
    t = load_transfer()
    assert parse("transfer 2026-12-12") == ("transfer", "2026-12-12")
    log = tmp_path / "analyzer.log"
    log.write_text(
        "2026-12-11 23:59:00,1 [INFO] analyzer.crawler: [CRAWL] x\n"
        + "2026-12-12 03:10:00,1 [INFO] sniper.session: [AUTH] Playwright odświeża\n" * 3
        + "2026-12-12 03:20:00,1 [WARNING] analyzer.details: [DETAILS] błąd\n"
        + "  Traceback bez daty\n"
        + "2026-12-13 00:00:00,1 [INFO] analyzer.crawler: [CRAWL] y\n", encoding="utf-8")
    t.main(["--aktywnosc", "2026-12-12", "--baza", str(tmp_path / "analyzer.db")])
    out = capsys.readouterr().out
    assert "03: session [AUTH] 3, details [DETAILS] 1 | ostrz./błędy 1" in out and "CRAWL" not in out
