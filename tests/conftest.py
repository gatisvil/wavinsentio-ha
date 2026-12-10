"""Run with: pip install pytest-homeassistant-custom-component WavinSentioModbus==0.9.0
then: pytest -o asyncio_mode=auto tests"""
import os
import sys

import pytest

pytest_plugins = "pytest_homeassistant_custom_component"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    import custom_components

    path = os.path.join(ROOT, "custom_components")
    if path not in custom_components.__path__:
        custom_components.__path__.append(path)
    yield
