#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

// One line to stderr. The engine has its own st_log; the panel is another program.
void st_log(const uint8_t *text, size_t len) {
    fwrite(text, 1, len, stderr);
    fputc('\n', stderr);
}
