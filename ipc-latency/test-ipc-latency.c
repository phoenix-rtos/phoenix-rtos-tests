/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * IPC latency benchmark (standard msgSend/msgRecv/msgRespond path)
 *
 * Two processes (client = this program, server = the same program started
 * with "--server"), one free-running counter shared by both (single core):
 *  - metric "oneway":    client counter read immediately before msgSend()
 *                        -> server counter read immediately after msgRecv()
 *                        returned (difference computed by the server, sent
 *                        back in the response),
 *  - metric "roundtrip": the same client start -> client counter read
 *                        immediately after msgSend() returned with the response.
 * Request payload: 16 B inline in msg.i.raw (i.data = NULL, i.size = 0),
 * response payload: 16 B inline in msg.o.raw (o.data = NULL, o.size = 0).
 * See README.md for the method and cyccnt.h for the counter per target.
 *
 * Copyright 2026 Phoenix Systems
 *
 * %LICENSE%
 */

#include <errno.h>
#include <inttypes.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <sys/msg.h>
#include <sys/threads.h>
#include <sys/utsname.h>
#include <sys/wait.h>

#include "cyccnt.h"


#define DEF_WARMUP      100
#define DEF_ITERS       10000
#define DEF_PRIO_CLIENT 0
#define DEF_PRIO_SERVER (-1)

#define BENCH_MSG_TYPE  mtDevCtl
#define PAYLOAD_SIZE    16U
#define HANDSHAKE_MAGIC 0x1bc0ffeeU
#define PAD_MAGIC       0xa5a5a5a5U

#define SAT16   0xffffU /* samples >= SAT16 are kept exactly in the overflow table */
#define OVF_MAX 512U

#define CALIB_US 500000U /* counter frequency check against CLOCK_MONOTONIC */

#define DEF_EARLY 1000U /* early summary of the first measured iterations ("IPC_BENCH partial ...") */

#define compiler_barrier() __asm__ volatile("" ::: "memory")


enum { op_ping = 0,
	op_quit = 1 };


/* Request payload - 16 B, carried in msg.i.raw */
typedef struct {
	uint32_t t0;  /* client counter value read immediately before msgSend() */
	uint32_t seq; /* iteration number, echoed by the server */
	uint32_t op;  /* op_ping / op_quit */
	uint32_t pad; /* PAD_MAGIC */
} bench_req_t;


/* Response payload - 16 B, carried in msg.o.raw */
typedef struct {
	uint32_t oneway; /* t1 - t0, t1 read by the server immediately after msgRecv() returned */
	uint32_t seq;    /* echo of bench_req_t.seq */
	uint32_t t1;     /* raw server timestamp */
	uint32_t pad;    /* PAD_MAGIC */
} bench_resp_t;


_Static_assert(sizeof(bench_req_t) == PAYLOAD_SIZE, "request payload must be 16 B");
_Static_assert(sizeof(bench_resp_t) == PAYLOAD_SIZE, "response payload must be 16 B");
_Static_assert(sizeof(bench_req_t) <= sizeof(((msg_t *)0)->i.raw), "request payload must fit in msg.i.raw");
_Static_assert(sizeof(bench_resp_t) <= sizeof(((msg_t *)0)->o.raw), "response payload must fit in msg.o.raw");


/*
 * Sample series: 32-bit samples if the memory allows, otherwise 16-bit samples
 * + exact values of samples >= SAT16 (halves the memory use on small MCUs).
 */
typedef struct {
	const char *name;
	uint32_t *v32;
	uint16_t *v16;
	uint32_t ovf[OVF_MAX];
	unsigned int novf;
	unsigned int n;
	uint64_t sum;
	uint32_t min;
	uint32_t max;
} series_t;


static struct {
	cyccnt_info_t ci;
	uint32_t counterHzMeasured; /* 0 - not measured */
	uint32_t readOverhead;
	unsigned int warmup;
	unsigned int iters;
	int prioClient;
	int prioServer;
	series_t oneway;
	series_t roundtrip;
	uint64_t loopTicks;
	uint64_t loopWallUs;
	unsigned int errors;
	unsigned int completed;
} common;


/* Server */


