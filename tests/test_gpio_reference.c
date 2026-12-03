/* SPDX-License-Identifier: MIT
 * Pure observations and pipe-backed event records only. Never open a GPIO.
 */
#define _POSIX_C_SOURCE 200809L
#include "gpio_reference.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/gpio.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#define SECOND 1000000000ULL
#define BASE 1000000000ULL

static uint64_t edge_time(unsigned n, unsigned fps)
{
    return BASE + (uint64_t)n * SECOND / fps;
}

static void observe(struct gpio_reference_tracker *tracker, uint64_t timestamp)
{
    struct gpio_reference_sample sample;
    assert(!gpio_reference_tracker_observe(tracker, timestamp, &sample));
    assert(sample.monotonic_ns == timestamp); /* Do not replace the kernel value. */
    assert(sample.sequence == tracker->sample.sequence);
}

static void qualify(struct gpio_reference_tracker *tracker)
{
    assert(!gpio_reference_tracker_init(tracker, 30));
    for (unsigned n=0; n<3; n++) {
        observe(tracker, edge_time(n, 30));
        assert(tracker->sample.stable == (n == 2));
        assert(tracker->sample.stable_edges == n+1);
        assert(tracker->sample.generation == 1);
    }
}

static void test_observations(void)
{
    struct gpio_reference_tracker tracker;
    assert(gpio_reference_tracker_init(NULL,30) == -1 && errno == EINVAL);
    assert(gpio_reference_tracker_init(&tracker,0) == -1 && errno == EINVAL);
    assert(gpio_reference_tracker_init(&tracker,31) == -1 && errno == EINVAL);
    qualify(&tracker);
    assert(tracker.sample.status == GPIO_REFERENCE_TRACKING);
    assert(tracker.sample.period_ns >= 33333333 && tracker.sample.period_ns <= 33333334);
    uint64_t last = tracker.sample.monotonic_ns;
    struct gpio_reference_sample expired;
    gpio_reference_tracker_expire(&tracker,last+tracker.timeout_ns,&expired);
    assert(expired.stable && expired.generation == 1);
    gpio_reference_tracker_expire(&tracker,last+tracker.timeout_ns+1,&expired);
    assert(!expired.stable && expired.status == GPIO_REFERENCE_STALE && expired.generation == 2);
    assert(expired.monotonic_ns == last && expired.sequence == 3);
    gpio_reference_tracker_expire(&tracker,last+tracker.timeout_ns+1000,&expired);
    assert(expired.generation == 2); /* Polling a stale segment is not a new segment. */
    observe(&tracker,edge_time(5,30));
    assert(tracker.sample.status == GPIO_REFERENCE_MISSING_PULSE && tracker.sample.generation == 2);
    observe(&tracker,edge_time(6,30));assert(!tracker.sample.stable);
    observe(&tracker,edge_time(7,30));assert(tracker.sample.stable);
    assert(tracker.sample.sequence == 6); /* Six observed edges, not eight physical pulse slots. */

    qualify(&tracker);
    observe(&tracker,edge_time(5,30));
    assert(!tracker.sample.stable && tracker.sample.status == GPIO_REFERENCE_MISSING_PULSE);
    assert(tracker.sample.generation == 2 && tracker.sample.sequence == 4);

    qualify(&tracker);last=tracker.sample.monotonic_ns;
    observe(&tracker,last+1000);
    assert(!tracker.sample.stable && tracker.sample.status == GPIO_REFERENCE_TOO_FAST);
    assert(tracker.sample.generation == 2 && tracker.sample.period_ns == 0);
    observe(&tracker,last+1000+33333333);assert(!tracker.sample.stable);
    observe(&tracker,last+1000+66666666);assert(tracker.sample.stable);

    qualify(&tracker);last=tracker.sample.monotonic_ns;
    observe(&tracker,last+tracker.nominal_period_ns+tracker.tolerance_ns);
    assert(tracker.sample.stable);
    last=tracker.sample.monotonic_ns;
    observe(&tracker,last+tracker.nominal_period_ns-tracker.tolerance_ns);
    assert(tracker.sample.stable);
    last=tracker.sample.monotonic_ns;
    observe(&tracker,last+tracker.nominal_period_ns+tracker.tolerance_ns+1);
    assert(!tracker.sample.stable && tracker.sample.status == GPIO_REFERENCE_PERIOD_MISMATCH);
    assert(tracker.sample.generation == 2);

    qualify(&tracker);last=tracker.sample.monotonic_ns;
    observe(&tracker,last); /* Duplicate raw timestamp. */
    assert(!tracker.sample.stable && tracker.sample.status == GPIO_REFERENCE_INVALID_TIMESTAMP);
    assert(tracker.sample.generation == 2);
    observe(&tracker,last-1);assert(tracker.sample.generation == 3);
    qualify(&tracker);
    gpio_reference_tracker_expire(&tracker,tracker.sample.monotonic_ns-1,&expired);
    assert(!expired.stable && expired.status == GPIO_REFERENCE_INVALID_TIMESTAMP && expired.generation == 2);
    gpio_reference_tracker_expire(&tracker,tracker.sample.monotonic_ns-1,&expired);
    assert(expired.generation == 2);
    assert(!gpio_reference_tracker_init(&tracker,30));
    observe(&tracker,0);
    assert(!tracker.sample.stable && tracker.sample.status == GPIO_REFERENCE_INVALID_TIMESTAMP);

    for(unsigned fps=1; fps<=30; fps++) {
        assert(!gpio_reference_tracker_init(&tracker,fps));
        for(unsigned n=0;n<100;n++)observe(&tracker,edge_time(n,fps));
        assert(tracker.sample.stable && tracker.sample.sequence == 100);
    }
}

