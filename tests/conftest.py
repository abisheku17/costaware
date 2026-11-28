from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("COSTAWARE_MOCK_LLM", "1")

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def demo_repo() -> Path:
    return REPO_ROOT / "demo-repo"
