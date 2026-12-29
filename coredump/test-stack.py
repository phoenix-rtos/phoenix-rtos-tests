# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - threads with unusual stacks
#
# SP of a thread is recovered from its context by the server (to dump the stack from SP up) and by the host parser.
# On Cortex-M it depends on the exception frame: its size (extended if FPU was used) and padding (misaligned SP).
# SP which isn't in the thread stack makes the server dump the whole stack.
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

import re

from coredump.coredump_tools import (
    CRASH_MARKER,
    MAIN_MARKER,
    TRAP_SIGNALS,
    Session,
    Skip,
    check_backtrace,
    check_crashed_main,
    check_marker,
    check_signal,
    check_value,
    check_workers,
    coredump_test,
    default_request,
    is_cortex_m,
    is_nommu,
    live_workers,
)


STACK_SIZE = 8192  # must match test-coredump.c

# Kinds with SP outside of the thread stack
OUTSIDE = ("zero", "wild", "top", "guard", "pivot")

# TODO: remove when fixed - SPARC kernel saves register windows of the crashed thread to its stack without checking SP
SPARC_KERNEL_FAULT = ("misaligned", "misaligned-fp", "zero", "wild", "top", "guard")

# TODO: remove when fixed - Cortex-M kernel panics if the exception frame can't be stored on the user stack: the original
# fault is left pending and it's taken again in the kernel
CORTEX_M_KERNEL_FAULT = ("zero", "wild")

# Bytes pushed by syscall stubs before entering the kernel: arguments (and the return address on ia32)
STUB_PUSH = {"ia32": 20, "armv7a": 16, "armv7r": 16, "armv8r": 16, "aarch64": 64, "riscv64": 64}


def crash_stack(s: Session, kind: str):
    if kind == "guard" and is_nommu(s.ctx):
        raise Skip("no guard pages on NOMMU targets")
    if kind in SPARC_KERNEL_FAULT and s.ctx.target.name.startswith("sparcv8leon"):
        raise Skip("kernel faults while saving a register window to inaccessible stack")
    if kind in CORTEX_M_KERNEL_FAULT and is_cortex_m(s.ctx):
        raise Skip("kernel panics when the exception frame can't be stored on the user stack")

    s.start_server({"MAX_THREADS": "0"})
    dump, run = s.crash(f"stack {kind}", inspect=False)
    m = re.search(r"test-coredump: stack 0x([0-9a-f]+) sp 0x([0-9a-f]+) marker 0x([0-9a-f]+)", run.output)
    assert m, f"stack addresses not printed:\n{run.output}"
    base, sp, marker = (int(v, 16) for v in m.groups())

    label = "coredump_stackStoreFault" if kind == "guard" else "coredump_stackFault"
    fault_expr = f"(unsigned long)&{label}"
    request = default_request()
    request["global_exprs"].append(fault_expr)
    # Read by address - doesn't depend on unwinding
    request["memory"]["marker"] = [hex(marker), 4]
    s.inspect(dump, request=request)

    crashed = dump.crashed
    dump.check(len(dump.threads) == 2, "expected 2 threads in the dump")
    dump.check(len(dump.info.loads) == 2, "expected 2 stack segments")
    check_value(dump, crashed.reg("sp"), sp, "sp")

    # Stack of the crashed thread is written first
    start, size = dump.info.loads[0]
    if kind in OUTSIDE:
        dump.check(start <= base, f"stack segment starts at {start:#x}, expected the whole stack from {base:#x}")
    else:
        dump.check(start == sp, f"stack segment starts at {start:#x}, expected sp {sp:#x}")
    dump.check(start + size >= base + STACK_SIZE, f"stack segment doesn't reach the stack end {base + STACK_SIZE:#x}")

    # Hardware stores the exception frame just below SP, over the frames of functions called by the thread
    frames_lost = is_cortex_m(s.ctx) and kind == "top"

    if not frames_lost:
        value = dump.memory["marker"]
        dump.check("value" in value, f"marker can't be read: {value.get('error')}")
        byteorder = "big" if s.ctx.target.name.startswith("sparc") else "little"
        check_value(dump, {"value": int.from_bytes(bytes.fromhex(value["value"]), byteorder)}, CRASH_MARKER, "marker")

    if is_cortex_m(s.ctx) and kind in ("zero", "wild"):
        # Hardware can't store the exception frame, pc is lost with it. The signal depends on the reported fault
        check_value(dump, crashed.reg("pc"), 0, "pc")
    else:
        check_signal(dump, ["SIGSEGV", "SIGBUS"] if kind == "guard" else TRAP_SIGNALS)
        fault = dump.glob(fault_expr)
        dump.check("value" in fault and "value" in crashed.reg("pc"), f"pc or {label} can't be read")
        # Thumb state bit isn't a part of the address
        check_value(dump, {"value": crashed.reg("pc")["value"] & ~1}, fault["value"] & ~1, "pc")
        # Frame pointer is valid, but SPARC unwinder needs the register window, which can't be saved at such SP
        window_lost = kind in OUTSIDE or kind.startswith("misaligned")
        if not frames_lost and not (s.ctx.target.name.startswith("sparcv8leon") and window_lost):
            check_backtrace(dump, crashed, ["crash_stack", "stackThread"])
            check_marker(dump, crashed, "crash_stack", CRASH_MARKER)

    # The other thread isn't affected
    main = dump.threads[1]
    check_backtrace(dump, main, ["main_join", "main"])
    check_marker(dump, main, "main_join", MAIN_MARKER)


def workers(s: Session, spec: str):
    target = s.ctx.target.name
    skip = ""
    if target.startswith("sparcv8leon"):
        # Process is killed when the kernel can't restore a register window from misaligned SP
        skip = "uUkK"
    elif target.startswith("aarch64"):
        # Syscall stubs access the stack, which faults if SP is misaligned
        skip = "kK"
    spec = "".join(c for c in spec if c not in skip)

    s.start_server({"MAX_THREADS": "0"})
    for part in s.split_spec(spec):
        dump, run = s.crash(f"threads {part}")
        expected = 1 + live_workers(part)
        dump.check(len(dump.threads) == expected, f"expected {expected} threads in the dump")
        check_crashed_main(dump, run)
        check_workers(dump, run, part)

        starts = [start for start, _ in dump.info.loads]
        for idx, kind in enumerate(part):
            if kind in "sp":
                continue
            dump.check(idx in run.worker_sps, f"sp of worker {idx} not printed")
            sp = run.worker_sps[idx]
            if kind in "FkK":
                sp -= next((n for prefix, n in STUB_PUSH.items() if target.startswith(prefix)), 0)
            check_value(dump, dump.thread(run.worker_tids[idx]).reg("sp"), sp, f"worker {idx} ({kind}) sp")
            dump.check(sp in starts, f"no stack segment starting at sp {sp:#x} of worker {idx} ({kind})")


@coredump_test
def harness(s: Session, case: str, **kwargs):
    if case == "crash":
        crash_stack(s, kwargs["kind"])
    elif case == "workers":
        workers(s, kwargs["spec"])
    else:
        raise ValueError(f"unknown case {case}")
