# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.fork` attribute call."""

import os


def trigger() -> None:
    """Call `os.fork` as an attribute."""
    os.fork()
