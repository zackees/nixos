/*
 * voxtype_kitty_pane.c -- Direct-socket Kitty split capture & recall for Talos Vox.
 *
 * Replaces kitty_pane.sh (`sh` + 20 MB Go `kitten` binary: 86-264 ms under load)
 * by speaking Kitty's remote-control JSON frame directly over the abstract UNIX
 * socket "\0kitty-<VOXTYPE_TARGET_PID>" in 1-3 ms.
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#ifndef VOXTYPE_DEFAULT_SELECT_PANE_PY
#define VOXTYPE_DEFAULT_SELECT_PANE_PY "/home/niteris/.local/libexec/voxtype-focus/select_pane.py"
#endif

static int is_digits(const char *s) {
    if (!s || !*s)
        return 0;
    for (; *s; s++) {
        if (!isdigit((unsigned char)*s))
            return 0;
    }
    return 1;
}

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

static int parse_kitty_response(const char *raw, char *data_out, size_t data_cap) {
    const char *prefix = "\x1bP@kitty-cmd";
    const char *p = strstr(raw, prefix);
    if (!p)
        return 0;
    p += strlen(prefix);
    const char *end = strstr(p, "\x1b\\");
    if (!end)
        return 0;

    /* Look for "ok": true */
    const char *ok_key = strstr(p, "\"ok\"");
    if (!ok_key || ok_key >= end)
        return 0;
    const char *q = ok_key + 4;
    while (q < end && (*q == ' ' || *q == '\t' || *q == ':'))
        q++;
    if (q + 4 > end || strncmp(q, "true", 4) != 0)
        return 0;

    if (data_out && data_cap > 0) {
        data_out[0] = '\0';
        const char *dk = strstr(p, "\"data\"");
        if (dk && dk < end) {
            const char *dq = dk + 6;
            while (dq < end && (*dq == ' ' || *dq == '\t' || *dq == ':'))
                dq++;
            if (dq < end && *dq == '"') {
                dq++;
                size_t i = 0;
                while (dq < end && *dq != '"') {
                    char c = *dq++;
                    if (c == '\\' && dq < end) {
                        char e = *dq++;
                        if (e == 'n') c = '\n';
                        else if (e == 'r') c = '\r';
                        else if (e == 't') c = '\t';
                        else c = e;
                    }
                    if (i + 1 < data_cap)
                        data_out[i++] = c;
                }
                data_out[i] = '\0';
                /* Trim whitespace */
                while (i > 0 && isspace((unsigned char)data_out[i - 1]))
                    data_out[--i] = '\0';
            }
        }
    }
    return 1;
}

