/*
 * Phoenix-RTOS
 *
 * test-sys-perf
 *
 * Test for perf subsystem
 *
 * Copyright 2025 Phoenix Systems
 * Author: Adam Greloch
 *
 * This file is part of Phoenix-RTOS.
 *
 * %LICENSE%
 */


#include <stdlib.h>
#include <errno.h>
#include <limits.h>
#include <string.h>
#include <unistd.h>
#include <sys/perf.h>

#include <unity_fixture.h>


#define BUF_SIZE 64

static char buf[BUF_SIZE];


TEST_GROUP(perf_test_common);
TEST_GROUP(perf_test_trace);


static void emit_kernel_events(void)
{
	for (size_t rep = 0; rep < 100; rep++) {
		usleep(1);
	}
}


static void read_events(perf_mode_t mode, size_t nchans)
{
	size_t total = 0;
	int rv;
	for (size_t chan = 0; chan < nchans; chan++) {
		rv = perf_read(mode, buf, BUF_SIZE, chan);
		TEST_ASSERT_GREATER_OR_EQUAL_INT(0, rv);
		total += rv;
	}
	TEST_ASSERT_GREATER_THAN_size_t(0, total);
}


/*
 *--------------------------------- invalid params tests -----------------------------------*
 */


TEST_SETUP(perf_test_common)
{
}


TEST_TEAR_DOWN(perf_test_common)
{
}


TEST(perf_test_common, invalid_mode)
{
	TEST_ASSERT_EQUAL_INT(-ENOSYS, perf_start(-1, 0, NULL, 0));
	TEST_ASSERT_EQUAL_INT(-ENOSYS, perf_read(-1, buf, BUF_SIZE, 0));
	TEST_ASSERT_EQUAL_INT(-ENOSYS, perf_stop(-1));
	TEST_ASSERT_EQUAL_INT(-ENOSYS, perf_finish(-1));
}


TEST(perf_test_common, invalid_calls_when_perf_off)
{
	for (perf_mode_t mode = 0; mode < perf_mode_count; mode++) {
		TEST_ASSERT_EQUAL_INT(-EINVAL, perf_read(mode, buf, BUF_SIZE, 0));

		/* may be -EINVAL or -ENOSYS depending whether mode supports perf_stop */
		TEST_ASSERT_LESS_THAN_INT(0, perf_stop(mode));

		TEST_ASSERT_EQUAL_INT(-EINVAL, perf_finish(mode));
	}
}


TEST(perf_test_common, start_read_finish)
{
	int rv;

	for (perf_mode_t mode = 0; mode < perf_mode_count; mode++) {
		for (size_t rep = 0; rep < 5; rep++) {
			rv = perf_start(mode, 0, NULL, 0);
			if (rv <= 0) {
				TEST_ASSERT_EQUAL_INT(-ENOSYS, rv);
				break;
			}
			else {
				emit_kernel_events();
				read_events(mode, rv);
				TEST_ASSERT_EQUAL_INT(EOK, perf_finish(mode));
			}
		}
	}
}


/*
 *--------------------------------- perf_mode_trace tests ---------------------------------*
 */


TEST_SETUP(perf_test_trace)
{
}


TEST_TEAR_DOWN(perf_test_trace)
{
}


TEST(perf_test_trace, trace_start_stop_finish)
{
	int rv;

	for (size_t rep = 0; rep < 5; rep++) {
		rv = perf_start(perf_mode_trace, 0, NULL, 0);
		if (rv <= 0) {
			TEST_ASSERT_EQUAL_INT(-ENOSYS, rv);
			TEST_IGNORE_MESSAGE("RTT perf target untestable on CI");
		}
		usleep(100);
		emit_kernel_events();
		TEST_ASSERT_GREATER_THAN_INT(0, perf_stop(perf_mode_trace));
		read_events(perf_mode_trace, rv);
		TEST_ASSERT_EQUAL_INT(EOK, perf_finish(perf_mode_trace));
	}
}


/* Starts a trace limited to the ranges, or returns the error. Ignores the test on RTT targets. */
static int start_ranges(const trace_range_t *ranges, size_t sz)
{
	int rv = perf_start(perf_mode_trace, 0, (void *)ranges, sz);
	if (rv == -ENOSYS) {
		TEST_IGNORE_MESSAGE("RTT perf target untestable on CI");
	}
	return rv;
}


