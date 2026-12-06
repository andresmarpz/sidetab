// DecodeLab: tools/decoder_bench/DecoderBench.java with a selectable codec (hardware
// c2.qti.* or software c2.android.*), AVC or HEVC, and Surface or ByteBuffer output, for the
// architecture review (docs/architecture-review.md). Original header follows.
// Decoder micro-bench for the hybrid motion stream (spec task H0).
//
// Runs on the tablet through app_process, outside the Sidetab app, so it needs no debug build:
//   adb shell CLASSPATH=/data/local/tmp/decbench.dex app_process / DecoderBench <mode> ...
// Every result line starts with "DECBENCH". tools/decoder_bench.sh builds the dex, generates
// the streams and runs every mode.
//
// Modes:
//   single <file> <w> <h> [maxW maxH]   one stream, paced at 60 fps; per-frame queue->output
//   concurrent <t0> <t1> <t2> <t3> <scaled> <sw> <sh>
//                                       4 tiles of 1200x800 + 1 adaptive scaled decoder, all at
//                                       max operating rate; set cost and scaled cost
//   pair <a> <b> <w> <h>                2 concurrent streams (the 2x1 portrait tiles)

import android.graphics.ImageFormat;
import android.hardware.HardwareBuffer;
import android.media.Image;
import android.media.ImageReader;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.os.Handler;
import android.os.HandlerThread;

import java.io.ByteArrayOutputStream;
import java.io.FileInputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

public final class DecodeLab {
    static String CODEC = "c2.qti.avc.decoder.low_latency";
    static String MIME = MediaFormat.MIMETYPE_VIDEO_AVC;
    static boolean SURFACE = true;
    static boolean VENDOR = true;
    static final long FRAME_US = 16_667;

    static void out(String line) {
        System.out.println("DECODELAB " + CODEC + " " + (SURFACE ? "surface" : "buffer") + " " + line);
        System.out.flush();
    }

    /** Annex-B access units: non-VCL NALs are glued to the next slice (one slice per frame). */
    static List<byte[]> accessUnits(String path) throws IOException {
        byte[] all;
        try (FileInputStream in = new FileInputStream(path)) {
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            byte[] chunk = new byte[1 << 16];
            int n;
            while ((n = in.read(chunk)) > 0) buf.write(chunk, 0, n);
            all = buf.toByteArray();
        }
        List<Integer> starts = new ArrayList<>();
        for (int i = 0; i + 3 < all.length; i++) {
            if (all[i] == 0 && all[i + 1] == 0 && all[i + 2] == 0 && all[i + 3] == 1) {
                starts.add(i);
                i += 3;
            } else if (all[i] == 0 && all[i + 1] == 0 && all[i + 2] == 1) {
                starts.add(i);
                i += 2;
            }
        }
        List<byte[]> units = new ArrayList<>();
        int auStart = -1;
        for (int s = 0; s < starts.size(); s++) {
            int at = starts.get(s);
            int hdr = all[at + 2] == 1 ? at + 3 : at + 4;
            int type = all[hdr] & 0x1f;
            int end = s + 1 < starts.size() ? starts.get(s + 1) : all.length;
            if (auStart < 0) auStart = at;
            if (MIME.equals(MediaFormat.MIMETYPE_VIDEO_HEVC)) type = ((all[hdr] >> 1) & 0x3f) < 32 ? 1 : 0;
            if (type == 1 || type == 5) {
                units.add(Arrays.copyOfRange(all, auStart, end));
                auStart = -1;
            }
        }
        return units;
    }

    static boolean isKey(byte[] au) {
        for (int i = 0; i + 4 < au.length; i++) {
            if (au[i] == 0 && au[i + 1] == 0 && au[i + 2] == 1) {
                if (MIME.equals(MediaFormat.MIMETYPE_VIDEO_HEVC)) { int t = (au[i + 3] >> 1) & 0x3f; if (t >= 16 && t <= 21) return true; }
                else if ((au[i + 3] & 0x1f) == 5) return true;
            }
        }
        return false;
    }

