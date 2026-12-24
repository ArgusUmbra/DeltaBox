"""Delta Box safe test launcher (Phase 009N; 009Q: job memory limit, gated job assignment, campaign mode): runs
pytest with ALL bulk test output on the qualified SanDisk operational drive, under explicit runtime, storage and
memory budgets, and never lets a test run fill C:.

  deltabox-test.cmd [launcher options] [-- pytest arguments]          (default pytest arguments: tests)
  deltabox-test.cmd --campaign-id ID --job-memory-mb M --trial NODE [--trial NODE ...] [launcher options]

Storage:
  - the operational drive is found by identity, not by letter: the disk whose hardware serial and size equal the
    local-only identity record (%LOCALAPPDATA%/DeltaBox/local_only/drive_identity_009D.json) must carry exactly one
    drive letter, whose volume serial equals the 009D qualification record.  Never the system drive, never a volume
    holding the evidence archive (<drive>:/Backup/DeltaBox).  Serials are compared, never printed or written.
  - no qualified drive -> REFUSED (exit 20).  There is no fallback to C: or E:.
  - each run gets <drive>/DeltaBox/test_scratch/<UTC>_<pid>/ with basetemp/ (pytest --basetemp), tmp/ (TEMP, TMP and
    TMPDIR of the pytest process tree only; nothing system-wide is changed) and report/ (console, junit, summary).
    The recordings folder is never used.
Process supervision (009Q):
  - every pytest process tree runs in its own Windows job object: KILL_ON_JOB_CLOSE, DIE_ON_UNHANDLED_EXCEPTION, no
    BREAKAWAY_OK (a child cannot leave the job; CREATE_BREAKAWAY_FROM_JOB fails), optionally JOB_MEMORY (--job-memory-mb:
    the COMMITTED private memory of all processes in the job together, not their working set), and a completion port
    that reports new processes and memory-limit hits.  The limits are read back after being set; any failure to
    create, configure or assign the job REFUSES the run (exit 20) - nothing runs unsupervised.
  - the child is started blocked on a one-byte gate before it imports pytest; it is assigned to the job and the
    assignment verified (IsProcessInJob) before the gate opens, so no descendant can start outside the job.
  - stopping a tree = TerminateJobObject (cannot be ignored by a child), then wait until the job reports 0 active
    processes, plus a psutil check of the recorded descendants.  Processes still in the job after pytest exits
    (orphans) are terminated and reported.  Only job members are ever terminated.
Budgets (checked every --poll-s seconds; deadlines on the monotonic clock):
  --timeout-s      whole launcher run (campaign) from launcher start, including setup, every trial and teardown;
                   trials are stopped --teardown-reserve-s before it                           -> exit 21
  --trial-timeout-s  each trial (campaign mode); a timed-out trial is FAILED, the campaign goes on
  --quota-gb       bytes charged to this run: per trial, its peak growth of the run folder; summed over trials and
                   never refunded (nothing is deleted during a run, so a later trial cannot reuse an earlier one's
                   allocation)                                                                  -> exit 22
  --c-floor-gb / --c-growth-gb   C: free space floor / maximum fall                             -> exit 23
  --scratch-budget-gb  all preserved runs + this run's quota must fit, else REFUSED before starting (exit 24)
  --d-reserve-gb   free space kept on the operational drive in any case                         -> exit 22
  --job-memory-mb  job commit limit; a JOB_MEMORY_LIMIT notification stops the trial             -> exit 25
  Ctrl+C / Ctrl+Break                                                                           -> exit 26
  operational drive or run folder no longer reachable                                          -> exit 27
  any launcher exception while supervising (the job is terminated first)                       -> exit 28
Campaign mode (--trial, repeated): each trial is one pytest invocation of that node id in a fresh process and job,
run once, in order; there are no retries.  Requires --campaign-id (a marker <scratch>/campaigns/<id>.json is created
exclusively: an id can never be run twice) and --job-memory-mb.  A trial failure, trial timeout or memory-limit hit
fails that trial only; a campaign deadline, quota, drive, C:, cancellation or internal stop ends the campaign and
the trials not run are NOT_STARTED.  Exit: the stop's code; else 25 if any memory hit, 21 if any trial timeout,
1 if any other failure, 0 if every trial passed.
Retention: pytest runs with tmp_path_retention_policy=failed and retention count 1.  After a fully passing run the
launcher removes this run's basetemp/ and tmp/ (its own folders only, read-only files included) and keeps report/.
After failures everything is kept.  Preserved runs are never deleted automatically."""
import argparse
import ctypes
import datetime as dt
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from ctypes import wintypes

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LOCAL_ONLY = os.path.join(os.environ.get("LOCALAPPDATA", ""), "DeltaBox", "local_only")
IDENTITY = os.path.join(LOCAL_ONLY, "drive_identity_009D.json")
QUALIFICATION = os.path.join(LOCAL_ONLY, "qualification_full_009D.json")
GB, MB = 2**30, 2**20
EXIT = {"refused": 20, "timeout": 21, "quota": 22, "c_protection": 23, "scratch_budget": 24, "memory": 25,
        "cancelled": 26, "drive_lost": 27, "internal": 28}
