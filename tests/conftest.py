"""Fixtures globales de aislamiento para la suite de pruebas de AutoCarta."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _restore_photoshop_bridge_globals():
    """Evita que pruebas que llaman set_photoshop_exe contaminen PB.PS_EXE."""
    from autocarta.engines import photoshop_bridge as PB

    orig_exe = PB.PS_EXE
    orig_init = PB._INITIAL_PS_EXE
    try:
        yield
    finally:
        PB.PS_EXE = orig_exe
        PB._INITIAL_PS_EXE = orig_init
