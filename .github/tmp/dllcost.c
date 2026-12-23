#include <windows.h>
#include <stdio.h>
/* loads the DLLs named on the command line, one by one, and prints the time of each */
int main(int argc, char **argv) {
    LARGE_INTEGER f, a, b;
    QueryPerformanceFrequency(&f);
    for (int i = 1; i < argc; i++) {
        int had = GetModuleHandleA(argv[i]) != NULL;
        QueryPerformanceCounter(&a);
        HMODULE m = LoadLibraryA(argv[i]);
        QueryPerformanceCounter(&b);
        printf("%s %.4f %s\n", argv[i], (b.QuadPart - a.QuadPart) * 1000.0 / f.QuadPart, !m ? "FAILED" : had ? "present" : "loaded");
    }
    return 0;
}
