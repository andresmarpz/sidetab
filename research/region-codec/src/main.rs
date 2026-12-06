//! Lossless region-update codec study for Sidetab.
//!
//! `encode <corpus> <out>` (Mac): builds frame sequences from the rendered UI corpus, finds the
//! exact dirty 16x16 blocks between consecutive frames (optionally after a vertical scroll
//! match), packs the dirty rectangles as RGB24 and encodes them with several lossless codecs.
//! It prints bytes and timings and writes every payload to `<out>` for the decode run.
//!
//! `decode <out>` (Mac or tablet, aarch64 musl static binary): decodes every payload written by
//! `encode`, checks the size, and times decode plus the copy of the rect rows into a
//! 2400x1600 RGBA canvas (the CPU side of a glTexSubImage2D upload).

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::Instant;

const W: usize = 2400;
const H: usize = 1600;
const B: usize = 16; // dirty block size

#[derive(Clone, Copy, Debug)]
struct Rect {
    x: usize,
    y: usize,
    w: usize,
    h: usize,
}

type Frame = Vec<u8>; // RGBA, W*H*4

fn load_png(path: &Path) -> (usize, usize, Vec<u8>) {
    let dec = png::Decoder::new(fs::File::open(path).unwrap());
    let mut reader = dec.read_info().unwrap();
    let mut buf = vec![0; reader.output_buffer_size()];
    let info = reader.next_frame(&mut buf).unwrap();
    let (w, h) = (info.width as usize, info.height as usize);
    let rgba = match info.color_type {
        png::ColorType::Rgba => buf[..w * h * 4].to_vec(),
        png::ColorType::Rgb => {
            let mut o = Vec::with_capacity(w * h * 4);
            for p in buf[..w * h * 3].chunks_exact(3) {
                o.extend_from_slice(&[p[0], p[1], p[2], 255]);
            }
            o
        }
        other => panic!("unsupported color type {other:?}"),
    };
    (w, h, rgba)
}

fn crop(src: &[u8], sw: usize, y0: usize, h: usize) -> Frame {
    src[y0 * sw * 4..(y0 + h) * sw * 4].to_vec()
}

/// Exact dirty 16x16 blocks, merged into rects: runs per block row, then equal runs stacked.
fn dirty_rects(a: &Frame, b: &Frame) -> Vec<Rect> {
    let bw = W / B;
    let bh = H / B;
    let mut dirty = vec![false; bw * bh];
    for by in 0..bh {
        for y in by * B..by * B + B {
            let row = y * W * 4;
            for bx in 0..bw {
                if dirty[by * bw + bx] {
                    continue;
                }
                let s = row + bx * B * 4;
                if a[s..s + B * 4] != b[s..s + B * 4] {
                    dirty[by * bw + bx] = true;
                }
            }
        }
    }
    let mut out: Vec<Rect> = Vec::new();
    let mut open: Vec<usize> = Vec::new(); // indices into out that end at the previous block row
    for by in 0..bh {
        let mut next_open = Vec::new();
        let mut bx = 0;
        while bx < bw {
            if !dirty[by * bw + bx] {
                bx += 1;
                continue;
            }
            let start = bx;
            while bx < bw && dirty[by * bw + bx] {
                bx += 1;
            }
            let (x, w) = (start * B, (bx - start) * B);
            if let Some(&i) = open.iter().find(|&&i| out[i].x == x && out[i].w == w) {
                out[i].h += B;
                next_open.push(i);
            } else {
                out.push(Rect { x, y: by * B, w, h: B });
                next_open.push(out.len() - 1);
            }
        }
        open = next_open;
    }
    out
}

fn bbox(rects: &[Rect]) -> Option<Rect> {
    let x0 = rects.iter().map(|r| r.x).min()?;
    let y0 = rects.iter().map(|r| r.y).min()?;
    let x1 = rects.iter().map(|r| r.x + r.w).max()?;
    let y1 = rects.iter().map(|r| r.y + r.h).max()?;
    Some(Rect { x: x0, y: y0, w: x1 - x0, h: y1 - y0 })
}

fn row_hash(f: &Frame, y: usize, x: usize, w: usize) -> u64 {
    // FNV-1a over the row slice; fine for matching, not security.
    let mut h: u64 = 0xcbf29ce484222325;
    for &v in &f[(y * W + x) * 4..(y * W + x + w) * 4] {
        h ^= v as u64;
        h = h.wrapping_mul(0x100000001b3);
    }
    h
}