    /** One decoder rendering into an ImageReader, with its own output thread. */
    static final class Dec {
        final String name;
        final MediaCodec codec;
        final ImageReader reader;
        final HandlerThread thread;
        final long[] queuedNs;
        final long[] outNs;
        final List<String> events = new ArrayList<>();
        volatile boolean running = true;
        Thread outThread;
        volatile long lastOutNs;

        Dec(String name, int w, int h, int maxW, int maxH, int frames) throws IOException {
            this.name = name;
            queuedNs = new long[frames];
            outNs = new long[frames];
            thread = new HandlerThread("dec-" + name);
            thread.start();
            int rw = Math.max(w, maxW), rh = Math.max(h, maxH);
            reader = ImageReader.newInstance(rw, rh, ImageFormat.PRIVATE, 6, HardwareBuffer.USAGE_GPU_SAMPLED_IMAGE);
            reader.setOnImageAvailableListener(r -> {
                Image im = r.acquireNextImage();
                if (im != null) im.close();
            }, new Handler(thread.getLooper()));
            codec = MediaCodec.createByCodecName(CODEC);
            MediaFormat f = MediaFormat.createVideoFormat(MIME, w, h);
            f.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
            f.setInteger(MediaFormat.KEY_PRIORITY, 0);
            f.setInteger(MediaFormat.KEY_OPERATING_RATE, Short.MAX_VALUE);
            if (VENDOR) {
                f.setInteger("vendor.qti-ext-dec-low-latency.enable", 1);
                f.setInteger("vendor.qti-ext-dec-picture-order.enable", 1);
            }
            if (maxW > 0) {
                f.setInteger(MediaFormat.KEY_MAX_WIDTH, maxW);
                f.setInteger(MediaFormat.KEY_MAX_HEIGHT, maxH);
            }
            f.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 2 * 1024 * 1024);
            codec.configure(f, SURFACE ? reader.getSurface() : null, null, 0);
            codec.start();
            outThread = new Thread(this::drain, "out-" + name);
            outThread.start();
        }

        void drain() {
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            while (running) {
                int idx;
                try {
                    idx = codec.dequeueOutputBuffer(info, 10_000);
                } catch (IllegalStateException e) {
                    return;
                }
                long now = System.nanoTime();
                if (idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    MediaFormat of = codec.getOutputFormat();
                    String crop = of.containsKey("crop-right")
                        ? (of.getInteger("crop-right") + 1) + "x" + (of.getInteger("crop-bottom") + 1) : "?";
                    synchronized (events) {
                        events.add("formatChanged t=" + now / 1000 + " size=" + of.getInteger(MediaFormat.KEY_WIDTH)
                            + "x" + of.getInteger(MediaFormat.KEY_HEIGHT) + " crop=" + crop);
                    }
                } else if (idx >= 0) {
                    int frame = (int) (info.presentationTimeUs / FRAME_US);
                    if (frame >= 0 && frame < outNs.length) outNs[frame] = now;
                    lastOutNs = now;
                    codec.releaseOutputBuffer(idx, SURFACE);
                }
            }
        }

        void queue(byte[] au, int frame) {
            int idx = codec.dequeueInputBuffer(50_000);
            if (idx < 0) {
                synchronized (events) { events.add("inputTimeout frame=" + frame); }
                return;
            }
            ByteBuffer b = codec.getInputBuffer(idx);
            b.clear();
            b.put(au);
            queuedNs[frame] = System.nanoTime();
            codec.queueInputBuffer(idx, 0, au.length, frame * FRAME_US, isKey(au) ? MediaCodec.BUFFER_FLAG_KEY_FRAME : 0);
        }

