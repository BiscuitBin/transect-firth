# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.posix_spawn` attribute call."""

import os


def trigger() -> None:
    """Call `os.posix_spawn` as an attribute."""
    os.posix_spawn("/bin/true", ["true"], {})
