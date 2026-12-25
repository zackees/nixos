/*
 * voxtype_duckd.c -- Persistent native PipeWire playback-ducking daemon.
 *
 * Replaces voxtype-ducking.py's per-press `pw-dump Node` + `pw-cli set-param`
 * subprocess spawns (which stalled 1.2-6.0 s and timed out at 3 s under load)
 * with one permanent libpipewire-0.3 connection that keeps physical Audio/Sink
 * proxies and their live SPA_PROP_channelVolumes pre-loaded in memory.
 *
 * Triggers:
 *   1. Linux inotify on $XDG_RUNTIME_DIR/voxtype/state (preparing/recording -> duck,
 *      anything else -> restore), integrated directly into pw_loop.
 *   2. Abstract AF_UNIX SOCK_STREAM socket "\0voxtype-duck-<uid>" (or
 *      $VOXTYPE_DUCK_SOCK) for synchronous <1 ms pre-recording confirmation:
 *        'P' -> ensure ducked, pw_core_sync(), reply '1'
 *        'R' -> ensure restored, pw_core_sync(), reply '0'
 *        'S' -> reply diagnostic status line
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <pipewire/pipewire.h>
#include <signal.h>
#include <spa/param/props.h>
#include <spa/pod/builder.h>
#include <spa/pod/iter.h>
#include <spa/pod/parser.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#define DUCK_GAIN 0.25f
#define MAX_CHANNELS 32
#define MAX_SINKS 64
#define MAX_SAVED 64
#define MAX_WAITERS 32

struct sink_node {
    bool used;
    uint32_t id;
    char name[256];
    struct pw_proxy *proxy;
    struct spa_hook proxy_listener;
    struct spa_hook node_listener;
    bool has_volumes;
    uint32_t n_channels;
    float volumes[MAX_CHANNELS];
    struct app *app;
};

struct saved_entry {
    bool used;
    char name[256];
    uint32_t n_channels;
    float original[MAX_CHANNELS];
    float lowered[MAX_CHANNELS];
};

struct sync_waiter {
    bool used;
    int fd;
    int seq;
    char reply;
};

struct app {
    struct pw_main_loop *loop;
    struct pw_context *context;
    struct pw_core *core;
    struct spa_hook core_listener;
    struct pw_registry *registry;
    struct spa_hook registry_listener;
    bool connected;
    bool ducked;
    bool stopping;

    struct sink_node sinks[MAX_SINKS];
    struct saved_entry saved[MAX_SAVED];
    struct sync_waiter waiters[MAX_WAITERS];

    char state_dir[512];
    char state_path[512];
    char journal_dir[512];
    char journal_path[544];
    char ducked_path[544];
    char sock_name[108];

    int inotify_fd;
    int inotify_wd;
    struct spa_source *inotify_src;

    int listen_fd;
    struct spa_source *listen_src;

    struct spa_source *timer_src;
    struct spa_source *reconnect_src;
    struct spa_source *sigterm_src;
    struct spa_source *sigint_src;
};

static bool same_levels(const float *a, uint32_t na, const float *b, uint32_t nb) {
    if (na != nb || na == 0)
        return false;
    for (uint32_t i = 0; i < na; i++) {
        float diff = fabsf(a[i] - b[i]);
        float tol = fmaxf(0.02f * fmaxf(fabsf(a[i]), fabsf(b[i])), 0.00002f);
        if (diff > tol)
            return false;
    }
    return true;
}

static void write_file_atomic(const char *path, const char *content) {
    char tmp[576];
    snprintf(tmp, sizeof(tmp), "%s.next", path);
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0)
        return;
    size_t len = strlen(content);
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, content + off, len - off);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            close(fd);
            unlink(tmp);
            return;
        }
        off += (size_t)n;
    }
    close(fd);
    rename(tmp, path);
}

static void write_ducked_flag(struct app *app, bool ducked) {
    write_file_atomic(app->ducked_path, ducked ? "1" : "0");
}

static void json_escape_append(char *dst, size_t cap, size_t *pos, const char *s) {
    if (*pos < cap - 1)
        dst[(*pos)++] = '"';
    for (const unsigned char *p = (const unsigned char *)s; *p && *pos < cap - 8; p++) {
        if (*p == '"' || *p == '\\') {
            dst[(*pos)++] = '\\';
            dst[(*pos)++] = (char)*p;
        } else if (*p < 0x20) {
            *pos += (size_t)snprintf(dst + *pos, cap - *pos, "\\u%04x", *p);
        } else {
            dst[(*pos)++] = (char)*p;
        }
    }
    if (*pos < cap - 1)
        dst[(*pos)++] = '"';
    dst[*pos] = '\0';
}

static void save_journal(struct app *app) {
    char buf[32768];
    size_t pos = 0;
    buf[pos++] = '{';
    bool first = true;
    for (int i = 0; i < MAX_SAVED; i++) {
        struct saved_entry *e = &app->saved[i];
        if (!e->used)
            continue;
        if (!first && pos < sizeof(buf) - 2)
            buf[pos++] = ',';
        first = false;
        json_escape_append(buf, sizeof(buf), &pos, e->name);
        pos += (size_t)snprintf(buf + pos, sizeof(buf) - pos, ":{\"original\":[");
        for (uint32_t c = 0; c < e->n_channels && pos < sizeof(buf) - 32; c++) {
            pos += (size_t)snprintf(buf + pos, sizeof(buf) - pos, "%s%.8g",
                                    c ? "," : "", (double)e->original[c]);
        }
        pos += (size_t)snprintf(buf + pos, sizeof(buf) - pos, "],\"lowered\":[");
        for (uint32_t c = 0; c < e->n_channels && pos < sizeof(buf) - 32; c++) {
            pos += (size_t)snprintf(buf + pos, sizeof(buf) - pos, "%s%.8g",
                                    c ? "," : "", (double)e->lowered[c]);
        }
        pos += (size_t)snprintf(buf + pos, sizeof(buf) - pos, "]}");
    }
    if (pos < sizeof(buf) - 2)
        buf[pos++] = '}';
    buf[pos] = '\0';
    write_file_atomic(app->journal_path, buf);
}

static struct saved_entry *find_saved(struct app *app, const char *name) {
    for (int i = 0; i < MAX_SAVED; i++) {
        if (app->saved[i].used && strcmp(app->saved[i].name, name) == 0)
            return &app->saved[i];
    }
    return NULL;
}

static struct saved_entry *alloc_saved(struct app *app, const char *name) {
    struct saved_entry *e = find_saved(app, name);
    if (e)
        return e;
    for (int i = 0; i < MAX_SAVED; i++) {
        if (!app->saved[i].used) {
            memset(&app->saved[i], 0, sizeof(app->saved[i]));
            app->saved[i].used = true;
            snprintf(app->saved[i].name, sizeof(app->saved[i].name), "%s", name);
            return &app->saved[i];
        }
    }
    return NULL;
}

static bool has_any_saved(struct app *app) {
    for (int i = 0; i < MAX_SAVED; i++) {
        if (app->saved[i].used)
            return true;
    }
    return false;
}

/* Minimal parser for levels.json written by save_journal or voxtype-ducking.py */
static const char *skip_ws(const char *p) {
    while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r')
        p++;
    return p;
}

