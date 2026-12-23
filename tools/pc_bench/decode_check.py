"""Decode an encoded H.264 stream with PyAV and compare the last frame to the reference."""
import os


def verify_encoder_file(h264_path, ref_path, ref_w, ref_h, expected_frames=None):
    result = {"ok": False, "frames": 0, "width": ref_w, "height": ref_h}
    if not os.path.isfile(h264_path):
        result["error"] = "encoded stream is missing"
        return result
    if not os.path.isfile(ref_path):
        result["error"] = "reference frame is missing"
        return result
    try:
        import av
        from PIL import Image, ImageChops, ImageStat
    except Exception as error:
        result["error"] = "decode dependencies missing: %s" % error
        return result
    try:
        with open(ref_path, "rb") as handle:
            raw = handle.read()
        expected_bytes = int(ref_w) * int(ref_h) * 3
        if len(raw) != expected_bytes:
            result["error"] = "reference size mismatch"
            return result
        ref = Image.frombytes("RGB", (int(ref_w), int(ref_h)), raw)
        frames = 0
        last = None
        with av.open(h264_path, format="h264") as container:
            if not container.streams.video:
                result["error"] = "no video stream in encoded output"
                return result
            stream = container.streams.video[0]
            for frame in container.decode(stream):
                frames += 1
                last = frame
        result["frames"] = frames
        if last is None:
            result["error"] = "decoded zero frames"
            return result
        img = last.to_image().convert("RGB")
        if img.size != ref.size:
            result["error"] = "decoded size %dx%d != %dx%d" % (
                img.size[0], img.size[1], ref.size[0], ref.size[1])
            return result
        def score(candidate):
            diff = ImageChops.difference(candidate, ref)
            stat = ImageStat.Stat(diff)
            mae_value = sum(stat.mean) / 3.0
            extrema = diff.getextrema()
            max_abs = max(item[1] for item in extrema) if extrema else 0
            return float(mae_value), int(max_abs)

        mae_raw, max_raw = score(img)
        # H.264 decoders without VUI may output studio-range values (16..235); compare that too.
        expanded = img.point(lambda p: max(0, min(255, int((p - 16) * 255.0 / 219.0 + 0.5))))
        mae_studio, max_studio = score(expanded)
        if mae_studio < mae_raw:
            mae, max_abs = mae_studio, max_studio
        else:
            mae, max_abs = mae_raw, max_raw
        result["mae"] = round(float(mae), 4)
        result["mae_raw"] = round(mae_raw, 4)
        result["mae_studio_expanded"] = round(mae_studio, 4)
        result["max_abs"] = int(max_abs)
        if expected_frames is not None and frames != int(expected_frames):
            result["error"] = "decoded %d frames, expected %d" % (frames, int(expected_frames))
            return result
        # Synthetic text/gradient content at the benchmark bitrates stays far below this.
        result["ok"] = mae <= 8.0
        if not result["ok"]:
            result["error"] = "decoded frame differs too much (mae %.2f, studio %.2f)" % (mae_raw, mae_studio)
        return result
    except Exception as error:
        result["error"] = "%s: %s" % (type(error).__name__, error)
        return result
