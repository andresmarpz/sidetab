// Blood sizes its task pool to the CPU count and has no setting to raise it. Every loop here holds a
// pool thread while it waits in a C call, so on a PC with few cores the loops would fill the pool and
// the program would hang. Blood asks the OS for the CPU count once, through the function below. Our
// definition wins at link time and answers with the number of loops we may need. Nothing else in this
// program asks. CI runs the engine on two cores to catch a Blood release that changes this.
#define POOL_WIDTH 64

#ifdef _WIN32
#include <windows.h>

#undef GetActiveProcessorCount
DWORD WINAPI GetActiveProcessorCount(WORD group) {
    (void)group;
    return POOL_WIDTH;
}
#else
#include <dlfcn.h>
#include <unistd.h>

long sysconf(int name) {
    if (name == _SC_NPROCESSORS_ONLN) return POOL_WIDTH;
    static long (*system_sysconf)(int);
    if (!system_sysconf) system_sysconf = (long (*)(int))dlsym(RTLD_NEXT, "sysconf");
    return system_sysconf(name);
}
#endif
