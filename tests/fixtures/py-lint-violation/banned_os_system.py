# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.system` attribute call."""

import os


def trigger() -> None:
    """Call `os.system` as an attribute."""
    os.system("true")
