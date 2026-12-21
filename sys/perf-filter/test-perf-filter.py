# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# Traces limited to chosen processes
#
# Records the traces with test-perf-filter and fetches them from the target.
# Each trace is converted with convert.sh from phoenix-rtos-hostutils and
# checked with Perfetto trace processor against the .expect.json that
# test-perf-filter wrote next to it. Skipped if there's no trace processor
# (see find_trace_processor).
#
# Copyright 2026 Phoenix Systems
# Author: Adam Greloch
#
# SPDX-License-Identifier: BSD-3-Clause
#

import json
import os
import tempfile

import psh.tools.psh as psh
from psh.tools.common import assert_deleted_rec
from psh.tools.trace_processor import TRACE_PROCESSOR_ENV, PerfettoTrace, find_trace_processor
from trunner.types import Status, TestResult

TRACE_DIR = "/tmp/test_perf_filter"
SCENARIOS = ("inherit", "range", "events")

UNTRACED_CPU_SLICE = "[untraced] 65535"  # tid of untraced threads, without metadata

THREADS = "select th.tid, th.name, pr.pid from thread th left join process pr using (upid) where th.tid is not null"

# Slices with their thread (on thread tracks) or CPU track name.
SLICES = """
    select s.id, s.name, th.tid, pr.pid, p.name as parent
    from slice s join track t on s.track_id = t.id
    left join track p on t.parent_id = p.id
    left join thread_track tt on tt.id = t.id
    left join thread th on th.utid = tt.utid
    left join process pr on pr.upid = th.upid
"""


def check(trace: PerfettoTrace, expect: dict) -> list[str]:
    issues = [f"trace processor error: {name} = {value}" for name, value in trace.errors()]

    for pattern in expect["no_slices"]:
        ((count,),) = trace.query(f"select count(*) from slice where name glob '{pattern}'")
        if count != 0:
            issues.append(f"{count} slices match '{pattern}', which isn't recorded")

    tids: dict[int, set[int]] = {}  # pid -> tids
    for tid, _, pid in trace.query(THREADS):
        if pid is not None:
            tids.setdefault(pid, set()).add(tid)

    by_pid: dict[int, list[tuple[int, str]]] = {}  # pid -> (slice id, name) on its thread tracks
    cpu_slices: list[str] = []
    for sid, name, tid, pid, parent in trace.query(SLICES):
        if tid is not None and pid is not None:
            by_pid.setdefault(pid, []).append((sid, name))
        elif parent == "CPUs":
            cpu_slices.append(name)

    def on_cpu(pid: int) -> int:
        """Returns the number of CPU slices of the process' threads, named "<name> <tid>"."""
        suffixes = tuple(f" {tid}" for tid in tids.get(pid, ()))
        return sum(1 for name in cpu_slices if suffixes and name.endswith(suffixes) and name != UNTRACED_CPU_SLICE)

    for pid in expect["traced"]:
        if not by_pid.get(pid):
            issues.append(f"traced process {pid} has no slices")
        if on_cpu(pid) == 0:
            issues.append(f"traced process {pid} never runs on a CPU")

    for pid in expect["absent"]:
        if by_pid.get(pid):
            names = sorted({name for _, name in by_pid[pid]})
            issues.append(f"untraced process {pid} has {len(by_pid[pid])} slices: {', '.join(names[:5])}")
        if on_cpu(pid) != 0:
            issues.append(f"untraced process {pid} runs on a CPU")

    if UNTRACED_CPU_SLICE not in cpu_slices:
        issues.append(f"no '{UNTRACED_CPU_SLICE}' slices on the CPU tracks")

    return issues


@psh.run
def harness(p):
    if find_trace_processor() is None:
        return TestResult(msg=f"trace processor not found (set {TRACE_PROCESSOR_ENV} or add it to PATH)",
                          status=Status.SKIP)

    with tempfile.TemporaryDirectory() as host_dir:
        try:
            psh.assert_cmd(p, f"/bin/test-perf-filter {TRACE_DIR}", expected="test-perf-filter: done", result="success",
                           msg="Recording the filtered traces failed", timeout=60)
            for scenario in SCENARIOS:
                psh.fetch_dir(p, f"{TRACE_DIR}/{scenario}", os.path.join(host_dir, scenario))
        finally:
            # Don't hide the error if the directory wasn't created
            if os.path.basename(TRACE_DIR) in psh.ls_simple(p, os.path.dirname(TRACE_DIR)):
                assert_deleted_rec(p, TRACE_DIR)

        for scenario in SCENARIOS:
            ctf_dir = os.path.join(host_dir, scenario)
            with open(os.path.join(ctf_dir, ".expect.json")) as f:
                expect = json.load(f)
            trace = PerfettoTrace.from_ctf(ctf_dir, os.path.join(host_dir, f"{scenario}.pftrace"))
            issues = check(trace, expect)
            assert not issues, f"{scenario}:\n  " + "\n  ".join(issues)
