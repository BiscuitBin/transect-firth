# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control fixture for ruff lint gates (F401, E501, PT009)."""

import os

LONG_LINE = "This positive control deliberately exceeds ninety-nine characters so E501 must report it on every lint run."


def check_pt009(self: object) -> None:
    """Trigger PT009 without triggering copyright rules."""
    self.assertEqual(1, 1)