static const char *parse_json_str(const char *p, char *out, size_t cap) {
    p = skip_ws(p);
    if (*p != '"')
        return NULL;
    p++;
    size_t i = 0;
    while (*p && *p != '"') {
        char c = *p++;
        if (c == '\\' && *p) {
            char esc = *p++;
            if (esc == '"' || esc == '\\' || esc == '/')
                c = esc;
            else if (esc == 'n')
                c = '\n';
            else if (esc == 't')
                c = '\t';
            else
                c = esc;
        }
        if (i + 1 < cap)
            out[i++] = c;
    }
    if (*p != '"')
        return NULL;
    out[i] = '\0';
    return p + 1;
}

static const char *parse_float_array(const char *p, float *vals, uint32_t *count) {
    p = skip_ws(p);
    if (*p != '[')
        return NULL;
    p++;
    *count = 0;
    p = skip_ws(p);
    if (*p == ']')
        return p + 1;
    while (*p) {
        p = skip_ws(p);
        char *end = NULL;
        float v = strtof(p, &end);
        if (end == p)
            return NULL;
        if (*count < MAX_CHANNELS && isfinite(v) && v >= 0.0f)
            vals[(*count)++] = v;
        p = skip_ws(end);
        if (*p == ',') {
            p++;
            continue;
        }
        if (*p == ']')
            return p + 1;
        return NULL;
    }
    return NULL;
}

