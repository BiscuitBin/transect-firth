# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `pty.fork` attribute call."""

import pty


def trigger() -> None:
    """Call `pty.fork` as an attribute."""
    pty.fork()
