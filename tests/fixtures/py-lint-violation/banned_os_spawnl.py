# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnl` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnl` as an attribute."""
    os.spawnl(os.P_WAIT, "/bin/true", "true")
