# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - crashes of multithreaded processes
#
# Worker threads are kept in distinct states when the process crashes, so that all ways of getting
# the userspace context of a thread are covered:
#   s, m, c - blocked in a syscall (sleep, mutex, condition variable),
#   p       - running in userspace, preempted by an interrupt,
#   e       - ended before the crash (shouldn't be dumped).
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

from coredump.coredump_tools import (
    MAIN_MARKER,
    MARKER_BASE,
    TRAP_SIGNALS,
    WORKER_FUNCS,
    Session,
    check_backtrace,
    check_crashed_main,
    check_marker,
    check_signal,
    check_workers,
    coredump_test,
    live_workers,
)


def main_crashes(s: Session, spec: str):
    """Main thread crashes, workers in states given by spec"""
    s.start_server({"MAX_THREADS": "0"})
    for part in s.split_spec(spec):
        dump, run = s.crash(f"threads {part}")

        check_signal(dump, ["SIGABRT"])
        check_crashed_main(dump, run)
        expected = 1 + live_workers(part)
        dump.check(len(dump.threads) == expected, f"expected {expected} threads in the dump")
        dump.check(dump.info.thread_count == expected, f"expected {expected} NT_PRSTATUS notes")
        check_workers(dump, run, part)


def worker_crashes(s: Session, spec: str):
    """The first 'x' worker crashes, main waits for it in pthread_join() (syscall)"""
    s.start_server({"MAX_THREADS": "0"})
    dump, run = s.crash(f"thread-crash {spec}")

    crash_idx = spec.index("x")
    check_signal(dump, ["SIGABRT"])
    crashed = dump.crashed
    dump.check(crashed.tid == run.worker_tids[crash_idx], f"crashed thread should be worker {crash_idx}")
    check_backtrace(dump, crashed, ["crash_abort", "worker_crash"])
    check_marker(dump, crashed, "worker_crash", MARKER_BASE + crash_idx)

    main = dump.thread(run.main_tid)
    dump.check(main.num != 1, "main thread shouldn't be reported as the crashed one")
    check_backtrace(dump, main, ["main_join", "main"])
    check_marker(dump, main, "main_join", MAIN_MARKER)

    expected = 1 + live_workers(spec)
    dump.check(len(dump.threads) == expected, f"expected {expected} threads in the dump")
    check_workers(dump, run, spec)


def simultaneous(s: Session, spec: str):
    """Multiple threads crash at the same time - the process is dumped once, with one of them as the crashed one"""
    s.start_server({"MAX_THREADS": "0"})
    # Crashing workers go first
    spec = s.split_spec(spec)[0]
    dump, run = s.crash(f"thread-crash {spec}")

    check_signal(dump, TRAP_SIGNALS)
    crashing = [run.worker_tids[i] for i, c in enumerate(spec) if c == "a"]
    crashed = dump.crashed
    dump.check(crashed.tid in crashing, f"crashed thread (tid {crashed.tid}) isn't one of crashing ones {crashing}")
    check_backtrace(dump, crashed, ["crash_simultaneous", "worker_simultaneous"])
    # Thread index is known from its tid ("idx" argument may be optimized out)
    idx = run.worker_idx(crashed.tid)
    check_marker(dump, crashed, "crash_simultaneous", MARKER_BASE + idx)

    expected = 1 + live_workers(spec)
    dump.check(len(dump.threads) == expected, f"expected {expected} threads in the dump")
    for i, c in enumerate(spec):
        if c == "e":
            continue
        # Other crashing threads may be killed before or after reaching the crash, their worker frame is there anyway
        func = WORKER_FUNCS[c]
        thread = dump.thread(run.worker_tids[i])
        dump.check(thread.has_func(func), f"worker {i} not in {func}()")
        check_marker(dump, thread, func, MARKER_BASE + i)

    # Only one dump of the process
    s.expect_no_dump(3)


@coredump_test
def harness(s: Session, case: str, spec: str, **kwargs):
    if case == "main":
        main_crashes(s, spec)
    elif case == "worker":
        worker_crashes(s, spec)
    elif case == "simultaneous":
        simultaneous(s, spec)
    else:
        raise ValueError(f"unknown case {case}")
