/*
 * prio_demo: a tiny QNX 8.0 program with a classic priority-inversion bug,
 * used to show what TraceGate finds in a kernel trace.
 *
 *   client  prio 50  every 10 ms: MsgSend() a request to the server, wait for the reply
 *   server  prio 10  MsgReceive(), 1 ms of work, MsgReply()
 *   hog     prio 30  every 20 ms: 12 ms of pure CPU work (think: logging, UI, a codec)
 *
 * All three threads are pinned to CPU 0, as they would be on a single-core MCU
 * or inside a CPU partition.
 *
 *   ./prio_demo bug   [seconds]   the server's channel uses _NTO_CHF_FIXED_PRIORITY,
 *                                 so the server keeps priority 10 while it serves the
 *                                 priority-50 client. The hog (30) preempts it, and the
 *                                 high-priority client waits up to ~12 ms: inversion.
 *   ./prio_demo fixed [seconds]   a normal channel: QNX priority inheritance runs the
 *                                 server at the client's priority (50) while it works
 *                                 on the request, so the hog cannot get in the way.
 *
 * Build:  qcc -Vgcc_ntox86_64 -O2 -Wall prio_demo.c -o prio_demo
 */
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

#define REQUESTS_PERIOD_MS 10
#define SERVER_WORK_US     1000
#define HOG_PERIOD_MS      20
#define HOG_WORK_US        12000
#define MAX_SAMPLES        100000

static int      chid;
static volatile int running = 1;
static uint64_t cps;
static uint32_t resp_us[MAX_SAMPLES];
static int      nresp;

static void pin_to_cpu0(void)
{
    unsigned runmask = 1;
    ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)runmask);
}

static void set_prio(int prio)
{
    struct sched_param sp = { .sched_priority = prio };
    pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
}

static void spin_us(unsigned us)
{
    uint64_t end = ClockCycles() + cps * us / 1000000ULL;
    while (ClockCycles() < end) {
    }
}

static void sleep_ms(unsigned ms)
{
    struct timespec ts = { ms / 1000, (ms % 1000) * 1000000L };
    nanosleep(&ts, NULL);
}

static void *server(void *arg)
{
    char msg[16];
    pthread_setname_np(pthread_self(), "server");
    pin_to_cpu0();
    set_prio(10);
    while (running) {
        int rcvid = MsgReceive(chid, msg, sizeof msg, NULL);
        if (rcvid <= 0) {
            continue;
        }
        spin_us(SERVER_WORK_US);
        MsgReply(rcvid, EOK, msg, sizeof msg);
    }
    return NULL;
}

static void *hog(void *arg)
{
    pthread_setname_np(pthread_self(), "hog");
    pin_to_cpu0();
    set_prio(30);
    while (running) {
        sleep_ms(HOG_PERIOD_MS - HOG_WORK_US / 1000);
        spin_us(HOG_WORK_US);
    }
    return NULL;
}

static int cmp_u32(const void *a, const void *b)
{
    uint32_t x = *(const uint32_t *)a, y = *(const uint32_t *)b;
    return x < y ? -1 : x > y;
}

int main(int argc, char **argv)
{
    int bug, seconds, coid, i;
    pthread_t ts, th;
    char msg[16] = "request";
    uint64_t t0, end;

    if (argc < 2 || (strcmp(argv[1], "bug") && strcmp(argv[1], "fixed"))) {
        fprintf(stderr, "usage: %s bug|fixed [seconds]\n", argv[0]);
        return EXIT_FAILURE;
    }
    bug = strcmp(argv[1], "bug") == 0;
    seconds = argc > 2 ? atoi(argv[2]) : 3;
    cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;

    chid = ChannelCreate(bug ? _NTO_CHF_FIXED_PRIORITY : 0);
    coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    pthread_create(&ts, NULL, server, NULL);
    pthread_create(&th, NULL, hog, NULL);

    pthread_setname_np(pthread_self(), "client");
    pin_to_cpu0();
    set_prio(50);
    sleep_ms(50);

    end = ClockCycles() + cps * (uint64_t)seconds;
    while (ClockCycles() < end && nresp < MAX_SAMPLES) {
        t0 = ClockCycles();
        if (MsgSend(coid, msg, sizeof msg, msg, sizeof msg) == -1) {
            perror("MsgSend");
            break;
        }
        resp_us[nresp++] = (uint32_t)((ClockCycles() - t0) * 1000000ULL / cps);
        sleep_ms(REQUESTS_PERIOD_MS);
    }
    running = 0;

    qsort(resp_us, nresp, sizeof resp_us[0], cmp_u32);
    printf("prio_demo %s: %d requests, response time p50 %u us, p99 %u us, max %u us\n",
           bug ? "bug" : "fixed", nresp, resp_us[nresp / 2], resp_us[nresp * 99 / 100], resp_us[nresp - 1]);
    for (i = 0; i < 1; i++) {
        MsgSendPulse(coid, -1, 1, 0);   /* wake the server so it can exit */
    }
    return EXIT_SUCCESS;
}
