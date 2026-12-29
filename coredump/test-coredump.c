/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * coredump - crashing program for coredump server tests
 *
 * Every scenario crashes the process in a known state, which is later verified by the host harness in GDB:
 *   - each named function below is noinline, so that it's visible in backtraces,
 *   - each thread keeps a marker on its stack (MARKER_BASE + index), so that stack contents can be checked,
 *   - global, bss and heap markers are set at runtime, so that they differ from the program ELF contents.
 *
 * Copyright 2026 Phoenix Systems
 * Author: Jakub Klimek
 *
 * This file is part of Phoenix-RTOS.
 *
 * %LICENSE%
 */

#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/threads.h>
#include <phoenix/time.h>


/* noclone - GCC IPA clones (e.g. crash_recurse.constprop.0) would change function names seen in GDB */
#if defined(__clang__)
#define NOINLINE __attribute__((noinline))
#else
#define NOINLINE __attribute__((noinline, noclone))
#endif

/* Keeps value in memory (stack) and prevents the compiler from optimizing it out */
#define KEEP(var) __asm__ volatile("" : : "r"(&(var)) : "memory")

#define MARKER_BASE      0xc0de0000u
#define DATA_MARKER_INIT 0x11111111u
#define DATA_MARKER      0x22222222u
#define BSS_MARKER       0x33333333u
#define HEAP_MARKER      0xa5u
#define HEAP_SIZE        64

#define MAX_WORKERS 16

/* Stack of the thread crashing in the "stack" scenario */
#define STACK_SIZE 8192
/* Below the lowest SP used by functions moving it, has to fit data pushed there by hardware and syscall stubs */
#define STACK_SCRATCH 512
/* Not mapped on any target, aligned to not be adjusted by hardware */
#define STACK_WILD 0xdeadbee0u

/* The default is only 512 B on NOMMU, STACK_SCRATCH and the exception frame don't fit there */
#define WORKER_STACK_SIZE 2048

/* SP offset breaking ABI stack alignment, but still accepted by hardware */
#if defined(__i386__)
#define SP_MISALIGN 1
#elif defined(__arm__)
#define SP_MISALIGN 4 /* Cortex-M pads such stack on exception entry */
#elif defined(__sparc__)
#define SP_MISALIGN 4 /* register window can't be saved on such stack */
#else
#define SP_MISALIGN 8
#endif

/* Values loaded into registers by the "regs" scenario */
#define REG_VAL(n) (0x10101010u * (n))


/* Program state inspected by the harness */
volatile uint32_t coredump_dataMarker = DATA_MARKER_INIT;
volatile uint32_t coredump_bssMarker;
volatile uint8_t *volatile coredump_heap;
volatile int coredump_workerTids[MAX_WORKERS];
volatile int coredump_mainTid;
/* Registers at the syscall entry of the "syscall-regs" worker: r0-r3, r12 */
volatile uint32_t coredump_syscallRegs[5];
/* SP set by workers moving it, 0 for other ones */
volatile uintptr_t coredump_workerSps[MAX_WORKERS];


static struct {
	pthread_mutex_t lock; /* held by main, blocks "mutex" workers */
	pthread_mutex_t condLock;
	pthread_cond_t cond; /* never signalled, blocks "cond" workers */
	volatile int ready;
	volatile int go;
	volatile uint32_t spin;
} common = {
	.lock = PTHREAD_MUTEX_INITIALIZER,
	.condLock = PTHREAD_MUTEX_INITIALIZER,
	.cond = PTHREAD_COND_INITIALIZER,
};


typedef void (*worker_fn_t)(int idx);


static void prepareMemory(void)
{
	coredump_dataMarker = DATA_MARKER;
	coredump_bssMarker = BSS_MARKER;
	coredump_mainTid = gettid();

	coredump_heap = malloc(HEAP_SIZE);
	if (coredump_heap == NULL) {
		fprintf(stderr, "test-coredump: malloc failed\n");
		exit(EXIT_FAILURE);
	}
	for (size_t i = 0; i < HEAP_SIZE; i++) {
		coredump_heap[i] = HEAP_MARKER ^ (uint8_t)i;
	}
}


static void signalReady(int idx)
{
	coredump_workerTids[idx] = gettid();
	__atomic_add_fetch(&common.ready, 1, __ATOMIC_SEQ_CST);
}


