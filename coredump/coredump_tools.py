# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - tools for coredump server tests
#
# Flow of a test:
#   1. coredump_server is started in background with given settings (Session.start_server),
#   2. test-coredump crashes in a known state (Session.crash),
#   3. the text dump printed by the CONSOLE output is captured, converted from PHCD to ELF core by gdb-phoenix-core.py
#      (with its CRC checked), and loaded into GDB together with test-coredump symbols (Host.inspect),
#   4. the test asserts the state seen by GDB (Inspection) and the core layout (CoreInfo).
#
# Requirements: project built with COREDUMP_SUPPORT=y, gdb-multiarch with python.
#
# On some targets the server is built into the multi driver (see BUILTIN_SERVER_PREFIXES). The kernel accepts a single
# server, so tests use that one instead of coredump_server. It has fixed settings, no control device and can't be
# restarted - tests that need any of these are skipped there.
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pexpect

import psh.tools.psh as psh
from trunner.ctx import TestContext
from trunner.dut import Dut
from trunner.types import Status, TestResult


PROG = "test-coredump"
SERVER = "coredump_server"

START_MARKER = "_____________COREDUMP_START_____________"
END_MARKER = "______________COREDUMP_END______________"

# Must match test-coredump.c
MARKER_BASE = 0xC0DE0000
CRASH_MARKER = MARKER_BASE + 0xFF
MAIN_MARKER = MARKER_BASE + 0xFE
DATA_MARKER_INIT = 0x11111111
DATA_MARKER = 0x22222222
BSS_MARKER = 0x33333333
HEAP_SIZE = 64
HEAP_CONTENT = bytes((0xA5 ^ i) & 0xFF for i in range(HEAP_SIZE))
WORKER_FUNCS = {
    "s": "worker_sleep",
    "m": "worker_mutex",
    "c": "worker_cond",
    "p": "worker_spin",
    "f": "worker_spinFp",
    "u": "worker_spinMisaligned",
    "U": "worker_spinMisalignedFp",
    "F": "worker_sleepFp",
    "k": "worker_sleepMisaligned",
    "K": "worker_sleepMisalignedFp",
    "x": "worker_crash",
    "a": "worker_simultaneous",
    "e": "worker_exit",
}


def reg_val(n: int) -> int:
    return 0x10101010 * n


# Registers loaded with reg_val(1..4) by the "regs" scenario, by target name prefix (see CRASH_REGS in test-coredump.c)
REGS = {
    "ia32": ["ecx", "edx", "esi", "edi"],
    "aarch64": ["x19", "x20", "x21", "x22"],
    "armv": ["r4", "r5", "r6", "r8"],
    "riscv64": ["s2", "s3", "s4", "s5"],
}

# The prompt is matched without escape codes: psh writes it in two parts ("\r\x1b[0J" and "(psh)% "),
# other processes' output may come in between
ANSI_RE = re.compile(r"\x1b\[[\x30-\x3F]*[\x20-\x2F]*[\x40-\x7E]")
BASE64_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]+$")

# Phoenix-RTOS signal numbers - printed in the dump header, GDB gets them translated to the Linux ones
SIGNALS = {
    "SIGQUIT": 3,
    "SIGILL": 4,
    "SIGTRAP": 5,
    "SIGABRT": 6,
    "SIGKILL": 9,
    "SIGBUS": 10,
    "SIGSEGV": 11,
}

# __builtin_trap() is an undefined instruction or a breakpoint depending on architecture. Kernel doesn't map breakpoint
# exceptions to a signal - they are reported as SIGKILL (see process_exception() in phoenix-rtos-kernel/proc/process.c)
TRAP_SIGNALS = ["SIGILL", "SIGTRAP", "SIGKILL"]

PS_CMD_LEN = 16

# psh command buffer is 128 bytes (CMDSZ in pshapp.c), longer lines are truncated
PSH_CMD_MAX = 120

ET_CORE = 4
PT_LOAD = 1
PT_NOTE = 4

NT_PRSTATUS = 1
NT_FPREGSET = 2
NT_ARM_VFP = 0x400
NT_LMA = 0x00414D4C

# Dump timeout, the console output may be slow on hardware targets
DUMP_TIMEOUT = 120


# Targets with the server built into imxrt-multi or stm32l4-multi, keep in sync with "load" in test.yaml
BUILTIN_SERVER_PREFIXES = ("armv7m7-imxrt", "armv7m4-stm32l4x6", "armv8m55-stm32n6")

