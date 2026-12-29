#
# Makefile for coredump tests
#
# Copyright 2026 Phoenix Systems
#
# %LICENSE%
#

NAME := test-coredump
LOCAL_SRCS := test-coredump.c
# No tail calls - every crash function keeps its frame in GDB backtraces
LOCAL_CFLAGS := -fno-omit-frame-pointer -fno-optimize-sibling-calls
# The default stack (1.5 KB) is too small for "recurse" scenario
ifneq ($(filter armv7m% armv8m%, $(TARGET_FAMILY)),)
  LOCAL_LDFLAGS := -z stack-size=4096
endif

include $(binary.mk)

NAME := test-ramdump
LOCAL_SRCS := test-ramdump.c
LIBS := libcoredumpsrv

include $(binary.mk)
