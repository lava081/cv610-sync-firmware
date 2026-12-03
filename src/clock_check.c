/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include "clock_check.h"
#include <errno.h>
#include <stddef.h>
#include <time.h>

#define NS_PER_SECOND 1000000000ULL
#define SAMPLE_SPAN_LIMIT_NS 1000000ULL
#define SAMPLE_ATTEMPTS 3

static int timespec_ns(const struct timespec *time, uint64_t *ns)
{
    if (time->tv_sec < 0 || time->tv_nsec < 0 || time->tv_nsec >= 1000000000L) {
        errno = ERANGE;
        return -1;
    }
    uint64_t seconds = (uint64_t)time->tv_sec;
    if (seconds > UINT64_MAX / NS_PER_SECOND) {
        errno = ERANGE;
        return -1;
    }
    uint64_t whole = seconds * NS_PER_SECOND;
    if ((uint64_t)time->tv_nsec > UINT64_MAX - whole) {
        errno = ERANGE;
        return -1;
    }
    *ns = whole + (uint64_t)time->tv_nsec;
    return 0;
}

int clock_sample_now(struct clock_sample *sample)
{
    if (!sample) {
        errno = EINVAL;
        return -1;
    }
    for (unsigned attempt = 0; attempt < SAMPLE_ATTEMPTS; attempt++) {
        struct timespec before, real, after;
        uint64_t a, r, b;
        if (clock_gettime(CLOCK_MONOTONIC, &before) ||
            clock_gettime(CLOCK_REALTIME, &real) ||
            clock_gettime(CLOCK_MONOTONIC, &after))
            return -1;
        if (timespec_ns(&before, &a) || timespec_ns(&real, &r) || timespec_ns(&after, &b))
            return -1;
        if (b < a) {
            errno = ERANGE;
            return -1;
        }
        uint64_t span = b - a;
        if (span > SAMPLE_SPAN_LIMIT_NS)
            continue;
        *sample = (struct clock_sample){.mono_ns = a + span / 2, .real_ns = r};
        return 0;
    }
    errno = EAGAIN;
    return -1;
}

static int64_t signed_saturated(uint64_t magnitude, int negative)
{
    if (!negative)
        return magnitude > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)magnitude;
    if (magnitude >= (uint64_t)INT64_MAX + 1)
        return INT64_MIN;
    return -(int64_t)magnitude;
}

int clock_sample_step(const struct clock_sample *previous,
                      const struct clock_sample *current,
                      uint64_t limit_ns, int64_t *jump_ns)
{
    if (jump_ns)
        *jump_ns = 0;
    if (!current) {
        errno = EINVAL;
        return -1;
    }
    if (!previous || (!previous->mono_ns && !previous->real_ns))
        return 0;
    if (current->mono_ns < previous->mono_ns) {
        errno = ERANGE;
        return -1;
    }
    uint64_t mono_elapsed = current->mono_ns - previous->mono_ns;
    uint64_t magnitude;
    int negative;
    if (current->real_ns >= previous->real_ns) {
        uint64_t real_elapsed = current->real_ns - previous->real_ns;
        negative = real_elapsed < mono_elapsed;
        magnitude = negative ? mono_elapsed - real_elapsed : real_elapsed - mono_elapsed;
    } else {
        uint64_t real_backwards = previous->real_ns - current->real_ns;
        negative = 1;
        /* Both terms are negative in the true jump. If their magnitude exceeds
         * UINT64_MAX it also exceeds every possible uint64_t threshold.
         */
        if (real_backwards > UINT64_MAX - mono_elapsed) {
            if (jump_ns)
                *jump_ns = INT64_MIN;
            return 1;
        }
        magnitude = real_backwards + mono_elapsed;
    }
    if (jump_ns)
        *jump_ns = signed_saturated(magnitude, negative);
    return magnitude > limit_ns;
}
