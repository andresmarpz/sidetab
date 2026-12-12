# flight

Summary and visual viewer for Sidetab flight recordings. The line format and metrics are
specified in [SPEC.md](SPEC.md).

## Record

```sh
tools/flight/flight on            # start recording
tools/flight/flight status        # is it recording, and where
tools/flight/flight mark scroll test
tools/flight/flight off
```

Recordings live in `~/Library/Logs/Sidetab/flight/flight-*.jsonl`, rotated at 20 MB.
`flight on/off/status/mark` talk to the engine over its telemetry socket; the engine must be
running.

## Summary

```sh
tools/flight/flight summary
tools/flight/flight summary --last 5m
tools/flight/flight summary --from 11:44 --to 11:54
tools/flight/flight summary --around 11:52:30 --window 30s
tools/flight/flight summary --mark "scroll test"
tools/flight/flight summary --file ~/Library/Logs/Sidetab/flight/flight-1144.jsonl
```

The default range is the last 10 minutes of recorded data. `--file` takes a path or glob and can
be repeated; without it, every recording that overlaps the range is read.

## View

```sh
tools/flight/flight view --last 10m
tools/flight/flight view --mark scrolling --open
tools/flight/flight view -o /tmp/flight.html
```

Writes one self-contained HTML file (no network) to
`~/Library/Logs/Sidetab/flight/view-<start>.html` unless `-o` is given. Drag on any track to
zoom, double-click to reset, and hover for a crosshair with the values of every track.

## Frames

```sh
tools/flight/flight frames --last 30s
tools/flight/flight frames --last 30s --csv > frames.csv
```

## Files

```sh
tools/flight/flight files
```

Requires Python 3.9+; standard library only.
