# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - RAM output: last dump kept in memory which survives reboot, resent when the server starts
#
# coredump_server doesn't use the RAM output, so test-ramdump is used instead. Reboot is simulated by restarting it -
# memory with the dump is kept by another process.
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
    BSS_MARKER,
    DATA_MARKER,
    PROG,
    Session,
    check_core_signal,
    check_crashed_main,
    check_value,
    check_workers,
    coredump_test,
    live_workers,
)


RAM_PROG = "test-ramdump"
SPEC = "sm"
THREADS = 1 + live_workers(SPEC)
MEM_SIZE = 32 * 1024

# Offsets in memory: ram_hdr_t (see libcoredumpsrv/outputs/ram.c) followed by the dump
OFFS_MAGIC, OFFS_LEN, OFFS_STATUS, OFFS_CRC, OFFS_DATA = 0, 4, 8, 12, 16


class RamSession:
    def __init__(self, s: Session, size: int = MEM_SIZE):
        self.s = s
        self.size = size
        s.kill_all(RAM_PROG)
        s.wait_gone(RAM_PROG)

        mark = s.mark()
        s.run(s.background_cmd(RAM_PROG, f"mem {size}"))
        mem_re = r"test-ramdump: memory (0x[0-9a-f]+)\r*\n"
        # Output of the background process may come before or after the prompt
        if not re.search(mem_re, s.since(mark)):
            s.expect(mem_re, timeout=10)
        self.addr = re.search(mem_re, s.since(mark)).group(1)
        self.mem_pids = s.pids(RAM_PROG)
        assert len(self.mem_pids) == 1, f"expected a single {RAM_PROG} process, got {self.mem_pids}"

    def start(self, resend: str = "CONSOLE", order: str = "ram-first") -> int:
        """Starts the server, returns transcript position before the start"""
        delay = 0 if self.s.ctx.target.name.endswith("-qemu") else 1000
        mark = self.s.mark()
        self.s.run(self.s.background_cmd(RAM_PROG, f"server {self.addr} {self.size} {resend} {order} {delay}"))
        self.s.wait_server(mark)
        return mark

    def stop(self):
        for pid in self.s.pids(RAM_PROG):
            if pid not in self.mem_pids:
                self.s.run(f"kill -s KILL {pid}")

    def restart(self, **kwargs) -> int:
        self.wait_dumped()
        self.stop()
        return self.start(**kwargs)

    def wait_dumped(self):
        """The server doesn't answer settings requests during a dump"""
        self.s.get_settings()

    def crash_to_ram(self, args: str = f"threads {SPEC}"):
        """Crashes test-coredump with the RAM output only"""
        self.s.set("CONSOLE.ENABLED", 0)
        run = self.s.crash_no_server(args)
        self.wait_dumped()
        self.s.expect_no_dump(1)
        return run

    def flip(self, offs: int):
        self.s.run(self.s.prog_cmd(RAM_PROG, f"flip {self.addr} {offs}"), result=True)

    def resent(self, spec: str = SPEC, **kwargs):
        """Captures dump resent when the server started"""
        dump = self.s.capture(timeout=30)
        self.s.inspect(dump, spec, **kwargs)
        # Saved dump isn't parsed by the server - process and signal are known only from its PROC record
        dump.check((dump.path, dump.signal) == ("resend", 0), "expected a placeholder header of a resent dump")
        dump.check(dump.core.name.startswith(f"{PROG}."), f"core {dump.core.name} isn't named after the process")
        check_core_signal(dump, ["SIGABRT"])
        return dump

    def check_log(self, mark: int, msg: str, expected: bool = True):
        log = self.s.clean(self.s.since(mark))
        assert (msg in log) == expected, f"'{msg}' {'' if expected else 'un'}expected in:\n{log}"


def resend(s: Session, order: str):
    """Saved dump is resent on every start, also to an output registered after RAM"""
    r = RamSession(s)
    # Random memory content isn't taken for a dump
    mark = r.start(order=order)
    s.expect_no_dump(1)
    r.check_log(mark, "Coredump server: RAM", expected=False)

    s.set("MAX_THREADS", 0)
    run = r.crash_to_ram()

    r.restart(order=order)
    dump = r.resent()
    dump.check(len(dump.threads) == THREADS, f"expected {THREADS} threads")
    dump.check(not any("incomplete" in line for line in dump.noise), "complete dump reported as incomplete")
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC)

    # Resending doesn't drop the dump
    for _ in range(2):
        r.restart(order=order)
        again = r.resent()
        again.check(again.core.read_bytes() == dump.core.read_bytes(), f"core differs from {dump.core}")
    # Once per start
    s.expect_no_dump(2)


def identical(s: Session):
    """CONSOLE and RAM outputs with the same settings produce the same core"""
    r = RamSession(s)
    r.start()
    s.set("MAX_THREADS", 0)
    console, run = s.crash(f"threads {SPEC}")
    r.restart()
    dump = r.resent()
    dump.check(console.core.read_bytes() == dump.core.read_bytes(), f"core differs from {console.core}")
    check_crashed_main(dump, run)


