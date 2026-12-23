#!/usr/bin/env python3
"""Windows-runner smoke tests for the unzipped PC benchmark package."""
import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(TOOLS))

import win_support  # noqa: E402


def extract_package(zip_path, dest):
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts:
                raise RuntimeError("unsafe zip member %s" % name)
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)
    entries = list(dest.glob("*/Run-Sidetab-Bench.cmd"))
    if len(entries) != 1:
        raise RuntimeError("expected one Sidetab-PC-Bench folder in zip")
    return entries[0].parent


def outside_snapshot(base_dir):
    snap = win_support.snapshot_cleanliness(str(base_dir), {})
    env = os.environ
    temp = env.get("TEMP") or env.get("TMP") or ""
    appdata = env.get("APPDATA") or ""
    localappdata = env.get("LOCALAPPDATA") or ""
    startup = os.path.join(appdata, r"Microsoft\Windows\Start Menu\Programs\Startup")
    programdata = env.get("ProgramData") or r"C:\ProgramData"
    snap["files"] = {
        "temp_sidetab_named": win_support.snapshot_file_tree(temp, max_files=500, name_contains="sidetab"),
        "appdata_sidetab": win_support.snapshot_file_tree(os.path.join(appdata, "Sidetab")),
        "localappdata_sidetab": win_support.snapshot_file_tree(os.path.join(localappdata, "Sidetab")),
        "startup_folder": win_support.snapshot_file_tree(startup),
    }
    snap["named"] = win_support.snapshot_named_files([
        ("nvdrs0", os.path.join(programdata, "NVIDIA Corporation", "Drs", "nvdrsdb0.bin")),
        ("nvdrs1", os.path.join(programdata, "NVIDIA Corporation", "Drs", "nvdrsdb1.bin")),
    ])
    return snap


def compare_snapshots(before, after):
    diffs = []
    for section in ("registry", "files", "named"):
        b = before.get(section, {})
        a = after.get(section, {})
        for key in sorted(set(b) | set(a)):
            if b.get(key) != a.get(key):
                diffs.append("%s/%s" % (section, key))
    return diffs