static void waitReady(int n)
{
	while (__atomic_load_n(&common.ready, __ATOMIC_SEQ_CST) < n) {
		usleep(1000);
	}
	/* Give blocking workers time to actually enter their syscalls */
	usleep(50 * 1000);
}


/* Has to be the last output before the crash */
static void announceCrash(void)
{
	printf("test-coredump: crashing\n");
	fflush(stdout);
	/* Kernel prints the exception directly to UART, it would get into the output that is still being sent by the driver */
	usleep(100 * 1000);
}


/* Crash functions */


static volatile int recurseCrash = 1;


NOINLINE void crash_abort(void)
{
	volatile uint32_t marker = MARKER_BASE + 0xff;
	KEEP(marker);
	abort();
}


NOINLINE void crash_segv(void)
{
	volatile uint32_t marker = MARKER_BASE + 0xff;
	KEEP(marker);
	*(volatile uint32_t *)0 = marker;
	/* NULL may be accessible on some NOMMU targets */
	abort();
}


NOINLINE void crash_trap(void)
{
	volatile uint32_t marker = MARKER_BASE + 0xff;
	KEEP(marker);
	__builtin_trap();
}


NOINLINE void crash_simultaneous(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
	__builtin_trap();
}


/*
 * Loads REG_VAL(1..4) into given registers and executes an undefined instruction at coredump_regsFault.
 * Register names must be kept in sync with REGS in coredump_tools.py.
 */
#define CRASH_REGS(r1, r2, r3, r4, undefInsn) \
	do { \
		register unsigned long v1 __asm__(r1) = REG_VAL(1); \
		register unsigned long v2 __asm__(r2) = REG_VAL(2); \
		register unsigned long v3 __asm__(r3) = REG_VAL(3); \
		register unsigned long v4 __asm__(r4) = REG_VAL(4); \
		__asm__ volatile( \
				".global coredump_regsFault\n" \
				"coredump_regsFault:\n" undefInsn "\n" \
				: \
				: "r"(v1), "r"(v2), "r"(v3), "r"(v4) \
				: "memory"); \
	} while (0)


NOINLINE void crash_regs(void)
{
#if defined(__i386__)
	CRASH_REGS("ecx", "edx", "esi", "edi", "ud2");
#elif defined(__aarch64__)
	CRASH_REGS("x19", "x20", "x21", "x22", "udf #0");
#elif defined(__arm__)
	/* r7 (thumb frame pointer), r9 (PIC base on NOMMU) and r11 (arm frame pointer) are avoided */
	CRASH_REGS("r4", "r5", "r6", "r8", "udf #0");
#elif defined(__riscv) && (__riscv_xlen == 64)
	CRASH_REGS("s2", "s3", "s4", "s5", "unimp");
#else
	printf("test-coredump: regs scenario unsupported\n");
	fflush(stdout);
	exit(EXIT_SUCCESS);
#endif
	abort();
}


/* Sets SP and executes insn at coredump_<label>. insn may use the new SP */
#if defined(__i386__)
#define SP_SET   "movl %0, %%esp\n"
#define SP_STORE "pushl %%eax"
#define SP_TRAP  "ud2"
#define SP_SPIN  "1: jmp 1b"
#elif defined(__aarch64__)
#define SP_SET   "mov sp, %0\n"
#define SP_STORE "str x0, [sp]"
#define SP_TRAP  "udf #0"
#define SP_SPIN  "1: b 1b"
#elif defined(__arm__)
#define SP_SET   "mov sp, %0\n"
#define SP_STORE "str r0, [sp]"
#define SP_TRAP  "udf #0"
#define SP_SPIN  "1: b 1b"
#elif defined(__riscv)
#define SP_SET   "mv sp, %0\n"
#define SP_STORE "sd a0, (sp)"
#define SP_TRAP  "unimp"
#define SP_SPIN  "1: j 1b"
#elif defined(__sparc__)
#define SP_SET   "mov %0, %%sp\n"
#define SP_STORE "st %%g0, [%%sp]"
#define SP_TRAP  "unimp 0"
#define SP_SPIN  "1: ba 1b\nnop"
#else
#error "unsupported architecture"
#endif

#define SP_EXEC(sp, label, insn) \
	do { \
		__asm__ volatile( \
				SP_SET \
				".global coredump_" label "\n" \
				"coredump_" label ":\n" insn "\n" \
				: \
				: "r"(sp) \
				: "memory"); \
		__builtin_unreachable(); \
	} while (0)