FAULT_ENV = "DELTABOX_SAFE_PYTEST_SELFTEST_FAULT"      # self-tests only: "raise:S" or "drive_lost:S" (aborts earlier)
GATE = ("import runpy, sys; sys.stdin.buffer.read(1); sys.argv = ['pytest'] + sys.argv[1:]; "
        "runpy.run_module('pytest', run_name='__main__', alter_sys=True)")


class Refused(Exception):
    pass


class JobError(OSError):
    pass


def _ps_json(cmd):
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True,
                         text=True, timeout=60).stdout.strip()
    return json.loads(out) if out else None


def find_operational_drive(identity_file=IDENTITY, qualification_file=QUALIFICATION, query=None):
    """-> (root like 'X:\\', public checks).  Raises Refused.  query(hw_serial, size) -> list of
    {"letter", "vol_serial", "system", "archive"} for testing; default asks Windows."""
    try:
        rec = json.load(open(identity_file, encoding="utf-8"))
        vol_serial = json.load(open(qualification_file, encoding="utf-8")).get("volume_serial")
    except (OSError, ValueError) as e:
        raise Refused(f"qualified-drive identity records unavailable ({e.__class__.__name__})") from None
    if not rec.get("hardware_serial") or not rec.get("disk_size_bytes") or not vol_serial:
        raise Refused("qualified-drive identity records incomplete")
    if query is None:
        query = _windows_query
    vols = query(rec["hardware_serial"], rec["disk_size_bytes"])
    if not vols:
        raise Refused("the qualified operational drive is not connected")
    if len(vols) != 1:
        raise Refused(f"the qualified disk carries {len(vols)} drive letters; expected exactly one")
    v = vols[0]
    checks = {"disk_matches_hardware_identity": True, "single_letter": True,
              "volume_serial_matches_qualification": str(v["vol_serial"]).upper() == str(vol_serial).upper(),
              "not_system_drive": not v["system"], "not_evidence_archive": not v["archive"]}
    if not all(checks.values()):
        raise Refused("operational drive identity check failed: " + ", ".join(k for k, ok in checks.items() if not ok))
    return v["letter"].upper() + ":\\", checks


def _windows_query(hw_serial, size):                          # pragma: no cover - Windows only
    q = ("$o=@(); foreach ($d in Get-Disk) { if (($d.SerialNumber -as [string]).Trim() -eq '%s' -and $d.Size -eq %d) {"
         " foreach ($p in Get-Partition -DiskNumber $d.Number) { if ($p.DriveLetter) { $l=[string]$p.DriveLetter;"
         " $o += [pscustomobject]@{letter=$l; vol_serial=(Get-CimInstance Win32_LogicalDisk -Filter \"DeviceID='${l}:'\").VolumeSerialNumber;"
         " system=((Get-CimInstance Win32_OperatingSystem).SystemDrive -eq \"${l}:\"); archive=(Test-Path \"${l}:\\Backup\\DeltaBox\")} } } } };"
         " ConvertTo-Json -InputObject $o -Compress") % (str(hw_serial).replace("'", "").strip(), int(size))
    r = _ps_json(q)
    return r if isinstance(r, list) else ([r] if r else [])


def tree_bytes(path):
    n = 0
    for dp, _, fn in os.walk(path):
        for f in fn:
            try:
                n += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return n


def rm_tree(path):
    def onerror(func, p, _):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if os.path.isdir(path):
        shutil.rmtree(path, onerror=onerror)


