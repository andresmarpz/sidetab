"""Python mirror of engine/lab_scene.blood: the scripted fake source's true pictures.

The lab decoder checks decoded lossless regions, stills and H.264 frames against the
reference drawn here. Coordinates, font, colours and the 48-cell timestamp bar match the
Blood renderer exactly. All coordinates are RGB; the engine works in BGRA.
"""
import functools
from PIL import Image, ImageChops, ImageDraw

import drag_picture

SCENARIO_NONE = 0
SCENARIO_TYPING = 1
SCENARIO_CARET_SPINNER = 2
SCENARIO_CODE_SCROLL = 3
SCENARIO_PAGE_SCROLL = 4
SCENARIO_WINDOW_DRAG = 5
SCENARIO_VIDEO_WINDOW = 6
SCENARIO_FULLVIDEO = 7
SCENARIO_APP_SWITCH = 8
SCENARIO_LONG_STILL = 9
SCENARIO_MIX = 10
SCENARIO_VIDEO_PAUSE = 12
SCENARIO_REAL_DRAG = 13

DRAG_TARGETS = ((28, 12), (48, -20), (-16, 32), (-36, 8), (-60, -28), (-8, -40),
                (40, 4), (4, 4), (-24, 36), (56, 24), (-48, -12), (12, -32))


def _reflect(value, limit):
    m = value % (2 * limit)
    return 2 * limit - m if m > limit else m


@functools.lru_cache(maxsize=1)
def _drag_picture():
    """(wallpaper, premultiplied window, keep as RGB) of drag_picture.py's file."""
    with open(drag_picture.build(), "rb") as f:
        data = f.read()
    w, h = drag_picture.WIDTH, drag_picture.HEIGHT
    size = (drag_picture.WINDOW_W + 2 * drag_picture.MARGIN, drag_picture.WINDOW_H + 2 * drag_picture.MARGIN)
    wall_end = w * h * 3
    window_end = wall_end + size[0] * size[1] * 3
    keep = Image.frombytes("L", size, data[window_end:])
    return (Image.frombytes("RGB", (w, h), data[:wall_end]),
            Image.frombytes("RGB", size, data[wall_end:window_end]),
            Image.merge("RGB", (keep, keep, keep)))

SCENARIOS = {
    "typing": SCENARIO_TYPING,
    "caret_spinner": SCENARIO_CARET_SPINNER,
    "typing-spinner": SCENARIO_CARET_SPINNER,
    "spinner": SCENARIO_CARET_SPINNER,
    "code_scroll": SCENARIO_CODE_SCROLL,
    "codescroll": SCENARIO_CODE_SCROLL,
    "page_scroll": SCENARIO_PAGE_SCROLL,
    "pagescroll": SCENARIO_PAGE_SCROLL,
    "window_drag": SCENARIO_WINDOW_DRAG,
    "drag": SCENARIO_WINDOW_DRAG,
    "video_window": SCENARIO_VIDEO_WINDOW,
    "video": SCENARIO_VIDEO_WINDOW,
    "fullvideo": SCENARIO_FULLVIDEO,
    "full_video": SCENARIO_FULLVIDEO,
    "app_switch": SCENARIO_APP_SWITCH,
    "appswitch": SCENARIO_APP_SWITCH,
    "long_still": SCENARIO_LONG_STILL,
    "still": SCENARIO_LONG_STILL,
    "mix": SCENARIO_MIX,
    "video_pause": SCENARIO_VIDEO_PAUSE,
    "video-pause": SCENARIO_VIDEO_PAUSE,
    "real_drag": SCENARIO_REAL_DRAG,
}
SCENARIO_NAMES = {
    SCENARIO_TYPING: "typing",
    SCENARIO_CARET_SPINNER: "caret_spinner",
    SCENARIO_CODE_SCROLL: "code_scroll",
    SCENARIO_PAGE_SCROLL: "page_scroll",
    SCENARIO_WINDOW_DRAG: "window_drag",
    SCENARIO_VIDEO_WINDOW: "video_window",
    SCENARIO_FULLVIDEO: "fullvideo",
    SCENARIO_APP_SWITCH: "app_switch",
    SCENARIO_LONG_STILL: "long_still",
    SCENARIO_MIX: "mix",
    SCENARIO_VIDEO_PAUSE: "video_pause",
    SCENARIO_REAL_DRAG: "real_drag",
}

