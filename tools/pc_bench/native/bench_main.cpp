// Entry point of sidetab-bench-native.exe: one mode per invocation, JSON to --out.
#include "bench_modes.h"

#include <exception>

int main() {
    bench::Args args = bench::parse_args();
    if (args.values.empty()) {
        std::fprintf(stderr, "usage: sidetab-bench-native.exe <info|capture|regions|encoders|timers> --out FILE\n");
        return 2;
    }
    std::wstring mode = args.values[0];
    std::wstring out = args.option(L"--out", L"");
    if (out.empty()) {
        std::fprintf(stderr, "sidetab-bench-native: --out is required\n");
        return 2;
    }
    bench::set_dpi_awareness();
    std::string json;
    try {
        if (mode == L"info") {
            json = bench::collect_system_info_json();
        } else if (mode == L"capture") {
            json = bench::run_capture_bench(args);
        } else if (mode == L"regions") {
            json = bench::run_regions_bench();
        } else if (mode == L"encoders") {
            json = bench::run_encoders_bench(args);
        } else if (mode == L"timers") {
            json = bench::run_timers_bench(args);
        } else {
            std::fprintf(stderr, "sidetab-bench-native: unknown mode\n");
            return 2;
        }
    } catch (const std::exception &e) {
        json = std::string("{\"ok\":false,\"error\":") + bench::json_string(e.what()) + "}";
    } catch (...) {
        json = "{\"ok\":false,\"error\":\"native benchmark threw\"}";
    }
    if (!bench::write_file_double(out.c_str(), json)) {
        std::fprintf(stderr, "sidetab-bench-native: could not write output\n");
        return 3;
    }
    return 0;
}
