/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#define _XOPEN_SOURCE 700
#include "gpio_reference.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/gpio.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define SECOND 1000000000ULL
#define BOARD_GPIO_LABEL "11091000.gpio_chip"
#define BOARD_GPIO_LINE 4
#define READ_BUDGET 64

struct gpio_reference {
    int fd;
    unsigned event_id;
    struct gpio_reference_tracker tracker;
};

const char *gpio_reference_status_name(enum gpio_reference_status status)
{
    static const char *names[] = {"WAITING", "TRACKING", "TOO_FAST", "PERIOD_MISMATCH",
        "MISSING_PULSE", "STALE", "INVALID_TIMESTAMP", "IO_ERROR"};
    return (unsigned)status <= GPIO_REFERENCE_IO_ERROR ? names[status] : "IO_ERROR";
}

static void snapshot(const struct gpio_reference_tracker *tracker, struct gpio_reference_sample *out)
{
    if (out)
        *out = tracker->sample;
}

static void invalidate(struct gpio_reference_tracker *tracker,
                       enum gpio_reference_status status, int error, int next_generation)
{
    struct gpio_reference_sample *s = &tracker->sample;
    if (next_generation) {
        if (s->generation == UINT64_MAX) {
            tracker->exhausted = 1;
            status = GPIO_REFERENCE_IO_ERROR;
            error = EOVERFLOW;
        } else {
            s->generation++;
        }
    }
    s->stable = 0;
    s->stable_edges = 0;
    s->period_ns = 0;
    s->status = status;
    s->error = error;
}

static void remember(struct gpio_reference_tracker *tracker)
{
    tracker->history[tracker->history_count % GPIO_REFERENCE_HISTORY] = tracker->sample;
    tracker->history_count++;
}

int gpio_reference_tracker_init(struct gpio_reference_tracker *tracker, unsigned fps)
{
    if (!tracker || !fps || fps > 30) {
        errno = EINVAL;
        return -1;
    }
    memset(tracker, 0, sizeof *tracker);
    tracker->nominal_period_ns = SECOND / fps;
    tracker->tolerance_ns = (tracker->nominal_period_ns + 99) / 100;
    if (tracker->tolerance_ns < 50000)
        tracker->tolerance_ns = 50000;
    tracker->timeout_ns = tracker->nominal_period_ns + tracker->nominal_period_ns / 2;
    tracker->sample.generation = 1;
    tracker->sample.status = GPIO_REFERENCE_WAITING;
    return 0;
}

int gpio_reference_tracker_observe(struct gpio_reference_tracker *tracker, uint64_t kernel_edge_ns,
                                   struct gpio_reference_sample *out)
{
    if (!tracker || !tracker->nominal_period_ns) {
        errno = EINVAL;
        return -1;
    }
    if (tracker->exhausted || tracker->sample.sequence == UINT64_MAX) {
        tracker->exhausted = 1;
        invalidate(tracker, GPIO_REFERENCE_IO_ERROR, EOVERFLOW, 0);
        snapshot(tracker, out);
        errno = EOVERFLOW;
        return -1;
    }
    struct gpio_reference_sample *s = &tracker->sample;
    uint64_t previous = s->monotonic_ns;
    enum gpio_reference_status previous_status = s->status;
    s->sequence++;
    s->monotonic_ns = kernel_edge_ns;
    s->interval_ns = previous && kernel_edge_ns > previous ? kernel_edge_ns - previous : 0;
    s->error = 0;
    if (!kernel_edge_ns || (previous && kernel_edge_ns <= previous)) {
        invalidate(tracker, GPIO_REFERENCE_INVALID_TIMESTAMP, 0, 1);
    } else if (!previous) {
        s->stable = 0;
        s->stable_edges = 1;
        s->period_ns = 0;
        s->status = GPIO_REFERENCE_WAITING;
    } else if (s->interval_ns < tracker->nominal_period_ns - tracker->tolerance_ns) {
        invalidate(tracker, GPIO_REFERENCE_TOO_FAST, 0, 1);
        s->stable_edges = 1;
    } else if (s->interval_ns > tracker->nominal_period_ns + tracker->tolerance_ns) {
        enum gpio_reference_status status = s->interval_ns >= tracker->timeout_ns ?
            GPIO_REFERENCE_MISSING_PULSE : GPIO_REFERENCE_PERIOD_MISMATCH;
        /* Expiry already opened the new segment for this missing-pulse gap. */
        invalidate(tracker, status, 0, previous_status != GPIO_REFERENCE_STALE);
        s->stable_edges = 1;
    } else {
        if (!s->period_ns)
            s->period_ns = s->interval_ns;
        else if (s->interval_ns >= s->period_ns)
            s->period_ns += (s->interval_ns - s->period_ns) / 4;
        else
            s->period_ns -= (s->period_ns - s->interval_ns) / 4;
        if (s->stable_edges < 3)
            s->stable_edges++;
        s->stable = s->stable_edges >= 3;
        s->status = s->stable ? GPIO_REFERENCE_TRACKING : GPIO_REFERENCE_WAITING;
    }
    remember(tracker);
    snapshot(tracker, out);
    return 0;
}