/// Finds the vertical shift dy (cur row y == prev row y+dy) inside the dirty bbox that explains
/// the most rows. Returns the predicted frame (prev with the bbox rows shifted) and dy.
fn scroll_predict(prev: &Frame, cur: &Frame, bb: Rect) -> Option<(Frame, i32)> {
    let hp: Vec<u64> = (0..H).map(|y| row_hash(prev, y, bb.x, bb.w)).collect();
    let hc: Vec<u64> = (bb.y..bb.y + bb.h).map(|y| row_hash(cur, y, bb.x, bb.w)).collect();
    let mut best = (0usize, 0i32);
    for dy in -400i32..=400 {
        if dy == 0 {
            continue;
        }
        let mut n = 0;
        for (i, &h) in hc.iter().enumerate() {
            let py = (bb.y + i) as i32 + dy;
            if py >= bb.y as i32 && py < (bb.y + bb.h) as i32 && hp[py as usize] == h && hp[bb.y + i] != h {
                n += 1;
            }
        }
        if n > best.0 {
            best = (n, dy);
        }
    }
    if best.0 < bb.h / 4 {
        return None;
    }
    let dy = best.1;
    let mut pred = prev.clone();
    for y in bb.y..bb.y + bb.h {
        let py = y as i32 + dy;
        if py >= bb.y as i32 && py < (bb.y + bb.h) as i32 {
            let (d, s) = ((y * W + bb.x) * 4, (py as usize * W + bb.x) * 4);
            pred[d..d + bb.w * 4].copy_from_slice(&prev[s..s + bb.w * 4]);
        }
    }
    Some((pred, dy))
}

fn pack_rgb(f: &Frame, rects: &[Rect]) -> Vec<u8> {
    let mut o = Vec::new();
    for r in rects {
        for y in r.y..r.y + r.h {
            for p in f[(y * W + r.x) * 4..(y * W + r.x + r.w) * 4].chunks_exact(4) {
                o.extend_from_slice(&p[..3]);
            }
        }
    }
    o
}

fn xor(a: &[u8], b: &[u8]) -> Vec<u8> {
    a.iter().zip(b).map(|(x, y)| x ^ y).collect()
}

fn rect_slices<'a>(buf: &'a [u8], rects: &[Rect]) -> Vec<&'a [u8]> {
    let mut v = Vec::new();
    let mut off = 0;
    for r in rects {
        let n = r.w * r.h * 3;
        v.push(&buf[off..off + n]);
        off += n;
    }
    v
}

fn png_rects(raw: &[u8], rects: &[Rect], comp: png::Compression) -> Vec<u8> {
    let mut out = Vec::new();
    for (r, px) in rects.iter().zip(rect_slices(raw, rects)) {
        let mut e = png::Encoder::new(&mut out, r.w as u32, r.h as u32);
        e.set_color(png::ColorType::Rgb);
        e.set_compression(comp);
        e.set_filter(png::FilterType::Paeth);
        e.write_header().unwrap().write_image_data(px).unwrap();
    }
    out
}

fn qoi_rects(raw: &[u8], rects: &[Rect]) -> Vec<u8> {
    let mut out = Vec::new();
    for (r, px) in rects.iter().zip(rect_slices(raw, rects)) {
        out.extend(qoi::encode_to_vec(px, r.w as u32, r.h as u32).unwrap());
    }
    out
}

fn pct(v: &mut [f64], p: f64) -> f64 {
    if v.is_empty() {
        return 0.0;
    }
    v.sort_by(|a, b| a.partial_cmp(b).unwrap());
    v[((v.len() - 1) as f64 * p).round() as usize]
}

fn time<T>(reps: usize, mut f: impl FnMut() -> T) -> (T, f64) {
    let mut best = f64::MAX;
    let mut out = None;
    for _ in 0..reps {
        let t = Instant::now();
        let r = f();
        best = best.min(t.elapsed().as_secs_f64() * 1e3);
        out = Some(r);
    }
    (out.unwrap(), best)
}

struct Seq {
    name: String,
    frames: Vec<Frame>,
    scroll: bool,
}

fn sequences(corpus: &Path) -> Vec<Seq> {
    let mut seqs = Vec::new();
    for (name, scroll) in [("typing", false), ("hover", false), ("drag", false), ("codescroll", true)] {
        let mut files: Vec<PathBuf> = fs::read_dir(corpus.join(name)).unwrap().map(|e| e.unwrap().path()).collect();
        files.sort();
        let frames = files.iter().map(|p| load_png(p).2).collect();
        seqs.push(Seq { name: name.into(), frames, scroll });
    }
    // Browser scroll: a sticky 104 px header stays, the page moves under it.
    let (tw, th, tall) = load_png(&corpus.join("article-tall.png"));
    assert_eq!(tw, W);
    let header = crop(&tall, tw, 0, 104);
    for speed in [8usize, 40] {
        let mut frames = Vec::new();
        for k in 0..25 {
            let off = 104 + k * speed;
            assert!(off + H - 104 <= th);
            let mut f = header.clone();
            f.extend_from_slice(&tall[off * tw * 4..(off + H - 104) * tw * 4]);
            frames.push(f);
        }
        seqs.push(Seq { name: format!("pagescroll{speed}"), frames, scroll: true });
    }
    seqs
}

