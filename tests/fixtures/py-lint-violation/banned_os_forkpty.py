# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.forkpty` attribute call."""

import os


def trigger() -> None:
    """Call `os.forkpty` as an attribute."""
    os.forkpty()
