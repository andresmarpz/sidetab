import json, statistics, sys
names = sys.argv[1:]
for name in names:
    s = json.load(open("out/%s.json" % name))["scenarios"]["hybrid"]
    rs = [r for r in s["rounds"] if r["engine"] == "new" and r["ok"]]
    iv = [x for r in rs for x in r.get("frame_intervals_ms") or []]
    steady = sum(30 <= x < 36 for x in iv) / len(iv)
    print("%-8s rounds=%d fps %.2f p50 %.2f mean %.2f steady30-36 %.0f%% short<26 %.0f%% long>46 %.0f%%" % (
        name, len(rs), statistics.median(r["fps"] for r in rs), statistics.median(iv), statistics.mean(iv),
        steady * 100, sum(x < 26 for x in iv) / len(iv) * 100, sum(x > 46 for x in iv) / len(iv) * 100))
