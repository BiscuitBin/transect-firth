# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `asynctest` import."""

import asynctest

USED: object = asynctest
