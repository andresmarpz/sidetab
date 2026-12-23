// Native benchmark modes used by the PC benchmark package.
#pragma once
#include "bench_common.h"

namespace bench {

std::string collect_system_info_json();
std::string run_capture_bench(const Args &args);
std::string run_regions_bench();
std::string run_encoders_bench(const Args &args);
std::string run_timers_bench(const Args &args);

}  // namespace bench