BAR_H = 64
BAR_CELL = 24
BAR_DATA_CELLS = 48
BAR_MARK_CELLS = 29
BAR_CELLS = 77
BAR_WIDTH = 1848

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 +-*/=()[]{}<>:_,.!?"

SCENARIO_STOP_TICK = {
    SCENARIO_APP_SWITCH: 120,
    SCENARIO_LONG_STILL: 0,
}
DEFAULT_STOP_TICK = 144


def scenario_stop_tick(scenario):
    return SCENARIO_STOP_TICK.get(scenario, DEFAULT_STOP_TICK)


# Same 5x7 glyphs as GLYPH_TABLE in lab_scene.blood (ASCII 32..126, rows top to bottom).
_FONT_SRC = {
    ' ': ['.....', '.....', '.....', '.....', '.....', '.....', '.....'],
    '!': ['..#..', '..#..', '..#..', '..#..', '..#..', '.....', '..#..'],
    '(': ['...#.', '..#..', '.#...', '.#...', '.#...', '..#..', '...#.'],
    ')': ['.#...', '..#..', '...#.', '...#.', '...#.', '..#..', '.#...'],
    '+': ['.....', '..#..', '..#..', '#####', '..#..', '..#..', '.....'],
    ',': ['.....', '.....', '.....', '.....', '..#..', '..#..', '.#...'],
    '-': ['.....', '.....', '.....', '#####', '.....', '.....', '.....'],
    '.': ['.....', '.....', '.....', '.....', '.....', '..#..', '..#..'],
    '/': ['....#', '...#.', '...#.', '..#..', '.#...', '.#...', '#....'],
    '0': ['.###.', '#...#', '#..##', '#.#.#', '##..#', '#...#', '.###.'],
    '1': ['..#..', '.##..', '..#..', '..#..', '..#..', '..#..', '.###.'],
    '2': ['.###.', '#...#', '....#', '...#.', '..#..', '.#...', '#####'],
    '3': ['####.', '....#', '....#', '.###.', '....#', '....#', '####.'],
    '4': ['...#.', '..##.', '.#.#.', '#..#.', '#####', '...#.', '...#.'],
    '5': ['#####', '#....', '####.', '....#', '....#', '#...#', '.###.'],
    '6': ['.###.', '#....', '#....', '####.', '#...#', '#...#', '.###.'],
    '7': ['#####', '....#', '...#.', '..#..', '.#...', '.#...', '.#...'],
    '8': ['.###.', '#...#', '#...#', '.###.', '#...#', '#...#', '.###.'],
    '9': ['.###.', '#...#', '#...#', '.####', '....#', '....#', '.###.'],
    ':': ['.....', '..#..', '..#..', '.....', '..#..', '..#..', '.....'],
    '<': ['...#.', '..#..', '.#...', '#....', '.#...', '..#..', '...#.'],
    '=': ['.....', '.....', '#####', '.....', '#####', '.....', '.....'],
    '>': ['.#...', '..#..', '...#.', '....#', '...#.', '..#..', '.#...'],
    '?': ['.###.', '#...#', '....#', '...#.', '..#..', '.....', '..#..'],
    'A': ['.###.', '#...#', '#...#', '#####', '#...#', '#...#', '#...#'],
    'B': ['####.', '#...#', '#...#', '####.', '#...#', '#...#', '####.'],
    'C': ['.###.', '#...#', '#....', '#....', '#....', '#...#', '.###.'],
    'D': ['####.', '#...#', '#...#', '#...#', '#...#', '#...#', '####.'],
    'E': ['#####', '#....', '#....', '####.', '#....', '#....', '#####'],
    'F': ['#####', '#....', '#....', '####.', '#....', '#....', '#....'],
    'G': ['.###.', '#...#', '#....', '#.###', '#...#', '#...#', '.###.'],
    'H': ['#...#', '#...#', '#...#', '#####', '#...#', '#...#', '#...#'],
    'I': ['.###.', '..#..', '..#..', '..#..', '..#..', '..#..', '.###.'],
    'J': ['..###', '...#.', '...#.', '...#.', '...#.', '#..#.', '.##..'],
    'K': ['#...#', '#..#.', '#.#..', '##...', '#.#..', '#..#.', '#...#'],
    'L': ['#....', '#....', '#....', '#....', '#....', '#....', '#####'],
    'M': ['#...#', '##.##', '#.#.#', '#.#.#', '#...#', '#...#', '#...#'],
    'N': ['#...#', '##..#', '#.#.#', '#..##', '#...#', '#...#', '#...#'],
    'O': ['.###.', '#...#', '#...#', '#...#', '#...#', '#...#', '.###.'],
    'P': ['####.', '#...#', '#...#', '####.', '#....', '#....', '#....'],
    'Q': ['.###.', '#...#', '#...#', '#...#', '#.#.#', '#..#.', '.##.#'],
    'R': ['####.', '#...#', '#...#', '####.', '#.#..', '#..#.', '#...#'],
    'S': ['.####', '#....', '#....', '.###.', '....#', '....#', '####.'],
    'T': ['#####', '..#..', '..#..', '..#..', '..#..', '..#..', '..#..'],
    'U': ['#...#', '#...#', '#...#', '#...#', '#...#', '#...#', '.###.'],
    'V': ['#...#', '#...#', '#...#', '#...#', '#...#', '.#.#.', '..#..'],
    'W': ['#...#', '#...#', '#...#', '#.#.#', '#.#.#', '##.##', '#...#'],
    'X': ['#...#', '#...#', '.#.#.', '..#..', '.#.#.', '#...#', '#...#'],
    'Y': ['#...#', '#...#', '.#.#.', '..#..', '..#..', '..#..', '..#..'],
    'Z': ['#####', '....#', '...#.', '..#..', '.#...', '#....', '#####'],
    '[': ['.###.', '.#...', '.#...', '.#...', '.#...', '.#...', '.###.'],
    ']': ['.###.', '...#.', '...#.', '...#.', '...#.', '...#.', '.###.'],
    '_': ['.....', '.....', '.....', '.....', '.....', '.....', '#####'],
    '{': ['..##.', '.#...', '.#...', '#....', '.#...', '.#...', '..##.'],
    '}': ['.##..', '...#.', '...#.', '....#', '...#.', '...#.', '.##..'],
}