# Its settings, defaults of the library (coredump_defaultContent)
BUILTIN_SETTINGS = {"MAX_THREADS": "4", "MAX_STACK_SIZE": "0", "MEM_SCOPE": "ALL_STACKS", "FP_CONTEXT": "0"}
BUILTIN_MAX_THREADS = int(BUILTIN_SETTINGS["MAX_THREADS"])

# Process path in the header of a saved dump sent again - the server doesn't parse it
RESEND_PATH = "resend"


class Skip(Exception):
    """Test can't be run on this target"""


class CoredumpUnsupported(Skip):
    """Target is built without coredump support"""


# Host side


@dataclass
class CoreInfo:
    """Layout of an ELF core file"""

    loads: List[tuple]  # (vaddr, size) of PT_LOAD segments
    notes: List[int]  # note types

    @classmethod
    def from_file(cls, path: Path) -> "CoreInfo":
        data = path.read_bytes()
        assert data[:4] == b"\x7fELF", f"{path} is not an ELF file"
        is64 = data[4] == 2  # ELFCLASS64
        endian = ">" if data[5] == 2 else "<"  # ELFDATA2MSB

        def unpack(fmt: str, offs: int) -> tuple:
            return struct.unpack_from(endian + fmt, data, offs)

        # e_type ... e_phoff ... e_phentsize, e_phnum
        assert unpack("H", 16) == (ET_CORE,), f"{path} is not a core file"
        (phoff,) = unpack("Q", 32) if is64 else unpack("I", 28)
        phentsize, phnum = unpack("HH", 54 if is64 else 42)

        loads = []
        notes = []
        for i in range(phnum):
            if is64:
                p_type, _, offs, vaddr, _, filesz = unpack("IIQQQQ", phoff + i * phentsize)
            else:
                p_type, offs, vaddr, _, filesz = unpack("IIIII", phoff + i * phentsize)
            if p_type == PT_LOAD:
                loads.append((vaddr, filesz))
            elif p_type == PT_NOTE:
                end = offs + filesz
                while offs < end:
                    namesz, descsz, n_type = unpack("III", offs)
                    notes.append(n_type)
                    # Name and descriptor are padded to 4 bytes
                    offs += 12 + ((namesz + 3) & ~3) + ((descsz + 3) & ~3)
        return cls(loads=loads, notes=notes)

    def count_notes(self, *types: int) -> int:
        return sum(1 for n in self.notes if n in types)

    @property
    def thread_count(self) -> int:
        return self.count_notes(NT_PRSTATUS)

    @property
    def fp_note_count(self) -> int:
        return self.count_notes(NT_FPREGSET, NT_ARM_VFP)


@dataclass
class Thread:
    num: int
    tid: int
    frames: List[dict]
    regs: Dict[str, dict]
    frame_exprs: Dict[str, Dict[str, dict]]

    @property
    def funcs(self) -> List[Optional[str]]:
        return [f["func"] for f in self.frames]

    def has_func(self, func: str) -> bool:
        return func in self.funcs

    def expr(self, func: str, expr: str) -> dict:
        return self.frame_exprs.get(func, {}).get(expr, {"error": f"no frame of {func}"})

    def reg(self, name: str) -> dict:
        return self.regs.get(name, {"error": "not requested"})

    def describe(self) -> str:
        bt = " <- ".join(str(f) for f in self.funcs)
        out = f"  thread {self.num} (tid {self.tid}): {bt}\n"
        for func, exprs in self.frame_exprs.items():
            for expr, val in exprs.items():
                out += f"    {func}: {expr} = {_fmt(val)}\n"
        for name, val in self.regs.items():
            out += f"    ${name} = {_fmt(val)}\n"
        return out


def _fmt(val: dict) -> str:
    if "value" in val:
        v = val["value"]
        return hex(v) if isinstance(v, int) else str(v)
    return f"<error: {val.get('error')}>"