static int server_main(uint32_t hport, int prio)
{
	msg_t msg;
	msg_rid_t rid;
	bench_req_t req;
	bench_resp_t resp;
	uint32_t sport, t1, magic;
	int err, quit = 0;

	err = setPriority(prio);
	if (err < 0) {
		fprintf(stderr, "IPC_BENCH server: setPriority(%d) failed: %d\n", prio, err);
		return 2;
	}

	err = portCreate(&sport);
	if (err < 0) {
		fprintf(stderr, "IPC_BENCH server: portCreate failed: %d\n", err);
		return 2;
	}

	/* Pass the port to the client */
	memset(&msg, 0, sizeof(msg));
	msg.type = BENCH_MSG_TYPE;
	magic = HANDSHAKE_MAGIC;
	memcpy(msg.i.raw, &magic, sizeof(magic));
	memcpy(msg.i.raw + sizeof(magic), &sport, sizeof(sport));
	err = msgSend(hport, &msg);
	if ((err < 0) || (msg.o.err != 0)) {
		fprintf(stderr, "IPC_BENCH server: handshake failed: %d/%d\n", err, msg.o.err);
		portDestroy(sport);
		return 2;
	}

	while (quit == 0) {
		err = msgRecv(sport, &msg, &rid);
		t1 = cyccnt_read();
		compiler_barrier();

		if (err < 0) {
			if (err == -EINTR) {
				continue;
			}
			fprintf(stderr, "IPC_BENCH server: msgRecv failed: %d\n", err);
			break;
		}

		memcpy(&req, msg.i.raw, sizeof(req));
		resp.oneway = t1 - req.t0;
		resp.seq = req.seq;
		resp.t1 = t1;
		resp.pad = PAD_MAGIC;
		memcpy(msg.o.raw, &resp, sizeof(resp));
		msg.o.err = ((msg.type == BENCH_MSG_TYPE) && (req.pad == PAD_MAGIC)) ? 0 : -EINVAL;

		quit = (req.op == op_quit) ? 1 : 0;
		(void)msgRespond(sport, &msg, rid);
	}

	portDestroy(sport);

	return (quit != 0) ? 0 : 2;
}


/* Client helpers */


static uint64_t now_us(void)
{
	struct timespec ts;

	(void)clock_gettime(CLOCK_MONOTONIC, &ts);

	return (uint64_t)ts.tv_sec * 1000000U + (uint64_t)ts.tv_nsec / 1000U;
}


/* Wait for the next CLOCK_MONOTONIC change (aligns to the system timer granularity) */
static uint64_t now_us_edge(uint32_t *cnt)
{
	uint64_t prev = now_us(), t;

	do {
		t = now_us();
		*cnt = cyccnt_read();
	} while (t == prev);

	return t;
}


static void counter_calibrate(void)
{
	uint32_t c0, c1, a, b, d, best = UINT32_MAX;
	uint64_t t0, t1, ticks;
	unsigned int i;

	/* Cost of one counter read as seen by the counter itself (back-to-back reads) */
	for (i = 0; i < 1000U; i++) {
		a = cyccnt_read();
		compiler_barrier();
		b = cyccnt_read();
		d = b - a;
		if (d < best) {
			best = d;
		}
	}
	common.readOverhead = best;

	/* Counter frequency against CLOCK_MONOTONIC (kernel timer, independent clock source) */
	t0 = now_us_edge(&c0);
	ticks = 0;
	do {
		t1 = now_us_edge(&c1);
		ticks += (uint32_t)(c1 - c0);
		c0 = c1;
	} while ((t1 - t0) < CALIB_US);

	common.counterHzMeasured = (uint32_t)((ticks * 1000000U + (t1 - t0) / 2U) / (t1 - t0));
}


static int series_init(series_t *s, const char *name, unsigned int n)
{
	memset(s, 0, sizeof(*s));
	s->name = name;
	s->min = UINT32_MAX;
	s->v32 = malloc(n * sizeof(*s->v32));
	if (s->v32 == NULL) {
		s->v16 = malloc(n * sizeof(*s->v16));
	}

	return ((s->v32 == NULL) && (s->v16 == NULL)) ? -ENOMEM : 0;
}


static unsigned int series_bits(const series_t *s)
{
	return (s->v32 != NULL) ? 32U : 16U;
}


