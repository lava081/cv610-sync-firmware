/* SPDX-License-Identifier: MIT
 * Deterministic capture-clock models, not measurements of sensor exposure or
 * software PTP accuracy. The sensor model quantizes VTS and delays actuation.
 */
#include "camera.h"
#include <assert.h>
#include <inttypes.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define SECOND 1000000000ULL
#define EPOCH 1700000000000000000ULL
#define TAIL 1000
#define RUN_FRAMES 6000

struct observation {
    uint64_t id, target, observed;
    enum frame_phase_state state;
    int64_t error;
};
struct result {
    struct observation tail[TAIL];
    unsigned locked_tail, limits, updates;
    uint64_t maximum_tail_error;
};

static struct cam_config config(unsigned fps)
{
    struct cam_config c = {.fps=fps, .frame_tolerance_us=50};
    strcpy(c.frame_sync, "software");
    return c;
}

static uint64_t slot(uint64_t id, unsigned fps, unsigned phase_us)
{
    return id / fps * SECOND + id % fps * SECOND / fps + phase_us * 1000ULL;
}

static void test_grid(void)
{
    for (unsigned fps=1; fps<=30; fps++) {
        unsigned phase=123;
        uint64_t base=1700000000ULL*fps;
        for (unsigned i=0; i<10000; i++) {
            uint64_t id=base+i, target=slot(id,fps,phase);
            struct frame_grid g;
            assert(!frame_grid_nearest(target,fps,phase,&g));
            assert(g.id==id && g.target_ns==target && g.error_ns==0);
            assert(!frame_grid_nearest(target+17,fps,phase,&g));
            assert(g.id==id && g.target_ns==target && g.error_ns==17);
            assert(!frame_grid_nearest(target-17,fps,phase,&g));
            assert(g.id==id && g.target_ns==target && g.error_ns== -17);
            if (i>=fps)
                assert(target-slot(id-fps,fps,phase)==SECOND);
        }
    }
    struct frame_grid g;
    assert(!frame_grid_nearest(EPOCH+33333333,30,0,&g));
    assert(g.target_ns==EPOCH+33333333);
    assert(!frame_grid_nearest(EPOCH+66666666,30,0,&g));
    assert(g.target_ns==EPOCH+66666666);
    assert(!frame_grid_nearest(EPOCH+SECOND,30,0,&g));
    assert(g.target_ns==EPOCH+SECOND);
    assert(frame_grid_nearest(0,0,0,&g));
    assert(frame_grid_nearest(0,31,0,&g));
    assert(frame_grid_nearest(122999,30,123,&g));
    assert(frame_grid_nearest(EPOCH,30,33334,&g));
    /* Nearest whole-second target would overflow; do not wrap into epoch 0. */
    assert(frame_grid_nearest(UINT64_MAX,1,0,&g));
    assert(!frame_grid_nearest(UINT64_MAX,30,0,&g));
    assert(g.target_ns>UINT64_MAX-SECOND);
}