@dataclass
class Dump:
    """Captured coredump and its state seen by GDB"""

    path: str  # process path from the dump header
    signal: int  # signal number from the dump header
    text: str  # dump text as passed to the parser
    noise: List[str]  # unexpected lines found inside the dump on the console
    artifacts: Path
    core: Optional[Path] = None
    info: Optional[CoreInfo] = None
    threads: List[Thread] = field(default_factory=list)
    globals: Dict[str, dict] = field(default_factory=dict)
    memory: Dict[str, dict] = field(default_factory=dict)
    decoder_output: str = ""
    gdb_output: str = ""

    def thread(self, tid: int) -> Thread:
        for t in self.threads:
            if t.tid == tid:
                return t
        raise AssertionError(f"thread with tid {tid} not found in the dump\n{self.describe()}")

    @property
    def crashed(self) -> Thread:
        assert self.threads, f"no threads in the dump\n{self.describe()}"
        return self.threads[0]

    def glob(self, expr: str) -> dict:
        return self.globals.get(expr, {"error": "not requested"})

    def describe(self) -> str:
        out = f"Dump of '{self.path}' ({self.signal}), artifacts in {self.artifacts}\n"
        if self.info is not None:
            out += f"  PT_LOAD segments: {[(hex(a), s) for a, s in self.info.loads]}\n"
            out += f"  notes: {[hex(n) for n in self.info.notes]}\n"
        for t in self.threads:
            out += t.describe()
        for expr, val in self.globals.items():
            out += f"  {expr} = {_fmt(val)}\n"
        for name, val in self.memory.items():
            out += f"  memory {name} = {_fmt(val)}\n"
        if self.decoder_output:
            out += f"  decoder output: {self.decoder_output.strip()}\n"
        if self.noise:
            out += f"  console noise inside the dump: {self.noise}\n"
        return out

    def check(self, cond: bool, msg: str):
        assert cond, f"{msg}\n{self.describe()}"


class Host:
    """Host tools: dump decoding and GDB inspection"""

    def __init__(self, ctx: TestContext, test_name: str):
        self.ctx = ctx
        project = Path(ctx.project_path)
        self.gdb_core_script = project / "phoenix-rtos-hostutils" / "coredump_parser" / "gdb-phoenix-core.py"
        self.gdb_script = Path(__file__).parent / "coredump_gdb.py"
        self.prog_dir = project / "_build" / ctx.target.name / "prog"

        base = Path(ctx.logdir) if ctx.logdir else Path(tempfile.gettempdir())
        self.artifacts = base / "coredump-tests" / ctx.target.name / test_name
        shutil.rmtree(self.artifacts, ignore_errors=True)
        self.artifacts.mkdir(parents=True)
        self.dump_cnt = 0

        assert self.gdb_core_script.exists(), f"{self.gdb_core_script} not found"
        assert shutil.which("gdb-multiarch"), "gdb-multiarch not found on the host"

    def symbol_file(self, prog: str = PROG) -> Path:
        path = self.prog_dir / prog
        assert path.exists(), f"symbol file {path} not found"
        return path

    def decode(self, dump: Dump, truncated: bool = False) -> Path:
        """Converts text dump into ELF core with gdb-phoenix-core.py, which also verifies CRC (unless truncated)"""
        self.dump_cnt += 1
        txt = self.artifacts / f"dump{self.dump_cnt}.txt"
        txt.write_text(dump.text)
        outdir = self.artifacts / f"core{self.dump_cnt}"
        outdir.mkdir(exist_ok=True)

        proc = subprocess.run(
            [sys.executable, str(self.gdb_core_script), "-c", str(txt), "-o", str(outdir)],
            capture_output=True, timeout=60, check=False,
        )  # fmt: skip
        dump.decoder_output = proc.stderr.decode(errors="replace")
        # Prints GDB commands loading the core, nothing if the dump is invalid
        m = re.search(r"^core-file (.+)$", proc.stdout.decode(errors="replace"), re.MULTILINE)
        dump.check(proc.returncode == 0 and m is not None, f"{txt} can't be decoded (exit {proc.returncode})")
        for msg in () if truncated else ("dump is truncated or corrupted", "dump is incomplete"):
            dump.check(msg not in dump.decoder_output, f"{txt}: {msg}")
        return Path(m.group(1))

    def inspect(self, dump: Dump, request: dict, prog: str = PROG, truncated: bool = False):
        """Loads the dump into GDB and fills it with the inspected state"""
        dump.core = self.decode(dump, truncated)
        dump.info = CoreInfo.from_file(dump.core)

        n = self.dump_cnt
        req_path = self.artifacts / f"gdb{n}-request.json"
        res_path = self.artifacts / f"gdb{n}-result.json"
        req_path.write_text(json.dumps(request))
        if res_path.exists():
            res_path.unlink()

        cmd = [
            "gdb-multiarch", "-batch", "-nx",
            "-ex", "set pagination off",
            "-ex", "set confirm off",
            "-ex", f"source {self.gdb_core_script}",
            "-ex", f"phoenix-core -c {dump.core} -s {self.symbol_file(prog)}",
            "-ex", "info threads",
            "-ex", "thread apply all bt",
            "-x", str(self.gdb_script),
        ]  # fmt: skip
        env = dict(os.environ, COREDUMP_GDB_REQUEST=str(req_path), COREDUMP_GDB_RESULT=str(res_path))
        proc = subprocess.run(cmd, capture_output=True, env=env, timeout=120, check=False)
        dump.gdb_output = proc.stdout.decode(errors="replace") + proc.stderr.decode(errors="replace")
        (self.artifacts / f"gdb{n}-output.txt").write_text(dump.gdb_output)

        assert res_path.exists(), f"GDB inspection failed:\n{dump.gdb_output}"
        result = json.loads(res_path.read_text())
        dump.threads = [Thread(**t) for t in result["threads"]]
        dump.globals = result["globals"]
        dump.memory = result["memory"]


