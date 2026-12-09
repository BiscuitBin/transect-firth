# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `httpx` import."""

import httpx

USED: object = httpx