static void load_journal(struct app *app) {
    int fd = open(app->journal_path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return;
    char buf[32768];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0)
        return;
    buf[n] = '\0';

    const char *p = skip_ws(buf);
    if (*p != '{')
        return;
    p = skip_ws(p + 1);
    while (*p && *p != '}') {
        char name[256];
        p = parse_json_str(p, name, sizeof(name));
        if (!p)
            break;
        p = skip_ws(p);
        if (*p != ':')
            break;
        p = skip_ws(p + 1);
        if (*p != '{')
            break;
        p = skip_ws(p + 1);

        float orig[MAX_CHANNELS] = {0}, low[MAX_CHANNELS] = {0};
        uint32_t n_orig = 0, n_low = 0;
        while (*p && *p != '}') {
            char key[64];
            p = parse_json_str(p, key, sizeof(key));
            if (!p)
                return;
            p = skip_ws(p);
            if (*p != ':')
                return;
            p = skip_ws(p + 1);
            if (strcmp(key, "original") == 0)
                p = parse_float_array(p, orig, &n_orig);
            else if (strcmp(key, "lowered") == 0)
                p = parse_float_array(p, low, &n_low);
            else
                return;
            if (!p)
                return;
            p = skip_ws(p);
            if (*p == ',')
                p = skip_ws(p + 1);
        }
        if (*p != '}')
            break;
        p = skip_ws(p + 1);
        if (n_orig > 0 && n_orig == n_low) {
            struct saved_entry *e = alloc_saved(app, name);
            if (e) {
                e->n_channels = n_orig;
                memcpy(e->original, orig, n_orig * sizeof(float));
                memcpy(e->lowered, low, n_low * sizeof(float));
            }
        }
        if (*p == ',')
            p = skip_ws(p + 1);
    }
}

static void set_sink_volumes(struct sink_node *s, const float *vols, uint32_t n) {
    if (!s->proxy || n == 0 || n > MAX_CHANNELS)
        return;
    uint8_t pod_buf[1024];
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(pod_buf, sizeof(pod_buf));
    struct spa_pod_frame f;
    spa_pod_builder_push_object(&b, &f, SPA_TYPE_OBJECT_Props, SPA_PARAM_Props);
    spa_pod_builder_prop(&b, SPA_PROP_channelVolumes, 0);
    spa_pod_builder_array(&b, sizeof(float), SPA_TYPE_Float, n, vols);
    struct spa_pod *param = spa_pod_builder_pop(&b, &f);
    pw_node_set_param((struct pw_node *)s->proxy, SPA_PARAM_Props, 0, param);
}

