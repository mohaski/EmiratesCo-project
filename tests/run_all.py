"""Every test of the project with one command - see "Before a deploy" in tests/README.md.

    tests/run_all.sh                      everything
    tests/run_all.sh suite_g2 test_undo   only the suites whose names contain these words
    LANES=2 tests/run_all.sh              fewer at a time, for a slower machine

Needs nothing running and touches nothing of yours. Suites run side by side in "lanes"; each
lane has its own throwaway Postgres server (only the table layout is copied, from the test
database), and for the browser suites its own backend and client, all on free ports.

A browser suite that fails is run once more on its own at the end: those suites wait fixed
times, so a busy machine can fail one for no real reason. Passing alone it counts as passed,
but is named in the summary - the same one turning up again and again is worth a look.
Server suites get no second chance.

Exit code: 0 all passed, 1 something failed, 2 the run could not start.
"""
import glob
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
SERVER, CLIENT, LOGS = os.path.join(ROOT, "server"), os.path.join(ROOT, "client"), os.path.join(TESTS, ".logs", "all")
DB = "emiratesco_edit_test"   # the only name the suites accept
NEEDS_PRODUCT_15 = {"test_cancel_refund_sync", "test_payment_credit_sync", "test_order_persistence", "test_price_fallback"}
# Longest first, so no lane is left finishing a long one alone. Only affects speed.
SLOW = ["test_shared_cut_edits", "test_provisional_worksheets", "test_glass_small_offcuts",
        "suite_windows", "suite_g7", "edit_session_suite", "suite_g6", "suite_g2", "suite", "suite_g4"]
SUITE_LIMIT = 900   # seconds before a hung suite is stopped and counted as failed


def stop(message):
    print(f"Can't start: {message}")
    sys.exit(2)


def postgres_bin():
    """The newest installed Postgres: an older pg_dump can't read a newer server."""
    if os.environ.get("PG_BIN"):
        return os.environ["PG_BIN"]
    folders = {os.path.dirname(shutil.which("initdb") or "")}
    for pattern in ("/Library/PostgreSQL/*/bin", "/opt/homebrew/opt/postgresql*/bin", "/usr/lib/postgresql/*/bin"):
        folders.update(glob.glob(pattern))
    found = []
    for d in folders:
        if d and all(os.path.exists(os.path.join(d, x)) for x in ("initdb", "pg_ctl", "pg_dump", "psql")):
            version = subprocess.run([os.path.join(d, "initdb"), "--version"], capture_output=True, text=True).stdout
            found.append(([int(n) for n in re.findall(r"\d+", version)[:2]], d))
    if not found:
        stop("Postgres' own programs (initdb, pg_ctl) were not found. Set PG_BIN to the folder they are in.")
    return max(found)[1]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def answers(url):
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


