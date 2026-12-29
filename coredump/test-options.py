# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - server settings: dumped content, runtime changes, server arguments
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

from coredump.coredump_tools import (
    BSS_MARKER,
    CRASH_MARKER,
    DATA_MARKER,
    HEAP_CONTENT,
    MARKER_BASE,
    SERVER,
    Dump,
    Session,
    Skip,
    check_backtrace,
    check_crashed_main,
    check_marker,
    check_unreadable,
    check_value,
    check_workers,
    coredump_test,
    is_nommu,
    live_workers,
)


SPEC = "sm"
THREADS = 1 + live_workers(SPEC)

# Architectures which dump FP context when FP_CONTEXT is set (see libcoredumpsrv/hal/*/cpu.h)
FP_TARGETS = ("ia32", "aarch64", "riscv64", "armv7a", "armv7r", "armv8r", "armv8m", "sparcv8leon")


def check_not_runtime_value(dump: Dump, val: dict, runtime: int, what: str):
    """Memory that isn't dumped is either unreadable or read by GDB from the program ELF"""
    dump.check(val.get("value") != runtime, f"{what}: has runtime value {runtime:#x}, but shouldn't be dumped")


def check_globals_dumped(dump: Dump):
    check_value(dump, dump.glob("coredump_dataMarker"), DATA_MARKER, "coredump_dataMarker (.data)")
    check_value(dump, dump.glob("coredump_bssMarker"), BSS_MARKER, "coredump_bssMarker (.bss)")
    heap = dump.memory["heap"]
    dump.check("value" in heap, f"heap can't be read: {heap.get('error')}")
    dump.check(bytes.fromhex(heap["value"]) == HEAP_CONTENT, "heap content doesn't match")


def check_globals_not_dumped(s: Session, dump: Dump):
    if is_nommu(s.ctx):
        # Stack of a thread is dumped up to the end of its memory segment, which may contain other data on NOMMU
        return
    check_not_runtime_value(dump, dump.glob("coredump_dataMarker"), DATA_MARKER, "coredump_dataMarker (.data)")
    check_not_runtime_value(dump, dump.glob("coredump_bssMarker"), BSS_MARKER, "coredump_bssMarker (.bss)")
    check_unreadable(dump, dump.memory["heap"], "heap")


def mem_scope(s: Session, scope: str):
    s.start_server({"MAX_THREADS": "0", "MEM_SCOPE": scope})
    dump, run = s.crash(f"threads {SPEC}")
    dump.check(len(dump.threads) == THREADS, f"expected {THREADS} threads")
    crashed = dump.crashed
    loads = len(dump.info.loads)

    if scope == "NONE":
        dump.check(loads == 0, f"expected no memory segments, got {loads}")
        # Registers only - the crashed thread is still in a known function
        for t in dump.threads:
            dump.check("value" in t.reg("pc") and "value" in t.reg("sp"), f"thread {t.num} registers can't be read")
        dump.check(crashed.funcs[:1] not in ([], [None]), "pc of the crashed thread doesn't resolve to a function")
        check_unreadable(dump, crashed.expr("crash_abort", "marker"), "crash_abort marker")
        check_globals_not_dumped(s, dump)

    elif scope == "EXC_STACK":
        dump.check(loads == 1, f"expected only the crashed thread stack, got {loads} segments")
        check_crashed_main(dump, run)
        check_workers(dump, run, SPEC, readable=False)
        check_globals_not_dumped(s, dump)

    elif scope == "ALL_STACKS":
        dump.check(loads == THREADS, f"expected {THREADS} stack segments, got {loads}")
        check_crashed_main(dump, run)
        check_workers(dump, run, SPEC)
        check_globals_not_dumped(s, dump)

    elif scope == "ALL":
        dump.check(loads > THREADS, f"expected stacks and memory segments, got {loads} segments")
        check_crashed_main(dump, run)
        check_workers(dump, run, SPEC)
        check_globals_dumped(dump)

    else:
        raise ValueError(f"unknown scope {scope}")


def max_threads(s: Session, n: int):
    # The builtin server can dump only a part of them
    spec = s.split_spec("ssss")[0]
    total = 1 + live_workers(spec)
    expected = total if n == 0 else min(n, total)

    s.start_server({"MAX_THREADS": str(n)})
    dump, run = s.crash(f"threads {spec}")
    dump.check(len(dump.threads) == expected, f"MAX_THREADS {n}: expected {expected} threads")
    dump.check(dump.info.thread_count == expected, f"MAX_THREADS {n}: expected {expected} NT_PRSTATUS notes")
    # Stack of every dumped thread (ALL_STACKS by default)
    dump.check(len(dump.info.loads) == expected, f"MAX_THREADS {n}: expected {expected} stack segments")
    # The crashed thread is always the first one
    check_crashed_main(dump, run)
    for t in dump.threads[1:]:
        dump.check(t.has_func("worker_sleep"), f"thread {t.num} isn't a worker")
        check_marker(dump, t, "worker_sleep", MARKER_BASE + run.worker_idx(t.tid))