static bool apply_ducking(struct app *app, bool recording) {
    bool changed_any = false;
    bool journal_dirty = false;

    if (recording) {
        for (int i = 0; i < MAX_SINKS; i++) {
            struct sink_node *s = &app->sinks[i];
            if (!s->used || !s->has_volumes || s->n_channels == 0)
                continue;
            if (find_saved(app, s->name))
                continue;
            struct saved_entry *e = alloc_saved(app, s->name);
            if (!e)
                continue;
            e->n_channels = s->n_channels;
            for (uint32_t c = 0; c < s->n_channels; c++) {
                e->original[c] = s->volumes[c];
                e->lowered[c] = s->volumes[c] * DUCK_GAIN;
            }
            journal_dirty = true;
        }
        if (journal_dirty) {
            /* Save journal BEFORE lowering volumes so crash recovery always works. */
            save_journal(app);
            for (int i = 0; i < MAX_SINKS; i++) {
                struct sink_node *s = &app->sinks[i];
                if (!s->used || !s->has_volumes)
                    continue;
                struct saved_entry *e = find_saved(app, s->name);
                if (!e)
                    continue;
                if (!same_levels(s->volumes, s->n_channels, e->lowered, e->n_channels)) {
                    set_sink_volumes(s, e->lowered, e->n_channels);
                    /* Optimistically track lowered volumes so rapid double-triggers don't re-send. */
                    memcpy(s->volumes, e->lowered, e->n_channels * sizeof(float));
                    changed_any = true;
                }
            }
        }
        if (!app->ducked) {
            app->ducked = true;
            write_ducked_flag(app, true);
            fprintf(stdout, "Playback ducked by 12 dB\n");
            fflush(stdout);
        }
    } else {
        for (int i = 0; i < MAX_SAVED; i++) {
            struct saved_entry *e = &app->saved[i];
            if (!e->used)
                continue;
            struct sink_node *match = NULL;
            for (int j = 0; j < MAX_SINKS; j++) {
                if (app->sinks[j].used && strcmp(app->sinks[j].name, e->name) == 0) {
                    match = &app->sinks[j];
                    break;
                }
            }
            if (!match || !match->has_volumes)
                continue; /* Keep recovery data until an unplugged device returns. */
            if (same_levels(match->volumes, match->n_channels, e->lowered, e->n_channels)) {
                set_sink_volumes(match, e->original, e->n_channels);
                memcpy(match->volumes, e->original, e->n_channels * sizeof(float));
                changed_any = true;
            }
            e->used = false;
            journal_dirty = true;
        }
        if (journal_dirty)
            save_journal(app);
        if (app->ducked) {
            app->ducked = false;
            write_ducked_flag(app, false);
            fprintf(stdout, "Playback restored\n");
            fflush(stdout);
        }
    }
    return changed_any;
}

static bool read_voxtype_recording(struct app *app) {
    int fd = open(app->state_path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return false;
    char buf[64];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0)
        return false;
    buf[n] = '\0';
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r' || buf[n - 1] == ' '))
        buf[--n] = '\0';
    return strcmp(buf, "preparing") == 0 || strcmp(buf, "recording") == 0;
}

static void flush_waiters(struct app *app, int done_seq, bool all) {
    for (int i = 0; i < MAX_WAITERS; i++) {
        struct sync_waiter *w = &app->waiters[i];
        if (!w->used)
            continue;
        if (all || w->seq == done_seq) {
            ssize_t _ign = write(w->fd, &w->reply, 1);
            (void)_ign;
            close(w->fd);
            w->used = false;
        }
    }
}

static void reply_or_sync(struct app *app, int client_fd, char reply, bool need_sync) {
    if (!need_sync || !app->connected || !app->core) {
        ssize_t _ign = write(client_fd, &reply, 1);
        (void)_ign;
        close(client_fd);
        return;
    }
    for (int i = 0; i < MAX_WAITERS; i++) {
        if (!app->waiters[i].used) {
            app->waiters[i].used = true;
            app->waiters[i].fd = client_fd;
            app->waiters[i].reply = reply;
            app->waiters[i].seq = pw_core_sync(app->core, PW_ID_CORE, 0);
            return;
        }
    }
    ssize_t _ign = write(client_fd, &reply, 1);
    (void)_ign;
    close(client_fd);
}

/* ── PipeWire node callbacks ─────────────────────────────────────────── */