void gpio_reference_tracker_expire(struct gpio_reference_tracker *tracker, uint64_t now_ns,
                                  struct gpio_reference_sample *out)
{
    if (!tracker || !tracker->nominal_period_ns)
        return;
    struct gpio_reference_sample *s = &tracker->sample;
    if (s->monotonic_ns) {
        if (now_ns < s->monotonic_ns) {
            invalidate(tracker, GPIO_REFERENCE_INVALID_TIMESTAMP, 0,
                       s->status != GPIO_REFERENCE_INVALID_TIMESTAMP);
        } else if (now_ns - s->monotonic_ns > tracker->timeout_ns) {
            invalidate(tracker, GPIO_REFERENCE_STALE, 0, s->status != GPIO_REFERENCE_STALE);
        }
    }
    snapshot(tracker, out);
}

static int io_failure(struct gpio_reference_tracker *tracker, int error, struct gpio_reference_sample *out)
{
    invalidate(tracker, GPIO_REFERENCE_IO_ERROR, error, tracker->sample.status != GPIO_REFERENCE_IO_ERROR);
    snapshot(tracker, out);
    errno = error;
    return -1;
}

int gpio_reference_tracker_read(struct gpio_reference_tracker *tracker, int fd, unsigned expected_event_id,
                                struct gpio_reference_sample *out)
{
    if (!tracker || !tracker->nominal_period_ns ||
        (expected_event_id != GPIOEVENT_EVENT_RISING_EDGE && expected_event_id != GPIOEVENT_EVENT_FALLING_EDGE)) {
        errno = EINVAL;
        return -1;
    }
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0)
        return io_failure(tracker, errno, out);
    if (!(flags & O_NONBLOCK))
        return io_failure(tracker, EINVAL, out);
    int observed = 0;
    for (unsigned attempt = 0; attempt < READ_BUDGET; attempt++) {
        struct gpioevent_data event;
        ssize_t n = read(fd, &event, sizeof event);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK)
                break;
            return io_failure(tracker, errno, out);
        }
        if (n != sizeof event)
            return io_failure(tracker, n ? EPROTO : EPIPE, out);
        if (event.id != expected_event_id)
            return io_failure(tracker, EPROTO, out);
        if (gpio_reference_tracker_observe(tracker, event.timestamp, NULL)) {
            snapshot(tracker, out);
            return -1;
        }
        observed = 1;
    }
    snapshot(tracker, out);
    return observed;
}