def spec_of(args: str) -> str:
    """Worker spec of test-coredump arguments"""
    words = args.split()
    if len(words) == 2 and words[0] in ("threads", "thread-crash", "idle"):
        return words[1]
    return ""


def default_request(spec: str = "") -> dict:
    """GDB request covering markers of all test-coredump functions"""
    frame_exprs = {
        "crash_abort": ["marker"],
        "crash_segv": ["marker"],
        "crash_trap": ["marker"],
        "crash_recurse": ["frame[0]"],
        "crash_simultaneous": ["marker"],
        "crash_stack": ["marker"],
        "main_join": ["marker"],
        "main_idle": ["marker"],
    }
    for func in set(WORKER_FUNCS.values()):
        frame_exprs[func] = ["marker"]
    return {
        "registers": ["pc", "sp"],
        "frame_exprs": frame_exprs,
        "global_exprs": [
            "coredump_dataMarker",
            "coredump_bssMarker",
            "coredump_mainTid",
            "(unsigned long)coredump_heap",
        ]
        + [f"coredump_workerTids[{i}]" for i in range(len(spec))],
        "memory": {"heap": ["(unsigned long)coredump_heap", HEAP_SIZE]},
        "max_frames": 128,
    }


# Target side


@dataclass
class CrashRun:
    """Output of test-coredump run"""

    output: str
    main_tid: Optional[int] = None
    worker_tids: Dict[int, int] = field(default_factory=dict)
    worker_sps: Dict[int, int] = field(default_factory=dict)  # only workers which set their SP

    def worker_idx(self, tid: int) -> int:
        """Index of the worker thread with tid, as printed by test-coredump"""
        for idx, worker_tid in self.worker_tids.items():
            if worker_tid == tid:
                return idx
        raise AssertionError(f"tid {tid} isn't a worker, workers: {self.worker_tids}")

    @classmethod
    def parse(cls, output: str) -> "CrashRun":
        run = cls(output=output)
        m = re.search(r"test-coredump: main tid (\d+)", output)
        if m:
            run.main_tid = int(m.group(1))
        for m in re.finditer(r"test-coredump: worker (\d+) tid (-?\d+)", output):
            run.worker_tids[int(m.group(1))] = int(m.group(2))
        for m in re.finditer(r"test-coredump: worker (\d+) sp 0x([0-9a-f]+)", output):
            run.worker_sps[int(m.group(1))] = int(m.group(2), 16)
        return run


