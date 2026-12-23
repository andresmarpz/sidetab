#!/usr/bin/env python3
"""Run the panel's headless end-to-end check against a real fake-source engine.

The panel check binary (`panel_check`) starts the real State backend and Workers, launches the
engine with `--fake-source --no-bonjour`, drives `tools/probe.py` and checks Ready, the pairing
card and answer, live stats, a settings change reaching the engine, disconnect, engine
kill/restart/back-off and clean quit with no process left.

Usage:
    python3 tools/panel_check.py --panel PATH --engine PATH [--python PATH] [--port 7980]
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.join(HERE, "probe.py")
PORT_MIN = 7980
PORT_MAX = 7989
TIMEOUT = 120.0


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--panel", required=True, help="path to the panel_check executable")
    ap.add_argument("--engine", required=True, help="path to the engine executable")
    ap.add_argument("--python", default=sys.executable, help="Python with probe.py dependencies")
    ap.add_argument("--port", type=int, default=7980, help="port 7980..7989")
    ap.add_argument("--work-dir", default=None, help="keep temp run folder at this path")
    args = ap.parse_args(argv)
    if not 1 <= args.port <= 65535:
        ap.error("--port must be between 1 and 65535")
    if not PORT_MIN <= args.port <= PORT_MAX:
        ap.error("--port must be between %d and %d" % (PORT_MIN, PORT_MAX))
    for name, path in (("panel", args.panel), ("engine", args.engine), ("python", args.python)):
        if not os.path.isfile(path):
            print("FAIL: %s not found at %s" % (name, os.path.abspath(path)), file=sys.stderr)
            return 1
    if not os.path.isfile(PROBE):
        print("FAIL: probe.py not found at %s" % PROBE, file=sys.stderr)
        return 1

    root = args.work_dir or tempfile.mkdtemp(prefix="sidetab-panel-check-")
    if args.work_dir:
        shutil.rmtree(root, ignore_errors=True)
        os.makedirs(root, exist_ok=True)
    home = os.path.join(root, "home")
    appdata = os.path.join(root, "appdata")
    os.makedirs(home, exist_ok=True)
    os.makedirs(appdata, exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = home
    env["USERPROFILE"] = home
    env["APPDATA"] = appdata

    cmd = [
        os.path.abspath(args.panel),
        "--engine", os.path.abspath(args.engine),
        "--python", os.path.abspath(args.python),
        "--probe", PROBE,
        "--work-dir", root,
        "--port", str(args.port),
    ]
    try:
        proc = subprocess.run(cmd, env=env, text=True, encoding="utf-8", errors="replace",
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        if exc.stdout:
            sys.stdout.write(exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace"))
        print("FAIL: panel check timed out after %.0fs (logs %s)" % (TIMEOUT, root), file=sys.stderr)
        return 1
    except OSError as exc:
        print("FAIL: could not run panel check: %s" % exc, file=sys.stderr)
        return 1
    sys.stdout.write(proc.stdout)
    if proc.returncode != 0:
        print("FAIL: panel check exited %d (logs %s)" % (proc.returncode, root), file=sys.stderr)
        return 1
    print("panel_check: PASS (logs %s)" % root)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
