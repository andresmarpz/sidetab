// Blood sizes its task pool to the CPU count, but every loop here holds a pool thread while it waits
// in a C call. On a PC with few cores the loops would use up the pool and the program would hang.
// This runs before Blood's startup code reads the variable.
#include <stdlib.h>
#ifdef _WIN32
#include <windows.h>
#endif

__attribute__((constructor)) static void set_pool_width(void) {
#ifdef _WIN32
    SetEnvironmentVariableA("BLOOD_THREADS", "64");
    _putenv_s("BLOOD_THREADS", "64");
#else
    setenv("BLOOD_THREADS", "64", 1);
#endif
}