/* Makes FPU context of the calling thread active - exception frames on Cortex-M are extended with it */
static void useFpu(void)
{
	static volatile float val = 1.5f;
	val = val * 1.25f;
}


/* SP inside of buf with given offset from the ABI alignment. There's STACK_SCRATCH bytes of free space below it */
static uintptr_t spInBuffer(volatile uint8_t *buf, size_t offs)
{
	return (((uintptr_t)buf + STACK_SCRATCH + 15) & ~(uintptr_t)15) + offs;
}


/* Size of a buffer for spInBuffer(). Not known by the compiler - variable size of a stack frame makes it addressed (also
 * in the debug info) by the frame pointer, so that GDB finds the caller no matter what SP is */
static volatile size_t spBufferSize = STACK_SCRATCH + 128;

static uint8_t bssStack[STACK_SIZE] __attribute__((aligned(4096)));

static struct {
	const char *kind;
	uintptr_t base; /* lowest address of the stack, area below isn't accessible in "guard" */
} crashStack;


/* Crashes with SP set according to crashStack.kind */
NOINLINE void crash_stack(void)
{
	volatile uint32_t marker = MARKER_BASE + 0xff;
	KEEP(marker);
	volatile uint8_t *buf = __builtin_alloca(spBufferSize);
	KEEP(*buf);
	const char *kind = crashStack.kind;
	int fpu = 0, store = 0;
	uintptr_t sp;

	if ((strcmp(kind, "aligned") == 0) || (strcmp(kind, "bss") == 0)) {
		sp = spInBuffer(buf, 0);
	}
	else if (strcmp(kind, "aligned-fp") == 0) {
		sp = spInBuffer(buf, 0);
		fpu = 1;
	}
	else if (strcmp(kind, "misaligned") == 0) {
		sp = spInBuffer(buf, SP_MISALIGN);
	}
	else if (strcmp(kind, "misaligned-fp") == 0) {
		sp = spInBuffer(buf, SP_MISALIGN);
		fpu = 1;
	}
	else if (strcmp(kind, "zero") == 0) {
		sp = 0;
	}
	else if (strcmp(kind, "wild") == 0) {
		sp = STACK_WILD;
	}
	else if (strcmp(kind, "top") == 0) {
		sp = crashStack.base + STACK_SIZE;
	}
	else if (strcmp(kind, "guard") == 0) {
		sp = crashStack.base - 64;
		store = 1;
	}
	else if (strcmp(kind, "pivot") == 0) {
		sp = spInBuffer(bssStack, 0);
	}
	else {
		fprintf(stderr, "test-coredump: unknown stack kind '%s'\n", kind);
		exit(EXIT_FAILURE);
	}

	printf("test-coredump: stack 0x%lx sp 0x%lx marker 0x%lx\n", (unsigned long)crashStack.base, (unsigned long)sp,
			(unsigned long)&marker);
	announceCrash();

	if (fpu != 0) {
		useFpu();
	}
	if (store != 0) {
		SP_EXEC(sp, "stackStoreFault", SP_STORE);
	}
	SP_EXEC(sp, "stackFault", SP_TRAP);
}


NOINLINE void crash_recurse(int depth)
{
	/* Each frame takes at least 128 bytes, so that limited stack dump cuts the backtrace */
	volatile uint32_t frame[32];
	for (size_t i = 0; i < sizeof(frame) / sizeof(frame[0]); i++) {
		frame[i] = MARKER_BASE + depth;
	}
	KEEP(frame);

	if (depth == 0) {
		/* Always set - the return path keeps GCC from seeing infinite recursion (crash_abort() is noreturn) */
		if (recurseCrash != 0) {
			crash_abort();
		}
		return;
	}
	crash_recurse(depth - 1);
	KEEP(frame); /* prevent tail call */
}


/* Worker threads in distinct states */


/* Blocked in a syscall */
NOINLINE void worker_sleep(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
	signalReady(idx);
	for (;;) {
		usleep(1000 * 1000);
	}
}


/* Blocked in a syscall (mutex held by main) */
NOINLINE void worker_mutex(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
	signalReady(idx);
	pthread_mutex_lock(&common.lock);
	pthread_mutex_unlock(&common.lock);
	KEEP(marker);
}


