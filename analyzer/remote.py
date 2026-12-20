"""Zdalny włącznik z telefonu (prośba użytkownika 2026-10-25): `watch` (analizator) i Sniper na serwerze, sterowane
wiadomościami ntfy - bez otwierania portów i bez pulpitu zdalnego.

`python -m analyzer remote` (albo `remote.bat`; skrót w autostarcie Windows) - strażnik:
  * nasłuchuje tematu `ANALYZER_CONTROL_TOPIC` na serwerze ntfy (`SNIPER_NTFY_SERVER`, domyślnie https://ntfy.sh;
    token `SNIPER_NTFY_TOKEN`); w aplikacji ntfy na telefonie subskrybujesz ten temat i wysyłasz do niego wiadomość,
  * polecenia (wielkość liter i kolejność słów dowolna; z `ANALYZER_CONTROL_PIN` - PIN na początku, np. „1234 status”):
      status · start watch · stop watch · restart watch · start sniper · stop sniper · restart sniper ·
      start all · stop all · log watch · log sniper · wytyczne · oceny · transfer [dni] · aktualizuj · pomoc
      (także po polsku: „włącz/wyłącz/uruchom/zatrzymaj”),
  * `transfer [dni]` (2026-12-13, saldo Evomi zjedzone w 2 doby): `narzedzia/transfer.py` - transfer proxy dzień po
    dniu (Sniper per proxy, analyzer; katalog / szczegóły / przeglądarka), wynik w ntfy (dłuższy w kilku wiadomościach),
  * `aktualizuj` (2026-11-16, użytkownik w podróży, a serwer bez pulpitu zdalnego): `git pull --ff-only` w tym repo
    i w `SNIPER_DIR`; gdy coś przyszło - restart działających programów (nowy kod) i automat analizatora
    `auto --force` w tle (nowy comparables.db dla Snipera, log `<folder bazy>/remote/auto.log`). Od 2026-12-13: gdy
    przyszedł nowy kod TEGO repo, pilot uruchamia swoją nową kopię (w tle, bez okna) i kończy działanie; nowa kopia
    startuje programy, które działały (plik `remote/pilot_start.txt`). Jedna kopia naraz: blokada `remote/pilot.lock`
    - druga (np. z pętli `remote.bat`) czeka w rezerwie i przejmie pilota, gdy pierwsza się wyłączy,
  * odpowiedzi pilota (i „program się wyłączył”) idą do TEGO SAMEGO tematu, w którym piszesz polecenia (jak czat);
    pilot pomija własne wiadomości (`is_own`). Alarm „brak sprzedaży” i automat analizatora idą na
    `ANALYZER_NTFY_TOPIC` (bez niego na `SNIPER_NTFY_TOPIC` - temat okazji Snipera),
  * pilnuje programów: jeśli włączony program się wyłączy (błąd, brak sieci) - uruchamia go ponownie po 60 s
    i wysyła powiadomienie (jak pętla w watch.bat),
  * `ANALYZER_CONTROL_AUTOSTART=watch,sniper` - co uruchomić od razu przy starcie strażnika (np. po restarcie Windows).

Programy:
  * watch  - `python -m analyzer watch` w folderze tego repo (baza z ANALYZER_DB),
  * sniper - `python -m sniper` w folderze `SNIPER_DIR` (repo unreachable_sniper; Python z jego `.venv`, jeśli jest).
Wyjście programów → `<folder bazy>/remote/<nazwa>.log`. Zatrzymanie = zakończenie całego drzewa procesów (taskkill /T
- także przeglądarka Snipera); dane są bezpieczne (SQLite w transakcjach, przejście katalogu wznawia się).

Bezpieczeństwo: nazwa tematu działa jak hasło (długa, losowa, tylko w sniper/.env) + opcjonalny PIN.
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("analyzer.remote")

ROOT = Path(__file__).resolve().parent.parent
RESTART_AFTER_S = 60
CHECK_EVERY_S = 10

HELP = ["Polecenia: status · start/stop/restart watch · start/stop/restart sniper · start all · stop all · "
        "log watch · log sniper · wytyczne · oceny · transfer [dni | RRRR-MM-DD] · aktualizuj · pomoc"]
_TRANSFER = ("transfer", "zużycie", "zuzycie", "proxy")
TRANSFER_DAYS = 4
CHUNK = 2800                         # notify.build_message tnie wiadomość na 3000 znakach
_UPDATE = ("aktualizuj", "zaktualizuj", "update", "pull", "aktualizacja")
_START = ("start", "włącz", "wlacz", "uruchom", "on")
_STOP = ("stop", "wyłącz", "wylacz", "zatrzymaj", "off")
_RESTART = ("restart", "zrestartuj")


def parse(text, pin=""):
    """Wiadomość → (akcja, cel) albo (None, powód). akcja: status / start / stop / restart / log / help; cel: watch /
    sniper / all / None."""
    words = (text or "").strip().lower().replace(",", " ").split()
    if pin:
        if not words or words[0] != str(pin).lower():
            return None, "zły albo brak PIN-u"
        words = words[1:]
    if not words:
        return None, "pusta wiadomość"
    target = next((w for w in words if w in ("watch", "sniper", "all", "wszystko")), None)
    target = "all" if target == "wszystko" else target
    if any(w in ("status", "stan") for w in words):
        return "status", target
    if any(w in ("wytyczne", "guidelines", "guide", "guides") for w in words):
        return "guides", None
    if any(w in ("oceny", "ocena", "raport", "report") for w in words):
        return "report", None
    if any(w in ("pomoc", "help", "?") for w in words):
        return "help", None
    if any(w in _UPDATE for w in words):
        return "update", None
    if any(w in _TRANSFER for w in words):
        day = next((w for w in words if len(w) == 10 and w[4] == "-" and w[7] == "-"), None)
        if day:                                              # „transfer 2026-12-12” = co analyzer robił tego dnia
            return "transfer", day
        days = next((int(w) for w in words if w.isdigit()), TRANSFER_DAYS)
        return "transfer", max(1, min(days, 30))
    if any(w == "log" or w == "logi" for w in words):
        return ("log", target) if target in ("watch", "sniper") else (None, "log czego? watch albo sniper")
    for action, keys in (("restart", _RESTART), ("start", _START), ("stop", _STOP)):
        if any(w in keys for w in words):
            return (action, target) if target else (None, f"{action} czego? watch / sniper / all")
    return None, "nieznane polecenie"


@dataclass
class Program:
    name: str
    cmd: list
    cwd: str
    log_path: Path
    wanted: bool = False
    proc: object = None
    started: float = 0.0
    restarts: int = 0
    down_since: float = None
    extra: dict = field(default_factory=dict)

    def running(self):
        return self.proc is not None and self.proc.poll() is None


def default_programs(cfg):
    """watch (to repo) i sniper (SNIPER_DIR) - tylko te, które da się uruchomić."""
    logs = Path(cfg.db_path).parent / "remote"
    programs = {"watch": Program("watch", [sys.executable, "-m", "analyzer", "watch"], str(ROOT), logs / "watch.log")}
    sniper_dir = os.getenv("SNIPER_DIR", "").strip()
    if sniper_dir:
        venv = Path(sniper_dir) / ".venv" / ("Scripts" if os.name == "nt" else "bin") / \
            ("python.exe" if os.name == "nt" else "python")
        python = str(venv) if venv.exists() else sys.executable
        programs["sniper"] = Program("sniper", [python, "-m", "sniper"], sniper_dir, logs / "sniper.log",
                                     extra={"drop_env": own_env_keys()})
    return programs


def own_env_keys(path=None):
    """Nazwy ustawień z .env pilota (analyse_data/sniper/.env). Pilot ma je w swoim środowisku (load_dotenv), a Sniper
    nie nadpisuje już ustawionych - bez usunięcia wygrałyby nad unreachable_sniper/sniper/.env (2026-10-26:
    SNIPER_NTFY_MIN_SCORE=8 w pliku Snipera, a powiadomienia dalej od 5 z pliku pilota)."""
    path = Path(path) if path else ROOT / "sniper" / ".env"
    if not path.exists():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            keys.add(line.split("=", 1)[0].replace("export ", "").strip())
    return keys


def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"], capture_output=True, text=True)
        return str(int(pid)) in out.stdout
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def kill_pid(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True)
    else:
        try:
            os.kill(int(pid), 15)
        except OSError:
            pass


def kill_only(pid):
    """Sam proces, bez potomków (stary pilot - jego programy zostają)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(int(pid)), "/F"], capture_output=True)
    else:
        try:
            os.kill(int(pid), 15)
        except OSError:
            pass


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)    # Windows: proces bez okna konsoli