class Session:
    """Coredump test session on the target psh"""

    def __init__(self, dut: Dut, ctx: TestContext, test_name: str):
        self.dut = dut
        self.ctx = ctx
        self.host = Host(ctx, test_name)
        self.rootfs = ctx.target.rootfs
        # psh on most targets, busybox sh on some (e.g. armv7a9-zynq7000-qemu)
        self.prompt = ctx.target.shell_prompt
        self.transcript = ""  # all target output seen by the session
        self.dump_pos = 0  # transcript position after the last captured dump
        self.builtin = ctx.target.name.startswith(BUILTIN_SERVER_PREFIXES)

    # Console helpers

    def _record(self):
        before = self.dut.before if isinstance(self.dut.before, str) else ""
        after = self.dut.after if isinstance(self.dut.after, str) else ""
        self.transcript += before + after

    def expect(self, pattern, timeout=-1, exact=False) -> int:
        try:
            if exact:
                idx = self.dut.expect_exact(pattern, timeout=timeout)
            else:
                idx = self.dut.expect(pattern, timeout=timeout)
        finally:
            self._record()
        return idx

    def mark(self) -> int:
        """Position in the transcript, for searching output that arrived later (see since())"""
        return len(self.transcript)

    def since(self, mark: int) -> str:
        return self.transcript[mark:]

    def clean(self, text: str) -> str:
        """Console text without escape codes and prompts - the shell may redraw its prompt inside output of
        background processes (e.g. "option requires an argument \\r\\x1b[0J(psh)% -- p")"""
        return ANSI_RE.sub("", text).replace(self.prompt, "").replace("\r", "")

    def drain(self, timeout: float = 0.5) -> str:
        """Reads output that arrives in timeout.

        Data already read by pexpect, but not matched yet, is taken from its buffer first - dut.read() alone would
        skip it, and expecting TIMEOUT would leave it in the buffer to be recorded again by the next expect().
        """
        proc = self.dut.pexpect_proc
        out = proc.buffer
        proc.buffer = proc.string_type()
        # pexpect keeps another copy of unmatched output, the next expect() would return it again
        proc._before = proc.buffer_type()
        out += self.dut.read(size=1 << 20, timeout=timeout)
        self.transcript += out
        return out

    def dump_in_progress(self) -> bool:
        tail = self.transcript[self.dump_pos:]
        start = tail.rfind(START_MARKER)
        return start >= 0 and END_MARKER not in tail[start:]

    def wait_dumps_end(self):
        """Waits for the dump being printed to end - the shell echoes typed characters, which would corrupt it"""
        while self.dump_in_progress():
            self.expect(END_MARKER, timeout=DUMP_TIMEOUT, exact=True)

    def send_cmd(self, cmd: str):
        """Sends shell command and consumes its echo (which may be wrapped by the shell, so it's not matched exactly)"""
        self.wait_dumps_end()
        self.dut.sendline(cmd)
        self.expect(psh.EOL, timeout=10)

    def exit_status(self) -> int:
        self.send_cmd("echo $?")
        self.expect(r"(\d+)\r*\n", timeout=10)
        status = int(self.dut.match.group(1))
        self.expect(self.prompt, timeout=10, exact=True)
        return status

    def run(self, cmd: str, timeout: float = 30, result: Optional[bool] = None) -> str:
        """Runs shell command and returns its output, checks exit status if result is given"""
        self.send_cmd(cmd)
        self.expect(self.prompt, timeout=timeout, exact=True)
        output = ANSI_RE.sub("", self.dut.before).replace("\r", "")
        if result is not None:
            status = self.exit_status()
            if result:
                assert status == 0, f"'{cmd}' failed with {status}, output:\n{output}"
            else:
                assert status != 0, f"'{cmd}' unexpectedly succeeded, output:\n{output}"
        return output

    def prog_cmd(self, prog: str, args: str = "") -> str:
        cmd = f"/bin/{prog}" if self.rootfs else f"sysexec {prog}"
        return f"{cmd} {args}".rstrip()

    def background_cmd(self, prog: str, args: str = "") -> str:
        """Command starting a program in background - psh can't do it by itself on rootfs targets"""
        if self.rootfs:
            return f"/bin/{PROG} spawn /bin/{prog} {args}".rstrip()
        return f"sysexec -d {prog} {args}".rstrip()

    # Processes

    def pids(self, prog: str) -> List[int]:
        """Pids of processes running prog, from psh ('... CMD', cut to PS_CMD_LEN) or busybox ('... COMMAND') ps"""
        out = self.run("ps")
        pids = []
        cmd_col = None
        for line in out.splitlines():
            fields = line.split()
            if cmd_col is None:
                if fields and fields[0] == "PID" and fields[-1] in ("CMD", "COMMAND"):
                    cmd_col = len(fields) - 1
                continue
            fields = line.split(maxsplit=cmd_col)
            if len(fields) != cmd_col + 1 or not fields[0].isdigit():
                continue
            cmd = fields[cmd_col]
            name = Path(cmd.split()[0]).name
            if name == prog or (len(cmd) >= PS_CMD_LEN and name and prog.startswith(name)):
                pids.append(int(fields[0]))
        assert cmd_col is not None, f"unknown ps output format:\n{out}"
        return pids

    def kill_all(self, prog: str, signal: str = "KILL"):
        for pid in self.pids(prog):
            self.run(f"kill -s {signal} {pid}")

    def wait_gone(self, prog: str, timeout: float = 5):
        deadline = time.time() + timeout
        while self.pids(prog):
            assert time.time() < deadline, f"{prog} is still running"
            time.sleep(0.2)

    # Server

    def require_own_server(self, what: str):
        if self.builtin:
            raise Skip(f"{what} not supported by the server built into the multi driver")

    def prepare_builtin(self):
        """The builtin server is running since boot and resends the dump saved by the previous test"""
        if re.search(r"Unknown command|coredump:? not found", self.run("coredump -g")):
            raise CoredumpUnsupported("shell without 'coredump' psh applet (COREDUMP_SUPPORT=n)")
        # The server uses the kernel log if the console device fails, trunner disables passing it to the console
        self.run("dmesg -E")

        # The beginning of the resent dump may have been already consumed by trunner, wait until nothing is printed
        deadline = time.time() + DUMP_TIMEOUT
        # - longer than the server waits before resending it (COREDUMPSRV_RAM_RESEND_DELAY_US in the multi driver)
        while self.drain(1.5):
            assert time.time() < deadline, "console output doesn't end"
        self.dump_pos = len(self.transcript)

    def split_spec(self, spec: str) -> List[str]:
        """Splits workers into groups which are dumped as a whole (with the main thread) by the server.

        coredump_server is started with no limit of threads, the builtin one has a fixed limit.
        """
        if not self.builtin:
            return [spec]
        groups = [""]
        for kind in spec:
            if 1 + live_workers(groups[-1] + kind) > BUILTIN_MAX_THREADS:
                groups.append("")
            groups[-1] += kind
        return groups

    def check_builtin_settings(self, settings: Dict[str, str]):
        """Skips the test if it needs other settings than the builtin server has.

        Unlimited MAX_THREADS is accepted - tests using it don't exceed the limit (see split_spec()).
        """
        for name, value in settings.items():
            if name.startswith("FILE."):
                continue
            if name == "MAX_THREADS" and value == "0":
                continue
            if BUILTIN_SETTINGS.get(name.split(".")[-1]) != value:
                self.require_own_server(f"{name}={value}")

    @staticmethod
    def default_settings(ctx: TestContext) -> Dict[str, str]:
        return {"FILE.ENABLED": "0"}

    @staticmethod
    def default_args(ctx: TestContext) -> str:
        # Line delay is needed only for slow physical consoles
        return "-d 0" if ctx.target.name.endswith("-qemu") else ""

    def start_server(self, settings: Optional[Dict[str, str]] = None, defaults: bool = True,
                     extra_args: str = "", wait: bool = True):
        """Starts coredump_server in background with output options in extra_args and settings given as -s arguments.

        psh command line is limited (PSH_CMD_MAX), settings that don't fit are applied with 'coredump -s' after the
        server starts. Settings given by the caller go first, so that they're applied at start when possible
        (e.g. FILE.ENABLED is needed when the FILE output is initialized).

        The builtin server is already running, it's only checked if the settings match.
        """
        if self.builtin:
            if extra_args or not wait:
                self.require_own_server("server arguments")
            self.check_builtin_settings(settings or {})
            return

        all_settings = dict(settings or {})
        if defaults:
            for name, value in self.default_settings(self.ctx).items():
                all_settings.setdefault(name, value)
            extra_args = f"{self.default_args(self.ctx)} {extra_args}".strip()
        opts = [f"-s {shlex.quote(f'{name}={value}')}" for name, value in all_settings.items()]

        cmd = self.background_cmd(SERVER, extra_args)
        while opts and len(f"{cmd} {opts[0]}") <= PSH_CMD_MAX:
            cmd = f"{cmd} {opts.pop(0)}"
        assert wait or not opts, f"server arguments don't fit in psh command line: {opts}"

        mark = self.mark()
        self.run(cmd)
        if not wait:
            return
        self.wait_server(mark)

        while opts:
            cmd = "coredump"
            while opts and len(f"{cmd} {opts[0]}") <= PSH_CMD_MAX:
                cmd = f"{cmd} {opts.pop(0)}"
            self.run(cmd, result=True)

    def wait_server(self, mark: int, timeout: float = 30) -> Dict[str, str]:
        # The server has low priority, it may wait for the drivers first (e.g. flash on armv7a9-zynq7000)
        deadline = time.time() + timeout
        # Queued crashes are dumped right after start - let a dump begin before typing (see wait_dumps_end)
        self.drain(1)
        while True:
            out = self.run("coredump -g")
            # "Current settings:" header is printed also when reading the settings fails later
            if "Current settings:" in out and "Failed to read settings" not in out:
                return self.parse_settings(out)
            # psh: "Unknown command!" or "psh: coredump not found", busybox sh: "sh: coredump: not found"
            if re.search(r"Unknown command|coredump:? not found", out):
                raise CoredumpUnsupported("shell without 'coredump' psh applet (COREDUMP_SUPPORT=n)")
            self.drain(0.2)
            log = self.since(mark)
            # The prompt may come in the middle of the server's message
            if "Coredump server: stopped: " in self.clean(log):
                raise CoredumpUnsupported(f"kernel built without COREDUMP_SUPPORT:\n{log}")
            assert time.time() < deadline, f"coredump server didn't start:\n{log}"

    def stop_server(self):
        self.kill_all(SERVER)
        self.wait_gone(SERVER)

    @staticmethod
    def parse_settings(out: str) -> Dict[str, str]:
        settings = {}
        for line in out.splitlines():
            m = re.match(r"^\s*([A-Z0-9_.]+) = (.*?)\s*$", line)
            if m:
                settings[m.group(1)] = m.group(2)
        return settings

    def get_settings(self) -> Dict[str, str]:
        self.require_own_server("reading settings")
        out = self.run("coredump -g", result=True)
        return self.parse_settings(out)

    def set(self, name: str, value, result: bool = True) -> str:
        self.require_own_server("changing settings")
        return self.run(f"coredump -s {name}={value}", result=result)

    # Dumps

    def capture(self, timeout: float = DUMP_TIMEOUT) -> Dump:
        """Captures the next dump printed on the console - also one already read while waiting for something else"""
        while True:
            dump = self._capture(timeout)
            # Dump of a previous test, resent by the builtin server on boot
            if not (self.builtin and dump.path == RESEND_PATH):
                return dump

    def _capture(self, timeout: float) -> Dump:
        start = self.transcript.find(START_MARKER, self.dump_pos)
        if start < 0:
            self.expect(START_MARKER, timeout=timeout, exact=True)
            start = self.transcript.find(START_MARKER, self.dump_pos)
        end = self.transcript.find(END_MARKER, start)
        if end < 0:
            self.expect(END_MARKER, timeout=DUMP_TIMEOUT, exact=True)
            end = self.transcript.find(END_MARKER, start)
        raw = self.transcript[start + len(START_MARKER):end]
        self.dump_pos = end + len(END_MARKER)

        # Console output of other processes (psh prompt in particular) may interleave with the dump,
        # even with its header, which is printed with multiple writes
        text = ANSI_RE.sub("", raw).replace(self.prompt, "").replace("\r", "")
        lines = [line for line in text.split("\n") if line.strip()]
        assert lines, f"empty dump on the console:\n{raw}"

        # Other output may also come before the header, e.g. busybox sh reports "Aborted" when its child crashes
        data, noise = [], []
        m = None
        for i, line in enumerate(lines):
            m = re.match(r"^(.*): (\d+);$", line)
            if m:
                header = line
                noise.extend(lines[:i])
                break
        assert m, f"dump header not found:\n{raw}"

        for line in lines[i + 1:]:
            (data if BASE64_LINE_RE.match(line) else noise).append(line)

        dump_text = f"\n{START_MARKER}\n{header}\n" + "\n".join(data) + f"\n{END_MARKER}\n"
        return Dump(path=m.group(1), signal=int(m.group(2)), text=dump_text, noise=noise, artifacts=self.host.artifacts)

    def expect_no_dump(self, timeout: float = 3):
        """Asserts that no dump (other than the captured ones) is started in timeout"""
        self.drain(timeout)
        log = self.transcript[self.dump_pos:]
        assert START_MARKER not in log, f"unexpected dump:\n{log}"

    def crash(self, args: str, inspect: bool = True, request: Optional[dict] = None,
              timeout: float = DUMP_TIMEOUT) -> Tuple[Dump, CrashRun]:
        """Runs test-coredump scenario in foreground and captures its dump"""
        self.send_cmd(self.prog_cmd(PROG, args))
        mark = self.mark()

        # The shell is notified about the crash before the dump starts, its prompt may appear before or inside the dump
        dump = self.capture(timeout)
        output = self.since(mark)
        if self.prompt not in output:
            self.expect(self.prompt, timeout=10, exact=True)
            output = self.since(mark)

        run = CrashRun.parse(ANSI_RE.sub("", output).replace("\r", ""))
        if inspect:
            self.inspect(dump, spec_of(args), request)
        return dump, run

    def crash_no_server(self, args: str) -> CrashRun:
        """Runs test-coredump scenario which crashes without a dump (no server or output)"""
        out = self.run(self.prog_cmd(PROG, args), timeout=30)
        return CrashRun.parse(out)

    def inspect(self, dump: Dump, spec: str = "", request: Optional[dict] = None, truncated: bool = False):
        self.host.inspect(dump, request if request is not None else default_request(spec), truncated=truncated)

    def cleanup(self):
        """Leaves the target without test processes - best effort"""
        try:
            self.drain(0.5)
            self.kill_all(PROG)
            self.stop_server()
        except (AssertionError, pexpect.TIMEOUT, pexpect.EOF):
            pass


