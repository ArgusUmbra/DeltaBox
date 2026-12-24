"""Bounded Android build for Delta Box M1 on the Windows workstation (stdlib only).

The Android recording drive stays with the phone and is never used here; E: (evidence backup) is never used.  Builds
run on C: with the project's own Gradle wrapper and the default Gradle user home (%USERPROFILE%\\.gradle), so the
already installed Gradle 8.13 distribution and cached dependencies are reused rather than duplicated.  Nothing
system-wide is changed: TEMP/TMP are inherited as they are.

Storage protection: the build starts only with at least FLOOR + NEED free on C:, C: free space is sampled every
second, and the whole Gradle process tree is stopped before C: falls below FLOOR.  The console log is bounded (head
and tail kept).  Never runs `clean`.  A successful debug APK is copied to android/apk_archive/ under a new name (never
overwritten), so earlier APKs are preserved.

  python android/tools/guarded_build.py [--floor-gib 2] [--need-gib 1.5] <gradle tasks and options...>
"""
import argparse
import collections
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)                                  # android/
GUARD_DIR = os.path.join(PROJECT, ".build-guard")                # bounded logs and summaries (git-ignored)
ARCHIVE = os.path.join(PROJECT, "apk_archive")                   # preserved APKs (git-ignored)
APK = os.path.join(PROJECT, "app", "build", "outputs", "apk", "debug", "app-debug.apk")
GIB = 2 ** 30
HEAD_LINES, TAIL_LINES = 400, 1500                               # bounded console record


def c_free():
    return shutil.disk_usage("C:\\").free


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def kill_tree(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--floor-gib", type=float, default=2.0, help="emergency C: reserve: the build is stopped before this")
    ap.add_argument("--need-gib", type=float, default=1.5, help="estimated build growth, required on top of the floor to start")
    ap.add_argument("tasks", nargs=argparse.REMAINDER, help="Gradle tasks and Gradle options, passed through unchanged")
    a = ap.parse_args(argv)
    if not a.tasks:
        ap.error("no Gradle task given")
    if any(t.lower().endswith("clean") for t in a.tasks):
        sys.exit("refused: this workflow never runs a Gradle clean")
    floor, need = int(a.floor_gib * GIB), int(a.need_gib * GIB)
    os.makedirs(GUARD_DIR, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = os.path.join(GUARD_DIR, f"build_{stamp}.log")
    summ_path = os.path.join(GUARD_DIR, f"build_{stamp}.json")
    free0 = c_free()
    summary = {"schema": "deltabox.android.guarded_build/1", "started_utc": stamp, "tasks": a.tasks, "c_free_start": free0,
               "floor_bytes": floor, "need_bytes": need, "gradle_user_home": os.environ.get("GRADLE_USER_HOME", "default (%USERPROFILE%\\.gradle)")}

    def finish(code, **kw):
        summary.update(kw, c_free_end=c_free(), finished_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                       exit_code=code)
        with open(summ_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=1)
        print(json.dumps({k: summary[k] for k in ("exit_code", "c_free_start", "c_free_min", "c_free_end", "reason")
                          if k in summary}))
        return code

    if free0 < floor + need:
        summary["c_free_min"] = free0
        return finish(20, reason=f"refused: C: free {free0} B < floor {floor} B + estimated need {need} B")

    env = dict(os.environ)
    env.setdefault("JAVA_HOME", r"C:\Program Files\Android\Android Studio\jbr")
    env.setdefault("ANDROID_HOME", os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk"))
    env.pop("DELTABOX_ANDROID_BUILD", None)                      # default project-local build directories on C:
    cmd = [os.path.join(PROJECT, "gradlew.bat"), "-p", PROJECT, "--console=plain", *a.tasks]
    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, cwd=PROJECT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    state = {"min": free0, "stopped": None}

    def monitor():
        while proc.poll() is None:
            f = c_free()
            state["min"] = min(state["min"], f)
            if f < floor and state["stopped"] is None:
                state["stopped"] = f"C: free {f} B fell below the {floor} B floor: build process tree stopped"
                kill_tree(proc.pid)
            time.sleep(1.0)

    th = threading.Thread(target=monitor, daemon=True)
    th.start()
    head, tail, n = [], collections.deque(maxlen=TAIL_LINES), 0
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        n += 1
        (head if len(head) < HEAD_LINES else tail).append(line)
        if line.startswith(("e: ", "w: ", "> Task", "BUILD", "FAILURE", "* What went wrong")) or "FAILED" in line:
            print(line[:300])
    code = proc.wait()
    th.join(3)
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("\n".join(head))
        if n > HEAD_LINES + TAIL_LINES:
            f.write(f"\n... {n - HEAD_LINES - len(tail)} lines omitted ...\n")
        f.write("\n" + "\n".join(tail) + "\n")
    summary.update(c_free_min=state["min"], growth_bytes=free0 - state["min"], log=log_path, lines=n,
                   elapsed_s=round(time.monotonic() - t0, 1))
    if state["stopped"]:
        return finish(23, reason=state["stopped"])
    if code != 0:
        return finish(code, reason="gradle failed")
    if any("assemble" in t.lower() for t in a.tasks) and os.path.isfile(APK):
        h = sha256(APK)
        os.makedirs(ARCHIVE, exist_ok=True)
        dst = os.path.join(ARCHIVE, f"app-debug_{stamp}_{h[:12]}.apk")
        with open(APK, "rb") as s, open(dst, "xb") as d:     # never overwrite an archived APK
            shutil.copyfileobj(s, d)
        summary.update(apk=APK, apk_sha256=h, apk_bytes=os.path.getsize(APK), apk_archived=dst)
    return finish(0, reason="ok")


if __name__ == "__main__":
    sys.exit(main())