class Lane:
    def __init__(self, n, work, pg, layout):
        self.dir, self.pg, self.layout = os.path.join(work, f"lane{n}"), pg, layout
        self.data, self.procs = os.path.join(self.dir, "pg"), []
        self.db_port = free_port()
        self.env = {**os.environ, "DATABASE_URL": f"postgresql+psycopg2://postgres@127.0.0.1:{self.db_port}/{DB}",
                    "ALLOW_LIVE_TESTS": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        os.makedirs(self.dir)

    def _pg(self, program, *args):
        subprocess.run([os.path.join(self.pg, program), *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def _sql(self, db, *args):
        self._pg("psql", "-h", "127.0.0.1", "-p", str(self.db_port), "-U", "postgres", "-d", db, "-q", "-v", "ON_ERROR_STOP=1", *args)

    def start(self):
        self._pg("initdb", "-D", self.data, "-U", "postgres", "-A", "trust", "-E", "UTF8", "--no-sync")
        self._pg("pg_ctl", "-D", self.data, "-w", "-l", os.path.join(self.dir, "pg.log"), "-o",
                 f"-p {self.db_port} -c listen_addresses=127.0.0.1 -c unix_socket_directories= -c fsync=off", "start")
        self._sql("postgres", "-c", "CREATE DATABASE layout")
        self._sql("layout", "-f", self.layout)

    def start_app(self):
        """Backend and client for the browser suites, which name their addresses as :8010 and
        :5180 (also inside patterns) - so this lane gets a copy of them with its own ports."""
        api, web = free_port(), free_port()
        shutil.copytree(TESTS, os.path.join(self.dir, "tests"), ignore=shutil.ignore_patterns(".logs"))
        for f in glob.glob(os.path.join(self.dir, "tests", "e2e", "*.cjs")):
            with open(f, encoding="utf-8") as h:
                code = h.read()
            with open(f, "w", encoding="utf-8") as h:
                h.write(re.sub(r":8010\b", f":{api}", re.sub(r":5180\b", f":{web}", code)))
        os.symlink(SERVER, os.path.join(self.dir, "server"))
        os.symlink(CLIENT, os.path.join(self.dir, "client"))
        self._spawn("backend", [PY, "-m", "uvicorn", "main:app", "--port", str(api)], SERVER,
                    CORS_ORIGINS=f"http://localhost:{web}")
        self._spawn("client", ["node", os.path.join(TESTS, "lane_client.mjs"), CLIENT, str(web), os.path.join(self.dir, "vite")], CLIENT,
                    VITE_API_URL=f"http://localhost:{api}", VITE_WS_URL=f"ws://localhost:{api}/ws")
        for _ in range(240):
            if answers(f"http://localhost:{api}/health") and answers(f"http://localhost:{web}/"):
                return
            if any(p.poll() is not None for p in self.procs):
                break
            time.sleep(0.25)
        raise RuntimeError(f"the test backend or client did not start - see {LOGS}/{os.path.basename(self.dir)}_*.log")

    def _spawn(self, name, cmd, cwd, **env):
        log = open(os.path.join(LOGS, f"{os.path.basename(self.dir)}_{name}.log"), "w")
        self.procs.append(subprocess.Popen(cmd, cwd=cwd, env={**self.env, **env}, stdout=log, stderr=log, start_new_session=True))

    def seed(self, name):
        for script in ["seed_ui_test_db.py"] + (["fixture_product15.py"] if name in NEEDS_PRODUCT_15 else []):
            r = subprocess.run([PY, os.path.join(TESTS, script)], cwd=SERVER, env=self.env, capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError(f"{script} failed: {r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'no message'}")

    def run(self, path):
        """(exit code, seconds). Every suite starts from an empty copy of the tables plus the QA seed."""
        name, browser, t0 = name_of(path), path.endswith(".cjs"), time.time()
        if browser and not self.procs:
            self._new_db()
            self.start_app()
        elif not browser:
            self._new_db()   # a running backend holds the database open, so browser suites only re-seed
        self.seed(name)
        cmd = ["node", os.path.join(self.dir, "tests", "e2e", os.path.basename(path))] if browser else [PY, path]
        with open(os.path.join(LOGS, f"{name}.log"), "w") as log:
            try:
                code = subprocess.run(cmd, cwd=SERVER, env=self.env, stdout=log, stderr=log, timeout=SUITE_LIMIT).returncode
            except subprocess.TimeoutExpired:
                log.write(f"\nstopped: still running after {SUITE_LIMIT} s\n")
                code = "too slow"
        return code, time.time() - t0

    def _new_db(self):
        self._sql("postgres", "-c", f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)", "-c", f"CREATE DATABASE {DB} TEMPLATE layout")

    def close(self):
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                p.kill()
        if os.path.exists(os.path.join(self.data, "postmaster.pid")):
            subprocess.run([os.path.join(self.pg, "pg_ctl"), "-D", self.data, "-m", "immediate", "-w", "stop"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def name_of(path):
    return os.path.splitext(os.path.basename(path))[0]


def why(name):
    """The first few lines of a suite's log that say what went wrong."""
    with open(os.path.join(LOGS, f"{name}.log"), encoding="utf-8", errors="replace") as h:
        lines = [l.strip() for l in h if l.strip()]
    bad = [l for l in lines if re.search(r"\[FAIL\]|^FAIL\b|Error\b|^stopped:", l)] or lines[-3:]
    return "".join(f"\n        {l[:220]}" for l in bad[:4])


def main():
    words = sys.argv[1:]
    suites = (sorted(glob.glob(os.path.join(SERVER, "test_*.py"))) + sorted(glob.glob(os.path.join(TESTS, "service", "test_*.py")))
              + sorted(glob.glob(os.path.join(TESTS, "e2e", "*.cjs"))))
    if words:
        suites = [s for s in suites if any(w in name_of(s) for w in words)]
        if not suites:
            stop(f"no suite is called anything like {' or '.join(words)}")
    if not os.path.isdir(os.path.join(CLIENT, "node_modules")):
        stop("client/node_modules is missing - run `npm install` in client/ first")
    pg, failed, flaky, times = postgres_bin(), [], [], {}
    shutil.rmtree(LOGS, ignore_errors=True)
    os.makedirs(LOGS)
    started = time.time()
    if not words:
        r = subprocess.run(["npm", "test"], cwd=CLIENT, capture_output=True, text=True)
        with open(os.path.join(LOGS, "client_unit_tests.log"), "w") as h:
            h.write(r.stdout + r.stderr)
        print(f"{'ok  ' if r.returncode == 0 else 'FAIL'} client unit tests", flush=True)
        if r.returncode:
            failed.append("client_unit_tests")
        if not os.path.isdir(os.path.join(CLIENT, "dist")):   # two server suites check how the built app is served
            subprocess.run(["npm", "run", "build"], cwd=CLIENT, check=True, stdout=subprocess.DEVNULL)

    work = tempfile.mkdtemp(prefix="emco-tests-")
    # Starting the client's dev server rewrites this tracked file; it is put back at the end.
    worker = os.path.join(CLIENT, "dev-dist", "sw.js")
    worker_was = open(worker, "rb").read() if os.path.exists(worker) else None
    lanes, todo, lock = [], queue.Queue(), threading.Lock()
    # Server suites first: a lane's backend, once started, must not share a database with them.
    rank = {n: i for i, n in enumerate(SLOW)}
    suites.sort(key=lambda s: (s.endswith(".cjs"), rank.get(name_of(s), len(SLOW))))
    [todo.put(s) for s in suites]
    try:
        layout = os.path.join(work, "layout.sql")
        r = subprocess.run([os.path.join(pg, "pg_dump"), "--schema-only", "--no-owner", "--no-privileges", "-f", layout,
                            os.environ["DATABASE_URL"].replace("postgresql+psycopg2://", "postgresql://")], capture_output=True, text=True)
        if r.returncode:
            stop(f"couldn't read the table layout of {DB}: {r.stderr.strip()}")

        def one(lane, path, note=""):
            try:
                code, took = lane.run(path)
            except (RuntimeError, subprocess.CalledProcessError) as e:
                err = (getattr(e, "stderr", None) or b"").decode(errors="replace")
                with open(os.path.join(LOGS, f"{name_of(path)}.log"), "a") as h:
                    h.write(f"\nError: {e} {err}\n")
                code, took = "not run", 0
            with lock:
                times[name_of(path)] = took
                print(f"{'ok  ' if code == 0 else 'FAIL'} {name_of(path)} {took:.0f}s{note}"
                      + ("" if code == 0 else why(name_of(path))), flush=True)
            return code == 0

        def work_through(lane):
            while True:
                try:
                    path = todo.get_nowait()
                except queue.Empty:
                    return
                if not one(lane, path):
                    with lock:
                        failed.append(path)

        count = min(int(os.environ.get("LANES", max(1, (os.cpu_count() or 2) // 2))), len(suites))
        lanes.extend(Lane(i + 1, work, pg, layout) for i in range(count))
        for lane in lanes:
            lane.start()
        print(f"{len(suites)} suites, {count} at a time. Logs: {os.path.relpath(LOGS, ROOT)}/\n", flush=True)
        threads = [threading.Thread(target=work_through, args=(lane,), daemon=True) for lane in lanes]
        [t.start() for t in threads]
        [t.join() for t in threads]

        again = [p for p in failed if p.endswith(".cjs")]
        if again:
            print("\nOnce more, one at a time:", flush=True)
            lane = next((l for l in lanes if l.procs), lanes[0])
            for path in again:
                shutil.copy(os.path.join(LOGS, f"{name_of(path)}.log"), os.path.join(LOGS, f"{name_of(path)}.first.log"))
                if one(lane, path):
                    failed.remove(path)
                    flaky.append(name_of(path))
    finally:
        for lane in lanes:
            lane.close()
        if worker_was is not None:
            with open(worker, "wb") as h:
                h.write(worker_was)
        shutil.rmtree(work, ignore_errors=True)

    mins, secs = divmod(round(time.time() - started), 60)
    print(f"\n{len(suites) + (not words)} suites in {mins} min {secs:02d} s")
    if flaky:
        print(f"Failed the first time, passed alone: {', '.join(flaky)} (see the .first.log)")
    if failed:
        print(f"FAILED: {', '.join(sorted(name_of(f) for f in failed))}")
        return 1
    print("ALL PASSED" if not words else "PASSED (only the suites you named)")
    return 0


PY = sys.executable
if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))   # so the clean-up below `finally` runs
    sys.exit(main())