static void test_history(void)
{
    struct gpio_reference_tracker tracker;
    struct gpio_reference_match match;
    assert(!gpio_reference_tracker_init(&tracker,30));
    assert(!gpio_reference_tracker_nearest(&tracker,BASE,0,&match));
    for(unsigned n=0;n<100;n++)observe(&tracker,edge_time(n,30));
    assert(tracker.history_count == 100 && tracker.sample.sequence == 100);
    assert(gpio_reference_tracker_nearest(&tracker,edge_time(98,30)+2500,0,&match) == 1);
    assert(match.edge.sequence == 99 && match.edge.monotonic_ns == edge_time(98,30));
    assert(match.target_monotonic_ns == edge_time(98,30) && match.error_ns == 2500 && match.edge.stable);
    assert(gpio_reference_tracker_nearest(&tracker,edge_time(97,30)+991000,1000,&match) == 1);
    assert(match.edge.sequence == 98 && match.target_monotonic_ns == edge_time(97,30)+1000000);
    assert(match.error_ns == -9000 && match.edge.stable);
    assert(!gpio_reference_tracker_nearest(&tracker,edge_time(10,30),0,&match));
    assert(!gpio_reference_tracker_nearest(&tracker,UINT64_MAX,0,&match));
    assert(gpio_reference_tracker_nearest(&tracker,BASE,33334,&match) == -1 && errno == EINVAL);
    assert(gpio_reference_tracker_nearest(&tracker,BASE,0,NULL) == -1 && errno == EINVAL);

    gpio_reference_tracker_expire(&tracker,edge_time(99,30)+tracker.timeout_ns+1,NULL);
    assert(!gpio_reference_tracker_nearest(&tracker,edge_time(98,30),0,&match));
    observe(&tracker,edge_time(102,30));
    observe(&tracker,edge_time(103,30));
    observe(&tracker,edge_time(104,30));
    assert(tracker.sample.stable && tracker.sample.generation == 2);
    assert(gpio_reference_tracker_nearest(&tracker,edge_time(104,30),0,&match) == 1 && match.edge.stable);
    assert(match.edge.sequence == 103); /* History remains a local observation count. */
    assert(gpio_reference_tracker_nearest(&tracker,edge_time(102,30),0,&match) == 1 && !match.edge.stable);

    assert(!gpio_reference_tracker_init(&tracker,25));
    for(unsigned n=0;n<4;n++)observe(&tracker,edge_time(n,25));
    assert(gpio_reference_tracker_nearest(&tracker,edge_time(2,25)+20000000,0,&match) == 1);
    assert(match.edge.sequence == 3 && match.error_ns == 20000000); /* Tie: earlier edge. */

    assert(!gpio_reference_tracker_init(&tracker,30));
    uint64_t base = UINT64_MAX-100000000;
    for(unsigned n=0;n<4;n++)observe(&tracker,base+(uint64_t)n*33333333);
    assert(gpio_reference_tracker_nearest(&tracker,UINT64_MAX-1,0,&match) == 1 && match.edge.stable);
    assert(match.target_monotonic_ns == UINT64_MAX-1 && !match.error_ns);
    assert(!gpio_reference_tracker_nearest(&tracker,UINT64_MAX,1000,&match));
    gpio_reference_tracker_expire(&tracker,UINT64_MAX,NULL);assert(tracker.sample.stable);
    tracker.sample.sequence = UINT64_MAX;
    assert(gpio_reference_tracker_observe(&tracker,UINT64_MAX,NULL) == -1 && errno == EOVERFLOW);
    assert(tracker.exhausted && !tracker.sample.stable);
}

