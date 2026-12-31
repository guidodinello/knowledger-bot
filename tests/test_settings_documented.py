"""Every setting config.py reads has to be in README.md's table and in .env.example."""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# The image build sets these, so .env.example only names them, in a comment.
SET_BY_THE_BUILD = {"GIT_SHA", "GIT_COMMIT_DATE"}


def _settings_read() -> list[str]:
    tree = ast.parse((ROOT / "knowledger" / "config.py").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "getenv":
            continue
        name = node.args[0]
        # A name built at run time couldn't be checked here, so it isn't allowed.
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
            raise ValueError(f"config.py line {node.lineno}: getenv needs a literal name")
        names.add(name.value)
    return sorted(names)


SETTINGS = _settings_read()


def test_the_settings_are_found() -> None:
    assert {"TELEGRAM_BOT_TOKEN", "DATA_DIR", "GIT_SHA"} <= set(SETTINGS)


@pytest.mark.parametrize("name", SETTINGS)
def test_readme_table_lists_the_setting(name: str) -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    first_cells = [line.split("|")[1] for line in readme.splitlines() if line.startswith("|")]
    assert any(f"`{name}`" in cell for cell in first_cells)


@pytest.mark.parametrize("name", SETTINGS)
def test_env_example_lists_the_setting(name: str) -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    pattern = rf"\b{name}\b" if name in SET_BY_THE_BUILD else rf"^(# )?{name}="
    assert re.search(pattern, example, re.MULTILINE)
