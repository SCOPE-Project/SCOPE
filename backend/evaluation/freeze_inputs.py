"""Freeze the candidate links and baseline activities of the evaluation scenario.

Usage (from the backend folder):
    .venv\\Scripts\\python.exe evaluation\\freeze_inputs.py                  local config files
    .venv\\Scripts\\python.exe evaluation\\freeze_inputs.py --source satos   live SatOS data

Reads only. Nothing is written to SatOS.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.models.satos import ActivityDTO
from app.repositories import AssetRepository
from app.services.satos_connector import load_update_state_config
from core.astrodynamics import generate_satellite_states
from core.models.activities import Activity
from core.models.assets import DragProperties, GroundStationInformation, SatelliteInformation, TimeInterval
from core.orbit_engine.orekit_engine import run_orekit_engine
from core.scheduling.filter_pipeline import derive_and_filter_links
from evaluation.scenario import INPUTS_PATH, load_scenario, parse_time, save_inputs

Assets = tuple[list[SatelliteInformation], list[GroundStationInformation], dict[str, list[Activity]]]


def load_local_assets(scenario: dict) -> Assets:
    """Satellite states and activities from the repository, ground stations from scenario.json."""
    config = load_update_state_config(backend_dir / scenario["local_state_config"])
    states = generate_satellite_states(config.epoch_utc, config.satellites)
    satellites = [
        SatelliteInformation(name, states[name].position_m, states[name].velocity_m_s, config.epoch_utc)
        for name in scenario["satellites"]
    ]
    stations = [GroundStationInformation(**station) for station in scenario["groundstations"]]

    raw = json.loads((backend_dir / scenario["local_activities"]).read_text(encoding="utf-8"))
    schedules: dict[str, list[Activity]] = {}
    for item in raw["activities"]:
        activity = AssetRepository.create_activity_from_dto(ActivityDTO(**item))
        schedules.setdefault(activity.schedule_name, []).append(activity)
    return satellites, stations, schedules


def load_satos_assets(scenario: dict) -> Assets:
    """Satellites, ground stations and schedules exactly as the app loads them from SatOS."""
    from dotenv import load_dotenv
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    load_dotenv(backend_dir / "SatOS_credentials" / "credentials.env")
    AssetRepository.initialize_repository(force_refresh=True)

    station_names = [station["name"] for station in scenario["groundstations"]]
    satellites = [AssetRepository.get_satellite_information(name) for name in scenario["satellites"]]
    stations = [AssetRepository.get_groundstation_information(name) for name in station_names]

    schedules: dict[str, list[Activity]] = {}
    skipped = 0
    for schedule in AssetRepository.get_asset_schedules():
        if schedule.name not in (*scenario["satellites"], *station_names):
            continue
        # Downlinks committed by SCOPE are results of earlier planning, not baseline payload
        # activities. They would block the links that the evaluation is supposed to plan.
        baseline = [a for a in schedule.activities if not a.is_scope_downlink]
        skipped += len(schedule.activities) - len(baseline)
        schedules[schedule.name] = baseline
    if skipped:
        print(f"Ignored {skipped} activities that SCOPE committed earlier.")
    return satellites, stations, schedules


def main() -> None:
    parser = argparse.ArgumentParser(description="Freeze the inputs of the evaluation scenario.")
    parser.add_argument("--source", choices=("local", "satos"), default="local")
    source = parser.parse_args().source

    scenario = load_scenario()
    satellites, stations, schedules = (
        load_satos_assets(scenario) if source == "satos" else load_local_assets(scenario)
    )
    drag = DragProperties(**scenario["drag"]) if scenario["drag"] else None
    for satellite in satellites:
        origin = "SatOS" if satellite.drag else "scenario.json"
        print(f"Drag of {satellite.name}: " + (f"{satellite.drag or drag} from {origin}" if drag else "off"))

    result = run_orekit_engine(
        run_id="evaluation",
        satellite_infos=satellites,
        groundstation_infos=stations,
        time_interval=TimeInterval(parse_time(scenario["start_time"]), parse_time(scenario["end_time"])),
        on_progress_update=lambda _run, message, percent: print(f"[{percent:3d}%] {message}"),
        default_drag_properties=drag,
    )
    _, links = derive_and_filter_links(
        propagation_result=result,
        asset_schedules=schedules,
        min_aos_los_elevation_deg=scenario["min_aos_los_elevation_deg"],
        min_peak_elevation_deg=scenario["min_peak_elevation_deg"],
        default_downlink_rate_mbps=scenario["downlink_rate_mb_per_s"],
        filter_run_id="evaluation",
    )
    save_inputs(scenario, source, links, schedules)
    available = sum(link.is_eligible and link.is_available for link in links)
    print(f"Saved {len(links)} candidate links ({available} available) to {INPUTS_PATH}")


if __name__ == "__main__":
    main()
