# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `pytest_mock` import."""

import pytest_mock

USED: object = pytest_mock
