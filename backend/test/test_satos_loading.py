"""What SCOPE takes over from SatOS when it loads the assets (SatOS itself is mocked)."""
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

backend_path = Path(__file__).resolve().parent.parent
if str(backend_path) not in sys.path:
    sys.path.insert(0, str(backend_path))

from fastapi.testclient import TestClient
from pydantic_models.activity import ActivityInfoModel
from pydantic_models.definitions.parameter_definition import ParameterDefModel
from pydantic_models.schedule_event import ScheduleEventModel

from app.main import app
from app.repositories import AssetRepository
from core.models.assets import DragProperties, SolarRadiationProperties

T0 = datetime(2026, 9, 13, 18, 0, tzinfo=timezone.utc)
MODULE = "app.repositories.asset_repository"


def _float(name, value):
    return ParameterDefModel(name=name, floatDefinition={"min": 0.0, "max": 1e6, "defaultValue": value})


# Complete SRP values, so the drag tests only see drag warnings.
SRP = {"srp_cross_section": 0.4, "reflectivity_coefficient": 1.3}


def _satellite_variables(srp=SRP, **drag):
    vector = {"rows": 3, "columns": 1, "defaultValue": [1.0, 2.0, 3.0]}
    return [
        ParameterDefModel(name="position_vector", matrixDefinition=vector),
        ParameterDefModel(name="velocity_vector", matrixDefinition=vector),
        ParameterDefModel(
            name="state_timestamp",
            timeDefinition={"minimum": T0 - timedelta(days=1), "maximum": T0 + timedelta(days=1), "defaultValue": T0},
        ),
        *[_float(name, value) for name, value in {**drag, **srp}.items()],
    ]


def _activity(initiator):
    def event(minute):
        return ScheduleEventModel(uuid=uuid.uuid4(), id="E", name="E", timestamp=T0 + timedelta(minutes=minute), schedule_1="Sat")
    return ActivityInfoModel(
        uuid=uuid.uuid4(), description="", initiator=initiator, schedule_name="Sat", name="A",
        start_event=event(0), end_event=event(5),
    )


@pytest.fixture
def load():
    """Load one satellite through the real endpoint and return its JSON."""
    def _load(variables, activities=()):
        with patch(f"{MODULE}.SatIOSession"), \
             patch(f"{MODULE}.satos_get_asset_list", return_value=[SimpleNamespace(name="Sat")]), \
             patch(f"{MODULE}.satos_get_asset", return_value=SimpleNamespace(name="Sat", variableDefinitions=variables)), \
             patch(f"{MODULE}.satos_get_activities_list", return_value=list(activities)):
            response = TestClient(app).get("/tasks/initialize?force_refresh=true")
        assert response.status_code == 200
        return response.json()["assets"][0]

    yield _load
    AssetRepository.invalidate()
    AssetRepository._schedules.clear()
    AssetRepository._raw_schedules.clear()
    AssetRepository._initialized_assets = []


def test_drag_values_are_read_from_satos(load):
    asset = load(_satellite_variables(mass=50.0, cross_section=0.1, drag_coefficient=2.4))
    assert asset["eligible"] is True and asset["warning"] is None
    assert asset["details"]["drag"] == {"mass_kg": 50.0, "cross_section_m2": 0.1, "drag_coefficient": 2.4}
    assert AssetRepository.get_satellite_information("Sat").drag == DragProperties(50.0, 0.1, 2.4)


@pytest.mark.parametrize("drag, unusable", [
    ({}, "mass, cross_section, drag_coefficient"),
    ({"mass": 50.0, "drag_coefficient": 2.4}, "cross_section"),
    ({"mass": 0.0, "cross_section": 0.1, "drag_coefficient": 2.4}, "mass"),
    ({"mass": 50.0, "cross_section": None, "drag_coefficient": 2.4}, "cross_section"),
])
def test_incomplete_drag_values_give_a_warning_and_the_satellite_stays_usable(load, drag, unusable):
    with pytest.warns(UserWarning, match="Drag uses assumed values"):
        asset = load(_satellite_variables(**drag))
    assert asset["eligible"] is True
    assert asset["details"]["drag"] is None
    assert asset["warning"].endswith(f": {unusable}.")


def test_warning_disappears_once_satos_has_the_values(load):
    with pytest.warns(UserWarning):
        assert load(_satellite_variables())["warning"]
    assert load(_satellite_variables(mass=50.0, cross_section=0.1, drag_coefficient=2.4))["warning"] is None


DRAG = {"mass": 50.0, "cross_section": 0.1, "drag_coefficient": 2.4}


def test_srp_values_are_read_from_satos(load):
    asset = load(_satellite_variables(**DRAG))
    assert asset["warning"] is None
    assert asset["details"]["srp"] == {"cross_section_m2": 0.4, "reflectivity_coefficient": 1.3}
    assert AssetRepository.get_satellite_information("Sat").srp == SolarRadiationProperties(0.4, 1.3)


@pytest.mark.parametrize("srp, unusable", [
    ({}, "srp_cross_section, reflectivity_coefficient"),
    ({"srp_cross_section": 0.4}, "reflectivity_coefficient"),
    ({"srp_cross_section": 0.0, "reflectivity_coefficient": 1.3}, "srp_cross_section"),
    ({"srp_cross_section": 0.4, "reflectivity_coefficient": 2.5}, "reflectivity_coefficient"),
])
def test_incomplete_srp_values_give_a_warning_and_the_satellite_stays_usable(load, srp, unusable):
    with pytest.warns(UserWarning, match="Solar radiation pressure uses assumed values"):
        asset = load(_satellite_variables(srp=srp, **DRAG))
    assert asset["eligible"] is True
    assert asset["details"]["srp"] is None
    assert asset["warning"].endswith(f": {unusable}.")


def test_drag_and_srp_warnings_are_shown_together(load):
    with pytest.warns(UserWarning):
        warning = load(_satellite_variables(srp={}))["warning"]
    assert warning.startswith("Drag uses assumed values")
    assert "Solar radiation pressure uses assumed values" in warning


def test_committed_downlinks_are_still_recognised_after_loading_from_satos(load):
    load(_satellite_variables(mass=50.0, cross_section=0.1, drag_coefficient=2.4),
         [_activity("SCOPE_auto-scheduled"), _activity("SCOPE_pinned-Jo"), _activity("PL Mission Planner")])
    activities = AssetRepository.get_asset_schedules()[0].activities
    assert [a.is_scope_downlink for a in activities] == [True, True, False]
