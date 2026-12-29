# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump-ci - RAM output: dump survives a real reboot of the target
#
# The server (test-coredump-ram) saves a dump in RAM and prints the same dump on the console. Then the target is
# rebooted and the server started again has to resend an identical dump - so nothing has to be decoded on the CI host.
# The dump is kept until the next crash, so it's resent after every reboot.
#
# Memory next to the dump is filled with a pattern, which is checked before and after reboot. It tells apart memory
# that's lost or overwritten on the way (reset, BootROM, plo, kernel) from a bug in the RAM output.
#
# Servers built into the multi drivers are tested as they are ("builtin" method): they use memory reserved in plo script
# and resend the dump to the console during boot.
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

import base64
import re
import time
from pathlib import Path
from typing import Tuple

import coredump_ci
from coredump_ci import DUMP_TIMEOUT, END_MARKER, PS_CMD_LEN, RESEND_HEADER, SERVER, START_MARKER, Console, parse_dump
from trunner.ctx import TestContext
from trunner.dut import Dut
from trunner.types import AppOptions, BootloaderOptions, ShellOptions, Status, TestOptions, TestResult


PROG = "test-coredump-ram"

REBOOTS = 2

DUMP_SIZE = 0x1000
PATTERN_SIZE = 0x1000

# Physical address of DUMP_SIZE + PATTERN_SIZE bytes, which aren't used by BootROM, plo (image, data, RTT), the kernel
# or app loading in trunner. The memory isn't reserved - on NOMMU targets it's the end of the map used by applications,
# which is allocated from its beginning.
MEMORY = {
    # DDR above the part used by the kernel (128 MB)
    "armv7a9-zynq7000-zedboard": 0x10000000,
    "armv7a9-zynq7000-qemu": 0x10000000,
    # plo configures 256 MB of DDR and has its buffers at 0x87c00000 - 0x88208000
    "armv7a7-imx6ull-evk": 0x8C000000,
    # End of RAM G - RAM H is used for ECC until plo disables it
    "armv8m33-mcxn94x-frdm": 0x2005C000,
    "armv8m33-mcxn94x-frdm_cpu1": 0x2005C000,
    # Conventional memory far from both ends
    "ia32-generic-qemu": 0x06000000,
}


class Skip(Exception):
    pass


class RamServer:
    def __init__(self, con: Console, addr: int):
        self.con = con
        self.pid = None
        self.dump = f"{addr:#x} {DUMP_SIZE:#x}"
        self.pattern = f"{addr + DUMP_SIZE:#x} {PATTERN_SIZE:#x}"

    def cmd(self, args: str, expected: str) -> str:
        out = self.con.run(self.con.prog_cmd(PROG, args))
        # Output of the server in background may be mixed in
        assert expected in out, f"'{PROG} {args}' failed:\n{out}"
        return out

    def check_pattern(self, when: str):
        out = self.cmd(f"verify {self.pattern}", "verify: ")
        m = re.search(r"verify: (\d+) of (\d+) bytes changed, first at (0x[0-9a-f]+)", out)
        assert m, f"unknown output:\n{out}"
        assert m.group(1) == "0", (
            f"memory next to the dump ({self.pattern}) changed {when}: {m.group(1)} of {m.group(2)} bytes, "
            f"first at offset {m.group(3)} - this isn't a RAM output failure, the memory is lost or used by something "
            "else"
        )

    def start(self) -> str:
        """Starts the server, returns its output"""
        kill_standalone_server(self.con)

        # Line delay is needed only for slow physical consoles
        delay = 0 if self.con.ctx.target.name.endswith("-qemu") else 1000
        mark = len(self.con.log)
        self.con.run(self.con.background_cmd(PROG, f"server {self.dump} {delay}"))
        for _ in range(60):
            self.con.drain(1)
            log = self.con.log[mark:]
            if f"{PROG}: server started" in log or "Coredump server: stopped: " in log:
                break
        else:
            raise AssertionError(f"server didn't start:\n{log}")

        # It may still fail to register in the kernel
        self.con.drain(2)
        log = self.con.log[mark:]
        started = re.search(rf"{PROG}: server started, pid (\d+)", log)
        self.pid = started.group(1) if started else None
        m = re.search(r"Coredump server: stopped: (.*)", log)
        if m:
            self.pid = None
        if m and m.group(1).startswith("EBUSY"):
            raise Skip("can't replace the running coredump server")
        if m and m.group(1).startswith("ENOSYS"):
            raise Skip("kernel built without COREDUMP_SUPPORT=y")
        assert m is None, f"server failed:\n{log}"
        return log

    def crash(self) -> str:
        """Crashes a program, returns the dump printed on the console"""
        mark = len(self.con.log)
        self.con.send_cmd(self.con.prog_cmd(PROG, "crash"))
        for _ in range(60):
            self.con.drain(1)
            log = self.con.log[mark:]
            if END_MARKER in log:
                break
        # RAM output ends the dump just after CONSOLE
        self.con.drain(1)
        return find_dump(self.con, self.con.log[mark:])[1]

    def stop(self):
        if self.pid is not None:
            self.con.run(f"kill -s KILL {self.pid}")


def kill_standalone_server(con: Console):
    """Kernel accepts a single server - standalone one may be started on boot or by the previous test"""
    for line in con.run("ps").splitlines():
        fields = line.split()
        if len(fields) < 2 or not fields[0].isdigit():
            continue
        # psh ps truncates the command
        names = [Path(word).name for word in fields[1:] if len(word) >= PS_CMD_LEN or Path(word).name == SERVER]
        if any(name and SERVER.startswith(name) for name in names):
            con.run(f"kill -s KILL {fields[0]}")


