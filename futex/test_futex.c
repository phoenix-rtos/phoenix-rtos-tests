/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * Futex based synchronization primitives
 *
 * Copyright 2026 Phoenix Systems
 * Author: Adam Greloch
 *
 * SPDX-License-Identifier: BSD-3-Clause
 */

#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>
#include <sys/futex.h>
#include <sys/threads.h>
#include <sys/wait.h>

#include "unity_fixture.h"


#define WORKERS      4
#define WORKER_ITERS 500
#define SPIN_LIMIT   200000000UL
#define PRIO_MAIN    1
#define PRIO_HIGH    2
#define PRIO_MEDIUM  4
#define PRIO_LOW     6


static struct {
	pthread_mutex_t m;
	pthread_cond_t c;
	pthread_rwlock_t rw;
	volatile int locked;
	volatile int release;
	volatile int done;
	volatile int spinnerGaveUp;
	volatile int woken;
	int err;
	unsigned int counter;
	unsigned char stack[3][4096] __attribute__((aligned(8)));
} common;


static uint32_t word(void)
{
	return __atomic_load_n(&common.m.futex, __ATOMIC_ACQUIRE);
}


static void initMutex(int type, int protocol, int robust)
{
	pthread_mutexattr_t attr;

	TEST_ASSERT_EQUAL_INT(0, pthread_mutexattr_init(&attr));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutexattr_settype(&attr, type));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutexattr_setprotocol(&attr, protocol));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutexattr_setrobust(&attr, robust));
	if (protocol == PTHREAD_PRIO_PROTECT) {
		TEST_ASSERT_EQUAL_INT(0, pthread_mutexattr_setprioceiling(&attr, sched_get_priority_max(SCHED_RR)));
	}
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_init(&common.m, &attr));
}


/* CLOCK_REALTIME deadline 10 ms from now */
static void soon(struct timespec *ts)
{
	clock_gettime(CLOCK_REALTIME, ts);
	ts->tv_nsec += 10 * 1000 * 1000;
	if (ts->tv_nsec >= 1000 * 1000 * 1000) {
		ts->tv_sec++;
		ts->tv_nsec -= 1000 * 1000 * 1000;
	}
}


/* Locks common.m, then holds it until common.release is set */
static void holder(void *arg)
{
	(void)arg;

	pthread_mutex_lock(&common.m);
	common.locked = 1;
	while (common.release == 0) {
		usleep(1000);
	}
	common.err = pthread_mutex_unlock(&common.m);
	endthread();
}


static int startHolder(int prio, void *stack)
{
	handle_t tid;

	common.locked = 0;
	common.release = 0;
	if (beginthreadex(holder, prio, stack, sizeof(common.stack[0]), NULL, &tid) < 0) {
		return -1;
	}
	while (common.locked == 0) {
		usleep(1000);
	}

	return tid;
}


static void stopHolder(int tid)
{
	common.release = 1;
	TEST_ASSERT_EQUAL_INT(tid, threadJoin(tid, 0));
	TEST_ASSERT_EQUAL_INT(0, common.err);
}


static void *worker(void *arg)
{
	(void)arg;

	for (int i = 0; i < WORKER_ITERS; i++) {
		pthread_mutex_lock(&common.m);
		common.counter++;
		sched_yield();
		pthread_mutex_unlock(&common.m);
	}

	return NULL;
}


static void highWaiter(void *arg)
{
	(void)arg;

	common.err = pthread_mutex_lock(&common.m);
	common.done = 1;
	pthread_mutex_unlock(&common.m);
	endthread();
}


static void spinner(void *arg)
{
	unsigned long i;

	(void)arg;

	for (i = 0; (i < SPIN_LIMIT) && (common.done == 0); i++) {
	}
	common.spinnerGaveUp = (common.done == 0) ? 1 : 0;
	endthread();
}


