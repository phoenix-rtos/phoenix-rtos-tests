# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump-ci - coredump server smoke test
#
# Makes sure coredump_server is running (starts it if needed), crashes test-coredump-ci and captures the dump printed
# by the CONSOLE output. The dump isn't decoded here - it's printed in the test result to be verified manually
# (with gdb-phoenix-core.py from phoenix-rtos-hostutils and GDB).
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

import re
import time
from pathlib import Path
from typing import List, Optional, Tuple

import psh.tools.psh as psh
from trunner.ctx import TestContext
from trunner.dut import Dut
from trunner.types import Status, TestResult


PROG = "test-coredump-ci"
SERVER = "coredump_server"

START_MARKER = "_____________COREDUMP_START_____________"
END_MARKER = "______________COREDUMP_END______________"

# The dump saved by the RAM output isn't parsed by the server when it's resent, so it has a placeholder header
RESEND_HEADER = "resend: 0;"

ANSI_RE = re.compile(r"\x1b\[[\x30-\x3F]*[\x20-\x2F]*[\x40-\x7E]")
BASE64_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]+$")

PS_CMD_LEN = 16

SERVER_START_TIMEOUT = 15
# The console output may be slow on hardware targets
DUMP_TIMEOUT = 300


class Console:
    def __init__(self, dut: Dut, ctx: TestContext):
        self.dut = dut
        self.ctx = ctx
        self.prompt = ctx.target.shell_prompt
        self.rootfs = ctx.target.rootfs
        self.log = ""  # all target output seen, async messages of background processes may come in any command output

    def clean(self, text: str) -> str:
        return ANSI_RE.sub("", text).replace("\r", "")

    def drain(self, timeout: float = 0.5) -> str:
        proc = self.dut.pexpect_proc
        out = proc.buffer
        proc.buffer = proc.string_type()
        # pexpect keeps another copy of unmatched output, the next expect() would return it again
        proc._before = proc.buffer_type()
        out = self.clean(out + self.dut.read(size=1 << 20, timeout=timeout))
        self.log += out
        return out

    def send_cmd(self, cmd: str):
        self.dut.sendline(cmd)
        self.dut.expect(psh.EOL, timeout=10)

    def run(self, cmd: str, timeout: float = 30) -> str:
        self.send_cmd(cmd)
        self.dut.expect_exact(self.prompt, timeout=timeout)
        out = self.clean(self.dut.before)
        self.log += out
        return out

    def prog_cmd(self, prog: str, args: str = "") -> str:
        cmd = f"/bin/{prog}" if self.rootfs else f"sysexec {prog}"
        return f"{cmd} {args}".rstrip()

    def background_cmd(self, prog: str, args: str = "") -> str:
        """psh can't start a program in background on targets with rootfs - test-coredump-ci does it"""
        if self.rootfs:
            return f"/bin/{PROG} spawn /bin/{prog} {args}".rstrip()
        return f"sysexec -d {prog} {args}".rstrip()

    def running(self, prog: str) -> bool:
        """psh ps truncates CMD to PS_CMD_LEN, busybox ps prints the whole command line"""
        out = self.run("ps")
        for line in out.splitlines():
            fields = line.split()
            if len(fields) < 2 or not fields[0].isdigit():
                continue
            # Command is the last column (it's the only one which may contain spaces)
            for word in fields[1:]:
                name = Path(word).name
                if name == prog or (len(word) >= PS_CMD_LEN and name and prog.startswith(name)):
                    return True
        return False

    def server_settings(self) -> Optional[str]:
        """Settings printed by 'coredump -g', None if no server with the control device responds"""
        out = self.run("coredump -g")
        if re.search(r"Unknown command|coredump:? not found", out):
            raise AssertionError(f"shell without 'coredump' applet - project built without COREDUMP_SUPPORT=y:\n{out}")
        if "Current settings:" in out and "Failed to read settings" not in out:
            return out
        return None

    def enable_klog(self):
        """Server built into a driver started from syspage prints to the kernel log, not directly to the console.

        trunner disables passing the kernel log to the console ('dmesg -D') while the test runs - the dump would stay
        in the kernel log buffer (and get overwritten there). Targets without /dev/kmsgctrl print an error, which is
        harmless - the kernel log is always passed to the console there.
        """
        self.run("dmesg -E")


