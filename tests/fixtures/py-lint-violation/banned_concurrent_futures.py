# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `concurrent.futures` import."""

import concurrent.futures

USED: object = concurrent.futures
