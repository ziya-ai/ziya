"""A project-level preference can be cleared (2026-12-07).

The composer chip's × for "Quick · project default" sends
settings.researchPreference = null.  ProjectStorage.update skipped every
None while merging settings, so the project kept Quick and the chip stayed.
The project model pin (ModelConfigButton, modelPreference = null) had the
same hole.  Other settings keep the merge: a null does not erase them.
"""
import json
import time

import pytest

from app.models.project import ProjectUpdate
from app.storage.projects import ProjectStorage

PID = "clear-pref"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    home = tmp_path / ".ziya"
    proj = home / "projects" / PID
    (proj / "chats").mkdir(parents=True)
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setenv("ZIYA_HOME", str(home))
    (proj / "project.json").write_text(json.dumps({
        "id": PID, "name": "P", "path": str(workdir),
        "settings": {"defaultContextIds": ["ctx-a"], "defaultSkillIds": [],
                     "researchPreference": {"rigor": "quick"},
                     "modelPreference": "opus5.5",
                     "externalPaths": ["/x"], "templateId": "software"},
        "createdAt": int(time.time() * 1000), "lastAccessedAt": 1,
    }))
    return ProjectStorage(home)


def _update(storage, settings):
    return storage.update(PID, ProjectUpdate.model_validate({"settings": settings}))


@pytest.mark.parametrize("key", ["researchPreference", "modelPreference"])
def test_an_explicit_null_clears_a_project_preference(storage, key):
    assert getattr(storage.get(PID).settings, key)              # control: it is set
    _update(storage, {key: None})
    settings = storage.get(PID).settings
    assert getattr(settings, key) is None
    assert settings.defaultContextIds == ["ctx-a"]               # the rest is kept


def test_the_composer_chip_payload_returns_the_project_to_standard(storage):
    # useResearchMode.turnOff: the whole settings spread, the preference null.
    current = storage.get(PID).settings.model_dump()
    _update(storage, {**current, "researchPreference": None})
    from app.utils.research_mode import mode_for_record
    assert mode_for_record({"id": "c"}, storage.get(PID), PID).rigor == "standard"


def test_a_null_for_another_setting_does_not_erase_it(storage):
    _update(storage, {"templateId": None, "researchPreference": {"rigor": "deep"}})
    settings = storage.get(PID).settings
    assert settings.templateId == "software"
    assert settings.researchPreference == {"rigor": "deep"}      # a value is still written
