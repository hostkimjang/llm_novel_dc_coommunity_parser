"""공용 키트의 오프라인 회귀가 호스트의 모델과 브라우저 설정을 읽지 않게 한다."""
import os
import sys
from pathlib import Path

import pytest

# 다른 브리지 테스트를 먼저 수집하지 않아도 파서의 키트를 가져온다.
_SRC = str(Path(__file__).resolve().parents[2] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


@pytest.fixture(autouse=True)
def isolated_solver_environment(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("SOLVERKIT_", "BROWSER_SOLVER_", "VULNFORGE_SOLVER_", "BPROFILE_")) or key in (
            "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY",
        ):
            monkeypatch.delenv(key)
