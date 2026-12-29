# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - server lifecycle, kernel queue of crashed processes, crashes caused by signals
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
    PROG,
    SERVER,
    CrashRun,
    Session,
    check_backtrace,
    check_crashed_main,
    check_marker,
    check_signal,
    check_workers,
    coredump_test,
    live_workers,
)


# COREDUMP_QUEUE_MAX in phoenix-rtos-kernel/coredump/coredump.c
QUEUE_MAX = 2


def crash_before_server(s: Session):
    """Process crashed while no server is running waits in the kernel and is dumped when a server starts"""
    s.require_own_server("crash without a server")
    run = s.crash_no_server("threads s")
    s.expect_no_dump(2)

    s.start_server({"MAX_THREADS": "0"})
    dump = s.capture()
    s.inspect(dump, "s")
    check_crashed_main(dump, run)
    check_workers(dump, run, "s")


def queue_full(s: Session):
    """Only QUEUE_MAX crashes are kept for the server, the others are dropped"""
    s.require_own_server("crash without a server")
    # Crashes are told apart by tids of their main threads
    runs = [s.crash_no_server("threads s") for _ in range(QUEUE_MAX + 1)]
    queued = {r.main_tid for r in runs[:QUEUE_MAX]}
    assert None not in queued, "main tids not printed"

    s.start_server()
    dumped = set()
    for _ in range(QUEUE_MAX):
        dump = s.capture()
        s.inspect(dump, "s")
        check_backtrace(dump, dump.crashed, ["crash_abort", "main"])
        dumped.add(dump.crashed.tid)
    assert dumped == queued, f"dumped processes with main tids {dumped}, expected the first {QUEUE_MAX}: {queued}"
    s.expect_no_dump(3)

    # Queue is empty again - next crash is dumped right away
    dump, run = s.crash("abort")
    check_crashed_main(dump, run)


def restart(s: Session):
    """Killed server leaves stale settings device, which is replaced by a new instance"""
    s.start_server({"MAX_THREADS": "1"})
    s.stop_server()
    out = s.run("coredump -g", result=None)
    assert "Current settings" not in out, f"killed server still answers:\n{out}"

    s.start_server({"MAX_THREADS": "0"})
    settings = s.get_settings()
    assert settings["CONSOLE.MAX_THREADS"] == "0", f"settings of the old server: {settings}"
    dump, run = s.crash("threads ss")
    dump.check(len(dump.threads) == 3, "expected all threads (settings of the new server)")
    check_crashed_main(dump, run)
    check_workers(dump, run, "ss")


def second_instance(s: Session):
    """Second server doesn't take over the running one"""
    s.start_server({"MAX_THREADS": "1"})
    mark = s.mark()
    s.start_server({"MAX_THREADS": "0"}, wait=False)
    s.drain(1)
    log = s.since(mark)
    assert "Coredump server: /dev/coredumpctrl: E" in log, f"second server should fail:\n{log}"
    assert len(s.pids(SERVER)) == 1, "second server should exit"

    assert s.get_settings()["CONSOLE.MAX_THREADS"] == "1", "settings of the first server should be kept"
    dump, run = s.crash("threads ss")
    dump.check(len(dump.threads) == 1, "expected a single thread (settings of the first server)")
    check_crashed_main(dump, run)


def start_idle(s: Session, spec: str):
    """Starts test-coredump in background in idle scenario, returns its pid and output"""
    mark = s.mark()
    s.run(s.background_cmd(PROG, f"idle {spec}"))
    # Output of the background process may come before or after the prompt
    if "test-coredump: idle" not in s.since(mark):
        s.expect(r"test-coredump: idle", timeout=10)
    output = s.since(mark)
    pids = s.pids(PROG)
    assert len(pids) == 1, f"expected a single {PROG} process, got {pids}"
    return pids[0], output


def signal_crash(s: Session, signal: str):
    """Process terminated by a core dumping signal from another process is dumped"""
    # No spinning worker - it would starve the main thread before it reports being idle
    spec = "sc"
    s.start_server({"MAX_THREADS": "0"})
    pid, output = start_idle(s, spec)
    run = CrashRun.parse(output.replace("\r", ""))

    s.send_cmd(f"kill -s {signal} {pid}")
    dump = s.capture()
    s.inspect(dump, spec)
    check_signal(dump, [f"SIG{signal}"])
    dump.check(len(dump.threads) == 1 + live_workers(spec), "expected all threads")

    # Process-wide signal - any thread may be reported as the crashed one, but all must be in their states
    main = dump.thread(run.main_tid)
    check_backtrace(dump, main, ["main_idle", "main"])
    check_marker(dump, main, "main_idle", MAIN_MARKER)
    check_workers(dump, run, spec)


def signal_no_dump(s: Session, signal: str):
    """Process terminated by a signal which doesn't dump core isn't dumped"""
    s.start_server()
    pid, _ = start_idle(s, "s")
    s.run(f"kill -s {signal} {pid}")
    s.expect_no_dump(3)
    s.wait_gone(PROG)


@coredump_test
def harness(s: Session, case: str, **kwargs):
    if case == "crash-before-server":
        crash_before_server(s)
    elif case == "queue-full":
        queue_full(s)
    elif case == "restart":
        restart(s)
    elif case == "second-instance":
        second_instance(s)
    elif case == "signal":
        signal_crash(s, kwargs["signal"])
    elif case == "signal-no-dump":
        signal_no_dump(s, kwargs["signal"])
    else:
        raise ValueError(f"unknown case {case}")