def _pid_file(program):
    return program.log_path.with_suffix(".pid")


def spawn(program):
    """Uruchamia program w tle (osobna grupa procesów), wyjście do pliku logu. Kopia z poprzedniego uruchomienia
    pilota (plik .pid, proces żyje) jest najpierw zamykana - nigdy dwa `watch` na jednej bazie."""
    program.log_path.parent.mkdir(parents=True, exist_ok=True)
    pid_file = _pid_file(program)
    if pid_file.exists():
        old = pid_file.read_text().strip()
        if old.isdigit() and pid_alive(int(old)):
            log.warning("[PILOT] %s: zamykam poprzednią kopię (PID %s).", program.name, old)
            # Pilot uruchomiony przez ten watch (upgrade_old_pilot) jest jego potomkiem - taskkill /T zabiłby i nas.
            (kill_only if int(old) == os.getppid() else kill_pid)(int(old))
    out = open(program.log_path, "a", encoding="utf-8", errors="replace")
    out.write(f"\n===== start {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    out.flush()
    # 20.12: bez okna konsoli - pilot po aktualizacji działa bez konsoli (DETACHED_PROCESS), więc Windows dawał
    # każdemu programowi nowe, puste okno (wyjście i tak idzie do pliku logu), a zamknięcie okna zabijało program.
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW) if os.name == "nt" else 0
    drop = program.extra.get("drop_env") or ()
    env = {k: v for k, v in os.environ.items() if k not in drop}        # Sniper czyta własny .env
    env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(program.cmd, cwd=program.cwd, stdout=out, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, creationflags=flags, env=env)
    pid_file.write_text(str(proc.pid))
    return proc