def run_entry(package_dir, env_extra=None, timeout=1200):
    env = os.environ.copy()
    env["SIDETAB_NO_GPU_PROFILE"] = "1"
    if env_extra:
        env.update(env_extra)
    started = time.perf_counter()
    proc = subprocess.run(
        ["cmd.exe", "/c", "Run-Sidetab-Bench.cmd", "--no-pause"],
        cwd=str(package_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    elapsed = time.perf_counter() - started
    return proc, elapsed


def check_result_zip(package_dir, expected_error_part=None, fast=False):
    result_zip = Path(package_dir) / "sidetab-benchmark-result.zip"
    if not result_zip.is_file():
        raise AssertionError("result zip was not created")
    with zipfile.ZipFile(result_zip) as archive:
        names = set(archive.namelist())
        assert "result.json" in names, "result.json missing from zip"
        assert "summary.txt" in names, "summary.txt missing from zip"
        result = json.loads(archive.read("result.json").decode("utf-8"))
        summary = archive.read("summary.txt").decode("utf-8")
    for part in ("system", "engines", "roles", "capture", "regions", "encoders", "timers", "cleanliness"):
        assert part in result.get("parts", {}), "part %s missing" % part
    assert result.get("status") == "complete", "status not complete"
    clean = result["parts"]["cleanliness"]
    assert clean.get("ok") is True, "cleanliness check failed: %s (%s other HKCU Run changes, diffs %s)" % (
        clean.get("error"), (clean.get("data") or {}).get("other_hkcu_run_changes"),
        (clean.get("data") or {}).get("outside_differences"))
    if expected_error_part:
        part = result["parts"][expected_error_part]
        assert part.get("ok") is False, "forced part %s did not report failure" % expected_error_part
        assert "forced failure" in (part.get("error") or ""), "forced part error missing"
        other_ok = [name for name, p in result["parts"].items()
                    if name != expected_error_part and p.get("ok")]
        assert other_ok, "no other part succeeded"
    assert "Capture variant recommendation:" in summary
    assert "Regions default recommendation:" in summary
    print(summary)
    return result, result_zip


def registry_diff_detail(before, after, key):
    related, unrelated = win_support.registry_changes(
        (before.get("registry", {}) or {}).get(key),
        (after.get("registry", {}) or {}).get(key))
    return "related=%s unrelated=%s" % (related[:10], unrelated[:10])


def snapshot_compare(package_dir, before):
    after = outside_snapshot(package_dir)
    diffs = []
    details = []
    for diff in compare_snapshots(before, after):
        if diff == "registry/hkcu_run":
            related, unrelated = win_support.registry_changes(
                (before.get("registry", {}) or {}).get("hkcu_run"),
                (after.get("registry", {}) or {}).get("hkcu_run"))
            if not related:
                if unrelated:
                    print("HKCU Run changed by another program during the run (not Sidetab): %s" %
                          ", ".join(unrelated[:10]))
                continue
            details.append("hkcu_run: related=%s" % ", ".join(related[:10]))
        elif diff.startswith("registry/"):
            key = diff.split("/", 1)[1]
            details.append("%s: %s" % (key, registry_diff_detail(before, after, key)))
        diffs.append(diff)
    if diffs:
        raise AssertionError("outside changes detected: %s; %s" % (", ".join(diffs), "; ".join(details)))
    leftover = [p for p in win_support.processes_under(str(package_dir)) if p["pid"] != os.getpid()]
    if leftover:
        raise AssertionError("leftover processes: %s" % leftover)
    print("outside snapshot clean: no Sidetab registry, file or process leftovers")


def mode_extract(args):
    folder = extract_package(args.zip, args.dest)
    print(folder)


def mode_run_main(args):
    package_dir = Path(args.folder)
    before = outside_snapshot(package_dir)
    proc, elapsed = run_entry(package_dir, timeout=args.timeout)
    print(proc.stdout[-4000:])
    if proc.returncode != 0:
        print(proc.stderr[-4000:], file=sys.stderr)
        raise AssertionError("entry exited with code %s" % proc.returncode)
    result, result_zip = check_result_zip(package_dir)
    print("entry runtime %.1fs" % elapsed)
    snapshot_compare(package_dir, before)
    if args.artifact_dir:
        out = Path(args.artifact_dir)
        out.mkdir(parents=True, exist_ok=True)
        shutil.copy2(result_zip, out / "sidetab-benchmark-result.zip")
        (out / "summary.txt").write_text(
            (Path(package_dir) / "sidetab-bench-result" / "summary.txt").read_text(
                encoding="utf-8", errors="replace"), encoding="utf-8")
        (out / "entry.log").write_text(proc.stdout, encoding="utf-8", errors="replace")


def mode_force_fail(args):
    package_dir = Path(args.folder)
    before = outside_snapshot(package_dir)
    env_extra = {"SIDETAB_BENCH_FORCE_FAIL": args.part}
    if args.fast:
        env_extra["SIDETAB_BENCH_FAST"] = "1"
    proc, elapsed = run_entry(package_dir, env_extra=env_extra, timeout=args.timeout)
    print(proc.stdout[-2500:])
    if proc.returncode != 0:
        print(proc.stderr[-2500:], file=sys.stderr)
        raise AssertionError("forced-fail entry exited with code %s" % proc.returncode)
    snapshot_compare(package_dir, before)
    result, _ = check_result_zip(package_dir, expected_error_part=args.part, fast=args.fast)
    print("forced failure recorded after %.1fs; other parts still present" % elapsed)


def close_console_window(console_pid):
    code = (
        "import ctypes, sys\n"
        "k = ctypes.windll.kernel32\n"
        "k.FreeConsole()\n"
        "if not k.AttachConsole(int(sys.argv[1])):\n"
        "    sys.exit(2)\n"
        "hwnd = k.GetConsoleWindow()\n"
        "k.FreeConsole()\n"
        "if not hwnd:\n"
        "    sys.exit(3)\n"
        "ctypes.windll.user32.PostMessageW(hwnd, 0x0112, 0xF060, 0)\n"
    )
    r = subprocess.run([sys.executable, "-c", code, str(console_pid)], timeout=10)
    if r.returncode != 0:
        raise AssertionError("could not close console window (code %s)" % r.returncode)


def console_break(console_pid):
    code = (
        "import ctypes, sys, time\n"
        "from ctypes import wintypes\n"
        "k = ctypes.windll.kernel32\n"
        "k.FreeConsole()\n"
        "if not k.AttachConsole(int(sys.argv[1])):\n"
        "    sys.exit(2)\n"
        "HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)\n"
        "def ignore(event):\n"
        "    return True\n"
        "handler = HANDLER(ignore)\n"
        "k.SetConsoleCtrlHandler.argtypes = [HANDLER, wintypes.BOOL]\n"
        "k.SetConsoleCtrlHandler.restype = wintypes.BOOL\n"
        "if not k.SetConsoleCtrlHandler(handler, True):\n"
        "    sys.exit(3)\n"
        "k.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]\n"
        "k.GenerateConsoleCtrlEvent.restype = wintypes.BOOL\n"
        "ok = k.GenerateConsoleCtrlEvent(1, 0)\n"
        "time.sleep(0.3)\n"
        "k.FreeConsole()\n"
        "sys.exit(0 if ok else 4)\n"
    )
    r = subprocess.run([sys.executable, "-c", code, str(console_pid)], timeout=10)
    return r.returncode == 0


def terminate_runner(cmd_pid, package_dir):
    for p in win_support.processes_under(str(package_dir)):
        if p.get("ppid") == cmd_pid and p["name"].lower() == "python.exe":
            subprocess.run(["taskkill", "/F", "/PID", str(p["pid"])], capture_output=True)
            return p["pid"]
    return None


def mode_console_close(args):
    package_dir = Path(args.folder)
    before = outside_snapshot(package_dir)
    env = os.environ.copy()
    env["SIDETAB_NO_GPU_PROFILE"] = "1"
    if args.fast:
        env["SIDETAB_BENCH_FAST"] = "1"
    creation = 0x00000010  # CREATE_NEW_CONSOLE
    proc = subprocess.Popen(
        ["cmd.exe", "/c", "Run-Sidetab-Bench.cmd", "--no-pause"],
        cwd=str(package_dir), env=env, creationflags=creation)

    def remaining():
        return [p for p in win_support.processes_under(str(package_dir))
                if p["pid"] != os.getpid()]

    def wait_for_end(seconds):
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            if not remaining():
                return True
            time.sleep(0.2)
        return not remaining()

    started = time.perf_counter()
    saw_child = False
    while time.perf_counter() - started < 120:
        if proc.poll() is not None:
            raise AssertionError("runner exited before console close test could act")
        children = remaining()
        if any(p["name"].lower() in ("sidetab-engine-new.exe", "sidetab-engine-old.exe",
                                     "sidetab-bench-native.exe") for p in children):
            saw_child = True
            time.sleep(1.0)
            break
        time.sleep(0.2)
    if not saw_child:
        raise AssertionError("no benchmark child process appeared in time")
    how = "console window close"
    close_error = None
    try:
        close_console_window(proc.pid)
    except Exception as error:
        close_error = str(error)
    if not wait_for_end(3.0):
        how = "console Ctrl-Break"
        print("console window message did not end the job%s; sending Ctrl-Break to the console" % (
            " (%s)" % close_error if close_error else ""))
        if not console_break(proc.pid):
            print("console Ctrl-Break helper did not confirm the event")
        if not wait_for_end(10.0):
            how = "runner terminated directly (job object)"
            runner_pid = terminate_runner(proc.pid, package_dir)
            if runner_pid is not None:
                print("console Ctrl-Break did not end the job; terminated runner pid %s directly" % runner_pid)
            else:
                print("console Ctrl-Break did not end the job; no runner process was found to terminate")
            wait_for_end(10.0)
    if proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(0.5)
    children = remaining()
    if children:
        for p in children:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(p["pid"])], capture_output=True)
            except Exception:
                pass
        raise AssertionError("children survived console end via %s: %s" % (how, children))
    snapshot_compare(package_dir, before)
    print("console ended half-way via %s: all child processes ended by the job object, no leftovers" % how)
    # The partial work/result folders are inside the package folder and are expected; remove them
    # only so the next CI step starts from a clean copy of the same extracted folder if reused.
    for name in ("sidetab-bench-work", "sidetab-bench-result"):
        shutil.rmtree(package_dir / name, ignore_errors=True)



