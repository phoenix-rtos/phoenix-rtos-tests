#
# Makefile for coredump CI smoke test
#
# Copyright 2026 Phoenix Systems
#
# %LICENSE%
#

NAME := test-coredump-ci
LOCAL_SRCS := test-coredump-ci.c
# Keep every frame for manual inspection of the dump
LOCAL_CFLAGS := -fno-omit-frame-pointer -fno-optimize-sibling-calls

include $(binary.mk)

NAME := test-coredump-ram
LOCAL_SRCS := test-coredump-ram.c
LIBS := libcoredumpsrv

include $(binary.mk)