def coredump_test(harness):
    """Decorator of test harnesses: harness(session, **kwargs)

    Provides a Session, skips the test on Skip exception (e.g. target without coredump support)
    and kills processes started by the test.
    """

    # No functools.wraps - trunner inspects the harness signature, which would be taken from __wrapped__
    def wrapper(dut: Dut, ctx: TestContext, result: TestResult, **kwargs):
        session = Session(dut, ctx, str(kwargs.get("name", result.name)).replace("/", "_"))
        try:
            if session.builtin:
                session.prepare_builtin()
            else:
                # Previous test may have left a server running
                session.stop_server()
            harness(session, **kwargs)
        except Skip as e:
            return TestResult(msg=str(e), status=Status.SKIP)
        finally:
            session.cleanup()
            # trunner expects a prompt after the harness
            dut.sendline("")
        return TestResult(status=Status.OK)

    wrapper.__name__ = harness.__name__
    wrapper.__doc__ = harness.__doc__
    return wrapper


# Common assertions


def check_backtrace(dump: Dump, thread: Thread, funcs: Sequence[str]):
    """Asserts that funcs appear in the backtrace of thread in given order (newest first)"""
    pos = 0
    for func in funcs:
        try:
            pos = thread.funcs.index(func, pos) + 1
        except ValueError:
            dump.check(False, f"{func} not found in order {list(funcs)} in backtrace of thread {thread.num}")


