# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnvp` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnvp` as an attribute."""
    os.spawnvp(os.P_WAIT, "true", ["true"])
