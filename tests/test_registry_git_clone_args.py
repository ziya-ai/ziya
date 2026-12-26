"""
A registry-supplied repository URL reaches `git clone` as an argument.

Before: three sites built ['git', 'clone', <url>, <dir>] with no '--' and no
check on the value.  `OpenMCPProvider.install_service` took it from
`provider_metadata['repository']`, which the http(s) filter on
`RegistryServiceInfo.repository_url` does not cover, so a registry entry of
`--upload-pack=<command>` was read by git as an option.
`GitHubRegistryProvider.install_service` and
`InstallationHelper.clone_git_repository` had the same argv.

The property under test is the call site, so the providers' real
`install_service` runs with `subprocess.run` recorded.  Each refusal is paired
with a control: a good URL does reach git, as ['git', 'clone', '--', url, dir]
with GIT_ALLOW_PROTOCOL set.
"""
from datetime import datetime
from pathlib import Path

import pytest

from app.mcp.registry import command_policy as cp
from app.mcp.registry.installation_helper import InstallationHelper
from app.mcp.registry.interface import RegistryServiceInfo, ServiceStatus, SupportLevel

GOOD = "https://example.com/org/repo.git"
BAD = [
    "--upload-pack=touch /tmp/x",
    "-u",
    "ext::sh -c 'touch /tmp/x'",
    "fd::3",
    "file:///srv/repo",
    "/srv/repo",
    "git@example.com:org/repo.git",
    "ssh://git@example.com/org/repo.git",
    "https://example.com/r.git\n--upload-pack=x",
    "https://example.com/a b",
    "https://",
    "",
    None,
    ["https://example.com/r.git"],
]


class _Completed:
    returncode = 0
    stdout = ""
    stderr = ""


@pytest.fixture
def git_calls(tmp_path, monkeypatch):
    """Every subprocess.run call as (argv, kwargs); nothing is executed."""
    import subprocess
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    calls = []

    def _run(argv, *a, **k):
        calls.append((list(argv), k))
        return _Completed()

    monkeypatch.setattr(subprocess, "run", _run)
    return calls


def _service(**overrides):
    kwargs = dict(
        service_id="acme-tool", service_name="acme-tool", service_description="fixture",
        version=1, status=ServiceStatus.ACTIVE, support_level=SupportLevel.COMMUNITY,
        created_at=datetime(2026, 1, 1), last_updated_at=datetime(2026, 1, 1),
        installation_instructions={}, provider_metadata={},
    )
    kwargs.update(overrides)
    return RegistryServiceInfo(**kwargs)


def _git_runs(calls):
    return [(argv, k) for argv, k in calls if argv and argv[0] == "git"]


def _assert_safe_clone(calls, url):
    runs = _git_runs(calls)
    assert len(runs) == 1
    argv, kwargs = runs[0]
    assert argv[:3] == ["git", "clone", "--"]
    assert argv[3] == url and len(argv) == 5
    assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "http:https"


# -- the shared check --------------------------------------------------------

@pytest.mark.parametrize("url", BAD)
def test_values_git_would_read_as_options_helpers_or_local_paths_are_refused(url):
    with pytest.raises(cp.RegistryCommandRejected):
        cp.validate_repository_url(url, source="t")


@pytest.mark.parametrize("url", [
    GOOD, "http://example.com/r", "HTTPS://Example.com/org/repo", "https://user@example.com:8443/r.git",
])
def test_http_urls_are_accepted(url):
    assert cp.validate_repository_url(f"  {url} ", source="t") == url


def test_the_argv_ends_options_before_the_url(tmp_path):
    assert cp.git_clone_argv(GOOD, tmp_path, source="t") == ["git", "clone", "--", GOOD, str(tmp_path)]


# -- OpenMCPProvider.install_service ------------------------------------------

async def _open_mcp_install(monkeypatch, tmp_path, repository):
    from app.mcp.registry.providers.open_mcp import OpenMCPProvider
    provider = OpenMCPProvider()

    async def _detail(service_id):
        return _service(provider_metadata={"repository": repository})

    monkeypatch.setattr(provider, "get_service_detail", _detail)
    return await provider.install_service("acme-tool", str(tmp_path))


@pytest.mark.parametrize("url", [b for b in BAD if b])
async def test_open_mcp_never_hands_a_bad_repository_to_git(git_calls, monkeypatch, tmp_path, url):
    result = await _open_mcp_install(monkeypatch, tmp_path, url)
    assert result.success is False
    assert not (result.config_entries or {}).get("command")
    assert _git_runs(git_calls) == []


async def test_control_open_mcp_clones_a_good_repository(git_calls, monkeypatch, tmp_path):
    await _open_mcp_install(monkeypatch, tmp_path, GOOD)
    _assert_safe_clone(git_calls, GOOD)


# -- GitHubRegistryProvider.install_service -----------------------------------

async def _github_install(monkeypatch, tmp_path, repository_url):
    from app.mcp.registry.providers.github import GitHubRegistryProvider
    provider = GitHubRegistryProvider()
    service = _service()
    # Set after construction: __post_init__ already drops a non-http(s)
    # repository_url, and this site must not depend on that.
    service.repository_url = repository_url

    async def _detail(service_id):
        return service

    monkeypatch.setattr(provider, "get_service_detail", _detail)
    return await provider.install_service("acme-tool", str(tmp_path))


@pytest.mark.parametrize("url", [b for b in BAD if b])
async def test_github_never_hands_a_bad_repository_to_git(git_calls, monkeypatch, tmp_path, url):
    result = await _github_install(monkeypatch, tmp_path, url)
    assert result.success is False
    assert _git_runs(git_calls) == []


async def test_control_github_clones_a_good_repository(git_calls, monkeypatch, tmp_path):
    await _github_install(monkeypatch, tmp_path, GOOD)
    _assert_safe_clone(git_calls, GOOD)


# -- InstallationHelper.clone_git_repository ----------------------------------

@pytest.mark.parametrize("url", BAD)
def test_helper_never_hands_a_bad_repository_to_git(git_calls, tmp_path, url):
    out = InstallationHelper.clone_git_repository(url, tmp_path / "dest")
    assert out["success"] is False
    assert _git_runs(git_calls) == []


def test_control_helper_clones_a_good_repository(git_calls, tmp_path):
    out = InstallationHelper.clone_git_repository(GOOD, tmp_path / "dest")
    assert out["success"] is True
    _assert_safe_clone(git_calls, GOOD)
