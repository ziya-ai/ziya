"""Project guidance follows file exclusions through GUI and CLI discovery."""
import pytest

from app.services import folder_service


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ZIYA_INCLUDE_DIRS", raising=False)
    monkeypatch.delenv("ZIYA_INCLUDE_ONLY_DIRS", raising=False)
    root = tmp_path / "project"
    root.mkdir()
    (root / ".gitignore").write_text(
        "/generated/\n/private/AGENTS.md\n"
        "/notes/*.md\n!/notes/AGENTS.md\n"
    )
    for name in (
        "AGENTS.md", "README.md", "lib/AGENTS.md", "lib/README.md",
        "frontend/node_modules/dependency/AGENTS.md",
        "generated/AGENTS.md", "private/AGENTS.md",
        "notes/AGENTS.md", "notes/README.md", "lib/cache/AGENTS.md",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("guidance\n")
    (root / "lib" / ".gitignore").write_text("cache/\n")
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["api", "cli"])
async def test_auto_selection_excludes_ignored_guidance(project, entry):
    expected = {"AGENTS.md", "README.md", "lib/AGENTS.md", "notes/AGENTS.md"}
    if entry == "api":
        from app.routes.folder_routes import get_default_included_folders
        result = await get_default_included_folders(project_path=str(project))
        keys = set(result["defaultIncludedFolders"])
    else:
        from app.cli import add_auto_included_docs
        keys = set(add_auto_included_docs(["selected.py"], str(project)))
        expected.add("selected.py")
    assert "AGENTS.md" in keys and "lib/AGENTS.md" in keys
    assert keys == expected


def test_recursive_readmes_still_follow_file_level_rules(project):
    keys = set(folder_service.collect_documentation_file_keys(
        str(project), True, str(project),
    ))
    assert keys == {
        "AGENTS.md", "README.md", "lib/AGENTS.md", "lib/README.md",
        "notes/AGENTS.md",
    }


def test_external_import_does_not_load_workspace_exclusions(tmp_path, monkeypatch):
    external = tmp_path / "external"
    external.mkdir()
    (external / "AGENTS.md").write_text("external guidance\n")

    def unexpected(_):
        pytest.fail("External imports must not load workspace exclusions")

    monkeypatch.setattr(folder_service, "get_ignored_patterns", unexpected)
    keys = folder_service.collect_documentation_file_keys(
        str(external), False, str(tmp_path / "workspace"), max_depth=1,
    )
    assert keys == [folder_service.external_key(str(external / "AGENTS.md"))]
