/* SPDX-License-Identifier: MIT */
#ifndef CAMERA_WATCHDOG_HANDOFF_H
#define CAMERA_WATCHDOG_HANDOFF_H
#include <stddef.h>
struct watchdog_io;
struct watchdog_session { int fd, control; const struct watchdog_io *io; const char *device; };
/* IO seam permits policy tests without touching a host watchdog. */
struct watchdog_io {
    int (*open_device)(const char *path);
    int (*configure)(int fd);
    int (*disable)(int fd);
    int (*feed)(int fd);
    int (*close_fd)(int fd);
    void (*retry_delay)(void);
};
int watchdog_acquire(struct watchdog_session *, const char *device, const char *control,
                     const struct watchdog_io *);
int watchdog_feed(struct watchdog_session *);
int watchdog_finish(struct watchdog_session *, int clean);
extern const struct watchdog_io watchdog_system_io;
#endif
