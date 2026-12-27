import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pull_request_paths():
    workflow = (ROOT / ".github" / "workflows" / "python-tests.yml").read_text()
    section = workflow.split("pull_request:", 1)[1].split("push:", 1)[0]
    return re.findall(r"^\s+- '([^']+)'", section, flags=re.MULTILINE)


def test_pr_path_filter_covers_the_non_python_files_the_tests_read():
    # A PR that only touches such a file would otherwise skip the very tests that guard it.
    paths = _pull_request_paths()
    assert "install/**" in paths
    assert "firmware/ui/locales/**" in paths
    assert "simulator/**" in paths
    assert ".github/workflows/test-*.yml" in paths
    sources = "".join(p.read_text() for p in (ROOT / "tests").glob("test_*.py") if p.name != Path(__file__).name)
    read_prefixes = set(re.findall(r'read\("([^"/]+)/', sources))
    read_prefixes |= set(re.findall(r'(?:ROOT|parents\[1\]|parent\.parent)\s*/\s*"([^"/]+)', sources))
    assert {p for p in read_prefixes if not p.startswith("requirements")} <= {"install", ".github", "firmware", "simulator"}, read_prefixes