static void on_node_param(void *data, int seq, uint32_t id, uint32_t index,
                          uint32_t next, const struct spa_pod *param) {
    (void)seq;
    (void)index;
    (void)next;
    struct sink_node *s = data;
    if (id != SPA_PARAM_Props || !param)
        return;
    const struct spa_pod_prop *prop = spa_pod_find_prop(param, NULL, SPA_PROP_channelVolumes);
    if (!prop)
        return;
    uint32_t n_vals = 0;
    float *vals = spa_pod_get_array(&prop->value, &n_vals);
    if (!vals || n_vals == 0 || n_vals > MAX_CHANNELS)
        return;
    for (uint32_t i = 0; i < n_vals; i++) {
        if (!isfinite(vals[i]) || vals[i] < 0.0f)
            return;
    }
    s->n_channels = n_vals;
    memcpy(s->volumes, vals, n_vals * sizeof(float));
    s->has_volumes = true;

    /* If we are currently ducked (or have recovery data while idle), reconcile newly appeared sink. */
    if (s->app->ducked && !find_saved(s->app, s->name)) {
        apply_ducking(s->app, true);
    } else if (!s->app->ducked && find_saved(s->app, s->name)) {
        apply_ducking(s->app, false);
    }
}

static const struct pw_node_events node_events = {
    PW_VERSION_NODE_EVENTS,
    .param = on_node_param,
};

static void destroy_sink(struct sink_node *s) {
    if (!s->used)
        return;
    if (s->proxy) {
        spa_hook_remove(&s->node_listener);
        spa_hook_remove(&s->proxy_listener);
        pw_proxy_destroy(s->proxy);
        s->proxy = NULL;
    }
    s->used = false;
}

static void on_proxy_removed(void *data) {
    struct sink_node *s = data;
    destroy_sink(s);
}

static void on_proxy_destroy(void *data) {
    struct sink_node *s = data;
    s->proxy = NULL;
    s->used = false;
}

static const struct pw_proxy_events proxy_events = {
    PW_VERSION_PROXY_EVENTS,
    .removed = on_proxy_removed,
    .destroy = on_proxy_destroy,
};

static void on_registry_global(void *data, uint32_t id, uint32_t permissions,
                               const char *type, uint32_t version,
                               const struct spa_dict *props) {
    (void)permissions;
    struct app *app = data;
    if (!props || strcmp(type, PW_TYPE_INTERFACE_Node) != 0)
        return;
    const char *media_class = spa_dict_lookup(props, PW_KEY_MEDIA_CLASS);
    if (!media_class || strcmp(media_class, "Audio/Sink") != 0)
        return;
    if (!spa_dict_lookup(props, PW_KEY_DEVICE_ID))
        return;
    const char *virt = spa_dict_lookup(props, PW_KEY_NODE_VIRTUAL);
    if (virt && (strcmp(virt, "true") == 0 || strcmp(virt, "1") == 0))
        return;
    const char *name = spa_dict_lookup(props, PW_KEY_NODE_NAME);
    if (!name || !*name)
        return;

    /* Avoid duplicate slot for same id */
    for (int i = 0; i < MAX_SINKS; i++) {
        if (app->sinks[i].used && app->sinks[i].id == id)
            return;
    }
    struct sink_node *s = NULL;
    for (int i = 0; i < MAX_SINKS; i++) {
        if (!app->sinks[i].used) {
            s = &app->sinks[i];
            break;
        }
    }
    if (!s)
        return;

    struct pw_proxy *proxy = pw_registry_bind(app->registry, id, type, version, 0);
    if (!proxy)
        return;

    memset(s, 0, sizeof(*s));
    s->used = true;
    s->id = id;
    s->app = app;
    s->proxy = proxy;
    snprintf(s->name, sizeof(s->name), "%s", name);

    pw_proxy_add_listener(proxy, &s->proxy_listener, &proxy_events, s);
    pw_node_add_listener((struct pw_node *)proxy, &s->node_listener, &node_events, s);

    uint32_t param_ids[1] = { SPA_PARAM_Props };
    pw_node_subscribe_params((struct pw_node *)proxy, param_ids, 1);
    pw_node_enum_params((struct pw_node *)proxy, 0, SPA_PARAM_Props, 0, UINT32_MAX, NULL);
}

