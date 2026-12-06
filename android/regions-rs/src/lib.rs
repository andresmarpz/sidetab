//! Lossless region decoding for the Sidetab tablet.
//!
//! The wire format is docs/specs/01-lossless-regions.md §3.1: a header, a list of block-aligned
//! rectangles, a chunk table and one compressed byte stream. This crate parses the header,
//! decompresses the chunks into one RGB24 buffer and expands that to RGBA for the GL upload.
//!
//! Nothing here may panic on hostile input: every length is checked before it is used.

/// Block side on the wire, the same grid STILL and DIRTY use.
pub const BLOCK: u32 = 64;

/// Rules of §3.1 enforced by [parse_header].
pub const MAX_RECTS: usize = 2048;
pub const MAX_CHUNKS: usize = 64;
pub const MAX_CHUNK_RAW: u32 = 1 << 20;

/// Decompression is parallel above this many raw bytes.
pub const PARALLEL_RAW: usize = 524_288;
/// RGBA expansion is parallel above this many pixels.
pub const PARALLEL_PIXELS: usize = 524_288;
const MAX_THREADS: usize = 4;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Codec {
    Raw = 0,
    Zstd = 1,
    Lz4 = 2,
}

impl Codec {
    pub fn from_i32(value: i32) -> Option<Codec> {
        match value {
            0 => Some(Codec::Raw),
            1 => Some(Codec::Zstd),
            2 => Some(Codec::Lz4),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Chunk {
    pub raw_len: u32,
    pub comp_len: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Rect {
    pub x: u16,
    pub y: u16,
    pub w: u16,
    pub h: u16,
}

impl Rect {
    pub fn pixels(&self) -> u64 {
        self.w as u64 * self.h as u64
    }
}

/// A REGION header: everything before the chunk bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Header {
    pub pts_us: u64,
    pub flags: u8,
    pub codec: Codec,
    pub rects: Vec<Rect>,
    pub chunks: Vec<Chunk>,
    /// Offset of the first chunk byte in the payload.
    pub data_offset: usize,
}

impl Header {
    pub fn refresh(&self) -> bool {
        self.flags & 1 != 0
    }

    /// `Σ rawLen`, the size of the RGB24 buffer the chunks decompress to.
    pub fn raw_len(&self) -> u64 {
        self.chunks.iter().map(|c| c.raw_len as u64).sum()
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum RegionError {
    BadCodec,
    BadChunk(usize),
    Length(usize),
    TooLarge,
    Truncated,
}

fn read_u16(data: &[u8], at: usize) -> Result<u16, RegionError> {
    let bytes = data.get(at..at + 2).ok_or(RegionError::Truncated)?;
    Ok(u16::from_be_bytes([bytes[0], bytes[1]]))
}

fn read_u32(data: &[u8], at: usize) -> Result<u32, RegionError> {
    let bytes = data.get(at..at + 4).ok_or(RegionError::Truncated)?;
    Ok(u32::from_be_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]))
}

fn read_u64(data: &[u8], at: usize) -> Result<u64, RegionError> {
    let bytes = data.get(at..at + 8).ok_or(RegionError::Truncated)?;
    Ok(u64::from_be_bytes([
        bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
    ]))
}

fn parse_rects(
    data: &[u8],
    count: usize,
    canvas_w: u32,
    canvas_h: u32,
) -> Result<(Vec<Rect>, usize), RegionError> {
    let table_end = 12 + count * 8;
    if data.len() < table_end {
        return Err(RegionError::Truncated);
    }
    if canvas_w == 0 || canvas_h == 0 {
        return Err(RegionError::Length(0));
    }
    let blocks_x = canvas_w.div_ceil(BLOCK) as usize;
    let blocks_y = canvas_h.div_ceil(BLOCK) as usize;
    let mut taken = vec![false; blocks_x * blocks_y];
    let mut rects = Vec::with_capacity(count);
    let mut pixels: u64 = 0;
    for index in 0..count {
        let at = 12 + index * 8;
        let rect = Rect {
            x: read_u16(data, at)?,
            y: read_u16(data, at + 2)?,
            w: read_u16(data, at + 4)?,
            h: read_u16(data, at + 6)?,
        };
        check_rect(rect, canvas_w, canvas_h).map_err(|_| RegionError::Length(index))?;
        let block_x = rect.x as usize / BLOCK as usize;
        let block_y = rect.y as usize / BLOCK as usize;
        let right = (rect.x as u32 + rect.w as u32).div_ceil(BLOCK) as usize;
        let bottom = (rect.y as u32 + rect.h as u32).div_ceil(BLOCK) as usize;
        for row in block_y..bottom {
            for column in block_x..right {
                let slot = taken
                    .get_mut(row * blocks_x + column)
                    .ok_or(RegionError::Length(index))?;
                if *slot {
                    return Err(RegionError::Length(index));
                }
                *slot = true;
            }
        }
        pixels += rect.pixels();
        rects.push(rect);
    }
    let pixels = pixels * 3;
    if pixels > u64::from(u32::MAX) {
        return Err(RegionError::TooLarge);
    }
    Ok((rects, pixels as usize))
}

fn check_rect(rect: Rect, canvas_w: u32, canvas_h: u32) -> Result<(), ()> {
    let x = rect.x as u32;
    let y = rect.y as u32;
    let w = rect.w as u32;
    let h = rect.h as u32;
    if w == 0 || h == 0 || x >= canvas_w || y >= canvas_h {
        return Err(());
    }
    if x + w > canvas_w || y + h > canvas_h {
        return Err(());
    }
    if !x.is_multiple_of(BLOCK) || !y.is_multiple_of(BLOCK) {
        return Err(());
    }
    if x + w < canvas_w && !w.is_multiple_of(BLOCK) {
        return Err(());
    }
    if y + h < canvas_h && !h.is_multiple_of(BLOCK) {
        return Err(());
    }
    Ok(())
}

/// Parses and validates a REGION payload (docs/specs/01-lossless-regions.md §3.1).
///
/// The checks are the receiver's: header lengths, codec, rectangle rules, the per-block overlap
/// bitmap, the chunk table, `Σ rawLen == Σ w*h*3`, each `rawLen <= 1 MiB`, `Σ rawLen <= max_raw`
/// and `Σ compLen == data.len() - data_offset`.
pub fn parse_header(
    payload: &[u8],
    canvas_w: u32,
    canvas_h: u32,
    max_raw: u32,
) -> Result<Header, RegionError> {
    if payload.len() < 12 {
        return Err(RegionError::Truncated);
    }
    let pts_us = read_u64(payload, 0)?;
    let flags = payload[8];
    let codec = Codec::from_i32(i32::from(payload[9])).ok_or(RegionError::BadCodec)?;
    let rect_count = read_u16(payload, 10)? as usize;
    if rect_count == 0 || rect_count > MAX_RECTS {
        return Err(RegionError::Length(rect_count));
    }
    let (rects, pixel_bytes) = parse_rects(payload, rect_count, canvas_w, canvas_h)?;

    let chunk_count_at = 12 + rect_count * 8;
    let chunk_count = read_u16(payload, chunk_count_at)? as usize;
    if chunk_count == 0 || chunk_count > MAX_CHUNKS {
        return Err(RegionError::BadChunk(chunk_count));
    }
    let table_at = chunk_count_at + 2;
    let data_offset = table_at + chunk_count * 8;
    if payload.len() < data_offset {
        return Err(RegionError::Truncated);
    }
    let mut chunks = Vec::with_capacity(chunk_count);
    let mut raw_total: u64 = 0;
    let mut comp_total: u64 = 0;
    for index in 0..chunk_count {
        let at = table_at + index * 8;
        let raw_len = read_u32(payload, at)?;
        let comp_len = read_u32(payload, at + 4)?;
        if raw_len > MAX_CHUNK_RAW {
            return Err(RegionError::TooLarge);
        }
        if raw_len == 0 {
            return Err(RegionError::BadChunk(index));
        }
        if codec == Codec::Raw && comp_len != raw_len {
            return Err(RegionError::BadChunk(index));
        }
        raw_total += u64::from(raw_len);
        comp_total += u64::from(comp_len);
        chunks.push(Chunk { raw_len, comp_len });
    }
    if raw_total > u64::from(max_raw) {
        return Err(RegionError::TooLarge);
    }
    if raw_total != pixel_bytes as u64 {
        return Err(RegionError::Length(raw_total as usize));
    }
    let data_len = (payload.len() - data_offset) as u64;
    if comp_total != data_len {
        return Err(RegionError::Length(comp_total as usize));
    }
    Ok(Header {
        pts_us,
        flags,
        codec,
        rects,
        chunks,
        data_offset,
    })
}

/// Decompresses `chunks` from `data` into `rgb`, whose length must equal `Σ raw_len`.
///
/// Each chunk is independent: raw copies, zstd is one frame, lz4 is one block. Chunks are
/// contiguous in both buffers, so large inputs split into at most four contiguous ranges, one
/// thread each (std::thread::scope). Every result length is checked against `raw_len`.
pub fn decompress(
    codec: Codec,
    data: &[u8],
    chunks: &[Chunk],
    rgb: &mut [u8],
) -> Result<(), RegionError> {
    if chunks.is_empty() {
        return Err(RegionError::BadChunk(0));
    }
    let mut spans = Vec::with_capacity(chunks.len());
    let mut comp_at: u64 = 0;
    let mut raw_at: u64 = 0;
    for (index, chunk) in chunks.iter().enumerate() {
        if chunk.raw_len > MAX_CHUNK_RAW {
            return Err(RegionError::TooLarge);
        }
        let comp_end = comp_at + u64::from(chunk.comp_len);
        let raw_end = raw_at + u64::from(chunk.raw_len);
        if comp_end > data.len() as u64 || raw_end > rgb.len() as u64 {
            return Err(RegionError::BadChunk(index));
        }
        spans.push((comp_at as usize, comp_end as usize, raw_at as usize, raw_end as usize));
        comp_at = comp_end;
        raw_at = raw_end;
    }
    if comp_at != data.len() as u64 {
        return Err(RegionError::Length(comp_at as usize));
    }
    if raw_at != rgb.len() as u64 {
        return Err(RegionError::Length(raw_at as usize));
    }
    if raw_at as usize <= PARALLEL_RAW {
        for (comp_start, comp_end, raw_start, raw_end) in spans {
            decompress_chunk(
                codec,
                &data[comp_start..comp_end],
                &mut rgb[raw_start..raw_end],
            )?;
        }
        return Ok(());
    }
    let threads = spans.len().min(MAX_THREADS);
    let per = spans.len().div_ceil(threads);
    let mut groups: Vec<&mut [u8]> = Vec::with_capacity(threads);
    let mut rest = rgb;
    for group in 0..threads {
        let first = group * per;
        if first >= spans.len() {
            break;
        }
        let last = ((group + 1) * per).min(spans.len());
        let raw_start = spans[first].2;
        let raw_end = spans[last - 1].3;
        let (head, tail) = rest.split_at_mut(raw_end - raw_start);
        groups.push(head);
        rest = tail;
    }
    let mut failure: Option<RegionError> = None;
    std::thread::scope(|scope| {
        let mut handles = Vec::with_capacity(groups.len());
        for (group, slice) in groups.into_iter().enumerate() {
            let first = group * per;
            let last = ((group + 1) * per).min(spans.len());
            let range = &spans[first..last];
            handles.push(scope.spawn(move || {
                let at = slice;
                for (comp_start, comp_end, raw_start, raw_end) in range.iter().copied() {
                    let base = range[0].2;
                    let out = &mut at[raw_start - base..raw_end - base];
                    decompress_chunk(codec, &data[comp_start..comp_end], out)?;
                }
                Ok::<(), RegionError>(())
            }));
        }
        for handle in handles {
            match handle.join() {
                Ok(Ok(())) => {}
                Ok(Err(error)) => {
                    if failure.is_none() {
                        failure = Some(error);
                    }
                }
                Err(_) => {
                    if failure.is_none() {
                        failure = Some(RegionError::Length(0));
                    }
                }
            }
        }
    });
    match failure {
        Some(error) => Err(error),
        None => Ok(()),
    }
}

fn decompress_chunk(codec: Codec, src: &[u8], out: &mut [u8]) -> Result<(), RegionError> {
    match codec {
        Codec::Raw => {
            if src.len() != out.len() {
                return Err(RegionError::Length(src.len()));
            }
            out.copy_from_slice(src);
            Ok(())
        }
        Codec::Zstd => {
            let size = zstd::bulk::decompress_to_buffer(src, out)
                .map_err(|_| RegionError::Length(out.len()))?;
            if size != out.len() {
                return Err(RegionError::Length(size));
            }
            Ok(())
        }
        Codec::Lz4 => {
            let size = lz4_flex::block::decompress_into(src, out)
                .map_err(|_| RegionError::Length(out.len()))?;
            if size != out.len() {
                return Err(RegionError::Length(size));
            }
            Ok(())
        }
    }
}

/// RGB24 to RGBA with alpha 255. Writes `min(rgb.len()/3, rgba.len()/4)` pixels and returns it.
///
/// Parallel above [PARALLEL_PIXELS] pixels. A short output is filled as far as it goes and never
/// read or written past either end.
pub fn expand_rgba(rgb: &[u8], rgba: &mut [u8]) -> usize {
    let pixels = (rgb.len() / 3).min(rgba.len() / 4);
    if pixels == 0 {
        return 0;
    }
    let rgb = &rgb[..pixels * 3];
    let rgba = &mut rgba[..pixels * 4];
    if pixels <= PARALLEL_PIXELS {
        expand_range(rgb, rgba);
        return pixels;
    }
    let threads = MAX_THREADS;
    let per = pixels.div_ceil(threads);
    let mut rest = rgba;
    let mut groups: Vec<(&[u8], &mut [u8])> = Vec::with_capacity(threads);
    for group in 0..threads {
        let first = group * per;
        if first >= pixels {
            break;
        }
        let last = ((group + 1) * per).min(pixels);
        let (head, tail) = rest.split_at_mut((last - first) * 4);
        groups.push((&rgb[first * 3..last * 3], head));
        rest = tail;
    }
    std::thread::scope(|scope| {
        for (source, target) in groups {
            scope.spawn(move || expand_range(source, target));
        }
    });
    pixels
}

fn expand_range(rgb: &[u8], rgba: &mut [u8]) {
    let pixels = (rgb.len() / 3).min(rgba.len() / 4);
    for index in 0..pixels {
        let src = index * 3;
        let dst = index * 4;
        rgba[dst] = rgb[src];
        rgba[dst + 1] = rgb[src + 1];
        rgba[dst + 2] = rgb[src + 2];
        rgba[dst + 3] = 255;
    }
}

/// The JNI entry's head: checks the table, then decompresses and expands into `dst`.
///
/// `dst` is a direct RGBA buffer. Returns the RGBA bytes written, or a negative code:
/// -1 bad codec, -2 bad chunk table or source range, -3 decompress failed or wrong length,
/// -4 dst too small or not direct, -5 too large.
#[cfg(not(test))]
mod jni_impl {
    use super::*;
    use jni::objects::{JByteArray, JByteBuffer, JIntArray, JObject};
    use std::cell::RefCell;
    use jni::sys::jint;
    use jni::JNIEnv;

    /// Largest canvas the protocol allows (4096x4096) as RGB24. The Kotlin parser already holds a
    /// REGION to the advertised `maxRawBytes` (W*H*3), and `dst` (canvas-sized RGBA) bounds the
    /// write, so this only stops absurd chunk tables. A fixed 2400x1600 cap would reject every
    /// refresh on a larger tablet and re-request it forever.
    const MAX_RAW: u64 = 4096 * 4096 * 3;

    thread_local! {
        /// Scratch source bytes for the JNI entry, reused across calls and never shrunk.
        static SRC: RefCell<Vec<i8>> = const { RefCell::new(Vec::new()) };
        /// Scratch RGB24 bytes for the JNI entry, reused across calls and never shrunk.
        static RGB: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
    }

    /// The bytes behind a `Vec<i8>` as unsigned bytes. `i8` and `u8` have the same layout.
    fn as_bytes(data: &[i8]) -> &[u8] {
        // SAFETY: the two types are byte-sized and this borrows the same allocation.
        unsafe { std::slice::from_raw_parts(data.as_ptr() as *const u8, data.len()) }
    }

    #[no_mangle]
    pub extern "system" fn Java_com_andresmarpz_sidetab_RegionCodec_nativeDecode(
        env: JNIEnv,
        _this: JObject,
        codec: jint,
        src: JByteArray,
        src_off: jint,
        src_len: jint,
        chunks: JIntArray,
        dst: JByteBuffer,
    ) -> jint {
        decode(&env, codec, &src, src_off, src_len, &chunks, &dst).unwrap_or_else(|code| code)
    }

    fn decode(
        env: &JNIEnv,
        codec: jint,
        src: &JByteArray,
        src_off: jint,
        src_len: jint,
        chunks: &JIntArray,
        dst: &JByteBuffer,
    ) -> Result<jint, jint> {
        let codec = Codec::from_i32(codec).ok_or(-1)?;
        if src_off < 0 || src_len <= 0 {
            return Err(-2);
        }
        let src_size = env.get_array_length(src).map_err(|_| -2)? as i64;
        if i64::from(src_off) + i64::from(src_len) > src_size {
            return Err(-2);
        }
        let values = env.get_array_length(chunks).map_err(|_| -2)? as usize;
        if values == 0 || !values.is_multiple_of(2) {
            return Err(-2);
        }
        let mut table = vec![0i32; values];
        env.get_int_array_region(chunks, 0, &mut table)
            .map_err(|_| -2)?;
        let mut list = Vec::with_capacity(values / 2);
        let mut raw_total: u64 = 0;
        let mut comp_total: u64 = 0;
        for pair in table.as_chunks::<2>().0 {
            let raw = pair[0];
            let comp = pair[1];
            if raw <= 0 || comp < 0 {
                return Err(-2);
            }
            if u64::from(raw as u32) > u64::from(MAX_CHUNK_RAW) {
                return Err(-5);
            }
            raw_total += u64::from(raw as u32);
            comp_total += u64::from(comp as u32);
            list.push(Chunk {
                raw_len: raw as u32,
                comp_len: comp as u32,
            });
        }
        if raw_total > MAX_RAW {
            return Err(-5);
        }
        // Chunk boundaries may split a pixel; the whole stream may not.
        if !raw_total.is_multiple_of(3) {
            return Err(-2);
        }
        if comp_total != u64::from(src_len as u32) {
            return Err(-2);
        }
        let rgba_len = (raw_total / 3 * 4) as usize;
        let address = env.get_direct_buffer_address(dst).map_err(|_| -4)?;
        let capacity = env.get_direct_buffer_capacity(dst).map_err(|_| -4)?;
        if address.is_null() || capacity < rgba_len {
            return Err(-4);
        }

        let mut source_ok = false;
        SRC.with(|cell| {
            let mut buffer = cell.borrow_mut();
            let len = src_len as usize;
            if buffer.len() < len {
                buffer.resize(len, 0);
            }
            if env
                .get_byte_array_region(src, src_off, &mut buffer[..len])
                .is_err()
            {
                return;
            }
            RGB.with(|rgba| {
                let mut rgb = rgba.borrow_mut();
                let total = raw_total as usize;
                if rgb.len() < total {
                    rgb.resize(total, 0);
                }
                if decompress(codec, as_bytes(&buffer[..len]), &list, &mut rgb[..total]).is_err() {
                    return;
                }
                source_ok = true;
            });
        });
        if !source_ok {
            return Err(-3);
        }
        // SAFETY: the JNI spec says a direct buffer's address is the start of its capacity bytes.
        let out = unsafe { std::slice::from_raw_parts_mut(address, capacity) };
        RGB.with(|cell| {
            let rgb = cell.borrow();
            expand_rgba(&rgb[..raw_total as usize], &mut out[..rgba_len]);
        });
        Ok(rgba_len as jint)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chunk(raw: u32, comp: u32) -> Chunk {
        Chunk { raw_len: raw, comp_len: comp }
    }

    #[test]
    fn parse_rejects_a_short_header() {
        assert_eq!(parse_header(&[0u8; 11], 64, 64, 4096), Err(RegionError::Truncated));
    }

    #[test]
    fn parse_rejects_zero_rects() {
        let mut payload = vec![0u8; 12];
        payload[10] = 0;
        payload[11] = 0;
        assert!(matches!(parse_header(&payload, 64, 64, 4096), Err(RegionError::Length(_))));
    }

    #[test]
    fn parse_rejects_zero_chunks() {
        let mut payload = vec![0u8; 12];
        payload[11] = 1; // one rect
        payload[9] = 0; // raw
        payload.extend_from_slice(&[0, 0, 0, 0, 0, 64, 0, 64]); // 0,0,64,64
        payload.extend_from_slice(&[0, 0]); // chunkCount 0
        assert!(matches!(parse_header(&payload, 64, 64, 4096), Err(RegionError::BadChunk(0))));
    }

    #[test]
    fn decompress_rejects_a_truncated_chunk() {
        let mut rgb = vec![0u8; 12];
        let err = decompress(Codec::Raw, &[1, 2, 3], &[chunk(12, 6)], &mut rgb);
        assert_eq!(err, Err(RegionError::BadChunk(0)));
    }

    #[test]
    fn decompress_rejects_a_length_mismatch() {
        let mut rgb = vec![0u8; 12];
        // The table says 11 bytes; one byte is left over and rawLen does not match the table.
        let err = decompress(Codec::Raw, &[0u8; 12], &[chunk(11, 11)], &mut rgb);
        assert_eq!(err, Err(RegionError::Length(11)));
    }

    #[test]
    fn decompress_rejects_zero_chunks() {
        let mut rgb = vec![0u8; 0];
        assert_eq!(decompress(Codec::Raw, &[], &[], &mut rgb), Err(RegionError::BadChunk(0)));
    }

    #[test]
    fn decompress_rejects_a_huge_raw_length() {
        let mut rgb = vec![0u8; 8];
        let err = decompress(Codec::Raw, &[0u8; 8], &[chunk((1 << 20) + 1, 8)], &mut rgb);
        assert_eq!(err, Err(RegionError::TooLarge));
    }

    #[test]
    fn decompress_and_expand_round_trip() {
        let raw: Vec<u8> = (0..300u32).map(|v| (v % 251) as u8).collect();
        let mut rgb = vec![0u8; raw.len()];
        decompress(Codec::Raw, &raw, &[chunk(raw.len() as u32, raw.len() as u32)], &mut rgb).unwrap();
        assert_eq!(rgb, raw);
        let mut rgba = vec![0u8; raw.len() / 3 * 4];
        let written = expand_rgba(&rgb, &mut rgba);
        assert_eq!(written, 100);
        assert_eq!(&rgba[0..4], &[raw[0], raw[1], raw[2], 255]);
        assert_eq!(&rgba[396..400], &[raw[297], raw[298], raw[299], 255]);
    }

    #[test]
    fn decompress_splits_large_inputs_across_threads() {
        // 600,000 bytes is above PARALLEL_RAW, so the chunks go through the scoped threads.
        let total = 600_000;
        let raw: Vec<u8> = (0..total).map(|v| (v % 253) as u8).collect();
        let first = 300_000usize;
        let chunks = [
            chunk(first as u32, first as u32),
            chunk((total - first) as u32, (total - first) as u32),
        ];
        let mut rgb = vec![0u8; total];
        decompress(Codec::Raw, &raw, &chunks, &mut rgb).unwrap();
        assert_eq!(rgb, raw);
    }

    #[test]
    fn expand_writes_only_what_fits() {
        let rgb = [1u8, 2, 3, 4, 5, 6];
        let mut rgba = vec![0u8; 4];
        assert_eq!(expand_rgba(&rgb, &mut rgba), 1);
        assert_eq!(rgba, vec![1, 2, 3, 255]);
        let mut empty: Vec<u8> = Vec::new();
        assert_eq!(expand_rgba(&rgb, &mut empty), 0);
    }

    #[test]
    fn expand_large_inputs_cover_every_pixel() {
        let pixels = 600_000usize;
        let rgb: Vec<u8> = (0..pixels * 3).map(|v| (v % 249) as u8).collect();
        let mut rgba = vec![0u8; pixels * 4];
        assert_eq!(expand_rgba(&rgb, &mut rgba), pixels);
        for index in [0usize, 1, 299_999, 300_001, pixels - 1] {
            assert_eq!(&rgba[index * 4..index * 4 + 4], &[rgb[index * 3], rgb[index * 3 + 1], rgb[index * 3 + 2], 255]);
        }
    }

    #[test]
    fn raw_chunks_must_match_their_compressed_length() {
        // parse_header catches a raw chunk whose compLen differs from rawLen.
        let mut payload = vec![0u8; 12];
        payload[11] = 1; // one rect
        payload.extend_from_slice(&[0, 0, 0, 0, 0, 64, 0, 8]); // 0,0,64,8
        payload.extend_from_slice(&[0, 1]); // one chunk
        payload.extend_from_slice(&[0, 0, 6, 0, 0, 0, 5, 255]); // rawLen 1536, compLen 1535
        payload.extend_from_slice(&[0u8; 1535]);
        assert_eq!(parse_header(&payload, 136, 8, 3264), Err(RegionError::BadChunk(0)));
    }
}
