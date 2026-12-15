import tomllib
from pathlib import Path

from packaging.requirements import Requirement


def test_project_pins():
    root = Path(__file__).parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf8"))["project"]
    direct = project["dependencies"]
    dev = project["optional-dependencies"]["dev"]
    assert len(direct) == 10 and len(dev) == 3
    locked = {line.lower() for line in (root / "requirements-lock.txt").read_text().splitlines()}
    for value in direct + dev:
        req = Requirement(value)
        assert (req.name + str(req.specifier)).lower() in locked
