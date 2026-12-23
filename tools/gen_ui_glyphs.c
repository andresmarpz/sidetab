#import <Foundation/Foundation.h>
#import <CoreText/CoreText.h>
#import <CoreGraphics/CoreGraphics.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdint.h>

#define MAX_ENTRIES 40000
typedef struct {
    uint64_t key;
    uint32_t off;
    uint16_t w, h;
    int16_t bx, by;
} OutEntry;
static OutEntry entries[MAX_ENTRIES];
static int nentries = 0;
static uint8_t *tile_pixels = NULL;
static size_t tile_bytes = 0, tile_cap = 0;

static CTFontRef make_font(const char *path, double pt, int tnum) {
    CFURLRef url = CFURLCreateFromFileSystemRepresentation(NULL, (const UInt8 *)path, (CFIndex)strlen(path), false);
    if (!url) return NULL;
    CFArrayRef arr = CTFontManagerCreateFontDescriptorsFromURL(url);
    CFRelease(url);
    if (!arr || CFArrayGetCount(arr) == 0) { if (arr) CFRelease(arr); return NULL; }
    CTFontDescriptorRef desc = (CTFontDescriptorRef)CFArrayGetValueAtIndex(arr, 0);
    CTFontRef base = CTFontCreateWithFontDescriptor(desc, (CGFloat)pt, NULL);
    CFRelease(arr);
    if (!base) return NULL;
    if (tnum) {
        int val = 1;
        CFNumberRef num = CFNumberCreate(NULL, kCFNumberIntType, &val);
        CFStringRef tag = CFStringCreateWithBytes(NULL, (const UInt8 *)"tnum", 4, kCFStringEncodingASCII, false);
        const void *fkeys[2] = { kCTFontOpenTypeFeatureTag, kCTFontOpenTypeFeatureValue };
        const void *fvals[2] = { tag, num };
        CFDictionaryRef entry = (tag && num) ? CFDictionaryCreate(NULL, fkeys, fvals, 2, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks) : NULL;
        CFArrayRef farr = entry ? CFArrayCreate(NULL, (const void **)&entry, 1, &kCFTypeArrayCallBacks) : NULL;
        const void *akeys[1] = { kCTFontFeatureSettingsAttribute };
        const void *avals[1] = { farr };
        CFDictionaryRef attrs = farr ? CFDictionaryCreate(NULL, akeys, avals, 1, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks) : NULL;
        CTFontDescriptorRef fd = attrs ? CTFontDescriptorCreateWithAttributes(attrs) : NULL;
        CTFontRef f2 = fd ? CTFontCreateCopyWithAttributes(base, (CGFloat)pt, NULL, fd) : NULL;
        if (f2) { CFRelease(base); base = f2; }
        if (fd) CFRelease(fd); if (attrs) CFRelease(attrs); if (farr) CFRelease(farr); if (entry) CFRelease(entry);
        if (num) CFRelease(num); if (tag) CFRelease(tag);
    }
    return base;
}

typedef struct { uint32_t cp; } CharItem;
static CharItem chars[256];
static int nchars = 0;

