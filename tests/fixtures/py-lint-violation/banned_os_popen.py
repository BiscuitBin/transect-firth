# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `os.popen` attribute call."""

import os


def trigger() -> None:
    """Call `os.popen` as an attribute."""
    os.popen("true")
