# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.spawnlpe` attribute call."""

import os


def trigger() -> None:
    """Call `os.spawnlpe` as an attribute."""
    os.spawnlpe(os.P_WAIT, "true", "true", {})