def kill(proc):
    """Całe drzewo procesów (Sniper uruchamia przeglądarkę)."""
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=20)
    except Exception:
        proc.kill()


def tail(path, lines=12):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ["(brak logu)"]
    return [line[-160:] for line in text[-lines:]] or ["(log pusty)"]


def _uptime(seconds):
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


class Controller:
    """Stan programów + wykonywanie poleceń. spawn / kill / send / clock - do testów."""

    def __init__(self, programs, send, spawn_fn=spawn, kill_fn=kill, clock=time.monotonic, guides_fn=None,
                 report_fn=None, update_fn=None, transfer_fn=None, restart_fn=None):
        self.programs = programs
        self.transfer_fn = transfer_fn
        self.restart_fn = restart_fn          # (nazwy programów do uruchomienia) → nowa kopia pilota z nowym kodem
        self.send = send
        self.guides_fn = guides_fn
        self.report_fn = report_fn
        self.update_fn = update_fn
        self.spawn_fn, self.kill_fn, self.clock = spawn_fn, kill_fn, clock

    def _targets(self, target):
        if target in (None, "all"):
            return list(self.programs.values())
        return [self.programs[target]] if target in self.programs else []

    def start(self, program):
        program.wanted = True
        if not program.running():
            program.proc = self.spawn_fn(program)
            program.started = self.clock()
            program.down_since = None

    def stop(self, program):
        program.wanted = False
        self.kill_fn(program.proc)
        program.proc = None
        try:
            _pid_file(program).unlink()
        except OSError:
            pass

    def status_lines(self):
        out = []
        for p in self.programs.values():
            if p.running():
                out.append(f"{p.name}: DZIAŁA od {_uptime(self.clock() - p.started)} (PID {p.proc.pid}, "
                           f"restartów {p.restarts})")
            else:
                out.append(f"{p.name}: zatrzymany" + (" - czekam na ponowne uruchomienie" if p.wanted else ""))
        if "sniper" not in self.programs:
            out.append("sniper: brak SNIPER_DIR w sniper/.env")
        return out

    async def handle(self, text, pin=""):
        action, target = parse(text, pin)
        if action is None:
            await self.send("Pilot: nie rozumiem", [f"„{(text or '')[:60]}”: {target}"] + HELP, priority=2)
            return None
        if action == "guides":
            lines = await self.guides_fn() if self.guides_fn else ["Wysyłanie wytycznych niedostępne."]
            await self.send("Pilot: wytyczne", lines)
            return action
        if action == "report":
            lines = await self.report_fn() if self.report_fn else ["Wysyłanie oceny.html niedostępne."]
            await self.send("Pilot: oceny", lines)
            return action
        if action == "help":
            await self.send("Pilot: pomoc", HELP)
            return action
        if action == "update":
            if not self.update_fn:
                await self.send("Pilot: aktualizacja", ["Aktualizacja niedostępna."], priority=2)
                return None
            result = await self.update_fn()
            lines, changed = result[0], result[1]
            own_code = len(result) > 2 and result[2]          # przyszedł nowy kod pilota (to repo)
            if own_code and self.restart_fn:
                wanted = [p.name for p in self.programs.values() if p.running() or p.wanted]
                lines.append("Pilot uruchamia się ponownie z nowym kodem (ok. 10-40 s)"
                             + (f"; potem wystartuje z nowym kodem: {', '.join(wanted)}" if wanted else ""))
                await self.send("Pilot: aktualizacja", lines)
                self.restart_fn(wanted)
                return action
            restarted = []
            if changed:
                for p in self.programs.values():
                    if p.running() or p.wanted:
                        self.stop(p)
                        self.start(p)
                        restarted.append(p.name)
            lines.append(f"Uruchomione ponownie z nowym kodem: {', '.join(restarted)}" if restarted else
                         "Bez restartu programów" + ("" if changed else " (nic nowego)"))
            await self.send("Pilot: aktualizacja", lines + self.status_lines())
            return action
        if action == "status":
            await self.send("Pilot: status", self.status_lines())
            return action
        if action == "transfer":
            if not self.transfer_fn:
                await self.send("Pilot: transfer", ["Liczenie transferu niedostępne."], priority=2)
                return None
            lines = await self.transfer_fn(target)
            chunks = split_lines(lines)
            for i, chunk in enumerate(chunks, 1):
                suffix = f" ({i}/{len(chunks)})" if len(chunks) > 1 else ""
                what = target if isinstance(target, str) else f"{target} dni"
                await self.send(f"Pilot: transfer {what}{suffix}", chunk)
            return action
        programs = self._targets(target)
        if not programs:
            await self.send("Pilot: nieznany program", [f"{target}: brak (sniper wymaga SNIPER_DIR)"], priority=2)
            return None
        if action == "log":
            await self.send(f"Pilot: log {target}", tail(programs[0].log_path))
            return action
        for p in programs:
            if action in ("stop", "restart"):
                self.stop(p)
            if action in ("start", "restart"):
                self.start(p)
        await self.send(f"Pilot: {action} {target}", self.status_lines())
        return action

    async def watchdog(self):
        """Włączony program, który się wyłączył → ponowne uruchomienie po RESTART_AFTER_S + powiadomienie."""
        now = self.clock()
        for p in self.programs.values():
            if not p.wanted or p.running():
                continue
            if p.down_since is None:
                p.down_since = now
                code = p.proc.poll() if p.proc is not None else None
                await self.send(f"Pilot: {p.name} się wyłączył (kod {code})",
                                [f"Uruchomię ponownie za {RESTART_AFTER_S} s. Ostatnie linie logu:"]
                                + tail(p.log_path, 6), priority=4, tags=("warning",))
            elif now - p.down_since >= RESTART_AFTER_S:
                p.restarts += 1
                self.start(p)
                log.info("[PILOT] %s uruchomiony ponownie (%d. raz).", p.name, p.restarts)