/* Blocked in a syscall (condition variable is never signalled) */
NOINLINE void worker_cond(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
	pthread_mutex_lock(&common.condLock);
	signalReady(idx);
	for (;;) {
		pthread_cond_wait(&common.cond, &common.condLock);
	}
}


#if defined(__arm__)
extern int nsleep(time_t *sec, long *nsec, int clockid, int flags);

static time_t syscallRegsSec = 1000 * 1000;
static long syscallRegsNsec;
#endif


/*
 * Blocked in a syscall with known values in all caller-saved registers (arguments and r12).
 * They are lost on the user stack at syscall entry, so they can be dumped only if the kernel keeps them.
 */
NOINLINE void worker_syscallRegs(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
#if defined(__arm__)
	coredump_syscallRegs[0] = (uint32_t)&syscallRegsSec;
	coredump_syscallRegs[1] = (uint32_t)&syscallRegsNsec;
	coredump_syscallRegs[2] = PH_CLOCK_MONOTONIC;
	coredump_syscallRegs[3] = REG_VAL(6); /* flags - TIMER_ABSTIME not set */
	coredump_syscallRegs[4] = REG_VAL(5);
	signalReady(idx);
	for (;;) {
		register unsigned long r0 __asm__("r0") = coredump_syscallRegs[0];
		register unsigned long r1 __asm__("r1") = coredump_syscallRegs[1];
		register unsigned long r2 __asm__("r2") = coredump_syscallRegs[2];
		register unsigned long r3 __asm__("r3") = coredump_syscallRegs[3];
		register unsigned long r12 __asm__("r12") = coredump_syscallRegs[4];
		/* Direct call - the syscall stub doesn't modify r0-r3, r12 before svc */
		__asm__ volatile("bl nsleep"
						 : "+r"(r0), "+r"(r1), "+r"(r2), "+r"(r3), "+r"(r12)
						 :
						 : "lr", "memory", "cc");
	}
#else
	signalReady(idx);
	for (;;) {
		usleep(1000 * 1000);
	}
#endif
}


/* Spins in userspace with SP moved by offs from its ABI alignment */
NOINLINE void sp_spin(int idx, size_t offs, int fpu)
{
	volatile uint8_t *buf = __builtin_alloca(spBufferSize);
	KEEP(*buf);
	uintptr_t sp = spInBuffer(buf, offs);

	coredump_workerSps[idx] = sp;
	signalReady(idx);
	if (fpu != 0) {
		useFpu();
	}
	SP_EXEC(sp, "spSpin", SP_SPIN);
}


extern int nsleep(time_t *sec, long *nsec, int clockid, int flags);

static time_t spSleepSec = 1000 * 1000;
static long spSleepNsec;


/* Blocked in a syscall made with SP moved by offs from its ABI alignment */
NOINLINE void sp_sleep(int idx, size_t offs, int fpu)
{
	volatile uint8_t *buf = __builtin_alloca(spBufferSize);
	KEEP(*buf);
	uintptr_t sp = spInBuffer(buf, offs);

	coredump_workerSps[idx] = sp;
	signalReady(idx);
	if (fpu != 0) {
		useFpu();
	}
	/* The stub is called directly - compiled code relies on the alignment */
#if defined(__i386__)
	__asm__ volatile(SP_SET "1: pushl $0\npushl %3\npushl %2\npushl %1\ncall nsleep\naddl $16, %%esp\njmp 1b"
					 :
					 : "r"(sp), "r"(&spSleepSec), "r"(&spSleepNsec), "i"(PH_CLOCK_MONOTONIC)
					 : "eax", "ecx", "edx", "memory", "cc");
#elif defined(__aarch64__)
	__asm__ volatile(SP_SET "1: mov x0, %1\nmov x1, %2\nmov x2, %3\nmov x3, #0\nbl nsleep\nb 1b"
					 :
					 : "r"(sp), "r"(&spSleepSec), "r"(&spSleepNsec), "i"(PH_CLOCK_MONOTONIC)
					 : "x0", "x1", "x2", "x3", "x30", "memory", "cc");
#elif defined(__arm__)
	__asm__ volatile(SP_SET "1: mov r0, %1\nmov r1, %2\nmov r2, %3\nmov r3, #0\nbl nsleep\nb 1b"
					 :
					 : "r"(sp), "r"(&spSleepSec), "r"(&spSleepNsec), "i"(PH_CLOCK_MONOTONIC)
					 : "r0", "r1", "r2", "r3", "r12", "lr", "memory", "cc");
#elif defined(__riscv)
	__asm__ volatile(SP_SET "1: mv a0, %1\nmv a1, %2\nli a2, %3\nli a3, 0\ncall nsleep\nj 1b"
					 :
					 : "r"(sp), "r"(&spSleepSec), "r"(&spSleepNsec), "i"(PH_CLOCK_MONOTONIC)
					 : "a0", "a1", "a2", "a3", "a7", "ra", "memory");
#elif defined(__sparc__)
	__asm__ volatile(SP_SET "1: mov %1, %%o0\nmov %2, %%o1\nmov %3, %%o2\nmov 0, %%o3\ncall nsleep\nnop\nba 1b\nnop"
					 :
					 : "r"(sp), "r"(&spSleepSec), "r"(&spSleepNsec), "i"(PH_CLOCK_MONOTONIC)
					 : "o0", "o1", "o2", "o3", "o7", "g4", "memory", "cc");
#endif
	__builtin_unreachable();
}


