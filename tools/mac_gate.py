#!/usr/bin/env python3
"""Mac speed gate for releases. Hosted Macs are too noisy, so it runs on a local Apple silicon Mac.

  python3 tools/mac_gate.py run     build, measure and write tools/mac-gate-result.json
  python3 tools/mac_gate.py check   fail unless that file is a pass for the engine in this commit

Commit the result file with the release. It is valid while the engine inputs and the baseline
do not change. `run` takes the shared quiet lock for a few minutes at a time and can take hours.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULT = os.path.join(ROOT, "tools", "mac-gate-result.json")
# Everything that can change the shipped engine. core/ includes the Blood version.
ENGINE_INPUTS = ("engine", "core", "package.lock", "workspace.blood", "scripts/build-mac-engine.sh")
SCENARIOS = ("startup", "classic", "hybrid", "stills", "tiled", "regions")
ROW_FIELDS = ("status", "old_median", "new_median", "paired_diff_median", "ci_low", "ci_high",
              "floor", "pass_limit", "decided_at_look")


def git(*args):
    return subprocess.run(["git", "-C", ROOT] + list(args), check=True,
                          capture_output=True, text=True).stdout


def inputs_hash():
    return hashlib.sha256(git("ls-tree", "-r", "HEAD", "--", *ENGINE_INPUTS).encode()).hexdigest()


def baseline_commit():
    with open(os.path.join(ROOT, "tools", "perf-baseline.json"), encoding="utf-8") as handle:
        return json.load(handle)["blood"]


def blood_version():
    with open(os.path.join(ROOT, "core", ".blood-version"), encoding="utf-8") as handle:
        return handle.read().strip()


def check():
    if not os.path.isfile(RESULT):
        return "there is no %s" % os.path.relpath(RESULT, ROOT)
    with open(RESULT, encoding="utf-8") as handle:
        result = json.load(handle)
    if result.get("engine_inputs_sha256") != inputs_hash():
        return "the engine inputs changed since the measurement"
    if result.get("baseline") != baseline_commit():
        return "the baseline in tools/perf-baseline.json changed since the measurement"
    if result.get("verdict") != "pass":
        return "the verdict is %r" % result.get("verdict")
    for scenario in SCENARIOS:
        status = result.get("scenarios", {}).get(scenario, {}).get("status")
        if status != "pass":
            return "scenario %s is %r" % (scenario, status)
    return None


def ensure_python_packages(work):
    try:
        import cryptography  # noqa: F401
        import PIL  # noqa: F401
        return
    except ImportError:
        pass
    venv = os.path.join(work, "venv")
    python = os.path.join(venv, "bin", "python")
    if os.path.abspath(sys.prefix) == os.path.abspath(venv):
        raise SystemExit("cryptography and pillow are missing from %s; delete it and retry" % venv)
    if not os.path.isfile(python):
        subprocess.run([sys.executable, "-m", "venv", venv], check=True)
    subprocess.run([python, "-m", "pip", "install", "--quiet", "cryptography", "pillow"], check=True)
    os.execv(python, [python] + sys.argv)


def build_engines(work, baseline):
    builder = os.path.join(ROOT, "scripts", "build-mac-engine.sh")
    new = os.path.join(work, "engine-new")
    old = os.path.join(work, "engine-baseline")
    subprocess.run([builder, ROOT, new], check=True)
    with tempfile.TemporaryDirectory(prefix="sidetab-baseline-") as source:
        archive = os.path.join(source, "baseline.tar")
        git("archive", "-o", archive, baseline)
        subprocess.run(["tar", "-xf", archive, "-C", source], check=True)
        subprocess.run([builder, source, old], check=True)
    return old, new


def default_quiet_lock():
    directory = os.path.join(os.environ.get("TMPDIR", "/tmp"), "opencode")
    return os.path.join(directory, "quiet.lock") if os.path.isdir(directory) else None


def scripted(baseline):
    found = subprocess.run(["git", "-C", ROOT, "grep", "-q", "SIDETAB_FAKE_SCENARIO", baseline, "--",
                            "engine/fake_source.blood", "engine/session_pipeline.blood"])
    return found.returncode == 0


def measure(old, new, scenario, work, quiet_lock, extra):
    out = os.path.join(work, "results-%s.json" % scenario)
    if os.path.exists(out):
        os.remove(out)
    command = [sys.executable, os.path.join(ROOT, "tools", "engine_compare.py"),
               "--old", old, "--new", new, "--gate", "--baseline-name", "blood",
               "--seconds", "2", "--port-base", "8460", "--scenarios", scenario, "--out", out]
    if quiet_lock:
        command += ["--quiet-lock", quiet_lock]
    code = subprocess.run(command + extra).returncode
    if not os.path.isfile(out):
        return 2, {"status": "broken", "pairs": 0, "rows": {}}
    with open(out, encoding="utf-8") as handle:
        section = json.load(handle)["scenarios"].get(scenario, {})
    rows = {key: {field: row[field] for field in ROW_FIELDS if field in row}
            for key, row in section.get("gate", {}).items() if row["status"] != "not_applicable"}
    return code, {"status": section.get("status", "broken"),
                  "pairs": section.get("rounds_measured", 0), "rows": rows}


def run(quiet_lock):
    if sys.platform != "darwin" or os.uname().machine != "arm64":
        raise SystemExit("the Mac gate needs an Apple silicon Mac")
    if git("status", "--porcelain", "--", *ENGINE_INPUTS).strip():
        raise SystemExit("commit or remove the changes in the engine inputs first")
    work = os.path.join(ROOT, "dist", "mac-gate")
    os.makedirs(work, exist_ok=True)
    ensure_python_packages(work)
    blood = os.path.expanduser("~/.blood/bin/blood")
    found = subprocess.run([blood, "--version"], check=True, capture_output=True, text=True).stdout.split()
    if found[1] != blood_version():
        raise SystemExit("Blood %s is installed, but the engine needs %s" % (found[1], blood_version()))
    measured_hash = inputs_hash()
    baseline = baseline_commit()
    old, new = build_engines(work, baseline)
    extra = ["--fake-scenario", "typing", "--capture-fps", "60"] if scripted(baseline) else []
    codes = []
    scenarios = {}
    for scenario in SCENARIOS:
        code, scenarios[scenario] = measure(old, new, scenario, work, quiet_lock, extra)
        codes.append(code)
    if inputs_hash() != measured_hash:
        raise SystemExit("the commit changed during the measurement; run again")
    statuses = [entry["status"] for entry in scenarios.values()]
    if all(code == 0 for code in codes):
        verdict, exit_code = "pass", 0
    elif "fail" in statuses:
        verdict, exit_code = "slower", 1
    elif "broken" in statuses:
        verdict, exit_code = "broken", 2
    else:
        verdict, exit_code = "inconclusive", 2
    with open(RESULT, "w", encoding="utf-8") as handle:
        json.dump({"engine_inputs_sha256": measured_hash, "baseline": baseline,
                   "blood_version": blood_version(), "verdict": verdict, "scenarios": scenarios},
                  handle, indent=1, sort_keys=True)
        handle.write("\n")
    print("Mac gate: %s; wrote %s" % (verdict, os.path.relpath(RESULT, ROOT)))
    return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "check"))
    parser.add_argument("--quiet-lock", default=default_quiet_lock(),
                        help="shared measurement lock (default: $TMPDIR/opencode/quiet.lock if present)")
    args = parser.parse_args()
    if args.command == "run":
        return run(args.quiet_lock)
    problem = check()
    if problem:
        print("Mac gate check failed: %s. Run `python3 tools/mac_gate.py run`." % problem)
        return 1
    print("Mac gate check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
