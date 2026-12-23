"""Temporary: print time since process creation before main and after listen()."""
import sys
from pathlib import Path

def sub(path, old, new):
    text = Path(path).read_text()
    if text.count(old) != 1:
        raise SystemExit("patch point not found once in %s: %r" % (path, old))
    Path(path).write_text(text.replace(old, new))

MARK = '''
#ifdef _WIN32
#include <stdio.h>
void st_mark(const char *name) {
    FILETIME created, exited, kernel, user, now;
    GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user);
    GetSystemTimePreciseAsFileTime(&now);
    ULARGE_INTEGER a, b;
    a.LowPart = created.dwLowDateTime; a.HighPart = created.dwHighDateTime;
    b.LowPart = now.dwLowDateTime; b.HighPart = now.dwHighDateTime;
    fprintf(stderr, "MARK %s %.3f\\n", name, (double)(b.QuadPart - a.QuadPart) / 10000.0);
    fflush(stderr);
}
#else
void st_mark(const char *name) { (void)name; }
#endif
'''
net = "engine/native/net.c"
text = Path(net).read_text()
at = text.index("StHandle st_tcp_listen(")
Path(net).write_text(text[:at] + MARK + "\n" + text[at:])
sub(net, "if (listen(sock, 128) != 0) {", "if ((st_mark(\"bind\"), listen(sock, 128)) != 0 || (st_mark(\"listen\"), 0)) {")
system = "engine/native/win/system.cpp"
text = Path(system).read_text()
at = text.index("void st_main_run(void) {")
Path(system).write_text(text[:at] + text[at:].replace("void st_main_run(void) {", "void st_main_run(void) {\n    st_mark(\"main_run\");", 1))
text = Path(system).read_text()
at = text.index("#include")
end = text.index("\n\n", text.rindex("\n#include"))
Path(system).write_text(text[:end] + "\n\nextern \"C\" void st_mark(const char *name);\nnamespace {\nstruct StartMark { StartMark() { st_mark(\"ctor\"); } } g_start_mark;\n}" + text[end:])