static void *diesHolding(void *arg)
{
	(void)arg;

	pthread_mutex_lock(&common.m);
	return NULL;
}


static void *condWaiter(void *arg)
{
	(void)arg;

	pthread_mutex_lock(&common.m);
	common.counter++;
	while (common.release == 0) {
		pthread_cond_wait(&common.c, &common.m);
	}
	common.woken++;
	pthread_mutex_unlock(&common.m);

	return NULL;
}


static void *reader(void *arg)
{
	(void)arg;

	pthread_rwlock_rdlock(&common.rw);
	__atomic_add_fetch(&common.counter, 1, __ATOMIC_SEQ_CST);
	while (common.release == 0) {
		usleep(1000);
	}
	pthread_rwlock_unlock(&common.rw);

	return NULL;
}


static void prepareLock(void)
{
	pthread_mutex_lock(&common.m);
}


static void parentUnlock(void)
{
	pthread_mutex_unlock(&common.m);
}


static void childUnlock(void)
{
	common.err = pthread_mutex_unlock(&common.m);
}


static void *mallocChurn(void *arg)
{
	(void)arg;

	while (__atomic_load_n(&common.release, __ATOMIC_RELAXED) == 0) {
		free(malloc(64));
	}

	return NULL;
}


TEST_GROUP(futex);


TEST_SETUP(futex)
{
	common.m = (pthread_mutex_t)PTHREAD_MUTEX_INITIALIZER;
	common.c = (pthread_cond_t)PTHREAD_COND_INITIALIZER;
	common.rw = (pthread_rwlock_t)PTHREAD_RWLOCK_INITIALIZER;
	common.done = 0;
	common.spinnerGaveUp = 0;
	common.woken = 0;
	common.release = 0;
	common.err = -1;
	common.counter = 0;
}


TEST_TEAR_DOWN(futex)
{
}


TEST(futex, uncontended_stays_in_userspace)
{
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_HEX32(gettid(), word());
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_HEX32(0, word());
}


TEST(futex, types)
{
	initMutex(PTHREAD_MUTEX_ERRORCHECK, PTHREAD_PRIO_INHERIT, PTHREAD_MUTEX_STALLED);
	TEST_ASSERT_EQUAL_INT(EPERM, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(EDEADLK, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(EBUSY, pthread_mutex_trylock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));

	initMutex(PTHREAD_MUTEX_RECURSIVE, PTHREAD_PRIO_NONE, PTHREAD_MUTEX_STALLED);
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_trylock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_HEX32(gettid(), word());
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_HEX32(0, word());
	TEST_ASSERT_EQUAL_INT(EPERM, pthread_mutex_unlock(&common.m));
}


TEST(futex, unlock_by_non_owner)
{
	int tid;

	initMutex(PTHREAD_MUTEX_ERRORCHECK, PTHREAD_PRIO_INHERIT, PTHREAD_MUTEX_STALLED);
	tid = startHolder(getPriority(), common.stack[0]);
	TEST_ASSERT_GREATER_THAN_INT(0, tid);
	TEST_ASSERT_EQUAL_INT(EPERM, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_INT(EBUSY, pthread_mutex_trylock(&common.m));
	stopHolder(tid);
	TEST_ASSERT_EQUAL_HEX32(0, word());
}


TEST(futex, timeout_returns_futex_to_owner)
{
	struct timespec ts;
	int tid = startHolder(getPriority(), common.stack[0]);

	TEST_ASSERT_GREATER_THAN_INT(0, tid);
	soon(&ts);
	TEST_ASSERT_EQUAL_INT(ETIMEDOUT, pthread_mutex_timedlock(&common.m, &ts));

	/* With no waiters left the owner must be able to unlock in userspace again */
	TEST_ASSERT_EQUAL_HEX32(tid, word());

	stopHolder(tid);
	TEST_ASSERT_EQUAL_HEX32(0, word());
}


TEST(futex, mutual_exclusion)
{
	pthread_t threads[WORKERS];

	for (int i = 0; i < WORKERS; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_create(&threads[i], NULL, worker, NULL));
	}
	for (int i = 0; i < WORKERS; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_join(threads[i], NULL));
	}

	TEST_ASSERT_EQUAL_UINT(WORKERS * WORKER_ITERS, common.counter);
	TEST_ASSERT_EQUAL_HEX32(0, word());
}


