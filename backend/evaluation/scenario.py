"""Scenario definition and frozen inputs shared by the evaluation scripts."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.models.satos import ActivityDTO
from app.repositories import AssetRepository
from core.models.activities import Activity
from core.models.scheduling import LinkBlock, LinkEligibilityStatus, SatelliteBufferConfig

EVALUATION_DIR = Path(__file__).resolve().parent
SCENARIO_PATH = EVALUATION_DIR / "scenario.json"
INPUTS_PATH = EVALUATION_DIR / "inputs" / "inputs.json"
RESULTS_DIR = EVALUATION_DIR / "results"

# Everything that influences the frozen links. If one of these changes in scenario.json,
# the inputs have to be frozen again.
_FROZEN_KEYS = (
    "start_time", "end_time", "satellites", "groundstations", "local_state_config",
    "local_activities", "min_aos_los_elevation_deg", "min_peak_elevation_deg", "drag",
)


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp '{value}' needs a time zone, e.g. a trailing 'Z'.")
    return parsed.astimezone(timezone.utc)


def load_scenario(path: Path = SCENARIO_PATH) -> dict[str, Any]:
    scenario = json.loads(path.read_text(encoding="utf-8"))
    satellite_count = len(scenario["satellites"])
    for name, levels in scenario["initial_storage_percent"].items():
        if len(levels) != satellite_count:
            raise ValueError(f"'{name}' needs {satellite_count} initial storage values, got {len(levels)}.")
    return scenario


def buffer_configs(scenario: dict[str, Any], configuration: str) -> dict[str, SatelliteBufferConfig]:
    """Storage configurations differ only in the initial level."""
    capacity = scenario["capacity_mb"]
    levels = scenario["initial_storage_percent"][configuration]
    return {
        satellite: SatelliteBufferConfig(
            satellite_name=satellite,
            capacity_mb=capacity,
            initial_level_mb=capacity * level / 100.0,
            payload_generation_rate_mbps=scenario["payload_generation_rate_mb_per_s"],
            downlink_rate_mbps=scenario["downlink_rate_mb_per_s"],
        )
        for satellite, level in zip(scenario["satellites"], levels)
    }


@dataclass
class FrozenInputs:
    source: str
    links: list[LinkBlock]
    asset_schedules: dict[str, list[Activity]]


def _activity_interval(activity: Activity) -> tuple[datetime, datetime] | None:
    start = getattr(activity.start_event, "timestamp", None)
    end = getattr(activity.end_event, "timestamp", None)
    return (start, end) if start and end else None


def save_inputs(
    scenario: dict[str, Any],
    source: str,
    links: list[LinkBlock],
    asset_schedules: dict[str, list[Activity]],
    path: Path = INPUTS_PATH,
) -> None:
    window_start, window_end = parse_time(scenario["start_time"]), parse_time(scenario["end_time"])
    activities = []
    for asset, schedule in asset_schedules.items():
        for activity in schedule:
            interval = _activity_interval(activity)
            if interval is None or interval[0] >= window_end or interval[1] <= window_start:
                continue
            activities.append({
                "schedule_name": asset,
                "name": activity.name,
                "start_time": interval[0].isoformat(),
                "end_time": interval[1].isoformat(),
                "initiator": activity.initiator,
            })
    payload = {
        "source": source,
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scenario": {key: scenario[key] for key in _FROZEN_KEYS},
        "links": [
            {
                "link_id": link.link_id,
                "satellite_name": link.satellite_name,
                "groundstation_name": link.groundstation_name,
                "start_time": link.start_time.isoformat(),
                "end_time": link.end_time.isoformat(),
                "duration_seconds": link.duration_seconds,
                "max_elevation_deg": link.max_elevation_deg,
                "is_eligible": link.is_eligible,
                "is_available": link.is_available,
                "eligibility_status": link.eligibility_status.value,
                "ineligibility_reason": link.ineligibility_reason,
            }
            for link in links
        ],
        "activities": sorted(activities, key=lambda a: (a["start_time"], a["schedule_name"])),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def load_inputs(scenario: dict[str, Any], path: Path = INPUTS_PATH) -> FrozenInputs:
    if not path.exists():
        raise SystemExit("No frozen inputs found. Run evaluation/freeze_inputs.py first.")
    payload = json.loads(path.read_text(encoding="utf-8"))

    changed = [key for key in _FROZEN_KEYS if payload["scenario"].get(key) != scenario[key]]
    if changed:
        raise SystemExit(
            f"scenario.json changed since the inputs were frozen ({', '.join(changed)}). "
            "Run evaluation/freeze_inputs.py again."
        )

    links = [
        LinkBlock(**{
            **raw,
            "start_time": parse_time(raw["start_time"]),
            "end_time": parse_time(raw["end_time"]),
            "eligibility_status": LinkEligibilityStatus(raw["eligibility_status"]),
        })
        for raw in payload["links"]
    ]
    schedules: dict[str, list[Activity]] = {}
    for raw in payload["activities"]:
        activity = AssetRepository.create_activity_from_dto(ActivityDTO(**raw))
        schedules.setdefault(raw["schedule_name"], []).append(activity)
    return FrozenInputs(source=payload["source"], links=links, asset_schedules=schedules)
