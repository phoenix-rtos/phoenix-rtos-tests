/*
 * Phoenix-RTOS
 *
 * phoenix-rtos-tests
 *
 * IPC latency benchmark - per-architecture free-running cycle counter
 *
 * The measurement logic (test-ipc-latency.c) is architecture independent;
 * everything that depends on the CPU/SoC is in this file:
 *
 *   cyccnt_read()   - current value of a free-running counter, readable
 *                     from an unprivileged user process, wraps modulo 2^32
 *                     (all differences are computed in uint32_t),
 *   cyccnt_setup()  - called once by the client before measuring: starts
 *                     the counter (if needed) and reports its clock and the
 *                     core clock; the server process only calls cyccnt_read(),
 *   cyccnt_release() - called by the client after measuring.
 *
 * To port the benchmark to a new target add one #elif block below.
 *
 * Copyright 2026 Phoenix Systems
 *
 * %LICENSE%
 */

#ifndef _TEST_IPC_LATENCY_CYCCNT_H_
#define _TEST_IPC_LATENCY_CYCCNT_H_

#include <errno.h>
#include <stdint.h>
#include <stdio.h>


typedef struct {
	const char *name;       /* counter used, e.g. "stm32-tim2" */
	uint32_t counter_hz;    /* nominal counter clock (0 - unknown, has to be measured) */
	uint32_t cpu_hz;        /* nominal core clock (0 - unknown) */
	int counts_core_cycles; /* 1 - counter clock == core clock, values are CPU cycles */
	char details[160];      /* target specific register dump for the log */
} cyccnt_info_t;


#if defined(__CPU_STM32L4X6)

/*
 * STM32L4x6 (Cortex-M4): TIM2 (32-bit general purpose timer, APB1), prescaler 0.
 *
 * DWT->CYCCNT is not used: it is on the Private Peripheral Bus and Phoenix-RTOS
 * runs user processes unprivileged on ARMv7-M (CONTROL = 0x3), so a user read
 * of 0xe0001004 ends with a BusFault. SysTick (also PPB) - the same.
 *
 * TIM2 is not used by the kernel (LPTIM1 + SysTick) nor by stm32l4-multi on
 * this target. Its registers are in the "io" map (0x40000000-0x60000000), so
 * the test program has to be given that map ("ram;io" dmap in test.yaml),
 * otherwise the MPU blocks the access.
 *
 * Counter clock: TIMxCLK = PCLK1 if the APB1 prescaler is 1, else 2 x PCLK1;
 * PCLK1 = HCLK / APB1 prescaler, HCLK (core clock) = SYSCLK / AHB prescaler.
 * The prescalers are read from RCC_CFGR, SYSCLK from the kernel (pctl_cpuclk).
 */

#include <sys/platform.h>
#include <phoenix/arch/armv7m/stm32/l4/stm32l4.h>

#define CYCCNT_TIM2_BASE 0x40000000U
#define CYCCNT_RCC_CFGR  0x40021008U
#define CYCCNT_FLASH_ACR 0x40022000U

/* clang-format off */
enum { tim_cr1 = 0, tim_cr2, tim_smcr, tim_dier, tim_sr, tim_egr, tim_ccmr1, tim_ccmr2, tim_ccer, tim_cnt, tim_psc, tim_arr };
/* clang-format on */

#define CYCCNT_TIM ((volatile uint32_t *)CYCCNT_TIM2_BASE)


static inline uint32_t cyccnt_read(void)
{
	return CYCCNT_TIM[tim_cnt];
}


static inline int cyccnt_tim2Clock(unsigned int state, unsigned int *prev)
{
	platformctl_t pctl;
	int err;

	pctl.action = pctl_get;
	pctl.type = pctl_devclk;
	pctl.devclk.dev = pctl_tim2;
	pctl.devclk.state = 0;
	err = platformctl(&pctl);
	if (err < 0) {
		return err;
	}
	if (prev != NULL) {
		*prev = pctl.devclk.state;
	}

	pctl.action = pctl_set;
	pctl.type = pctl_devclk;
	pctl.devclk.dev = pctl_tim2;
	pctl.devclk.state = state;

	return platformctl(&pctl);
}


