"""
A git skill source's url and ref reach `git clone` / `git fetch` as arguments.

Before: neither was validated and no `--` ended the options, so a ref of
`--upload-pack=<command>` made `git fetch` run the command, and a url of
`ext::<command>` made git run it as a remote helper.  The fetch runs from
GitSource.list(), which GET /bench/browse reaches, so reading the Find page
was enough to run it.

Each refusal is paired with a control: the same source with a good ref clones,
lists and picks up a new commit, so a GitSource that did nothing cannot pass.

The forged-ref case is the one that ran a command before the fix.  The two
`ext::` cases pass on current git without it, because git's own default is
`protocol.ext.allow=never`; they pin that the code does not depend on that
default (it sets GIT_ALLOW_PROTOCOL and refuses the url itself).
"""
import subprocess
from pathlib import Path

import pytest

from app.services import skill_sources as ss


def _git(repo: Path, tmp: Path, *a: str) -> None:
    subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x", "HOME": str(tmp), "PATH": "/usr/bin:/bin"})


def _skill(root: Path, name: str, desc: str = "d") -> None:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    r = tmp_path / "gitsrc"
    _skill(r, "gamma")
    _git(r, tmp_path, "init", "-q", "-b", "main")
    _git(r, tmp_path, "add", ".")
    _git(r, tmp_path, "commit", "-qm", "one")
    return r


def _forge(record: dict) -> None:
    """Put a record in the state file directly, as a local process could."""
    ss._store().update(lambda d: d.__setitem__(
        "sources", [x for x in d.get("sources", []) if x.get("id") != record["id"]] + [record]))


@pytest.mark.parametrize("url, ref", [
    ("https://example.com/r.git", "--upload-pack=touch /tmp/x"),
    ("https://example.com/r.git", "-b"),
    ("https://example.com/r.git", "main..other"),
    ("https://example.com/r.git", "a b"),
    ("--upload-pack=touch /tmp/x", ""),
    ("ext::sh -c 'touch /tmp/x'", ""),
    ("fd::3", ""),
    ("https://example.com/r.git\n--upload-pack=x", ""),
    ("", ""),
])
def test_add_source_refuses_values_git_would_read_as_options_or_helpers(repo, url, ref):
    with pytest.raises(ValueError):
        ss.add_source({"id": "bad", "kind": "git", "url": url, "ref": ref})
    assert ss.get_source("bad") is None


@pytest.mark.parametrize("url", [
    "https://example.com/org/repo.git", "http://example.com/r", "ssh://git@example.com/r.git",
    "git://example.com/r.git", "git@example.com:org/repo.git", "/srv/skills repo", "file:///srv/skills",
])
@pytest.mark.parametrize("ref", ["", "main", "release/1.2", "v1.0.0", "0123abcd", "feature_x-y+z@2"])
def test_ordinary_urls_and_refs_are_accepted(url, ref):
    ss.check_git_source(url, ref)


def test_a_forged_ref_does_not_run_a_command_on_fetch(repo, tmp_path):
    marker = tmp_path / "UPLOAD_PACK_RAN"
    ss.add_source({"id": "g", "kind": "git", "url": str(repo), "ref": "main"})
    assert [l.id for l in ss.get_source("g").list()] == ["gamma"]          # cloned

    _forge({"id": "g", "kind": "git", "url": str(repo), "ref": f"--upload-pack=touch {marker}"})
    listed = [l.id for l in ss.get_source("g").list()]                     # the fetch path
    assert not marker.exists()
    assert listed == ["gamma"]                                             # last checkout still served


def test_a_forged_helper_url_does_not_run_a_command_on_clone(repo, tmp_path):
    marker = tmp_path / "EXT_RAN"
    _forge({"id": "h", "kind": "git", "url": f"ext::sh -c 'touch {marker}'", "ref": ""})
    assert ss.get_source("h").list() == []
    assert not marker.exists()


def test_git_itself_refuses_a_helper_transport_in_an_existing_checkout(repo, tmp_path):
    """An existing checkout whose origin was rewritten: GIT_ALLOW_PROTOCOL
    stops the fetch even though the stored url and ref are fine."""
    marker = tmp_path / "ORIGIN_EXT_RAN"
    ss.add_source({"id": "o", "kind": "git", "url": str(repo), "ref": "main"})
    g = ss.get_source("o")
    assert [l.id for l in g.list()] == ["gamma"]
    _git(g._checkout, tmp_path, "remote", "set-url", "origin", f"ext::sh -c 'touch {marker}'")
    g.list()
    assert not marker.exists()


def test_control_a_good_source_still_follows_new_commits(repo, tmp_path):
    ss.add_source({"id": "c", "kind": "git", "url": str(repo), "ref": "main"})
    g = ss.get_source("c")
    g.list()
    v1 = g.current_version("gamma")
    assert v1 and len(v1) == 40
    _skill(repo, "delta")
    _git(repo, tmp_path, "add", ".")
    _git(repo, tmp_path, "commit", "-qm", "two")
    assert sorted(l.id for l in g.list()) == ["delta", "gamma"]
    assert g.current_version("gamma") != v1
