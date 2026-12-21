# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# Bindings for ctf_to_proto and Perfetto trace processor querying
#
# Copyright 2026 Phoenix Systems
# Author: Adam Greloch
#
# SPDX-License-Identifier: BSD-3-Clause
#

import csv
import json
import os
import shutil
import subprocess

PROJECT_DIR = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CONVERT = os.path.join(PROJECT_DIR, "phoenix-rtos-hostutils", "trace", "convert.sh")
METADATA = os.path.join(PROJECT_DIR, "phoenix-rtos-kernel", "perf", "tsdl", "metadata")

TRACE_PROCESSOR_ENV = "TRACE_PROCESSOR"
TRACE_PROCESSOR_NAMES = ("trace_processor", "trace_processor_shell")


def convert(ctf_dir, output):
    """Converts a CTF trace to a Perfetto trace with convert.sh"""
    res = subprocess.run([CONVERT, ctf_dir, METADATA, output], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"convert.sh failed on {ctf_dir}:\n{res.stdout}{res.stderr}")


def find_trace_processor():
    """Returns the path to trace processor from $TRACE_PROCESSOR or PATH, None if there's none"""
    path = os.environ.get(TRACE_PROCESSOR_ENV)
    if path:
        # Set explicitly, so don't let the tests be skipped
        if not os.access(path, os.X_OK):
            raise RuntimeError(f"{TRACE_PROCESSOR_ENV}={path} is not an executable")
        return path

    for name in TRACE_PROCESSOR_NAMES:
        path = shutil.which(name)
        if path is not None:
            return path

    return None


def _quote_identifier(name):
    return '"' + name.replace('"', '""') + '"'


class PerfettoTrace:
    """A Perfetto trace queried with the trace processor binary (see find_trace_processor)"""

    def __init__(self, path):
        self.path = path
        self.trace_processor = find_trace_processor()
        if self.trace_processor is None:
            raise RuntimeError(f"trace processor not found, set {TRACE_PROCESSOR_ENV} or add it to PATH")

    @classmethod
    def from_ctf(cls, ctf_dir, output):
        """Converts the CTF trace in ctf_dir to the Perfetto trace in output"""
        convert(ctf_dir, output)
        return cls(output)

    def _run(self, sql):
        """Runs the SQL statement and returns the CSV lines printed by the trace processor"""
        res = subprocess.run([self.trace_processor, "-q", "/dev/stdin", self.path],
                             input=sql, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"trace processor failed on {self.path}:\n{sql}\n{res.stderr}")

        return res.stdout.splitlines()

    def query(self, sql):
        """Runs an SQL query on the trace"""
        # The trace processor's CSV output doesn't escape the values and prints NULL as "[NULL]",
        # so get only the column names first and then the rows as JSON arrays
        (header,) = self._run(f"select * from ({sql}) limit 0")
        (columns,) = csv.reader([header])
        assert len(set(columns)) == len(columns), f"duplicate column names, alias them: {columns}"

        lines = self._run(f"select json_array({', '.join(map(_quote_identifier, columns))}) from ({sql})")
        # Each line after the header is a JSON array in quotes
        return [tuple(json.loads(line[1:-1])) for line in lines[1:]]

    def errors(self):
        """Returns the (name, count) of errors and data losses reported by the trace processor"""
        return self.query("select name, value from stats where value > 0 and severity in ('error', 'data_loss')")
