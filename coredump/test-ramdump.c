/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * coredump - server with RAM and CONSOLE outputs for RAM output tests
 *
 * Reboot is simulated by restarting the server: memory for the dump belongs to another process ("mem"), which keeps it
 * allocated, and the server accesses it by its physical address.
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
#include <sys/threads.h>

#include <coredumpsrv/coredump.h>
#include <coredumpsrv/ctrl.h>
#include <coredumpsrv/outputs/console.h>
#include <coredumpsrv/outputs/ram.h>


#define PRIO 30

/* sizeof(ram_hdr_t) in libcoredumpsrv/outputs/ram.c */
#define RAM_HDR_SIZE 16

#define CHECK_RET(expr, expected) \
	do { \
		int ret_ = (expr); \
		if (ret_ != (expected)) { \
			printf("test-ramdump: %s returned %d, expected %d\n", #expr, ret_, (expected)); \
			return EXIT_FAILURE; \
		} \
	} while (0)


static uint8_t ctrlStack[4096] __attribute__((aligned(16)));


static size_t pageAlign(size_t size)
{
	size_t page = sysconf(_SC_PAGESIZE);
	return (size + page - 1) & ~(page - 1);
}


/* Allocates memory, fills it with a pattern (content is random after power-up) and keeps it until killed */
static int cmd_mem(size_t size)
{
	uint8_t *mem = mmap(NULL, pageAlign(size), PROT_READ | PROT_WRITE,
			MAP_PRIVATE | MAP_ANONYMOUS | MAP_CONTIGUOUS | MAP_UNCACHED, -1, 0);
	if (mem == MAP_FAILED) {
		perror("test-ramdump: mmap");
		return EXIT_FAILURE;
	}
	for (size_t i = 0; i < size; i++) {
		((volatile uint8_t *)mem)[i] = (uint8_t)(0xa5 ^ i);
	}

	printf("test-ramdump: memory 0x%llx\n", (unsigned long long)va2pa(mem));
	fflush(stdout);
	for (;;) {
		sleep(1000);
	}
}


static void *mapMem(const char *addr, size_t size)
{
	unsigned long long paddr = strtoull(addr, NULL, 0);
#ifdef NOMMU
	(void)size;
	return (void *)(uintptr_t)paddr;
#else
	void *mem = mmap(NULL, pageAlign(size), PROT_READ | PROT_WRITE,
			MAP_SHARED | MAP_ANONYMOUS | MAP_PHYSMEM | MAP_UNCACHED, -1, (off_t)paddr);
	if (mem == MAP_FAILED) {
		perror("test-ramdump: mmap");
		exit(EXIT_FAILURE);
	}
	return mem;
#endif
}


static int cmd_flip(const char *addr, size_t offs)
{
	volatile uint8_t *mem = mapMem(addr, offs + 1);

	mem[offs] ^= 0x01;
	printf("test-ramdump: flipped 0x%zx\n", offs);
	return EXIT_SUCCESS;
}


static int cmd_server(const char *addr, size_t size, const char *resendTo, const char *order, unsigned long printSleep)
{
	coredump_console_opts_t consoleOpts = coredump_defaultConsoleOpts;
	const coredump_ram_opts_t ramOpts = {
		.mem = mapMem(addr, size),
		.size = size,
		.resendTo = (strcmp(resendTo, "-") != 0) ? resendTo : NULL,
	};
	int ramFirst = (strcmp(order, "ram-first") == 0) ? 1 : 0;

	consoleOpts.printSleepUs = printSleep;

	/* The library doesn't resolve symlinks and /dev/console is a symlink on some targets (e.g. mcxn94x) */
	char *consolePath = realpath(consoleOpts.path, NULL);
	if (consolePath != NULL) {
		consoleOpts.path = consolePath; /* used until exit, never freed */
	}

	CHECK_RET(coredump_init(NULL, &coredump_rleCodec), 0);
	if (ramFirst != 0) {
		CHECK_RET(coredump_registerRamOutput(&ramOpts, NULL), 0);
	}
	CHECK_RET(coredump_registerConsoleOutput(&consoleOpts, NULL), 0);
	if (ramFirst == 0) {
		CHECK_RET(coredump_registerRamOutput(&ramOpts, NULL), 0);
	}

	(void)setPriority(PRIO);
	CHECK_RET(coredump_ctrlStart(PRIO, ctrlStack, sizeof(ctrlStack)), 0);

	/* Returns only on failure */
	coredump_printErr("stopped", coredump_serverthr());
	coredump_ctrlStop();
	return EXIT_FAILURE;
}


/* Validation of registration options */
static int cmd_register(void)
{
	static uint32_t mem[16];
	const coredump_ram_opts_t valid = { .mem = mem, .size = RAM_HDR_SIZE + 1, .resendTo = "CONSOLE" };
	const coredump_content_t badContent = { .memScope = COREDUMP_MEM_ALL + 1 };
	coredump_ram_opts_t opts;

	CHECK_RET(coredump_registerRamOutput(&valid, NULL), -EPERM); /* before coredump_init() */
	CHECK_RET(coredump_init(NULL, &coredump_rleCodec), 0);

	CHECK_RET(coredump_registerRamOutput(NULL, NULL), -EINVAL);
	opts = valid;
	opts.mem = NULL;
	CHECK_RET(coredump_registerRamOutput(&opts, NULL), -EINVAL);
	opts = valid;
	opts.size = 0;
	CHECK_RET(coredump_registerRamOutput(&opts, NULL), -EINVAL);
	opts.size = RAM_HDR_SIZE; /* no space for the dump */
	CHECK_RET(coredump_registerRamOutput(&opts, NULL), -EINVAL);
	opts = valid;
	opts.resendTo = "RAM"; /* to itself */
	CHECK_RET(coredump_registerRamOutput(&opts, NULL), -EINVAL);
	CHECK_RET(coredump_registerRamOutput(&valid, &badContent), -EINVAL);

	/* Failed attempts don't block the valid one, second output isn't supported */
	CHECK_RET(coredump_registerRamOutput(&valid, NULL), 0);
	CHECK_RET(coredump_registerRamOutput(&valid, NULL), -EEXIST);

	printf("test-ramdump: register OK\n");
	return EXIT_SUCCESS;
}


int main(int argc, char *argv[])
{
	const char *cmd = (argc > 1) ? argv[1] : "";

	if ((strcmp(cmd, "mem") == 0) && (argc == 3)) {
		return cmd_mem(strtoul(argv[2], NULL, 0));
	}
	if ((strcmp(cmd, "flip") == 0) && (argc == 4)) {
		return cmd_flip(argv[2], strtoul(argv[3], NULL, 0));
	}
	if ((strcmp(cmd, "server") == 0) && (argc == 7)) {
		return cmd_server(argv[2], strtoul(argv[3], NULL, 0), argv[4], argv[5], strtoul(argv[6], NULL, 0));
	}
	if ((strcmp(cmd, "register") == 0) && (argc == 2)) {
		return cmd_register();
	}

	printf("Usage: %s <command>\n", argv[0]);
	printf("  mem <size>                - allocate memory for the dump, print its physical address and keep it\n");
	printf("  flip <paddr> <offset>     - flip a bit of the memory\n");
	printf("  server <paddr> <size> <resend output | -> <ram-first | console-first> <print sleep us>\n");
	printf("  register                  - check validation of registration options\n");
	return EXIT_FAILURE;
}
