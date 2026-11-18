"""Background jobs driven by the heightmap-30m engine CLI (terrainhub.py).

Two kinds of elevation job, one per app (both share this runner):
- data-platform: DOWNLOAD jobs, steps ``fetch`` (terrainhub fetch) ->
  ``handoff`` (ask the engine to build the area; if the engine is not running
  the area stays ``downloaded`` and the engine builds it when it starts);
- engine: BUILD jobs, steps ``check`` (terrainhub sources: offline check that
  the DEMs are on the volume - the engine never downloads) -> ``build`` ->
  ``verify`` -> ``publish`` (LERC-only rebuilds: check -> build).
The runner records step / elapsed / log / result for the UIs.

Restart safety:
- every job record (without its log) is persisted as DATA_ROOT/jobs/<id>.json on
  each state transition (atomic tmp + os.replace); the full log is streamed to
  DATA_ROOT/jobs/<id>.log and only a bounded tail is kept in memory;
- at import the history is reloaded; jobs that were running/queued become
  ``interrupted`` and saved areas stuck in ``building`` are marked the same;
- the engine runs in its own process group so cancel/shutdown can terminate
  the whole tree; DATA_ROOT/.job.lock records the engine PID so a restarted API
  refuses to start a second engine while an orphan from the previous run lives.
"""

from __future__ import annotations

import atexit
import itertools
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import catalog, settings
from .config import (  # noqa: F401  (re-exported)
    DEM_ROOT,
    ENGINE_ROOT,
    JOB_LOCK_PATH,
    JOBS_ROOT,
    TILE_ROOT,
    engine_python,
)

log = logging.getLogger(__name__)

# Engine build: `check` = offline source check (terrainhub sources), never a download.
STEPS = ("check", "build", "verify", "publish")
BUILD_STEPS = STEPS
# Rebuild only an area's ArcGIS LERC service: verify/publish work on the shared
# Terrarium set, which a LERC-only build does not touch.
LERC_ONLY_STEPS = ("check", "build")
# Data-platform download: fetch the source DEMs, then hand the area to the engine.
DOWNLOAD_STEPS = ("fetch", "handoff")
# terrainhub sub-command per job step
_ENGINE_CMD = {"check": "sources"}
HISTORY_LIMIT = 20
LOG_TAIL_LIMIT = 5000          # lines kept in memory per job (full log is on disk)
DEFAULT_TAIL = 200
TERM_GRACE_S = 10.0            # SIGTERM -> SIGKILL grace for the engine group
SHUTDOWN_GRACE_S = 5.0         # shorter: docker stop SIGKILLs after 10 s
IDLE_TIMEOUT_S = float(os.environ.get("GIS_JOB_IDLE_TIMEOUT_S", "1800"))  # no-output watchdog


def idle_timeout_s() -> float:
    """Settings page value, else GIS_JOB_IDLE_TIMEOUT_S / 1800 (live)."""
    return float(settings.saved_or("jobIdleTimeoutS", IDLE_TIMEOUT_S))
PROVIDER_CACHE_TTL_S = 300.0
STATES = ("queued", "running", "done", "error", "cancelled", "interrupted")
ACTIVE_STATES = ("queued", "running")
INTERRUPTED_MSG = "interrupted by server restart - start the same area again to resume (built tiles are kept)"
CANCELLED_MSG = "cancelled by user"

SOURCE_TILES_RE = re.compile(r"Done: (\d+) tile")
TILES_RE = re.compile(r"WROTE (\d+) tiles")
LERC_TILES_RE = re.compile(r"WROTE (\d+) LERC tiles")
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_LOCK = threading.Lock()
_PERSIST_LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_ORDER: list[str] = []
_CURRENT_ID: str | None = None
_PROVIDER_CACHE: dict[str, tuple[bool, str]] | None = None
_PROVIDER_CACHE_T: float = 0.0


class JobRunningError(RuntimeError):
    """Raised when a job is requested while another one is still running."""


