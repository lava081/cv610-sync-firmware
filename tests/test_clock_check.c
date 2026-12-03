/* SPDX-License-Identifier: MIT
 * Scripted reads exist only in this test process; no system clock is changed.
 */
#define _POSIX_C_SOURCE 200809L
#include "clock_check.h"
#include <assert.h>
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

#define SECOND 1000000000ULL

struct read_event {
    clockid_t id;
    struct timespec value;
    int error;
};
static struct read_event events[16];
static unsigned event_count, event_index;

/* Override libc's public symbol only in this standalone unit-test executable.
 * Production clock_check.c continues to call the ordinary POSIX function.
 */
int clock_gettime(clockid_t id, struct timespec *value)
{
    assert(event_index < event_count);
    struct read_event event = events[event_index++];
    assert(event.id == id);
    if (event.error) {
        errno = event.error;
        return -1;
    }
    *value = event.value;
    return 0;
}

static void reset(void)
{
    event_count = event_index = 0;
}

static void add(clockid_t id, uint64_t ns)
{
    assert(event_count < sizeof events / sizeof events[0]);
    events[event_count++] = (struct read_event){id,
        {.tv_sec=(time_t)(ns / SECOND), .tv_nsec=(long)(ns % SECOND)}, 0};
}

static void pair(uint64_t a, uint64_t r, uint64_t b)
{
    add(CLOCK_MONOTONIC, a);
    add(CLOCK_REALTIME, r);
    add(CLOCK_MONOTONIC, b);
}

static void test_sampling(void)
{
    struct clock_sample sample = {7, 9};
    errno = 0;
    assert(clock_sample_now(NULL) == -1 && errno == EINVAL);
    reset();pair(100, 1700000000000000000ULL, 111);
    assert(!clock_sample_now(&sample));
    assert(sample.mono_ns == 105 && sample.real_ns == 1700000000000000000ULL);
    assert(event_index == 3);

    reset();pair(SECOND, 2*SECOND, SECOND+1000000);
    assert(!clock_sample_now(&sample) && sample.mono_ns == SECOND+500000);
    reset();
    pair(SECOND, 2*SECOND, SECOND+1000001); /* Retry a descheduled first read. */
    pair(3*SECOND, 4*SECOND, 3*SECOND+20);
    assert(!clock_sample_now(&sample));
    assert(event_index == 6 && sample.mono_ns == 3*SECOND+10 && sample.real_ns == 4*SECOND);

    struct clock_sample saved = sample;
    reset();
    for(unsigned i=0; i<3; i++)pair(SECOND, 2*SECOND, SECOND+1000001);
    errno = 0;
    assert(clock_sample_now(&sample) == -1 && errno == EAGAIN && event_index == 9);
    assert(sample.mono_ns == saved.mono_ns && sample.real_ns == saved.real_ns);

    reset();pair(100, 200, 99);
    errno = 0;
    assert(clock_sample_now(&sample) == -1 && errno == ERANGE && event_index == 3);
    assert(sample.mono_ns == saved.mono_ns && sample.real_ns == saved.real_ns);
    reset();add(CLOCK_MONOTONIC, 100);
    events[event_count++] = (struct read_event){CLOCK_REALTIME, {0,0}, EIO};
    errno = 0;
    assert(clock_sample_now(&sample) == -1 && errno == EIO && event_index == 2);
    assert(sample.mono_ns == saved.mono_ns && sample.real_ns == saved.real_ns);

    reset();pair(100, 200, 110);events[1].value.tv_nsec = -1;
    assert(clock_sample_now(&sample) == -1 && errno == ERANGE);
    reset();pair(100, 200, 110);events[1].value.tv_nsec = 1000000000L;
    assert(clock_sample_now(&sample) == -1 && errno == ERANGE);
    reset();pair(100, 200, 110);events[1].value.tv_sec = -1;
    assert(clock_sample_now(&sample) == -1 && errno == ERANGE);
    if (sizeof(time_t) >= 8) {
        reset();pair(UINT64_MAX-15, UINT64_MAX-3, UINT64_MAX);
        assert(!clock_sample_now(&sample));
        assert(sample.mono_ns == UINT64_MAX-8 && sample.real_ns == UINT64_MAX-3);
        saved = sample;
        reset();pair(100, 200, 110);
        events[1].value.tv_sec = (time_t)(UINT64_MAX / SECOND + 1);
        events[1].value.tv_nsec = 0;
        assert(clock_sample_now(&sample) == -1 && errno == ERANGE);
        assert(sample.mono_ns == saved.mono_ns && sample.real_ns == saved.real_ns);
        reset();pair(100, 200, 110);
        events[1].value.tv_sec = (time_t)(UINT64_MAX / SECOND);
        events[1].value.tv_nsec = (long)(UINT64_MAX % SECOND + 1);
        assert(clock_sample_now(&sample) == -1 && errno == ERANGE);
    }
}

