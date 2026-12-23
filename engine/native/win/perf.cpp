#include "win.h"

#include <cstring>
#include <mutex>

namespace {

constexpr size_t kMaxSamples = 32768;
std::mutex g_perf_mutex;
StPerfSample g_perf_samples[kMaxSamples];
size_t g_perf_count = 0;

}  // namespace

extern "C" {

void st_perf_record(uint32_t stage, uint32_t encoder_id, uint64_t us) {
    if (stage == 0) return;
    std::lock_guard<std::mutex> lock(g_perf_mutex);
    if (g_perf_count >= kMaxSamples) return;
    StPerfSample &sample = g_perf_samples[g_perf_count++];
    sample.stage = stage;
    sample.encoder_id = encoder_id;
    sample.us = us;
}

size_t st_perf_drain(StPerfSample *out, size_t cap) {
    std::lock_guard<std::mutex> lock(g_perf_mutex);
    size_t count = g_perf_count < cap ? g_perf_count : cap;
    if (out && count > 0) std::memcpy(out, g_perf_samples, count * sizeof(StPerfSample));
    g_perf_count = 0;
    return count;
}

}  // extern "C"