class JobNotRunningError(RuntimeError):
    """Raised when cancelling a job that is not running."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_command(step: str, bbox, provider: str, minzoom: int, maxzoom: int, name: str) -> list[str]:
    # `--data` and `--root` pin every engine step to the platform's data root, so
    # fetch writes sources to data/dem/ and build/verify read+write data/tiles/.
    # Without them the engine falls back to its own ./data and ./public.
    return [
        str(engine_python()),
        str(ENGINE_ROOT / "terrainhub.py"),
        _ENGINE_CMD.get(step, step),
        "--bbox", *map(str, bbox),
        "--provider", provider,
        "--minzoom", str(minzoom),
        "--maxzoom", str(maxzoom),
        "--name", name,
        "--data", str(DEM_ROOT),
        "--root", str(TILE_ROOT),
    ]


# ---- providers ----------------------------------------------------------------

def probe_providers() -> dict[str, tuple[bool, str]]:
    """Availability of each DEM provider on this engine install.

    Cached (failures included) for PROVIDER_CACHE_TTL_S so requests never
    re-spawn the engine python; a probe that times out or cannot start reports
    the provider unavailable with the reason instead of raising.
    """
    global _PROVIDER_CACHE, _PROVIDER_CACHE_T
    with _PROBE_LOCK:
        if _PROVIDER_CACHE is not None and time.monotonic() - _PROVIDER_CACHE_T < PROVIDER_CACHE_TTL_S:
            return _PROVIDER_CACHE
        engine_ok = (ENGINE_ROOT / "terrainhub.py").is_file()
        copernicus = (engine_ok, "" if engine_ok else f"engine not found at {ENGINE_ROOT}")
        if engine_ok:
            try:
                probe = subprocess.run(
                    [str(engine_python()), "-c", "import remotezip, requests"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if probe.returncode == 0:
                    fabdem = (True, "")
                else:
                    fabdem = (False, "remotezip/requests not installed in engine python")
            except subprocess.TimeoutExpired:
                fabdem = (False, "engine python probe timed out")
            except OSError as exc:
                fabdem = (False, f"engine python could not be started: {exc}")
        else:
            fabdem = (False, "engine not found")
        _PROVIDER_CACHE = {"copernicus": copernicus, "fabdem": fabdem}
        _PROVIDER_CACHE_T = time.monotonic()
        return _PROVIDER_CACHE


# ---- snapshots + persistence --------------------------------------------------

_PERSISTED_PRIVATE = ("_t0", "_finished_t", "_log_total")


def _clamp_tail(tail: int | None) -> int:
    if tail is None:
        return LOG_TAIL_LIMIT
    return max(0, min(int(tail), LOG_TAIL_LIMIT))


def _snapshot(job: dict[str, Any], tail: int | None = DEFAULT_TAIL, include_log: bool = True) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_") and k != "log"}
    out["steps"] = [dict(step) for step in job["steps"]]
    if isinstance(out.get("result"), dict):
        out["result"] = dict(out["result"])
    lines = job["log"]
    if include_log:
        n = _clamp_tail(tail)
        out["log"] = list(itertools.islice(lines, max(0, len(lines) - n), None)) if n else []
    out["log_total"] = job.get("_log_total", len(lines))
    t0 = job.get("_t0")
    finished = job.get("_finished_t")
    out["elapsed"] = round((finished if finished is not None else time.time()) - t0, 3) if t0 else 0.0
    return out


def _record(job: dict[str, Any]) -> dict[str, Any]:
    rec = {k: v for k, v in job.items() if not k.startswith("_") and k != "log"}
    rec["steps"] = [dict(step) for step in job["steps"]]
    for key in _PERSISTED_PRIVATE:
        rec[key] = job.get(key)
    return rec


def _job_file(job_id: str, suffix: str) -> Path:
    return JOBS_ROOT / f"{job_id}{suffix}"


def _persist(job: dict[str, Any]) -> None:
    """Atomically write the job record (no log) to DATA_ROOT/jobs/<id>.json."""
    with _PERSIST_LOCK:
        with _LOCK:
            rec = _record(job)
        path = _job_file(rec["id"], ".json")
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(rec, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError):
            log.exception("could not persist job %s", rec["id"])
            try:
                tmp.unlink()
            except OSError:
                pass


def _forget(job_id: str) -> None:
    for suffix in (".json", ".log"):
        try:
            _job_file(job_id, suffix).unlink()
        except OSError:
            pass


def _append_log(job: dict[str, Any], line: str) -> None:
    with _LOCK:
        job["log"].append(line)
        job["_log_total"] = job.get("_log_total", 0) + 1
        job["_last_output"] = time.monotonic()
        fh = job.get("_log_fh")
        if fh is not None:
            try:
                fh.write(line + "\n")
            except (OSError, ValueError):
                pass


def _open_log(job: dict[str, Any]) -> None:
    try:
        JOBS_ROOT.mkdir(parents=True, exist_ok=True)
        fh = open(_job_file(job["id"], ".log"), "a", encoding="utf-8", buffering=1)
    except OSError:
        log.exception("could not open log file for job %s", job["id"])
        fh = None
    with _LOCK:
        job["_log_fh"] = fh


def _close_log(job: dict[str, Any]) -> None:
    with _LOCK:
        fh = job.pop("_log_fh", None)
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass


def _register(job: dict[str, Any]) -> None:
    """Add a job to the in-memory registry (caller holds _LOCK)."""
    _JOBS[job["id"]] = job
    _ORDER.append(job["id"])
    while len(_ORDER) > HISTORY_LIMIT:
        old = _ORDER.pop(0)
        _JOBS.pop(old, None)
        _forget(old)


def _new_job(kind: str, name: str, provider: str, bbox, minzoom: int, maxzoom: int,
             area_id: str | None, steps: tuple[str, ...]) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "name": name,
        "provider": provider,
        "bbox": list(bbox),
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "areaId": area_id,
        "state": "running",
        "step": steps[0],
        "steps": [{"name": step, "state": "pending", "returncode": None} for step in steps],
        "started": _now(),
        "finished": None,
        "log": deque(maxlen=LOG_TAIL_LIMIT),
        "result": None,
        "error": None,
        "warning": None,
        "_t0": time.time(),
        "_finished_t": None,
        "_log_total": 0,
        "_last_output": time.monotonic(),
        "_abort": None,
        "_proc": None,
        "_stop": threading.Event(),
    }


# ---- process group + lock file ------------------------------------------------

def _popen_group_kwargs() -> dict[str, Any]:
    if os.name == "posix":
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}


def _signal_group(proc: subprocess.Popen, hard: bool) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL if hard else signal.SIGTERM)
        elif hard:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=30)
            proc.kill()
        else:
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
    except (OSError, subprocess.SubprocessError):
        pass


def _terminate_group(proc: subprocess.Popen, grace: float = TERM_GRACE_S) -> None:
    """SIGTERM the engine's process group, SIGKILL it after `grace` seconds."""
    if proc.poll() is None:
        _signal_group(proc, hard=False)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            _signal_group(proc, hard=True)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.error("engine process %s did not exit after SIGKILL", proc.pid)
    if os.name == "posix":
        # Pool workers share the group and may outlive the leader.
        _signal_group(proc, hard=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    # Windows: os.kill(pid, 0) would TerminateProcess - query the exit code instead.
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel32.GetLastError() == 5  # access denied -> exists
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False


def _is_engine_process(pid: int) -> bool:
    """Guard against PID reuse (e.g. a fresh container): the PID must be terrainhub."""
    if not Path("/proc").is_dir():
        return True
    try:
        if Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] == "Z":
            return False  # zombie: exited, waiting to be reaped
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        return any(arg.endswith(b"terrainhub.py") for arg in argv)
    except (OSError, IndexError):
        return False


def _write_lock(pid: int, job_id: str, step: str) -> None:
    info = {"pid": pid, "jobId": job_id, "step": step, "apiPid": os.getpid(), "started": _now()}
    tmp = JOB_LOCK_PATH.with_name(f"{JOB_LOCK_PATH.name}.{uuid.uuid4().hex}.tmp")
    try:
        JOB_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.replace(tmp, JOB_LOCK_PATH)
    except OSError:
        log.exception("could not write job lock %s", JOB_LOCK_PATH)


def _remove_lock(job_id: str | None = None) -> None:
    try:
        if job_id is not None:
            info = json.loads(JOB_LOCK_PATH.read_text(encoding="utf-8"))
            if info.get("jobId") != job_id:
                return
        JOB_LOCK_PATH.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def orphan_engine_pid() -> int | None:
    """PID of a live engine started by a previous API process, else None.

    A stale lock (dead PID, PID reused by another program, unreadable) is removed.
    """
    try:
        info = json.loads(JOB_LOCK_PATH.read_text(encoding="utf-8"))
        pid = int(info.get("pid", 0))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, AttributeError):
        pid = 0
    with _LOCK:
        own = {job["_proc"].pid for job in _JOBS.values() if job.get("_proc") is not None}
    if pid and pid in own:
        return None
    if pid and _pid_alive(pid) and _is_engine_process(pid):
        return pid
    _remove_lock()
    return None


