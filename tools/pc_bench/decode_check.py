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
        def score(candidate, reference):
            diff = ImageChops.difference(candidate, reference)
            stat = ImageStat.Stat(diff)
            mae_value = sum(stat.mean) / len(stat.mean)
            extrema = diff.getextrema()
            if extrema and isinstance(extrema[0], (tuple, list)):
                max_abs = max(item[1] for item in extrema)
            elif extrema:
                max_abs = extrema[1]
            else:
                max_abs = 0
            return float(mae_value), int(max_abs)

        def luma(image, wr, wg, wb):
            r, g, b = image.split()[:3]
            t = Image.blend(r, g, wg / (wr + wg))
            return Image.blend(t, b, wb / (wr + wg + wb))

        mae_raw, max_raw = score(img, ref)
        # H.264 decoders without VUI may use a different range or matrix; compare luma under
        # both BT.709 and BT.601 decoding against the BT.709 reference luma.
        ref_luma = luma(ref, 0.2126, 0.7152, 0.0722)
        mae_l709, _ = score(luma(img, 0.2126, 0.7152, 0.0722), ref_luma)
        mae_l601, _ = score(luma(img, 0.299, 0.587, 0.114), ref_luma)
        mae_luma = min(mae_l709, mae_l601)
        # Full-resolution MAE includes codec compression noise on the dense test pattern.
        # 64x64 box averages keep real structure and colour errors while removing that noise.
        box = (64, 64)
        img_box = img.resize(box, Image.BOX)
        ref_box = ref.resize(box, Image.BOX)
        mae_box_rgb, _ = score(img_box, ref_box)
        luma_box = ref_luma.resize(box, Image.BOX)
        box_l709, _ = score(luma(img_box, 0.2126, 0.7152, 0.0722), luma_box)
        box_l601, _ = score(luma(img_box, 0.299, 0.587, 0.114), luma_box)
        mae_box_luma = min(box_l709, box_l601)
        result["mae"] = round(float(mae_raw), 4)
        result["mae_luma"] = round(float(mae_luma), 4)
        result["mae_luma_709"] = round(mae_l709, 4)
        result["mae_luma_601"] = round(mae_l601, 4)
        result["mae_box_rgb"] = round(float(mae_box_rgb), 4)
        result["mae_box_luma"] = round(float(mae_box_luma), 4)
        result["max_abs"] = int(max_raw)
        if expected_frames is not None and frames != int(expected_frames):
            result["error"] = "decoded %d frames, expected %d" % (frames, int(expected_frames))
            return result
        result["ok"] = mae_box_rgb <= 22.0 and mae_box_luma <= 18.0 and mae_raw <= 80.0
        if not result["ok"]:
            result["error"] = ("decoded frame differs too much (box luma %.2f, box rgb %.2f, full rgb %.2f)" %
                               (mae_box_luma, mae_box_rgb, mae_raw))
        return result
    except Exception as error:
        result["error"] = "%s: %s" % (type(error).__name__, error)
        return result
