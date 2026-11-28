import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_version_matches_version_file() -> None:
    version_file = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        pyproject_version = tomllib.load(handle)["project"]["version"]

    assert pyproject_version == version_file, (
        f"pyproject.toml [project] version is {pyproject_version!r} but VERSION is "
        f"{version_file!r}. VERSION is the release source of truth: whenever you "
        "bump it, set `version` in pyproject.toml to the same value."
    )