static void test_state_contract(void)
{
    struct cam_config c=config(25);
    struct frame_servo s;
    struct clock_model clock={.state=LOCKED,.uncertainty=100};
    struct frame_grid g;
    frame_servo_init(&s,&c);
    assert(s.state==PHASE_WAIT_CLOCK);
    for (unsigned n=0;n<25;n++) {
        frame_servo_observe(&s,EPOCH+n*40000000ULL,1,&clock,&g);
        assert(s.state==(n==24?PHASE_LOCKED:PHASE_ACQUIRING));
    }
    /* A skipped frame cannot preserve an uninterrupted lock qualification. */
    frame_servo_observe(&s,EPOCH+26*40000000ULL,1,&clock,&g);
    assert(s.state!=PHASE_LOCKED && !s.good_frames);
    for(unsigned n=27;n<51;n++) {
        frame_servo_observe(&s,EPOCH+n*40000000ULL,1,&clock,&g);
        assert(s.state!=PHASE_LOCKED);
    }
    frame_servo_observe(&s,EPOCH+51*40000000ULL,1,&clock,&g);
    assert(s.state==PHASE_LOCKED);
    /* An exact-second wall-clock jump leaves phase zero but changes the slot. */
    frame_servo_observe(&s,EPOCH+3*SECOND+80000000ULL,1,&clock,&g);
    assert(s.state!=PHASE_LOCKED && !s.good_frames);
    frame_servo_observe(&s,EPOCH+2*SECOND,1,&clock,&g);
    assert(s.state!=PHASE_LOCKED && !s.good_frames);
    frame_servo_observe(&s,EPOCH+2*SECOND+40000000ULL,0,&clock,&g);
    assert(s.state==PHASE_FAULT && !s.good_frames && !s.have_sample);
    for (unsigned n=0;n<25;n++)
        frame_servo_observe(&s,EPOCH+4*SECOND+n*40000000ULL,1,&clock,&g);
    assert(s.state==PHASE_LOCKED);
    for(enum sync_state state=UNSYNCED;state<=FAULT;state++) {
        if(state==LOCKED)continue;
        clock.state=state;
        frame_servo_clock(&s,&clock); /* Also works with no further frames. */
        assert(s.state==PHASE_WAIT_CLOCK && !s.good_frames && !s.have_sample);
    }
    clock.state=LOCKED;
    frame_servo_observe(&s,EPOCH+6*SECOND,1,&clock,&g);
    frame_servo_actuator_result(&s,-1);
    assert(s.state==PHASE_FAULT && s.actuator_fault);
    assert(!frame_servo_observe(&s,EPOCH+6*SECOND+40000000ULL,1,&clock,&g));
    assert(s.state==PHASE_FAULT);
    strcpy(c.frame_sync,"off");frame_servo_init(&s,&c);
    assert(!frame_servo_observe(&s,EPOCH,1,&clock,&g) && s.state==PHASE_OFF);
    strcpy(c.frame_sync,"external");frame_servo_init(&s,&c);
    clock.state=FAULT;
    assert(!frame_servo_observe(&s,EPOCH,1,&clock,&g) && s.state==PHASE_WAIT_REFERENCE);
    assert(!strcmp(frame_phase_name(s.state),"WAIT_REFERENCE"));
    clock.state=LOCKED;
    for(unsigned n=0;n<c.fps;n++)frame_servo_observe(&s,EPOCH+n*(SECOND/c.fps),1,&clock,&g);
    assert(s.state==PHASE_LOCKED);
}

static struct result simulate(unsigned fps, int ppm, unsigned delay, int64_t initial_phase)
{
    struct cam_config c=config(fps);
    struct frame_servo servo;frame_servo_init(&servo,&c);
    struct clock_model clock={.state=LOCKED,.uncertainty=100};
    struct result result={0};
    struct pending {unsigned due,lines;int valid;} queue[8]={{0}};
    unsigned current_lines=45000/fps;
    long double time=(long double)EPOCH+initial_phase;
    long double line_frequency=45000.0L*(1+ppm/1000000.0L);
    for(unsigned frame=0;frame<RUN_FRAMES;frame++) {
        uint64_t captured=(uint64_t)llroundl(time);
        struct frame_grid g;
        int update=frame_servo_observe(&servo,captured,1,&clock,&g);
        assert(servo.rate>=2.5 && servo.rate<=30);
        if(update) {
            struct pending *p=&queue[(frame+delay)%8];
            assert(!p->valid);
            p->due=frame+delay;
            p->lines=(unsigned)floor(45000.0/servo.rate);
            assert(p->lines>=1500 && p->lines<=18000);
            p->valid=1;
            result.updates++;
        }
        struct pending *due=&queue[frame%8];
        if(due->valid && due->due==frame) {
            current_lines=due->lines;
            due->valid=0;
        }
        if(servo.state==PHASE_LIMIT)result.limits++;
        if(servo.state==PHASE_LOCKED) {
            assert(llabs(g.error_ns)<=50000);
            assert(servo.good_frames>=fps);
        }
        if(frame>=RUN_FRAMES-TAIL) {
            unsigned i=frame-(RUN_FRAMES-TAIL);
            result.tail[i]=(struct observation){g.id,g.target_ns,captured,servo.state,g.error_ns};
            if(servo.state==PHASE_LOCKED)result.locked_tail++;
            uint64_t error=(uint64_t)llabs(g.error_ns);
            if(error>result.maximum_tail_error)result.maximum_tail_error=error;
            /* Recorded capture is the model's physical instant, not its grid target. */
            assert((int64_t)(captured-g.target_ns)==g.error_ns);
        }
        time+=(long double)current_lines*SECOND/line_frequency;
    }
    return result;
}