def _check_can_start() -> None:
    """Caller holds _LOCK."""
    if _CURRENT_ID is not None and _JOBS.get(_CURRENT_ID, {}).get("state") in ACTIVE_STATES:
        raise JobRunningError(f"a job is already running ({_JOBS[_CURRENT_ID].get('name')}, "
                              f"step {_JOBS[_CURRENT_ID].get('step')})")


def _check_no_orphan() -> None:
    pid = orphan_engine_pid()
    if pid is not None:
        raise JobRunningError(
            f"an engine process from a previous server run is still running (PID {pid}, "
            f"lock file {JOB_LOCK_PATH}); wait for it to finish or stop it, then start the job again"
        )


# ---- elevation jobs -----------------------------------------------------------

def start_job(
    name: str,
    bbox: list[float],
    provider: str = "copernicus",
    minzoom: int = 0,
    maxzoom: int = 13,
    save_area: bool = True,
    lerc_only: bool = False,
    origin: str = "user",
) -> dict[str, Any]:
    """ENGINE: start check -> build -> verify -> publish for an area whose
    DEMs are already on the volume (never downloads). ``lerc_only`` rebuilds
    just the area's ArcGIS LERC service (the published Terrarium set, which
    holds a single area, stays as it is). ``origin`` records who asked
    ("user", "handoff" or "autobuild")."""
    return _start_elevation(name, bbox, provider, minzoom, maxzoom, save_area,
                            mode="lerc" if lerc_only else "full", origin=origin)


def start_download_job(
    name: str,
    bbox: list[float],
    provider: str = "copernicus",
    minzoom: int = 0,
    maxzoom: int = 13,
    save_area: bool = True,
    origin: str = "user",
) -> dict[str, Any]:
    """DATA-PLATFORM: download the source DEMs of an area (terrainhub fetch),
    then hand the area to the engine for the build."""
    return _start_elevation(name, bbox, provider, minzoom, maxzoom, save_area,
                            mode="download", origin=origin)


def _start_elevation(name, bbox, provider, minzoom, maxzoom, save_area, mode, origin) -> dict[str, Any]:
    global _CURRENT_ID
    steps = {"full": STEPS, "lerc": LERC_ONLY_STEPS, "download": DOWNLOAD_STEPS}[mode]
    catalog.check_area_provider(name, provider, kind="elevation")
    with _LOCK:
        _check_can_start()
    _check_no_orphan()
    with _LOCK:
        _check_can_start()
        area = None
        if save_area:
            dataset = {
                "name": name,
                "state": "downloading" if mode == "download" else "building",
                "provider": provider,
                "bbox": list(bbox),
                "minzoom": minzoom,
                "maxzoom": maxzoom,
                "mode": mode,
            }
            if mode == "full":
                # survives an engine restart: the engine resumes the full build
                dataset["pendingBuild"] = "full"
            area = catalog.upsert_area(
                name=name,
                bbox=list(bbox),
                provider=provider,
                minzoom=minzoom,
                maxzoom=maxzoom,
                dataset=dataset,
            )
        job = _new_job("elevation", name, provider, bbox, minzoom, maxzoom,
                       area["id"] if area else None, steps)
        job["lercOnly"] = mode == "lerc"
        job["mode"] = mode
        job["origin"] = origin
        _register(job)
        _CURRENT_ID = job["id"]
        snap = _snapshot(job)
        thread = threading.Thread(
            target=_run_job,
            args=(job["id"], name, list(bbox), provider, minzoom, maxzoom, mode == "lerc"),
            daemon=True,
            name=f"job-{job['id'][:8]}",
        )
        job["_thread"] = thread
    _persist(job)
    thread.start()
    return snap


def _watchdog(job: dict[str, Any]) -> None:
    """Terminate the engine when it prints nothing for IDLE_TIMEOUT_S."""
    while not job["_stop"].wait(max(0.1, min(30.0, idle_timeout_s() / 10))):
        timeout = idle_timeout_s()
        with _LOCK:
            proc = job.get("_proc")
            idle = time.monotonic() - job["_last_output"]
        if proc is None or proc.poll() is not None or idle < timeout:
            continue
        with _LOCK:
            if job["_abort"] is None:
                job["_abort"] = "stalled"
        _append_log(job, f"WATCHDOG engine printed nothing for {_fmt_duration(timeout)} - terminating it")
        _terminate_group(proc)


