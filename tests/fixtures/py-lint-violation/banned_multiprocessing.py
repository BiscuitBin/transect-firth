# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `multiprocessing` import."""

import multiprocessing

USED: object = multiprocessing
