/*
 * Phoenix-RTOS
 *
 * test-perf-filter
 *
 * Records traces limited to chosen processes. Results are
 * checked by test-perf-filter.py on the host.
 *
 * Processes:
 * - self: records the traces.
 * - outsider: forked before the traces. Forks a process on request.
 *
 * Each scenario writes its trace to OUTPUT_DIR/<name>, with the expected result
 * in .expect.json.
 *
 * Copyright 2026 Phoenix Systems
 * Author: Adam Greloch
 *
 * SPDX-License-Identifier: BSD-3-Clause
 */

#include <errno.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/wait.h>

#include <trace.h>


#define GATHER_SZ (1 << 16)
#define MAX_PIDS  4


typedef struct {
	const char *outDir;
	trace_ctx_t ctx;
	pid_t self;
	pid_t outsider;
	int cmdFd; /* requests to the outsider */
	int pidFd; /* pids of the processes that the outsider forks */
} test_t;


typedef struct {
	/* Pid lists end at the first 0 */
	pid_t traced[MAX_PIDS];
	pid_t absent[MAX_PIDS];
	/* JSON array of glob patterns of slice names that mustn't be in the trace, NULL for none */
	const char *noSlices;
} expect_t;


static void fail(const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	fprintf(stderr, "test-perf-filter: ");
	vfprintf(stderr, fmt, ap);
	fprintf(stderr, "\n");
	va_end(ap);
	exit(EXIT_FAILURE);
}


static void readAll(int fd, void *buf, size_t sz)
{
	if (read(fd, buf, sz) != (ssize_t)sz) {
		fail("read: %s", strerror(errno));
	}
}


static void writeAll(int fd, const void *buf, size_t sz)
{
	if (write(fd, buf, sz) != (ssize_t)sz) {
		fail("write: %s", strerror(errno));
	}
}


/* Makes a few syscalls and leaves the CPU. */
static void work(void)
{
	for (int i = 0; i < 5; i++) {
		usleep(500);
	}
}


/* Forks a process that works, and waits for it */
static pid_t spawnWorker(void)
{
	pid_t pid = fork();

	if (pid == 0) {
		work();
		_exit(EXIT_SUCCESS);
	}
	if (pid < 0) {
		fail("fork: %s", strerror(errno));
	}
	waitpid(pid, NULL, 0);
	return pid;
}


static pid_t forkWith(void (*fn)(int, int), int fd0, int fd1)
{
	pid_t pid = fork();

	if (pid == 0) {
		fn(fd0, fd1);
		_exit(EXIT_SUCCESS);
	}
	if (pid < 0) {
		fail("fork: %s", strerror(errno));
	}
	return pid;
}


/*
 * Spawns a worker for each 'f' from cmdFd, and writes its pid to pidFd.
 * Exits on 'q', as the other processes keep cmdFd open.
 */
static void outsider(int cmdFd, int pidFd)
{
	char cmd;
	pid_t pid;

	while (read(cmdFd, &cmd, 1) == 1 && cmd == 'f') {
		pid = spawnWorker();
		writeAll(pidFd, &pid, sizeof(pid));
	}
}


/* Makes the outsider spawn a worker, and returns its pid */
static pid_t outsiderSpawn(test_t *t)
{
	pid_t pid;

	writeAll(t->cmdFd, "f", 1);
	readAll(t->pidFd, &pid, sizeof(pid));
	return pid;
}


static void startTrace(test_t *t, const trace_range_t *ranges, size_t nranges, unsigned int events)
{
	int err = trace_init(&t->ctx, true);

	if (err < 0) {
		fail("trace_init: %d", err);
	}
	err = trace_setRanges(&t->ctx, ranges, nranges);
	if (err < 0) {
		fail("trace_setRanges: %d", err);
	}
	err = trace_setEvents(&t->ctx, events);
	if (err < 0) {
		fail("trace_setEvents: %d", err);
	}

	err = trace_start(&t->ctx);
	if (err < 0) {
		fail("trace_start: %d", err);
	}
}


static void writePids(FILE *f, const char *key, const pid_t *pids)
{
	fprintf(f, "  \"%s\": [", key);
	for (size_t i = 0; i < MAX_PIDS && pids[i] != 0; i++) {
		fprintf(f, "%s%d", (i == 0) ? "" : ", ", (int)pids[i]);
	}
	fprintf(f, "],\n");
}


