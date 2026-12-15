import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
TAG_WORKFLOWS = ["release.yml", "build-venv-trixie-armhf.yml", "publish-libindi-release.yml"]


def _run_lines(text):
    """Lines inside `run:` blocks (a `${{ }}` there is pasted into the shell script)."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*)(?:- )?run:\s*(.*)$", lines[i])
        i += 1
        if not m:
            continue
        indent = len(m.group(1))
        if m.group(2) and not m.group(2).startswith(("|", ">")):
            yield m.group(2)
            continue
        while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
            yield lines[i]
            i += 1


def test_tags_reach_shell_steps_through_env_not_interpolation():
    # A workflow_dispatch tag is free text; `${{ }}` inside run: would execute it.
    for name in TAG_WORKFLOWS:
        for line in _run_lines((WORKFLOWS / name).read_text()):
            assert not re.search(r"\$\{\{\s*(inputs\.|steps\.[\w-]+\.outputs\.)", line), (name, line)


def test_resolved_tags_are_validated_like_the_updater_does():
    for name in ("release.yml", "build-venv-trixie-armhf.yml"):
        assert "^[A-Za-z0-9][A-Za-z0-9._-]*$" in (WORKFLOWS / name).read_text(), name


def test_suffixed_tags_are_published_as_prereleases():
    # /releases/latest ignores prereleases, so an -rc tag never reaches the stable channel.
    text = (WORKFLOWS / "release.yml").read_text()
    assert '== *-* ]]; then PRERELEASE=(--prerelease)' in text
    assert '"${PRERELEASE[@]}"' in text
    # An already existing release (the changelog draft) only gets assets uploaded.
    assert 'gh release edit "$TAG" --prerelease' in text


def test_a_release_created_by_the_workflow_is_a_draft_until_it_is_published_by_hand():
    # Devices only see published releases; the Trixie venv asset arrives minutes after this one.
    text = (WORKFLOWS / "release.yml").read_text()
    assert 'gh release create "$TAG" "${FILES[@]}" "${PRERELEASE[@]}" --draft' in text
