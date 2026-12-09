# IPC latency benchmark (`test-ipc-latency`)

Measures the latency of the standard Phoenix-RTOS message passing path
(`msgSend()` / `msgRecv()` / `msgRespond()`, no fast path) between two
processes, in CPU cycles. The test is meant to be re-run unchanged on other
targets (e.g. a RISC-V SoC) for a 1:1 comparison: only `cyccnt.h` is target
specific.

## Method

- **Processes.** The client (this program, started by the runner) creates a
  handshake port and starts the server as a separate process: the same
  program with `--server <port> <prio>` (`spawnSyspage()` on NOMMU targets
  without rootfs, `vfork()` + `execv()` otherwise). The server creates its own
  port (`portCreate()`) and passes it to the client in a handshake message
  (no name server involved), then loops `msgRecv()` / `msgRespond()`.
- **Message.** `msg.type = mtDevCtl` (no kernel-side packing), 16 B request
  payload inline in `msg.i.raw` (`i.data = NULL`, `i.size = 0`): start
  timestamp, sequence number, opcode, magic. 16 B response inline in
  `msg.o.raw` (`o.data = NULL`, `o.size = 0`): one-way delta, echoed
  sequence number, server timestamp, magic. The kernel copies the whole
  `msg_t` (its size is printed as `msg_size`) on send and receive.
- **Metric A - `oneway`.** From the client counter read immediately before
  the `msgSend()` call (the payload is prepared before the read, only the
  timestamp is stored after it) to the server counter read immediately after
  `msgRecv()` returns. The server computes the difference and returns it in
  the response. Single core, so both processes read the same free-running
  counter. The server is always blocked in `msgRecv()` when the client sends
  (see priorities), so this is the send + wake-up + context switch + receive
  path.