static inline int cyccnt_setup(cyccnt_info_t *info)
{
	static const char *const swsName[] = { "MSI", "HSI16", "HSE", "PLL" };
	static const unsigned int hpreDiv[] = { 2, 4, 8, 16, 64, 128, 256, 512 };
	platformctl_t pctl;
	uint32_t cfgr, acr, sysclk, hclk, pclk1;
	unsigned int hpre, ppre1, sws, apb1div, wasOn = 0;
	int err;

	pctl.action = pctl_get;
	pctl.type = pctl_cpuclk;
	pctl.cpuclk.hz = 0;
	err = platformctl(&pctl);
	if (err < 0) {
		return err;
	}
	sysclk = pctl.cpuclk.hz;

	err = cyccnt_tim2Clock(1, &wasOn);
	if (err < 0) {
		return err;
	}

	cfgr = *(volatile uint32_t *)CYCCNT_RCC_CFGR;
	acr = *(volatile uint32_t *)CYCCNT_FLASH_ACR;

	sws = (cfgr >> 2) & 0x3U;
	hpre = (cfgr >> 4) & 0xfU;
	ppre1 = (cfgr >> 8) & 0x7U;

	hclk = ((hpre & 0x8U) != 0U) ? sysclk / hpreDiv[hpre & 0x7U] : sysclk;
	apb1div = ((ppre1 & 0x4U) != 0U) ? (2U << (ppre1 & 0x3U)) : 1U;
	pclk1 = hclk / apb1div;

	/* Free-running up-counter: no interrupts, no slave mode, prescaler 0, full 32-bit range */
	CYCCNT_TIM[tim_cr1] = 0;
	CYCCNT_TIM[tim_dier] = 0;
	CYCCNT_TIM[tim_smcr] = 0;
	CYCCNT_TIM[tim_psc] = 0;
	CYCCNT_TIM[tim_arr] = 0xffffffffU;
	CYCCNT_TIM[tim_cnt] = 0;
	CYCCNT_TIM[tim_egr] = 1U; /* UG - load the prescaler now */
	CYCCNT_TIM[tim_sr] = 0;
	CYCCNT_TIM[tim_cr1] = 1U; /* CEN */

	info->name = "stm32-tim2";
	info->cpu_hz = hclk;
	info->counter_hz = (apb1div == 1U) ? pclk1 : 2U * pclk1;
	info->counts_core_cycles = (info->counter_hz == info->cpu_hz) ? 1 : 0;
	(void)snprintf(info->details, sizeof(info->details),
			"sysclk_src=%s sysclk_hz=%u ahb_div=%u apb1_div=%u rcc_cfgr=0x%08x flash_acr=0x%08x tim2_clk_was_on=%u",
			swsName[sws], (unsigned int)sysclk, (unsigned int)(sysclk / hclk), apb1div,
			(unsigned int)cfgr, (unsigned int)acr, wasOn);

	return 0;
}


static inline void cyccnt_release(void)
{
	CYCCNT_TIM[tim_cr1] = 0;
	(void)cyccnt_tim2Clock(0, NULL);
}


#elif defined(__riscv)

/*
 * RISC-V - TODO for the target SoC.
 *
 * The natural counter is the core cycle counter (mcycle), visible in U-mode
 * as the `cycle` CSR (rdcycle). A U-mode read traps (illegal instruction)
 * unless mcounteren.CY (M-mode firmware) and scounteren.CY (S-mode kernel)
 * are set; the Phoenix-RTOS riscv64 HAL does not set scounteren today.
 * Once it does (or on an M/U-only SoC with mcounteren.CY set), build with
 * -DCYCCNT_RISCV_RDCYCLE and set the core clock with -DCYCCNT_CPU_HZ=<Hz>
 * (if unset, the client measures the counter frequency against
 * CLOCK_MONOTONIC and prints it). Only the low 32 bits are used, so on
 * RV32 a plain rdcycle is enough (no cycleh/cycle/cycleh sequence).
 */

#ifdef CYCCNT_RISCV_RDCYCLE

static inline uint32_t cyccnt_read(void)
{
	unsigned long c;

	__asm__ volatile("rdcycle %0" : "=r"(c));

	return (uint32_t)c;
}


static inline int cyccnt_setup(cyccnt_info_t *info)
{
	info->name = "riscv-rdcycle";
#ifdef CYCCNT_CPU_HZ
	info->cpu_hz = CYCCNT_CPU_HZ;
	info->counter_hz = CYCCNT_CPU_HZ;
#else
	info->cpu_hz = 0;
	info->counter_hz = 0;
#endif
	info->counts_core_cycles = 1;
	info->details[0] = '\0';

	return 0;
}

#else

static inline uint32_t cyccnt_read(void)
{
	return 0;
}


static inline int cyccnt_setup(cyccnt_info_t *info)
{
	(void)info;

	return -ENOSYS;
}

#endif


static inline void cyccnt_release(void)
{
}


#elif defined(__i386__)

/*
 * x86: TSC (rdtsc). The TSC runs at a constant rate, not at the core clock,
 * and under QEMU TCG it is emulated - use only for functional testing.
 */

static inline uint32_t cyccnt_read(void)
{
	uint32_t lo, hi;

	__asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));
	(void)hi;

	return lo;
}


static inline int cyccnt_setup(cyccnt_info_t *info)
{
	info->name = "x86-tsc";
	info->cpu_hz = 0;
	info->counter_hz = 0;
	info->counts_core_cycles = 0;
	info->details[0] = '\0';

	return 0;
}


static inline void cyccnt_release(void)
{
}


#else

/* No user-readable cycle counter known for this target yet */

static inline uint32_t cyccnt_read(void)
{
	return 0;
}


static inline int cyccnt_setup(cyccnt_info_t *info)
{
	(void)info;

	return -ENOSYS;
}


static inline void cyccnt_release(void)
{
}

#endif

#endif
