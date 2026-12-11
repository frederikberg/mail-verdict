"""
A chat secret's value is read in one place: assistant/secrets.py `reveal`
has exactly one calling module, the code that writes credentials into an
account. Found by parsing the package's source, so a second caller added
anywhere fails here rather than in review.
"""

from __future__ import annotations

import ast
from pathlib import Path

import mail_verdict

_DEFINED_IN = "assistant.secrets"
_ALLOWED = {"assistant.setup.apply"}


def _modules_naming_reveal() -> set[str]:
    """Every module that calls, imports or otherwise names `reveal` of
    assistant/secrets.py, other than the module defining it."""
    root = Path(mail_verdict.__file__).parent
    found: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root).with_suffix("").as_posix().replace("/", ".")
        if module == _DEFINED_IN:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith(
                "assistant.secrets"
            ) and any(alias.name == "reveal" for alias in node.names):
                found.add(module)
            if isinstance(node, ast.Attribute) and node.attr == "reveal":
                found.add(module)
            if isinstance(node, ast.Name) and node.id == "reveal":
                found.add(module)
    return found


def test_only_the_credential_writer_reads_a_secret_value() -> None:
    assert _modules_naming_reveal() == _ALLOWED
