/*
 * voxtype_duck_ctl.c -- Sub-millisecond client for voxtype-duckd.
 *
 * Replaces voxtype-duck-wait.sh (60x /bin/sleep forks + uv/python fallback) as
 * voxtype's pre_recording_command. Sends a single byte over the abstract UNIX
 * socket "\0voxtype-duck-<uid>" and waits for the 1-byte PipeWire sync ack.
 * If voxtype-ducking.service is stopped (ECONNREFUSED), exits 0 immediately so
 * the user's "stop ducking" override stays respected with <0.5 ms overhead.
 */

#define _GNU_SOURCE
#include <errno.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    char cmd = 'P';
    int timeout_ms = 1500;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--prepare") == 0) {
            cmd = 'P';
        } else if (strcmp(argv[i], "--restore") == 0) {
            cmd = 'R';
        } else if (strcmp(argv[i], "--status") == 0) {
            cmd = 'S';
        } else if (strcmp(argv[i], "--timeout-ms") == 0 && i + 1 < argc) {
            timeout_ms = atoi(argv[++i]);
            if (timeout_ms <= 0)
                timeout_ms = 1500;
        }
    }

    char sock_name[108];
    const char *override = getenv("VOXTYPE_DUCK_SOCK");
    if (override && *override)
        snprintf(sock_name, sizeof(sock_name), "%s", override);
    else
        snprintf(sock_name, sizeof(sock_name), "voxtype-duck-%u", (unsigned)getuid());

    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return 0;

    struct timeval tv;
    tv.tv_sec = timeout_ms / 1000;
    tv.tv_usec = (timeout_ms % 1000) * 1000;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    size_t slen = strlen(sock_name);
    if (slen >= sizeof(addr.sun_path) - 1) {
        close(fd);
        return 0;
    }
    addr.sun_path[0] = '\0';
    memcpy(addr.sun_path + 1, sock_name, slen);
    socklen_t addrlen = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + slen);

    if (connect(fd, (struct sockaddr *)&addr, addrlen) != 0) {
        /* Daemon stopped -> preserve user's "stop ducking" override without failing. */
        int err = errno;
        close(fd);
        if (cmd == 'S') {
            fprintf(stderr, "voxtype-duck-ctl: not running (%s)\n", strerror(err));
            return 1;
        }
        return 0;
    }

    if (send(fd, &cmd, 1, MSG_NOSIGNAL) != 1) {
        close(fd);
        return 0;
    }

    char buf[256];
    ssize_t n = recv(fd, buf, sizeof(buf) - 1, 0);
    close(fd);
    if (cmd == 'S') {
        if (n > 0) {
            buf[n] = '\0';
            fputs(buf, stdout);
            return 0;
        }
        return 1;
    }
    return 0;
}
