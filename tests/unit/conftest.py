from pathlib import Path

import pytest

from newscollector.config import load_config
from newscollector.db.repository import Repository


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def repo(tmp_path):
    repo = Repository(tmp_path / "db.sqlite")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def fixture():
    def read(name):
        path = Path(__file__).parents[1] / "fixtures" / f"synthetic_{name}.html"
        data = path.read_bytes()
        assert len(data) <= 10240
        return data
    return read