def last_only(s: Session):
    """New dump replaces the previous one, also when it's shorter"""
    r = RamSession(s)
    r.start()
    s.set("RAM.MAX_THREADS", 0)
    r.crash_to_ram("threads ssss")
    run = r.crash_to_ram("threads s")

    r.restart()
    dump = r.resent("s")
    dump.check(len(dump.threads) == 2, "expected 2 threads of the last crash")
    check_crashed_main(dump, run)
    check_workers(dump, run, "s")
    s.expect_no_dump(2)


def settings(s: Session):
    """RAM output has its own content settings, disabled one keeps the saved dump"""
    r = RamSession(s)
    r.start()
    s.run("coredump -s CONSOLE.MAX_THREADS=1 -s RAM.MAX_THREADS=0 -s RAM.MEM_SCOPE=ALL", result=True)
    values = s.get_settings()
    for name, value in {"CONSOLE.MAX_THREADS": "1", "RAM.MAX_THREADS": "0", "RAM.MEM_SCOPE": "ALL"}.items():
        assert values[name] == value, values
    console, run = s.crash(f"threads {SPEC}")
    console.check(len(console.threads) == 1, "CONSOLE.MAX_THREADS 1: expected a single thread")
    r.wait_dumped()

    s.set("RAM.ENABLED", 0)
    s.crash("abort", inspect=False)

    r.restart()
    dump = r.resent()
    dump.check(len(dump.threads) == THREADS, f"RAM.MAX_THREADS 0: expected {THREADS} threads")
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC)
    check_value(dump, dump.glob("coredump_dataMarker"), DATA_MARKER, "coredump_dataMarker (RAM.MEM_SCOPE ALL)")
    check_value(dump, dump.glob("coredump_bssMarker"), BSS_MARKER, "coredump_bssMarker (RAM.MEM_SCOPE ALL)")


def too_small(s: Session):
    """Beginning of a dump that doesn't fit is kept and marked as incomplete"""
    # Dumps are compressed - many threads are needed to exceed the memory
    spec = "s" * 16
    r = RamSession(s, size=2048)
    r.start()
    s.set("RAM.MAX_THREADS", 0)
    mark = s.mark()
    run = r.crash_to_ram(f"threads {spec}")
    r.check_log(mark, "Coredump server: RAM: ENOSPC")

    r.restart()
    dump = r.resent(spec, truncated=True)
    dump.check(any("incomplete: ENOSPC" in line for line in dump.noise), "incomplete dump isn't reported")
    dump.check("dump is truncated or corrupted" in dump.decoder_output, "decoder should report the truncated dump")
    dump.check(1 <= len(dump.threads) < 1 + len(spec), "expected only a part of threads")
    # The crashed thread and its stack go first
    check_crashed_main(dump, run)

    # Dump that fits is complete again
    s.set("RAM.MAX_THREADS", 1)
    mark = s.mark()
    run = r.crash_to_ram()
    r.check_log(mark, "ENOSPC", expected=False)
    r.restart()
    check_crashed_main(r.resent(), run)


def corrupted(s: Session):
    """Dump is resent only if all its data is intact"""
    r = RamSession(s)
    r.start()
    run = r.crash_to_ram()
    r.stop()

    # Lowest and highest byte of the length: slightly wrong and exceeding the memory (or the other way round)
    for offs in (OFFS_MAGIC, OFFS_LEN, OFFS_LEN + 3, OFFS_STATUS, OFFS_CRC, OFFS_DATA, OFFS_DATA + 200):
        r.flip(offs)
        mark = r.start()
        s.expect_no_dump(1)
        r.check_log(mark, "RAM resend", expected=False)
        r.stop()
        r.flip(offs)

    # All bits are restored
    r.start()
    check_crashed_main(r.resent(), run)


def resend_error(s: Session):
    """Dump that can't be resent is kept, the output still works"""
    r = RamSession(s)
    r.start()
    run = r.crash_to_ram()

    mark = r.restart(resend="NOPE")
    s.expect_no_dump(1)
    r.check_log(mark, "Coredump server: RAM resend: ENODEV")
    r.restart(resend="-")
    s.expect_no_dump(1)

    r.restart()
    check_crashed_main(r.resent(), run)

    r.restart(resend="NOPE")
    run = r.crash_to_ram()
    r.restart()
    check_crashed_main(r.resent(), run)


def register(s: Session):
    out = s.run(s.prog_cmd(RAM_PROG, "register"))
    assert "test-ramdump: register OK" in out, out


@coredump_test
def harness(s: Session, case: str, **kwargs):
    # Its own RAM output is tested by coredump-ci (ram-reset-builtin)
    s.require_own_server("test-ramdump server")
    try:
        if case == "resend":
            resend(s, kwargs["order"])
        elif case == "identical":
            identical(s)
        elif case == "last-only":
            last_only(s)
        elif case == "settings":
            settings(s)
        elif case == "too-small":
            too_small(s)
        elif case == "corrupted":
            corrupted(s)
        elif case == "resend-error":
            resend_error(s)
        elif case == "register":
            register(s)
        else:
            raise ValueError(f"unknown case {case}")
    finally:
        s.kill_all(RAM_PROG)
