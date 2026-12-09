# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Positive control: banned `concurrent.interpreters` import."""

import concurrent.interpreters

USED: object = concurrent.interpreters
