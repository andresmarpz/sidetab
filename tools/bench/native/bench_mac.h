#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// Thin macOS bindings for tools/bench. No workload knowledge lives here: Blood decides what
// to draw, where panels move, and when events are posted.

typedef struct BenchDisplay {
    uint32_t display_id;
    uint32_t capture_index;
    double x, y, width, height;
    double cg_x, cg_y, cg_width, cg_height;
    double primary_height;
} BenchDisplay;

typedef struct BenchRect {
    double x, y, width, height;
} BenchRect;

// space: 0 calibratedRGB (r,g,b,a), 1 calibratedWhite (r=white,a), 2 system color (sys),
// 3 calibratedHSB (r=hue,g=saturation,b=brightness,a).
typedef struct BenchColor {
    int32_t space;
    int32_t system_code;
    double r, g, b, a;
} BenchColor;

enum {
    BENCH_COLOR_RGB = 0,
    BENCH_COLOR_WHITE = 1,
    BENCH_COLOR_SYSTEM = 2,
    BENCH_COLOR_HSB = 3,
};

enum {
    BENCH_SYS_WHITE = 0,
    BENCH_SYS_BLACK = 1,
    BENCH_SYS_GRAY = 2,
    BENCH_SYS_RED = 3,
    BENCH_SYS_ORANGE = 4,
    BENCH_SYS_GREEN = 5,
    BENCH_SYS_BLUE = 6,
    BENCH_SYS_PURPLE = 7,
    BENCH_SYS_PINK = 8,
    BENCH_SYS_YELLOW = 9,
    BENCH_SYS_CYAN = 10,
};

enum {
    BENCH_PRIM_FILL_RECT = 0,
    BENCH_PRIM_GRADIENT_RECT = 1,
    BENCH_PRIM_ROUNDED_RECT = 2,
    BENCH_PRIM_STROKE_RECT = 3,
    BENCH_PRIM_LINE = 4,
    BENCH_PRIM_TEXT = 5,
    BENCH_PRIM_IMAGE = 6,
    BENCH_PRIM_OVAL_FILL = 7,
    BENCH_PRIM_ARC_STROKE = 8,
};

enum {
    BENCH_FONT_SYSTEM = 0,
    BENCH_FONT_MONO = 1,
    BENCH_FONT_MENLO_BOLD = 2,
    BENCH_FONT_SYSTEM_BOLD = 3,
};

enum {
    BENCH_WEIGHT_REGULAR = 0,
    BENCH_WEIGHT_SEMIBOLD = 1,
    BENCH_WEIGHT_BOLD = 2,
};

typedef struct BenchPrim {
    uint32_t kind;
    uint32_t flags;
    BenchRect rect;
    BenchColor colors[4];
    double radius;
    double line_width;
    double p0;
    double p1;
    uint32_t text_offset;
    uint32_t text_len;
    uint32_t font_kind;
    uint32_t font_weight;
    double font_size;
    uint64_t image_handle;
} BenchPrim;

int32_t bench_init(void);
int32_t bench_find_sidetab_display(BenchDisplay *out);
int32_t bench_now_us(uint64_t *out);

uint64_t bench_panel_create(double x, double y, double width, double height, uint32_t style,
                            uint32_t level, uint32_t has_shadow);
void bench_panel_show(uint64_t panel);
void bench_panel_set_origin(uint64_t panel, double x, double y);
int32_t bench_panel_frame(uint64_t panel, BenchRect *out);
void bench_panel_set_title(uint64_t panel, const uint8_t *title, size_t title_len);
int32_t bench_panel_set_html(uint64_t panel, const uint8_t *html, size_t html_len, const uint8_t *base_url, size_t base_url_len);
double bench_panel_eval_number(uint64_t panel, const uint8_t *script, size_t script_len);
void bench_panel_draw(uint64_t panel, const BenchPrim *prims, size_t prim_count,
                      const uint8_t *text, size_t text_len);
void bench_panel_close(uint64_t panel);
void bench_cleanup(void);

int32_t bench_timer_start(uint32_t display_id);
void bench_timer_stop(void);
int32_t bench_wait_tick(void);
void bench_wait_ms(uint32_t millis);

void bench_mouse_snapshot(void);
void bench_drag_begin(double x, double y);
void bench_drag_move(double x, double y);
void bench_mouse_move(double x, double y);
void bench_mouse_release(double x, double y);
void bench_mouse_cleanup(void);

uint64_t bench_image_open(const uint8_t *path, size_t path_len);
uint32_t bench_image_width(uint64_t image);
uint32_t bench_image_height(uint64_t image);
int32_t bench_image_copy_pixels(uint64_t image, uint8_t *out, size_t cap);
void bench_image_close(uint64_t image);

int32_t bench_capture_display_png(uint32_t display_index, const uint8_t *path, size_t path_len);
double bench_measure_text(const uint8_t *text, size_t text_len, uint32_t font_kind, uint32_t font_weight, double font_size);
int32_t bench_render_png(uint32_t width_pt, uint32_t height_pt, double scale,
                         const BenchPrim *prims, size_t prim_count, const uint8_t *text,
                         size_t text_len, const uint8_t *path, size_t path_len);

#ifdef __cplusplus
}
#endif
