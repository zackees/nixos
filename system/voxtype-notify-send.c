/*
 * voxtype-notify-send.c -- Sub-millisecond native notify-send for voxtype-popup.
 *
 * Replaces the Python3 wrapper in system/voxtype-popups.nix (213-392 ms cold
 * start under load) with a libc-only binary that sends the exact same JSON
 * datagram over the abstract AF_UNIX socket "\0voxtype-popup-<uid>".
 */

#define _GNU_SOURCE
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static void append_ch(char **buf, size_t *len, size_t *cap, char c) {
    if (*len + 2 > *cap) {
        size_t ncap = (*cap == 0) ? 256 : (*cap * 2);
        char *nb = realloc(*buf, ncap);
        if (!nb)
            exit(1);
        *buf = nb;
        *cap = ncap;
    }
    (*buf)[(*len)++] = c;
    (*buf)[*len] = '\0';
}

static void append_str(char **buf, size_t *len, size_t *cap, const char *s) {
    for (; *s; s++)
        append_ch(buf, len, cap, *s);
}

static void append_json_str(char **buf, size_t *len, size_t *cap, const char *s) {
    append_ch(buf, len, cap, '"');
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        switch (*p) {
        case '"':  append_str(buf, len, cap, "\\\""); break;
        case '\\': append_str(buf, len, cap, "\\\\"); break;
        case '\b': append_str(buf, len, cap, "\\b"); break;
        case '\f': append_str(buf, len, cap, "\\f"); break;
        case '\n': append_str(buf, len, cap, "\\n"); break;
        case '\r': append_str(buf, len, cap, "\\r"); break;
        case '\t': append_str(buf, len, cap, "\\t"); break;
        default:
            if (*p < 0x20) {
                char esc[8];
                snprintf(esc, sizeof(esc), "\\u%04x", *p);
                append_str(buf, len, cap, esc);
            } else {
                append_ch(buf, len, cap, (char)*p);
            }
            break;
        }
    }
    append_ch(buf, len, cap, '"');
}

static int opt_eq(const char *arg, const char *short_opt, const char *long_opt, const char **val_out) {
    if (short_opt && strcmp(arg, short_opt) == 0) {
        *val_out = NULL;
        return 1;
    }
    if (long_opt) {
        size_t llen = strlen(long_opt);
        if (strcmp(arg, long_opt) == 0) {
            *val_out = NULL;
            return 1;
        }
        if (strncmp(arg, long_opt, llen) == 0 && arg[llen] == '=') {
            *val_out = arg + llen + 1;
            return 1;
        }
    }
    return 0;
}

int main(int argc, char *argv[]) {
    int expire_time = 18000;
    int print_id = 0;
    const char *title = NULL;
    const char *body = NULL;
    int positional_only = 0;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = NULL;
        if (!positional_only && strcmp(a, "--") == 0) {
            positional_only = 1;
            continue;
        }
        if (!positional_only && (strcmp(a, "--help") == 0 || strcmp(a, "-?") == 0)) {
            puts("Usage: notify-send [OPTIONS] <SUMMARY> [BODY]");
            return 0;
        }
        if (!positional_only && (strcmp(a, "-p") == 0 || strcmp(a, "--print-id") == 0)) {
            print_id = 1;
            continue;
        }
        if (!positional_only && opt_eq(a, "-t", "--expire-time", &v)) {
            if (!v && i + 1 < argc)
                v = argv[++i];
            if (v)
                expire_time = atoi(v);
            continue;
        }
        if (!positional_only &&
            (opt_eq(a, "-a", "--app-name", &v) ||
             opt_eq(a, "-u", "--urgency", &v) ||
             opt_eq(a, "-h", "--hint", &v) ||
             opt_eq(a, "-i", "--icon", &v) ||
             opt_eq(a, "-r", "--replace-id", &v) ||
             opt_eq(a, "-c", "--category", &v))) {
            if (!v && i + 1 < argc)
                i++;
            continue;
        }
        if (!positional_only && a[0] == '-' && a[1] != '\0') {
            /* Ignore unknown flags gracefully like argparse fallback */
            continue;
        }
        if (!title)
            title = a;
        else if (!body)
            body = a;
    }

    if (!title)
        title = "Voxtype";
    if (!body)
        body = "";

    char *json = NULL;
    size_t len = 0, cap = 0;
    append_str(&json, &len, &cap, "{\"title\":");
    append_json_str(&json, &len, &cap, title);
    append_str(&json, &len, &cap, ",\"body\":");
    append_json_str(&json, &len, &cap, body);
    char tail[64];
    snprintf(tail, sizeof(tail), ",\"timeout\":%d}", expire_time);
    append_str(&json, &len, &cap, tail);

    char sock_name[108];
    const char *override = getenv("VOXTYPE_POPUP_SOCK");
    if (override && *override)
        snprintf(sock_name, sizeof(sock_name), "%s", override);
    else
        snprintf(sock_name, sizeof(sock_name), "voxtype-popup-%u", (unsigned)getuid());

    int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd >= 0) {
        struct sockaddr_un addr;
        memset(&addr, 0, sizeof(addr));
        addr.sun_family = AF_UNIX;
        size_t slen = strlen(sock_name);
        if (slen < sizeof(addr.sun_path) - 1) {
            addr.sun_path[0] = '\0';
            memcpy(addr.sun_path + 1, sock_name, slen);
            socklen_t addrlen = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + slen);
            ssize_t _ign = sendto(fd, json, len, MSG_NOSIGNAL, (struct sockaddr *)&addr, addrlen);
            (void)_ign;
        }
        close(fd);
    }

    free(json);
    if (print_id)
        puts("1");
    return 0;
}
