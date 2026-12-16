/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * coredump-ci - dummy program crashing in a known state
 *
 * The dump is only printed by CI, known values below allow to verify it manually
 * (with host coredump_parser and GDB).
 *
 * Copyright 2026 Phoenix Systems
 * Author: Jakub Klimek
 *
 * This file is part of Phoenix-RTOS.
 *
 * %LICENSE%
 */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>


#define MARKER_STACK 0xc0de00ffu
#define MARKER_DATA  0x22222222u
#define MARKER_BSS   0x33333333u
#define HEAP_SIZE    64


volatile uint32_t coredumpci_dataMarker = 0x11111111u;
volatile uint32_t coredumpci_bssMarker;
volatile uint8_t *coredumpci_heap;


__attribute__((noinline)) static void crash_abort(void)
{
	volatile uint32_t marker = MARKER_STACK;
	(void)marker;

	abort();
}


/* Few frames with a marker (MARKER_STACK - depth) each, crash_abort() called at the bottom */
__attribute__((noinline)) static void crash_nested(unsigned int depth)
{
	volatile uint32_t marker = MARKER_STACK - depth;
	(void)marker;

	if (depth == 0U) {
		/* Always set - the return path keeps GCC from seeing infinite recursion (crash_abort() is noreturn) */
		if (coredumpci_bssMarker == MARKER_BSS) {
			crash_abort();
		}
		return;
	}
	crash_nested(depth - 1U);
	(void)marker; /* prevent tail call */
}


/* Starts a program in background and returns - psh can't do it on targets with rootfs */
static int spawn(char *argv[])
{
	pid_t pid = vfork();
	if (pid < 0) {
		perror("test-coredump-ci: vfork");
		return EXIT_FAILURE;
	}
	if (pid == 0) {
		setsid();
		execv(argv[0], argv);
		_exit(127);
	}
	printf("test-coredump-ci: spawned %s pid %d\n", argv[0], pid);
	return EXIT_SUCCESS;
}


int main(int argc, char *argv[])
{
	if ((argc >= 3) && (strcmp(argv[1], "spawn") == 0)) {
		return spawn(&argv[2]);
	}

	if ((argc != 2) || (strcmp(argv[1], "abort") != 0)) {
		printf("Usage: %s abort | spawn <path> [args]\n", argv[0]);
		return EXIT_FAILURE;
	}

	coredumpci_dataMarker = MARKER_DATA;
	coredumpci_bssMarker = MARKER_BSS;
	coredumpci_heap = malloc(HEAP_SIZE);
	if (coredumpci_heap != NULL) {
		for (size_t i = 0; i < HEAP_SIZE; i++) {
			coredumpci_heap[i] = (uint8_t)(0xa5U ^ i);
		}
	}

	printf("test-coredump-ci: pid %d crashing\n", getpid());
	fflush(stdout);

	crash_nested(3);

	return EXIT_FAILURE;
}
