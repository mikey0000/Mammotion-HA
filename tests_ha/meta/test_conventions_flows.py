"""What Home Assistant deprecates in config, options and repair flows, asserted on the source.

Home Assistant fills in a missing step ID and only logs it, so a flow driven
through the flow manager looks the same with and without one.
"""

from __future__ import annotations

import ast

import pytest

from .conventions_support import dotted, parse, rel, source_files


@pytest.mark.regression
def test_every_form_names_its_step() -> None:
    """Regression: the options and device forms had no ``step_id``, refused from HA 2027.5."""
    missing = [
        f"{rel(path)}:{node.lineno}"
        for path in source_files()
        for node in ast.walk(parse(path))
        if isinstance(node, ast.Call)
        and dotted(node.func).endswith(".async_show_form")
        and "step_id" not in {keyword.arg for keyword in node.keywords}
    ]
    assert missing == []


@pytest.mark.regression
def test_the_undefined_alias_is_not_imported() -> None:
    """Regression: the flow imported ``UNDEFINED``, an alias HA 2027.12 removes (#988)."""
    imports = [
        f"{rel(path)}:{node.lineno}"
        for path in source_files()
        for node in ast.walk(parse(path))
        if isinstance(node, ast.ImportFrom)
        and node.module == "homeassistant.helpers.typing"
        and "UNDEFINED" in {alias.name for alias in node.names}
    ]
    assert imports == []