static int add_char_glyph(CTFontRef font, uint32_t cp, CGGlyph *out_g) {
    UniChar u16[2]; CFIndex un = 1;
    if (cp <= 0xFFFF) u16[0] = (UniChar)cp;
    else { uint32_t v = cp - 0x10000; u16[0] = (UniChar)(0xD800 + (v >> 10)); u16[1] = (UniChar)(0xDC00 + (v & 0x3FF)); un = 2; }
    CFStringRef s = CFStringCreateWithCharacters(NULL, u16, un);
    if (!s) return 0;
    const void *keys[1] = { kCTFontAttributeName };
    const void *vals[1] = { font };
    CFDictionaryRef attrs = CFDictionaryCreate(NULL, keys, vals, 1, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFAttributedStringRef astr = attrs ? CFAttributedStringCreate(NULL, s, attrs) : NULL;
    CTLineRef line = astr ? CTLineCreateWithAttributedString(astr) : NULL;
    int ok = 0;
    if (line) {
        CFArrayRef runs = CTLineGetGlyphRuns(line);
        if (runs && CFArrayGetCount(runs) == 1) {
            CTRunRef run = (CTRunRef)CFArrayGetValueAtIndex(runs, 0);
            if (CTRunGetGlyphCount(run) == 1) {
                CGGlyph g = 0;
                CTRunGetGlyphs(run, CFRangeMake(0, 1), &g);
                if (g) { *out_g = g; ok = 1; }
            }
        }
        CFRelease(line);
    }
    if (astr) CFRelease(astr);
    if (attrs) CFRelease(attrs);
    CFRelease(s);
    return ok;
}

static int has_key(uint64_t key) {
    for (int i = 0; i < nentries; i++) if (entries[i].key == key) return 1;
    return 0;
}

static int generate_one(CTFontRef font, uint8_t face, uint16_t size_milli, uint32_t cp, CGGlyph glyph, uint8_t subbin) {
    uint64_t key = ((uint64_t)face << 34) | ((uint64_t)size_milli << 18) | ((uint64_t)glyph << 2) | (uint64_t)(subbin & 3u);
    if (has_key(key)) return 1;
    float sc = 2.0f;
    float sub_off = (float)(subbin & 3u) * 0.25f;
    CGRect bb = CTFontGetBoundingRectsForGlyphs(font, kCTFontOrientationHorizontal, &glyph, NULL, 1);
    if (!isfinite(bb.origin.x) || !isfinite(bb.origin.y) || !isfinite(bb.size.width) || !isfinite(bb.size.height) ||
        fabs(bb.origin.x * sc) > INT16_MAX || fabs(bb.origin.y * sc) > INT16_MAX ||
        bb.size.width * sc > 2045 || bb.size.height * sc > 2045) return 1;
    int px0 = (int)floorf((float)bb.origin.x * sc + sub_off) - 1;
    int py0 = (int)floorf((float)bb.origin.y * sc) - 1;
    int px1 = (int)ceilf((float)(bb.origin.x + bb.size.width) * sc + sub_off) + 1;
    int py1 = (int)ceilf((float)(bb.origin.y + bb.size.height) * sc) + 1;
    if (px0 < INT16_MIN || px0 > INT16_MAX || py1 < -INT16_MAX || py1 > INT16_MAX) return 1;
    int gw = px1 - px0, gh = py1 - py0;
    if (gw <= 0 || gh <= 0 || bb.size.width <= 0.0 || bb.size.height <= 0.0 || gw > 2048 || gh > 2048) return 1;
    if (gw > 124 || gh > 124) return 1;
    uint8_t *scratch = (uint8_t *)calloc((size_t)gw * (size_t)gh, 1);
    if (!scratch) return 0;
    CGColorSpaceRef cs = CGColorSpaceCreateDeviceGray();
    CGContextRef ctx = cs ? CGBitmapContextCreate(scratch, (size_t)gw, (size_t)gh, 8, (size_t)gw, cs, (CGBitmapInfo)kCGImageAlphaNone) : NULL;
    if (cs) CGColorSpaceRelease(cs);
    if (!ctx) { free(scratch); return 0; }
    CGContextSetAllowsAntialiasing(ctx, true);
    CGContextSetShouldAntialias(ctx, true);
    CGContextSetAllowsFontSmoothing(ctx, false);
    CGContextSetShouldSubpixelPositionFonts(ctx, true);
    CGContextSetAllowsFontSubpixelPositioning(ctx, true);
    CGContextSetGrayFillColor(ctx, 1.0, 1.0);
    CGContextScaleCTM(ctx, sc, sc);
    CGPoint pos = CGPointMake((-(double)px0 + (double)sub_off) / sc, (-(double)py0) / sc);
    CTFontDrawGlyphs(font, &glyph, &pos, 1, ctx);
    CGContextRelease(ctx);
    size_t stride = (size_t)gw;
    int trim_t = 0, trim_b = gh, trim_l = 0, trim_r = gw;
    while (trim_t < trim_b) {
        const uint8_t *row = scratch + (size_t)trim_t * stride;
        bool nz = false;
        for (int x = 0; x < gw; x++) if (row[x] != 0u) { nz = true; break; }
        if (nz) break;
        trim_t++;
    }
    if (trim_t == trim_b) { free(scratch); return 1; }
    while (trim_b > trim_t) {
        const uint8_t *row = scratch + (size_t)(trim_b - 1) * stride;
        bool nz = false;
        for (int x = 0; x < gw; x++) if (row[x] != 0u) { nz = true; break; }
        if (nz) break;
        trim_b--;
    }
    while (trim_l < trim_r) {
        bool nz = false;
        for (int y = trim_t; y < trim_b; y++) if (scratch[(size_t)y * stride + (size_t)trim_l] != 0u) { nz = true; break; }
        if (nz) break;
        trim_l++;
    }
    while (trim_r > trim_l) {
        bool nz = false;
        for (int y = trim_t; y < trim_b; y++) if (scratch[(size_t)y * stride + (size_t)(trim_r - 1)] != 0u) { nz = true; break; }
        if (nz) break;
        trim_r--;
    }
    int tw = trim_r - trim_l, th = trim_b - trim_t;
    if (nentries >= MAX_ENTRIES) { free(scratch); return 0; }
    OutEntry *e = &entries[nentries];
    e->key = key;
    e->w = (uint16_t)tw; e->h = (uint16_t)th;
    e->bx = (int16_t)(px0 + trim_l);
    e->by = (int16_t)(-(py1 - trim_t));
    nentries++;
    size_t bytes = (size_t)tw * (size_t)th;
    if (tile_bytes + bytes > tile_cap) {
        size_t ncap = tile_cap ? tile_cap * 2 : (1u << 20);
        while (ncap < tile_bytes + bytes) ncap *= 2;
        uint8_t *grown = (uint8_t *)realloc(tile_pixels, ncap);
        if (!grown) { free(scratch); return 0; }
        tile_pixels = grown; tile_cap = ncap;
    }
    e->off = (uint32_t)tile_bytes;
    uint8_t *dst = tile_pixels + tile_bytes;
    for (int y = 0; y < th; y++)
        memcpy(dst + (size_t)y * tw, scratch + (size_t)(trim_t + y) * stride + trim_l, (size_t)tw);
    tile_bytes += bytes;
    free(scratch);
    (void)cp;
    return 1;
}

static int cmp_entry(const void *a, const void *b) {
    const OutEntry *ea = (const OutEntry *)a, *eb = (const OutEntry *)b;
    if (ea->key < eb->key) return -1;
    if (ea->key > eb->key) return 1;
    return 0;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc < 2) { fprintf(stderr, "usage: %s out.inc\n", argv[0]); return 2; }
        const char *outpath = argv[1];
        for (int c = 32; c <= 126; c++) chars[nchars++].cp = (uint32_t)c;
        const uint32_t extra[] = { 0x00B0, 0x00B7, 0x00D7, 0x2014, 0x2026, 0x2192 };
        for (size_t i = 0; i < sizeof(extra)/sizeof(extra[0]); i++) chars[nchars++].cp = extra[i];
        struct { const char *file; uint8_t face; int tnum; int sizes[8]; int nsizes; } faces[] = {
            { "app/fonts/Inter-Regular.ttf", 16, 0, { 11, 12, 13, 14 }, 4 },
            { "app/fonts/Inter-Medium.ttf", 17, 0, { 11, 12, 13, 14, 15, 16, 22, 24 }, 8 },
            { "app/fonts/Inter-Medium.ttf", 19, 1, { 14 }, 1 },
            { "app/fonts/Inter-SemiBold.ttf", 20, 1, { 30 }, 1 },
            { "app/fonts/Inter-Regular.ttf", 21, 1, { 12 }, 1 },
        };
        for (size_t fi = 0; fi < sizeof(faces)/sizeof(faces[0]); fi++) {
            for (int si = 0; si < faces[fi].nsizes; si++) {
                int sz = faces[fi].sizes[si];
                CTFontRef font = make_font(faces[fi].file, (double)sz, faces[fi].tnum);
                if (!font) { fprintf(stderr, "missing font %s\n", faces[fi].file); return 3; }
                uint16_t sm = (uint16_t)(sz * 16);
                for (int ci = 0; ci < nchars; ci++) {
                    CGGlyph g = 0;
                    if (!add_char_glyph(font, chars[ci].cp, &g)) continue;
                    for (int sub = 0; sub < 4; sub++) generate_one(font, faces[fi].face, sm, chars[ci].cp, g, (uint8_t)sub);
                }
                CFRelease(font);
            }
        }
        qsort(entries, (size_t)nentries, sizeof(OutEntry), cmp_entry);
        FILE *f = fopen(outpath, "wb");
        if (!f) { perror("fopen"); return 4; }
        fprintf(f, "// Generated glyph tiles; do not edit.\n");
        fprintf(f, "#define UI_PREG_COUNT %d\n", nentries);
        fprintf(f, "typedef struct { uint64_t key; uint32_t off; uint16_t w, h; int16_t bx, by; } UiPregEntry;\n");
        fprintf(f, "static const UiPregEntry ui_preg_entries[%d] = {\n", nentries);
        for (int i = 0; i < nentries; i++) {
            OutEntry *e = &entries[i];
            fprintf(f, "{0x%llxULL,%u,%u,%u,%d,%d},\n", (unsigned long long)e->key, e->off, e->w, e->h, (int)e->bx, (int)e->by);
        }
        fprintf(f, "};\nstatic const unsigned char ui_preg_pixels[%zu] = {\n", tile_bytes);
        for (size_t i = 0; i < tile_bytes; i++) {
            if (i % 32 == 0) fputc('\n', f);
            fprintf(f, "%u,", (unsigned)tile_pixels[i]);
        }
        fprintf(f, "\n};\n");
        fclose(f);
        fprintf(stderr, "glyph cache: %d entries, %zu KB pixels\n", nentries, tile_bytes/1024);
    }
    return 0;
}
