/* Test harness only. No installer, health response, or transaction is replaced.
 * Compile with a generated worker-fault-config.h. All uncertainty disables rejection.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <ctype.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

static int read_file(const char *path, char *buf, size_t size) {
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return 0;
    size_t used = 0;
    while (used < size - 1) {
        ssize_t n = read(fd, buf + used, size - 1 - used);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) { close(fd); return 0; }
        if (!n) { buf[used] = 0; close(fd); return 1; }
        used += (size_t)n;
    }
    close(fd);
    return 0; /* never interpret a truncated journal */
}

static const char *white(const char *p) {
    while (*p && isspace((unsigned char)*p)) ++p;
    return p;
}

static const char *string_end(const char *p) {
    if (*p++ != '"') return NULL;
    while (*p) {
        if (*p == '"') return p + 1;
        if ((unsigned char)*p < 32) return NULL;
        if (*p == '\\') {
            ++p;
            if (!*p) return NULL;
            if (*p == 'u') {
                for (int i = 0; i < 4; ++i) {
                    ++p;
                    if (!isxdigit((unsigned char)*p)) return NULL;
                }
            } else if (!strchr("\"\\/bfnrt", *p)) return NULL;
        }
        ++p;
    }
    return NULL;
}

/* Skip values, including nested objects containing their own "step" keys. */
static const char *value_end(const char *p, int depth) {
    p = white(p);
    if (depth > 64 || !*p) return NULL;
    if (*p == '"') return string_end(p);
    if (*p == '{' || *p == '[') {
        int object = *p == '{';
        char end = object ? '}' : ']';
        p = white(p + 1);
        if (*p == end) return p + 1;
        while (*p) {
            if (object) {
                p = string_end(p);
                if (!p || *white(p) != ':') return NULL;
                p = white(p) + 1;
            }
            p = value_end(p, depth + 1);
            if (!p) return NULL;
            p = white(p);
            if (*p == end) return p + 1;
            if (*p != ',') return NULL;
            p = white(p + 1);
        }
        return NULL;
    }
    if (!strncmp(p, "true", 4) || !strncmp(p, "null", 4)) return p + 4;
    if (!strncmp(p, "false", 5)) return p + 5;
    /* JSON number grammar; avoid locale-dependent strtod. */
    if (*p == '-') ++p;
    if (*p == '0') ++p;
    else {
        if (*p < '1' || *p > '9') return NULL;
        while (isdigit((unsigned char)*p)) ++p;
    }
    if (*p == '.') {
        ++p;
        if (!isdigit((unsigned char)*p)) return NULL;
        while (isdigit((unsigned char)*p)) ++p;
    }
    if (*p == 'e' || *p == 'E') {
        ++p;
        if (*p == '+' || *p == '-') ++p;
        if (!isdigit((unsigned char)*p)) return NULL;
        while (isdigit((unsigned char)*p)) ++p;
    }
    return p;
}

static int switched(const char *p) {
    int found = 0, matches = 0;
    p = white(p);
    if (*p++ != '{') return 0;
    p = white(p);
    while (*p && *p != '}') {
        const char *key = p, *end = string_end(p);
        if (!end || *white(end) != ':') return 0;
        const char *value = white(white(end) + 1);
        p = value_end(value, 0);
        if (!p) return 0;
        if (end - key == 6 && !memcmp(key, "\"step\"", 6)) {
            ++found;
            matches = p - value == 10 && !memcmp(value, "\"switched\"", 10);
        }
        p = white(p);
        if (*p == '}') break;
        if (*p++ != ',') return 0;
        p = white(p);
        if (*p == '}') return 0;
    }
    return *p == '}' && !*white(p + 1) && found == 1 && matches;
}

static int worker_operation(char operation[33]) {
    char group[8192];
    if (!read_file(FAULT_CGROUP, group, sizeof(group))) return 0;
    char *p = strstr(group, "/astrid-update-");
    if (!p) return 0;
    p += strlen("/astrid-update-");
    if (strlen(p) < 40) return 0;
    for (int i = 0; i < 32; ++i)
        if (!strchr("0123456789abcdef", p[i])) return 0;
    if (strncmp(p + 32, ".service", 8) ||
            (p[40] && p[40] != '\n' && p[40] != '/')) return 0;
    memcpy(operation, p, 32);
    operation[32] = 0;
    return 1;
}

int connect(int fd, const struct sockaddr *address, socklen_t length) {
    int (*real_connect)(int, const struct sockaddr *, socklen_t) = dlsym(RTLD_NEXT, "connect");
    if (!real_connect) { errno = ENOSYS; return -1; }
    int saved_errno = errno;
    if (address && length >= sizeof(struct sockaddr_in) && address->sa_family == AF_INET) {
        const struct sockaddr_in *ip = (const struct sockaddr_in *)address;
        struct timespec boot;
        int clock_ok = clock_gettime(CLOCK_BOOTTIME, &boot) == 0;
        if (clock_ok && boot.tv_sec < FAULT_EXPIRES && ntohl(ip->sin_addr.s_addr) == INADDR_LOOPBACK &&
                ntohs(ip->sin_port) == FAULT_PORT && access(FAULT_ARMED, F_OK) == 0) {
            char current[256], operation[33];
            if (worker_operation(operation) && read_file(FAULT_CURRENT, current, sizeof(current))) {
                current[strcspn(current, "\r\n")] = 0;
                if (*current && strcmp(current, FAULT_OLD) && strspn(current, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-") == strlen(current)) {
                    char *journal = malloc(1024 * 1024);
                    int reject = journal && read_file(FAULT_JOURNAL, journal, 1024 * 1024) && switched(journal);
                    free(journal);
                    if (reject) {
                        char line[512];
                        int n = snprintf(line, sizeof(line), "reject epoch=%lld boot=%lld pid=%ld operation=%s step=switched current=%s port=%d errno=ECONNREFUSED\n",
                                         (long long)time(NULL), (long long)boot.tv_sec, (long)getpid(), operation, current, FAULT_PORT);
                        int log = open(FAULT_LOG, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
                        /* No recorded witness means no injected failure. */
                        int witnessed = log >= 0 && n > 0 && (size_t)n < sizeof(line) && write(log, line, (size_t)n) == n;
                        if (log >= 0) close(log);
                        if (witnessed) { errno = ECONNREFUSED; return -1; }
                    }
                }
            }
        }
    }
    errno = saved_errno;
    return real_connect(fd, address, length);
}