TEST(perf_test_trace, ranges_invalid)
{
	trace_range_t one = { 1, 1 };
	trace_range_t reversed = { 5, 3 };
	trace_range_t negative = { -1, 1 };
	trace_range_t tooMany[PERF_TRACE_MAX_RANGES + 1];

	for (size_t i = 0; i < sizeof(tooMany) / sizeof(tooMany[0]); i++) {
		tooMany[i].lo = 1;
		tooMany[i].hi = INT_MAX;
	}

	/* Not a whole number of ranges */
	TEST_ASSERT_EQUAL_INT(-EINVAL, start_ranges(&one, sizeof(one) - 1));
	/* No array */
	TEST_ASSERT_EQUAL_INT(-EINVAL, start_ranges(NULL, sizeof(one)));
	TEST_ASSERT_EQUAL_INT(-EINVAL, start_ranges(&reversed, sizeof(reversed)));
	TEST_ASSERT_EQUAL_INT(-EINVAL, start_ranges(&negative, sizeof(negative)));
	TEST_ASSERT_EQUAL_INT(-EINVAL, start_ranges(tooMany, sizeof(tooMany)));

	/* None of these started a trace */
	TEST_ASSERT_EQUAL_INT(-EINVAL, perf_finish(perf_mode_trace));
}


TEST(perf_test_trace, ranges_missing_pid)
{
	/* A single pid must exist, a wider range may match nothing */
	trace_range_t missing = { INT_MAX - 1, INT_MAX - 1 };
	trace_range_t empty = { INT_MAX - 1, INT_MAX };

	TEST_ASSERT_EQUAL_INT(-ESRCH, start_ranges(&missing, sizeof(missing)));
	TEST_ASSERT_EQUAL_INT(-EINVAL, perf_finish(perf_mode_trace));

	TEST_ASSERT_GREATER_THAN_INT(0, start_ranges(&empty, sizeof(empty)));
	TEST_ASSERT_EQUAL_INT(EOK, perf_finish(perf_mode_trace));
}


TEST(perf_test_trace, ranges_start_stop_finish)
{
	trace_range_t ranges[] = { { getpid(), getpid() }, { 1, 1 } };
	int rv;

	for (size_t rep = 0; rep < 5; rep++) {
		rv = start_ranges(ranges, sizeof(ranges));
		TEST_ASSERT_GREATER_THAN_INT(0, rv);
		usleep(100);
		emit_kernel_events();
		TEST_ASSERT_GREATER_THAN_INT(0, perf_stop(perf_mode_trace));
		read_events(perf_mode_trace, rv);
		TEST_ASSERT_EQUAL_INT(EOK, perf_finish(perf_mode_trace));
	}
}


TEST(perf_test_trace, events_excluded)
{
	int rv;

	/* Groups beyond PERF_TRACE_EVENTS_ALL are invalid, also on RTT targets (checked before the buffer starts) */
	TEST_ASSERT_EQUAL_INT(-EINVAL, perf_start(perf_mode_trace, PERF_TRACE_FLAG_EXCLUDE(PERF_TRACE_EVENTS_ALL + 1U), NULL, 0));
	TEST_ASSERT_EQUAL_INT(-EINVAL, perf_finish(perf_mode_trace));

	/* Excluding every group still records the metadata */
	for (unsigned int groups = 0; groups <= PERF_TRACE_EVENTS_ALL; groups += PERF_TRACE_EVENTS_ALL) {
		rv = perf_start(perf_mode_trace, PERF_TRACE_FLAG_EXCLUDE(groups), NULL, 0);
		if (rv == -ENOSYS) {
			TEST_IGNORE_MESSAGE("RTT perf target untestable on CI");
		}
		TEST_ASSERT_GREATER_THAN_INT(0, rv);
		emit_kernel_events();
		TEST_ASSERT_GREATER_THAN_INT(0, perf_stop(perf_mode_trace));
		read_events(perf_mode_trace, rv);
		TEST_ASSERT_EQUAL_INT(EOK, perf_finish(perf_mode_trace));
	}
}


/*
///////////////////////////////////////////////////////////////////////////////////////////////
*/


TEST_GROUP_RUNNER(perf_test_common)
{
	RUN_TEST_CASE(perf_test_common, invalid_mode);
	RUN_TEST_CASE(perf_test_common, invalid_calls_when_perf_off);
	RUN_TEST_CASE(perf_test_common, start_read_finish);
}


TEST_GROUP_RUNNER(perf_test_trace)
{
	RUN_TEST_CASE(perf_test_trace, trace_start_stop_finish);
	RUN_TEST_CASE(perf_test_trace, ranges_invalid);
	RUN_TEST_CASE(perf_test_trace, ranges_missing_pid);
	RUN_TEST_CASE(perf_test_trace, ranges_start_stop_finish);
	RUN_TEST_CASE(perf_test_trace, events_excluded);
}


void runner(void)
{
	RUN_TEST_GROUP(perf_test_common);
	RUN_TEST_GROUP(perf_test_trace);
}


int main(int argc, char *argv[])
{
	return (UnityMain(argc, (const char **)argv, runner) == 0) ? EXIT_SUCCESS : EXIT_FAILURE;
}
