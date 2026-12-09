# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `_thread` import."""

import _thread

USED: object = _thread
