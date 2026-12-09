# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `pty.spawn` attribute call."""

import pty


def trigger() -> None:
    """Call `pty.spawn` as an attribute."""
    pty.spawn(["/bin/true"])