def find_dump(con: Console, log: str) -> Tuple[str, str]:
    """Returns (header, data) of the only dump in the log"""
    assert log.count(START_MARKER) == 1 and END_MARKER in log, f"expected a single dump:\n{log}"
    raw = log.split(START_MARKER)[1].split(END_MARKER)[0]
    header, data, _ = parse_dump(con, raw)
    return header, "".join(data)


def decode_dump(con: Console, log: str) -> Tuple[str, bytes]:
    header, data = find_dump(con, log)
    return header, base64.b64decode(data)


def reboot(dut: Dut, ctx: TestContext, method: str):
    """Reboots the target and waits for the shell

    It's done in the same way as before a test - programs in syspage of NOMMU targets have to be loaded again by plo.
    """
    target = ctx.target
    if method == "software":
        assert target.rootfs, "programs can't be loaded again after software reboot"
        con = Console(dut, ctx)
        con.send_cmd(con.prog_cmd(PROG, "reboot"))

    def shell_ready(_: TestResult) -> TestResult:
        # The shell harness expects a prompt after the test
        dut.sendline("")
        return TestResult(status=Status.OK)

    options = TestOptions(
        name="reboot",
        harness=shell_ready,
        bootloader=None if target.rootfs else BootloaderOptions(apps=[AppOptions(file=PROG, exec=False)]),
        shell=ShellOptions(),
        should_reboot=method == "reset",
    )
    target.build_test(options)(TestResult("reboot"))


def ram_reboot(dut: Dut, ctx: TestContext, method: str) -> str:
    addr = MEMORY[ctx.target.name]
    con = Console(dut, ctx)
    con.drain(0.5)
    server = RamServer(con, addr)

    server.cmd(f"fill {server.dump}", "filled")
    server.cmd(f"fill {server.pattern}", "filled")
    log = server.start()
    assert START_MARKER not in log, f"unexpected dump in a memory filled with the pattern:\n{log}"
    printed = server.crash()
    server.check_pattern("before reboot")

    for i in range(1, REBOOTS + 1):
        reboot(dut, ctx, method)

        # A new system: nothing of the previous one is running
        con = Console(dut, ctx)
        server = RamServer(con, addr)
        server.check_pattern(f"during reboot {i}")
        log = server.start()
        assert START_MARKER in log, f"dump wasn't resent after reboot {i}, but the memory next to it is intact:\n{log}"
        header, resent = find_dump(con, log)
        assert header == RESEND_HEADER, f"unexpected header of the dump resent after reboot {i}: {header}"
        assert resent == printed, f"dump resent after reboot {i} differs from the original:\n{printed}\n\n{resent}"

    # Kernel accepts a single server - leave the place for the next tests
    server.stop()
    return printed


def boot_log(dut: Dut, ctx: TestContext) -> str:
    """Resets the target, returns its output from reset to the end of the resent dump and the shell prompt

    The standard shell harness isn't used, as it disables passing the kernel log (which the builtin server prints to)
    to the console as soon as the shell is ready - the dump may be still being printed then.
    """
    con = Console(dut, ctx)

    def capture(_: TestResult) -> TestResult:
        deadline = time.time() + DUMP_TIMEOUT
        while END_MARKER not in con.log or con.prompt not in con.log:
            assert time.time() < deadline, f"no resent dump or shell prompt after reboot:\n{con.log}"
            # There is nothing to wait for if the server is running without the RAM output
            m = re.search(r"Coredump server: (RAM output disabled|not started|stopped): [^\n]*\n", con.log)
            assert m is None, f"{m.group(0)}\n{con.log}"
            con.drain(1)
        return TestResult(status=Status.OK)

    # Without the bootloader stage - plo starts the system by itself and no programs have to be loaded
    options = TestOptions(name="reboot", harness=capture, bootloader=None, shell=None, should_reboot=True)
    ctx.target.build_test(options)(TestResult("reboot"))
    return con.log


def builtin_reboot(dut: Dut, ctx: TestContext) -> str:
    con = Console(dut, ctx)
    con.drain(0.5)
    con.enable_klog()
    # Whole dump with markers, without other console output
    printed = decode_dump(con, coredump_ci.capture_dump(con))[1]
    # RAM output ends the dump just after CONSOLE
    con.drain(1)

    for i in range(1, REBOOTS + 1):
        con = Console(dut, ctx)
        header, resent = decode_dump(con, boot_log(dut, ctx))
        assert header == RESEND_HEADER, f"unexpected header of the dump resent after reboot {i}: {header}"
        # Reserved memory may be smaller than the dump
        assert resent and printed.startswith(resent), (
            f"dump resent after reboot {i} differs from the original:\n{printed.hex()}\n\n{resent.hex()}"
        )
    return f"{len(resent)} of {len(printed)} bytes"


def harness(dut: Dut, ctx: TestContext, result: TestResult, **kwargs) -> TestResult:
    try:
        if kwargs["method"] == "builtin":
            size = builtin_reboot(dut, ctx)
        else:
            size = f"{len(ram_reboot(dut, ctx, kwargs['method']))} base64 characters"
        msg = f"Dump resent after each of {REBOOTS} reboots ({size})\n"
        return TestResult(msg=msg, status=Status.OK)
    except Skip as e:
        return TestResult(msg=f"{e}\n", status=Status.SKIP)
    finally:
        # trunner expects a prompt after the harness
        dut.sendline("")