static void series_add(series_t *s, uint32_t x)
{
	if (s->v32 != NULL) {
		s->v32[s->n] = x;
	}
	else if (x >= SAT16) {
		s->v16[s->n] = SAT16;
		if (s->novf < OVF_MAX) {
			s->ovf[s->novf] = x;
		}
		s->novf++;
	}
	else {
		s->v16[s->n] = (uint16_t)x;
	}

	s->n++;
	s->sum += x;
	if (x < s->min) {
		s->min = x;
	}
	if (x > s->max) {
		s->max = x;
	}
}


static int cmp_u16(const void *a, const void *b)
{
	return (int)*(const uint16_t *)a - (int)*(const uint16_t *)b;
}


static int cmp_u32(const void *a, const void *b)
{
	uint32_t x = *(const uint32_t *)a, y = *(const uint32_t *)b;

	return (x > y) - (x < y);
}


static void series_sort(series_t *s)
{
	if (s->v32 != NULL) {
		qsort(s->v32, s->n, sizeof(*s->v32), cmp_u32);
	}
	else {
		qsort(s->v16, s->n, sizeof(*s->v16), cmp_u16);
		qsort(s->ovf, (s->novf < OVF_MAX) ? s->novf : OVF_MAX, sizeof(s->ovf[0]), cmp_u32);
	}
}


/* Value of the k-th smallest sample (0-based); UINT32_MAX if not known exactly (16-bit overflow table full) */
static uint32_t series_rank(const series_t *s, unsigned int k)
{
	unsigned int nlow = s->n - s->novf;

	if (s->v32 != NULL) {
		return (k < s->n) ? s->v32[k] : UINT32_MAX;
	}

	if (k < nlow) {
		return s->v16[k];
	}

	k -= nlow;

	return ((s->novf <= OVF_MAX) && (k < s->novf)) ? s->ovf[k] : UINT32_MAX;
}


/* Nearest-rank percentile: smallest sample such that at least p/1000 of the samples are <= it */
static uint32_t series_permille(const series_t *s, unsigned int p)
{
	unsigned int k = (unsigned int)(((uint64_t)p * s->n + 999U) / 1000U);

	return series_rank(s, (k > 0U) ? k - 1U : 0U);
}


static unsigned int series_countAbove(const series_t *s, uint32_t thr)
{
	unsigned int i, cnt = 0;

	for (i = 0; i < s->n; i++) {
		if (series_rank(s, i) > thr) {
			cnt++;
		}
	}

	return cnt;
}


/* Counter ticks -> core cycles (identity when the counter runs from the core clock) */
static uint64_t ticks2cycles(uint64_t t)
{
	if ((common.ci.counts_core_cycles != 0) || (common.ci.cpu_hz == 0U) || (common.ci.counter_hz == 0U)) {
		return t;
	}

	return (t * common.ci.cpu_hz + common.ci.counter_hz / 2U) / common.ci.counter_hz;
}


static const char *cycles_unit(void)
{
	if ((common.ci.counts_core_cycles != 0) || ((common.ci.cpu_hz != 0U) && (common.ci.counter_hz != 0U))) {
		return "cycles";
	}

	return "ticks";
}


/* Frequency used for time conversion: measured counter clock if available, else nominal */
static uint32_t counter_hz_used(void)
{
	return (common.counterHzMeasured != 0U) ? common.counterHzMeasured : common.ci.counter_hz;
}


/* Counter ticks -> nanoseconds (0 if the counter frequency is unknown) */
static uint64_t ticks2ns(uint64_t t)
{
	uint32_t hz = counter_hz_used();

	return (hz == 0U) ? 0U : (t * 1000000000U + hz / 2U) / hz;
}


static void print_cycles(const char *key, uint32_t t)
{
	if (t == UINT32_MAX) {
		printf(" %s=NA", key);
	}
	else {
		printf(" %s=%" PRIu64, key, ticks2cycles(t));
	}
}


static void print_us(const char *key, uint32_t t)
{
	uint64_t ns;

	if (t == UINT32_MAX) {
		printf(" %s=NA", key);
	}
	else {
		ns = ticks2ns(t);
		printf(" %s=%" PRIu64 ".%03u", key, ns / 1000U, (unsigned int)(ns % 1000U));
	}
}


