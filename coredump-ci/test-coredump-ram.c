/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * coredump-ci - coredump server with RAM and CONSOLE outputs, for the real reboot test
 *
 * The dump is kept at a fixed physical address given by the harness (see coredump_ram.py), as it has to be found again
 * after reboot. Everything needed is in a single program - two don't fit into stm32l4x6 app loading area.
 *
 * Copyright 2026 Phoenix Systems
 * Author: Jakub Klimek
 *
 * This file is part of Phoenix-RTOS.
 *
 * %LICENSE%
 */

#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/reboot.h>
#include <sys/threads.h>

#include <coredumpsrv/coredump.h>
#include <coredumpsrv/outputs/console.h>
#include <coredumpsrv/outputs/ram.h>


#define NAME "test-coredump-ram"

/* The same as the standalone and builtin servers */
#define PRIO 30


static uint8_t pattern(size_t i)
{
	return (uint8_t)(0xa5U ^ i ^ (i >> 8));
}


static void *mapMem(const char *addr, size_t size)
{
	unsigned long long paddr = strtoull(addr, NULL, 0);
#ifdef NOMMU
	/* Belongs to a map available to the program */
	(void)size;
	return (void *)(uintptr_t)paddr;
#else
	size_t page = sysconf(_SC_PAGESIZE);
	void *mem = mmap(NULL, (size + page - 1) & ~(page - 1), PROT_READ | PROT_WRITE,
			MAP_SHARED | MAP_ANONYMOUS | MAP_PHYSMEM | MAP_UNCACHED, -1, (off_t)paddr);
	if (mem == MAP_FAILED) {
		perror(NAME ": mmap");
		exit(EXIT_FAILURE);
	}
	return mem;
#endif
}


static int cmd_fill(volatile uint8_t *mem, size_t size)
{
	for (size_t i = 0; i < size; i++) {
		mem[i] = pattern(i);
	}
	printf(NAME ": filled\n");
	return EXIT_SUCCESS;
}


static int cmd_verify(const volatile uint8_t *mem, size_t size)
{
	size_t bad = 0, first = 0;

	for (size_t i = 0; i < size; i++) {
		if (mem[i] != pattern(i)) {
			if (bad == 0) {
				first = i;
			}
			bad++;
		}
	}
	printf(NAME ": verify: %zu of %zu bytes changed, first at 0x%zx\n", bad, size, first);
	return EXIT_SUCCESS;
}


static int cmd_server(void *mem, size_t size, unsigned long printSleepUs)
{
	coredump_console_opts_t consoleOpts = coredump_defaultConsoleOpts;
	const coredump_ram_opts_t ramOpts = { .mem = mem, .size = size, .resendTo = "CONSOLE" };
	int ret;

	consoleOpts.printSleepUs = printSleepUs;

	/* The library doesn't resolve symlinks and /dev/console is a symlink on some targets (e.g. mcxn94x) */
	char *consolePath = realpath(consoleOpts.path, NULL);
	if (consolePath != NULL) {
		consoleOpts.path = consolePath; /* used until exit, never freed */
	}

	(void)setPriority(PRIO);

	ret = coredump_init(NULL, &coredump_rleCodec);
	if (ret == 0) {
		ret = coredump_registerConsoleOutput(&consoleOpts, NULL);
	}
	if (ret == 0) {
		/* Resends the dump left before reboot */
		ret = coredump_registerRamOutput(&ramOpts, NULL);
	}
	if (ret == 0) {
		printf(NAME ": server started, pid %d\n", getpid());
		fflush(stdout);
		ret = coredump_serverthr();
	}
	/* Returns only on failure, e.g. EBUSY if there is another server */
	coredump_printErr("stopped", ret);
	return EXIT_FAILURE;
}


int main(int argc, char *argv[])
{
	const char *cmd = (argc > 1) ? argv[1] : "";

	if ((strcmp(cmd, "crash") == 0) && (argc == 2)) {
		abort();
	}
	if ((strcmp(cmd, "reboot") == 0) && (argc == 2)) {
		(void)reboot(PHOENIX_REBOOT_MAGIC);
		perror(NAME ": reboot");
		return EXIT_FAILURE;
	}

	if (argc >= 4) {
		size_t size = strtoul(argv[3], NULL, 0);
		void *mem = mapMem(argv[2], size);

		if (strcmp(cmd, "fill") == 0) {
			return cmd_fill(mem, size);
		}
		if (strcmp(cmd, "verify") == 0) {
			return cmd_verify(mem, size);
		}
		if ((strcmp(cmd, "server") == 0) && (argc == 5)) {
			return cmd_server(mem, size, strtoul(argv[4], NULL, 0));
		}
	}

	printf("Usage: %s crash | reboot | <fill | verify> <paddr> <size> | server <paddr> <size> <print sleep us>\n",
			argv[0]);
	return EXIT_FAILURE;
}