static void on_registry_global_remove(void *data, uint32_t id) {
    struct app *app = data;
    for (int i = 0; i < MAX_SINKS; i++) {
        if (app->sinks[i].used && app->sinks[i].id == id) {
            destroy_sink(&app->sinks[i]);
            break;
        }
    }
}

static const struct pw_registry_events registry_events = {
    PW_VERSION_REGISTRY_EVENTS,
    .global = on_registry_global,
    .global_remove = on_registry_global_remove,
};

static void disconnect_pipewire(struct app *app);
static void schedule_reconnect(struct app *app, uint64_t ms);

static void on_core_done(void *data, uint32_t id, int seq) {
    struct app *app = data;
    if (id == PW_ID_CORE)
        flush_waiters(app, seq, false);
}

static void on_core_error(void *data, uint32_t id, int seq, int res, const char *message) {
    (void)seq;
    struct app *app = data;
    if (id == PW_ID_CORE && res == -EPIPE) {
        fprintf(stderr, "voxtype-duckd: PipeWire disconnected (%s); reconnecting\n",
                message ? message : "EPIPE");
        fflush(stderr);
        flush_waiters(app, 0, true);
        disconnect_pipewire(app);
        if (!app->stopping)
            schedule_reconnect(app, 500);
    }
}

static const struct pw_core_events core_events = {
    PW_VERSION_CORE_EVENTS,
    .done = on_core_done,
    .error = on_core_error,
};

static void disconnect_pipewire(struct app *app) {
    for (int i = 0; i < MAX_SINKS; i++)
        destroy_sink(&app->sinks[i]);
    if (app->registry) {
        spa_hook_remove(&app->registry_listener);
        pw_proxy_destroy((struct pw_proxy *)app->registry);
        app->registry = NULL;
    }
    if (app->core) {
        spa_hook_remove(&app->core_listener);
        pw_core_disconnect(app->core);
        app->core = NULL;
    }
    app->connected = false;
}

static bool connect_pipewire(struct app *app) {
    if (app->connected)
        return true;
    app->core = pw_context_connect(app->context, NULL, 0);
    if (!app->core) {
        fprintf(stderr, "voxtype-duckd: pw_context_connect failed: %s\n", strerror(errno));
        return false;
    }
    pw_core_add_listener(app->core, &app->core_listener, &core_events, app);
    app->registry = pw_core_get_registry(app->core, PW_VERSION_REGISTRY, 0);
    if (!app->registry) {
        disconnect_pipewire(app);
        return false;
    }
    pw_registry_add_listener(app->registry, &app->registry_listener, &registry_events, app);
    app->connected = true;
    return true;
}

static void on_reconnect_timer(void *data, uint64_t expirations) {
    (void)expirations;
    struct app *app = data;
    if (app->stopping || app->connected)
        return;
    if (!connect_pipewire(app))
        schedule_reconnect(app, 1000);
}

static void schedule_reconnect(struct app *app, uint64_t ms) {
    if (!app->reconnect_src)
        return;
    struct timespec val = { .tv_sec = (time_t)(ms / 1000), .tv_nsec = (long)((ms % 1000) * 1000000L) };
    struct timespec zero = { 0, 0 };
    pw_loop_update_timer(pw_main_loop_get_loop(app->loop), app->reconnect_src, &val, &zero, false);
}

/* ── State file inotify + control socket ─────────────────────────────── */

static void ensure_inotify_watch(struct app *app) {
    if (app->inotify_fd < 0 || app->inotify_wd >= 0)
        return;
    struct stat st;
    if (stat(app->state_dir, &st) == 0 && S_ISDIR(st.st_mode)) {
        app->inotify_wd = inotify_add_watch(
            app->inotify_fd, app->state_dir,
            IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE);
    }
}