def check_value(dump: Dump, val: dict, expected: int, what: str):
    dump.check("value" in val, f"{what}: can't be read ({val.get('error')})")
    dump.check(val["value"] == expected, f"{what}: expected {expected:#x}, got {val['value']:#x}")


def check_unreadable(dump: Dump, val: dict, what: str):
    dump.check("error" in val, f"{what}: shouldn't be in the dump, but it's readable ({_fmt(val)})")


def check_marker(dump: Dump, thread: Thread, func: str, expected: int):
    check_value(dump, thread.expr(func, "marker"), expected, f"thread {thread.num} {func}() marker")


def check_crashed_main(dump: Dump, run: CrashRun, crash_func: str = "crash_abort"):
    """Asserts that main thread crashed in crash_func called from main()"""
    crashed = dump.crashed
    if run.main_tid is not None:
        dump.check(crashed.tid == run.main_tid, f"crashed thread tid {crashed.tid}, expected main tid {run.main_tid}")
    check_backtrace(dump, crashed, [crash_func, "main"])
    check_marker(dump, crashed, crash_func, CRASH_MARKER)


def check_workers(dump: Dump, run: CrashRun, spec: str, readable: bool = True):
    """Asserts that every live worker is in the dump in its function with its marker on the stack"""
    for idx, kind in enumerate(spec):
        tid = run.worker_tids.get(idx)
        dump.check(tid is not None, f"tid of worker {idx} not printed")
        func = WORKER_FUNCS[kind]
        if kind == "e":
            dump.check(all(t.tid != tid for t in dump.threads), f"exited worker {idx} (tid {tid}) is in the dump")
            continue
        thread = dump.thread(tid)
        if readable:
            dump.check(thread.has_func(func), f"worker {idx} (tid {tid}) not in {func}()")
            check_marker(dump, thread, func, MARKER_BASE + idx)
        else:
            # Without its stack the thread can't be unwound past the newest frame, which is known from registers
            dump.check(thread.funcs[:1] not in ([], [None]), f"worker {idx} (tid {tid}) pc not in a known function")
            check_unreadable(dump, thread.expr(func, "marker"), f"worker {idx} marker")


