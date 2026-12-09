# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control for strict mypy type-checking."""


def missing_annotations(value):
    """Trigger mypy strict-only `no-untyped-def` on line 6."""
    return value