const CODECS: [&str; 7] = ["raw", "lz4", "zstd1", "zstd3", "xor-zstd1", "qoi", "png"];

#[cfg(target_os = "macos")]
fn encode(corpus: &Path, out: &Path) {
    fs::create_dir_all(out).unwrap();
    let mut manifest = String::new();
    println!(
        "| sequence | frames | scroll | dirty Mpx p50/p95 | {} | enc ms p50/p95 (lz4, zstd1, qoi, png) | detect ms p50 |",
        CODECS.map(|c| format!("{c} KB p50/p95")).join(" | ")
    );
    println!("|{}", "---|".repeat(6 + CODECS.len()));
    for seq in sequences(corpus) {
        let modes: &[bool] = if seq.scroll { &[false, true] } else { &[false] };
        for &use_scroll in modes {
            let mut dirty = Vec::new();
            let mut sizes: Vec<Vec<f64>> = vec![Vec::new(); CODECS.len()];
            let mut enc: Vec<Vec<f64>> = vec![Vec::new(); 4];
            let mut detect = Vec::new();
            for i in 1..seq.frames.len() {
                let (prev, cur) = (&seq.frames[i - 1], &seq.frames[i]);
                let t = Instant::now();
                let mut rects = dirty_rects(prev, cur);
                let mut base = prev.clone();
                let mut dy = 0;
                if use_scroll {
                    if let Some(bb) = bbox(&rects) {
                        if let Some((pred, d)) = scroll_predict(prev, cur, bb) {
                            rects = dirty_rects(&pred, cur);
                            base = pred;
                            dy = d;
                        }
                    }
                }
                detect.push(t.elapsed().as_secs_f64() * 1e3);
                let px: usize = rects.iter().map(|r| r.w * r.h).sum();
                dirty.push(px as f64 / 1e6);
                let raw = pack_rgb(cur, &rects);
                let prevraw = pack_rgb(&base, &rects);
                let (lz4, t_lz4) = time(3, || lz4_flex::block::compress(&raw));
                let (z1, t_z1) = time(3, || zstd::bulk::compress(&raw, 1).unwrap());
                let z3 = zstd::bulk::compress(&raw, 3).unwrap();
                let xz = zstd::bulk::compress(&xor(&raw, &prevraw), 1).unwrap();
                let (q, t_q) = time(3, || qoi_rects(&raw, &rects));
                let (p, t_p) = time(1, || png_rects(&raw, &rects, png::Compression::Fast));
                let payloads: [&[u8]; 7] = [&raw, &lz4, &z1, &z3, &xz, &q, &p];
                for (k, pl) in payloads.iter().enumerate() {
                    sizes[k].push(pl.len() as f64 / 1024.0);
                }
                for (k, t) in [t_lz4, t_z1, t_q, t_p].into_iter().enumerate() {
                    enc[k].push(t);
                }
                // Payloads for the decode run (rects in the manifest).
                let dir = out.join(format!("{}{}", seq.name, if use_scroll { "-scroll" } else { "" }));
                fs::create_dir_all(&dir).unwrap();
                for (name, pl) in [("lz4", &lz4), ("zst", &z1), ("qoi", &q)] {
                    fs::write(dir.join(format!("{i:03}.{name}")), pl).unwrap();
                }
                let rs: Vec<String> = rects.iter().map(|r| format!("{},{},{},{}", r.x, r.y, r.w, r.h)).collect();
                manifest += &format!("{} {i:03} {} {} {}\n", dir.file_name().unwrap().to_str().unwrap(), raw.len(), dy, rs.join(";"));
            }
            let cols: Vec<String> = sizes
                .iter_mut()
                .map(|s| {
                    let (a, b) = (pct(s, 0.5), pct(s, 0.95));
                    format!("{a:.1} / {b:.1}")
                })
                .collect();
            let e: Vec<String> = enc.iter_mut().map(|s| format!("{:.2}/{:.2}", pct(s, 0.5), pct(s, 0.95))).collect();
            println!(
                "| {} | {} | {} | {:.3} / {:.3} | {} | {} | {:.2} |",
                seq.name,
                seq.frames.len() - 1,
                if use_scroll { "yes" } else { "no" },
                pct(&mut dirty, 0.5),
                pct(&mut dirty, 0.95),
                cols.join(" | "),
                e.join(", "),
                pct(&mut detect, 0.5)
            );
        }
    }
    let mut f = fs::File::create(out.join("manifest.txt")).unwrap();
    f.write_all(manifest.as_bytes()).unwrap();
}

