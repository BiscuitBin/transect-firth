# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `unittest.mock` import."""

from unittest import mock

USED: object = mock
