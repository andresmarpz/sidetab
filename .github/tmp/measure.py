"""Temporary: split process start into start->port open and port open->first reply."""
import base64, contextlib, datetime, hashlib, io, json, os, random, shutil, statistics, sys, tempfile, subprocess, collections, re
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

engines = dict(a.split("=", 1) for a in sys.argv[2:])
rounds = int(sys.argv[1])
samples = collections.defaultdict(lambda: collections.defaultdict(list))
rng = random.Random(1)
port = 0
for n in range(rounds + 5):
    order = list(engines)
    rng.shuffle(order)
    for name in order:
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
            samples[name]["spawn_to_port"].append((t["connected_ns"] - t["start_ns"]) / 1e6)
            samples[name]["port_to_reply"].append((t["protocol_reply_ns"] - t["connected_ns"]) / 1e6)
            samples[name]["spawn_to_reply"].append((t["protocol_reply_ns"] - t["start_ns"]) / 1e6)
            last = {}
            for key, value in re.findall(r"MARK (\w+) ([0-9.]+)", proc.log_text()):
                last.setdefault(key, float(value))
            for key, value in last.items():
                samples[name]["mark_" + key].append(value)
        conn.close()
        proc.stop()
        proc.close_files()
        shutil.rmtree(out, ignore_errors=True)

def q(v, p):
    v = sorted(v)
    return v[int(p * (len(v) - 1))]

for name, rows in samples.items():
    for key, v in rows.items():
        print("%-10s %-16s n=%d median %.2f p25 %.2f p75 %.2f" % (name, key, len(v), statistics.median(v), q(v, .25), q(v, .75)))