static void series_print(const series_t *s, const char *tag)
{
	uint64_t mean10, meanNs;
	uint32_t med = series_permille(s, 500), p99 = series_permille(s, 990);
	unsigned int n = (s->n != 0U) ? s->n : 1U;

	/* mean in 0.1 cycle units and in ns, from the exact 64-bit sum */
	mean10 = (ticks2cycles(s->sum) * 10U + n / 2U) / n;
	meanNs = (ticks2ns(s->sum) + n / 2U) / n;

	printf("IPC_BENCH %smetric=%s n=%u", tag, s->name, s->n);
	print_cycles("min", s->min);
	print_cycles("median", med);
	print_cycles("p99", p99);
	print_cycles("max", s->max);
	printf(" mean=%" PRIu64 ".%u unit=%s cpu_hz=%u\n", mean10 / 10U, (unsigned int)(mean10 % 10U), cycles_unit(),
			(unsigned int)common.ci.cpu_hz);

	printf("IPC_BENCH %smetric=%s n=%u", tag, s->name, s->n);
	print_us("min", s->min);
	print_us("median", med);
	print_us("p99", p99);
	print_us("max", s->max);
	printf(" mean=%" PRIu64 ".%03u unit=us cpu_hz=%u time_base_hz=%u\n", meanNs / 1000U, (unsigned int)(meanNs % 1000U),
			(unsigned int)common.ci.cpu_hz, (unsigned int)counter_hz_used());

	printf("IPC_BENCH %sdist metric=%s", tag, s->name);
	print_cycles("p1", series_permille(s, 10));
	print_cycles("p10", series_permille(s, 100));
	print_cycles("p25", series_permille(s, 250));
	print_cycles("p50", med);
	print_cycles("p75", series_permille(s, 750));
	print_cycles("p90", series_permille(s, 900));
	print_cycles("p99", p99);
	print_cycles("p99.9", series_permille(s, 999));
	printf(" above_2x_median=%u sample_bits=%u unit=%s\n",
			(med != UINT32_MAX) ? series_countAbove(s, 2U * med) : 0U, series_bits(s), cycles_unit());
}


static int spawn_server(const char *argv0, uint32_t hport, int prio)
{
	char portStr[16], prioStr[16];
	char *sargv[5];
	const char *name = strrchr(argv0, '/');
	int pid;

	name = (name != NULL) ? name + 1 : argv0;

	(void)snprintf(portStr, sizeof(portStr), "%u", (unsigned int)hport);
	(void)snprintf(prioStr, sizeof(prioStr), "%d", prio);
	sargv[0] = (char *)name;
	sargv[1] = "--server";
	sargv[2] = portStr;
	sargv[3] = prioStr;
	sargv[4] = NULL;

	/* NOMMU targets without rootfs: the program is in the syspage (loaded by plo) */
	pid = spawnSyspage(NULL, NULL, name, sargv);
	if (pid > 0) {
		return pid;
	}

	/* Targets with rootfs: exec the same binary */
	pid = vfork();
	if (pid == 0) {
		execv(argv0, sargv);
		_exit(127);
	}

	return (pid > 0) ? pid : -errno;
}


static int handshake(uint32_t hport, uint32_t *sport)
{
	msg_t msg;
	msg_rid_t rid;
	uint32_t magic;
	int err;

	do {
		err = msgRecv(hport, &msg, &rid);
	} while (err == -EINTR);

	if (err < 0) {
		return err;
	}

	memcpy(&magic, msg.i.raw, sizeof(magic));
	memcpy(sport, msg.i.raw + sizeof(magic), sizeof(*sport));
	msg.o.err = (magic == HANDSHAKE_MAGIC) ? 0 : -EINVAL;
	(void)msgRespond(hport, &msg, rid);

	return (magic == HANDSHAKE_MAGIC) ? 0 : -EINVAL;
}


