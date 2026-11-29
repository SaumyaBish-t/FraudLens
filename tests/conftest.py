from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = ROOT / "fraudlens/datagen/scenarios/rs5_8cr.yaml"


@pytest.fixture(scope="session")
def small_world(tmp_path_factory):
    """A small but complete world (story + all typologies), generated once per test session."""
    from fraudlens.datagen.generator import generate
    from fraudlens.tools import Store

    out, meta = generate(SCENARIO, out_root=tmp_path_factory.mktemp("data"), overrides={"customers_per_bank": 30})
    return Store(out)