#define SP_WORKER(name, fn, offs, fpu) \
	NOINLINE void name(int idx) \
	{ \
		volatile uint32_t marker = MARKER_BASE + idx; \
		KEEP(marker); \
		fn(idx, offs, fpu); \
		KEEP(marker); \
	}

SP_WORKER(worker_spinFp, sp_spin, 0, 1)
SP_WORKER(worker_spinMisaligned, sp_spin, SP_MISALIGN, 0)
SP_WORKER(worker_spinMisalignedFp, sp_spin, SP_MISALIGN, 1)
SP_WORKER(worker_sleepFp, sp_sleep, 0, 1)
SP_WORKER(worker_sleepMisaligned, sp_sleep, SP_MISALIGN, 0)
SP_WORKER(worker_sleepMisalignedFp, sp_sleep, SP_MISALIGN, 1)


/* Running in userspace - preempted by an interrupt */
NOINLINE void worker_spin(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
	signalReady(idx);
	for (;;) {
		common.spin++;
	}
}


/* Crashes when main lets it go */
NOINLINE void worker_crash(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
	signalReady(idx);
	while (__atomic_load_n(&common.go, __ATOMIC_SEQ_CST) == 0) {
		usleep(1000);
	}
	crash_abort();
}


/* Spins until main lets it go, then all crash at the same time */
NOINLINE void worker_simultaneous(int idx)
{
	volatile uint32_t marker = MARKER_BASE + idx;
	KEEP(marker);
	signalReady(idx);
	while (__atomic_load_n(&common.go, __ATOMIC_SEQ_CST) == 0) {
	}
	crash_simultaneous(idx);
}


/* Ends before the crash - shouldn't be in the dump */
NOINLINE void worker_exit(int idx)
{
	coredump_workerTids[idx] = gettid();
}


static const struct {
	char code;
	const char *name;
	worker_fn_t fn;
} workerTypes[] = {
	{ 's', "sleep", worker_sleep },
	{ 'm', "mutex", worker_mutex },
	{ 'c', "cond", worker_cond },
	{ 'r', "syscall-regs", worker_syscallRegs },
	{ 'p', "spin", worker_spin },
	{ 'f', "spin, FPU used", worker_spinFp },
	{ 'u', "spin, misaligned SP", worker_spinMisaligned },
	{ 'U', "spin, misaligned SP, FPU used", worker_spinMisalignedFp },
	{ 'F', "sleep, FPU used", worker_sleepFp },
	{ 'k', "sleep, misaligned SP", worker_sleepMisaligned },
	{ 'K', "sleep, misaligned SP, FPU used", worker_sleepMisalignedFp },
	{ 'x', "crash", worker_crash },
	{ 'a', "simultaneous", worker_simultaneous },
	{ 'e', "exit", worker_exit },
};


typedef struct {
	worker_fn_t fn;
	int idx;
} worker_arg_t;


static worker_arg_t workerArgs[MAX_WORKERS];


static void *workerThread(void *arg)
{
	const worker_arg_t *w = arg;
	w->fn(w->idx);
	return NULL;
}