def mode_loopback(args):
    package_dir = Path(args.folder)
    import tempfile
    base_tmp = Path(tempfile.mkdtemp(prefix="sidetab-loopback-"))
    try:
        for index, (label, engine) in enumerate((
            ("new", package_dir / "engines" / "sidetab-engine-new.exe"),
            ("old", package_dir / "engines" / "sidetab-engine-old.exe"),
        )):
            port = 7998 + index
            data_dir = base_tmp / label
            env = os.environ.copy()
            env["SIDETAB_BIND_LOOPBACK"] = "1"
            env["SIDETAB_NO_GPU_PROFILE"] = "1"
            proc = subprocess.Popen(
                [str(engine), "--control-stdio", "--fake-source", "--no-bonjour",
                 "--port", str(port), "--data-dir", str(data_dir)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, env=env, creationflags=0x08000000)
            ready = False
            deadline = time.perf_counter() + 15.0
            while time.perf_counter() < deadline:
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("event") == "ready":
                    ready = True
                    break
            if not ready:
                proc.kill()
                raise AssertionError("%s engine did not become ready for loopback check" % label)
            try:
                out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True,
                                     text=True, timeout=10).stdout
                listeners = []
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) >= 4 and parts[0] == "TCP" and parts[3] == "LISTENING" and                             parts[1].endswith(":%d" % port):
                        listeners.append(parts[1])
                if not listeners:
                    raise AssertionError("%s engine did not listen on port %d" % (label, port))
                for addr in listeners:
                    if addr.startswith("0.0.0.0:") or addr.startswith("[::]:") or addr.startswith("*:"):
                        raise AssertionError("%s engine listens on all interfaces: %s" % (label, addr))
                print("%s engine listeners: %s" % (label, ", ".join(listeners)))
            finally:
                try:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=5)
    finally:
        shutil.rmtree(base_tmp, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("extract")
    p.add_argument("zip")
    p.add_argument("dest")
    p = sub.add_parser("run-main")
    p.add_argument("folder")
    p.add_argument("--artifact-dir", default="")
    p.add_argument("--timeout", type=float, default=1200)
    p = sub.add_parser("force-fail")
    p.add_argument("folder")
    p.add_argument("--part", default="timers")
    p.add_argument("--fast", action="store_true")
    p.add_argument("--timeout", type=float, default=900)
    p = sub.add_parser("console-close")
    p.add_argument("folder")
    p.add_argument("--fast", action="store_true")
    p = sub.add_parser("loopback-check")
    p.add_argument("folder")
    args = parser.parse_args(argv)
    {
        "extract": mode_extract,
        "run-main": mode_run_main,
        "force-fail": mode_force_fail,
        "console-close": mode_console_close,
        "loopback-check": mode_loopback,
    }[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