def max_stack_size(s: Session, size: int):
    depth = 16
    s.start_server({"MAX_STACK_SIZE": str(size)})
    dump, _ = s.crash(f"recurse {depth}")
    crashed = dump.crashed
    dump.check(len(dump.info.loads) == 1, "expected a single stack segment")
    seg_size = dump.info.loads[0][1]
    dump.check(seg_size == size, f"stack segment of {seg_size} bytes, expected MAX_STACK_SIZE {size}")
    # The newest frames are dumped, the oldest ones are cut
    check_marker(dump, crashed, "crash_abort", CRASH_MARKER)
    dump.check(crashed.funcs.count("crash_recurse") < depth + 1, "backtrace should be cut by MAX_STACK_SIZE")
    dump.check("main" not in crashed.funcs, "main() frame shouldn't be in the cut stack")

    # Unlimited again - set at runtime
    s.set("MAX_STACK_SIZE", 0)
    dump, _ = s.crash(f"recurse {depth}")
    crashed = dump.crashed
    dump.check(dump.info.loads[0][1] > size, "stack segment should be bigger without MAX_STACK_SIZE")
    dump.check(crashed.funcs.count("crash_recurse") == depth + 1, "backtrace should be complete")
    check_backtrace(dump, crashed, ["crash_abort", "crash_recurse", "main"])


def fp_context(s: Session):
    if not s.ctx.target.name.startswith(FP_TARGETS):
        raise Skip(f"FP context isn't dumped on {s.ctx.target.name}")

    s.start_server({"MAX_THREADS": "0", "FP_CONTEXT": "1"})
    dump, run = s.crash(f"threads {SPEC}")
    dump.check(dump.info.fp_note_count == THREADS, f"FP_CONTEXT 1: expected FP note for each of {THREADS} threads")
    # FP state is a part of the dumped thread context - everything else must still be in place
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC)

    s.set("FP_CONTEXT", 0)
    dump, run = s.crash(f"threads {SPEC}")
    dump.check(dump.info.fp_note_count == 0, "FP_CONTEXT 0: expected no FP notes")
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC)


def mem_chunk(s: Session, chunk: int):
    """Memory is mapped from the crashed process in chunks, also not page aligned ones"""
    s.start_server({"MAX_THREADS": "0", "MEM_SCOPE": "ALL"}, extra_args=f"-c {chunk}")
    dump, run = s.crash(f"threads {SPEC}")
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC)
    check_globals_dumped(dump)


def check_settings(s: Session, expected: dict):
    settings = s.get_settings()
    for name, value in expected.items():
        assert settings.get(name) == str(value), f"setting {name} = {settings.get(name)}, expected {value}\n{settings}"


def runtime_set(s: Session):
    s.start_server()
    # Library defaults (see <coredumpsrv/defaults.h>)
    check_settings(s, {
        "CONSOLE.ENABLED": 1, "CONSOLE.MAX_THREADS": 4, "CONSOLE.MAX_STACK_SIZE": 0,
        "CONSOLE.MEM_SCOPE": "ALL_STACKS", "CONSOLE.FP_CONTEXT": 0,
        "FILE.MAX_THREADS": 4, "FILE.MEM_SCOPE": "ALL_STACKS",
    })  # fmt: skip

    # Common setting changes all outputs
    s.set("MAX_THREADS", 2)
    check_settings(s, {"CONSOLE.MAX_THREADS": 2, "FILE.MAX_THREADS": 2})

    # Output setting changes only the output
    s.set("CONSOLE.MAX_THREADS", 1)
    check_settings(s, {"CONSOLE.MAX_THREADS": 1, "FILE.MAX_THREADS": 2})
    dump, run = s.crash(f"threads {SPEC}")
    dump.check(len(dump.threads) == 1, "CONSOLE.MAX_THREADS 1: expected a single thread")
    check_crashed_main(dump, run)

    # Multiple settings in one command
    s.run("coredump -s CONSOLE.MAX_THREADS=0 --set CONSOLE.MEM_SCOPE=EXC_STACK", result=True)
    check_settings(s, {"CONSOLE.MAX_THREADS": 0, "CONSOLE.MEM_SCOPE": "EXC_STACK"})
    dump, run = s.crash(f"threads {SPEC}")
    dump.check(len(dump.threads) == THREADS, f"expected {THREADS} threads")
    dump.check(len(dump.info.loads) == 1, "CONSOLE.MEM_SCOPE EXC_STACK: expected a single segment")
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC, readable=False)