class Job:
    """A Windows job object: kill-on-close, die-on-unhandled-exception, no breakaway, optional job-wide COMMIT limit,
    completion-port notifications.  Every API call has declared pointer-sized types and is checked (JobError)."""
    KILL_ON_JOB_CLOSE, DIE_ON_UNHANDLED_EXCEPTION, JOB_MEMORY = 0x2000, 0x400, 0x200
    BREAKAWAY_OK, SILENT_BREAKAWAY_OK = 0x800, 0x1000
    MSG = {1: "END_OF_JOB_TIME", 3: "ACTIVE_PROCESS_LIMIT", 4: "ACTIVE_PROCESS_ZERO", 6: "NEW_PROCESS",
           7: "EXIT_PROCESS", 8: "ABNORMAL_EXIT_PROCESS", 9: "PROCESS_MEMORY_LIMIT", 10: "JOB_MEMORY_LIMIT"}

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class _Ext(ctypes.Structure):
        pass

    _Ext._fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_uint64 * 6),
                     ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                     ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _Acct(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

    class _Port(ctypes.Structure):
        _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", wintypes.HANDLE)]

    @staticmethod
    def kernel32():
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        H, D, B = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
        k.CreateJobObjectW.argtypes, k.CreateJobObjectW.restype = [wintypes.LPVOID, wintypes.LPCWSTR], H
        k.SetInformationJobObject.argtypes, k.SetInformationJobObject.restype = [H, ctypes.c_int, wintypes.LPVOID, D], B
        k.QueryInformationJobObject.argtypes = [H, ctypes.c_int, wintypes.LPVOID, D, ctypes.POINTER(D)]
        k.QueryInformationJobObject.restype = B
        k.AssignProcessToJobObject.argtypes, k.AssignProcessToJobObject.restype = [H, H], B
        k.IsProcessInJob.argtypes, k.IsProcessInJob.restype = [H, H, ctypes.POINTER(B)], B
        k.TerminateJobObject.argtypes, k.TerminateJobObject.restype = [H, wintypes.UINT], B
        k.CloseHandle.argtypes, k.CloseHandle.restype = [H], B
        k.CreateIoCompletionPort.argtypes, k.CreateIoCompletionPort.restype = [H, H, ctypes.c_size_t, D], H
        k.GetQueuedCompletionStatus.argtypes = [H, ctypes.POINTER(D), ctypes.POINTER(ctypes.c_size_t),
                                                ctypes.POINTER(ctypes.c_void_p), D]
        k.GetQueuedCompletionStatus.restype = B
        return k

    def __init__(self, memory_limit_bytes=None):
        k = self.k = self.kernel32()
        self.h = self.port = None
        self.limit = int(memory_limit_bytes) if memory_limit_bytes else None
        self.events = []
        self.h = k.CreateJobObjectW(None, None)
        if not self.h:
            raise JobError(ctypes.get_last_error(), "CreateJobObjectW failed")
        try:
            self.port = k.CreateIoCompletionPort(wintypes.HANDLE(-1), None, 0, 1)    # INVALID_HANDLE_VALUE: a new port
            if not self.port:
                raise JobError(ctypes.get_last_error(), "CreateIoCompletionPort failed")
            ap = self._Port(None, self.port)
            if not k.SetInformationJobObject(self.h, 7, ctypes.byref(ap), ctypes.sizeof(ap)):
                raise JobError(ctypes.get_last_error(), "associating the completion port failed")
            info = self._Ext()
            flags = self.KILL_ON_JOB_CLOSE | self.DIE_ON_UNHANDLED_EXCEPTION
            if self.limit:
                flags |= self.JOB_MEMORY
                info.JobMemoryLimit = self.limit
            info.BasicLimitInformation.LimitFlags = flags
            if not k.SetInformationJobObject(self.h, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise JobError(ctypes.get_last_error(), "SetInformationJobObject (extended limits) failed")
            got = self.limits()
            if got["flags"] != flags or (self.limit and got["job_memory_limit"] != self.limit):
                raise JobError(0, f"job limits read back differently: {got}")
        except BaseException:
            self.close()
            raise

    def _handle(self):
        if not self.h:                          # never pass NULL: for the query functions NULL means "the job of the
            raise JobError(6, "job object is closed")   # calling process", i.e. some OTHER job (009Q finding)
        return self.h

    def _query(self, cls, struct):
        self._handle()
        s = struct()
        if not self.k.QueryInformationJobObject(self.h, cls, ctypes.byref(s), ctypes.sizeof(s), None):
            raise JobError(ctypes.get_last_error(), f"QueryInformationJobObject({cls}) failed")
        return s

    def limits(self):
        e = self._query(9, self._Ext)
        return {"flags": e.BasicLimitInformation.LimitFlags, "job_memory_limit": e.JobMemoryLimit,
                "peak_job_memory_used": e.PeakJobMemoryUsed, "peak_process_memory_used": e.PeakProcessMemoryUsed}

    def accounting(self):
        a = self._query(1, self._Acct)
        return {"total_processes": a.TotalProcesses, "active_processes": a.ActiveProcesses,
                "terminated_processes": a.TotalTerminatedProcesses}

    def assign(self, proc):
        ph = wintypes.HANDLE(int(proc._handle))
        if not self.k.AssignProcessToJobObject(self._handle(), ph):
            raise JobError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
        inside = wintypes.BOOL(False)
        if not self.k.IsProcessInJob(ph, self._handle(), ctypes.byref(inside)):   # NULL would mean "any job"
            raise JobError(ctypes.get_last_error(), "IsProcessInJob failed")
        if not inside.value:
            raise JobError(0, "the process is not in the job after assignment")
        return True

    def messages(self):
        """Drain the completion port (non-blocking); keep and return the new (message, pid) events."""
        new = []
        msg, key, ov = wintypes.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
        while self.port and self.k.GetQueuedCompletionStatus(self.port, ctypes.byref(msg), ctypes.byref(key),
                                                              ctypes.byref(ov), 0):
            new.append((self.MSG.get(msg.value, str(msg.value)), ov.value or 0))
        self.events.extend(new)
        return new

    def terminate(self, code=1):
        if not self.k.TerminateJobObject(self._handle(), code):
            raise JobError(ctypes.get_last_error(), "TerminateJobObject failed")
        return True

    def close(self):
        for name in ("h", "port"):
            hd = getattr(self, name)
            if hd:
                self.k.CloseHandle(hd)
                setattr(self, name, None)


def _descendants(pid):
    import psutil
    try:
        return psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return []


def kill_job(proc, job, desc=None):
    """Terminate every process of the job, wait until the job is empty, verify the recorded descendants are gone."""
    import psutil
    desc = desc if desc is not None else _descendants(proc.pid)
    rec = {"pids": [proc.pid] + [d.pid for d in desc]}
    try:
        rec["accounting_before"] = job.accounting()
        rec["job_terminated"] = job.terminate(1)
    except JobError as e:
        rec["job_error"] = repr(e)
        for p in desc:
            try:
                p.kill()
            except psutil.Error:
                pass
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(15)
    except subprocess.TimeoutExpired:
        pass
    t = time.monotonic()
    active = None
    while time.monotonic() - t < 15:
        try:
            active = job.accounting()["active_processes"]
        except JobError:
            break
        if active == 0:
            break
        time.sleep(0.1)
    rec["active_after"] = active
    rec["survivors"] = [p.pid for p in [proc] if _alive(p.pid, None)] + [d.pid for d in desc if _alive(d.pid, d)]
    return rec


def _alive(pid, ref):
    import psutil
    if not psutil.pid_exists(pid):              # Windows: exit code still STILL_ACTIVE; status() alone says "running"
        return False                            # for a terminated process whose handle is still open somewhere
    try:
        q = psutil.Process(pid)
        if ref is not None and q.create_time() != ref.create_time():
            return False                        # the pid was reused by an unrelated process
        q.wait(timeout=5)                       # a terminated process can take a moment to finish pending I/O
        return False
    except psutil.TimeoutExpired:
        return True
    except psutil.Error:
        return False


class _State:
    def __init__(self, a, drive, run_dir, c_free0, t0):
        self.a, self.drive, self.run_dir, self.c_free0, self.t0 = a, drive, run_dir, c_free0, t0
        self.deadline = t0 + a.timeout_s - a.teardown_reserve_s
        self.charged = 0
        self.peak = 0
        self.c_min = c_free0
        self.cancel = False
        self.partial = None
        f = os.environ.get(FAULT_ENV, "")
        self.fault = (f.split(":")[0], float(f.split(":")[1])) if ":" in f else None


def run_trial(st, label, pargs, basetemp, console, junit, env, trial_limit_s):
    """One pytest process tree in its own job.  -> record with status PASSED / FAILED / TRIAL_TIMEOUT / MEMORY_LIMIT /
    or a campaign stop (stop=<EXIT key>)."""
    a = st.a
    t_start = time.monotonic()
    rec = {"label": label, "pytest_args": pargs, "trial_limit_s": trial_limit_s}
    size0 = tree_bytes(st.run_dir)
    trial_peak = size0
    job = Job(a.job_memory_mb * MB if a.job_memory_mb else None)        # JobError propagates: refused / internal
    rec["job_limits"] = job.limits()
    cmd = [sys.executable, "-c", GATE, f"--basetemp={basetemp}", "-o", "tmp_path_retention_policy=failed",
           "-o", "tmp_path_retention_count=1", "-p", "no:cacheprovider", f"--junitxml={junit}", "-rfExXs", *pargs]
    reason = stop = None
    with open(console, "w", encoding="utf-8") as con:
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=con, stderr=subprocess.STDOUT)
        try:
            try:
                rec["job_assigned"] = job.assign(proc)
            except JobError:
                proc.kill()                                  # still blocked on the gate: it has started nothing
                proc.wait(15)
                raise
            proc.stdin.write(b"G")
            proc.stdin.close()
            desc = []
            while True:
                try:
                    rc = proc.wait(a.poll_s)
                    break
                except subprocess.TimeoutExpired:
                    pass
                desc = _descendants(proc.pid) or desc
                now = time.monotonic()
                if st.fault and now - t_start >= st.fault[1] and st.fault[0] == "raise":
                    raise RuntimeError("injected launcher failure (self-test)")
                lost = st.fault and st.fault[0] == "drive_lost" and now - t_start >= st.fault[1]
                try:
                    d_free = shutil.disk_usage(st.drive).free
                    lost = lost or not os.path.isdir(st.run_dir)
                except OSError:
                    lost = True
                size = 0 if lost else tree_bytes(st.run_dir)
                st.peak = max(st.peak, size)
                trial_peak = max(trial_peak, size)
                charged = st.charged + max(0, size - size0)
                c_free = shutil.disk_usage("C:\\").free
                st.c_min = min(st.c_min, c_free)
                mem = [e for e in job.messages() if e[0] in ("JOB_MEMORY_LIMIT", "PROCESS_MEMORY_LIMIT")]
                if st.cancel:
                    reason, stop = "CANCELLED by Ctrl+C / Ctrl+Break", "cancelled"
                elif lost:
                    reason, stop = "DRIVE LOST: the operational drive or the run folder is no longer reachable", "drive_lost"
                elif mem:
                    reason = f"MEMORY: job commit limit {a.job_memory_mb} MB reached ({mem[0][0]}, pid {mem[0][1]})"
                elif now > st.deadline:
                    reason, stop = (f"TIMEOUT: campaign deadline ({a.timeout_s} s from launcher start, "
                                    f"{a.teardown_reserve_s} s kept for teardown)"), "timeout"
                elif now - t_start > trial_limit_s:
                    reason = f"TRIAL TIMEOUT after {now - t_start:.1f} s (limit {trial_limit_s} s)"
                elif charged > a.quota_gb * GB:
                    reason, stop = f"QUOTA: run charged {charged} B > {a.quota_gb} GB", "quota"
                elif d_free < a.d_reserve_gb * GB:
                    reason, stop = f"QUOTA: operational drive free {d_free} B < reserve {a.d_reserve_gb} GB", "quota"
                elif c_free < a.c_floor_gb * GB or st.c_free0 - c_free > a.c_growth_gb * GB:
                    reason, stop = (f"C: PROTECTION: C: free {c_free} B (start {st.c_free0} B, floor {a.c_floor_gb} GB, "
                                    f"max fall {a.c_growth_gb} GB)"), "c_protection"
                if reason:
                    rec["kill"] = kill_job(proc, job, desc)
                    rc = proc.returncode
                    break
            if st.cancel and not reason:
                reason, stop = "CANCELLED by Ctrl+C / Ctrl+Break", "cancelled"
            job.messages()
            if any(e[0] in ("JOB_MEMORY_LIMIT", "PROCESS_MEMORY_LIMIT") for e in job.events) and not reason:
                reason = f"MEMORY: job commit limit {a.job_memory_mb} MB reached (allocation refused inside the tree)"
            if "kill" not in rec:
                acct = job.accounting()
                if acct["active_processes"]:
                    rec["orphans_at_exit"] = acct["active_processes"]
                    rec["kill"] = kill_job(proc, job, [])
        except BaseException as e:
            rec["kill"] = kill_job(proc, job, _descendants(proc.pid))
            rec.update(status="STOPPED_INTERNAL", reason=f"launcher exception {e!r}")
            st.partial = rec                          # kept in the summary (bounded diagnostics)
            raise
        finally:
            try:
                rec["accounting"] = job.accounting()
                rec["job_limits_end"] = job.limits()
            except JobError as e:
                rec["accounting_error"] = repr(e)
            rec["job_events"] = sorted({e[0] for e in job.events})
            rec["job_processes_seen"] = sum(e[0] == "NEW_PROCESS" for e in job.events)
            job.close()
    size_end = tree_bytes(st.run_dir) if os.path.isdir(st.run_dir) else 0
    st.peak = max(st.peak, size_end)
    st.charged += max(0, max(size_end, trial_peak) - size0)       # never refunded
    rec.update(pytest_returncode=rc, reason=reason, stop=stop, elapsed_s=round(time.monotonic() - t_start, 2),
               charged_bytes_total=st.charged)
    if reason and reason.startswith("MEMORY"):
        rec["status"] = "MEMORY_LIMIT"
    elif reason and reason.startswith("TRIAL TIMEOUT"):
        rec["status"] = "TRIAL_TIMEOUT"
    elif stop:
        rec["status"] = "STOPPED_" + stop.upper()
    else:
        rec["status"] = "PASSED" if rc == 0 else "FAILED"
    return rec


def main(argv=None):
    t0 = time.monotonic()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--timeout-s", type=float, default=4500)
    ap.add_argument("--teardown-reserve-s", type=float, default=0.0)
    ap.add_argument("--quota-gb", type=float, default=12.0)
    ap.add_argument("--c-floor-gb", type=float, default=3.0)
    ap.add_argument("--c-growth-gb", type=float, default=1.0)
    ap.add_argument("--d-reserve-gb", type=float, default=20.0)
    ap.add_argument("--scratch-budget-gb", type=float, default=40.0)
    ap.add_argument("--job-memory-mb", type=float, default=None, help="job-wide commit limit (whole process tree)")
    ap.add_argument("--trial", action="append", help="campaign mode: one pytest node id per trial (repeatable)")
    ap.add_argument("--trial-timeout-s", type=float, default=180.0)
    ap.add_argument("--campaign-id")
    ap.add_argument("--poll-s", type=float, default=2.0)
    ap.add_argument("--identity-file", default=IDENTITY)
    ap.add_argument("--qualification-file", default=QUALIFICATION)
    ap.add_argument("--summary-out", help="also write the run summary JSON here")
    ap.add_argument("pytest_args", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    pargs = [x for x in a.pytest_args if x != "--"] or ["tests"]
    campaign = bool(a.trial)
    summ = {"schema": "deltabox.safe_pytest/2", "started_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "mode": "campaign" if campaign else "single", "pytest_args": pargs if not campaign else a.trial,
            "budgets": {k: getattr(a, k) for k in ("timeout_s", "teardown_reserve_s", "quota_gb", "c_floor_gb",
                                                   "c_growth_gb", "d_reserve_gb", "scratch_budget_gb", "job_memory_mb",
                                                   "trial_timeout_s")}}
    if os.environ.get(FAULT_ENV):
        summ["fault_injection"] = os.environ[FAULT_ENV]

    def finish(code, reason, run_dir=None):
        summ.update(exit_code=code, reason=reason, elapsed_s=round(time.monotonic() - t0, 2))
        text = json.dumps(summ, indent=1)
        if run_dir and os.path.isdir(run_dir):
            os.makedirs(os.path.join(run_dir, "report"), exist_ok=True)
            with open(os.path.join(run_dir, "report", "summary.json"), "w", encoding="utf-8") as f:
                f.write(text)
        if a.summary_out:
            with open(a.summary_out, "w", encoding="utf-8") as f:
                f.write(text)
        print(f"safe_pytest: {reason} (exit {code})" + (f"; run folder {run_dir}" if run_dir else ""), flush=True)
        return code

    if campaign and (not a.campaign_id or not a.job_memory_mb):
        return finish(EXIT["refused"], "REFUSED: campaign mode needs --campaign-id and --job-memory-mb")
    if campaign and len(set(a.trial)) != len(a.trial):
        return finish(EXIT["refused"], "REFUSED: a trial is listed twice (no retries inside a campaign)")
    if campaign and a.trial_timeout_s > a.timeout_s:
        return finish(EXIT["refused"], "REFUSED: --trial-timeout-s exceeds --timeout-s")
    c_free0 = shutil.disk_usage("C:\\").free
    summ["c_free_start"] = c_free0
    if c_free0 < a.c_floor_gb * GB:
        return finish(EXIT["c_protection"], f"REFUSED: C: free {c_free0} B is below the floor {a.c_floor_gb} GB")
    try:
        drive, checks = find_operational_drive(a.identity_file, a.qualification_file)
    except Refused as e:
        return finish(EXIT["refused"], f"REFUSED: {e}; no bulk test run without the qualified operational drive")
    summ["operational_drive"] = drive
    summ["identity_checks"] = checks
    scratch = os.path.join(drive, "DeltaBox", "test_scratch")
    sessions = os.path.normcase(os.path.join(drive, "DeltaBox", "sessions"))
    if os.path.normcase(scratch).startswith(sessions):
        return finish(EXIT["refused"], "REFUSED: scratch would be inside the recording sessions folder")
    os.makedirs(scratch, exist_ok=True)
    used = tree_bytes(scratch)
    d_free = shutil.disk_usage(drive).free
    summ.update(scratch_preserved_bytes=used, d_free_start=d_free)
    if used + a.quota_gb * GB > a.scratch_budget_gb * GB:
        return finish(EXIT["scratch_budget"], f"REFUSED: preserved test runs use {used} B; with this run's quota the "
                      f"scratch budget of {a.scratch_budget_gb} GB would be exceeded - review {scratch}")
    if d_free - a.quota_gb * GB < a.d_reserve_gb * GB:
        return finish(EXIT["refused"], f"REFUSED: operational drive free {d_free} B cannot hold the quota plus reserve")
    try:                                                     # fail closed: the job must be creatable as configured
        Job(a.job_memory_mb * MB if a.job_memory_mb else None).close()
    except JobError as e:
        return finish(EXIT["refused"], f"REFUSED: the supervising job object cannot be established ({e})")
    if campaign:
        cdir = os.path.join(scratch, "campaigns")
        os.makedirs(cdir, exist_ok=True)
        marker = os.path.join(cdir, "".join(c for c in a.campaign_id if c.isalnum() or c in "-_.") + ".json")
        try:
            with open(marker, "x", encoding="utf-8") as f:
                json.dump({"campaign_id": a.campaign_id, "started_utc": summ["started_utc"], "trials": a.trial}, f)
        except FileExistsError:
            return finish(EXIT["refused"], f"REFUSED: campaign id {a.campaign_id!r} was already used (no reruns)")
        summ["campaign_marker"] = marker
    run_dir = os.path.join(scratch, dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"_{os.getpid()}")
    base, tmp, rep = (os.path.join(run_dir, x) for x in ("basetemp", "tmp", "report"))
    for d in (base, tmp, rep) if campaign else (tmp, rep):     # campaign: basetemp/tNN need their parent
        os.makedirs(d)
    env = dict(os.environ, TEMP=tmp, TMP=tmp, TMPDIR=tmp, PYTHONPATH=os.path.join(ROOT, "src"),
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", DELTABOX_SAFE_PYTEST="1",
               DELTABOX_TEST_RUN_DIR=run_dir)
    env.pop(FAULT_ENV, None)
    # exFAT records no file ownership, so git refuses repositories that tests create there ("dubious ownership").
    # Trust ONLY this run's folder, for this process tree only (GIT_CONFIG_* environment, appended to any present).
    n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "safe.directory",
                f"GIT_CONFIG_VALUE_{n}": run_dir.replace("\\", "/") + "/*"})
    summ["run_dir"] = run_dir
    c_user_tmp = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Temp", "pytest-of-" + os.environ.get("USERNAME", "user"))
    summ["c_default_pytest_tmp_bytes_start"] = tree_bytes(c_user_tmp)
    st = _State(a, drive, run_dir, c_free0, t0)

    def on_signal(signum, frame):
        st.cancel = True
    old = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, getattr(signal, "SIGBREAK", signal.SIGINT))}
    trials, code, reason = [], None, None
    plan = ([(f"t{i:02d}", [node], os.path.join(base, f"t{i:02d}"), os.path.join(rep, f"console_t{i:02d}.txt"),
              os.path.join(rep, f"junit_t{i:02d}.xml")) for i, node in enumerate(a.trial)] if campaign else
            [("single", pargs, base, os.path.join(rep, "pytest_console.txt"), os.path.join(rep, "junit.xml"))])
    try:
        for label, targs, btemp, console, junit in plan:
            if code is not None or time.monotonic() > st.deadline - 1:
                trials.append({"label": label, "pytest_args": targs, "status": "NOT_STARTED"})
                if code is None:
                    code, reason = EXIT["timeout"], "TIMEOUT: campaign deadline reached before all trials started"
                continue
            limit = min(a.trial_timeout_s if campaign else a.timeout_s, st.deadline - time.monotonic())
            try:
                r = run_trial(st, label, targs, btemp, console, junit, env, limit)
            except JobError as e:
                r = {"label": label, "pytest_args": targs, "status": "STOPPED_INTERNAL", "reason": f"job object failure: {e}"}
                code, reason = EXIT["internal"], r["reason"]
            trials.append(r)
            print(f"safe_pytest: {label} {r['status']}" + (f" - {r.get('reason')}" if r.get("reason") else ""), flush=True)
            if r.get("stop"):
                code, reason = EXIT[r["stop"]], r["reason"]
    except BaseException as e:                                  # noqa: BLE001 - supervised trees are already killed
        code, reason = EXIT["internal"], f"INTERNAL: launcher exception {e!r}; supervised processes terminated"
        if st.partial is not None:
            trials.append(st.partial)
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    summ.update(trials=trials, charged_bytes=st.charged, run_dir_bytes_peak=st.peak, c_free_min=st.c_min,
                c_free_end=shutil.disk_usage("C:\\").free, c_default_pytest_tmp_bytes_end=tree_bytes(c_user_tmp))
    if not campaign and trials and "kill" in trials[0]:
        summ["kill"] = trials[0]["kill"]
    summ["job_assigned"] = all(t.get("job_assigned") for t in trials if t["status"] != "NOT_STARTED")
    if code is None:
        sts = [t["status"] for t in trials]
        if "MEMORY_LIMIT" in sts:
            code, reason = EXIT["memory"], "MEMORY: a trial reached the job commit limit"
        elif "TRIAL_TIMEOUT" in sts:
            code, reason = EXIT["timeout"], "TRIAL TIMEOUT: " + ", ".join(t["label"] for t in trials if t["status"] == "TRIAL_TIMEOUT")
        elif not campaign:
            rc = trials[0].get("pytest_returncode")
            code = rc
            reason = None if rc == 0 else f"pytest exit {rc}; run folder kept with the failed tests' diagnostics"
        elif any(s != "PASSED" for s in sts):
            code, reason = 1, "campaign finished; failed trials: " + ", ".join(t["label"] for t in trials if t["status"] != "PASSED")
        else:
            code = 0
    summ["pytest_returncode"] = trials[0].get("pytest_returncode") if trials else None
    if code == 0:
        rm_tree(base)
        rm_tree(tmp)
        summ["cleaned_after_pass"] = {"basetemp_removed": not os.path.exists(base), "tmp_removed": not os.path.exists(tmp)}
        return finish(0, "PASSED; bulk test output removed, report kept", run_dir)
    if os.path.isdir(base):
        summ["largest_preserved_test_dirs"] = sorted(((tree_bytes(os.path.join(base, d)), d) for d in os.listdir(base)),
                                                     reverse=True)[:10]
    if code in (EXIT["timeout"], EXIT["quota"], EXIT["c_protection"], EXIT["memory"], EXIT["cancelled"],
                EXIT["drive_lost"], EXIT["internal"]):
        reason += "; process tree terminated, run folder kept for diagnosis"
    return finish(code, reason, run_dir)


if __name__ == "__main__":
    sys.exit(main())
