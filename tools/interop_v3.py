#!/usr/bin/env python3
"""End-to-end v3 pairing interop driver (docs/pairing.md, pairing-v3 §10.2).

Two modes:

    python3 tools/interop_v3.py --engine PATH [--windows] [--python PY] [--case NAME ...] [--keep]
    python3 tools/interop_v3.py --fakehost [--python PY] [--case NAME ...] [--keep]

Engine mode spawns the engine with `--control-stdio` on port 7999 and drives its control
protocol (`pairQR`, `pair`, `forget`, `quit`) while running `tools/probe.py` against it.
Fakehost mode runs `tools/probe.py` against `tools/fakehost.py` on port 7997 and feeds y/n
answers on the host's stdin where the case needs the computer's click.

Every case prints `PASS <name>` or `FAIL <name>: <why>`, then a summary. Exit code 0 only if
every selected case passed.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.join(HERE, "probe.py")
FAKEHOST = os.path.join(HERE, "fakehost.py")
ENGINE_PORT = 7999
FAKEHOST_PORT = 7997


class Fail(Exception):
    pass


def compact(obj):
    return json.dumps(obj, separators=(",", ":"))


def parse_json(line):
    try:
        value = json.loads(line)
    except (ValueError, TypeError):
        return None
    return value


class Run:
    """A subprocess whose stdout is split into lines and searchable from other threads."""

    def __init__(self, argv, stdin=False):
        self.argv = argv
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.lines = []
        self.stderr_lines = []
        self.condition = threading.Condition()
        self.returncode = None
        self._threads = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _read_stdout(self):
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            with self.condition:
                self.lines.append(line)
                self.condition.notify_all()
        with self.condition:
            self.condition.notify_all()

    def _read_stderr(self):
        for line in self.proc.stderr:
            with self.condition:
                self.stderr_lines.append(line.rstrip("\n"))

    def marker(self):
        with self.condition:
            return len(self.lines)

    def lines_since(self, marker):
        with self.condition:
            return list(self.lines[marker:])

    def wait_line(self, predicate, timeout=10.0, after=0, what="a log line"):
        deadline = time.monotonic() + timeout
        index = after
        with self.condition:
            while True:
                while index < len(self.lines):
                    line = self.lines[index]
                    index += 1
                    if predicate(line):
                        return line
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Fail("timed out waiting for %s" % what)
                self.condition.wait(remaining)

    def wait_event(self, name, pred=None, timeout=10.0, after=0):
        def matches(line):
            event = parse_json(line)
            if not isinstance(event, dict) or event.get("event") != name:
                return False
            return pred is None or pred(event)

        line = self.wait_line(matches, timeout=timeout, after=after,
                              what="event %s on stdout" % name)
        return parse_json(line)

    def write(self, text):
        try:
            self.proc.stdin.write(text + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            raise Fail("process stdin is closed")

    def wait(self, timeout=90.0):
        try:
            self.returncode = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop()
            raise Fail("timed out after %.0fs" % timeout)
        return self.returncode

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.returncode = self.proc.returncode

    def stderr_text(self):
        with self.condition:
            return "\n".join(self.stderr_lines)

    def stdout_tail(self, count=4):
        with self.condition:
            return " | ".join(self.lines[-count:])


class ProbeRun(Run):
    def __init__(self, argv):
        super().__init__(argv)


class Engine(Run):
    def __init__(self, path, data_dir, wifi, ttl, windows):
        argv = [
            path, "--control-stdio", "--data-dir", data_dir, "--port", str(ENGINE_PORT),
            "--serial", "7", "--no-bonjour", "--qr-ttl-seconds", str(ttl),
        ]
        if wifi:
            argv.append("--treat-loopback-as-wifi")
        if windows:
            argv += ["--fake-source", "--software-encoder"]
        super().__init__(argv, stdin=True)
        self.wait_event("ready", timeout=20)

    def send(self, obj):
        self.write(compact(obj))

    def quit(self):
        self.send({"cmd": "quit"})
        return self.wait(timeout=5)


class FakeHost(Run):
    def __init__(self, python, id_dir, flags):
        argv = [python, FAKEHOST, "--port", str(FAKEHOST_PORT), "--host", "127.0.0.1",
                "--id-dir", id_dir] + flags
        super().__init__(argv, stdin=True)
        self.wait_line(lambda line: line.startswith("listening on"), timeout=20,
                       what="fakehost to listen")
        self.qr_uri = None
        if "--qr-token" in flags:
            line = self.wait_line(lambda line: line.startswith("QR_URI "), timeout=10,
                                  what="fakehost QR URI")
            self.qr_uri = line[len("QR_URI "):]

    def answer(self, accept):
        self.write("y" if accept else "n")


class Ctx:
    def __init__(self, mode, python, engine_path=None, windows=False, keep=False):
        self.mode = mode
        self.python = python
        self.engine_path = engine_path
        self.windows = windows
        self.keep = keep
        self.tmp = tempfile.mkdtemp(prefix="sidetab-interop-")
        self.engine = None
        self.engine_key = None
        self.host = None
        self.host_key = None
        self.host_flags = None
        self.probe_dirs = {}
        self.secrets = set()
        self.ids = {}
        self.last_probe_at = 0.0

    # --- process plumbing -------------------------------------------------

    def start_engine(self, key, wifi, ttl=120):
        if self.engine is not None:
            if self.engine_key == key:
                return self.engine
            self.stop_engine()
        data_dir = os.path.join(self.tmp, "engine-" + key)
        os.makedirs(data_dir, exist_ok=True)
        self.engine = Engine(self.engine_path, data_dir, wifi, ttl, self.windows)
        self.engine_key = key
        return self.engine

    def stop_engine(self):
        engine = self.engine
        self.engine = None
        self.engine_key = None
        if engine is None:
            return
        rc = engine.quit()
        self.check_stderr_secrets(engine, "engine")
        if rc != 0:
            raise Fail("engine exited %s on quit (want 0)" % rc)

    def start_host(self, key, flags):
        if self.host is not None:
            if self.host_key == key:
                return self.host
            self.stop_host()
        id_dir = os.path.join(self.tmp, "host-" + key)
        os.makedirs(id_dir, exist_ok=True)
        self.host = FakeHost(self.python, id_dir, flags)
        self.host_key = key
        self.host_flags = flags
        return self.host

    def stop_host(self):
        host = self.host
        self.host = None
        self.host_key = None
        if host is None:
            return
        self.check_stderr_secrets(host, "fakehost")
        host.stop()

    def host_id_dir(self, key):
        return os.path.join(self.tmp, "host-" + key)

    def probe_dir(self, name):
        if name in self.probe_dirs:
            return self.probe_dirs[name]
        path = os.path.join(self.tmp, "probe-" + name)
        os.makedirs(path, exist_ok=True)
        self.probe_dirs[name] = path
        return path

    def probe_argv(self, args, data_dir):
        port = ENGINE_PORT if self.mode == "engine" else FAKEHOST_PORT
        seconds = "1" if self.mode == "engine" else "2"
        return [self.python, PROBE, "--host", "127.0.0.1", "--port", str(port),
                "--data-dir", data_dir, "--standby", "--seconds", seconds] + args

    def probe(self, args, data_dir, background=False, timeout=90.0, space=True):
        if self.mode == "engine" and space:
            delay = 1.2 - (time.monotonic() - self.last_probe_at)
            if delay > 0:
                time.sleep(delay)
        self.last_probe_at = time.monotonic()
        run = ProbeRun(self.probe_argv(args, data_dir))
        if not background:
            run.wait(timeout=timeout)
            self.check_probe(run)
        return run

    def check_probe(self, run):
        self.check_stderr_secrets(run, "probe")
        for line in run.lines:
            if line.startswith("PAIR_CODE "):
                code = line[len("PAIR_CODE "):].strip()
                self.secrets.add(code)
                self.secrets.add(code.replace(" ", ""))
        stderr = run.stderr_text()
        for secret in self.secrets:
            if secret and secret in stderr:
                raise Fail("probe stderr leaked a pairing secret")

    def check_stderr_secrets(self, run, label):
        stderr = run.stderr_text()
        for secret in self.secrets:
            if secret and secret in stderr:
                raise Fail("%s stderr leaked a pairing secret" % label)

    def cleanup(self):
        try:
            if self.engine is not None:
                self.stop_engine()
        except Fail:
            pass
        self.stop_host()
        if self.keep:
            print("KEEP %s" % self.tmp)
        else:
            shutil.rmtree(self.tmp, ignore_errors=True)


# --- assertion helpers ----------------------------------------------------


def expect_rc(run, rc, note=""):
    if run.returncode != rc:
        raise Fail("%sexit %s, want %s: %s" % (note, run.returncode, rc, run.stdout_tail()))


def expect_line(run, prefix, contains=None):
    for line in run.lines:
        if line.startswith(prefix) and (contains is None or contains in line):
            return line
    raise Fail("missing %r%s: %s" % (prefix, " with %r" % contains if contains else "",
                                     run.stdout_tail()))


def probe_client_id(run):
    line = run.wait_line(lambda l: l.startswith("HANDSHAKE "), timeout=20)
    match = re.search(r"client_id=([0-9a-f]{32})", line)
    if match is None:
        raise Fail("probe HANDSHAKE has no client id")
    return match.group(1)


def probe_pair_code(run):
    line = run.wait_line(lambda l: l.startswith("PAIR_CODE "), timeout=20)
    return line[len("PAIR_CODE "):].strip()


def assert_no_event(run, name, after, settle=0.0):
    if settle > 0:
        time.sleep(settle)
    for line in run.lines_since(after):
        event = parse_json(line)
        if isinstance(event, dict) and event.get("event") == name:
            raise Fail("unexpected %s event: %s" % (name, compact(event)))


def trusted_contains(event, client_id):
    return any(client.get("id") == client_id for client in event.get("clients", []))


def remember_secret(ctx, uri, token=None):
    ctx.secrets.add(uri)
    if token:
        ctx.secrets.add(token)
    match = re.search(r"[?&]t=([A-Za-z0-9_-]{22})", uri)
    if match:
        ctx.secrets.add(match.group(1))


# --- QR helpers -----------------------------------------------------------


def new_qr_uri(ctx):
    """Create a token on the running host/engine and return the URI."""
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        engine.send({"cmd": "pairQR"})
        event = engine.wait_event("pairQR", after=marker)
        if event.get("error"):
            raise Fail("pairQR error: %s" % event["error"])
        uri = event.get("uri")
        if not uri:
            raise Fail("pairQR returned no uri: %s" % compact(event))
        remember_secret(ctx, uri)
        return uri, marker
    host = ctx.host
    if host is None or host.qr_uri is None:
        raise Fail("fakehost was started without --qr-token")
    remember_secret(ctx, host.qr_uri)
    return host.qr_uri, host.marker()


def wait_qr_expired(run, reason, after=0, timeout=10.0):
    event = run.wait_event("pairQR", pred=lambda e: e.get("expired") is True,
                           timeout=timeout, after=after)
    if reason and event.get("reason") != reason:
        raise Fail("pairQR expired reason %r, want %r" % (event.get("reason"), reason))


# --- cases ----------------------------------------------------------------


def case_qr_ok(ctx):
    if ctx.mode == "engine":
        ctx.start_engine("wifi", wifi=True)
        marker = ctx.engine.marker()
        engine = ctx.engine
        engine.send({"cmd": "pairQR"})
        event = engine.wait_event("pairQR", after=marker)
        if event.get("error") or not event.get("uri"):
            raise Fail("pairQR failed: %s" % compact(event))
        uri = event["uri"]
        remember_secret(ctx, uri)
        ctx.ids["qr_uri"] = uri
    else:
        ctx.start_host("qr1", ["--treat-loopback-as-wifi", "--qr-token", "auto",
                               "--pair", "accept"])
        uri = ctx.host.qr_uri
        remember_secret(ctx, uri)
        ctx.ids["qr_uri"] = uri
        marker = ctx.host.marker()

    run = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_ok"))
    expect_rc(run, 0)
    expect_line(run, "PAIRED ", "method=qr")
    expect_line(run, "PAIRED ", "reason=qr")
    client_id = probe_client_id(run)
    ctx.ids["qr_ok"] = client_id

    if ctx.mode == "engine":
        done = ctx.engine.wait_event("pairDone", after=marker,
                                     pred=lambda e: e.get("accept") is True)
        if done.get("method") != "qr" or done.get("reason") != "qr":
            raise Fail("pairDone %s" % compact(done))
        trusted = ctx.engine.wait_event("trusted", after=marker)
        if not trusted_contains(trusted, client_id):
            raise Fail("trusted does not contain the probe id")
        assert_no_event(ctx.engine, "pairRequest", marker)
    else:
        done = ctx.host.wait_event("pairDone", after=marker,
                                   pred=lambda e: e.get("accept") is True)
        if done.get("method") != "qr" or done.get("reason") != "qr":
            raise Fail("pairDone %s" % compact(done))
        trusted = ctx.host.wait_event("trusted", after=marker)
        if not trusted_contains(trusted, client_id):
            raise Fail("trusted does not contain the probe id")
        assert_no_event(ctx.host, "pairRequest", marker)


def case_qr_reconnect(ctx):
    data_dir = ctx.probe_dir("qr_ok")
    marker = ctx.engine.marker() if ctx.mode == "engine" else ctx.host.marker()
    run = ctx.probe([], data_dir)
    expect_rc(run, 0)
    expect_line(run, "HANDSHAKE ", "known=True")
    for line in run.lines:
        if line.startswith("PAIRED "):
            raise Fail("reconnect sent PAIR_REQUEST")
    if ctx.mode == "engine":
        assert_no_event(ctx.engine, "pairRequest", marker)
    else:
        assert_no_event(ctx.host, "pairRequest", marker)


def case_qr_reuse(ctx):
    uri = ctx.ids.get("qr_uri")
    if uri is None or (ctx.mode == "fakehost" and ctx.host_key != "qr1"):
        if ctx.mode == "engine":
            engine = ctx.start_engine("wifi", wifi=True)
            marker = engine.marker()
            engine.send({"cmd": "pairQR"})
            uri = engine.wait_event("pairQR", after=marker)["uri"]
            remember_secret(ctx, uri)
        else:
            ctx.start_host("qr3", ["--treat-loopback-as-wifi", "--qr-token", "auto",
                                   "--pair", "accept"])
            uri = ctx.host.qr_uri
            remember_secret(ctx, uri)
        first = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_reuse_first"))
        expect_rc(first, 0)
    if ctx.mode == "fakehost" and ctx.host is None:
        ctx.start_host("qr1", ["--treat-loopback-as-wifi", "--qr-token", "auto",
                               "--pair", "accept"])
    second = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_reuse"))
    expect_rc(second, 4)
    expect_line(second, "PAIR_REJECTED ", "reason=qr code expired or invalid")


def case_qr_wrong_token(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        engine.send({"cmd": "pairQR"})
        uri = engine.wait_event("pairQR", after=marker)["uri"]
        remember_secret(ctx, uri)
        host_run = engine
        host_marker = marker
    else:
        ctx.start_host("qr4", ["--treat-loopback-as-wifi", "--qr-token", "auto",
                               "--pair", "accept"])
        uri = ctx.host.qr_uri
        remember_secret(ctx, uri)
        host_run = ctx.host
        host_marker = ctx.host.marker()

    for index in range(5):
        run = ctx.probe(["--qr-uri", uri, "--qr-bad-token"],
                        ctx.probe_dir("qr_wrong_token_%d" % index))
        expect_rc(run, 4)
        expect_line(run, "PAIR_REJECTED ", "reason=qr code expired or invalid")
    wait_qr_expired(host_run, "too many failed attempts", after=host_marker)
    final = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_wrong_token_final"))
    expect_rc(final, 4)


def case_qr_wrong_transcript(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        engine.send({"cmd": "pairQR"})
        uri = engine.wait_event("pairQR", after=marker)["uri"]
        remember_secret(ctx, uri)
    else:
        ctx.start_host("qr5", ["--treat-loopback-as-wifi", "--qr-token", "auto",
                               "--pair", "accept"])
        uri = ctx.host.qr_uri
        remember_secret(ctx, uri)

    wrong = ctx.probe(["--qr-uri", uri, "--qr-wrong-transcript"],
                      ctx.probe_dir("qr_wrong_transcript_bad"))
    expect_rc(wrong, 4)
    expect_line(wrong, "PAIR_REJECTED ", "reason=qr code expired or invalid")
    good = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_wrong_transcript_good"))
    expect_rc(good, 0)
    expect_line(good, "PAIRED ", "method=qr")


def case_qr_expired(ctx):
    if ctx.mode == "engine":
        ctx.stop_engine()
        engine = ctx.start_engine("wifi", wifi=True, ttl=2)
        marker = engine.marker()
        engine.send({"cmd": "pairQR"})
        event = engine.wait_event("pairQR", after=marker)
        uri = event["uri"]
        remember_secret(ctx, uri)
        wait_qr_expired(engine, "timed out", after=marker, timeout=10)
        time.sleep(3.2)
        run = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_expired"))
        expect_rc(run, 4)
        expect_line(run, "PAIR_REJECTED ", "reason=qr code expired or invalid")
        ctx.stop_engine()
    else:
        ctx.start_host("qr6", ["--treat-loopback-as-wifi", "--qr-token", "auto",
                               "--qr-ttl", "2", "--pair", "accept"])
        uri = ctx.host.qr_uri
        remember_secret(ctx, uri)
        marker = ctx.host.marker()
        time.sleep(3.2)
        run = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_expired"))
        expect_rc(run, 4)
        wait_qr_expired(ctx.host, "timed out", after=marker, timeout=10)


def case_qr_cancel(ctx):
    engine = ctx.start_engine("wifi", wifi=True)
    marker = engine.marker()
    engine.send({"cmd": "pairQR"})
    uri = engine.wait_event("pairQR", after=marker)["uri"]
    remember_secret(ctx, uri)
    engine.send({"cmd": "cancelPairQR"})
    run = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_cancel"))
    expect_rc(run, 4)
    expect_line(run, "PAIR_REJECTED ", "reason=qr code expired or invalid")


def case_qr_wrong_host(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        engine.send({"cmd": "pairQR"})
        uri = engine.wait_event("pairQR", after=marker)["uri"]
        remember_secret(ctx, uri)
    else:
        ctx.start_host("qr8", ["--treat-loopback-as-wifi", "--qr-token", "auto",
                               "--pair", "accept"])
        uri = ctx.host.qr_uri
        remember_secret(ctx, uri)

    wrong = re.sub(r"([?&]id=)[0-9a-fA-F]{32}", r"\g<1>" + "0" * 32, uri)
    run = ctx.probe(["--qr-uri", wrong], ctx.probe_dir("qr_wrong_host"))
    expect_rc(run, 3)
    expect_line(run, "QR_WRONG_HOST")
    good = ctx.probe(["--qr-uri", uri], ctx.probe_dir("qr_wrong_host_good"))
    expect_rc(good, 0)
    expect_line(good, "PAIRED ", "method=qr")


def case_code_accept(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        run = ctx.probe(["--pair-method", "code", "--pair", "accept"],
                        ctx.probe_dir("code_accept"), background=True)
        event = engine.wait_event("pairRequest", after=marker)
        pending = ("engine", event)
    else:
        ctx.start_host("wifi_prompt", ["--treat-loopback-as-wifi", "--pair", "prompt"])
        marker = ctx.host.marker()
        run = ctx.probe(["--pair-method", "code", "--pair", "accept"],
                        ctx.probe_dir("code_accept"), background=True)
        line = ctx.host.wait_line(lambda l: l.startswith("PAIR_REQUEST "), after=marker)
        pending = ("fakehost", line)

    code = probe_pair_code(run)
    if pending[0] == "engine":
        event = pending[1]
        if event.get("code") != code:
            raise Fail("engine code %r != probe PAIR_CODE %r" % (event.get("code"), code))
        if event.get("transport") != "wifi":
            raise Fail("engine transport %r, want wifi" % event.get("transport"))
    else:
        line = pending[1]
        if ("code=%s" % code) not in line:
            raise Fail("fakehost prompt %r does not show %r" % (line, code))
    ctx.ids["code_accept"] = probe_client_id(run)
    if ctx.mode == "engine":
        ctx.engine.send({"cmd": "pair", "id": ctx.ids["code_accept"], "accept": True})
    else:
        ctx.host.answer(True)

    run.wait(timeout=30)
    ctx.check_probe(run)
    expect_rc(run, 0)
    expect_line(run, "PAIRED ", "method=code")
    expect_line(run, "PAIRED ", "reason=accepted")
    host = ctx.engine if ctx.mode == "engine" else ctx.host
    done = host.wait_event("pairDone", after=marker)
    if done.get("accept") is not True or done.get("method") != "code":
        raise Fail("pairDone %s" % compact(done))
    if done.get("reason") != "accepted":
        raise Fail("pairDone reason %r" % done.get("reason"))


def case_code_host_reject(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        run = ctx.probe(["--pair-method", "code", "--pair", "accept"],
                        ctx.probe_dir("code_host_reject"), background=True)
        event = engine.wait_event("pairRequest", after=marker)
    else:
        ctx.start_host("wifi_prompt", ["--treat-loopback-as-wifi", "--pair", "prompt"])
        marker = ctx.host.marker()
        run = ctx.probe(["--pair-method", "code", "--pair", "accept"],
                        ctx.probe_dir("code_host_reject"), background=True)
        line = ctx.host.wait_line(lambda l: l.startswith("PAIR_REQUEST "), after=marker)
        event = {"id": None}
        ctx.ids["code_host_reject"] = probe_client_id(run)
        ctx.host.answer(False)

    if ctx.mode == "engine":
        ctx.engine.send({"cmd": "pair", "id": event["id"], "accept": False})
    run.wait(timeout=30)
    ctx.check_probe(run)
    expect_rc(run, 4)
    expect_line(run, "PAIR_REJECTED ", "reason=declined by host")
    host = ctx.engine if ctx.mode == "engine" else ctx.host
    done = host.wait_event("pairDone", after=marker)
    if done.get("accept") is not False:
        raise Fail("pairDone %s" % compact(done))
    if done.get("reason") != "declined by host":
        raise Fail("pairDone reason %r" % done.get("reason"))


def case_code_tablet_reject(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        run = ctx.probe(["--pair-method", "code", "--pair", "reject"],
                        ctx.probe_dir("code_tablet_reject"), background=True)
        engine.wait_event("pairRequest", after=marker)
    else:
        ctx.start_host("wifi_accept", ["--treat-loopback-as-wifi", "--pair", "accept"])
        marker = ctx.host.marker()
        run = ctx.probe(["--pair-method", "code", "--pair", "reject"],
                        ctx.probe_dir("code_tablet_reject"), background=True)

    run.wait(timeout=30)
    ctx.check_probe(run)
    expect_rc(run, 4)
    expect_line(run, "PAIR_REJECTED ", "reason=declined by tablet")
    host = ctx.engine if ctx.mode == "engine" else ctx.host
    done = host.wait_event("pairDone", after=marker)
    if done.get("accept") is not False:
        raise Fail("pairDone %s" % compact(done))


def case_busy(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        run_a = ctx.probe(["--pair-method", "code", "--pair", "wait"],
                          ctx.probe_dir("busy_a"), background=True)
        event_a = engine.wait_event("pairRequest", after=marker)
        id_a = event_a["id"]
    else:
        ctx.start_host("busy", ["--treat-loopback-as-wifi", "--pair", "prompt"])
        marker = ctx.host.marker()
        run_a = ctx.probe(["--pair-method", "code", "--pair", "wait"],
                          ctx.probe_dir("busy_a"), background=True)
        ctx.host.wait_line(lambda l: l.startswith("PAIR_REQUEST "), after=marker)
        id_a = probe_client_id(run_a)

    time.sleep(1.2)
    started = time.monotonic()
    # Wait for the refusal. An unsolicited confirmation can race the Windows socket close.
    run_b = ctx.probe(["--pair-method", "code", "--pair", "wait"],
                      ctx.probe_dir("busy_b"), background=True, space=False)
    run_b.wait(timeout=15)
    ctx.check_probe(run_b)
    elapsed = time.monotonic() - started
    expect_rc(run_b, 7)
    expect_line(run_b, "BYE ", "reason=busy pairing")
    if elapsed >= 2.0:
        raise Fail("busy refusal took %.2fs (want < 2s)" % elapsed)

    if ctx.mode == "engine":
        ctx.engine.send({"cmd": "pair", "id": id_a, "accept": False})
    else:
        ctx.host.answer(False)
    run_a.wait(timeout=30)
    ctx.check_probe(run_a)
    expect_rc(run_a, 4)


def case_bad_commit(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        run = ctx.probe(["--pair-method", "code", "--bad-commit"],
                        ctx.probe_dir("bad_commit"))
        expect_rc(run, 5)
        expect_line(run, "CLOSED_WITHOUT_BYE")
        assert_no_event(engine, "pairRequest", marker, settle=1.0)
    else:
        ctx.start_host("wifi_accept", ["--treat-loopback-as-wifi", "--pair", "accept"])
        marker = ctx.host.marker()
        run = ctx.probe(["--pair-method", "code", "--bad-commit"],
                        ctx.probe_dir("bad_commit"))
        expect_rc(run, 5)
        expect_line(run, "CLOSED_WITHOUT_BYE")
        assert_no_event(ctx.host, "pairRequest", marker, settle=1.0)


def case_malformed_pair_request(ctx):
    if ctx.mode == "engine":
        ctx.start_engine("wifi", wifi=True)
        run = ctx.probe(["--malformed-pair-request"], ctx.probe_dir("malformed"))
    else:
        ctx.start_host("wifi_accept", ["--treat-loopback-as-wifi", "--pair", "accept"])
        run = ctx.probe(["--malformed-pair-request"], ctx.probe_dir("malformed"))
    expect_rc(run, 5)
    expect_line(run, "CLOSED_WITHOUT_BYE")


def case_usb_over_wifi_refused(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        run = ctx.probe(["--pair-method", "usb"], ctx.probe_dir("usb_over_wifi"))
        assert_no_event(engine, "usbPairRequest", marker, settle=0.3)
    else:
        ctx.start_host("wifi_accept", ["--treat-loopback-as-wifi", "--pair", "accept"])
        marker = ctx.host.marker()
        run = ctx.probe(["--pair-method", "usb"], ctx.probe_dir("usb_over_wifi"))
        assert_no_event(ctx.host, "usbPairRequest", marker, settle=0.3)
    expect_rc(run, 4)
    expect_line(run, "PAIR_REJECTED ", "reason=usb pairing is only allowed over usb")


def case_usb_accept(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("usb", wifi=False)
        marker = engine.marker()
        run = ctx.probe(["--pair-method", "usb"], ctx.probe_dir("usb_accept"),
                        background=True)
        event = engine.wait_event("usbPairRequest", after=marker)
        if "code" in event:
            raise Fail("usbPairRequest carries a code")
        if event.get("name") != "probe":
            raise Fail("usbPairRequest name %r" % event.get("name"))
        ctx.ids["usb_accept"] = event["id"]
        engine.send({"cmd": "pair", "id": event["id"], "accept": True})
        run.wait(timeout=30)
        ctx.check_probe(run)
    else:
        ctx.start_host("usb_accept", ["--pair", "accept"])
        marker = ctx.host.marker()
        run = ctx.probe(["--pair-method", "usb"], ctx.probe_dir("usb_accept"))
        ctx.ids["usb_accept"] = probe_client_id(run)
        event = ctx.host.wait_event("usbPairRequest", after=marker)
        if "code" in event:
            raise Fail("usbPairRequest carries a code")
        if event.get("name") != "probe":
            raise Fail("usbPairRequest name %r" % event.get("name"))

    expect_rc(run, 0)
    expect_line(run, "PAIRED ", "method=usb")
    expect_line(run, "PAIRED ", "reason=accepted")
    host = ctx.engine if ctx.mode == "engine" else ctx.host
    done = host.wait_event("pairDone", after=marker)
    if done.get("accept") is not True or done.get("method") != "usb":
        raise Fail("pairDone %s" % compact(done))
    assert_no_event(host, "pairRequest", marker)
    if ctx.mode == "engine" and not trusted_contains(
            ctx.engine.wait_event("trusted", after=marker), ctx.ids["usb_accept"]):
        raise Fail("trusted does not contain the probe id")


def case_usb_reconnect_silent(ctx):
    data_dir = ctx.probe_dir("usb_accept")
    host = ctx.engine if ctx.mode == "engine" else ctx.host
    marker = host.marker()
    run = ctx.probe([], data_dir)
    expect_rc(run, 0)
    expect_line(run, "HANDSHAKE ", "known=True")
    for line in run.lines:
        if line.startswith("PAIRED "):
            raise Fail("reconnect paired again")
    assert_no_event(host, "usbPairRequest", marker, settle=1.0)


def case_usb_host_reject(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("usb", wifi=False)
        marker = engine.marker()
        run = ctx.probe(["--pair-method", "usb"], ctx.probe_dir("usb_host_reject"),
                        background=True)
        event = engine.wait_event("usbPairRequest", after=marker)
        engine.send({"cmd": "pair", "id": event["id"], "accept": False})
        run.wait(timeout=30)
        ctx.check_probe(run)
    else:
        ctx.start_host("usb_reject", ["--pair", "reject"])
        run = ctx.probe(["--pair-method", "usb"], ctx.probe_dir("usb_host_reject"))
    expect_rc(run, 4)
    expect_line(run, "PAIR_REJECTED ", "reason=declined by host")


def case_usb_tablet_cancel(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("usb", wifi=False)
        marker = engine.marker()
        run = ctx.probe(
            ["--pair-method", "usb", "--pair", "reject", "--confirm-delay", "0.5"],
            ctx.probe_dir("usb_tablet_cancel"), background=True)
        engine.wait_event("usbPairRequest", after=marker)
        run.wait(timeout=30)
        ctx.check_probe(run)
    else:
        ctx.start_host("usb_cancel", ["--pair", "prompt"])
        run = ctx.probe(
            ["--pair-method", "usb", "--pair", "reject", "--confirm-delay", "0.5"],
            ctx.probe_dir("usb_tablet_cancel"))
    expect_rc(run, 4)
    expect_line(run, "PAIR_REJECTED ", "reason=declined by tablet")


def case_forgotten(ctx):
    data_dir = ctx.probe_dir("usb_accept")
    client_id = ctx.ids["usb_accept"]
    if ctx.mode == "engine":
        engine = ctx.start_engine("usb", wifi=False)
        marker = engine.marker()
        engine.send({"cmd": "forget", "id": client_id})
        trusted = engine.wait_event(
            "trusted", after=marker,
            pred=lambda e: not trusted_contains(e, client_id))
        if trusted_contains(trusted, client_id):
            raise Fail("forget left the client trusted")
    else:
        ctx.stop_host()
        try:
            os.unlink(os.path.join(ctx.host_id_dir("usb_accept"), "trusted.json"))
        except FileNotFoundError:
            pass
        ctx.start_host("usb_accept", ["--pair", "accept"])

    run = ctx.probe(["--pair", "none"], data_dir)
    expect_rc(run, 8)
    expect_line(run, "HOST_FORGOT ")


def case_tamper(ctx):
    data_dir = ctx.probe_dir("usb_accept")
    if ctx.mode == "engine":
        engine = ctx.start_engine("usb", wifi=False)
        marker = engine.marker()
        run = ctx.probe(["--tamper"], data_dir, background=True)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            answered = False
            for line in engine.lines_since(marker):
                event = parse_json(line)
                if isinstance(event, dict) and event.get("event") in ("pairRequest", "usbPairRequest"):
                    engine.send({"cmd": "pair", "id": event["id"], "accept": True})
                    answered = True
                    break
            if answered:
                break
            time.sleep(0.1)
        run.wait(timeout=30)
        ctx.check_probe(run)
    else:
        run = ctx.probe(["--tamper"], data_dir)
    expect_rc(run, 0)
    expect_line(run, "PASS: host closed connection immediately without BYE")


def case_v2_client(ctx):
    if ctx.mode == "engine":
        engine = ctx.start_engine("wifi", wifi=True)
        marker = engine.marker()
        run = ctx.probe(["--proto", "2"], ctx.probe_dir("v2_client"))
        expect_rc(run, 6)
        expect_line(run, "VERSION_MISMATCH ", "host_protocol=3")
        expect_line(run, "VERSION_MISMATCH ", "error=update Sidetab on this tablet")
        outdated = engine.wait_event("outdatedClient", after=marker)
        if outdated.get("name") != "probe" or outdated.get("protocol") != 2:
            raise Fail("outdatedClient %s" % compact(outdated))
    else:
        ctx.start_host("wifi_accept", ["--treat-loopback-as-wifi", "--pair", "accept"])
        marker = ctx.host.marker()
        run = ctx.probe(["--proto", "2"], ctx.probe_dir("v2_client"))
        expect_rc(run, 6)
        expect_line(run, "VERSION_MISMATCH ", "host_protocol=3")
        expect_line(run, "VERSION_MISMATCH ", "error=update Sidetab on this tablet")
        outdated = ctx.host.wait_event("outdatedClient", after=marker)
        if outdated.get("name") != "probe":
            raise Fail("outdatedClient %s" % compact(outdated))


def case_v2_host(ctx):
    ctx.start_host("proto2", ["--proto", "2"])
    run = ctx.probe([], ctx.probe_dir("v2_host"))
    expect_rc(run, 6)
    expect_line(run, "VERSION_MISMATCH ", "host_protocol=unknown")


def case_rate_limit(ctx):
    time.sleep(6.0)
    engine = ctx.start_engine("wifi", wifi=True)
    run = ctx.probe(["--burst", "20"], ctx.probe_dir("rate_limit"))
    expect_rc(run, 0)
    line = expect_line(run, "BURST ")
    match = re.search(r"ok=(\d+) limited=(\d+) other=(\d+)", line)
    if match is None:
        raise Fail("BURST line %r" % line)
    ok, limited, other = (int(part) for part in match.groups())
    if not 5 <= ok <= 7:
        raise Fail("BURST ok=%d outside 5..7" % ok)
    if limited < 13:
        raise Fail("BURST limited=%d < 13" % limited)
    if other != 0:
        raise Fail("BURST other=%d" % other)
    time.sleep(6.0)
    marker = engine.marker()
    probe = ctx.probe(["--pair-method", "code", "--pair", "accept"],
                      ctx.probe_dir("rate_limit_after"), background=True)
    event = engine.wait_event("pairRequest", after=marker)
    engine.send({"cmd": "pair", "id": event["id"], "accept": True})
    probe.wait(timeout=30)
    ctx.check_probe(probe)
    expect_rc(probe, 0)


def case_bad_host_confirm(ctx):
    ctx.start_host("bad_confirm", ["--bad-host-confirm", "--pair", "accept"])
    data_dir = ctx.probe_dir("bad_host_confirm")
    run = ctx.probe([], data_dir)
    expect_rc(run, 9)
    expect_line(run, "HOST_CONFIRM_FAILED ")
    if os.path.exists(os.path.join(data_dir, "hosts.json")):
        with open(os.path.join(data_dir, "hosts.json")) as handle:
            if json.load(handle).get("hosts"):
                raise Fail("probe stored a host after a bad HOST_CONFIRM")


def case_spoofed_host_id(ctx):
    ctx.start_host("spoof", ["--spoof-id", "--pair", "accept"])
    run = ctx.probe([], ctx.probe_dir("spoofed_host_id"))
    expect_rc(run, 9)
    expect_line(run, "HOST_HELLO_REJECTED ")


def case_short_host_nonce(ctx):
    ctx.start_host("short_nonce", ["--short-nonce", "--pair", "accept"])
    run = ctx.probe([], ctx.probe_dir("short_host_nonce"))
    expect_rc(run, 9)


CASES = [
    "qr_ok",
    "qr_reconnect",
    "qr_reuse",
    "qr_wrong_token",
    "qr_wrong_transcript",
    "qr_expired",
    "qr_cancel",
    "qr_wrong_host",
    "code_accept",
    "code_host_reject",
    "code_tablet_reject",
    "busy",
    "bad_commit",
    "malformed_pair_request",
    "usb_over_wifi_refused",
    "usb_accept",
    "usb_reconnect_silent",
    "usb_host_reject",
    "usb_tablet_cancel",
    "forgotten",
    "tamper",
    "v2_client",
    "v2_host",
    "rate_limit",
    "bad_host_confirm",
    "spoofed_host_id",
    "short_host_nonce",
]

DEPENDS = {
    "qr_reconnect": ["qr_ok"],
    "qr_reuse": ["qr_ok"],
    "usb_reconnect_silent": ["usb_accept"],
    "forgotten": ["usb_accept"],
    "tamper": ["usb_accept"],
}

ENGINE_ONLY = {"qr_cancel", "rate_limit"}
FAKEHOST_ONLY = {"v2_host", "bad_host_confirm", "spoofed_host_id", "short_host_nonce"}
FUNCTIONS = {name: globals()["case_" + name] for name in CASES}


def main():
    parser = argparse.ArgumentParser(
        description="Sidetab v3 pairing interop matrix (docs/pairing.md and pairing-v3 §10.2).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 tools/interop_v3.py --fakehost --python PYTHON\n"
            "  python3 tools/interop_v3.py --engine engine/.build/release/sidetab-engine --python PYTHON\n"
        ),
    )
    parser.add_argument("--engine", metavar="PATH", help="engine binary (drives its control stdio)")
    parser.add_argument("--fakehost", action="store_true", help="run probe against tools/fakehost.py")
    parser.add_argument("--windows", action="store_true",
                        help="engine is the Windows build (adds --fake-source --software-encoder)")
    parser.add_argument("--python", default=sys.executable,
                        help="Python interpreter with the cryptography package")
    parser.add_argument("--case", action="append", default=None, metavar="NAME",
                        help="run only this case (repeatable)")
    parser.add_argument("--keep", action="store_true", help="keep the temporary directories")
    args = parser.parse_args()

    if bool(args.engine) == bool(args.fakehost):
        parser.error("pass exactly one of --engine PATH or --fakehost")
    mode = "engine" if args.engine else "fakehost"

    selected = set(args.case or CASES)
    unknown = [name for name in selected if name not in FUNCTIONS]
    if unknown:
        parser.error("unknown case(s): %s" % ", ".join(unknown))
    if args.case:
        for name in list(selected):
            selected.update(DEPENDS.get(name, []))
    order = [name for name in CASES if name in selected]

    ctx = Ctx(mode, args.python, engine_path=args.engine, windows=args.windows, keep=args.keep)
    passed = failed = skipped = 0
    try:
        for name in order:
            if mode == "engine" and name in FAKEHOST_ONLY:
                skipped += 1
                if args.case:
                    print("SKIP %s: fakehost only" % name, flush=True)
                continue
            if mode == "fakehost" and name in ENGINE_ONLY:
                skipped += 1
                if args.case:
                    print("SKIP %s: engine only" % name, flush=True)
                continue
            started = time.monotonic()
            try:
                FUNCTIONS[name](ctx)
            except Fail as exc:
                failed += 1
                print("FAIL %s: %s" % (name, exc), flush=True)
            except Exception as exc:  # noqa: BLE001 - report any driver bug as a case failure
                failed += 1
                print("FAIL %s: unexpected %s: %s" % (name, type(exc).__name__, exc), flush=True)
            else:
                passed += 1
                print("PASS %s (%.1fs)" % (name, time.monotonic() - started), flush=True)
    finally:
        try:
            if ctx.engine is not None:
                ctx.stop_engine()
        except Fail as exc:
            failed += 1
            print("FAIL engine quit: %s" % exc, flush=True)
        ctx.stop_host()
        if ctx.keep:
            print("KEEP %s" % ctx.tmp)
        else:
            shutil.rmtree(ctx.tmp, ignore_errors=True)

    print("SUMMARY %d passed, %d failed, %d skipped" % (passed, failed, skipped), flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
