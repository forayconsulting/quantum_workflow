"""Firewall of docs/PROTOCOL.md section 3: verifier-side modules never import the simulated device.

Two checks:
* static: every `import` / `from ... import` statement (also those inside functions) of the listed
  modules is resolved to an absolute module name and compared with the forbidden prefixes;
* runtime: importing all listed modules in a fresh interpreter leaves no forbidden module in
  `sys.modules` (this also covers imports made indirectly through other qattest modules).
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
FORBIDDEN = ("qattest.sim", "qattest.providers.sim")
VERIFIER_SIDE = (
    "qattest.model",
    "qattest.probes",
    "qattest.evidence",
    "qattest.enroll",
    "qattest.challenge",
    "qattest.protocol",
    "qattest.binding",
    "qattest.drift",
)


def is_forbidden(module: str) -> bool:
    return any(module == f or module.startswith(f + ".") for f in FORBIDDEN)


def module_files(module: str) -> list[tuple[str, Path]]:
    """(module name, file) for a module, or for every module of a package."""
    base = SRC.joinpath(*module.split("."))
    if base.with_suffix(".py").is_file():
        return [(module, base.with_suffix(".py"))]
    assert base.is_dir(), f"{module} not found under {SRC}"
    out = []
    for path in sorted(base.rglob("*.py")):
        rel = path.relative_to(SRC).with_suffix("")
        parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
        out.append((".".join(parts), path))
    return out


def imported_modules(source: str, module: str, is_package: bool) -> set[str]:
    """Absolute names of everything the source imports. For `from a import b` both `a` and `a.b`
    are returned, because `b` may be a submodule."""
    package = module if is_package else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                parts = parts[: len(parts) - (node.level - 1)]
                base = ".".join(parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def test_list_matches_protocol_document():
    text = (ROOT / "docs" / "PROTOCOL.md").read_text()
    match = re.search(r"\*\*Firewall:\*\*(.*?)must never import(.*?)\.\s", text, re.DOTALL)
    assert match, "Firewall paragraph not found in PROTOCOL.md"
    assert tuple(re.findall(r"`(qattest[\w.]*)`", match.group(1))) == VERIFIER_SIDE
    assert tuple(re.findall(r"`(qattest[\w.]*)`", match.group(2))) == FORBIDDEN


def test_scanner_detects_every_import_form():
    cases = {
        "import qattest.sim": True,
        "import qattest.sim.device as d": True,
        "from qattest.sim import device": True,
        "from qattest import sim": True,
        "from qattest.providers.sim import SimProvider": True,
        "from qattest.providers import sim": True,
        "from . import sim": True,  # inside qattest.x -> qattest.sim
        "from .sim.device import HiddenTruthDevice": True,
        "from .providers import sim as s": True,
        "def f():\n    from .providers.sim import SimProvider": True,
        "from .providers import base": False,
        "from . import simulator_free": False,
        "import qattest.simple": False,
    }
    for source, bad in cases.items():
        hits = {m for m in imported_modules(source, "qattest.protocol", False) if is_forbidden(m)}
        assert bool(hits) == bad, source
    # relative import from inside a subpackage module
    assert "qattest.sim" in imported_modules("from .. import sim", "qattest.model.forward", False)
    assert "qattest.sim" in imported_modules("from . import sim", "qattest", True)


@pytest.mark.parametrize("module", VERIFIER_SIDE)
def test_no_static_import_of_sim(module):
    files = module_files(module)
    assert files
    for name, path in files:
        hits = sorted(m for m in imported_modules(path.read_text(), name, path.name == "__init__.py") if is_forbidden(m))
        assert not hits, f"{path.relative_to(ROOT)} imports {hits}"


def test_no_runtime_import_of_sim():
    code = (
        "import importlib, sys\n"
        f"for m in {list(VERIFIER_SIDE)!r}:\n"
        "    importlib.import_module(m)\n"
        f"bad = sorted(m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in {FORBIDDEN!r}))\n"
        "print(','.join(bad))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, cwd=ROOT, check=False)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "", f"importing the verifier-side modules loaded {out.stdout.strip()}"
