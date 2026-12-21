# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# psh perf command test - save trace to fs
#
# Copyright 2025, 2026 Phoenix Systems
# Author: Adam Greloch
#
# SPDX-License-Identifier: BSD-3-Clause
#

import os
import shutil
import tempfile

import psh.tools.psh as psh
from psh.tools.common import assert_present, assert_dir_created, assert_deleted_rec
from psh.tools.trace_processor import convert


TRACE_DIR = "/tmp/test_perf_trace"


@psh.run
def harness(p, ctx):
    with tempfile.TemporaryDirectory() as host_dir:
        assert_dir_created(p, TRACE_DIR)
        try:
            # restrict to pid 1 to keep the trace small
            psh.assert_prompt_after_cmd(p, f"perf -m trace -o {TRACE_DIR} -t 100 -P 1", result='success')
            files = psh.ls(p, TRACE_DIR)
            assert_present("channel_event0", files, dir=False)
            assert_present("channel_meta0", files, dir=False)

            ctf_dir = os.path.join(host_dir, "ctf")
            psh.fetch_dir(p, TRACE_DIR, ctf_dir)
        finally:
            assert_deleted_rec(p, TRACE_DIR)

        trace = os.path.join(host_dir, "trace.pftrace")
        convert(ctf_dir, trace)

        if ctx.logdir:
            shutil.copy(trace, os.path.join(ctx.logdir, "trace-to-file.pftrace"))