static void sync_from_state(struct app *app) {
    bool rec = read_voxtype_recording(app);
    if (rec != app->ducked || (!rec && has_any_saved(app))) {
        apply_ducking(app, rec);
    }
}

static void on_inotify_io(void *data, int fd, uint32_t mask) {
    (void)mask;
    struct app *app = data;
    char buf[4096];
    while (read(fd, buf, sizeof(buf)) > 0) {
    }
    sync_from_state(app);
}

static void on_periodic_timer(void *data, uint64_t expirations) {
    (void)expirations;
    struct app *app = data;
    ensure_inotify_watch(app);
    if (!app->connected) {
        connect_pipewire(app);
        return;
    }
    sync_from_state(app);
}

static void on_listen_io(void *data, int fd, uint32_t mask) {
    (void)mask;
    struct app *app = data;
    for (;;) {
        int cfd = accept4(fd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (cfd < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK)
                break;
            break;
        }
        struct ucred cred;
        socklen_t clen = sizeof(cred);
        if (getsockopt(cfd, SOL_SOCKET, SO_PEERCRED, &cred, &clen) != 0 || cred.uid != getuid()) {
            close(cfd);
            continue;
        }
        char cmd = 0;
        ssize_t n = recv(cfd, &cmd, 1, 0);
        if (n <= 0) {
            close(cfd);
            continue;
        }
        if (cmd == 'P') {
            apply_ducking(app, true);
            reply_or_sync(app, cfd, '1', true);
        } else if (cmd == 'R') {
            apply_ducking(app, false);
            reply_or_sync(app, cfd, '0', true);
        } else if (cmd == 'S') {
            int n_sinks = 0, n_ready = 0;
            for (int i = 0; i < MAX_SINKS; i++) {
                if (app->sinks[i].used) {
                    n_sinks++;
                    if (app->sinks[i].has_volumes)
                        n_ready++;
                }
            }
            char resp[128];
            int rlen = snprintf(resp, sizeof(resp),
                                "connected=%d ducked=%d sinks=%d ready=%d\n",
                                app->connected ? 1 : 0, app->ducked ? 1 : 0, n_sinks, n_ready);
            ssize_t _ign = write(cfd, resp, (size_t)rlen);
            (void)_ign;
            close(cfd);
        } else {
            close(cfd);
        }
    }
}

static void on_signal(void *data, int signum) {
    (void)signum;
    struct app *app = data;
    app->stopping = true;
    flush_waiters(app, 0, true);
    if (app->connected && (app->ducked || has_any_saved(app))) {
        apply_ducking(app, false);
        /* Push queued restore commands out before disconnecting. */
        if (app->core) {
            pw_core_sync(app->core, PW_ID_CORE, 0);
            pw_loop_iterate(pw_main_loop_get_loop(app->loop), 100);
        }
    }
    write_ducked_flag(app, false);
    pw_main_loop_quit(app->loop);
}