static void nonblocking_pipe(int fds[2])
{
    assert(!pipe(fds));
    int flags=fcntl(fds[0],F_GETFL);assert(flags>=0);
    assert(!fcntl(fds[0],F_SETFL,flags|O_NONBLOCK));
}

static void send_event(int fd,unsigned id,uint64_t timestamp)
{
    struct gpioevent_data event;
    memset(&event,0,sizeof event);event.id=id;event.timestamp=timestamp;
    assert(write(fd,&event,sizeof event) == sizeof event);
}

static void test_reads(void)
{
    struct gpio_reference_tracker tracker;
    struct gpio_reference_sample sample;
    int fds[2];
    assert(!gpio_reference_tracker_init(&tracker,30));
    nonblocking_pipe(fds);
    assert(!gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_RISING_EDGE,&sample));
    assert(!sample.sequence && sample.status == GPIO_REFERENCE_WAITING);
    for(unsigned n=0;n<3;n++)send_event(fds[1],GPIOEVENT_EVENT_RISING_EDGE,edge_time(n,30));
    assert(gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_RISING_EDGE,&sample) == 1);
    assert(sample.sequence == 3 && sample.stable && sample.monotonic_ns == edge_time(2,30));
    assert(!gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_RISING_EDGE,&sample));
    assert(sample.sequence == 3 && sample.stable); /* EAGAIN is not a pulse or a fault. */
    unsigned char short_record=0;
    assert(write(fds[1],&short_record,1) == 1);
    assert(gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_RISING_EDGE,&sample) == -1);
    assert(errno == EPROTO && !sample.stable && sample.error == EPROTO && sample.generation == 2);
    close(fds[1]);
    assert(gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_RISING_EDGE,&sample) == -1);
    assert(errno == EPIPE && sample.error == EPIPE && sample.generation == 2);
    close(fds[0]);

    assert(!gpio_reference_tracker_init(&tracker,30));nonblocking_pipe(fds);
    send_event(fds[1],GPIOEVENT_EVENT_FALLING_EDGE,BASE);
    assert(gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_RISING_EDGE,&sample) == -1);
    assert(errno == EPROTO && sample.status == GPIO_REFERENCE_IO_ERROR);
    close(fds[0]);close(fds[1]);

    assert(!gpio_reference_tracker_init(&tracker,30));nonblocking_pipe(fds);
    for(unsigned n=0;n<70;n++)send_event(fds[1],GPIOEVENT_EVENT_FALLING_EDGE,edge_time(n,30));
    assert(gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_FALLING_EDGE,&sample) == 1);
    assert(sample.sequence == 64); /* Bounded work even if a source floods the fd. */
    assert(gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_FALLING_EDGE,&sample) == 1);
    assert(sample.sequence == 70 && sample.monotonic_ns == edge_time(69,30));
    assert(!gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_FALLING_EDGE,&sample));
    close(fds[0]);close(fds[1]);

    assert(!gpio_reference_tracker_init(&tracker,30));assert(!pipe(fds));
    assert(gpio_reference_tracker_read(&tracker,fds[0],GPIOEVENT_EVENT_RISING_EDGE,&sample) == -1 && errno == EINVAL);
    close(fds[0]);close(fds[1]);
    assert(gpio_reference_tracker_read(&tracker,-1,GPIOEVENT_EVENT_RISING_EDGE,&sample) == -1 && errno == EBADF);
    assert(gpio_reference_tracker_read(&tracker,-1,99,&sample) == -1 && errno == EINVAL);
    /* Invalid board parameters fail before any device can be opened. */
    assert(!gpio_reference_open("/never-open",3,"rising",30) && errno == EINVAL);
    assert(!gpio_reference_open("/never-open",4,"both",30) && errno == EINVAL);
    assert(!gpio_reference_open("/never-open",4,"rising",0) && errno == EINVAL);
    gpio_reference_close(NULL);
}

int main(void)
{
    test_observations();test_history();test_reads();
    puts("PASS GPIO reference: raw edge timing, qualification, segment changes, delayed-frame history, timeout and nonblocking pipe transport (no GPIO operations)");
    return 0;
}