TEST(futex, no_inherit)
{
	pthread_t threads[WORKERS];
	struct timespec ts;
	int tid;

	initMutex(PTHREAD_MUTEX_NORMAL, PTHREAD_PRIO_NONE, PTHREAD_MUTEX_STALLED);

	for (int i = 0; i < WORKERS; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_create(&threads[i], NULL, worker, NULL));
	}
	for (int i = 0; i < WORKERS; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_join(threads[i], NULL));
	}
	TEST_ASSERT_EQUAL_UINT(WORKERS * WORKER_ITERS, common.counter);
	TEST_ASSERT_EQUAL_HEX32(0, word());

	tid = startHolder(getPriority(), common.stack[0]);
	TEST_ASSERT_GREATER_THAN_INT(0, tid);
	soon(&ts);
	TEST_ASSERT_EQUAL_INT(ETIMEDOUT, pthread_mutex_timedlock(&common.m, &ts));
	stopHolder(tid);
	TEST_ASSERT_EQUAL_HEX32(0, word());
}


/*
 * On a single cpu the medium priority spinner starves the low priority holder,
 * unless the holder inherits the priority of the high priority waiter.
 */
TEST(futex, priority_inheritance)
{
	int prio = getPriority();
	handle_t low, high, medium;

	TEST_ASSERT_EQUAL_INT(0, setPriority(PRIO_MAIN));

	low = startHolder(PRIO_LOW, common.stack[0]);
	TEST_ASSERT_GREATER_THAN_INT(0, low);

	TEST_ASSERT_EQUAL_INT(0, beginthreadex(highWaiter, PRIO_HIGH, common.stack[1], sizeof(common.stack[1]), NULL, &high));
	while ((word() & PH_FUTEX_WAITERS) == 0U) {
		usleep(1000);
	}

	TEST_ASSERT_EQUAL_INT(0, beginthreadex(spinner, PRIO_MEDIUM, common.stack[2], sizeof(common.stack[2]), NULL, &medium));
	common.release = 1;

	TEST_ASSERT_EQUAL_INT(high, threadJoin(high, 0));
	TEST_ASSERT_EQUAL_INT(medium, threadJoin(medium, 0));
	TEST_ASSERT_EQUAL_INT(low, threadJoin(low, 0));
	TEST_ASSERT_EQUAL_INT(0, setPriority(prio));

	TEST_ASSERT_EQUAL_INT(0, common.spinnerGaveUp);
	TEST_ASSERT_EQUAL_INT(1, common.done);
	TEST_ASSERT_EQUAL_HEX32(0, word());
}


TEST(futex, priority_ceiling)
{
	int ceiling, old, tid;

	initMutex(PTHREAD_MUTEX_NORMAL, PTHREAD_PRIO_PROTECT, PTHREAD_MUTEX_STALLED);
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_getprioceiling(&common.m, &ceiling));
	TEST_ASSERT_EQUAL_INT(sched_get_priority_max(SCHED_RR), ceiling);

	/* The kernel holds it for the whole time it is locked */
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_HEX32(gettid() | PH_FUTEX_WAITERS, word());
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_HEX32(0, word());

	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_setprioceiling(&common.m, ceiling - 1, &old));
	TEST_ASSERT_EQUAL_INT(ceiling, old);

	tid = startHolder(getPriority(), common.stack[0]);
	TEST_ASSERT_GREATER_THAN_INT(0, tid);
	TEST_ASSERT_EQUAL_INT(EBUSY, pthread_mutex_trylock(&common.m));
	stopHolder(tid);
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_destroy(&common.m));
}


