# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnle` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnle` as an attribute."""
    os.spawnle(os.P_WAIT, "/bin/true", "true", {})