static void test_steps(void)
{
    int64_t jump = 99;
    struct clock_sample zero = {0}, first = {10, 1700000000000000000ULL};
    assert(!clock_sample_step(NULL, &first, 1000, &jump) && !jump);
    assert(!clock_sample_step(&zero, &first, 1000, &jump) && !jump);
    errno = 0;
    assert(clock_sample_step(&first, NULL, 1000, &jump) == -1 && errno == EINVAL && !jump);

    struct clock_sample current = {first.mono_ns+100000000, first.real_ns+100000000};
    assert(!clock_sample_step(&first, &current, 0, &jump) && !jump);
    /* Large gaps caused by descheduling have equal elapsed durations, not steps. */
    current = (struct clock_sample){first.mono_ns+604800*SECOND, first.real_ns+604800*SECOND};
    assert(!clock_sample_step(&first, &current, 1000000, &jump) && !jump);
    current.real_ns += 300000; /* A small accumulated slew remains below the limit. */
    assert(!clock_sample_step(&first, &current, 1000000, &jump) && jump == 300000);
    current.real_ns -= 600000;
    assert(!clock_sample_step(&first, &current, 1000000, &jump) && jump == -300000);

    for(uint64_t period=33333333; period<=33333334; period++) {
        current = (struct clock_sample){first.mono_ns+100000000, first.real_ns+100000000+period};
        assert(clock_sample_step(&first, &current, 1000000, &jump) == 1 && jump == (int64_t)period);
        current.real_ns = first.real_ns+100000000-period;
        assert(clock_sample_step(&first, &current, 1000000, &jump) == 1 && jump == -(int64_t)period);
    }
    /* A backwards wall clock jump also includes elapsed monotonic time. */
    current = (struct clock_sample){first.mono_ns+10, first.real_ns-20};
    assert(clock_sample_step(&first, &current, 29, &jump) == 1 && jump == -30);
    assert(!clock_sample_step(&first, &current, 30, &jump) && jump == -30);
    assert(clock_sample_step(&first, &current, 29, NULL) == 1);
    current = (struct clock_sample){first.mono_ns-1, first.real_ns+10};
    assert(clock_sample_step(&first, &current, 1000000, &jump) == -1 && errno == ERANGE && !jump);

    struct clock_sample previous = {UINT64_MAX-1000, UINT64_MAX-500};
    current = (struct clock_sample){UINT64_MAX-100, UINT64_MAX};
    assert(!clock_sample_step(&previous, &current, 400, &jump) && jump == -400);
    assert(clock_sample_step(&previous, &current, 399, &jump) == 1 && jump == -400);
    previous = (struct clock_sample){1, 1};current = (struct clock_sample){1, UINT64_MAX};
    assert(clock_sample_step(&previous, &current, (uint64_t)INT64_MAX, &jump) == 1 && jump == INT64_MAX);
    assert(!clock_sample_step(&previous, &current, UINT64_MAX, &jump) && jump == INT64_MAX);
    previous = (struct clock_sample){1, UINT64_MAX};current = (struct clock_sample){UINT64_MAX, 0};
    assert(clock_sample_step(&previous, &current, UINT64_MAX, &jump) == 1 && jump == INT64_MIN);
    previous = (struct clock_sample){1, 1};current = (struct clock_sample){UINT64_MAX, 1};
    assert(clock_sample_step(&previous, &current, (uint64_t)INT64_MAX, &jump) == 1 && jump == INT64_MIN);
    /* Each delta may exceed INT64_MAX while their difference stays exact. */
    previous = (struct clock_sample){1, 1};
    current = (struct clock_sample){UINT64_MAX-1, UINT64_MAX};
    assert(clock_sample_step(&previous, &current, 0, &jump) == 1 && jump == 1);
    current = (struct clock_sample){UINT64_MAX, UINT64_MAX-1};
    assert(clock_sample_step(&previous, &current, 0, &jump) == 1 && jump == -1);
}

int main(void)
{
    test_sampling();test_steps();
    puts("PASS clock pairing: bounded midpoint reads, exact forward/backward frame-period steps, scheduling gaps and uint64-safe deltas");
    return 0;
}