TEST(futex, robust)
{
	pthread_t thread;

	initMutex(PTHREAD_MUTEX_NORMAL, PTHREAD_PRIO_INHERIT, PTHREAD_MUTEX_ROBUST);
	TEST_ASSERT_EQUAL_INT(0, pthread_create(&thread, NULL, diesHolding, NULL));
	TEST_ASSERT_EQUAL_INT(0, pthread_join(thread, NULL));

	TEST_ASSERT_EQUAL_INT(EOWNERDEAD, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_INT(ENOTRECOVERABLE, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_destroy(&common.m));

	initMutex(PTHREAD_MUTEX_NORMAL, PTHREAD_PRIO_INHERIT, PTHREAD_MUTEX_ROBUST);
	TEST_ASSERT_EQUAL_INT(0, pthread_create(&thread, NULL, diesHolding, NULL));
	TEST_ASSERT_EQUAL_INT(0, pthread_join(thread, NULL));

	TEST_ASSERT_EQUAL_INT(EOWNERDEAD, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_consistent(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_destroy(&common.m));
}


TEST(futex, dead_owner_releases)
{
	common.m.futex = PH_FUTEX_TID_MASK - 1U;
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_HEX32(gettid(), word());
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
}


TEST(futex, invalid_address)
{
	uint32_t words[2] = { 0, 0 };
	uint32_t *misaligned = (uint32_t *)((char *)words + 1);

	TEST_ASSERT_EQUAL_INT(-EINVAL, phFutexLock(NULL, 0, 0, PH_CLOCK_MONOTONIC));
	TEST_ASSERT_EQUAL_INT(-EINVAL, phFutexLock(misaligned, 0, 0, PH_CLOCK_MONOTONIC));
	TEST_ASSERT_EQUAL_INT(-EINVAL, phFutexUnlock(NULL));
	TEST_ASSERT_EQUAL_INT(-EINVAL, phFutexWait(NULL, 0, 0, PH_CLOCK_MONOTONIC));
	TEST_ASSERT_EQUAL_INT(-EINVAL, phFutexWait(misaligned, 0, 0, PH_CLOCK_MONOTONIC));
	TEST_ASSERT_EQUAL_INT(-EINVAL, phFutexWake(misaligned, 1));
	TEST_ASSERT_EQUAL_INT(-EAGAIN, phFutexWait(&words[0], 1, 0, PH_CLOCK_MONOTONIC));
	TEST_ASSERT_EQUAL_INT(-ETIME, phFutexWait(&words[0], 0, 1000, PH_CLOCK_RELATIVE));
	TEST_ASSERT_EQUAL_INT(0, phFutexWake(&words[0], 1));
}


TEST(futex, cond_signal_and_broadcast)
{
	pthread_t threads[WORKERS];

	for (int i = 0; i < WORKERS; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_create(&threads[i], NULL, condWaiter, NULL));
	}
	while (__atomic_load_n(&common.counter, __ATOMIC_SEQ_CST) != WORKERS) {
		usleep(1000);
	}

	pthread_mutex_lock(&common.m);
	common.release = 1;
	pthread_cond_broadcast(&common.c);
	pthread_mutex_unlock(&common.m);

	for (int i = 0; i < WORKERS; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_join(threads[i], NULL));
	}
	TEST_ASSERT_EQUAL_INT(WORKERS, common.woken);
	TEST_ASSERT_EQUAL_UINT(0, common.c.waiters);
}


TEST(futex, cond_timeout_relocks)
{
	struct timespec ts;

	soon(&ts);

	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_lock(&common.m));
	TEST_ASSERT_EQUAL_INT(ETIMEDOUT, pthread_cond_timedwait(&common.c, &common.m, &ts));
	TEST_ASSERT_EQUAL_HEX32(gettid(), word());
	TEST_ASSERT_EQUAL_INT(0, pthread_mutex_unlock(&common.m));
}


