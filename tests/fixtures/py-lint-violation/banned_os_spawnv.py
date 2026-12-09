# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnv` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnv` as an attribute."""
    os.spawnv(os.P_WAIT, "/bin/true", ["true"])
