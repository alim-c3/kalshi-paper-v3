#!/usr/bin/env python3
"""GitHub Actions orchestration for paper-only Kalshi cycles. No strategy logic."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path.cwd()
REPO = os.environ.get("GITHUB_REPOSITORY", "alim-c3/kalshi-paper-v3")
API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
LOOP = "kalshi-v3-loop.yml"
TRIGGER = "kalshi-v3-cron.yml"
RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
ACTIVE = ("in_progress", "queued", "pending", "waiting", "requested")
INTERVAL = 300
CYCLE_TIMEOUT = 420
DEFAULT_MINUTES = 340
ARCHIVE_CONFIG = json.loads((ROOT / "paper" / "portfolio_archive.json").read_text())
LEGACY_ACCOUNTS = ["v3_revised", "v3_favorites", "v3_underdog_weather", "computer_one", "computer_two"]
ACCOUNTS = [a for a in LEGACY_ACCOUNTS if a not in ARCHIVE_CONFIG["archived"]] + [
    a for a in ["favorites_big_bets", "v5_weather_no",
                "v5_spreads_hold", "computer_three"]
    if a not in ARCHIVE_CONFIG["archived"]
]
PERSIST = ACCOUNTS + ["v5_cross"]
TMP = Path(os.environ.get("RUNNER_TEMP", "/tmp"))
STAGE = TMP / "v3_state_stage"
WT = TMP / "v3_wt"
CHAIN_MARK = TMP / "kalshi-loop-chained"
child = None
deadline = None


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    print(f"{utc()} {msg}", flush=True)


def api(method, path, data=None, retries=3):
    body = None if data is None else json.dumps(data).encode()
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(
            f"{API}/repos/{REPO}{path}", data=body, method=method,
            headers={
                "Authorization": "Bearer " + os.environ["GH_TOKEN"],
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "kalshi-paper-orchestrator",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            last = RuntimeError(f"GitHub {method} {path}: HTTP {e.code} {detail}")
            if e.code in (400, 401, 403, 404, 422):
                raise last
            # A dispatch may have succeeded despite a server error; caller checks.
            if method == "POST":
                raise last
        except Exception as e:
            last = e
            if method == "POST":
                raise
        if attempt + 1 < retries:
            time.sleep(3 * (attempt + 1))
    raise last


def active_runs(workflow):
    found = {}
    for status in ACTIVE:
        d = api("GET", f"/actions/workflows/{workflow}/runs?status={status}&per_page=100")
        for r in d.get("workflow_runs", []):
            found[r["id"]] = r
    return sorted(found.values(), key=lambda r: r["id"])


def other_loops():
    return [r for r in active_runs(LOOP) if str(r["id"]) != RUN_ID]


def dispatch_loop(inputs=None):
    payload = {"ref": "main"}
    if inputs:
        payload["inputs"] = inputs
    api("POST", f"/actions/workflows/{LOOP}/dispatches", payload, retries=1)
    log(f"DISPATCHED {LOOP} inputs={json.dumps(inputs or {})}")


def kill_child():
    global child
    if child is not None:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # Kill any descendants left in the same process group.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        child = None


def on_signal(signum, frame):
    kill_child()
    raise SystemExit(128 + signum)


def run(args, cwd=None, capture=False, check=True, limit=60):
    global child
    timeout = limit
    if deadline is not None:
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TimeoutError("cycle exceeded its time limit")
        timeout = min(timeout, remaining)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONUNBUFFERED"] = "1"
    is_git = args[0] == "git"
    # The runner needs GIST_TOKEN; do not pass workflow credentials to trading code.
    if not is_git:
        env.pop("GH_TOKEN", None)
    if not (len(args) > 2 and args[1:3] == ["-m", "paper.v3_runner"]):
        env.pop("GIST_TOKEN", None)
    child = subprocess.Popen(
        args, cwd=str(cwd or ROOT), env=env, text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        start_new_session=True,
    )
    try:
        out, _ = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_child()
        raise TimeoutError(f"timed out after {timeout:.0f}s: {' '.join(args[:4])}")
    rc = child.returncode
    # Clean up descendants in the process group, if any.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child = None
    if check and rc:
        if capture and out:
            print(out, end="", flush=True)
        raise RuntimeError(f"command failed ({rc}): {' '.join(args[:6])}")
    return rc, (out or "").strip()


def git(*args, **kw):
    return run(["git", *args], **kw)


def cleanup():
    subprocess.run(["git", "worktree", "remove", "--force", str(WT)], cwd=ROOT,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    shutil.rmtree(WT, ignore_errors=True)
    shutil.rmtree(STAGE, ignore_errors=True)
    subprocess.run(["git", "worktree", "prune"], cwd=ROOT, timeout=30, check=False)


def fetch_state(depth=1):
    git("fetch", "--force", "--depth", str(depth), "origin",
        "+refs/heads/v3-state:refs/remotes/origin/v3-state")


def restore():
    cleanup()
    git("reset", "--hard", "HEAD")
    git("clean", "-fdx")
    fetch_state()
    archive = TMP / "kalshi-state.tar"
    try:
        git("archive", "--format=tar", "-o", str(archive), "origin/v3-state")
        run(["tar", "-xf", str(archive), "-C", str(ROOT)])
    finally:
        archive.unlink(missing_ok=True)


RETAINED = []


def active_accounts():
    accounts = list(ACCOUNTS) + [a for a in RETAINED if a not in ACCOUNTS]
    for name in LEGACY_ACCOUNTS + ["v5_weather_no"]:
        if name not in ARCHIVE_CONFIG["archived"]:
            continue
        path = ROOT / "live" / name / "state" / "portfolio.json"
        if path.exists():
            st = json.loads(path.read_text())
            if st["positions"] or st["open_orders"]:
                accounts.append(name)
    return accounts


def persist(number, started, requests, verification, locked):
    (STAGE / "live").mkdir(parents=True)
    jan2 = ROOT / "reports" / "archive_jan2"
    persist_accounts = list(active_accounts())
    for name in ("computer_two", "v5_weather_no"):
        if name not in ARCHIVE_CONFIG["archived"]:
            continue
        live = ROOT / "live" / name / "state" / "portfolio.json"
        final = jan2 / name / "state" / "portfolio.json"
        persist_accounts = [a for a in persist_accounts if a != name]
        if live.is_file():
            if not final.is_file() or live.read_bytes() != final.read_bytes():
                persist_accounts.append(name)
        elif not final.is_file():
            raise RuntimeError(f"{name}: cannot persist; state and final archive are missing")
    for d in persist_accounts + ["v5_cross"]:
        src = ROOT / "live" / d
        if src.is_dir():
            dst = STAGE / "live" / d
            shutil.copytree(src, dst, symlinks=True)
            (dst / "STOP").unlink(missing_ok=True)
            (dst / "state" / "supervisor.pid").unlink(missing_ok=True)
            shutil.rmtree(dst / "logs", ignore_errors=True)
            shutil.rmtree(dst / "state" / "nba_cache", ignore_errors=True)
    if (ROOT / "live_snapshot_v3.json").is_file():
        shutil.copy2(ROOT / "live_snapshot_v3.json", STAGE / "live_snapshot_v3.json")
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    from paper.jan2_migration import ARCHIVES
    for rel in ARCHIVES:
        src = ROOT / rel
        if not src.is_dir():
            raise RuntimeError(f"required archive missing: {rel}")
        shutil.copytree(src, STAGE / rel, symlinks=True)
    if jan2.is_dir():
        shutil.copytree(jan2, STAGE / "reports" / "archive_jan2", symlinks=True)
    from paper.computer_three_reset import RESET_ARCHIVE as C3_ARCHIVE, RESET_ID as C3_RESET_ID
    c3_archive = ROOT / C3_ARCHIVE
    c3_state = ROOT / "live" / "computer_three" / "state" / "portfolio.json"
    if c3_archive.is_dir():
        shutil.copytree(c3_archive, STAGE / C3_ARCHIVE, symlinks=True)
    elif c3_state.is_file() and json.loads(c3_state.read_text()).get("reset_id") == C3_RESET_ID:
        raise RuntimeError("required computer_three reset archive missing")
    whitelist = ROOT / "research/v5_calibration/whitelist.json"
    if whitelist.is_file():
        (STAGE / "research/v5_calibration").mkdir(parents=True, exist_ok=True)
        shutil.copy2(whitelist, STAGE / "research/v5_calibration/whitelist.json")

    git("worktree", "add", "--detach", str(WT), "origin/v3-state")

    def wgit(*args, **kw):
        return git(*args, cwd=WT, **kw)

    shutil.rmtree(WT / "live", ignore_errors=True)
    (WT / "live_snapshot_v3.json").unlink(missing_ok=True)
    for p in STAGE.iterdir():
        dst = WT / p.name
        if p.is_dir():
            shutil.copytree(p, dst, dirs_exist_ok=True, symlinks=True)
        else:
            shutil.copy2(p, dst)

    wgit("config", "user.name", "kalshi-v3-bot")
    wgit("config", "user.email", "bot@users.noreply.github.com")
    wgit("add", "-A")
    wgit("add", "-f", "--", *ARCHIVES)
    if c3_archive.is_dir():
        wgit("add", "-f", "--", C3_ARCHIVE)
    if jan2.is_dir():
        wgit("add", "-f", "--", "reports/archive_jan2")
    changed = wgit("diff", "--cached", "--quiet", check=False)[0] != 0
    message = (
        f"v3 state {utc()}\n\n"
        f"loop_run={RUN_ID} cycle={number} started={started}\n"
        f"verify {json.dumps(verification, sort_keys=True)}\n"
        f"computer_one_lock={locked}\n"
        f"manual_requests={','.join(requests)}\n"
    )
    if not changed and not requests:
        log("STATE unchanged; remote v3-state already current")
        return

    wgit("commit", "--allow-empty", "-m", message)
    last = None
    for attempt in range(1, 6):
        rc, out = wgit("push", "origin", "HEAD:refs/heads/v3-state", check=False)
        if rc == 0:
            _, sha = wgit("rev-parse", "HEAD", capture=True)
            log(f"STATE persisted v3-state {sha}")
            return
        last = out
        log(f"WARNING push failed attempt={attempt}: {out}")
        time.sleep(min(3 * attempt, 10))
        fetch_state(depth=20)
        rc, _ = wgit("merge-base", "--is-ancestor", "HEAD", "origin/v3-state", check=False)
        if rc == 0:
            _, sha = wgit("rev-parse", "HEAD", capture=True)
            log(f"STATE persisted v3-state {sha}")
            return
        rc, out = wgit("rebase", "origin/v3-state", check=False)
        if rc:
            wgit("rebase", "--abort", check=False)
            raise RuntimeError(f"state rebase conflicted; remote state left unchanged: {out}")
    raise RuntimeError(f"could not push v3-state after retries: {last}")


def cycle(number, requests, hard_end):
    global deadline
    started = utc()
    deadline = min(time.time() + CYCLE_TIMEOUT, hard_end)
    log(f"CYCLE {number} START run={RUN_ID} manual_requests={','.join(requests) or '-'}")
    try:
        restore()
        run([sys.executable, "-c", "from paper.portfolio_archive import restore_reopened; restore_reopened()"])
        RETAINED.clear()
        retained = [a for a in active_accounts() if a in ARCHIVE_CONFIG["archived"]]
        RETAINED.extend(retained)
        # Check the lock before trading as well as before persisting.
        run([sys.executable, "scripts/check_computer_one_lock.py"], capture=False)
        run([sys.executable, "-m", "paper.jan2_migration"])
        run([sys.executable, "-m", "paper.computer_three_reset"])
        run([sys.executable, "scripts/check_computer_one_lock.py"], capture=False)
        run([sys.executable, "-m", "paper.v3_runner", "--once",
             "--until", "2026-12-29T09:00:00-05:00",
             "--gist-id", "ff3e5f7bcbb392cc39b25a2c74dac305"], limit=CYCLE_TIMEOUT)
        # Include fallback settle-only accounts even if they finished settling this cycle.
        check_accounts = ACCOUNTS + [a for a in retained if a not in ACCOUNTS]
        _, out = run([sys.executable, "verify.py", *check_accounts], capture=True)
        print(out, flush=True)
        verification = json.loads(out.splitlines()[-1])
        if verification.get("mismatch") != 0 or verification.get("missing") != 0:
            raise RuntimeError("trade proof verification failed")
        _, lockout = run([sys.executable, "scripts/check_computer_one_lock.py"], capture=True)
        print(lockout, flush=True)
        persist(number, started, requests, verification, "OK")
        log(f"CYCLE {number} OK started={started}")
        return True
    except Exception as e:
        log(f"::warning::CYCLE {number} FAILED: {e}; discarding unsaved changes and continuing")
        return False
    finally:
        deadline = None
        RETAINED.clear()
        try:
            cleanup()
        except Exception as e:
            log(f"WARNING cleanup failed: {e}")


def acknowledged_in_state():
    try:
        _, out = git("log", "-20", "--format=%B", "origin/v3-state", capture=True)
    except Exception:
        return set()
    result = set()
    for line in out.splitlines():
        if line.startswith("manual_requests="):
            result.update(x for x in line.split("=", 1)[1].split(",") if x)
    return result


def manual_requests(handled):
    try:
        d = api("GET", f"/actions/workflows/{TRIGGER}/runs?event=workflow_dispatch&per_page=30")
    except Exception as e:
        log(f"WARNING could not check manual requests: {e}")
        return []
    result = []
    for r in d.get("workflow_runs", []):
        rid = str(r["id"])
        if (r.get("status") in ACTIVE and r.get("display_title") == "kalshi-manual"
                and rid not in handled):
            result.append(rid)
    return sorted(result, key=int)


def main_changed():
    try:
        _, out = git("ls-remote", "origin", "refs/heads/main", capture=True, limit=30)
        remote = out.split()[0] if out else ""
        _, local = git("rev-parse", "HEAD", capture=True)
        return bool(remote and remote != local)
    except Exception as e:
        log(f"WARNING could not check main for updates: {e}")
        return False


def output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{name}={value}\n")


def gate():
    parent = os.environ.get("PARENT_RUN_ID", "").strip()
    others = other_loops()
    if parent:
        proceed = True
    else:
        older = [r for r in others if r["id"] < int(RUN_ID)]
        proceed = not older
    log(f"GATE proceed={str(proceed).lower()} parent={parent or '-'} other_loops="
        + ",".join(str(r["id"]) for r in others))
    output("proceed", str(proceed).lower())


def loop():
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    begin = float(os.environ.get("LOOP_JOB_STARTED") or time.time())
    try:
        minutes = float(os.environ.get("LOOP_MINUTES") or DEFAULT_MINUTES)
    except ValueError:
        minutes = DEFAULT_MINUTES
    minutes = max(1, min(minutes, DEFAULT_MINUTES))
    try:
        max_cycles = max(0, int(os.environ.get("LOOP_MAX_CYCLES") or 0))
    except ValueError:
        max_cycles = 0
    end = begin + minutes * 60
    # Leave time for the final chaining step before the 355-minute job timeout.
    hard_end = begin + 350 * 60

    # Migration guard: wait for any legacy writer that started before this deployment.
    # New trigger runs never write state; legacy runs share the same concurrency group.

    handled = set()
    try:
        fetch_state(depth=20)
        handled.update(acknowledged_in_state())
    except Exception as e:
        log(f"WARNING initial state fetch failed: {e}")

    number = 0
    failures = 0
    wait_first = os.environ.get("WAIT_FOR_MARK", "").lower() == "true"
    log(f"LOOP START run={RUN_ID} duration={minutes:g}m max_cycles={max_cycles}")
    next_at = ((int(time.time()) // INTERVAL) + 1) * INTERVAL if wait_first else time.time()

    while True:
        if next_at >= end:
            log("LOOP duration reached")
            break
        requests = []
        last_poll = 0
        while time.time() < next_at:
            now = time.time()
            if now - last_poll >= 20:
                requests = manual_requests(handled)
                last_poll = now
                if requests:
                    log("Manual request received: " + ",".join(requests))
                    break
            time.sleep(max(0, min(5, next_at - time.time())))
        if time.time() >= end:
            log("LOOP duration reached")
            break
        if time.time() + 30 >= hard_end:
            break
        requests = sorted(set(requests + manual_requests(handled)), key=int)
        number += 1
        ok = cycle(number, requests, hard_end)
        handled.update(requests)
        failures = failures + 1 if not ok else 0
        if max_cycles and number >= max_cycles:
            log("LOOP test cycle limit reached")
            break
        if main_changed():
            log("main changed; handing off to a fresh loop with updated code")
            break
        if failures >= 3:
            log("Three consecutive cycles failed; handing off to a fresh runner")
            # Avoid a rapid restart storm during an external outage.
            time.sleep(30)
            break
        next_at = ((int(time.time()) // INTERVAL) + 1) * INTERVAL
        # If an extra manual cycle finished just before a boundary, coalesce with
        # the upcoming boundary only when... keep regular five-minute marks.
        log("SLEEP until " + datetime.fromtimestamp(next_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    log(f"LOOP END cycles={number}")


def chain():
    others_before = set()
    for attempt in range(1, 6):
        try:
            if attempt > 1:
                others = other_loops()
                newer = [r for r in others if str(r["id"]) != RUN_ID and (
                    r["id"] > int(RUN_ID) if RUN_ID.isdigit() else True)]
                if newer and any(r["id"] not in others_before for r in newer):
                    log("Successor loop already exists")
                    CHAIN_MARK.touch()
                    return
            others_before = {r["id"] for r in other_loops()}
            dispatch_loop({"parent_run_id": RUN_ID, "wait_for_mark": "true"})
            CHAIN_MARK.touch()
            return
        except Exception as e:
            log(f"WARNING chaining attempt {attempt} failed: {e}")
            time.sleep(5 * attempt)
    raise SystemExit("Could not dispatch successor loop")


def request_status(rid):
    d = api("GET", "/commits?sha=v3-state&per_page=15")
    for c in d:
        msg = c["commit"]["message"]
        for line in msg.splitlines():
            if line.startswith("manual_requests="):
                if rid in line.split("=", 1)[1].split(","):
                    return c["sha"]
    return None


def trigger():
    manual = (os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
              and os.environ.get("TRIGGER_SOURCE", "") != "backup")
    loops = active_runs(LOOP)
    started = False
    if loops:
        log("Loop already active: " + ",".join(str(r["id"]) for r in loops))
    else:
        # A legacy single-shot run may still hold the writer concurrency group
        # during rollout. The new loop uses that same group and waits for it.
        dispatch_loop()
        started = True

    if not manual:
        log("SKIP: loop active" if loops else "Started loop")
        return

    log(f"Waiting for loop to execute manual request {RUN_ID}")
    stop = time.time() + 12 * 60
    polls = 0
    missing = 0
    while time.time() < stop:
        time.sleep(10)
        polls += 1
        try:
            sha = request_status(RUN_ID)
            if sha:
                log(f"Manual request completed; v3-state {sha}")
                return
            if polls % 6 == 0:
                loops = active_runs(LOOP)
                if not loops:
                    missing += 1
                    if missing >= 2 and not started:
                        dispatch_loop()
                        started = True
                else:
                    missing = 0
        except Exception as e:
            log(f"WARNING checking manual request: {e}")
    raise SystemExit("Manual request was not completed within 12 minutes; check the loop logs")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    {"gate": gate, "loop": loop, "chain": chain, "trigger": trigger}[mode]()
