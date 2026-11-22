import os
import sys
from pathlib import Path

import pytest

# Tests about the data use the fixed reference date, so they give the same answer
# on any day. Tests about the website use whatever results are in artifacts/.
os.environ.setdefault("FORECASTIQ_END", "2026-10-31")
os.environ.pop("ARTIFACTS_URL", None)
os.environ.pop("RENDER_GIT_REPO_SLUG", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(scope="session")
def data():
    from forecastiq.data import generate
    return generate()


@pytest.fixture(scope="session")
def client():
    from app import app
    return app.test_client()