static void test_pair(void)
{
    for(unsigned delay=1;delay<=3;delay++) {
        for(int64_t phase=-15000000;phase<=15000000;phase+=15000000) {
            struct result a=simulate(25,-100,delay,phase);
            struct result b=simulate(25,100,4-delay,7000000-phase);
            assert(a.locked_tail==TAIL && b.locked_tail==TAIL);
            assert(a.maximum_tail_error<=50000 && b.maximum_tail_error<=50000);
            unsigned matches=0;
            for(unsigned i=0,j=0;i<TAIL && j<TAIL;) {
                const struct observation *x=&a.tail[i],*y=&b.tail[j];
                if(x->id<y->id){i++;continue;}
                if(x->id>y->id){j++;continue;}
                assert(x->target==y->target);
                assert(llabs((int64_t)(x->observed-y->observed))<=100000);
                i++;j++;matches++;
            }
            assert(matches>=TAIL-4);
        }
    }
}

static void test_sensor_ceiling(void)
{
    for(unsigned delay=1;delay<=3;delay++) {
        struct result fast=simulate(30,100,delay,7000000);
        assert(fast.locked_tail==TAIL && fast.maximum_tail_error<=50000);
        struct result slow=simulate(30,-100,delay,7000000);
        /* The slow crystal needs >30 nominal fps. No permitted command can
         * sustain this grid: an actuator limit must be visible, not a claim
         * of precision from synchronized timestamps on free-running frames.
         */
        assert(slow.limits>0 && slow.locked_tail==0);
    }
    /* At 30 fps the actuator has no faster VTS step. A fast sensor clock can
     * still be disciplined by dithering 1500/1501-line periods; exercise large
     * initial phase offsets and the real delayed floor(VTS) actuator model. */
    for(unsigned delay=1;delay<=3;delay++) {
        for(int64_t phase=-16000000;phase<=16000000;phase+=32000000) {
            struct result captured=simulate(30,100,delay,phase);
            assert(captured.locked_tail==TAIL);
            assert(captured.maximum_tail_error<=50000);
        }
    }
}

static void test_exposure_ceiling(void)
{
    struct cam_config c=config(25);
    c.exposure_us=39499; /* Nominal 40 ms period leaves only 1 us of margin. */
    struct frame_servo s;frame_servo_init(&s,&c);
    assert(s.max_rate>25 && s.max_rate<25.001);
    struct clock_model clock={.state=LOCKED,.uncertainty=100};
    int limit_seen=0;
    for(unsigned i=0;i<100;i++) {
        struct frame_grid grid;
        frame_servo_observe(&s,EPOCH+7000000+i*40000000ULL,1,&clock,&grid);
        assert(s.rate*(c.exposure_us+500)<=1000000.0);
        /* The VTS step is too coarse to supply any extra frame-rate headroom. */
        assert((unsigned)floor(45000.0/s.rate)>=1800);
        if(s.state==PHASE_LIMIT)limit_seen=1;
    }
    assert(limit_seen);
}

static void test_idr_stagger(void)
{
    struct cam_config c=config(30);
    c.gop=15;
    strcpy(c.ip,"192.168.50.21");
    struct idr_stagger a,b,d;
    idr_stagger_init(&a,&c);
    strcpy(c.ip,"192.168.50.22");
    idr_stagger_init(&b,&c);
    strcpy(c.ip,"192.168.50.23");
    idr_stagger_init(&d,&c);
    assert(a.offset!=b.offset && b.offset!=d.offset && a.offset!=d.offset);
    assert((a.offset+1)%15==b.offset && (b.offset+1)%15==d.offset);
    /* Simulate VENC with 2-frame request lag: self-calibrates and stops requesting once aligned. */
    uint64_t next_idr=100;
    unsigned requests=0;
    for(uint64_t slot=100;slot<220;slot++) {
        int is_idr=(slot==next_idr);
        if(is_idr)next_idr=slot+15;
        if(idr_stagger_observe(&a,slot,1,is_idr)) {
            requests++;
            next_idr=slot+2;
        }
    }
    assert(a.aligned && requests==2 && (next_idr%15)==a.offset);
    /* No further IDR requests once aligned. */
    for(uint64_t slot=220;slot<280;slot++) {
        int is_idr=(slot==next_idr);
        if(is_idr)next_idr=slot+15;
        assert(!idr_stagger_observe(&a,slot,1,is_idr));
    }
}

int main(void)
{
    test_grid();test_state_contract();test_pair();test_sensor_ceiling();test_exposure_ceiling();test_idr_stagger();
    puts("PASS frame synchronization: epoch grid, rollover, state/clock faults, delayed quantized dual-sensor model, capture-rate ceiling and IDR stagger (simulation only)");
    return 0;
}
