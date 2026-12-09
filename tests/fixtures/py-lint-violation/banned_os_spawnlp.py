# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnlp` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnlp` as an attribute."""
    os.spawnlp(os.P_WAIT, "true", "true")