def live_workers(spec: str) -> int:
    return sum(1 for c in spec if c != "e")


def check_signal(dump: Dump, expected: Sequence[str]):
    """Asserts that the process was terminated by one of expected signals (names), in the header and in the core"""
    dump.check(dump.signal in [SIGNALS[name] for name in expected], f"dump signal {dump.signal}, expected {expected}")
    check_core_signal(dump, expected)


def check_core_signal(dump: Dump, expected: Sequence[str]):
    m = re.search(r"Program terminated with signal (\w+)", dump.gdb_output)
    signal = m.group(1) if m else None
    dump.check(signal in expected, f"signal {signal} in the core, expected one of {list(expected)}")


def check_prog_path(dump: Dump):
    dump.check(Path(dump.path).name == PROG, f"dump of '{dump.path}', expected {PROG}")


NOMMU_PREFIXES = ("armv7m", "armv8m", "armv7r", "armv8r", "sparcv8leon-gr716")


def is_nommu(ctx: TestContext) -> bool:
    return ctx.target.name.startswith(NOMMU_PREFIXES)


def is_cortex_m(ctx: TestContext) -> bool:
    return ctx.target.name.startswith(("armv7m", "armv8m"))


def regs_for_target(ctx: TestContext) -> Optional[List[str]]:
    for prefix, regs in REGS.items():
        if ctx.target.name.startswith(prefix):
            return regs
    return None
