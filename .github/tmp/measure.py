"""Temporary: split process start into start->port open and port open->first reply."""
import ctypes, threading, time, base64, contextlib, datetime, hashlib, io, json, os, random, shutil, statistics, sys, tempfile, subprocess, collections, re
sys.path.insert(0, os.path.abspath("gate/tools"))
import probe, stream_check, engine_compare
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

def identity(prefix):
    d = tempfile.mkdtemp(prefix=prefix)
    value = int.from_bytes(os.urandom(31), "big") + 1
    open(os.path.join(d, "identity.key"), "wb").write(value.to_bytes(32, "big"))
    pub = ec.derive_private_key(value, ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return d, pub, hashlib.sha256(pub).digest()[:16].hex()

engine_dir, host_pub, host_id = identity("eng-")
probe_dir, client_pub, client_id = identity("cli-")
now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
json.dump({"clients": [{"id": client_id, "name": "probe", "publicKey": base64.b64encode(client_pub).decode(), "pairedAt": now, "lastSeen": now}]}, open(os.path.join(engine_dir, "trusted.json"), "w"))
json.dump({"hosts": [{"id": host_id, "name": "engine", "publicKey": base64.b64encode(host_pub).decode(), "lastAddress": "127.0.0.1", "lastPort": 7960, "pairedAt": now, "lastSeen": now}]}, open(os.path.join(probe_dir, "hosts.json"), "w"))

ctypes.WinDLL("winmm").timeBeginPeriod(1)
serial = probe.connect_once_refused
failures = []

def overlapping(address, timeout=5.0):
    """Starts a connect every millisecond, so one slow refusal cannot delay the next try."""
    done, lock, won = threading.Event(), threading.Lock(), []
    def attempt():
        began = time.perf_counter()
        try:
            sock = serial(address, timeout)
        except OSError:
            failures.append((time.perf_counter() - began) * 1000)
            return
        with lock:
            if won:
                sock.close()
            else:
                won.append(sock)
                done.set()
    deadline = time.perf_counter() + 15
    while not done.is_set():
        if time.perf_counter() > deadline:
            raise OSError("no connect")
        threading.Thread(target=attempt, daemon=True).start()
        time.sleep(0.001)
    return won[0]

def timed_serial(address, timeout=5.0):
    began = time.perf_counter()
    try:
        return serial(address, timeout)
    except OSError:
        failures.append((time.perf_counter() - began) * 1000)
        raise

engines = dict(a.split("=", 1) for a in sys.argv[2:])
runs = [(name, method) for name in engines for method in ("serial", "overlap")]
refusals = collections.defaultdict(list)
rounds = int(sys.argv[1])
samples = collections.defaultdict(lambda: collections.defaultdict(list))
rng = random.Random(1)
port = 0
for n in range(rounds + 5):
    order = list(runs)
    rng.shuffle(order)
    for name, method in order:
        probe.connect_once_refused = overlapping if method == "overlap" else timed_serial
        time.sleep(0.05)
        del failures[:]
        label = name + "-" + method
        port += 1
        out = tempfile.mkdtemp()
        data, client = os.path.join(out, "engine"), os.path.join(out, "probe")
        shutil.copytree(engine_dir, data)
        shutil.copytree(probe_dir, client)
        store = probe.ClientIdentityStore(client)
        argv = [os.path.abspath(engines[name]), "--control-stdio", "--fake-source", "--no-bonjour",
                "--port", str(7960 + port % 20), "--data-dir", data, "--no-idle-refresh"]
        probe._TIMING.clear()
        probe._TIMING["start_ns"] = engine_compare.shared_monotonic_ns()
        proc = stream_check.EngineProcess(argv, out, high_priority=True)
        with contextlib.redirect_stdout(io.StringIO()):
            conn, _ = probe.connect_and_handshake("127.0.0.1", 7960 + port % 20, store, "probe")
        t = probe._TIMING
        if n >= 5:
            samples[label]["spawn_to_port"].append((t["connected_ns"] - t["start_ns"]) / 1e6)
            samples[label]["port_to_reply"].append((t["protocol_reply_ns"] - t["connected_ns"]) / 1e6)
            samples[label]["spawn_to_reply"].append((t["protocol_reply_ns"] - t["start_ns"]) / 1e6)
            refusals[label].extend(failures[:])
            last = {}
            for key, value in re.findall(r"MARK (\w+) ([0-9.]+)", proc.log_text()):
                last.setdefault(key, float(value))
            for key, value in last.items():
                samples[label]["mark_" + key].append(value)
        conn.close()
        proc.stop()
        proc.close_files()
        shutil.rmtree(out, ignore_errors=True)

def q(v, p):
    v = sorted(v)
    return v[int(p * (len(v) - 1))]

for name, rows in samples.items():
    for key, v in rows.items():
        print("%-14s %-16s n=%d median %.2f p25 %.2f p75 %.2f" % (name, key, len(v), statistics.median(v), q(v, .25), q(v, .75)))

for label, v in refusals.items():
    if v:
        print("%-14s refused_connect_ms n=%d median %.2f p75 %.2f p95 %.2f" % (label, len(v), statistics.median(v), q(v, .75), q(v, .95)))
