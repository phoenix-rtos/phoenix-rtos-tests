# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# IPC latency benchmark harness: collects the "IPC_BENCH ..." lines and returns them
# as the test message, so they are printed in the runner output also when the test passes.
#
# Copyright 2026 Phoenix Systems
#
# %LICENSE%
#

import re

from pexpect import EOF, TIMEOUT

from trunner.ctx import TestContext
from trunner.dut import Dut
from trunner.types import Status, TestResult

LINE = r"(?m)^(IPC_BENCH [^\r\n]*)\r?\n"
METRIC = re.compile(r"^IPC_BENCH metric=(?P<metric>\w+) n=(?P<n>\d+) .* unit=(cycles|ticks) ")
STATUS = re.compile(r"^IPC_BENCH status=(?P<status>\w+)(?: iterations=(?P<iterations>\d+))?")


def harness(dut: Dut, ctx: TestContext, result: TestResult, **kwargs) -> TestResult:
    lines = []
    status = None
    completed = 0

    try:
        while status is None:
            dut.expect(LINE, timeout=180)
            line = dut.match.group(1)
            lines.append(line)
            match = STATUS.match(line)
            if match:
                status = match.group("status")
                completed = int(match.group("iterations") or 0)
    except (TIMEOUT, EOF) as e:
        # keep the lines collected so far (e.g. the early "partial" summary) in the result
        status = "TIMEOUT" if isinstance(e, TIMEOUT) else "EOF"
        lines.append(f"output after the last IPC_BENCH line: {dut.before!r}")

    # sanity checks only - the numbers themselves are never judged
    errors = []
    if status != "PASS":
        errors.append(f"benchmark status {status}")

    iterations = {m.group("metric"): int(m.group("n")) for m in map(METRIC.match, lines) if m}
    for metric in ("oneway", "roundtrip"):
        if iterations.get(metric, 0) <= 0 or iterations.get(metric) != completed:
            errors.append(f"missing/incomplete results for metric {metric}")

    msg = "\n".join(lines + [f"SANITY CHECK FAILED: {e}" for e in errors])
    return TestResult(msg=msg, status=Status.FAIL if errors else Status.OK)