/* Writes the trace to outDir/name, and the expected result to .expect.json in it */
static void stopTrace(test_t *t, const char *name, const expect_t *expect)
{
	char dir[PATH_MAX], path[PATH_MAX];
	FILE *f;
	int err;

	if (snprintf(dir, sizeof(dir), "%s/%s", t->outDir, name) >= (int)sizeof(dir)) {
		fail("path too long: %s/%s", t->outDir, name);
	}
	err = trace_stopAndGather(&t->ctx, GATHER_SZ, dir);
	if (err < 0) {
		fail("trace_stopAndGather: %d", err);
	}

	/* Hidden, so that babeltrace and convert.sh ignore it */
	if (snprintf(path, sizeof(path), "%s/.expect.json", dir) >= (int)sizeof(path)) {
		fail("path too long: %s/.expect.json", dir);
	}
	f = fopen(path, "w");
	if (f == NULL) {
		fail("fopen %s: %s", path, strerror(errno));
	}
	fprintf(f, "{\n");
	writePids(f, "traced", expect->traced);
	writePids(f, "absent", expect->absent);
	fprintf(f, "  \"no_slices\": %s\n", (expect->noSlices != NULL) ? expect->noSlices : "[]");
	fprintf(f, "}\n");
	if (fclose(f) != 0) {
		fail("fclose %s: %s", path, strerror(errno));
	}
}


/*
 * Limits the trace to the test process. A child that it forks is traced. A
 * process that the outsider forks isn't traced.
 */
static void scenarioInherit(test_t *t)
{
	trace_range_t ranges[] = { { t->self, t->self } };
	pid_t child, fromOutsider;

	startTrace(t, ranges, 1, PERF_TRACE_EVENTS_ALL);

	child = spawnWorker();
	fromOutsider = outsiderSpawn(t);

	expect_t expect = {
		.traced = { t->self, child },
		.absent = { t->outsider, fromOutsider },
	};
	stopTrace(t, "inherit", &expect);
}


/*
 * Limits the trace to the test process and to the pids above all processes of
 * the test. A process that the outsider forks is traced, as its pid is in the
 * range.
 */
static void scenarioRange(test_t *t)
{
	pid_t pids[] = { t->self, t->outsider };
	pid_t next = 0, fromOutsider;

	for (size_t i = 0; i < sizeof(pids) / sizeof(pids[0]); i++) {
		next = (pids[i] > next) ? pids[i] : next;
	}
	next++;

	trace_range_t ranges[] = { { t->self, t->self }, { next, INT_MAX } };
	startTrace(t, ranges, 2, PERF_TRACE_EVENTS_ALL);

	fromOutsider = outsiderSpawn(t);
	if (fromOutsider < next) {
		fail("pid %d isn't above %d, the pids may have wrapped", (int)fromOutsider, (int)next);
	}
	work();

	expect_t expect = {
		.traced = { t->self, fromOutsider },
		.absent = { t->outsider },
	};
	stopTrace(t, "range", &expect);
}


/*
 * Limits the trace to the test process, and records only its scheduling and
 * syscall events. There are no locks in the trace. Interrupts aren't checked,
 * as the system tick isn't traced and the test does no device I/O.
 */
static void scenarioEvents(test_t *t)
{
	trace_range_t ranges[] = { { t->self, t->self } };

	startTrace(t, ranges, 1, PERF_TRACE_EVENTS_SCHED | PERF_TRACE_EVENTS_SYSCALL);

	work();

	expect_t expect = {
		.traced = { t->self },
		.absent = { t->outsider },
		.noSlices = "[\"lockSet:*\", \"locked:*\"]",
	};
	stopTrace(t, "events", &expect);
}


int main(int argc, char *argv[])
{
	test_t t = {
		.outDir = (argc > 1) ? argv[1] : "/test_perf_filter",
		.self = getpid(),
	};
	int cmdPipe[2], pidPipe[2];

	if (mkdir(t.outDir, 0777) < 0 && errno != EEXIST) {
		fail("mkdir %s: %s", t.outDir, strerror(errno));
	}
	if (pipe(cmdPipe) < 0 || pipe(pidPipe) < 0) {
		fail("pipe: %s", strerror(errno));
	}

	t.outsider = forkWith(outsider, cmdPipe[0], pidPipe[1]);
	t.cmdFd = cmdPipe[1];
	t.pidFd = pidPipe[0];

	scenarioInherit(&t);
	scenarioRange(&t);
	scenarioEvents(&t);

	writeAll(t.cmdFd, "q", 1);
	waitpid(t.outsider, NULL, 0);

	printf("test-perf-filter: done\n");
	return EXIT_SUCCESS;
}