def _git(path, *args, timeout=180):
    """(kod, wyjście) polecenia git w folderze `path`."""
    try:
        done = subprocess.run(["git", *args], cwd=str(path), capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return done.returncode, ((done.stdout or "") + (done.stderr or "")).strip()


def git_update(path):
    """git pull --ff-only → (ok, zmieniono?, linia opisu). Lokalne zmiany / konflikt = błąd bez ruszania plików."""
    name = Path(path).name
    code, before = _git(path, "rev-parse", "HEAD")
    if code:
        return False, False, f"{name}: to nie repozytorium git ({before[-120:]})"
    code, out = _git(path, "pull", "--ff-only")
    if code:
        return False, False, f"{name}: BŁĄD git pull - {out.splitlines()[-1][:160] if out else code}"
    _code, after = _git(path, "rev-parse", "HEAD")
    _code, head = _git(path, "log", "-1", "--format=%h %s")
    if after == before:
        return True, False, f"{name}: bez zmian ({head[:100]})"
    return True, True, f"{name}: zaktualizowane → {head[:100]}"


def spawn_auto(cfg):
    """`python -m analyzer auto --force` w tle (nowe wytyczne i comparables.db po aktualizacji kodu)."""
    logs = Path(cfg.db_path).parent / "remote"
    logs.mkdir(parents=True, exist_ok=True)
    out = open(logs / "auto.log", "a", encoding="utf-8", errors="replace")
    out.write(f"\n===== auto --force po aktualizacji {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    out.flush()
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW) if os.name == "nt" else 0
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    return subprocess.Popen([sys.executable, "-m", "analyzer", "auto", "--force"], cwd=str(ROOT), stdout=out,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags, env=env)


async def update_repos(cfg, git_fn=git_update, auto_fn=spawn_auto):
    """Polecenie „aktualizuj”: oba repozytoria → (linie odpowiedzi, czy coś przyszło)."""
    folders = [ROOT] + ([Path(os.getenv("SNIPER_DIR"))] if os.getenv("SNIPER_DIR", "").strip() else [])
    lines, changed, analyzer_changed = [], False, False
    for folder in folders:
        ok, new, text = await asyncio.to_thread(git_fn, folder)
        lines.append(text)
        changed = changed or new
        analyzer_changed = analyzer_changed or (new and folder == ROOT)
    if analyzer_changed:
        try:
            auto_fn(cfg)
            lines.append("Automat analizatora (auto --force) w tle - nowy comparables.db dla Snipera za kilka-"
                         "kilkanaście minut (log: remote/auto.log); Sniper wczyta go sam")
        except Exception as exc:
            lines.append(f"Automat nie ruszył: {exc}")
    return lines, changed, analyzer_changed


def split_lines(lines, limit=CHUNK):
    """Linie → paczki po ≤ limit znaków (jedna wiadomość ntfy każda)."""
    chunks, cur, size = [], [], 0
    for line in lines or ["(brak wyniku)"]:
        line = line[:limit]
        if cur and size + len(line) + 1 > limit:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    return chunks + ([cur] if cur else [])


def run_transfer(days, timeout=900):
    """`python narzedzia/transfer.py --dni N` → linie wyniku (stdout); przy błędzie - koniec stderr."""
    script = ROOT / "narzedzia" / "transfer.py"
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        arg = ["--aktywnosc", days] if isinstance(days, str) else ["--dni", str(days)]
        done = subprocess.run([sys.executable, str(script), *arg], cwd=str(ROOT), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"transfer.py nie zadziałał: {type(exc).__name__}: {exc}"[:300]]
    lines = [line for line in (done.stdout or "").splitlines() if line.strip()]
    if done.returncode:
        lines += [f"BŁĄD (kod {done.returncode}):"] + (done.stderr or "").strip().splitlines()[-6:]
    return lines


class PilotLock:
    """Jedna działająca kopia pilota na serwerze (blokada pliku; zwalniana przez system także po awarii)."""

    def __init__(self, path):
        self.path = Path(path)
        self.file = None

    def try_acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self.file = f
        return True

    async def acquire(self, every=5.0, on_wait=None):
        waited = False
        while not self.try_acquire():
            if not waited and on_wait:
                on_wait()
            waited = True
            await asyncio.sleep(every)
        return waited


def handoff_path(cfg):
    return Path(cfg.db_path).parent / "remote" / "pilot_start.txt"


def read_handoff(path):
    """Programy, które działały u poprzedniej kopii pilota (plik jednorazowy)."""
    try:
        names = [n.strip() for n in Path(path).read_text(encoding="utf-8").split(",") if n.strip()]
        Path(path).unlink()
        return names
    except OSError:
        return []


def spawn_pilot(cfg, wanted, popen=subprocess.Popen):
    """Nowa kopia pilota w tle (bez okna), wyjście do remote/pilot.log. Najpierw plik z programami do uruchomienia."""
    logs = Path(cfg.db_path).parent / "remote"
    logs.mkdir(parents=True, exist_ok=True)
    handoff_path(cfg).write_text(",".join(wanted), encoding="utf-8")
    out = open(logs / "pilot.log", "a", encoding="utf-8", errors="replace")
    out.write(f"\n===== pilot po aktualizacji {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    out.flush()
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    return popen([sys.executable, "-m", "analyzer", "remote"], cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
                 stdin=subprocess.DEVNULL, creationflags=flags, env=env, start_new_session=os.name != "nt")


def upgrade_old_pilot(cfg, pid=None, ppid=None, spawn_fn=spawn_pilot, alive_fn=pid_alive, kill_fn=kill_only,
                      sleep=time.sleep, settle_s=8.0):
    """Jednorazowe przejście ze starego pilota (sprzed 13.12, bez blokady i bez własnego restartu) na nowy - zdalnie,
    bez dostępu do serwera. Woła to `watch` przy starcie: jeśli uruchomił go pilot (remote/watch.pid = nasz PID, więc
    rodzic = pilot), a blokady pilota nikt nie trzyma (= rodzic to stary pilot), to:
      1. bierzemy blokadę sami (nowa kopia pilota poczeka w rezerwie),
      2. uruchamiamy nową kopię pilota (przekazanie: watch + sniper, jeśli działa),
      3. gdy nowa kopia żyje po kilku s - kończymy starego pilota (bez /T - programy zostają),
      4. zwalniamy blokadę → nowa kopia przejmuje i uruchamia programy na nowo (także ten watch).
    Gdy nowa kopia nie wstała - stary pilot zostaje (nic nie tracimy). Zwraca opis albo None (nic do zrobienia)."""
    logs = Path(cfg.db_path).parent / "remote"
    pid = os.getpid() if pid is None else pid
    ppid = os.getppid() if ppid is None else ppid
    try:
        if (logs / "watch.pid").read_text().strip() != str(pid):
            return None                                   # nie z pilota (watch.bat / ręcznie) albo przez launcher venv
    except OSError:
        return None
    lock = PilotLock(logs / "pilot.lock")
    if not lock.try_acquire():
        return None                                       # nowy pilot już działa
    try:
        wanted = ["watch"]
        try:
            sniper_pid = (logs / "sniper.pid").read_text().strip()
            if sniper_pid.isdigit() and alive_fn(int(sniper_pid)):
                wanted.append("sniper")
        except OSError:
            pass
        proc = spawn_fn(cfg, wanted)
        sleep(settle_s)
        if proc.poll() is not None:
            return f"nowa kopia pilota nie wystartowała (kod {proc.poll()}) - zostaje stary pilot"
        kill_fn(ppid)
        return f"stary pilot (PID {ppid}) zastąpiony nowym (PID {proc.pid}); programy: {', '.join(wanted)}"
    finally:
        lock.file.close()


OWN_TITLES = ("Pilot", "Analyzer")


def is_own(event):
    """Wiadomość wysłana przez pilota / analizator (ma tytuł „Pilot: …” / „Analyzer: …”) - nie polecenie. Pozwala
    ustawić ANALYZER_NTFY_TOPIC = ANALYZER_CONTROL_TOPIC (odpowiedzi w tym samym temacie, jak czat) bez pętli."""
    return str(event.get("title") or "").startswith(OWN_TITLES)


def guide_files(cfg, sniper_dir=None):
    """Aktualne wytyczne: te, których używa Sniper (`SNIPER_DIR/sniper/guides/*.md` - od D5 per kategoria - i
    `sniper/guidelines.md`, zapas dla laptopów), a gdy Sniper nie ma jeszcze `guides/` - najnowsze wygenerowane
    z danych (`reports/<data>/guides/*.md`)."""
    files = []
    sniper_dir = sniper_dir if sniper_dir is not None else os.getenv("SNIPER_DIR", "").strip()
    used = []
    if sniper_dir:
        own = Path(sniper_dir) / "sniper"
        used = sorted((own / "guides").glob("*.md")) if (own / "guides").is_dir() else []
        files += used
        if (own / "guidelines.md").exists():
            files.append(own / "guidelines.md")
    if not used:
        reports = Path(cfg.db_path).parent / "reports"
        latest = sorted(p for p in reports.glob("*/guides") if p.is_dir()) if reports.exists() else []
        if latest:
            files += sorted(latest[-1].glob("*.md"))
    return files


def _drive_name(f):
    return "sniper_guidelines.md" if f.name == "guidelines.md" else f.name


def combined_file(cfg, files):
    """Wszystkie wytyczne w jednym pliku (ntfy: jeden załącznik na wiadomość) → <data>/remote/wytyczne_sniper.md."""
    if len(files) == 1:
        return files[0]
    path = Path(cfg.db_path).parent / "remote" / "wytyczne_sniper.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    parts = [f"<!-- ===== {_drive_name(f)} ===== -->\n" + f.read_text(encoding="utf-8").strip() for f in files]
    path.write_text("\n\n---\n\n".join(parts) + "\n", encoding="utf-8")
    return path


async def export_guides(cfg, send_file, gdrive_dir=None, sniper_dir=None):
    """Polecenie „wytyczne”: kopia na Dysk Google (`ANALYZER_GDRIVE_DIR`, np. G:\\Mój dysk\\program - folder
    synchronizowany przez aplikację Dysk Google na serwerze) + wszystkie wytyczne w jednym pliku jako załącznik ntfy."""
    import shutil

    files = guide_files(cfg, sniper_dir)
    if not files:
        return ["Brak plików wytycznych (SNIPER_DIR / python -m analyzer sniper-guide)."]
    lines = []
    newest = max(files, key=lambda f: f.stat().st_mtime)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(newest.stat().st_mtime))
    one = combined_file(cfg, files)
    gdrive_dir = gdrive_dir if gdrive_dir is not None else os.getenv("ANALYZER_GDRIVE_DIR", "").strip()
    if gdrive_dir:
        target = Path(gdrive_dir) / "wytyczne"
        try:
            target.mkdir(parents=True, exist_ok=True)
            for f in files + ([one] if one not in files else []):
                shutil.copy2(f, target / _drive_name(f))
            lines.append(f"Dysk Google: {len(files)} plików → {target}")
        except OSError as exc:
            lines.append(f"Dysk Google: błąd kopiowania ({exc})")
    else:
        lines.append("Dysk Google: ustaw ANALYZER_GDRIVE_DIR w sniper/.env (np. G:\\Mój dysk\\program)")
    sent = await send_file(one, f"Pilot: {one.name}")
    lines.append(f"Na telefon: {one.name} ({'wysłany' if sent else 'nie wysłano'}) - kliknij załącznik powyżej")
    lines.append("W pliku: " + ", ".join(_drive_name(f) for f in files) + f" (najnowszy zmieniony {stamp})")
    return lines


def report_file(sniper_dir=None):
    """oceny.html Snipera: SNIPER_LOG_DIR albo SNIPER_DIR/sniper/logs."""
    log_dir = os.getenv("SNIPER_LOG_DIR", "").strip()
    sniper_dir = sniper_dir if sniper_dir is not None else os.getenv("SNIPER_DIR", "").strip()
    if not log_dir and sniper_dir:
        log_dir = str(Path(sniper_dir) / "sniper" / "logs")
    return Path(log_dir) / "oceny.html" if log_dir else None


async def export_report(send_file, gdrive_dir=None, sniper_dir=None):
    """Polecenie „oceny”: podgląd ocen AI Snipera (oceny.html) jako załącznik ntfy + kopia na Dysk Google."""
    import re
    import shutil

    path = report_file(sniper_dir)
    if path is None or not path.exists():
        return [f"Brak oceny.html ({path or 'ustaw SNIPER_DIR'}) - Sniper jeszcze nic nie ocenił powyżej "
                "SNIPER_AI_REPORT_ABOVE."]
    text = path.read_text(encoding="utf-8", errors="replace")
    cards = len(re.findall(r'<article class="card', text))
    deals = len(re.findall(r'<article class="card deal', text))
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
    lines = [f"oceny.html: {cards} ofert, w tym okazji {deals}; zmieniony {stamp}"]
    gdrive_dir = gdrive_dir if gdrive_dir is not None else os.getenv("ANALYZER_GDRIVE_DIR", "").strip()
    if gdrive_dir:
        try:
            target = Path(gdrive_dir) / "sniper"
            target.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target / path.name)
            lines.append(f"Dysk Google: {target / path.name}")
        except OSError as exc:
            lines.append(f"Dysk Google: błąd kopiowania ({exc})")
    sent = await send_file(path, f"Pilot: {path.name}")
    lines.append(f"Na telefon: {'wysłany' if sent else 'nie wysłano'} - otwórz załącznik w przeglądarce")
    return lines


