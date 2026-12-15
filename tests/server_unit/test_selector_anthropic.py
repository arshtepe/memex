"""The anthropic provider needs the SDK, which only the container has: run tests/unit's AnthropicProvider here."""
from __future__ import annotations

import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/tests")
from tests.unit.test_selector import AnthropicProvider  # noqa: E402

__all__ = ["AnthropicProvider"]