def start_server(con: Console) -> Tuple[str, str]:
    """Starts coredump_server in background, returns (how the server runs, its settings).

    Kernel accepts only one server waiting for crashes, others get -EBUSY from coredumpWait() and exit. That's how
    a server running from boot without the control device ('coredump -g' doesn't work with it) is detected - e.g.
    the one built into imxrt-multi and stm32l4-multi.
    """
    args = "-s FILE.ENABLED=0"
    if con.ctx.target.name.endswith("-qemu"):
        # Line delay is needed only for slow physical consoles
        args = f"-d 0 {args}"

    mark = len(con.log)
    con.run(con.background_cmd(SERVER, args))
    deadline = time.time() + SERVER_START_TIMEOUT
    # Control device is created before coredumpWait() - give the server time to fail before asking it for settings
    con.drain(2)
    while True:
        log = con.log[mark:]
        m = re.search(r"Coredump server: stopped: (\w+)[^\n]*", log)
        if m and m.group(1) == "EBUSY":
            return "builtin (another server already waits for crashes, test's one got EBUSY)", ""
        assert m is None, f"{SERVER} failed: {m.group(0)}\n{log}"

        # If the control device responds, but the server isn't in ps, it may have failed meanwhile - check the log again
        settings = con.server_settings()
        if settings is not None and con.running(SERVER):
            return "started by the test", settings
        assert time.time() < deadline, f"{SERVER} didn't start:\n{con.log[mark:]}"
        con.drain(0.5)


def parse_dump(con: Console, raw: str) -> Tuple[str, List[str], List[str]]:
    """Splits console output between dump markers into (header, data lines, other output)"""
    text = con.clean(raw).replace(con.prompt, "")
    lines = [line for line in text.split("\n") if line.strip()]

    header = None
    data, noise = [], []
    for line in lines:
        if header is None:
            if re.match(r"^(.*): (.*);$", line):
                header = line
            else:
                noise.append(line)
        elif BASE64_LINE_RE.match(line):
            data.append(line)
        else:
            noise.append(line)

    assert header is not None, f"dump header not found:\n{text}"
    assert data, f"dump without data:\n{text}"
    return header, data, noise


def capture_dump(con: Console) -> str:
    con.send_cmd(con.prog_cmd(PROG, "abort"))
    before = ""
    while True:
        con.dut.expect_exact(START_MARKER, timeout=60)
        before += con.dut.before
        con.dut.expect_exact(END_MARKER, timeout=DUMP_TIMEOUT)
        # The end of a resent dump may be lost if passing the kernel log to the console was disabled in the middle of it
        cut, _, raw = con.dut.before.rpartition(START_MARKER)
        before += cut
        header, data, noise = parse_dump(con, raw)
        if header != RESEND_HEADER:
            break
        # Dump of a previous crash, saved by the RAM output and resent on boot
        before += raw
    # The shell is notified about the crash before the dump starts, the prompt may come before or inside the dump
    if con.prompt not in before + raw:
        con.dut.expect_exact(con.prompt, timeout=10)

    assert Path(header.split(":")[0]).name == PROG, f"dump of unexpected program: {header}"

    dump = "\n".join([START_MARKER, header] + data + [END_MARKER])
    if noise:
        dump += "\n\nConsole output inside the dump (not part of it):\n" + "\n".join(noise)
    return dump


def harness(dut: Dut, ctx: TestContext, result: TestResult, **kwargs) -> TestResult:
    con = Console(dut, ctx)
    try:
        con.drain(0.5)

        if kwargs.get("builtin_server", False):
            # Server built into the multi driver (imxrt-multi, stm32l4-multi) runs from boot without the control
            # device, so 'coredump -g' can't see it. The standalone server isn't loaded on these targets.
            how, settings = "builtin in the multi driver (no control device, settings unavailable)", ""
        else:
            settings = con.server_settings()
            if settings is not None:
                how = "already running"
                assert con.running(SERVER), f"'coredump -g' works, but {SERVER} not found in ps:\n{con.log}"
            else:
                how, settings = start_server(con)

        if not settings:
            con.enable_klog()

        dump = capture_dump(con)

        if ctx.logdir:
            path = Path(ctx.logdir) / "coredump-ci" / f"{ctx.target.name}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(dump + "\n")

        msg = (
            f"{SERVER}: {how}\n"
            f"{settings.strip() or '-'}\n\n"
            f"Captured coredump of {PROG} on {ctx.target.name}:\n{dump}\n"
        )
        return TestResult(msg=msg, status=Status.OK)
    finally:
        # trunner expects a prompt after the harness
        dut.sendline("")
