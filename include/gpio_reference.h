/* SPDX-License-Identifier: MIT */
#ifndef GPIO_REFERENCE_H
#define GPIO_REFERENCE_H

#include <stdint.h>

#define GPIO_REFERENCE_HISTORY 64

enum gpio_reference_status {
    GPIO_REFERENCE_WAITING,
    GPIO_REFERENCE_TRACKING,
    GPIO_REFERENCE_TOO_FAST,
    GPIO_REFERENCE_PERIOD_MISMATCH,
    GPIO_REFERENCE_MISSING_PULSE,
    GPIO_REFERENCE_STALE,
    GPIO_REFERENCE_INVALID_TIMESTAMP,
    GPIO_REFERENCE_IO_ERROR
};

struct gpio_reference_sample {
    /* Local observations, not a count recovered from an external pulse source. */
    uint64_t sequence, generation;
    /* CLOCK_MONOTONIC software IRQ timestamp, not physical pad-edge capture. */
    uint64_t monotonic_ns; /* Raw kernel value, never the userspace read() time. */
    uint64_t period_ns, interval_ns;
    unsigned stable_edges;
    int stable, error;
    enum gpio_reference_status status;
};

struct gpio_reference_match {
    struct gpio_reference_sample edge;
    uint64_t target_monotonic_ns;
    int64_t error_ns;
};

/* Transport-independent state, also used by deterministic tests. */
struct gpio_reference_tracker {
    struct gpio_reference_sample sample;
    struct gpio_reference_sample history[GPIO_REFERENCE_HISTORY];
    uint64_t nominal_period_ns, tolerance_ns, timeout_ns, history_count;
    int exhausted;
};

const char *gpio_reference_status_name(enum gpio_reference_status status);
int gpio_reference_tracker_init(struct gpio_reference_tracker *tracker, unsigned fps);
/* Three edges/two intervals qualify. The interval tolerance is 1% of the
 * configured period (minimum 50 us); this is not a capture-accuracy bound.
 */
int gpio_reference_tracker_observe(struct gpio_reference_tracker *tracker, uint64_t kernel_edge_ns,
                                   struct gpio_reference_sample *sample);
void gpio_reference_tracker_expire(struct gpio_reference_tracker *tracker, uint64_t now_ns,
                                  struct gpio_reference_sample *sample);
/* Read a NONBLOCK fd carrying Linux GPIO v1 event records. Returns 1 if any
 * event was observed, 0 for no event, -1 for an I/O/protocol error. It never
 * substitutes reception time for an event timestamp or configures a GPIO.
 */
int gpio_reference_tracker_read(struct gpio_reference_tracker *tracker, int fd, unsigned expected_event_id,
                                struct gpio_reference_sample *sample);
int gpio_reference_tracker_nearest(const struct gpio_reference_tracker *tracker, uint64_t capture_mono_ns,
                                   unsigned phase_us, struct gpio_reference_match *match);

struct gpio_reference;
/* This board adapter accepts only controller 11091000.gpio_chip / line 4.
 * The factory's known sysfs GPIO12 owner may be handed over after first
 * setting direction=input. Other consumers are never released or overridden.
 */
struct gpio_reference *gpio_reference_open(const char *chip, unsigned line, const char *edge, unsigned fps);
int gpio_reference_poll(struct gpio_reference *reference, struct gpio_reference_sample *sample);
int gpio_reference_nearest(const struct gpio_reference *reference, uint64_t capture_mono_ns,
                           unsigned phase_us, struct gpio_reference_match *match);
/* Closing the input event handle does not restore factory output mode. */
void gpio_reference_close(struct gpio_reference *reference);

#endif