/* Starts workers described by spec, e.g. "smcp" - one char per worker, see workerTypes. Returns number of threads
 * that signal readiness. */
static int startWorkers(const char *spec, pthread_t *threads)
{
	int n = strlen(spec);
	int readyCnt = 0;
	pthread_attr_t attr;
	size_t stackSize;

	if (n > MAX_WORKERS) {
		fprintf(stderr, "test-coredump: too many workers\n");
		exit(EXIT_FAILURE);
	}

	pthread_attr_init(&attr);
	pthread_attr_getstacksize(&attr, &stackSize);
	if ((stackSize < WORKER_STACK_SIZE) && (pthread_attr_setstacksize(&attr, WORKER_STACK_SIZE) != 0)) {
		fprintf(stderr, "test-coredump: pthread_attr_setstacksize failed\n");
		exit(EXIT_FAILURE);
	}

	for (int i = 0; i < n; i++) {
		worker_fn_t fn = NULL;
		for (size_t j = 0; j < sizeof(workerTypes) / sizeof(workerTypes[0]); j++) {
			if (workerTypes[j].code == spec[i]) {
				fn = workerTypes[j].fn;
				break;
			}
		}
		if (fn == NULL) {
			fprintf(stderr, "test-coredump: unknown worker type '%c'\n", spec[i]);
			exit(EXIT_FAILURE);
		}

		workerArgs[i].fn = fn;
		workerArgs[i].idx = i;
		if (pthread_create(&threads[i], &attr, workerThread, &workerArgs[i]) != 0) {
			fprintf(stderr, "test-coredump: pthread_create failed\n");
			exit(EXIT_FAILURE);
		}

		if (fn == worker_exit) {
			pthread_join(threads[i], NULL);
		}
		else {
			readyCnt++;
		}
	}
	return readyCnt;
}


static void printTids(const char *spec)
{
	printf("test-coredump: main tid %d\n", coredump_mainTid);
	for (int i = 0; spec[i] != '\0'; i++) {
		printf("test-coredump: worker %d tid %d\n", i, coredump_workerTids[i]);
		if (coredump_workerSps[i] != 0) {
			printf("test-coredump: worker %d sp 0x%lx\n", i, (unsigned long)coredump_workerSps[i]);
		}
	}
}


/* Main thread waits in a syscall while a worker crashes */
NOINLINE void main_join(pthread_t thread)
{
	volatile uint32_t marker = MARKER_BASE + 0xfe;
	KEEP(marker);
	__atomic_store_n(&common.go, 1, __ATOMIC_SEQ_CST);
	pthread_join(thread, NULL);
}


/* Main thread waits in a syscall for an external signal */
NOINLINE void main_idle(void)
{
	volatile uint32_t marker = MARKER_BASE + 0xfe;
	KEEP(marker);
	for (;;) {
		usleep(1000 * 1000);
	}
}


enum { mode_mainCrashes,
	mode_workerCrashes,
	mode_idle };


/* Crashes (or waits for a signal) while workers are in their states */
static int scenario_threads(const char *spec, int mode)
{
	pthread_t threads[MAX_WORKERS];

	pthread_mutex_lock(&common.lock);
	int readyCnt = startWorkers(spec, threads);
	waitReady(readyCnt);
	printTids(spec);

	if (mode == mode_idle) {
		printf("test-coredump: idle\n");
		fflush(stdout);
		main_idle();
	}

	announceCrash();

	if (mode == mode_mainCrashes) {
		crash_abort();
	}

	/* The crashing worker is the first 'x' or 'a' one */
	int crashing = strcspn(spec, "xa");
	if (spec[crashing] == '\0') {
		fprintf(stderr, "test-coredump: no crashing worker in '%s'\n", spec);
		return EXIT_FAILURE;
	}
	main_join(threads[crashing]);

	fprintf(stderr, "test-coredump: worker didn't crash\n");
	return EXIT_FAILURE;
}


NOINLINE void *stackThread(void *arg)
{
	(void)arg;
	crash_stack();
	return NULL;
}