int main(int argc, char *argv[]) {
    if (argc < 2)
        return 2;
    const char *mode = argv[1];
    int is_capture = (strcmp(mode, "capture") == 0);
    int is_recall = (strcmp(mode, "recall") == 0);
    if (!is_capture && !is_recall)
        return 2;

    const char *cls = getenv("VOXTYPE_TARGET_CLASS");
    if (!cls || strcmp(cls, "kitty") != 0)
        return 0;

    const char *pid = getenv("VOXTYPE_TARGET_PID");
    if (!is_digits(pid))
        return 0;

    const char *sub = getenv("VOXTYPE_SUBTARGET");
    if (is_recall && !is_digits(sub))
        return 0;

    const char *select_py = getenv("VOXTYPE_SELECT_PANE_PY");
    if (!select_py || !*select_py)
        select_py = VOXTYPE_DEFAULT_SELECT_PANE_PY;
    const char *title = getenv("VOXTYPE_TARGET_TITLE");
    if (!title) title = "";

    char *frame = NULL;
    size_t flen = 0, fcap = 0;
    append_str(&frame, &flen, &fcap, "\x1bP@kitty-cmd");
    if (is_capture) {
        const char *rx = getenv("VOXTYPE_TARGET_REL_X");
        const char *ry = getenv("VOXTYPE_TARGET_REL_Y");
        if (!rx || !*rx) rx = "0.5";
        if (!ry || !*ry) ry = "0.5";

        append_str(&frame, &flen, &fcap,
                   "{\"cmd\":\"kitten\",\"version\":[0,50,0],\"no_response\":false,\"payload\":{\"kitten\":");
        append_json_str(&frame, &flen, &fcap, select_py);
        append_str(&frame, &flen, &fcap, ",\"args\":[");
        append_json_str(&frame, &flen, &fcap, rx);
        append_ch(&frame, &flen, &fcap, ',');
        append_json_str(&frame, &flen, &fcap, ry);
        append_ch(&frame, &flen, &fcap, ',');
        append_json_str(&frame, &flen, &fcap, title);
        append_str(&frame, &flen, &fcap, "]}}");
    } else {
        /* Recall via select_pane.py (never Kitty's focus-window RC command,
         * which hardcodes switch_os_window_if_needed=True and can yank focus
         * to another OS window / virtual desktop via xdg_activation_v1). */
        append_str(&frame, &flen, &fcap,
                   "{\"cmd\":\"kitten\",\"version\":[0,50,0],\"no_response\":false,\"payload\":{\"kitten\":");
        append_json_str(&frame, &flen, &fcap, select_py);
        append_str(&frame, &flen, &fcap, ",\"args\":[\"recall\",");
        append_json_str(&frame, &flen, &fcap, sub);
        append_ch(&frame, &flen, &fcap, ',');
        append_json_str(&frame, &flen, &fcap, title);
        append_str(&frame, &flen, &fcap, "]}}");
    }
    append_str(&frame, &flen, &fcap, "\x1b\\");

    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        free(frame);
        return 1;
    }

    struct timeval tv = { .tv_sec = 1, .tv_usec = 500000 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    socklen_t addrlen = 0;

    const char *sock_override = getenv("VOXTYPE_KITTY_SOCK");
    if (sock_override && *sock_override) {
        if (sock_override[0] == '@') {
            size_t slen = strlen(sock_override + 1);
            if (slen >= sizeof(addr.sun_path) - 1) {
                close(fd);
                free(frame);
                return 1;
            }
            addr.sun_path[0] = '\0';
            memcpy(addr.sun_path + 1, sock_override + 1, slen);
            addrlen = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + slen);
        } else {
            snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", sock_override);
            addrlen = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + strlen(addr.sun_path) + 1);
        }
    } else {
        char sname[108];
        int sn = snprintf(sname, sizeof(sname), "kitty-%s", pid);
        if (sn <= 0 || (size_t)sn >= sizeof(addr.sun_path) - 1) {
            close(fd);
            free(frame);
            return 1;
        }
        addr.sun_path[0] = '\0';
        memcpy(addr.sun_path + 1, sname, (size_t)sn);
        addrlen = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + (size_t)sn);
    }

    if (connect(fd, (struct sockaddr *)&addr, addrlen) != 0) {
        close(fd);
        free(frame);
        return 1;
    }

    size_t off = 0;
    while (off < flen) {
        ssize_t w = send(fd, frame + off, flen - off, MSG_NOSIGNAL);
        if (w <= 0) {
            close(fd);
            free(frame);
            return 1;
        }
        off += (size_t)w;
    }
    free(frame);

    char resp[65536];
    resp[0] = '\0';
    size_t rlen = 0;
    while (rlen < sizeof(resp) - 1) {
        ssize_t r = recv(fd, resp + rlen, sizeof(resp) - 1 - rlen, 0);
        if (r <= 0)
            break;
        rlen += (size_t)r;
        resp[rlen] = '\0';
        if (strstr(resp, "\x1b\\") != NULL)
            break;
    }
    close(fd);

    char data[256];
    if (!parse_kitty_response(resp, data, sizeof(data)))
        return 1;
    if (is_capture && data[0] != '\0')
        puts(data);
    return 0;
}
