"""코드가 import 하는 외부 패키지가 requirements.txt 에 모두 있는지(함수 안의 늦은 import 포함)."""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = {"docx": "python-docx", "PIL": "pillow"}  # import 이름 → 설치 이름이 다른 것


def _imports(paths):
    names = set()
    for p in paths:
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def test_third_party_imports_are_in_requirements():
    req = {line.split("#")[0].strip().lower() for line in (ROOT / "requirements.txt").read_text().splitlines()}
    req.discard("")
    files = list((ROOT / "g2b").rglob("*.py")) + list((ROOT / "scripts").rglob("*.py"))
    third = {n for n in _imports(files) if n not in sys.stdlib_module_names and n not in ("g2b", "__future__")}
    missing = sorted(n for n in third if PKG.get(n, n).lower() not in req)
    assert not missing, f"requirements.txt 에 없음: {missing}"
