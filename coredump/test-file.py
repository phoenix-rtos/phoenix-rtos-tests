# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - FILE output: saved dumps, resending through CONSOLE, per-output content
#
# Copyright 2026 Phoenix Systems
# Author: Jakub Klimek
#
# This file is part of Phoenix-RTOS.
#
# %LICENSE%
#

import re
from typing import List

from coredump.coredump_tools import (
    BSS_MARKER,
    DATA_MARKER,
    PROG,
    SIGNALS,
    Session,
    Skip,
    check_core_signal,
    check_crashed_main,
    check_value,
    check_workers,
    coredump_test,
    live_workers,
)


SPEC = "sm"
THREADS = 1 + live_workers(SPEC)
# <prog>!<signo>@<time>[.<n>].core, n numbers dumps with the same name
FILE_RE = re.compile(rf"{PROG}!(\d+)@(\d+)(?:\.(\d+))?\.core")


class FileSession:
    def __init__(self, s: Session):
        self.s = s
        # /tmp is a RAM filesystem on most targets - dumps don't stay on the rootfs
        tmp = s.run("ls /tmp", result=None)
        base = "/tmp" if "no such file" not in tmp.lower() else ""
        self.dir = f"{base}/coredump-test"
        self.remove_all()

    def start_server(self, settings: dict, args: str = ""):
        self.s.start_server({"FILE.ENABLED": "1", **settings}, extra_args=f"-p {self.dir} {args}".strip())

    def wait_dumped(self):
        """Waits for all outputs to finish - they're dumped one after another, FILE after the CONSOLE dump is printed.
        The server doesn't answer settings requests during a dump."""
        self.s.get_settings()

    def files(self) -> List[str]:
        self.wait_dumped()
        out = self.s.run(f"ls -1 {self.dir}")
        return sorted(m.group(0) for m in FILE_RE.finditer(out))

    def remove_all(self):
        out = self.s.run(f"ls -1 {self.dir}")
        if "no such file" in out.lower():
            return
        for name in FILE_RE.finditer(out):
            self.s.run(f"rm {self.dir}/{name.group(0)}")
        self.s.run(f"rmdir {self.dir}")

    def resend(self, name: str, spec: str = SPEC):
        """Prints saved dump through CONSOLE and inspects it"""
        self.s.send_cmd(f"coredump -r CONSOLE {self.dir}/{name}")
        dump = self.s.capture(timeout=30)
        self.s.expect(self.s.prompt, timeout=30, exact=True)
        self.s.inspect(dump, spec)
        return dump


def file_resend(f: FileSession):
    """Dump saved only to a file is complete when resent through CONSOLE"""
    f.start_server({"CONSOLE.ENABLED": "0", "MAX_THREADS": "0"})
    run = f.s.crash_no_server(f"threads {SPEC}")
    f.s.expect_no_dump(2)

    files = f.files()
    assert len(files) == 1, f"expected a single dump file, got {files}"
    m = FILE_RE.match(files[0])
    assert int(m.group(1)) == SIGNALS["SIGABRT"], f"signal in file name {files[0]}, expected SIGABRT"

    # Server doesn't parse the saved dump - it has a placeholder header, process and signal are in its PROC record
    dump = f.resend(files[0])
    dump.check(dump.signal == 0, f"resent dump with signal {dump.signal}, expected 0")
    check_core_signal(dump, ["SIGABRT"])
    dump.check(dump.core.name.startswith(f"{PROG}."), f"core {dump.core.name} isn't named after the crashed process")
    dump.check(dump.path == "resend", f"resent dump of '{dump.path}', expected 'resend'")
    dump.check(len(dump.threads) == THREADS, f"expected {THREADS} threads")
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC)


def identical(f: FileSession):
    """CONSOLE and FILE outputs with the same settings produce the same core"""
    f.start_server({"MAX_THREADS": "0"})
    console, run = f.s.crash(f"threads {SPEC}")
    files = f.files()
    assert len(files) == 1, f"expected a single dump file, got {files}"
    resent = f.resend(files[0])

    console_core = console.core.read_bytes()
    resent_core = resent.core.read_bytes()
    assert console_core == resent_core, (
        f"cores differ: console {console.core} ({len(console_core)} B), file {resent.core} ({len(resent_core)} B)"
    )
    check_crashed_main(resent, run)
    check_workers(resent, run, SPEC)