int gpio_reference_tracker_nearest(const struct gpio_reference_tracker *tracker, uint64_t capture_mono_ns,
                                   unsigned phase_us, struct gpio_reference_match *match)
{
    if (!tracker || !tracker->nominal_period_ns || !match ||
        (uint64_t)phase_us * 1000 >= tracker->nominal_period_ns) {
        errno = EINVAL;
        return -1;
    }
    memset(match, 0, sizeof *match);
    uint64_t phase = (uint64_t)phase_us * 1000;
    uint64_t first = tracker->history_count > GPIO_REFERENCE_HISTORY ?
        tracker->history_count - GPIO_REFERENCE_HISTORY : 0;
    uint64_t best = UINT64_MAX;
    uint64_t allowed = tracker->nominal_period_ns / 2 + tracker->tolerance_ns;
    int found = 0;
    for (uint64_t i = first; i < tracker->history_count; i++) {
        const struct gpio_reference_sample *s = &tracker->history[i % GPIO_REFERENCE_HISTORY];
        if (s->generation != tracker->sample.generation || !s->monotonic_ns ||
            s->monotonic_ns > UINT64_MAX - phase)
            continue;
        uint64_t target = s->monotonic_ns + phase;
        uint64_t distance = capture_mono_ns >= target ? capture_mono_ns - target : target - capture_mono_ns;
        if (distance > allowed || distance >= best)
            continue;
        match->edge = *s;
        match->edge.stable = s->stable && tracker->sample.stable && !tracker->exhausted;
        match->target_monotonic_ns = target;
        match->error_ns = capture_mono_ns >= target ? (int64_t)distance : -(int64_t)distance;
        best = distance;
        found = 1;
    }
    return found;
}

static int write_sysfs(const char *path, const char *text)
{
    int fd = open(path, O_WRONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0)
        return -1;
    size_t size = strlen(text);
    ssize_t n = -1;
    for (unsigned attempt = 0; attempt < 3; attempt++) {
        n = write(fd, text, size);
        if (n >= 0 || errno != EINTR)
            break;
    }
    int saved = n < 0 ? errno : n != (ssize_t)size ? EIO : 0;
    if (close(fd) && !saved)
        saved = errno;
    if (saved) {
        errno = saved;
        return -1;
    }
    return 0;
}

static int release_factory_sysfs(int chip_fd, const struct gpiochip_info *chip)
{
    struct gpioline_info line = {.line_offset = BOARD_GPIO_LINE};
    if (ioctl(chip_fd, GPIO_GET_LINEINFO_IOCTL, &line))
        return -1;
    if (!(line.flags & GPIOLINE_FLAG_KERNEL)) {
        if (line.consumer[0]) {
            errno = EBUSY;
            return -1;
        }
        return 0;
    }
    if (strncmp(line.consumer, "sysfs", sizeof line.consumer)) {
        errno = EBUSY;
        return -1;
    }
    /* Global GPIO numbers can change if a kernel's probe order changes. The
     * existing gpio12 link must map to this exact controller and chip name.
     * Do not unexport somebody else's global line just because it is #12.
     */
    char resolved[PATH_MAX], suffix[96];
    if (!realpath("/sys/class/gpio/gpio12", resolved))
        return -1;
    int length = snprintf(suffix, sizeof suffix, "/%s/gpio/gpio12", chip->name);
    size_t size = strlen(resolved);
    if (length <= 0 || length >= (int)sizeof suffix || size < (size_t)length ||
        !strstr(resolved, "/" BOARD_GPIO_LABEL "/") ||
        strcmp(resolved + size - (size_t)length, suffix)) {
        errno = ENODEV;
        return -1;
    }
    /* Disconnect the factory output BEFORE releasing sysfs ownership. If the
     * event request later fails, the line still stays input; never restore OUT.
     */
    if (write_sysfs("/sys/class/gpio/gpio12/direction", "in\n"))
        return -1;
    return write_sysfs("/sys/class/gpio/unexport", "12\n");
}

