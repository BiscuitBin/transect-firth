# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Shared pytest configuration for transect-firth."""

import pytest


@pytest.fixture(scope="module", params=("asyncio", "trio"))
def anyio_backend(request: pytest.FixtureRequest) -> str:
    """Parametrise async tests across both the asyncio and trio backends.

    Returns:
        Active anyio backend name (`"asyncio"` or `"trio"`).
    """
    return str(request.param)
