# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnve` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnve` as an attribute."""
    os.spawnve(os.P_WAIT, "/bin/true", ["true"], {})
