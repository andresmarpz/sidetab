"""Temporary: print time since process creation before main and after listen()."""
import sys
from pathlib import Path

def sub(path, old, new):
    text = Path(path).read_text()
    if text.count(old) != 1:
        raise SystemExit("patch point not found once in %s: %r" % (path, old))
    Path(path).write_text(text.replace(old, new))

MARK = '''
extern "C" void st_mark(const char *name) {
    FILETIME created, exited, kernel, user, now;
    GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user);
    GetSystemTimePreciseAsFileTime(&now);
    ULARGE_INTEGER a, b;
    a.LowPart = created.dwLowDateTime; a.HighPart = created.dwHighDateTime;
    b.LowPart = now.dwLowDateTime; b.HighPart = now.dwHighDateTime;
    fprintf(stderr, "MARK %s %.3f\\n", name, (double)(b.QuadPart - a.QuadPart) / 10000.0);
    fflush(stderr);
}
'''
net = "engine/native/net.c"
text = Path(net).read_text()
at = text.index("StHandle st_tcp_listen(")
Path(net).write_text(text[:at] + "void st_mark(const char *name);\n" + text[at:])
sub(net, "if (listen(sock, 128) != 0) {", "if ((st_mark(\"bind\"), listen(sock, 128)) != 0 || (st_mark(\"listen\"), 0)) {")
system = "engine/native/win/system.cpp"
text = Path(system).read_text()
at = text.index("void st_main_run(void) {")
Path(system).write_text(text[:at] + text[at:].replace("void st_main_run(void) {", "void st_main_run(void) {\n    st_mark(\"main_run\");", 1))
text = Path(system).read_text()
at = text.index("#include")
end = text.index("\n\n", text.rindex("\n#include"))
Path(system).write_text(text[:end] + "\n" + MARK + "namespace {\nstruct StartMark { StartMark() { st_mark(\"ctor\"); } } g_start_mark;\n}" + text[end:])

def scoped(path, head, name, declare=True):
    text = Path(path).read_text()
    at = text.index(head)
    brace = text.index("{", at)
    text = text[:brace + 1] + '\n    st_mark("%s_in"); struct Out_ { ~Out_() { st_mark("%s_out"); } } out_;' % (name, name) + text[brace + 1:]
    if declare:
        start = text.rindex("\n", 0, at) + 1
        text = text[:start] + 'extern "C" void st_mark(const char *name);\n' + text[start:]
    Path(path).write_text(text)

scoped("engine/native/win/crypto.cpp", "static bool public_from_pkcs8(", "derive")
scoped("engine/native/win/system.cpp", "size_t st_host_name(", "hostname", False)
scoped("engine/native/win/system.cpp", "size_t st_data_dir(", "datadir", False)
scoped("engine/native/win/system.cpp", "void st_watch_system(", "watch", False)
