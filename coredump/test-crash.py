# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - single thread crashes of different kinds
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

from coredump.coredump_tools import (
    CRASH_MARKER,
    MARKER_BASE,
    TRAP_SIGNALS,
    Session,
    Skip,
    check_backtrace,
    check_crashed_main,
    check_marker,
    check_prog_path,
    check_signal,
    check_value,
    coredump_test,
    default_request,
    is_cortex_m,
    is_nommu,
    reg_val,
    regs_for_target,
)


CRASH_SIGNALS = {
    "abort": ["SIGABRT"],
    "segv": ["SIGSEGV", "SIGBUS"],
    "trap": TRAP_SIGNALS,
    "regs": ["SIGILL"],
}

CRASH_FUNCS = {
    "abort": "crash_abort",
    "segv": "crash_segv",
    "trap": "crash_trap",
}


def crash_kind(s: Session, kind: str):
    if kind == "segv" and is_nommu(s.ctx):
        raise Skip("NULL access doesn't fault on NOMMU targets")
    s.start_server()
    dump, run = s.crash(kind)
    check_prog_path(dump)
    check_signal(dump, CRASH_SIGNALS[kind])
    check_crashed_main(dump, run, CRASH_FUNCS[kind])
    dump.check(len(dump.threads) == 1, "single threaded process has more threads in the dump")


def crash_regs(s: Session):
    """Thread context of a fault: pc at the faulting instruction and general purpose registers"""
    regs = regs_for_target(s.ctx)
    if regs is None:
        raise Skip(f"regs scenario not implemented for {s.ctx.target.name}")

    s.start_server()
    request = default_request()
    request["registers"] = ["pc", "sp"] + regs
    request["global_exprs"].append("(unsigned long)&coredump_regsFault")
    dump, _ = s.crash("regs", request=request)

    # Kernel doesn't map undefined instruction to a signal on Cortex-M
    check_signal(dump, CRASH_SIGNALS["regs"] + (["SIGKILL"] if is_cortex_m(s.ctx) else []))
    crashed = dump.crashed
    dump.check(crashed.funcs[:1] == ["crash_regs"], "crash_regs() should be the newest frame")
    check_backtrace(dump, crashed, ["crash_regs", "main"])

    fault = dump.glob("(unsigned long)&coredump_regsFault")
    pc = crashed.reg("pc")
    dump.check("value" in fault and "value" in pc, "pc or coredump_regsFault can't be read")
    # Thumb state bit isn't a part of the address
    check_value(dump, {"value": pc["value"] & ~1}, fault["value"] & ~1, "pc")

    for n, reg in enumerate(regs, start=1):
        check_value(dump, crashed.reg(reg), reg_val(n), f"${reg}")


def crash_recurse(s: Session, depth: int):
    """Deep stack - all frames are unwound from the dumped stack"""
    s.start_server()
    dump, _ = s.crash(f"recurse {depth}")
    check_signal(dump, CRASH_SIGNALS["abort"])
    crashed = dump.crashed

    check_backtrace(dump, crashed, ["crash_abort", "crash_recurse", "main"])
    check_marker(dump, crashed, "crash_abort", CRASH_MARKER)
    cnt = crashed.funcs.count("crash_recurse")
    dump.check(cnt == depth + 1, f"expected {depth + 1} crash_recurse() frames, got {cnt}")
    # The newest crash_recurse frame is the deepest one ("depth" itself may be optimized out)
    check_value(dump, crashed.expr("crash_recurse", "frame[0]"), MARKER_BASE, "crash_recurse frame[0]")


@coredump_test
def harness(s: Session, case: str, **kwargs):
    if case == "regs":
        crash_regs(s)
    elif case == "recurse":
        crash_recurse(s, int(kwargs.get("depth", 10)))
    else:
        crash_kind(s, case)
