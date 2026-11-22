"""测试路径引导：让 pytest 在任何工作目录下都能导入 src 与 tests。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT), str(ROOT / "src")):
    if path not in sys.path:
        sys.path.insert(0, path)


@pytest.fixture(autouse=True)
def _run_from_project_root(monkeypatch):
    """测试里的静态资源/文档路径都相对于仓库根目录。"""
    monkeypatch.chdir(ROOT)