def _fmt_duration(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds >= 120 else f"{seconds:.0f} s"


def _restore_tilejson(path: Path, backup: bytes | None) -> None:
    if backup is not None:
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.restore")
        tmp.write_bytes(backup)
        os.replace(tmp, path)
    elif path.exists():
        path.unlink()


def _run_job(
    job_id: str,
    name: str,
    bbox: list[float],
    provider: str,
    minzoom: int,
    maxzoom: int,
    lerc_only: bool = False,
) -> None:
    global _CURRENT_ID
    job = _JOBS[job_id]
    outcome = "error"
    error: str | None = None
    warning: str | None = None
    result: dict[str, Any] | None = None
    tilejson_path = TILE_ROOT / "tilejson.json"
    tilejson_backup: bytes | None = None
    build_started = build_ok = False
    matches: dict[str, int | None] = {"sourceTiles": None, "tilesBuilt": None, "lercTiles": None}
    verified_pass = False
    failed_step: str | None = None
    failed_rc: int | None = None
    verify_failed_rc: int | None = None
    download = job.get("mode") == "download"
    handoff: dict[str, Any] | None = None
    try:
        _open_log(job)
        threading.Thread(target=_watchdog, args=(job,), daemon=True).start()
        # Preserve the previous tilejson so a failed build doesn't corrupt it.
        tilejson_backup = tilejson_path.read_bytes() if tilejson_path.exists() else None
        for entry in job["steps"]:
            step = entry["name"]
            if job["_abort"]:
                break
            with _LOCK:
                entry["state"] = "running"
                job["step"] = step
            _persist(job)
            if step == "build":
                build_started = True
            if step == "handoff":
                handoff = _handoff(job, matches)
                with _LOCK:
                    entry["state"] = "done"
                    entry["returncode"] = 0
                continue
            cmd = build_command(step, bbox, provider, minzoom, maxzoom, name)
            if lerc_only and step == "build":
                cmd.append("--lerc-only")
            proc = subprocess.Popen(
                cmd,
                cwd=str(ENGINE_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                # unbuffered: live log lines, and the watchdog sees real progress
                env={**os.environ, **settings.job_env(), "PYTHONUNBUFFERED": "1"},
                **_popen_group_kwargs(),
            )
            with _LOCK:
                job["_proc"] = proc
                job["_last_output"] = time.monotonic()
                aborted = job["_abort"]
            _write_lock(proc.pid, job_id, step)
            if aborted:  # cancel raced with the spawn
                threading.Thread(target=_terminate_group, args=(proc,), daemon=True).start()
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip()
                _append_log(job, line)
                for key, regex in (("sourceTiles", SOURCE_TILES_RE), ("tilesBuilt", TILES_RE),
                                   ("lercTiles", LERC_TILES_RE)):
                    m = regex.search(line)
                    if m:
                        matches[key] = int(m.group(1))  # keep the last match
                # "stats match: PASS" (exact) or "stats match (sampled: ...): PASS"
                if line.startswith("stats match") and line.endswith(": PASS"):
                    verified_pass = True
            rc = proc.wait()
            with _LOCK:
                job["_proc"] = None
                entry["returncode"] = rc
                abort = job["_abort"]
                if abort:
                    entry["state"] = "cancelled" if abort == "cancelled" else "error"
                else:
                    entry["state"] = "done" if rc == 0 else "error"
            if abort:
                break
            if rc != 0:
                if step == "verify":
                    # A verify failure keeps the new build; still publish it so
                    # the served tiles match the metadata (warning below).
                    verify_failed_rc = rc
                    continue
                failed_step, failed_rc = step, rc
                break
            if step == "build":
                build_ok = True

        abort = job["_abort"]
        if abort == "cancelled":
            outcome, error = "cancelled", CANCELLED_MSG
        elif abort == "interrupted":
            outcome, error = "interrupted", INTERRUPTED_MSG
        elif abort == "stalled":
            outcome = "error"
            error = (f"{job['step']} step stalled: the engine printed nothing for "
                     f"{_fmt_duration(idle_timeout_s())} and was terminated")
        elif failed_step == "publish":
            outcome = "done"
            warning = (f"publish step failed (exit {failed_rc}); the new build was kept but "
                       "the previously published tiles are still served - check the log")
        elif failed_step == "check":
            outcome = "error"
            error = (f"check step failed (exit {failed_rc}): the source DEMs of this area are not on the "
                     "volume - download the area with the data-platform (fetch page) first; "
                     "the engine never downloads")
        elif failed_step is not None:
            outcome, error = "error", f"{failed_step} step failed (exit {failed_rc})"
        else:
            outcome = "done"
        if outcome == "done" and handoff is not None and handoff.get("state") not in ("started", "queued"):
            warning = handoff.get("message")
        if outcome == "done" and verify_failed_rc is not None:
            note = (f"verify step failed (exit {verify_failed_rc}); the new build was kept - "
                    "check the log for the verify differences")
            warning = f"{note}; {warning}" if warning else note
        if outcome == "done" and download:
            result = {"sourceTiles": matches["sourceTiles"], "handoff": handoff}
        elif outcome == "done":
            result = {**matches, "verified": verified_pass and verify_failed_rc is None}
            if lerc_only:
                result["lercOnly"] = True
    except BaseException as exc:  # noqa: BLE001
        outcome, result = "error", None
        error = f"{job.get('step')} step failed ({exc})"
        _append_log(job, f"FATAL {exc}")
        log.exception("job %s crashed", job_id)
    finally:
        proc = job.get("_proc")
        if proc is not None:  # an exception left the engine running
            try:
                _terminate_group(proc)
            except Exception:  # noqa: BLE001
                log.exception("could not terminate engine for job %s", job_id)
        job["_stop"].set()
        if build_started and not build_ok:
            # Only a failed/cancelled BUILD rolls back the metadata, so a broken
            # build doesn't leave degenerate tilejson (e.g. maxzoom=0) that 404s
            # all terrain tiles. A verify-only failure keeps the new build.
            try:
                _restore_tilejson(tilejson_path, tilejson_backup)
            except OSError:
                log.exception("could not restore %s", tilejson_path)
        with _LOCK:
            job.update(
                state=outcome,
                error=error,
                warning=warning,
                result=result,
                finished=_now(),
                _finished_t=time.time(),
                _proc=None,
            )
            for entry in job["steps"]:
                if entry["state"] == "running":
                    entry["state"] = "error"
            if _CURRENT_ID == job_id:
                _CURRENT_ID = None
        _remove_lock(job_id)
        _close_log(job)
        _persist(job)

    if job["areaId"] and download and outcome == "done":
        return  # the area is "downloaded" (set before the hand-off); the engine owns it now
    if job["areaId"]:
        dataset: dict[str, Any] = {
            "name": name,
            "state": outcome,
            "provider": provider,
            "bbox": list(bbox),
            "minzoom": minzoom,
            "maxzoom": maxzoom,
            "service": f"/arcgis/rest/services/{name}/ImageServer",
        }
        if job.get("mode"):
            dataset["mode"] = job["mode"]
        if result and not download:
            dataset.update(
                sourceTiles=result["sourceTiles"],
                tilesBuilt=result["tilesBuilt"],
                lercTiles=result["lercTiles"],
                verified=result["verified"],
            )
        if outcome == "interrupted" and job.get("mode") == "full":
            dataset["pendingBuild"] = "full"   # the engine resumes it on its next start
        if error:
            dataset["error"] = error
        if warning:
            dataset["warning"] = warning
        try:
            catalog.update_area(job["areaId"], dataset=dataset)
        except Exception:  # noqa: BLE001
            log.exception("could not update area %s for job %s", job["areaId"], job_id)


# ---- platform -> engine hand-off ----------------------------------------------

def _handoff(job: dict[str, Any], matches: dict[str, Any]) -> dict[str, Any]:
    """After a successful download: mark the area ``downloaded`` (pending a
    full build) and ask the engine to build it now. Never fails the job: when
    the engine is down the area simply waits for it (the engine's periodic
    autobuild picks up every ``downloaded`` area)."""
    from . import handoff as engine_client

    area_id = job.get("areaId")
    if not area_id:
        result = {"state": "skipped", "message": "not saved as an area - nothing was handed to the engine; "
                                                 "save the area and start it again to build it"}
        _append_log(job, f"HANDOFF {result['message']}")
        return result
    try:
        catalog.update_area_dataset(area_id, state="downloaded", pendingBuild="full", mode="full",
                                    sourceTiles=matches.get("sourceTiles"), error=None, warning=None,
                                    message="downloaded - handing it to the engine")
    except Exception:  # noqa: BLE001
        log.exception("could not mark area %s downloaded", area_id)
    _append_log(job, f"HANDOFF asking the engine ({engine_client.engine_url()}) to build '{job['name']}'")
    result = engine_client.request_build(job["name"], job["provider"])
    _append_log(job, f"HANDOFF {result['state']}: {result['message']}")
    if result["state"] != "started":
        try:
            catalog.update_area_dataset(area_id, if_state="downloaded", message=result["message"])
        except Exception:  # noqa: BLE001
            log.exception("could not record the hand-off of area %s", area_id)
    with _LOCK:
        job["handoff"] = result
    return result


# ---- imagery jobs (in-process download, same registry/status shape) --------

IMAGERY_STEPS = ("download",)


def start_imagery_job(
    name: str,
    bbox: list[float],
    provider: str,
    minzoom: int = 0,
    maxzoom: int = 1,
    save_area: bool = True,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from . import imagery

    global _CURRENT_ID
    total = imagery.count_tiles(bbox, minzoom, maxzoom)
    if total > imagery.max_tiles_per_job():
        raise ValueError(f"{total} tiles requested; limit is {imagery.max_tiles_per_job()} per job")
    existing = imagery.set_provider(name)
    if existing and existing != provider:
        raise catalog.NameConflictError(
            f"imagery set '{name}' already exists with provider '{existing}'; "
            f"delete it first (DELETE /api/imagery/{name}) or choose another name"
        )
    catalog.check_area_provider(name, provider, kind="imagery")
    available, reason = imagery.provider_status(provider)
    if not available:
        raise ValueError(f"{provider} is not available: {reason}")
    with _LOCK:
        _check_can_start()
        dataset = _imagery_dataset(name, provider, bbox, minzoom, maxzoom, "building")
        area = catalog.upsert_area(name=name, bbox=list(bbox), provider=provider, minzoom=minzoom,
                                   maxzoom=maxzoom, dataset=dataset, kind="imagery") if save_area else None
        job = _new_job("imagery", name, provider, bbox, minzoom, maxzoom,
                       area["id"] if area else None, IMAGERY_STEPS)
        if options:
            job["options"] = {k: v for k, v in options.items() if v is not None}
        _register(job)
        _CURRENT_ID = job["id"]
        snap = _snapshot(job)
        thread = threading.Thread(target=_run_imagery_job, args=(job["id"],), daemon=True,
                                  name=f"imagery-{job['id'][:8]}")
        job["_thread"] = thread
    _persist(job)
    thread.start()
    return snap


def _imagery_dataset(name, provider, bbox, minzoom, maxzoom, state) -> dict[str, Any]:
    return {
        "name": name,
        "kind": "imagery",
        "state": state,
        "provider": provider,
        "bbox": list(bbox),
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "tilejson": f"/tiles/imagery-sets/{name}.json",
    }


def _run_imagery_job(job_id: str) -> None:
    from . import imagery

    global _CURRENT_ID
    job = _JOBS[job_id]
    entry = job["steps"][0]
    outcome, error, result = "error", None, None
    try:
        _open_log(job)
        with _LOCK:
            entry["state"] = "running"
        result = imagery.download_set(job["name"], job["bbox"], job["provider"],
                                      job["minzoom"], job["maxzoom"],
                                      lambda line: _append_log(job, line), stop=job["_stop"],
                                      options=job.get("options"))
        outcome = "done"
        entry.update(state="done", returncode=0)
    except BaseException as exc:  # noqa: BLE001
        entry.update(state="error", returncode=1)
        error = f"download step failed ({exc})"
        _append_log(job, f"FATAL {exc}")
    finally:
        abort = job["_abort"]
        if abort == "cancelled":
            outcome, error, result = "cancelled", CANCELLED_MSG, None
            entry["state"] = "cancelled"
        elif abort == "interrupted":
            outcome, error, result = "interrupted", INTERRUPTED_MSG, None
        with _LOCK:
            job.update(state=outcome, error=error, result=result, finished=_now(), _finished_t=time.time())
            if _CURRENT_ID == job_id:
                _CURRENT_ID = None
        job["_stop"].set()
        _close_log(job)
        _persist(job)
    if job["areaId"]:
        dataset = _imagery_dataset(job["name"], job["provider"], job["bbox"], job["minzoom"], job["maxzoom"], outcome)
        if result:
            dataset.update(tiles=result["tiles"], bytes=result["bytes"])
        if error:
            dataset["error"] = error
        try:
            catalog.update_area(job["areaId"], dataset=dataset)
        except Exception:  # noqa: BLE001
            log.exception("could not update area %s for imagery job %s", job["areaId"], job_id)


def imagery_set_busy(name: str) -> bool:
    """True while an imagery job is writing the set `name`."""
    with _LOCK:
        return any(
            job.get("kind") in ("imagery", "relief") and job.get("name") == name
            and job.get("state") in ACTIVE_STATES
            for job in _JOBS.values()
        )


# ---- relief jobs (data-platform: bake the 0-1500 m colour layer from local DEMs) --------
# A subprocess (python -m app.relief build <name>) with its own process pool.
# It does not take the download slot (_CURRENT_ID): a country-scale bake can run
# for hours and DEM / imagery downloads stay possible meanwhile. One relief job
# at a time. Stop = terminate the process group; Resume = start the same set again.

RELIEF_STEPS = ("bake",)
RELIEF_STOPPED_RC = 3
PROGRESS_LINE = "PROGRESS "


def relief_job_running() -> dict[str, Any] | None:
    with _LOCK:
        for jid in reversed(_ORDER):
            job = _JOBS[jid]
            if job.get("kind") == "relief" and job.get("state") in ACTIVE_STATES:
                return _snapshot(job, include_log=False)
    return None


def relief_job_for(name: str) -> dict[str, Any] | None:
    """Latest job (any state, no log) of the relief set `name`."""
    with _LOCK:
        for jid in reversed(_ORDER):
            job = _JOBS[jid]
            if job.get("kind") == "relief" and job.get("name") == name:
                return _snapshot(job, include_log=False)
    return None


def start_relief_job(name: str, workers: int) -> dict[str, Any]:
    """Start (or resume) the relief set whose relief.json the caller wrote."""
    from . import relief

    state = relief.read_state(name)
    if not state:
        raise ValueError(f"relief set '{name}' has no parameters")
    with _LOCK:
        for job in _JOBS.values():
            if job.get("kind") == "relief" and job.get("state") in ACTIVE_STATES:
                raise JobRunningError(f"a relief bake is already running ({job.get('name')}); "
                                      "stop it first or wait for it to finish")
        job = _new_job("relief", name, relief.PROVIDER, state["bbox"], int(state["minzoom"]),
                       int(state["maxzoom"]), None, RELIEF_STEPS)
        job["mode"] = "relief"
        job["area"] = state.get("area")
        job["workers"] = workers
        job["progress"] = state.get("progress")
        _register(job)
        snap = _snapshot(job)
        thread = threading.Thread(target=_run_relief_job, args=(job["id"],), daemon=True,
                                  name=f"relief-{job['id'][:8]}")
        job["_thread"] = thread
    _persist(job)
    thread.start()
    return snap


def _run_relief_job(job_id: str) -> None:
    from .config import ROOT

    job = _JOBS[job_id]
    entry = job["steps"][0]
    outcome, error, result = "error", None, None
    last_persist = 0.0
    try:
        _open_log(job)
        with _LOCK:
            entry["state"] = "running"
        cmd = [os.environ.get("RELIEF_PYTHON") or __import__("sys").executable, "-u", "-m", "app.relief",
               "build", job["name"], "--workers", str(job.get("workers") or 2)]
        env = {**os.environ, **settings.job_env(), "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
                                **_popen_group_kwargs())
        with _LOCK:
            job["_proc"] = proc
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            if line.startswith(PROGRESS_LINE):
                try:
                    _set_progress(job, json.loads(line[len(PROGRESS_LINE):]))
                except ValueError:
                    pass
                if time.time() - last_persist > 30:   # keep % across a platform restart
                    last_persist = time.time()
                    _persist(job)
                continue
            _append_log(job, line)
        rc = proc.wait()
        entry["returncode"] = rc
        if rc == 0:
            outcome = "done"
            entry["state"] = "done"
            with _LOCK:
                prog = dict(job.get("progress") or {})
            result = {"tiles": prog.get("written"), "bytes": prog.get("bytes")}
        elif rc == RELIEF_STOPPED_RC or job["_abort"]:
            entry["state"] = "cancelled"
        else:
            entry["state"] = "error"
            last_fatal = next((ln for ln in reversed(job["log"]) if ln.startswith("FATAL ")), None)
            error = (last_fatal[6:] if last_fatal else f"relief build exited with code {rc}")
    except BaseException as exc:  # noqa: BLE001
        entry.update(state="error", returncode=1)
        error = f"relief bake failed ({exc})"
        _append_log(job, f"FATAL {exc}")
    finally:
        abort = job["_abort"]
        if abort == "cancelled" or (outcome != "done" and entry.get("returncode") == RELIEF_STOPPED_RC):
            outcome, error, result = "cancelled", "stopped - Resume continues where it stopped", None
            entry["state"] = "cancelled"
        elif abort == "interrupted":
            outcome, error, result = "interrupted", INTERRUPTED_MSG, None
        with _LOCK:
            job.update(state=outcome, error=error, result=result, finished=_now(), _finished_t=time.time())
            job["_proc"] = None
        job["_stop"].set()
        _close_log(job)
        _persist(job)
        if outcome in ("cancelled", "interrupted"):
            try:
                from . import relief
                relief.update_state(job["name"], status="stopped", updated=_now())
            except OSError:
                pass


# ---- vector jobs (data-platform, in-process: borders / basemap / import) --------
# steps: download|convert (vectors.run_provider -> data/vector/<name>/source.*)
# -> handoff (POST engine /api/vector/jobs; engine down = set stays downloaded
# and the engine builds it when it starts). See docs/vector-contract.md.

VECTOR_DOWNLOAD_STEPS = ("download", "handoff")
VECTOR_IMPORT_STEPS = ("convert", "handoff")


def start_vector_job(
    name: str,
    provider: str,
    bbox: list[float] | None = None,
    minzoom: int = 0,
    maxzoom: int | None = None,
    levels: list[int] | None = None,
    source: str | None = None,
    filename: str | None = None,
    upload: bool = False,
) -> dict[str, Any]:
    """DATA-PLATFORM: download (borders / protomaps) or convert (import) a
    vector set, then hand it to the engine. Raises ValueError (bad input /
    tool missing), vectors.NameConflict, JobRunningError."""
    from . import vectors

    global _CURRENT_ID
    if not vectors.valid_name(name):
        raise ValueError("invalid vector set name (letters, digits, _ and -; max 64)")
    info = vectors.PROVIDERS.get(provider)
    if info is None:
        raise ValueError(f"unknown vector provider {provider!r}")
    available, reason = vectors.provider_status(provider)
    if not available:
        raise ValueError(f"{provider} is not available: {reason}")
    vectors.check_name(name, info["kind"])
    if maxzoom is None:
        maxzoom = int(info["defaultMaxzoom"])
    steps = VECTOR_IMPORT_STEPS if provider == "import" else VECTOR_DOWNLOAD_STEPS
    options: dict[str, Any] = {}
    if levels is not None:
        options["levels"] = sorted({int(v) for v in levels})
    if source is not None:
        options.update(source=str(source), filename=filename, upload=bool(upload))
    with _LOCK:
        _check_can_start()
        if vector_set_busy(name, locked=True):
            raise JobRunningError(f"a job is already writing vector set '{name}'")
        job = _new_job("vector", name, provider, bbox or [], minzoom, maxzoom, None, steps)
        job["mode"] = "import" if provider == "import" else "download"
        job["vectorKind"] = info["kind"]
        job["options"] = options
        job["progress"] = None
        _register(job)
        _CURRENT_ID = job["id"]
        thread = threading.Thread(target=_run_vector_job, args=(job["id"],), daemon=True,
                                  name=f"vector-{job['id'][:8]}")
        job["_thread"] = thread
    try:
        extra = {"levels": options["levels"]} if "levels" in options else {}
        vectors.begin_set(name, provider, bbox or None, minzoom, maxzoom, **extra)
    except Exception:
        with _LOCK:
            job.update(state="error", error="could not write vector.json", finished=_now(), _finished_t=time.time())
            if _CURRENT_ID == job["id"]:
                _CURRENT_ID = None
        _persist(job)
        raise
    with _LOCK:
        snap = _snapshot(job)
    _persist(job)
    thread.start()
    return snap


def _set_progress(job: dict[str, Any], progress: dict[str, Any]) -> None:
    with _LOCK:
        job["progress"] = {k: v for k, v in progress.items() if v is not None}
        job["_last_output"] = time.monotonic()


def _run_vector_job(job_id: str) -> None:
    from . import vectors

    global _CURRENT_ID
    job = _JOBS[job_id]
    name = job["name"]
    outcome, error, warning, result = "error", None, None, None
    handoff: dict[str, Any] | None = None
    options = dict(job.get("options") or {})
    try:
        _open_log(job)
        for entry in job["steps"]:
            if job["_abort"]:
                break
            step = entry["name"]
            with _LOCK:
                entry["state"] = "running"
                job["step"] = step
            _persist(job)
            if step == "handoff":
                _append_log(job, f"HANDOFF asking the engine to build vector set '{name}'")
                handoff = vectors.handoff(name)
                _append_log(job, f"HANDOFF {handoff['state']}: {handoff['message']}")
                with _LOCK:
                    job["handoff"] = handoff
                    entry.update(state="done", returncode=0)
                continue
            result = vectors.run_provider(name, job["provider"], job.get("bbox") or None, job["minzoom"],
                                          job["maxzoom"], options, lambda line: _append_log(job, line),
                                          stop=job["_stop"], progress=lambda p: _set_progress(job, p))
            with _LOCK:
                entry.update(state="done", returncode=0)
        outcome = "done"
        if handoff is not None and handoff.get("state") not in ("started", "queued"):
            warning = handoff.get("message")
        meta = vectors.read_meta(name) or {}
        notes = [w for w in (meta.get("warnings") or []) if w]
        if notes:
            warning = "; ".join(notes + ([warning] if warning else []))
        result = {**(result or {}), "handoff": handoff}
    except BaseException as exc:  # noqa: BLE001
        with _LOCK:
            for entry in job["steps"]:
                if entry["state"] == "running":
                    entry.update(state="error", returncode=1)
        if not isinstance(exc, vectors.Cancelled):
            error = f"{job.get('step')} step failed ({exc})"
            _append_log(job, f"FATAL {exc}")
            if not isinstance(exc, vectors.VectorError):
                log.exception("vector job %s crashed", job_id)
    finally:
        abort = job["_abort"]
        if abort == "cancelled":
            outcome, error, warning, result = "cancelled", CANCELLED_MSG, None, None
        elif abort == "interrupted":
            outcome, error, warning, result = "interrupted", INTERRUPTED_MSG, None, None
        if outcome != "done":
            for entry in job["steps"]:
                if entry["state"] in ("running", "pending") and abort:
                    entry["state"] = "cancelled" if abort == "cancelled" else "interrupted"
            try:
                vectors.fail_set(name, error or "failed")
            except Exception:  # noqa: BLE001
                log.exception("could not record the failure of vector set %s", name)
        if options.get("upload") and options.get("source"):
            try:
                Path(options["source"]).unlink()   # the uploaded file: the set keeps source.gpkg only
            except OSError:
                pass
        with _LOCK:
            job.update(state=outcome, error=error, warning=warning, result=result, finished=_now(),
                       _finished_t=time.time())
            if _CURRENT_ID == job_id:
                _CURRENT_ID = None
        job["_stop"].set()
        _close_log(job)
        _persist(job)


def vector_set_busy(name: str, locked: bool = False) -> bool:
    """True while a vector job is writing the set `name`."""
    def check() -> bool:
        return any(job.get("kind") == "vector" and job.get("name") == name and job.get("state") in ACTIVE_STATES
                   for job in _JOBS.values())
    if locked:
        return check()
    with _LOCK:
        return check()


def vector_job_for(name: str) -> dict[str, Any] | None:
    """Snapshot (no log) of the running vector job of `name`, else None."""
    with _LOCK:
        for jid in reversed(_ORDER):
            job = _JOBS[jid]
            if job.get("kind") == "vector" and job.get("name") == name and job.get("state") in ACTIVE_STATES:
                return _snapshot(job, include_log=False)
    return None


# ---- cancel / shutdown --------------------------------------------------------

def _abort_job(job: dict[str, Any], reason: str, grace: float) -> None:
    with _LOCK:
        if job["_abort"] is None:
            job["_abort"] = reason
        proc = job.get("_proc")
    if job.get("kind") in ("imagery", "vector"):
        job["_stop"].set()  # download_set / vectors poll it; elevation jobs stop via the engine exit
    if proc is not None:
        _terminate_group(proc, grace=grace)


def cancel_job(job_id: str, wait: float = TERM_GRACE_S + 6.0) -> dict[str, Any]:
    """Cancel a running job: terminate the engine group (SIGTERM, then SIGKILL).

    Raises KeyError for an unknown id and JobNotRunningError when not running.
    Returns the snapshot once the job settled (or after `wait` seconds).
    """
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job["state"] not in ACTIVE_STATES:
            raise JobNotRunningError(f"job {job_id} is not running (state: {job['state']})")
    _append_log(job, "CANCEL requested by user")
    _abort_job(job, "cancelled", TERM_GRACE_S)
    thread = job.get("_thread")
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=wait)
    with _LOCK:
        return _snapshot(job)


def shutdown(grace: float = SHUTDOWN_GRACE_S, wait: float = 3.0) -> None:
    """Terminate any running engine process group (API shutdown hook).

    The job is recorded as ``interrupted`` so the next start can resume it.
    """
    with _LOCK:
        active = [job for job in _JOBS.values() if job.get("state") in ACTIVE_STATES]
    for job in active:
        _append_log(job, "SHUTDOWN server is stopping - terminating the engine")
        _abort_job(job, "interrupted", grace)
        thread = job.get("_thread")
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=wait)
        with _LOCK:
            still_active = job.get("state") in ACTIVE_STATES
            if still_active:
                job.update(state="interrupted", error=INTERRUPTED_MSG, finished=_now(), _finished_t=time.time())
        if still_active:
            _persist(job)
            _remove_lock(job["id"])


atexit.register(shutdown)


# ---- queries --------------------------------------------------------------------

def get_job(job_id: str, tail: int | None = DEFAULT_TAIL) -> dict[str, Any] | None:
    with _LOCK:
        job = _JOBS.get(job_id)
        return _snapshot(job, tail) if job else None


def list_jobs() -> list[dict[str, Any]]:
    with _LOCK:
        return [_snapshot(_JOBS[job_id], include_log=False) for job_id in reversed(_ORDER)]


def delete_job(job_id: str) -> None:
    """Remove a finished job from the history (record + log on disk).

    Raises KeyError for an unknown id and JobRunningError while it runs."""
    global _CURRENT_ID
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job.get("state") in ACTIVE_STATES:
            raise JobRunningError(f"job {job_id} is still {job['state']} - cancel it first")
        _JOBS.pop(job_id, None)
        if job_id in _ORDER:
            _ORDER.remove(job_id)
        if _CURRENT_ID == job_id:
            _CURRENT_ID = None
    with _PERSIST_LOCK:
        _forget(job_id)


def clear_finished(name: str | None = None, kind: str | None = None) -> int:
    """Delete every finished job (of area/set `name` and job `kind` when
    given); running and queued jobs stay. Returns how many were removed."""
    with _LOCK:
        ids = [jid for jid in _ORDER if _JOBS[jid].get("state") not in ACTIVE_STATES
               and (name is None or _JOBS[jid].get("name") == name)
               and (kind is None or (_JOBS[jid].get("kind") or "elevation") == kind)]
    removed = 0
    for jid in ids:
        try:
            delete_job(jid)
            removed += 1
        except (KeyError, JobRunningError):
            pass
    return removed


def current_job(tail: int | None = DEFAULT_TAIL) -> dict[str, Any] | None:
    with _LOCK:
        if not _ORDER:
            return None
        return _snapshot(_JOBS[_ORDER[-1]], tail)


def legacy_status() -> dict[str, Any]:
    """Old fetch-page /api/status shape: idle | running | done | error (+ cancelled/interrupted)."""
    job = current_job(tail=60)
    if not job:
        return {
            "state": "idle",
            "provider": None,
            "bbox": None,
            "log": [],
            "started": None,
            "finished": None,
            "step": None,
            "elapsed": 0.0,
            "result": None,
            "jobId": None,
            "name": None,
        }
    return {
        "state": job["state"],
        "provider": job["provider"],
        "bbox": job["bbox"],
        "log": job["log"],
        "started": job["started"],
        "finished": job["finished"],
        "step": job["step"],
        "elapsed": job["elapsed"],
        "result": job["result"],
        "jobId": job["id"],
        "name": job["name"],
        "kind": job.get("kind", "elevation"),
        "error": job.get("error"),
        "warning": job.get("warning"),
    }


# ---- startup reconciliation -----------------------------------------------------

def _read_log_tail(job_id: str) -> tuple[deque, int] | None:
    try:
        with open(_job_file(job_id, ".log"), encoding="utf-8", errors="replace") as fh:
            tail: deque = deque(maxlen=LOG_TAIL_LIMIT)
            total = 0
            for line in fh:
                tail.append(line.rstrip("\r\n"))
                total += 1
            return tail, total
    except OSError:
        return None


def _load_history() -> None:
    """Reload persisted jobs; mark jobs that a restart cut short as interrupted."""
    if not JOBS_ROOT.is_dir():
        return
    records: list[dict[str, Any]] = []
    for path in JOBS_ROOT.glob("*.json"):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("ignoring unreadable job record %s", path)
            continue
        if not isinstance(rec, dict) or not _JOB_ID_RE.match(str(rec.get("id", ""))) \
                or path.stem != rec["id"] or not isinstance(rec.get("steps"), list):
            continue
        records.append(rec)
    records.sort(key=lambda r: str(r.get("started") or ""))
    for rec in records[:-HISTORY_LIMIT]:
        _forget(rec["id"])
    for rec in records[-HISTORY_LIMIT:]:
        job = dict(rec)
        for key, default in (("result", None), ("error", None), ("warning", None), ("finished", None),
                             ("kind", "elevation"), ("areaId", None), ("step", None), ("name", None),
                             ("provider", None), ("bbox", None), ("started", None)):
            job.setdefault(key, default)
        loaded = _read_log_tail(rec["id"])
        if loaded is not None:
            job["log"], job["_log_total"] = loaded
        else:
            job["log"], job["_log_total"] = deque(maxlen=LOG_TAIL_LIMIT), int(rec.get("_log_total") or 0)
        job.update(_abort=None, _proc=None, _stop=threading.Event())
        job["_stop"].set()
        stale = job.get("state") in ACTIVE_STATES or job.get("state") not in STATES
        if stale:
            mtimes = [p.stat().st_mtime for p in (_job_file(rec["id"], ".json"), _job_file(rec["id"], ".log"))
                      if p.exists()]
            job.update(state="interrupted", error=INTERRUPTED_MSG, result=None, finished=_now(),
                       _finished_t=max(mtimes) if mtimes else time.time())
            for entry in job["steps"]:
                if entry.get("state") == "running":
                    entry["state"] = "interrupted"
        _JOBS[job["id"]] = job
        _ORDER.append(job["id"])
        if stale:
            _persist(job)


def init() -> None:
    """Load job history and reconcile state left over from a previous run."""
    try:
        _load_history()
    except Exception:  # noqa: BLE001
        log.exception("could not load job history from %s", JOBS_ROOT)
    try:
        from .config import ROLE
        # each role only reconciles the dataset state its own jobs write
        catalog.mark_interrupted_areas(INTERRUPTED_MSG,
                                       ("downloading",) if ROLE == "platform" else ("building",))
    except Exception:  # noqa: BLE001
        log.exception("could not reconcile saved areas")
    try:
        from . import config, vectors
        # vector sets a killed download left `downloading` (platform only; skip a
        # stale module bound to another data root, e.g. during test reloads)
        if config.ROLE == "platform" and vectors.DATA_ROOT == config.DATA_ROOT:
            vectors.mark_interrupted(INTERRUPTED_MSG)
    except Exception:  # noqa: BLE001
        log.exception("could not reconcile vector sets")
    try:
        orphan_engine_pid()  # drops a stale lock early
    except Exception:  # noqa: BLE001
        log.exception("could not check %s", JOB_LOCK_PATH)


init()


def _wait_threads(timeout: float = 10.0) -> None:
    """Test helper: wait for job threads to finish."""
    deadline = time.time() + timeout
    with _LOCK:
        threads = [job.get("_thread") for job in _JOBS.values()]
    for thread in threads:
        if isinstance(thread, threading.Thread) and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.time()))
