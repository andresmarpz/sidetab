import json, statistics, sys
for name in sys.argv[1:]:
    s = json.load(open("out/%s.json" % name))["scenarios"]["hybrid"]
    rs = [r for r in s["rounds"] if r["engine"] == "new" and r["ok"]]
    print("%-9s rounds=%d fps %.2f p50 %.2f p95 %.2f" % (name, len(rs), *(statistics.median(r[k] for r in rs)
          for k in ("fps", "frame_interval_p50_ms", "frame_interval_p95_ms"))))