@functools.lru_cache(maxsize=None)
def glyph_mask(ch, scale):
    upper = ch.upper() if 'a' <= ch <= 'z' else ch
    rows = _FONT_SRC.get(upper)
    if rows is None:
        return None
    mask = Image.new("L", (5 * scale, 7 * scale), 0)
    px = mask.load()
    for row, line in enumerate(rows):
        for col, cell in enumerate(line):
            if cell != '.':
                for dy in range(scale):
                    for dx in range(scale):
                        px[col * scale + dx, row * scale + dy] = 255
    return mask


def draw_text(img, x, y, scale, text, rgb):
    draw = ImageDraw.Draw(img)
    n = len(text)
    for i, ch in enumerate(text):
        if ch == ' ':
            continue
        mask = glyph_mask(ch, scale)
        if mask is None:
            continue
        img.paste(rgb, (x + i * 6 * scale, y), mask)


def draw_char(img, x, y, scale, ch, rgb):
    if isinstance(ch, int):
        ch = chr(ch)
    if ch == ' ':
        return
    mask = glyph_mask(ch, scale)
    if mask is None:
        return
    img.paste(rgb, (x, y), mask)


def doc_line(line, seed, length):
    alen = len(ALPHABET)
    out = []
    for i in range(length):
        if i % 9 == 8:
            out.append(' ')
            continue
        idx = (line * 131 + i * 17 + seed * 29 + i * i * 3) % alen
        out.append(ALPHABET[idx])
    return ''.join(out)


def typing_char(index, seed):
    alen = len(ALPHABET)
    idx = (index * 37 + seed * 13 + 11) % alen
    return ALPHABET[idx]


MASK64 = (1 << 64) - 1


