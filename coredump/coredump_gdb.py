# Phoenix-RTOS
#
# phoenix-rtos-tests
#
# coredump - GDB side of the coredump inspection
#
# Sourced by GDB after the core file is loaded. Reads a JSON request from the file given in
# COREDUMP_GDB_REQUEST environment variable and writes JSON with the inspected state to COREDUMP_GDB_RESULT:
#
# request: {
#     "registers": ["pc", ...],                   - read in the newest frame of every thread
#     "frame_exprs": {"func": ["expr", ...]},     - evaluated in every frame of a function, in every thread
#     "global_exprs": ["expr", ...],              - evaluated without thread/frame context
#     "memory": {"name": ["addr expr", length]},  - raw memory read
#     "max_frames": 64,
# }
#
# result: {
#     "threads": [{"num": 1, "tid": 12, "frames": [{"func": "main", "pc": 1234}], "regs": {"pc": 1234},
#                  "frame_exprs": {"func": {"expr": {"value": 1} | {"error": "..."}}}}],
#     "globals": {"expr": {"value": 1} | {"error": "..."}},
#     "memory": {"name": {"value": "hex"} | {"error": "..."}},
# }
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

import gdb  # pylint: disable=import-error


def value_to_json(value):
    try:
        if value.type.strip_typedefs().code in (gdb.TYPE_CODE_INT, gdb.TYPE_CODE_PTR, gdb.TYPE_CODE_BOOL,
                                                gdb.TYPE_CODE_CHAR, gdb.TYPE_CODE_ENUM):
            # Fetch eagerly - lazy values throw on access, not on evaluation
            return {"value": int(value)}
        return {"value": str(value)}
    except gdb.error as e:
        return {"error": str(e)}


def evaluate(expr):
    try:
        return value_to_json(gdb.parse_and_eval(expr))
    except gdb.error as e:
        return {"error": str(e)}


def read_memory(addr_expr, length):
    try:
        addr = int(gdb.parse_and_eval(addr_expr))
        data = gdb.selected_inferior().read_memory(addr, length)
        return {"value": bytes(data).hex()}
    except gdb.error as e:
        return {"error": str(e)}


def inspect_frames(max_frames, frame_exprs):
    frames = []
    exprs = {}
    try:
        frame = gdb.newest_frame()
    except gdb.error:
        return frames, exprs

    while frame is not None and len(frames) < max_frames:
        try:
            name = frame.name()
            pc = frame.pc()
        except gdb.error:
            break
        frames.append({"func": name, "pc": pc})

        if name in frame_exprs and name not in exprs:
            # Only the newest frame of a function is inspected
            frame.select()
            exprs[name] = {expr: evaluate(expr) for expr in frame_exprs[name]}

        try:
            frame = frame.older()
        except gdb.error:
            break

    return frames, exprs


def inspect_registers(names):
    regs = {}
    try:
        frame = gdb.newest_frame()
    except gdb.error as e:
        return {name: {"error": str(e)} for name in names}

    for name in names:
        try:
            regs[name] = {"value": int(frame.read_register(name))}
        except (gdb.error, ValueError) as e:
            regs[name] = {"error": str(e)}
    return regs


def main():
    with open(os.environ["COREDUMP_GDB_REQUEST"], "r", encoding="utf-8") as f:
        request = json.load(f)

    result = {"threads": [], "globals": {}, "memory": {}}
    inferior = gdb.selected_inferior()

    for thread in sorted(inferior.threads(), key=lambda t: t.num):
        thread.switch()
        frames, exprs = inspect_frames(request.get("max_frames", 64), request.get("frame_exprs", {}))
        result["threads"].append({
            "num": thread.num,
            "tid": thread.ptid[1],
            "frames": frames,
            "regs": inspect_registers(request.get("registers", [])),
            "frame_exprs": exprs,
        })

    # Globals and memory are evaluated in the context of the crashed thread
    threads = sorted(inferior.threads(), key=lambda t: t.num)
    if threads:
        threads[0].switch()

    for expr in request.get("global_exprs", []):
        result["globals"][expr] = evaluate(expr)

    for name, (addr_expr, length) in request.get("memory", {}).items():
        result["memory"][name] = read_memory(addr_expr, length)

    with open(os.environ["COREDUMP_GDB_RESULT"], "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)


main()