/* Crashes a thread with known stack bounds, main waits in pthread_join */
static int scenario_stack(const char *kind)
{
	pthread_attr_t attr;
	pthread_t thread;
	uint8_t *stack = bssStack;

	if (strcmp(kind, "bss") != 0) {
		/* Pages around the stack aren't accessible (NOMMU: only in the memory map), so it's a separate memory segment */
		size_t page = sysconf(_SC_PAGESIZE);
		uint8_t *map = mmap(NULL, STACK_SIZE + 2 * page, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
		if (map == MAP_FAILED) {
			perror("test-coredump: mmap");
			return EXIT_FAILURE;
		}
		stack = map + page;
		if ((mprotect(map, page, PROT_NONE) != 0) || (mprotect(stack + STACK_SIZE, page, PROT_NONE) != 0)) {
			perror("test-coredump: mprotect");
			return EXIT_FAILURE;
		}
	}
	crashStack.kind = kind;
	crashStack.base = (uintptr_t)stack;

	pthread_attr_init(&attr);
	if ((pthread_attr_setstack(&attr, stack, STACK_SIZE) != 0) || (pthread_create(&thread, &attr, stackThread, NULL) != 0)) {
		fprintf(stderr, "test-coredump: pthread_create failed\n");
		return EXIT_FAILURE;
	}
	main_join(thread);

	fprintf(stderr, "test-coredump: thread didn't crash\n");
	return EXIT_FAILURE;
}


/* Starts a program in background and returns - psh can't do it on targets with rootfs */
static int spawn(char *argv[])
{
	pid_t pid = vfork();
	if (pid < 0) {
		perror("test-coredump: vfork");
		return EXIT_FAILURE;
	}
	if (pid == 0) {
		setsid();
		execv(argv[0], argv);
		_exit(127);
	}
	printf("test-coredump: spawned %s pid %d\n", argv[0], pid);
	return EXIT_SUCCESS;
}


static void usage(const char *prog)
{
	printf("Usage: %s <scenario> [args]\n", prog);
	printf("Scenarios:\n");
	printf("  abort | segv | trap       - main thread crashes\n");
	printf("  regs                      - crash with known register values (see REG_VAL)\n");
	printf("  recurse <depth>           - crash at the bottom of recursion\n");
	printf("  stack <kind>              - thread crashes with unusual SP: aligned[-fp] | misaligned[-fp] | zero | wild | top |\n");
	printf("                              guard | pivot | bss\n");
	printf("  threads <spec>            - main crashes while workers are in states given by spec\n");
	printf("  thread-crash <spec>       - first 'x' (or 'a') worker crashes, main waits in pthread_join\n");
	printf("  idle <spec>               - workers in states given by spec, main waits for a signal\n");
	printf("  spawn <path> [args]       - start a program in background\n");
	printf("Worker spec characters:\n");
	for (size_t i = 0; i < sizeof(workerTypes) / sizeof(workerTypes[0]); i++) {
		printf("  %c - %s\n", workerTypes[i].code, workerTypes[i].name);
	}
}


int main(int argc, char *argv[])
{
	if (argc < 2) {
		usage(argv[0]);
		return EXIT_FAILURE;
	}

	const char *scenario = argv[1];

	if (strcmp(scenario, "spawn") == 0) {
		if (argc < 3) {
			usage(argv[0]);
			return EXIT_FAILURE;
		}
		return spawn(&argv[2]);
	}

	prepareMemory();

	if (strcmp(scenario, "abort") == 0) {
		announceCrash();
		crash_abort();
	}
	else if (strcmp(scenario, "segv") == 0) {
		announceCrash();
		crash_segv();
	}
	else if (strcmp(scenario, "trap") == 0) {
		announceCrash();
		crash_trap();
	}
	else if (strcmp(scenario, "regs") == 0) {
		announceCrash();
		crash_regs();
	}
	else if ((strcmp(scenario, "recurse") == 0) && (argc == 3)) {
		announceCrash();
		crash_recurse(atoi(argv[2]));
	}
	else if ((strcmp(scenario, "stack") == 0) && (argc == 3)) {
		return scenario_stack(argv[2]);
	}
	else if ((strcmp(scenario, "threads") == 0) && (argc == 3)) {
		return scenario_threads(argv[2], mode_mainCrashes);
	}
	else if ((strcmp(scenario, "thread-crash") == 0) && (argc == 3)) {
		return scenario_threads(argv[2], mode_workerCrashes);
	}
	else if ((strcmp(scenario, "idle") == 0) && (argc == 3)) {
		return scenario_threads(argv[2], mode_idle);
	}

	usage(argv[0]);
	return EXIT_FAILURE;
}
