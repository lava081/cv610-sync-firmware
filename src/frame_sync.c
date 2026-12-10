/* SPDX-License-Identifier: MIT */
#include "camera.h"
#include <arpa/inet.h>
#include <string.h>

#define NS_PER_SECOND 1000000000ULL

const char *frame_phase_name(enum frame_phase_state state)
{
    static const char *names[] = {"OFF", "WAIT_CLOCK", "ACQUIRING",
                                  "LOCKED_ESTIMATED", "ACTUATOR_LIMIT", "FAULT", "WAIT_REFERENCE"};
    return (unsigned)state <= PHASE_WAIT_REFERENCE ? names[state] : "FAULT";
}

/* Split whole seconds before multiplying. utc_ns * fps would overflow at
 * present-day epoch values. Recompute every slot from the epoch: 30 fps uses
 * 33333333, 33333333, 33333334 ns intervals without cumulative rounding drift.
 */
int frame_grid_nearest(uint64_t utc_ns, unsigned fps, unsigned phase_us, struct frame_grid *g)
{
    uint64_t phase = (uint64_t)phase_us * 1000;
    if (!fps || fps > 30 || phase >= NS_PER_SECOND / fps || utc_ns < phase)
        return -1;
    uint64_t t = utc_ns - phase;
    uint64_t seconds = t / NS_PER_SECOND;
    uint64_t fraction = t % NS_PER_SECOND;
    uint64_t id = seconds * fps + (fraction * fps + NS_PER_SECOND / 2) / NS_PER_SECOND;
    if (id / fps > UINT64_MAX / NS_PER_SECOND)
        return -1;
    uint64_t base = (id / fps) * NS_PER_SECOND;
    uint64_t rem = (id % fps) * NS_PER_SECOND / fps;
    if (base > UINT64_MAX - rem || base + rem > UINT64_MAX - phase)
        return -1;
    g->id = id;
    g->target_ns = base + rem + phase;
    g->error_ns = utc_ns >= g->target_ns ? (int64_t)(utc_ns - g->target_ns) :
                                          -(int64_t)(g->target_ns - utc_ns);
    return 0;
}

void frame_servo_init(struct frame_servo *s, const struct cam_config *c)
{
    memset(s, 0, sizeof *s);
    s->state = !strcmp(c->frame_sync, "software") ? PHASE_WAIT_CLOCK :
               !strcmp(c->frame_sync, "external") ? PHASE_WAIT_REFERENCE : PHASE_OFF;
    s->external_reference = !strcmp(c->frame_sync, "external");
    s->fps = c->fps;
    s->phase_us = c->frame_phase_us;
    s->tolerance_us = c->frame_tolerance_us;
    s->rate = c->fps;
    frame_servo_set_exposure(s, c->exposure_us);
}

void frame_servo_set_exposure(struct frame_servo *s, unsigned exposure_us)
{
    s->max_rate = 1000000.0 / ((double)exposure_us + 500);
    if (s->max_rate > 30)
        s->max_rate = 30;
}

void frame_servo_clock(struct frame_servo *s, const struct clock_model *clock)
{
    if (s->state == PHASE_OFF)
        return;
    if (clock->state != LOCKED) {
        s->state = s->external_reference ? PHASE_WAIT_REFERENCE : PHASE_WAIT_CLOCK;
        s->good_frames = s->since_update = 0;
        s->have_sample = 0;
        s->integral_ns = 0;
    } else if (s->actuator_fault) {
        s->state = PHASE_FAULT;
    } else if (s->state == PHASE_WAIT_CLOCK || s->state == PHASE_WAIT_REFERENCE) {
        s->state = PHASE_ACQUIRING;
    }
}

