# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.posix_spawnp` attribute call."""

import os


def trigger() -> None:
    """Call `os.posix_spawnp` as an attribute."""
    os.posix_spawnp("true", ["true"], {})
