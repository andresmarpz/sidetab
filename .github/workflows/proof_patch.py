"""Temporary: make a deliberately slower engine tree. Usage: proof_patch.py <tree> <frames|connect> <amount: frames in microseconds, connect and first in milliseconds>"""
import sys
from pathlib import Path

tree, kind, amount = sys.argv[1], sys.argv[2], int(sys.argv[3])


def sub(name, old, new):
    path = Path(tree) / "engine" / name
    text = path.read_text()
    if text.count(old) != 1:
        raise SystemExit("patch point not found once in %s: %r" % (name, old))
    path.write_text(text.replace(old, new))


if kind == "frames":
    sub("fake_source.blood", "        frame_interval_ns: interval\n",
        "        frame_interval_ns: interval + %du64\n" % (amount * 1000))
elif kind == "first":
    sub("fake_source.blood", "        next_emit_ns: now_ns\n",
        "        next_emit_ns: now_ns + %du64\n" % (amount * 1000000))
elif kind == "config":
    sub("session_pipeline.blood", "    ClientLink.send(s.client, sidetab.wire.CONFIG, move payload)\n",
        "    let spin_until: u64 = Os.now_us() + %du64\n    while Os.now_us() < spin_until {}\n"
        "    ClientLink.send(s.client, sidetab.wire.CONFIG, move payload)\n" % (amount * 1000))
elif kind == "connect":
    sub("server.blood", "    ClientLink.set_server_wake(link, wake)\n",
        "    std.sys.Clock.sleep(std.time.millis(%di64))\n    ClientLink.set_server_wake(link, wake)\n" % amount)
    sub("server.blood", "    wake: u64,\n) needs { Os, std.tasks.Tasks } {",
        "    wake: u64,\n) needs { Os, std.sys.Clock, std.tasks.Tasks } {")
    sub("server.blood", "needs { Os, std.tasks.Tasks, std.sys.Poll, WorkerStart } {",
        "needs { Os, std.sys.Clock, std.tasks.Tasks, std.sys.Poll, WorkerStart } {")
else:
    raise SystemExit("unknown kind " + kind)
