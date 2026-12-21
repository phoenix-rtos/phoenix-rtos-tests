/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * gettid() cache
 *
 * Copyright 2026 Phoenix Systems
 * Author: Adam Greloch
 *
 * SPDX-License-Identifier: BSD-3-Clause
 */

#include <errno.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <unistd.h>
#include <sys/threads.h>
#include <sys/wait.h>

#include "unity_fixture.h"


static struct {
	int tid[2];
	bool owned;
	unsigned char stack[4096] __attribute__((aligned(8)));
} common;


/* The kernel, not the cache, says whether tid is a thread of this process */
static bool isOwnTid(int tid)
{
	threadinfo_t info;

	return (threadinfo(tid, PH_THREADINFO_TID, &info) == 1) && (info.tid == (unsigned int)tid) &&
			(info.pid == getpid());
}


static void recordTid(void)
{
	common.tid[0] = gettid();
	common.tid[1] = gettid();
	common.owned = isOwnTid(common.tid[0]);
}


static void rawThread(void *arg)
{
	(void)arg;

	recordTid();
	endthread();
}


static void *posixThread(void *arg)
{
	(void)arg;

	recordTid();
	return NULL;
}


TEST_GROUP(gettid);


TEST_SETUP(gettid)
{
	common.tid[0] = -1;
	common.tid[1] = -1;
	common.owned = false;
}


TEST_TEAR_DOWN(gettid)
{
}


TEST(gettid, main_thread)
{
	int tid = gettid();

	TEST_ASSERT_EQUAL_INT(tid, gettid());
	TEST_ASSERT_TRUE(isOwnTid(tid));
}


TEST(gettid, beginthreadex)
{
	handle_t tid;

	TEST_ASSERT_EQUAL_INT(0, beginthreadex(rawThread, getPriority(), common.stack, sizeof(common.stack), NULL, &tid));
	TEST_ASSERT_EQUAL_INT(tid, threadJoin(tid, 0));

	TEST_ASSERT_EQUAL_INT(tid, common.tid[0]);
	TEST_ASSERT_EQUAL_INT(tid, common.tid[1]);
	TEST_ASSERT_TRUE(common.owned);
	TEST_ASSERT_NOT_EQUAL_INT(gettid(), tid);
}


TEST(gettid, pthread)
{
	pthread_t thread;

	TEST_ASSERT_EQUAL_INT(0, pthread_create(&thread, NULL, posixThread, NULL));
	TEST_ASSERT_EQUAL_INT(0, pthread_join(thread, NULL));

	TEST_ASSERT_EQUAL_INT(common.tid[0], common.tid[1]);
	TEST_ASSERT_TRUE(common.owned);
	TEST_ASSERT_NOT_EQUAL_INT(gettid(), common.tid[0]);
}


TEST(gettid, fork)
{
	int parentTid = gettid();
	int status, childTid;
	pid_t pid;

	pid = fork();
	if ((pid < 0) && (errno == ENOSYS)) {
		TEST_IGNORE_MESSAGE("fork() not supported");
	}
	TEST_ASSERT_GREATER_OR_EQUAL_INT(0, pid);

	if (pid == 0) {
		childTid = gettid();
		_exit(((childTid != parentTid) && (childTid == gettid()) && isOwnTid(childTid)) ? 0 : 1);
	}

	TEST_ASSERT_EQUAL_INT(pid, waitpid(pid, &status, 0));
	TEST_ASSERT_TRUE(WIFEXITED(status));
	TEST_ASSERT_EQUAL_INT(0, WEXITSTATUS(status));
	TEST_ASSERT_EQUAL_INT(parentTid, gettid());
}


TEST(gettid, vfork)
{
	int parentTid = gettid();
	int status;
	pid_t pid;

	pid = vfork();
	TEST_ASSERT_GREATER_OR_EQUAL_INT(0, pid);

	if (pid == 0) {
		(void)gettid();
		_exit(0);
	}

	TEST_ASSERT_EQUAL_INT(pid, waitpid(pid, &status, 0));
	TEST_ASSERT_EQUAL_INT(parentTid, gettid());
	TEST_ASSERT_TRUE(isOwnTid(parentTid));
}


TEST_GROUP_RUNNER(gettid)
{
	RUN_TEST_CASE(gettid, main_thread);
	RUN_TEST_CASE(gettid, beginthreadex);
	RUN_TEST_CASE(gettid, pthread);
	RUN_TEST_CASE(gettid, fork);
	RUN_TEST_CASE(gettid, vfork);
}


static void runner(void)
{
	RUN_TEST_GROUP(gettid);
}


int main(int argc, char *argv[])
{
	return (UnityMain(argc, (const char **)argv, runner) == 0) ? EXIT_SUCCESS : EXIT_FAILURE;
}