/* Drivers signal from interrupts before the waiter sleeps, as kernel conds allowed */
TEST(futex, handle_cond_signal_is_sticky)
{
	handle_t m, c;

	TEST_ASSERT_EQUAL_INT(0, mutexCreate(&m));
	TEST_ASSERT_EQUAL_INT(0, condCreate(&c));

	TEST_ASSERT_EQUAL_INT(0, mutexLock(m));
	TEST_ASSERT_EQUAL_INT(-ETIME, condWait(c, m, 1000));
	TEST_ASSERT_EQUAL_INT(0, condSignal(c));
	TEST_ASSERT_EQUAL_INT(0, condWait(c, m, 0));
	TEST_ASSERT_EQUAL_INT(-ETIME, condWait(c, m, 1000));
	TEST_ASSERT_EQUAL_INT(-EBUSY, mutexTry(m));
	TEST_ASSERT_EQUAL_INT(0, mutexUnlock(m));
	TEST_ASSERT_EQUAL_INT(0, mutexTry(m));
	TEST_ASSERT_EQUAL_INT(0, mutexUnlock(m));

	TEST_ASSERT_EQUAL_INT(0, resourceDestroy(c));
	TEST_ASSERT_EQUAL_INT(0, resourceDestroy(m));
	TEST_ASSERT_EQUAL_INT(-EINVAL, mutexLock(m));
	TEST_ASSERT_EQUAL_INT(-EINVAL, condSignal(c));
	TEST_ASSERT_EQUAL_INT(-EINVAL, resourceDestroy(m));
}


TEST(futex, rwlock)
{
	pthread_t threads[2];

	TEST_ASSERT_EQUAL_INT(EPERM, pthread_rwlock_unlock(&common.rw));

	for (int i = 0; i < 2; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_create(&threads[i], NULL, reader, NULL));
	}
	while (__atomic_load_n(&common.counter, __ATOMIC_SEQ_CST) != 2U) {
		usleep(1000);
	}

	TEST_ASSERT_EQUAL_INT(EBUSY, pthread_rwlock_trywrlock(&common.rw));
	TEST_ASSERT_EQUAL_INT(0, pthread_rwlock_tryrdlock(&common.rw));
	TEST_ASSERT_EQUAL_INT(0, pthread_rwlock_unlock(&common.rw));

	common.release = 1;
	for (int i = 0; i < 2; i++) {
		TEST_ASSERT_EQUAL_INT(0, pthread_join(threads[i], NULL));
	}

	TEST_ASSERT_EQUAL_INT(0, pthread_rwlock_wrlock(&common.rw));
	TEST_ASSERT_EQUAL_INT(EBUSY, pthread_rwlock_tryrdlock(&common.rw));
	TEST_ASSERT_EQUAL_INT(0, pthread_rwlock_unlock(&common.rw));
	TEST_ASSERT_EQUAL_INT(0, pthread_rwlock_destroy(&common.rw));
}


TEST(futex, handle_table_grows)
{
	/* Spans the first few chunks of the handle table */
	static handle_t h[300];
	unsigned int i;

	for (i = 0; i < sizeof(h) / sizeof(h[0]); i++) {
		TEST_ASSERT_EQUAL_INT(0, mutexCreate(&h[i]));
		TEST_ASSERT_EQUAL_INT(0, mutexLock(h[i]));
	}

	for (i = 0; i < sizeof(h) / sizeof(h[0]); i++) {
		TEST_ASSERT_EQUAL_INT(-EBUSY, mutexTry(h[i]));
		TEST_ASSERT_EQUAL_INT(0, mutexUnlock(h[i]));
		TEST_ASSERT_EQUAL_INT(0, resourceDestroy(h[i]));
	}
}