def per_output(f: FileSession):
    """Each output dumps content according to its own settings"""
    f.start_server({
        "CONSOLE.MAX_THREADS": "1", "CONSOLE.MEM_SCOPE": "EXC_STACK",
        "FILE.MAX_THREADS": "0", "FILE.MEM_SCOPE": "ALL",
    })  # fmt: skip
    console, run = f.s.crash(f"threads {SPEC}")
    console.check(len(console.threads) == 1, "CONSOLE.MAX_THREADS 1: expected a single thread")
    console.check(len(console.info.loads) == 1, "CONSOLE.MEM_SCOPE EXC_STACK: expected a single segment")
    check_crashed_main(console, run)

    files = f.files()
    assert len(files) == 1, f"expected a single dump file, got {files}"
    dump = f.resend(files[0])
    dump.check(len(dump.threads) == THREADS, f"FILE.MAX_THREADS 0: expected {THREADS} threads")
    check_crashed_main(dump, run)
    check_workers(dump, run, SPEC)
    check_value(dump, dump.glob("coredump_dataMarker"), DATA_MARKER, "coredump_dataMarker (FILE.MEM_SCOPE ALL)")
    check_value(dump, dump.glob("coredump_bssMarker"), BSS_MARKER, "coredump_bssMarker (FILE.MEM_SCOPE ALL)")


def max_files(f: FileSession):
    f.start_server({"CONSOLE.MEM_SCOPE": "NONE"}, "-m 2")
    for i in range(3):
        mark = f.s.mark()
        f.s.crash("abort", inspect=False)
        f.wait_dumped()
        if i < 2:
            # Crashes come quickly one after another - every one must get its own file
            files = f.files()
            assert len(files) == i + 1, (
                f"crash {i}: expected {i + 1} dump files, got {files} - dump file overwritten by the next crash"
            )
        log = f.s.since(mark)
        full = "Coredump server: FILE: EMFILE" in log
        assert full == (i == 2), f"crash {i}: unexpected FILE output state:\n{log}"
    files = f.files()
    assert len(files) == 2, f"expected 2 dump files, got {files}"

    # Dumps from the same second are numbered, the others aren't
    times = {}
    for name in files:
        m = FILE_RE.fullmatch(name)
        times.setdefault(m.group(2), []).append(int(m.group(3)) if m.group(3) else 0)
    for sec, nums in times.items():
        assert sorted(nums) == list(range(len(nums))), f"dumps from second {sec} numbered {sorted(nums)}: {files}"


def resend_errors(f: FileSession):
    f.start_server({"CONSOLE.ENABLED": "0"})
    f.s.crash_no_server("abort")
    files = f.files()
    assert len(files) == 1, f"expected a single dump file, got {files}"

    out = f.s.run(f"coredump -r NOPE {f.dir}/{files[0]}", result=False)
    assert "Unknown output 'NOPE'" in out, f"unexpected output:\n{out}"
    out = f.s.run(f"coredump -r CONSOLE {f.dir}/nonexistent.core", result=False)
    assert "Can't access" in out, f"unexpected output:\n{out}"
    out = f.s.run("coredump -r CONSOLE", result=False)
    assert "Missing output or path" in out, f"unexpected output:\n{out}"


@coredump_test
def harness(s: Session, case: str, **kwargs):
    if not s.rootfs:
        raise Skip("FILE output requires a filesystem")
    f = FileSession(s)
    try:
        if case == "resend":
            file_resend(f)
        elif case == "identical":
            identical(f)
        elif case == "per-output":
            per_output(f)
        elif case == "max-files":
            max_files(f)
        elif case == "resend-errors":
            resend_errors(f)
        else:
            raise ValueError(f"unknown case {case}")
    finally:
        s.stop_server()
        f.remove_all()
