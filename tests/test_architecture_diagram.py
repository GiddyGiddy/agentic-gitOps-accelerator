import importlib.util
from pathlib import Path
from xml.dom import minidom

DOCS = Path(__file__).resolve().parents[1] / "docs"


def _load():
    spec = importlib.util.spec_from_file_location("build_architecture_diagram", DOCS / "build_architecture_diagram.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_readme_architecture_svg_matches_its_generator():
    generator = _load()
    first, second = generator.build(), generator.build()
    assert first == second, "the generator must be repeatable"
    minidom.parseString(first)
    assert (DOCS / "solution-architecture.svg").read_text(encoding="utf-8") == first, (
        "docs/solution-architecture.svg is stale; run python docs/build_architecture_diagram.py"
    )