int frame_servo_observe(struct frame_servo *s, uint64_t utc_ns, int correlated,
                        const struct clock_model *clock, struct frame_grid *grid)
{
    memset(grid, 0, sizeof *grid);
    frame_servo_clock(s, clock);
    if (s->state == PHASE_OFF)
        return 0;
    if (clock->state != LOCKED) {
        /* Restore nominal capture rate on loss of time, but never claim lock. */
        if (s->rate != s->fps) {
            s->rate = s->fps;
            s->updates++;
            return 1;
        }
        return 0;
    }
    if (s->actuator_fault)
        return 0;
    if (!correlated || !utc_ns || frame_grid_nearest(utc_ns, s->fps, s->phase_us, grid)) {
        s->state = PHASE_FAULT;
        s->good_frames = 0;
        s->have_sample = 0;
        return 0;
    }
    double period = (double)NS_PER_SECOND / s->fps;
    unsigned min_lines = (unsigned)(45000.0 / s->max_rate);
    if (min_lines * s->max_rate < 45000)
        min_lines++;
    int one_sided = min_lines * s->fps >= 45000;
    uint64_t tolerance = (uint64_t)s->tolerance_us * 1000;
    int contiguous = !s->have_sample ||
        (utc_ns > s->last_capture_ns && grid->id == s->last_id + 1);
    if (s->have_sample && (utc_ns <= s->last_capture_ns ||
        utc_ns - s->last_capture_ns > (uint64_t)(period * 3))) {
        s->integral_ns = 0;
        s->since_update = 0;
    }
    s->last_capture_ns = utc_ns;
    s->last_id = grid->id;
    s->have_sample = 1;
    int within = grid->error_ns <= (int64_t)tolerance && grid->error_ns >= -(int64_t)tolerance;
    if (within && contiguous) {
        if (s->good_frames < s->fps)
            s->good_frames++;
        s->state = s->good_frames >= s->fps ? PHASE_LOCKED : PHASE_ACQUIRING;
    } else {
        s->good_frames = 0;
        s->state = PHASE_ACQUIRING;
    }
    /* One VTS line accumulated for eight frames is about 178 us, already
     * larger than the default 50 us phase window. Observe each frame, with
     * low gains and a bounded integral; issue a request only if VTS changes.
     * This controls real capture, never PTS labels or packet pacing.
     */
    s->since_update = 0;
    double error = (double)grid->error_ns + (one_sided ? 10000 : 0);
    if (one_sided && grid->error_ns > (int64_t)tolerance) {
        /* The confirmed SC4336P mode is capped at 30 fps; exposure may also
         * remove acceleration headroom at a lower nominal rate. Acquire the
         * next grid cycle by slowing down, without exceeding either ceiling.
         */
        error -= period;
        s->integral_ns = 0;
        s->state = PHASE_LIMIT;
    } else {
        if (one_sided && (error > 200000 || error < -200000))
            s->integral_ns = 0;
        else
            s->integral_ns -= (double)grid->error_ns / 512;
        if (s->integral_ns > period / 200)
            s->integral_ns = period / 200;
        if (s->integral_ns < -period / 200)
            s->integral_ns = -period / 200;
    }
    double horizon = 6;
    if (one_sided && (error > 2000000 || error < -2000000))
        horizon = 16;
    else if (one_sided && (error > 200000 || error < -200000))
        horizon = 8;
    double correction = s->integral_ns - error / horizon;
    if (correction > period / 20)
        correction = period / 20;
    if (correction < -period / 20)
        correction = -period / 20;
    /* The confirmed SC4336P 4M30 mode uses 1500 lines at 30 fps.
     * The vendor callback floors VTS=45000/requested_fps. Quantize nearest
     * line, then request the interior of that bin to tolerate float rounding.
     * Requests whose VTS is unchanged cause no redundant ISP mode update.
     */
    const double line_ns = (double)NS_PER_SECOND / 45000;
    unsigned lines = (unsigned)((period + correction) / line_ns + 0.5);
    if (lines < min_lines) {
        lines = min_lines;
        s->integral_ns = 0;
        if (!within)
            s->state = PHASE_LIMIT;
    }
    double rate = 45000.0 / (lines + 0.25);
    if (rate > s->max_rate) {
        rate = s->max_rate;
        /* Prevent integral windup at the supported sensor ceiling. */
        s->integral_ns = 0;
        if (!within)
            s->state = PHASE_LIMIT;
    }
    if (rate < 2.5)
        rate = 2.5;
    double difference = rate - s->rate;
    if (difference < 0.000001 && difference > -0.000001)
        return 0;
    s->rate = rate;
    s->updates++;
    return 1;
}

void frame_servo_actuator_result(struct frame_servo *s, int result)
{
    if (result) {
        s->actuator_fault = 1;
        s->good_frames = 0;
        s->state = PHASE_FAULT;
    }
}

void idr_stagger_init(struct idr_stagger *st, const struct cam_config *c)
{
    memset(st, 0, sizeof *st);
    st->gop = c->gop;
    st->lead = 1;
    if (c->gop <= 1)
        return;
    struct in_addr addr;
    if (inet_pton(AF_INET, c->ip, &addr) == 1)
        st->offset = (unsigned)(ntohl(addr.s_addr) % c->gop);
}

int idr_stagger_observe(struct idr_stagger *st, uint64_t slot, int sync_valid, int is_idr)
{
    if (st->gop <= 1 || !sync_valid)
        return 0;
    if (is_idr) {
        if ((unsigned)(slot % st->gop) == st->offset) {
            st->aligned = 1;
            st->attempts = 0;
            st->pending_req_slot = 0;
            return 0;
        }
        st->aligned = 0;
        if (st->pending_req_slot && slot > st->pending_req_slot && slot - st->pending_req_slot <= 4) {
            st->lead = (unsigned)(slot - st->pending_req_slot);
            st->pending_req_slot = 0;
        }
    }
    if (!st->aligned && st->attempts < 4 && slot >= st->cooldown_slot &&
        (unsigned)((slot + st->lead) % st->gop) == st->offset) {
        st->pending_req_slot = slot;
        st->cooldown_slot = slot + st->gop;
        st->attempts++;
        return 1;
    }
    return 0;
}
