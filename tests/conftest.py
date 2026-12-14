import pytest


@pytest.fixture(autouse=True)
def _desactivar_auth_panel_en_tests(monkeypatch):
    monkeypatch.delenv("PANEL_PASSWORD", raising=False)