/* One measured exchange; returns 0 and the two samples (counter ticks) */
static int bench_one(uint32_t sport, uint32_t seq, uint32_t op, uint32_t *oneway, uint32_t *rtt, uint32_t *start)
{
	msg_t msg;
	bench_req_t req;
	bench_resp_t resp;
	uint32_t t0, t2;
	int err;

	memset(&msg, 0, sizeof(msg));
	msg.type = BENCH_MSG_TYPE;
	req.t0 = 0;
	req.seq = seq;
	req.op = op;
	req.pad = PAD_MAGIC;
	memcpy(msg.i.raw, &req, sizeof(req));

	compiler_barrier();
	t0 = cyccnt_read();
	memcpy(msg.i.raw + offsetof(bench_req_t, t0), &t0, sizeof(t0));
	err = msgSend(sport, &msg);
	compiler_barrier();
	t2 = cyccnt_read();

	*start = t0;
	if (err < 0) {
		return err;
	}

	memcpy(&resp, msg.o.raw, sizeof(resp));
	if ((msg.o.err != 0) || (resp.seq != seq) || (resp.pad != PAD_MAGIC)) {
		return -EBADMSG;
	}

	*oneway = resp.oneway;
	*rtt = t2 - t0;

	return 0;
}


static void print_info(void)
{
	struct utsname u;

	if (uname(&u) == 0) {
		printf("IPC_BENCH info os=\"%s %s %s\" machine=%s\n", u.sysname, u.release, u.version, u.machine);
	}

	printf("IPC_BENCH info counter=%s counter_hz=%u counter_hz_measured=%u cpu_hz=%u counts_core_cycles=%d counter_read_overhead=%u %s\n",
			common.ci.name, (unsigned int)common.ci.counter_hz, (unsigned int)common.counterHzMeasured,
			(unsigned int)common.ci.cpu_hz, common.ci.counts_core_cycles, (unsigned int)common.readOverhead, common.ci.details);

	printf("IPC_BENCH info msg_type=mtDevCtl msg_size=%u payload_req=%uB@i.raw payload_resp=%uB@o.raw i.size=0 o.size=0 "
		   "warmup=%u iters=%u prio_client=%d prio_server=%d\n",
			(unsigned int)sizeof(msg_t), (unsigned int)sizeof(bench_req_t), (unsigned int)sizeof(bench_resp_t),
			common.warmup, common.iters, common.prioClient, common.prioServer);
}


static void usage(const char *progname)
{
	printf("Usage: %s [-n iterations] [-w warmup] [-c client_prio] [-s server_prio]\n", progname);
}