def server_args(s: Session):
    s.start_server({"MAX_THREADS": "2", "CONSOLE.MEM_SCOPE": "NONE"}, extra_args="-c 0x100")
    check_settings(s, {"CONSOLE.MAX_THREADS": 2, "FILE.MAX_THREADS": 2, "CONSOLE.MEM_SCOPE": "NONE",
                       "FILE.MEM_SCOPE": "ALL_STACKS"})
    dump, _ = s.crash(f"threads {SPEC}")
    dump.check(len(dump.threads) == 2, "MAX_THREADS 2: expected 2 threads")
    dump.check(len(dump.info.loads) == 0, "CONSOLE.MEM_SCOPE NONE: expected no memory")


def invalid_settings(s: Session):
    s.start_server()
    before = s.get_settings()

    cases = [
        ("coredump -s NOPE=1", "Unknown setting 'NOPE'"),
        ("coredump -s CONSOLE.NOPE=1", "Unknown setting 'CONSOLE.NOPE'"),
        ("coredump -s NOPE.MAX_THREADS=1", "Unknown output in 'NOPE.MAX_THREADS'"),
        ("coredump -s .MAX_THREADS=1", "Unknown output in '.MAX_THREADS'"),
        ("coredump -s CONSOLE_MAX_THREADS=1", "Unknown setting 'CONSOLE_MAX_THREADS'"),
        ("coredump -s MAX_MEM_CHUNK=1", "Unknown setting 'MAX_MEM_CHUNK'"),
        ("coredump -s MAX_THREADS_=1", "Unknown setting 'MAX_THREADS_'"),
        ("coredump -s MAX_THREAD=1", "Unknown setting 'MAX_THREAD'"),
        ("coredump -s MAX_THREADS=abc", "Invalid value 'abc'"),
        ("coredump -s MAX_THREADS=-1", "Invalid value '-1'"),
        ("coredump -s MAX_THREADS=12x", "Invalid value '12x'"),
        ("coredump -s MAX_THREADS=", "Invalid value ''"),
        ("coredump -s MEM_SCOPE=EVERYTHING", "Invalid value 'EVERYTHING'"),
        ("coredump -s CONSOLE.ENABLED=2", "Invalid value '2'"),
        ("coredump -s FP_CONTEXT=2", "Invalid value '2'"),
        ("coredump -s MAX_THREADS 1", "expected <name>=<value>"),
        ("coredump -s", "option requires an argument -- s"),
        ("coredump -x", "illegal option -- x"),
        ("coredump -g extra", "Unexpected argument 'extra'"),
    ]
    for cmd, msg in cases:
        out = s.run(cmd, result=False)
        assert msg in out, f"'{cmd}': expected '{msg}' in output:\n{out}"

    after = s.get_settings()
    assert before == after, f"settings changed by invalid commands:\nbefore: {before}\nafter: {after}"

    # Invalid server arguments - the server doesn't start
    s.stop_server()
    for args, msg in [("-s NOPE=1", "Unknown setting 'NOPE'"), ("-s MEM_SCOPE=X", "Invalid value 'X'"),
                      ("-s FILE.PATH=/x", "Unknown setting 'FILE.PATH'"), ("-s MAX_THREADS", "expected <name>=<value>"),
                      ("-m x", "Invalid value 'x' for -m"), ("--mem-chunk 1x", "Invalid value '1x' for -c"),
                      ("-p", "option requires an argument -- p"), ("-x", "illegal option -- x"),
                      ("-d 0 extra", "Unexpected argument 'extra'")]:
        mark = s.mark()
        s.start_server(defaults=False, extra_args=args, wait=False)
        s.drain(1)
        # The server prints in background - the prompt may come in the middle of its message
        assert msg in s.clean(s.since(mark)), f"'{SERVER} {args}': expected '{msg}':\n{s.since(mark)}"
        assert not s.pids(SERVER), f"server running with invalid arguments '{args}'"
        # Device of the killed server may be left - it's removed by the next server that starts
        out = s.run("coredump -g", result=False)
        assert "Current settings" not in out, f"server answers after invalid arguments '{args}':\n{out}"


def outputs_disabled(s: Session):
    s.start_server({"CONSOLE.ENABLED": "0", "FILE.ENABLED": "0"})
    s.crash_no_server("abort")
    s.expect_no_dump()

    # The crash was released - the next one is dumped
    s.set("CONSOLE.ENABLED", 1)
    dump, run = s.crash("abort")
    check_crashed_main(dump, run)


@coredump_test
def harness(s: Session, case: str, **kwargs):
    if case == "mem-scope":
        mem_scope(s, kwargs["scope"])
    elif case == "max-threads":
        max_threads(s, int(kwargs["n"]))
    elif case == "max-stack-size":
        max_stack_size(s, int(kwargs["size"]))
    elif case == "fp-context":
        fp_context(s)
    elif case == "mem-chunk":
        mem_chunk(s, int(kwargs["chunk"]))
    elif case == "runtime-set":
        runtime_set(s)
    elif case == "server-args":
        server_args(s)
    elif case == "invalid-settings":
        invalid_settings(s)
    elif case == "outputs-disabled":
        outputs_disabled(s)
    else:
        raise ValueError(f"unknown case {case}")
