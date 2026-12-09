# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnvpe` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnvpe` as an attribute."""
    os.spawnvpe(os.P_WAIT, "true", ["true"], {})