async def listen(server, topic, token, on_message, since=None):
    """Strumień wiadomości z tematu ntfy (/json), ze wznawianiem po zerwaniu połączenia. Bezpośrednio, bez proxy.

    since - od kiedy: znacznik czasu uniksowego (domyślnie start pilota) albo ID ostatniej wiadomości (po zerwaniu
    połączenia - nic nie ginie). ntfy NIE przyjmuje „since=now” (400 Bad Request - u użytkownika 2026-10-25)."""
    import httpx

    since = since or str(int(time.time()))

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    wait = 5
    while True:
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(10.0, read=None)) as client:
                async with client.stream("GET", f"{server}/{topic}/json", params={"since": since},
                                         headers=headers) as response:
                    response.raise_for_status()
                    wait = 5
                    async for line in response.aiter_lines():
                        if not line.strip():
                            continue
                        event = json.loads(line)
                        if event.get("event") == "message":
                            since = event.get("id") or since
                            if is_own(event):
                                continue
                            await on_message(event.get("message") or "")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[PILOT] Połączenie z ntfy zerwane (%r) - ponawiam za %d s.", exc, wait)
            await asyncio.sleep(wait)
            wait = min(wait * 2, 300)


async def main(cfg):
    from . import notify

    topic = os.getenv("ANALYZER_CONTROL_TOPIC", "").strip()
    if not topic:
        raise SystemExit("Ustaw ANALYZER_CONTROL_TOPIC (długi, losowy) w sniper/.env - patrz PILOT.md")
    server = (os.getenv("SNIPER_NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
    token = (os.getenv("SNIPER_NTFY_TOKEN") or "").strip()
    pin = os.getenv("ANALYZER_CONTROL_PIN", "").strip()
    async def reply(title, lines, **kw):          # odpowiedzi pilota - w tym samym temacie, w którym piszesz polecenia
        return await notify.send(title, lines, topic_name=topic, **kw)

    async def send_file(path, title):
        return await notify.send_file(path, title, topic_name=topic)

    lock = PilotLock(Path(cfg.db_path).parent / "remote" / "pilot.lock")
    await lock.acquire(on_wait=lambda: log.info("[PILOT] Inna kopia pilota już działa - czekam w rezerwie "
                                                "(przejmę, gdy tamta się wyłączy)."))
    done = asyncio.Event()

    def restart(wanted):
        spawn_pilot(cfg, wanted)
        log.info("[PILOT] Nowy kod - uruchomiłem nową kopię pilota, kończę tę (programy: %s).", wanted)
        done.set()

    async def transfer(days):
        return await asyncio.to_thread(run_transfer, days)

    controller = Controller(default_programs(cfg), reply, guides_fn=lambda: export_guides(cfg, send_file),
                            report_fn=lambda: export_report(send_file), update_fn=lambda: update_repos(cfg),
                            transfer_fn=transfer, restart_fn=restart)
    autostart = [x.strip() for x in os.getenv("ANALYZER_CONTROL_AUTOSTART", "").split(",") if x.strip()]
    for name in dict.fromkeys(autostart + read_handoff(handoff_path(cfg))):
        if name in controller.programs:
            controller.start(controller.programs[name])
    await reply("Pilot: uruchomiony", controller.status_lines() + HELP)
    log.info("[PILOT] Nasłuchuję poleceń na temacie ntfy (z PIN-em: %s).", "tak" if pin else "nie")

    async def on_message(text):
        log.info("[PILOT] Polecenie: %s", text[:80])
        await controller.handle(text, pin)

    async def guard():
        while True:
            await asyncio.sleep(CHECK_EVERY_S)
            try:
                await controller.watchdog()
            except Exception:
                log.exception("[PILOT] Błąd strażnika.")

    tasks = [asyncio.ensure_future(listen(server, topic, token, on_message)), asyncio.ensure_future(guard()),
             asyncio.ensure_future(done.wait())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for program in controller.programs.values():
            if program.running():
                log.info("[PILOT] Zostawiam %s uruchomiony (PID %s).", program.name, program.proc.pid)
