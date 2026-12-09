# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `asyncio` import."""

import asyncio

USED: object = asyncio