struct gpio_reference *gpio_reference_open(const char *chip, unsigned line, const char *edge, unsigned fps)
{
    if (!chip || line != BOARD_GPIO_LINE || !edge ||
        (strcmp(edge, "rising") && strcmp(edge, "falling"))) {
        errno = EINVAL;
        return NULL;
    }
    struct gpio_reference *reference = calloc(1, sizeof *reference);
    if (!reference)
        return NULL;
    reference->fd = -1;
    if (gpio_reference_tracker_init(&reference->tracker, fps))
        goto fail;
    int chip_fd = open(chip, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (chip_fd < 0)
        goto fail;
    struct stat st;
    struct gpiochip_info info;
    memset(&info, 0, sizeof info);
    if (fstat(chip_fd, &st))
        goto fail_chip;
    if (!S_ISCHR(st.st_mode)) {
        errno = ENOTTY;
        goto fail_chip;
    }
    if (ioctl(chip_fd, GPIO_GET_CHIPINFO_IOCTL, &info))
        goto fail_chip;
    if (!memchr(info.name, 0, sizeof info.name) ||
        strncmp(info.label, BOARD_GPIO_LABEL, sizeof info.label) || info.lines != 8) {
        errno = ENODEV;
        goto fail_chip;
    }
    if (release_factory_sysfs(chip_fd, &info))
        goto fail_chip;
    struct gpioevent_request request;
    memset(&request, 0, sizeof request);
    request.lineoffset = BOARD_GPIO_LINE;
    request.handleflags = GPIOHANDLE_REQUEST_INPUT;
    request.eventflags = !strcmp(edge, "rising") ? GPIOEVENT_REQUEST_RISING_EDGE : GPIOEVENT_REQUEST_FALLING_EDGE;
    strcpy(request.consumer_label, "camera-gpio-reference");
    if (ioctl(chip_fd, GPIO_GET_LINEEVENT_IOCTL, &request))
        goto fail_chip;
    reference->fd = request.fd;
    reference->event_id = !strcmp(edge, "rising") ? GPIOEVENT_EVENT_RISING_EDGE : GPIOEVENT_EVENT_FALLING_EDGE;
    int flags = fcntl(reference->fd, F_GETFL);
    if (flags < 0 || fcntl(reference->fd, F_SETFL, flags | O_NONBLOCK))
        goto fail_chip;
    close(chip_fd);
    return reference;

fail_chip: {
        int saved = errno;
        close(chip_fd);
        errno = saved;
    }
fail: {
        int saved = errno;
        gpio_reference_close(reference);
        errno = saved;
        return NULL;
    }
}

static int monotonic_now(uint64_t *now)
{
    struct timespec time;
    if (clock_gettime(CLOCK_MONOTONIC, &time))
        return -1;
    if (time.tv_sec < 0 || time.tv_nsec < 0 || time.tv_nsec >= 1000000000L ||
        (uint64_t)time.tv_sec > UINT64_MAX / SECOND ||
        (uint64_t)time.tv_nsec > UINT64_MAX - (uint64_t)time.tv_sec * SECOND) {
        errno = ERANGE;
        return -1;
    }
    *now = (uint64_t)time.tv_sec * SECOND + (uint64_t)time.tv_nsec;
    return 0;
}

int gpio_reference_poll(struct gpio_reference *reference, struct gpio_reference_sample *sample)
{
    if (!reference || !sample) {
        errno = EINVAL;
        return -1;
    }
    int result = gpio_reference_tracker_read(&reference->tracker, reference->fd, reference->event_id, sample);
    if (result < 0)
        return -1;
    uint64_t now;
    if (monotonic_now(&now))
        return io_failure(&reference->tracker, errno, sample);
    gpio_reference_tracker_expire(&reference->tracker, now, sample);
    return result;
}

int gpio_reference_nearest(const struct gpio_reference *reference, uint64_t capture_mono_ns,
                           unsigned phase_us, struct gpio_reference_match *match)
{
    if (!reference) {
        errno = EINVAL;
        return -1;
    }
    return gpio_reference_tracker_nearest(&reference->tracker, capture_mono_ns, phase_us, match);
}

void gpio_reference_close(struct gpio_reference *reference)
{
    if (reference) {
        if (reference->fd >= 0)
            close(reference->fd);
        free(reference);
    }
}