- **Metric B - `roundtrip`.** The same client start point to the client
  counter read immediately after `msgSend()` returns with the response
  (includes the server's `msgRespond()` and its re-entry into `msgRecv()`).
- **Iterations.** 100 warm-up exchanges (discarded), then 10 000 measured
  exchanges (`-w`, `-n`). After the first 1 000 measured exchanges an early
  summary of these 1 000 samples is printed (`IPC_BENCH partial ...` lines),
  followed by a 200 ms pause so the console output does not overlap the
  measurement; the pause is excluded from the loop timing check. The final
  lines cover all 10 000 samples (including the first 1 000).
- **Priorities.** Client 0, server -1 (`-c`, `-s`; lower value = higher
  priority, range -32..31). Both are higher than every other thread on the
  tested system (stm32l4-multi threads 1, posixsrv 4, psh 4, idle 31; the
  kernel's internal server thread at -31 only runs when sent a message). The
  server above the client makes the path deterministic: after
  `msgRespond()` the server keeps the CPU until it blocks again in
  `msgRecv()`, so it is always waiting when the next request arrives.
- **Statistics.** min, median, p99, max, mean for both metrics, in cycles
  and in µs. Percentiles use the nearest-rank method (pXX = smallest sample
  with at least XX % of samples <= it; median = p50 = 5000th of 10 000 sorted
  samples). Mean is computed from the exact 64-bit sum. Samples are stored
  as 32-bit values (80 KB for both metrics, allocated after the server is
  started); if that does not fit in RAM, as 16-bit values plus an exact
  table of up to 512 samples >= 65535 (`sample_bits` in the `dist` line).
  All statistics are exact; only in the 16-bit mode with more than 512
  samples >= 65535 an affected percentile is printed as `NA`. The `dist`
  line also gives p1..p99.9 and the number of samples above 2 x median.
- **Time base.** µs values use the counter frequency measured against
  `CLOCK_MONOTONIC` (kernel timer, independent clock source) over 0.5 s
  (`counter_hz_measured`, printed as `time_base_hz`); cycle values do not
  depend on it.
- **Sanity checks (the only reasons to fail).** All iterations completed,
  every response has the expected sequence number and magic, the server
  exited with 0, the counter runs. The numbers themselves are never judged.
  `IPC_BENCH check` also compares the whole measured loop timed with the
  counter and with `CLOCK_MONOTONIC` - they agree if the counter never stopped
  (e.g. no low-power stop mode during the loop).
- **Idle / WFI.** The idle thread cannot run inside a measured window: the
  client blocks in `msgSend()` only after the server has been made ready,
  and the server blocks in `msgRecv()` only after the client has been made
  ready. So neither WFI nor the STM32 Stop 2 mode can fall into a sample.

## Cycle counter per target (`cyccnt.h`)

| Target | Counter | Clock |
| :--- | :--- | :--- |
| `armv7m4-stm32l4x6` | TIM2 (32-bit, APB1), prescaler 0, configured by the test (clock enabled with `platformctl`) | TIMxCLK; = core clock (HCLK) when the APB1 prescaler is 1 (reset value, not changed by plo/kernel); prescalers read from `RCC_CFGR` and printed |
| RISC-V | TODO: `rdcycle` (build with `-DCYCCNT_RISCV_RDCYCLE`, optional `-DCYCCNT_CPU_HZ`); needs `mcounteren.CY` / `scounteren.CY` set for U-mode access | core clock |
| ia32 | TSC (`rdtsc`), functional testing under QEMU only | constant rate, not core cycles |
| other | none - the test prints `IPC_BENCH status=SKIP` | |

Why not DWT->CYCCNT on Cortex-M4: it is on the Private Peripheral Bus and
Phoenix-RTOS runs user processes unprivileged (CONTROL = 0x3), so a user read
faults. TIM2 is not used by the kernel (LPTIM1 + SysTick) nor by
stm32l4-multi on this target. Its registers are in the `io` map, hence the
`dmap: "ram;io"` entry in `test.yaml`. Counter resolution is 1 core cycle;
`counter_read_overhead` (minimum difference of two back-to-back reads) is
printed and **not** subtracted from the samples.

Core clock: the kernel runs the STM32L4 from HSI16 (16 MHz,
`_stm32_rccSetCPUClock(16 MHz)`), the value reported by `pctl_cpuclk` is
printed as `cpu_hz`, together with `RCC_CFGR` (clock source, AHB/APB1
prescalers) and `FLASH_ACR` (wait states, caches, prefetch).

## Output

All results are printed as `IPC_BENCH ...` lines; the harness
(`ipc_latency.py`) returns them as the test message, so the runner prints
them also when the test passes. Example layout:

```
IPC_BENCH info counter=stm32-tim2 counter_hz=16000000 counter_hz_measured=... cpu_hz=16000000 counts_core_cycles=1 ...
IPC_BENCH info msg_type=mtDevCtl msg_size=... payload_req=16B@i.raw payload_resp=16B@o.raw ... prio_client=0 prio_server=-1
IPC_BENCH metric=oneway n=10000 min=... median=... p99=... max=... mean=... unit=cycles cpu_hz=16000000
IPC_BENCH metric=oneway n=10000 min=... median=... p99=... max=... mean=... unit=us cpu_hz=16000000 time_base_hz=...
IPC_BENCH dist metric=oneway p1=... p10=... ... above_2x_median=... sample_bits=32 unit=cycles
(the same for metric=roundtrip)
(before them, the same three lines per metric prefixed "IPC_BENCH partial" for the first 1000 samples)
IPC_BENCH check completed=10000 errors=0 loop_wall_us=... loop_counter_us=... server_exit=0
IPC_BENCH status=PASS iterations=10000
```

## Known influences

- Interrupts are not masked: the SysTick (1 kHz on STM32L4) and other
  interrupts that fall into a window are included. They show up in p99/max
  and in `above_2x_median`, not in min/median.
- The CI build uses `DEBUG=1` (assertions enabled), `-O2`.
- The counter read itself adds `counter_read_overhead` cycles to each sample
  (one read is inside each window).

## Running

```
./phoenix-rtos-tests/runner.py -T armv7m4-stm32l4x6-nucleo -t phoenix-rtos-tests/ipc-latency
```

On a target shell: `sysexec test-ipc-latency [-n iters] [-w warmup] [-c client_prio] [-s server_prio]`.