fn decode(out: &Path) {
    let manifest = fs::read_to_string(out.join("manifest.txt")).unwrap();
    let mut canvas = vec![0u8; W * H * 4];
    println!("| payload set | frames | lz4 dec+copy ms p50/p95 | zstd dec+copy ms p50/p95 | qoi dec+copy ms p50/p95 | copy only ms p50 |");
    println!("|---|---|---|---|---|---|");
    let mut by_seq: Vec<(String, Vec<String>)> = Vec::new();
    for line in manifest.lines() {
        let seq = line.split(' ').next().unwrap().to_string();
        match by_seq.last_mut() {
            Some((s, v)) if *s == seq => v.push(line.into()),
            _ => by_seq.push((seq, vec![line.into()])),
        }
    }
    for (seq, lines) in by_seq {
        let mut t = [Vec::new(), Vec::new(), Vec::new(), Vec::new()];
        for line in &lines {
            let parts: Vec<&str> = line.splitn(5, ' ').collect();
            let (frame, raw_len) = (parts[1], parts[2].parse::<usize>().unwrap());
            let rects: Vec<Rect> = parts.get(4).filter(|s| !s.is_empty()).map_or(Vec::new(), |s| {
                s.split(';')
                    .map(|r| {
                        let v: Vec<usize> = r.split(',').map(|x| x.parse().unwrap()).collect();
                        Rect { x: v[0], y: v[1], w: v[2], h: v[3] }
                    })
                    .collect()
            });
            let dir = out.join(&seq);
            let lz4 = fs::read(dir.join(format!("{frame}.lz4"))).unwrap();
            let zst = fs::read(dir.join(format!("{frame}.zst"))).unwrap();
            let qoi = fs::read(dir.join(format!("{frame}.qoi"))).unwrap();
            let blit = |canvas: &mut [u8], raw: &[u8]| {
                let mut off = 0;
                for r in &rects {
                    for y in r.y..r.y + r.h {
                        let d = (y * W + r.x) * 4;
                        for (dst, src) in canvas[d..d + r.w * 4].chunks_exact_mut(4).zip(raw[off..off + r.w * 3].chunks_exact(3)) {
                            dst[..3].copy_from_slice(src);
                            dst[3] = 255;
                        }
                        off += r.w * 3;
                    }
                }
            };
            let (_, a) = time(5, || {
                let raw = lz4_flex::block::decompress(&lz4, raw_len).unwrap();
                blit(&mut canvas, &raw);
            });
            let (_, b) = time(5, || {
                let mut raw = Vec::with_capacity(raw_len);
                let mut dec = ruzstd::decoding::StreamingDecoder::new(&zst[..]).unwrap();
                std::io::Read::read_to_end(&mut dec, &mut raw).unwrap();
                assert_eq!(raw.len(), raw_len);
                blit(&mut canvas, &raw);
            });
            let (_, c) = time(5, || {
                let mut off = 0;
                let mut raw = Vec::with_capacity(raw_len);
                for _ in &rects {
                    let (hdr, px) = qoi::decode_to_vec(&qoi[off..]).unwrap();
                    off += qoi_len(&qoi[off..], hdr.width as usize * hdr.height as usize);
                    raw.extend(px);
                }
                assert_eq!(raw.len(), raw_len);
                blit(&mut canvas, &raw);
            });
            let rawbuf = vec![7u8; raw_len];
            let (_, d) = time(5, || blit(&mut canvas, &rawbuf));
            for (k, v) in [a, b, c, d].into_iter().enumerate() {
                t[k].push(v);
            }
        }
        let f = |v: &mut Vec<f64>| format!("{:.2} / {:.2}", pct(v, 0.5), pct(v, 0.95));
        let [mut a, mut b, mut c, mut d] = t;
        println!("| {seq} | {} | {} | {} | {} | {:.2} |", lines.len(), f(&mut a), f(&mut b), f(&mut c), pct(&mut d, 0.5));
    }
}

/// Byte length of one QOI image at the start of `buf` (header + chunks + 8-byte end marker).
fn qoi_len(buf: &[u8], _pixels: usize) -> usize {
    let end = [0u8, 0, 0, 0, 0, 0, 0, 1];
    let mut i = 14;
    while i + 8 <= buf.len() {
        if buf[i..i + 8] == end {
            return i + 8;
        }
        // Skip one chunk so the marker is never matched inside chunk data.
        let b = buf[i];
        i += match b {
            0xfe => 4,
            0xff => 5,
            _ if b >> 6 == 0b10 => 2,
            _ => 1,
        };
    }
    buf.len()
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(String::as_str) {
        #[cfg(target_os = "macos")]
        Some("encode") => encode(Path::new(&args[2]), Path::new(&args[3])),
        Some("decode") => decode(Path::new(&args[2])),
        _ => eprintln!("usage: region-codec encode <corpus> <out> | decode <out>"),
    }
}