        void stop() {
            running = false;
            try { outThread.join(500); } catch (InterruptedException ignored) { }
            try { codec.stop(); } catch (RuntimeException ignored) { }
            codec.release();
            reader.close();
            thread.quitSafely();
        }

        long latUs(int frame) {
            return outNs[frame] == 0 || queuedNs[frame] == 0 ? -1 : (outNs[frame] - queuedNs[frame]) / 1000;
        }
    }

    static void pace(long startNs, int frame) {
        long due = startNs + frame * FRAME_US * 1000;
        long wait = due - System.nanoTime();
        if (wait > 0) {
            try { Thread.sleep(wait / 1_000_000, (int) (wait % 1_000_000)); } catch (InterruptedException ignored) { }
        }
    }

    static String stats(List<Long> v) {
        if (v.isEmpty()) return "n=0";
        Long[] a = v.toArray(new Long[0]);
        Arrays.sort(a);
        return String.format("n=%d p50=%.1f p95=%.1f max=%.1f ms", a.length, a[a.length / 2] / 1000.0,
            a[Math.min(a.length - 1, (int) (a.length * 0.95))] / 1000.0, a[a.length - 1] / 1000.0);
    }

    static void single(String[] args) throws Exception {
        String path = args[1];
        int w = Integer.parseInt(args[2]), h = Integer.parseInt(args[3]);
        int maxW = args.length > 5 ? Integer.parseInt(args[4]) : 0;
        int maxH = args.length > 5 ? Integer.parseInt(args[5]) : 0;
        List<byte[]> aus = accessUnits(path);
        Dec d = new Dec("single", w, h, maxW, maxH, aus.size());
        long start = System.nanoTime();
        for (int i = 0; i < aus.size(); i++) {
            pace(start, i);
            d.queue(aus.get(i), i);
        }
        Thread.sleep(300);
        List<Long> key = new ArrayList<>(), p = new ArrayList<>();
        long maxGapUs = 0;
        int maxGapAt = -1, missing = 0;
        for (int i = 0; i < aus.size(); i++) {
            long lat = d.latUs(i);
            if (lat < 0) { missing++; continue; }
            boolean k = isKey(aus.get(i));
            (k ? key : p).add(lat);
            if (k && i > 0) out(String.format("key frame=%d lat=%.1f ms prevLat=%.1f ms", i, lat / 1000.0, d.latUs(i - 1) / 1000.0));
            if (i > 0 && d.outNs[i - 1] != 0) {
                long gap = (d.outNs[i] - d.outNs[i - 1]) / 1000;
                if (gap > maxGapUs) { maxGapUs = gap; maxGapAt = i; }
            }
        }
        synchronized (d.events) { for (String e : d.events) out("event " + e); }
        out(String.format("single %s %dx%d max=%dx%d frames=%d missing=%d | IDR %s | P %s | maxOutGap=%.1f ms at frame %d",
            path.substring(path.lastIndexOf('/') + 1), w, h, maxW, maxH, aus.size(), missing, stats(key), stats(p),
            maxGapUs / 1000.0, maxGapAt));
        d.stop();
    }

    static void group(String label, String[] files, int[] ws, int[] hs, int[] maxWs, int[] maxHs) throws Exception {
        int n = files.length;
        List<List<byte[]>> streams = new ArrayList<>();
        int frames = Integer.MAX_VALUE;
        for (String f : files) {
            List<byte[]> a = accessUnits(f);
            streams.add(a);
            frames = Math.min(frames, a.size());
        }
        Dec[] decs = new Dec[n];
        for (int i = 0; i < n; i++) {
            try {
                decs[i] = new Dec(label + i, ws[i], hs[i], maxWs[i], maxHs[i], frames);
                out(label + " configure " + i + " " + ws[i] + "x" + hs[i] + " ok");
            } catch (Exception e) {
                out(label + " configure " + i + " " + ws[i] + "x" + hs[i] + " FAILED " + e);
                for (int j = 0; j < i; j++) decs[j].stop();
                return;
            }
        }
        long start = System.nanoTime();
        for (int f = 0; f < frames; f++) {
            pace(start, f);
            for (int i = 0; i < n; i++) {
                // idle4: the tile decoders get only their first keyframe, then sit idle.
                if (label.equals("idle4") && i < n - 1 && f > 0) continue;
                decs[i].queue(streams.get(i).get(f), f);
            }
        }
        Thread.sleep(300);
        // Set cost: last output of the frame's units minus the first queue (the VPU serializes them).
        int setUnits = label.equals("concurrent") ? n - 1 : label.equals("idle4") ? 0 : n;
        List<Long> set = new ArrayList<>(), scaled = new ArrayList<>(), unit = new ArrayList<>();
        int incomplete = 0;
        for (int f = 30; f < frames; f++) {
            long first = Long.MAX_VALUE, last = 0;
            boolean ok = true;
            for (int i = 0; i < setUnits; i++) {
                if (decs[i].outNs[f] == 0) { ok = false; break; }
                first = Math.min(first, decs[i].queuedNs[f]);
                last = Math.max(last, decs[i].outNs[f]);
                unit.add(decs[i].latUs(f));
            }
            if (setUnits == 0) ok = false;
            else if (ok) set.add((last - first) / 1000); else incomplete++;
            if (setUnits < n && decs[n - 1].latUs(f) >= 0) scaled.add(decs[n - 1].latUs(f));
        }
        out(String.format("%s set(%d units) %s | per-unit %s | incomplete=%d%s", label, setUnits, stats(set), stats(unit),
            incomplete, setUnits < n ? " | scaled " + stats(scaled) : ""));
        for (Dec d : decs) synchronized (d.events) { for (String e : d.events) out("event " + d.name + " " + e); }
        for (Dec d : decs) d.stop();
    }

    // Usage: DecodeLab <codec-name> <avc|hevc> <surface|buffer> <mode> <mode args...>
    public static void main(String[] argv) throws Exception {
        CODEC = argv[0];
        MIME = argv[1].equals("hevc") ? MediaFormat.MIMETYPE_VIDEO_HEVC : MediaFormat.MIMETYPE_VIDEO_AVC;
        SURFACE = argv[2].equals("surface");
        String[] args = Arrays.copyOfRange(argv, 3, argv.length);
        boolean vendor = CODEC.startsWith("c2.qti");
        VENDOR = vendor;
        switch (args[0]) {
            case "single":
                single(args);
                break;
            case "concurrent": {
                int sw = Integer.parseInt(args[6]), sh = Integer.parseInt(args[7]);
                group("concurrent", Arrays.copyOfRange(args, 1, 6),
                    new int[] {1200, 1200, 1200, 1200, sw}, new int[] {800, 800, 800, 800, sh},
                    new int[] {0, 0, 0, 0, sw}, new int[] {0, 0, 0, 0, sh});
                break;
            }
            case "idle4": {
                int sw = Integer.parseInt(args[6]), sh = Integer.parseInt(args[7]);
                group("idle4", Arrays.copyOfRange(args, 1, 6),
                    new int[] {1200, 1200, 1200, 1200, sw}, new int[] {800, 800, 800, 800, sh},
                    new int[] {0, 0, 0, 0, sw}, new int[] {0, 0, 0, 0, sh});
                break;
            }
            case "tiles":
                group("tiles", Arrays.copyOfRange(args, 1, 5), new int[] {1200, 1200, 1200, 1200},
                    new int[] {800, 800, 800, 800}, new int[4], new int[4]);
                break;
            case "pair": {
                int w = Integer.parseInt(args[3]), h = Integer.parseInt(args[4]);
                group("pair", new String[] {args[1], args[2]}, new int[] {w, w}, new int[] {h, h}, new int[2], new int[2]);
                break;
            }
            default:
                out("unknown mode " + args[0]);
        }
        System.exit(0);
    }
}