int main(int argc, char **argv)
{
	uint32_t hport, sport, ow, rt, start, prev;
	uint64_t wall0, wall1, pause0, pauseUs = 0;
	unsigned int i;
	int c, err, pid, status = -1, prio0, result = 0;

	if ((argc >= 4) && (strcmp(argv[1], "--server") == 0)) {
		return server_main((uint32_t)strtoul(argv[2], NULL, 10), (int)strtol(argv[3], NULL, 10));
	}

	common.warmup = DEF_WARMUP;
	common.iters = DEF_ITERS;
	common.prioClient = DEF_PRIO_CLIENT;
	common.prioServer = DEF_PRIO_SERVER;

	while ((c = getopt(argc, argv, "n:w:c:s:h")) != -1) {
		switch (c) {
			case 'n': common.iters = (unsigned int)strtoul(optarg, NULL, 10); break;
			case 'w': common.warmup = (unsigned int)strtoul(optarg, NULL, 10); break;
			case 'c': common.prioClient = (int)strtol(optarg, NULL, 10); break;
			case 's': common.prioServer = (int)strtol(optarg, NULL, 10); break;
			default:
				usage(argv[0]);
				return (c == 'h') ? 0 : 1;
		}
	}

	if (common.iters == 0U) {
		usage(argv[0]);
		return 1;
	}

	err = cyccnt_setup(&common.ci);
	if (err == -ENOSYS) {
		printf("IPC_BENCH status=SKIP reason=no_user_cycle_counter_for_this_target\n");
		return 0;
	}
	else if (err < 0) {
		printf("IPC_BENCH status=FAIL reason=counter_setup err=%d\n", err);
		return 1;
	}

	counter_calibrate();
	print_info();

	if ((common.counterHzMeasured == 0U) || (common.readOverhead == UINT32_MAX)) {
		printf("IPC_BENCH status=FAIL reason=counter_not_running\n");
		cyccnt_release();
		return 1;
	}

	/* Let the console drain before taking the CPU */
	fflush(stdout);
	usleep(200 * 1000);

	prio0 = getPriority();
	err = setPriority(common.prioClient);
	if (err < 0) {
		printf("IPC_BENCH status=FAIL reason=set_priority err=%d\n", err);
		cyccnt_release();
		return 1;
	}

	err = portCreate(&hport);
	if (err < 0) {
		(void)setPriority(prio0);
		printf("IPC_BENCH status=FAIL reason=port_create err=%d\n", err);
		cyccnt_release();
		return 1;
	}

	pid = spawn_server(argv[0], hport, common.prioServer);
	if (pid < 0) {
		portDestroy(hport);
		(void)setPriority(prio0);
		printf("IPC_BENCH status=FAIL reason=spawn_server err=%d\n", pid);
		cyccnt_release();
		return 1;
	}

	err = handshake(hport, &sport);
	portDestroy(hport);
	if (err < 0) {
		(void)setPriority(prio0);
		printf("IPC_BENCH status=FAIL reason=handshake err=%d\n", err);
		cyccnt_release();
		return 1;
	}

	/* Sample buffers - allocated when the server process already exists */
	if ((series_init(&common.oneway, "oneway", common.iters) < 0) ||
			(series_init(&common.roundtrip, "roundtrip", common.iters) < 0)) {
		(void)bench_one(sport, UINT32_MAX, op_quit, &ow, &rt, &start);
		(void)waitpid(pid, &status, 0);
		(void)setPriority(prio0);
		printf("IPC_BENCH status=FAIL reason=no_memory\n");
		cyccnt_release();
		return 1;
	}

	/* Warm-up (caches, branch predictors, kernel lazy paths) - samples discarded */
	for (i = 0; (i < common.warmup) && (err == 0); i++) {
		err = bench_one(sport, i, op_ping, &ow, &rt, &start);
	}

	/* Measurement; the whole loop is also timed with both clocks (counter vs CLOCK_MONOTONIC) */
	wall0 = now_us();
	prev = cyccnt_read();
	for (i = 0; (i < common.iters) && (err == 0); i++) {
		err = bench_one(sport, common.warmup + i, op_ping, &ow, &rt, &start);
		if (err == 0) {
			series_add(&common.oneway, ow);
			series_add(&common.roundtrip, rt);
			common.completed++;
		}
		common.loopTicks += (uint32_t)(start - prev);
		prev = start;

		if ((common.completed == DEF_EARLY) && (common.iters > DEF_EARLY) && (err == 0)) {
			/* Early summary (the multiset of samples is unchanged by sorting); the pause is excluded from the loop timing */
			common.loopTicks += (uint32_t)(cyccnt_read() - prev);
			pause0 = now_us();
			series_sort(&common.oneway);
			series_sort(&common.roundtrip);
			series_print(&common.oneway, "partial ");
			series_print(&common.roundtrip, "partial ");
			fflush(stdout);
			usleep(200 * 1000);
			pauseUs += now_us() - pause0;
			prev = cyccnt_read();
		}
	}
	common.loopTicks += (uint32_t)(cyccnt_read() - prev);
	wall1 = now_us();
	common.loopWallUs = wall1 - wall0 - pauseUs;

	if (err != 0) {
		common.errors++;
		printf("IPC_BENCH error at iteration %u: %d\n", i, err);
	}

	/* Stop the server */
	(void)bench_one(sport, UINT32_MAX, op_quit, &ow, &rt, &start);
	while ((waitpid(pid, &status, 0) < 0) && (errno == EINTR)) {
	}

	(void)setPriority(prio0);
	cyccnt_release();

	series_sort(&common.oneway);
	series_sort(&common.roundtrip);

	series_print(&common.oneway, "");
	series_print(&common.roundtrip, "");

	printf("IPC_BENCH check completed=%u errors=%u loop_wall_us=%" PRIu64 " loop_counter_us=%" PRIu64 " server_exit=%d\n",
			common.completed, common.errors, common.loopWallUs, ticks2ns(common.loopTicks) / 1000U,
			(WIFEXITED(status) != 0) ? WEXITSTATUS(status) : -1);

	if ((common.completed != common.iters) || (common.errors != 0U) || (WIFEXITED(status) == 0) || (WEXITSTATUS(status) != 0)) {
		result = 1;
	}

	printf("IPC_BENCH status=%s iterations=%u\n", (result == 0) ? "PASS" : "FAIL", common.completed);
	fflush(stdout);

	free(common.oneway.v32);
	free(common.oneway.v16);
	free(common.roundtrip.v32);
	free(common.roundtrip.v16);

	return result;
}
