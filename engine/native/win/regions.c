// Windows has no Metal region path yet. The session streams video when st_regions_new fails.
#include "../platform.h"

StHandle st_regions_new(uint32_t width, uint32_t height) {
    (void)width;
    (void)height;
    return 0;
}

void st_regions_free(StHandle regions) {
    (void)regions;
}

int32_t st_regions_changed(StHandle regions, StHandle frame, uint32_t *bits, size_t words) {
    (void)regions;
    (void)frame;
    (void)bits;
    (void)words;
    return 0;
}

int32_t st_regions_shift_mismatch(StHandle regions, StHandle frame, int32_t dx, int32_t dy,
                                  const StPixelRect *area, uint32_t *bits, size_t words) {
    (void)regions;
    (void)frame;
    (void)dx;
    (void)dy;
    (void)area;
    (void)bits;
    (void)words;
    return 0;
}

int32_t st_regions_probe_hashes(StHandle regions, StHandle frame, const StPoint *points, size_t count,
                                uint64_t *hashes, size_t hash_cap, uint32_t *uniform, size_t uniform_cap) {
    (void)regions;
    (void)frame;
    (void)points;
    (void)count;
    (void)hashes;
    (void)hash_cap;
    (void)uniform;
    (void)uniform_cap;
    return 0;
}

int64_t st_regions_reference_matches(StHandle regions, const uint64_t *sorted_hashes, size_t count,
                                     const StPixelRect *area, StMatch *out, size_t cap) {
    (void)regions;
    (void)sorted_hashes;
    (void)count;
    (void)area;
    (void)out;
    (void)cap;
    return -1;
}

int32_t st_regions_apply_copies(StHandle regions, const StBlockCopy *copies, size_t count) {
    (void)regions;
    (void)copies;
    (void)count;
    return 0;
}

size_t st_regions_pack(StHandle regions, StHandle frame, const StPixelRect *rects, size_t count,
                       const StPixelRect *also_commit, size_t also_count, uint8_t *out, size_t cap) {
    (void)regions;
    (void)frame;
    (void)rects;
    (void)count;
    (void)also_commit;
    (void)also_count;
    (void)out;
    (void)cap;
    return 0;
}

int32_t st_regions_commit(StHandle regions, StHandle frame, const StPixelRect *rects, size_t count) {
    (void)regions;
    (void)frame;
    (void)rects;
    (void)count;
    return 0;
}
