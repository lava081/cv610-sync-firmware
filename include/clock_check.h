/* SPDX-License-Identifier: MIT */
#ifndef CLOCK_CHECK_H
#define CLOCK_CHECK_H

#include <stdint.h>

struct clock_sample {
    uint64_t mono_ns;
    uint64_t real_ns;
};

/* Pair REALTIME with the midpoint of two MONOTONIC reads. A read span above
 * 1 ms is retried at most three times. Return 0 on success, -1 on failure;
 * on failure the caller's sample is unchanged and errno describes the cause.
 */
int clock_sample_now(struct clock_sample *sample);

/* Compare elapsed REALTIME against elapsed MONOTONIC, independently of the
 * elapsed scheduling interval. previous==NULL or an all-zero previous sample
 * allows the first observation. Return 1 if abs(jump)>limit_ns, 0 otherwise,
 * or -1 for invalid input / a backwards MONOTONIC observation.
 * jump_ns may be NULL; otherwise it receives the signed jump, saturated to
 * INT64_MIN/MAX if necessary. Threshold comparison itself does not saturate.
 * This function never sets or disciplines either clock.
 */
int clock_sample_step(const struct clock_sample *previous,
                      const struct clock_sample *current,
                      uint64_t limit_ns, int64_t *jump_ns);

#endif