TEST(futex, fork)
{
	handle_t h;
	int status;
	pid_t pid;

	TEST_ASSERT_EQUAL_INT(0, mutexCreate(&h));
	TEST_ASSERT_EQUAL_INT(0, mutexLock(h));
	TEST_ASSERT_EQUAL_INT(0, pthread_atfork(prepareLock, parentUnlock, childUnlock));

	pid = fork();
	if ((pid < 0) && (errno == ENOSYS)) {
		mutexUnlock(h);
		TEST_IGNORE_MESSAGE("fork() not supported");
	}
	TEST_ASSERT_GREATER_OR_EQUAL_INT(0, pid);

	if (pid == 0) {
		/* Handle mutexes start unlocked, the atfork one is unlocked by the new TID */
		_exit(((common.err == 0) && (word() == 0U) && (mutexTry(h) == 0)) ? 0 : 1);
	}

	TEST_ASSERT_EQUAL_INT(pid, waitpid(pid, &status, 0));
	TEST_ASSERT_TRUE(WIFEXITED(status));
	TEST_ASSERT_EQUAL_INT(0, WEXITSTATUS(status));
	TEST_ASSERT_EQUAL_HEX32(0, word());
	TEST_ASSERT_EQUAL_INT(0, mutexUnlock(h));
	TEST_ASSERT_EQUAL_INT(0, resourceDestroy(h));
}


TEST(futex, fork_malloc)
{
	pthread_t thread;
	int status;
	pid_t pid;

	TEST_ASSERT_EQUAL_INT(0, pthread_create(&thread, NULL, mallocChurn, NULL));

	/* Forks while another thread may hold the malloc() lock */
	for (int i = 0; i < 20; i++) {
		pid = fork();
		if ((pid < 0) && (errno == ENOSYS)) {
			break;
		}
		TEST_ASSERT_GREATER_OR_EQUAL_INT(0, pid);

		if (pid == 0) {
			free(malloc(64));
			_exit(0);
		}

		TEST_ASSERT_EQUAL_INT(pid, waitpid(pid, &status, 0));
		TEST_ASSERT_TRUE(WIFEXITED(status));
		TEST_ASSERT_EQUAL_INT(0, WEXITSTATUS(status));
	}

	common.release = 1;
	TEST_ASSERT_EQUAL_INT(0, pthread_join(thread, NULL));
	if (pid < 0) {
		TEST_IGNORE_MESSAGE("fork() not supported");
	}
}


TEST_GROUP_RUNNER(futex)
{
	RUN_TEST_CASE(futex, uncontended_stays_in_userspace);
	RUN_TEST_CASE(futex, types);
	RUN_TEST_CASE(futex, unlock_by_non_owner);
	RUN_TEST_CASE(futex, timeout_returns_futex_to_owner);
	RUN_TEST_CASE(futex, mutual_exclusion);
	RUN_TEST_CASE(futex, no_inherit);
	RUN_TEST_CASE(futex, priority_inheritance);
	RUN_TEST_CASE(futex, priority_ceiling);
	RUN_TEST_CASE(futex, robust);
	RUN_TEST_CASE(futex, dead_owner_releases);
	RUN_TEST_CASE(futex, invalid_address);
	RUN_TEST_CASE(futex, cond_signal_and_broadcast);
	RUN_TEST_CASE(futex, cond_timeout_relocks);
	RUN_TEST_CASE(futex, handle_cond_signal_is_sticky);
	RUN_TEST_CASE(futex, rwlock);
	RUN_TEST_CASE(futex, handle_table_grows);
	RUN_TEST_CASE(futex, fork);
	RUN_TEST_CASE(futex, fork_malloc);
}


static void runner(void)
{
	RUN_TEST_GROUP(futex);
}


int main(int argc, char *argv[])
{
	return (UnityMain(argc, (const char **)argv, runner) == 0) ? EXIT_SUCCESS : EXIT_FAILURE;
}
