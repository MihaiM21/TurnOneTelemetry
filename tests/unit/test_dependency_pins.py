"""Every declared dependency has an exact version in ``constraints.txt``.

Docker, CI and ``make install`` all install through that file. A dependency missing from it
is silently resolved to whatever is newest that day, which is how a starlette release once
hung every file endpoint without a line of our code changing.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[2]
SUPPORTED = ("3.10", "3.11", "3.12")


def _requirements(path: Path) -> list[Requirement]:
    lines = (line.split("#")[0].strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [Requirement(line) for line in lines if line]


def _declared() -> list[Requirement]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    groups = [project["dependencies"], *project["optional-dependencies"].values()]
    return _requirements(ROOT / "requirements.txt") + [Requirement(r) for group in groups for r in group]


@pytest.mark.parametrize("python", SUPPORTED)
def test_every_dependency_is_pinned_to_a_version_it_allows(python):
    env = {"python_version": python, "python_full_version": f"{python}.0", "sys_platform": "linux"}
    pins = {
        canonicalize_name(pin.name): next(iter(pin.specifier))
        for pin in _requirements(ROOT / "constraints.txt")
        if pin.marker is None or pin.marker.evaluate(env)
    }
    assert all(spec.operator == "==" for spec in pins.values())
    problems = [
        str(req) for req in _declared()
        if (pin := pins.get(canonicalize_name(req.name))) is None or not req.specifier.contains(pin.version)
    ]
    assert not problems, f"run `make lock`: {sorted(set(problems))}"