static int setup_listen_socket(struct app *app) {
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return -1;
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    size_t slen = strlen(app->sock_name);
    if (slen >= sizeof(addr.sun_path) - 1) {
        close(fd);
        return -1;
    }
    addr.sun_path[0] = '\0'; /* abstract namespace */
    memcpy(addr.sun_path + 1, app->sock_name, slen);
    socklen_t addrlen = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + slen);
    if (bind(fd, (struct sockaddr *)&addr, addrlen) != 0) {
        fprintf(stderr, "voxtype-duckd: bind(@%s) failed: %s\n", app->sock_name, strerror(errno));
        close(fd);
        return -1;
    }
    if (listen(fd, 16) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

int main(int argc, char *argv[]) {
    pw_init(&argc, &argv);

    struct app app;
    memset(&app, 0, sizeof(app));
    app.inotify_fd = -1;
    app.inotify_wd = -1;
    app.listen_fd = -1;

    const char *runtime = getenv("XDG_RUNTIME_DIR");
    if (!runtime || !*runtime) {
        fprintf(stderr, "voxtype-duckd: XDG_RUNTIME_DIR not set\n");
        return 1;
    }
    const char *state_override = getenv("VOXTYPE_STATE_FILE");
    if (state_override && *state_override) {
        snprintf(app.state_path, sizeof(app.state_path), "%s", state_override);
        snprintf(app.state_dir, sizeof(app.state_dir), "%s", state_override);
        char *slash = strrchr(app.state_dir, '/');
        if (slash)
            *slash = '\0';
    } else {
        snprintf(app.state_dir, sizeof(app.state_dir), "%s/voxtype", runtime);
        snprintf(app.state_path, sizeof(app.state_path), "%s/voxtype/state", runtime);
    }

    snprintf(app.journal_dir, sizeof(app.journal_dir), "%s/voxtype-ducking", runtime);
    mkdir(app.journal_dir, 0700);
    snprintf(app.journal_path, sizeof(app.journal_path), "%s/levels.json", app.journal_dir);
    snprintf(app.ducked_path, sizeof(app.ducked_path), "%s/levels.ducked", app.journal_dir);

    const char *sock_override = getenv("VOXTYPE_DUCK_SOCK");
    if (sock_override && *sock_override)
        snprintf(app.sock_name, sizeof(app.sock_name), "%s", sock_override);
    else
        snprintf(app.sock_name, sizeof(app.sock_name), "voxtype-duck-%u", (unsigned)getuid());

    load_journal(&app);
    write_ducked_flag(&app, false);

    app.loop = pw_main_loop_new(NULL);
    if (!app.loop) {
        fprintf(stderr, "voxtype-duckd: pw_main_loop_new failed\n");
        return 1;
    }
    struct pw_loop *loop = pw_main_loop_get_loop(app.loop);
    app.context = pw_context_new(loop, NULL, 0);
    if (!app.context) {
        fprintf(stderr, "voxtype-duckd: pw_context_new failed\n");
        return 1;
    }

    app.listen_fd = setup_listen_socket(&app);
    if (app.listen_fd < 0)
        return 1;
    app.listen_src = pw_loop_add_io(loop, app.listen_fd, SPA_IO_IN, false, on_listen_io, &app);

    app.inotify_fd = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if (app.inotify_fd >= 0) {
        ensure_inotify_watch(&app);
        app.inotify_src = pw_loop_add_io(loop, app.inotify_fd, SPA_IO_IN, false, on_inotify_io, &app);
    }

    app.timer_src = pw_loop_add_timer(loop, on_periodic_timer, &app);
    struct timespec periodic = { .tv_sec = 2, .tv_nsec = 0 };
    pw_loop_update_timer(loop, app.timer_src, &periodic, &periodic, false);

    app.reconnect_src = pw_loop_add_timer(loop, on_reconnect_timer, &app);
    app.sigterm_src = pw_loop_add_signal(loop, SIGTERM, on_signal, &app);
    app.sigint_src = pw_loop_add_signal(loop, SIGINT, on_signal, &app);

    if (!connect_pipewire(&app))
        schedule_reconnect(&app, 500);

    pw_main_loop_run(app.loop);

    disconnect_pipewire(&app);
    if (app.listen_src) pw_loop_destroy_source(loop, app.listen_src);
    if (app.inotify_src) pw_loop_destroy_source(loop, app.inotify_src);
    if (app.timer_src) pw_loop_destroy_source(loop, app.timer_src);
    if (app.reconnect_src) pw_loop_destroy_source(loop, app.reconnect_src);
    if (app.sigterm_src) pw_loop_destroy_source(loop, app.sigterm_src);
    if (app.sigint_src) pw_loop_destroy_source(loop, app.sigint_src);
    if (app.listen_fd >= 0) close(app.listen_fd);
    if (app.inotify_fd >= 0) close(app.inotify_fd);
    pw_context_destroy(app.context);
    pw_main_loop_destroy(app.loop);
    pw_deinit();
    return 0;
}