def noise_color(cx, cy, seed):
    h = (cx * 0x9E3779B97F4A7C15 + cy * 0xC2B2AE3D27D4EB4F
         + seed * 0x165667B19E3779F9 + 0xD1B54A32D192ED03) & MASK64
    h = ((h ^ (h >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
    h = ((h ^ (h >> 27)) * 0x94D049BB133111EB) & MASK64
    h ^= h >> 31
    b = 36 + (h & 0xC0)
    g = 36 + ((h >> 8) & 0xC0)
    r = 36 + ((h >> 16) & 0xC0)
    return (r, g, b)


def fill_rect(img, x, y, w, h, rgb):
    x0 = max(x, 0)
    y0 = max(y, 0)
    x1 = min(x + w, img.width)
    y1 = min(y + h, img.height)
    if x1 <= x0 or y1 <= y0:
        return
    ImageDraw.Draw(img).rectangle([x0, y0, x1 - 1, y1 - 1], fill=rgb)


def copy_rect(dst, dx, dy, src, sx, sy, w, h):
    # Mirrors the clipped copy in lab_scene.blood.
    x0 = max(0, -dx, -sx)
    y0 = max(0, -dy, -sy)
    x1 = min(w, dst.width - dx, src.width - sx)
    y1 = min(h, dst.height - dy, src.height - sy)
    if x1 <= x0 or y1 <= y0:
        return
    crop = src.crop((sx + x0, sy + y0, sx + x1, sy + y1))
    dst.paste(crop, (dx + x0, dy + y0))


def draw_barcode(img, tick, created_us):
    created32 = created_us & 0xffffffff
    draw = ImageDraw.Draw(img)
    for i in range(BAR_DATA_CELLS):
        if i < 16:
            bit = (tick >> i) & 1
        else:
            bit = (created32 >> (i - 16)) & 1
        v = 240 if bit else 20
        x0 = i * BAR_CELL
        draw.rectangle([x0, 0, x0 + BAR_CELL - 1, BAR_H - 1], fill=(v, v, v))
        for stripe in range(8):
            mbit = ((tick & 255) >> stripe) & 1
            mv = 240 if mbit else 20
            draw.rectangle([x0 + stripe * 3, 56, x0 + stripe * 3 + 2, 63], fill=(mv, mv, mv))
    for m in range(BAR_MARK_CELLS):
        x0 = (BAR_DATA_CELLS + m) * BAR_CELL
        for stripe in range(8):
            bit = ((tick & 255) >> stripe) & 1
            v = 240 if bit else 20
            draw.rectangle([x0 + stripe * 3, 0, x0 + stripe * 3 + 2, BAR_H - 1],
                           fill=(v, v, v))


def read_barcode(img, scale_x, scale_y=1.0):
    """Reads the 48 bits from a full-canvas or scaled decoder picture."""
    tick = 0
    created = 0
    px = img.load()
    for i in range(BAR_DATA_CELLS):
        # Sample the middle of the cell (in image coordinates).
        cx = int((i * BAR_CELL + BAR_CELL / 2) * scale_x)
        cy = int((BAR_H / 2) * scale_y)
        cx = max(0, min(img.width - 1, cx))
        cy = max(0, min(img.height - 1, cy))
        r, g, b = px[cx, cy][:3]
        bit = 1 if (r + g + b) > 3 * 128 else 0
        if i < 16:
            tick |= bit << i
        else:
            created |= bit << (i - 16)
    return tick, created


@functools.lru_cache(maxsize=16)
def _make_base_cached(width, height):
    img = Image.new("RGB", (width, height), (26, 22, 20))
    draw = ImageDraw.Draw(img)
    h = height
    y = 64
    while y < h - 72 and y < h:
        t = y - 64
        denom = h - 136 if h > 200 else 1
        b = 26 + (t * 18) // denom
        g = 30 + (t * 22) // denom
        r = 38 + (t * 26) // denom
        draw.line((0, y, width - 1, y), fill=(r, g, b))
        y += 1
    draw.rectangle([0, h - 72, width - 1, h - 1], fill=(24, 18, 16))
    draw.rectangle([0, 0, width - 1, 63], fill=(20, 18, 18))
    draw_text(img, BAR_WIDTH + 40, 20, 2, "SIDETAB LATENCY LAB", (150, 140, 130))
    return img


def make_base(width, height):
    return _make_base_cached(width, height).copy()


def draw_window_frame(img, x, y, w, h, title, title_rgb, body_rgb):
    fill_rect(img, x, y, w, h, body_rgb)
    fill_rect(img, x, y, w, 40, title_rgb)
    fill_rect(img, x, y + 40, 2, h - 40, (28, 22, 20))
    fill_rect(img, x + w - 2, y + 40, 2, h - 40, (28, 22, 20))
    draw_text(img, x + 16, y + 13, 2, title, (238, 232, 228))


def draw_lines(img, x, y, scale, line_h, first, count, length, seed, color_mode):
    for i in range(count):
        line = doc_line(first + i, seed, length)
        if color_mode == 0:
            rgb = (228, 222, 218)
        elif color_mode == 1:
            rgb = (120, 180, 240) if (first + i) % 7 == 0 else (222, 214, 210)
        else:
            rgb = (56, 46, 40)
        draw_text(img, x, y + i * line_h, scale, line, rgb)


@functools.lru_cache(maxsize=16)
def _make_page_cached(width, height, seed, light, lines, line_len):
    img = Image.new("RGB", (width, height))
    if light:
        fill_rect(img, 0, 0, width, height, (232, 236, 236))
        for i in range(lines):
            line = doc_line(i, seed, line_len)
            rgb = (150, 58, 54) if i % 11 == 0 else (34, 38, 46)
            draw_text(img, 160, 24 + i * 20, 2, line, rgb)
    else:
        fill_rect(img, 0, 0, width, height, (40, 32, 30))
        for i in range(lines):
            line = doc_line(i, seed, line_len)
            rgb = (240, 180, 120) if i % 7 == 0 else (222, 214, 210)
            draw_text(img, 14, 8 + i * 20, 2, line, rgb)
    return img


def make_page(width, height, seed, light, lines, line_len):
    return _make_page_cached(width, height, seed, light, lines, line_len)


@functools.lru_cache(maxsize=16)
def _make_noise_cached(width, height, cell, seed):
    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img)
    cw = (width + cell - 1) // cell
    ch = (height + cell - 1) // cell
    for cy in range(ch):
        for cx in range(cw):
            color = noise_color(cx, cy, seed)
            x = cx * cell
            y = cy * cell
            draw.rectangle([x, y, x + cell - 1, y + cell - 1], fill=color)
    return img


def make_noise_tile(width, height, cell, seed):
    return _make_noise_cached(width, height, cell, seed)


SPIN_DX = [0, 14, 20, 14, 0, -14, -20, -14]
SPIN_DY = [-20, -14, 0, 14, 20, 14, 0, -14]


def typing_pos(index):
    col = index % 78
    row = index // 78
    return 280 + col * 18, 270 + row * 30


def _draw_caret(img, x, y, on):
    fill_rect(img, x, y, 3, 21, (90, 160, 255) if on else (40, 32, 30))


def _draw_editor_base(img, title):
    draw_window_frame(img, 240, 180, 1500, 720, title, (78, 60, 56), (40, 32, 30))
    draw_text(img, 280, 228, 2, "TEXT INPUT", (148, 132, 120))


def _make_drag_window(width, height, seed):
    img = Image.new("RGB", (width, height), (44, 35, 32))
    fill_rect(img, 0, 0, width, 40, (78, 62, 58))
    draw_text(img, 16, 13, 2, "DRAG WINDOW", (238, 232, 228))
    fill_rect(img, 24, 64, 120, 56, (210, 130, 60))
    fill_rect(img, 160, 64, 120, 56, (110, 170, 80))
    fill_rect(img, 296, 64, 120, 56, (70, 120, 190))
    draw_lines(img, 24, 150, 2, 24, 0, 14, 68, seed, 0)
    return img


class Scene:
    """One scripted scene state, advanced tick by tick like LabScene."""

    def __init__(self, width, height, scenario, seed):
        self.width = width
        self.height = height
        self.scenario = scenario
        self.seed = seed
        self.tick = 0
        self.base = make_base(width, height)
        self.img = self.base.copy()
        self.page = None
        self.tile = None
        self.win = None
        self.sx = 420
        self.sy = 380
        self.vx = 7
        self.vy = 3
        self.caret_on = True

    def _copy(self, dx, dy, src, sx, sy, w, h):
        copy_rect(self.img, dx, dy, src, sx, sy, w, h)

    def _draw_spinner(self, tick):
        bx, by = 1620, 260
        fill_rect(self.img, bx, by, 64, 64, (40, 32, 30))
        cx, cy = bx + 32, by + 32
        for j in range(8):
            phase = (j + tick) % 8
            v = 50 + phase * 24
            rgb = (240, 150 + phase * 12, v)
            fill_rect(self.img, cx + SPIN_DX[j] - 6, cy + SPIN_DY[j] - 6, 12, 12, rgb)

    def _copy_video_content(self, tick):
        sx = (tick * 2) % 300
        sy = (tick * 3) % 200
        copy_rect(self.img, 920, 190, self.tile, sx, sy, 1120, 700)

    def _copy_mix_video(self, tick):
        sx = (tick * 2) % 300
        sy = (tick * 3) % 200
        copy_rect(self.img, 1120, 190, self.tile, sx, sy, 1120, 700)

    def _draw_layout_a(self):
        w, h = self.width, self.height
        fill_rect(self.img, 0, 64, w, h - 64, (54, 38, 30))
        fill_rect(self.img, 0, 64, 420, h - 64, (36, 26, 20))
        draw_lines(self.img, 24, 100, 2, 28, 0, 10, 28, self.seed, 0)
        fill_rect(self.img, 460, 120, 1740, 1300, (56, 42, 38))
        draw_text(self.img, 500, 150, 3, "INBOX", (242, 238, 236))
        draw_lines(self.img, 500, 224, 2, 24, 0, 18, 120, self.seed, 0)

    def _draw_layout_b(self):
        w, h = self.width, self.height
        fill_rect(self.img, 0, 64, w, h - 64, (232, 230, 226))
        fill_rect(self.img, 0, 64, w, 76, (50, 100, 180))
        draw_text(self.img, 120, 78, 3, "SHEET", (250, 250, 250))
        fill_rect(self.img, 280, 180, 1840, 1240, (248, 250, 250))
        for row in range(8):
            for col in range(6):
                v = 120 + (row * 3 + col * 5) % 110
                rgb = (v // 2 + 60, v, 255 - v)
                fill_rect(self.img, 330 + col * 290, 260 + row * 110, 250, 70, rgb)
        draw_lines(self.img, 330, 1160, 2, 24, 0, 6, 120, self.seed, 2)

    def _draw_layout_c(self):
        w, h = self.width, self.height
        fill_rect(self.img, 0, 64, w, h - 64, (24, 18, 14))
        fill_rect(self.img, 100, 110, 2200, 1400, (99, 99, 99))
        fill_rect(self.img, 104, 114, 2192, 1392, (16, 12, 10))
        draw_text(self.img, 130, 128, 2, "TERMINAL", (130, 220, 150))
        draw_lines(self.img, 130, 176, 2, 24, 0, 30, 170, self.seed, 1)

    def _init_mix(self):
        w, h = self.width, self.height
        draw_window_frame(self.img, 80, 150, 980, 820, "EDITOR", (78, 60, 56), (40, 32, 30))
        fill_rect(self.img, 82, 192, 976, 776, (40, 32, 30))
        _draw_caret(self.img, 110, 230, True)
        draw_window_frame(self.img, 1120, 150, 1120, 740, "VIDEO", (78, 62, 58), (44, 35, 32))
        self.tile = make_noise_tile(1420, 900, 2, self.seed)
        self._copy_mix_video(0)
        self.win = _make_drag_window(700, 450, self.seed)
        self.sx, self.sy, self.vx, self.vy = 150, 980, 9, 3
        self._copy(150, 980, self.win, 0, 0, 700, 450)

    def step(self, tick):
        self.tick = tick
        s = self.scenario
        if s == SCENARIO_TYPING:
            return self._step_typing(tick)
        if s == SCENARIO_CARET_SPINNER:
            return self._step_caret_spinner(tick)
        if s == SCENARIO_CODE_SCROLL:
            return self._step_code_scroll(tick)
        if s == SCENARIO_PAGE_SCROLL:
            return self._step_page_scroll(tick)
        if s == SCENARIO_WINDOW_DRAG:
            return self._step_window_drag(tick)
        if s == SCENARIO_VIDEO_WINDOW:
            return self._step_video_window(tick)
        if s == SCENARIO_FULLVIDEO:
            return self._step_fullvideo(tick)
        if s == SCENARIO_APP_SWITCH:
            return self._step_app_switch(tick)
        if s == SCENARIO_LONG_STILL:
            return self._step_long_still(tick)
        if s == SCENARIO_MIX:
            return self._step_mix(tick)
        if s == SCENARIO_VIDEO_PAUSE:
            return self._step_video_pause(tick)
        if s == SCENARIO_REAL_DRAG:
            return self._step_real_drag(tick)
        return False

    def _step_typing(self, tick):
        if tick == 0:
            _draw_editor_base(self.img, "EDITOR")
            _draw_caret(self.img, 280, 270, True)
            return True
        if tick % 8 == 0 and tick <= 144:
            index = tick // 8 - 1
            x, y = typing_pos(index)
            fill_rect(self.img, x, y, 3, 21, (40, 32, 30))
            if index > 0:
                px, py = typing_pos(index - 1)
                fill_rect(self.img, px, py, 3, 21, (40, 32, 30))
            draw_char(self.img, x, y, 3, typing_char(index, self.seed), (232, 232, 232))
            nx, ny = typing_pos(index + 1)
            _draw_caret(self.img, nx, ny, True)
            return True
        return False

    def _step_caret_spinner(self, tick):
        if tick == 0:
            _draw_editor_base(self.img, "EDITOR")
            self._draw_spinner(0)
            _draw_caret(self.img, 280, 270, True)
            return True
        if tick > 144:
            return False
        self._draw_spinner(tick)
        if tick % 8 == 0:
            index = tick // 8 - 1
            x, y = typing_pos(index)
            fill_rect(self.img, x, y, 3, 21, (40, 32, 30))
            if index > 0:
                px, py = typing_pos(index - 1)
                fill_rect(self.img, px, py, 3, 21, (40, 32, 30))
            draw_char(self.img, x, y, 3, typing_char(index, self.seed), (232, 232, 232))
        if tick % 30 == 0:
            self.caret_on = not self.caret_on
            x, y = typing_pos(tick // 8)
            _draw_caret(self.img, x, y, self.caret_on)
        return True

    def _step_code_scroll(self, tick):
        if tick == 0:
            draw_window_frame(self.img, 200, 160, 1400, 1000, "CODE", (78, 60, 56), (40, 32, 30))
            self.page = make_page(1400, 2400, self.seed, False, 118, 110)
            self._copy(200, 200, self.page, 0, 0, 1400, 960)
            return True
        if 6 <= tick <= 144:
            off = (tick - 6) * 4
            self._copy(200, 200, self.page, 0, off, 1400, 960)
            return True
        return False

    def _step_page_scroll(self, tick):
        if tick == 0:
            self.page = make_page(self.width, 2800, self.seed, True, 136, 130)
            self._copy(0, 64, self.page, 0, 0, self.width, self.height - 64)
            return True
        if 6 <= tick <= 144:
            off = (tick - 6) * 8
            self._copy(0, 64, self.page, 0, off, self.width, self.height - 64)
            return True
        return False

    def _step_window_drag(self, tick):
        if tick == 0:
            self.win = _make_drag_window(900, 600, self.seed)
            self.sx, self.sy, self.vx, self.vy = 420, 380, 7, 3
            self._copy(420, 380, self.win, 0, 0, 900, 600)
            return True
        if tick < 6 or tick > 144:
            return False
        old_x, old_y = self.sx, self.sy
        self.sx += self.vx
        self.sy += self.vy
        max_x = self.width - 80 - 900
        max_y = self.height - 120 - 600
        if self.sx < 80:
            self.sx = 80
            self.vx = -self.vx
        if self.sx > max_x:
            self.sx = max_x
            self.vx = -self.vx
        if self.sy < 140:
            self.sy = 140
            self.vy = -self.vy
        if self.sy > max_y:
            self.sy = max_y
            self.vy = -self.vy
        self._copy(old_x, old_y, self.base, old_x, old_y, 900, 600)
        new_x, new_y = self.sx, self.sy
        self._copy(new_x, new_y, self.win, 0, 0, 900, 600)
        return True

    def _draw_drag_window(self):
        _, window, keep = _drag_picture()
        max_x = self.width - window.width
        max_y = self.height - window.height - BAR_H
        at = (_reflect(self.sx, max_x), _reflect(self.sy, max_y) + BAR_H)
        below = self.base.crop((at[0], at[1], at[0] + window.width, at[1] + window.height))
        self.img.paste(ImageChops.add(window, ImageChops.multiply(below, keep)), at)
        return at

    def _step_real_drag(self, tick):
        if tick == 0:
            self.base = _drag_picture()[0]
            self.img.paste(self.base, (0, 0))
            self.sx, self.sy = 420, 380
            self.drag_at = self._draw_drag_window()
            return True
        if tick < 6 or tick > 144:
            return False
        if tick == 6:
            self.vx = self.vy = 0
        target = DRAG_TARGETS[(tick - 6) // 12 % len(DRAG_TARGETS)]
        self.vx += max(-6, min(6, target[0] - self.vx))
        self.vy += max(-6, min(6, target[1] - self.vy))
        self.sx += self.vx
        self.sy += self.vy
        window = _drag_picture()[1]
        x, y = self.drag_at
        self.img.paste(self.base.crop((x, y, x + window.width, y + window.height)), (x, y))
        self.drag_at = self._draw_drag_window()
        return True

    def _step_video_window(self, tick):
        if tick == 0:
            draw_window_frame(self.img, 100, 150, 720, 1000, "CHAT", (78, 60, 56), (44, 35, 32))
            draw_lines(self.img, 128, 210, 2, 24, 0, 22, 54, self.seed, 0)
            draw_window_frame(self.img, 920, 150, 1120, 740, "VIDEO", (78, 62, 58), (44, 35, 32))
            self.tile = make_noise_tile(1420, 900, 2, self.seed)
            self._copy_video_content(0)
            return True
        if tick > 144:
            return False
        self._copy_video_content(tick)
        return True

    def _step_fullvideo(self, tick):
        if tick == 0:
            body_h = self.height - 64
            self.tile = make_noise_tile(self.width + 256, body_h + 128, 8, self.seed)
        elif tick > 144:
            return False
        body_h = self.height - 64
        sx = (tick * 8) % 256
        sy = (tick * 4) % 128
        self._copy(0, 64, self.tile, sx, sy, self.width, body_h)
        return True

    def _step_app_switch(self, tick):
        if tick == 0:
            self._draw_layout_a()
            return True
        if tick == 60:
            self._draw_layout_b()
            return True
        if tick == 120:
            self._draw_layout_c()
            return True
        return False

    def _step_long_still(self, tick):
        if tick != 0:
            return False
        draw_window_frame(self.img, 500, 300, 1400, 900, "REPORT", (78, 62, 58), (52, 40, 36))
        draw_text(self.img, 540, 360, 3, "LONG STILL", (242, 238, 236))
        draw_lines(self.img, 540, 430, 2, 26, 0, 16, 100, self.seed, 0)
        return True

    def _step_video_pause(self, tick):
        if tick > 144:
            return False
        if tick == 0:
            self.tile = make_noise_tile(self.width + 256, self.height - 64 + 128, 8, self.seed)
        video = tick <= 23 or (60 <= tick <= 83) or (120 <= tick <= 143)
        if video:
            body_h = self.height - 64
            sx = (tick * 8) % 256
            sy = (tick * 4) % 128
            self._copy(0, 64, self.tile, sx, sy, self.width, body_h)
            return True
        if tick == 36:
            fill_rect(self.img, 200, 300, 120, 80, (240, 240, 240))
            return True
        if tick == 96:
            fill_rect(self.img, 420, 300, 120, 80, (200, 200, 200))
            return True
        if tick == 144:
            fill_rect(self.img, 640, 300, 120, 80, (160, 160, 160))
            return True
        return False

    def _step_mix(self, tick):
        if tick == 0:
            self._init_mix()
            return True
        if tick > 144:
            return False
        self._copy_mix_video(tick)
        if tick % 8 == 0 and tick <= 40:
            index = tick // 8 - 1
            x = 110 + index * 18
            y = 230
            fill_rect(self.img, x, y, 3, 21, (40, 32, 30))
            if index > 0:
                px = 110 + (index - 1) * 18
                fill_rect(self.img, px, y, 3, 21, (40, 32, 30))
            draw_char(self.img, x, y, 3, typing_char(index, self.seed), (232, 232, 232))
            _draw_caret(self.img, x + 18, y, True)
        if tick == 48:
            self.page = make_page(980, 1600, self.seed, False, 76, 78)
        if 48 <= tick <= 96:
            off = (tick - 48) * 4
            self._copy(82, 192, self.page, 0, off, 976, 776)
        if tick >= 96:
            old_x, old_y = self.sx, self.sy
            self.sx += self.vx
            self.sy += self.vy
            max_x = self.width - 100 - 700
            if self.sx < 100:
                self.sx = 100
                self.vx = -self.vx
            if self.sx > max_x:
                self.sx = max_x
                self.vx = -self.vx
            if self.sy < 980:
                self.sy = 980
                self.vy = -self.vy
            if self.sy > 1050:
                self.sy = 1050
                self.vy = -self.vy
            self._copy(old_x, old_y, self.base, old_x, old_y, 700, 450)
            new_x, new_y = self.sx, self.sy
            self._copy(new_x, new_y, self.win, 0, 0, 700, 450)
        return True


def render_frame(width, height, scenario, seed, tick, created_us):
    scene = Scene(width, height, scenario, seed)
    for t in range(tick + 1):
        scene.step(t)
    draw_barcode(scene.img, tick, created_us)
    return scene.img


def with_barcode(img, tick, created_us):
    out = img.copy()
    draw_barcode(out, tick, created_us)
    return out
