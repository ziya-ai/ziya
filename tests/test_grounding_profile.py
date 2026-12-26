"""
Tests for GroundingService AWS profile resolution.

Ensures ZIYA_AWS_PROFILE takes precedence over AWS_PROFILE,
consistent with every other module in the codebase.
"""

import os
from unittest.mock import patch, MagicMock

import pytest


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Remove profile env vars before each test."""
    monkeypatch.delenv("ZIYA_AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _make_service(profile_name=None, profiles=()):
    """Instantiate GroundingService with boto3 mocked out.

    The service builds its session with aws_utils.create_fresh_boto3_session
    (since 2026-07), so the mock is where that helper calls boto3.Session.
    ``profiles`` is what ~/.aws is taken to hold.
    """
    with patch("app.utils.aws_utils.boto3") as mock_boto, \
            patch("app.utils.aws_utils._get_available_profiles", return_value=list(profiles)):
        mock_session = MagicMock()
        mock_boto.Session.return_value = mock_session
        mock_session.client.return_value = MagicMock()

        from app.services.grounding import GroundingService
        svc = GroundingService(profile_name=profile_name)
        # The client the service keeps is the one that session made.
        assert svc._client is mock_session.client.return_value
        return mock_boto, svc


class TestGroundingProfilePrecedence:
    """ZIYA_AWS_PROFILE must win over AWS_PROFILE."""

    def test_explicit_profile_name_wins(self, monkeypatch):
        monkeypatch.setenv("ZIYA_AWS_PROFILE", "env-ziya")
        monkeypatch.setenv("AWS_PROFILE", "env-aws")
        mock_boto, _ = _make_service(profile_name="explicit")
        mock_boto.Session.assert_called_once_with(profile_name="explicit")

    def test_ziya_profile_over_aws_profile(self, monkeypatch):
        monkeypatch.setenv("ZIYA_AWS_PROFILE", "ziya-wins")
        monkeypatch.setenv("AWS_PROFILE", "aws-loses")
        mock_boto, _ = _make_service()
        mock_boto.Session.assert_called_once_with(profile_name="ziya-wins")

    def test_aws_profile_used_when_ziya_absent(self, monkeypatch):
        monkeypatch.setenv("AWS_PROFILE", "fallback-aws")
        mock_boto, _ = _make_service()
        mock_boto.Session.assert_called_once_with(profile_name="fallback-aws")

    def test_default_ziya_when_no_env(self, monkeypatch):
        """No profile named anywhere: the ``ziya`` profile when the machine
        has one (aws_utils.implicit_aws_profile)."""
        monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
        monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
        mock_boto, _ = _make_service(profiles=["default", "ziya", "other"])
        mock_boto.Session.assert_called_once_with(profile_name="ziya")

    def test_no_profile_forced_when_machine_has_no_ziya_profile(self, monkeypatch):
        """The service used to pass profile_name="ziya" unconditionally, which
        failed with ProfileNotFound on a machine without that profile.  Now
        boto3's default chain is used."""
        monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
        monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
        mock_boto, _ = _make_service(profiles=["default", "other"])
        mock_boto.Session.assert_called_once_with()
