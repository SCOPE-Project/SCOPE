"""Run the nine planning runs of the paper and compare them with the optimum.

Usage (from the backend folder):
    .venv\\Scripts\\python.exe evaluation\\run_evaluation.py [--no-optimum]

Writes results/table2.csv (Table 2) and results/optimum.csv (comparison with the optimum).
As long as scenario.json is marked as placeholder, the file names start with PLACEHOLDER_.
"""
from __future__ import annotations

import argparse
import csv
import sys
import time
from itertools import combinations
from pathlib import Path

backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.repositories import SchedulingSessionRepository
from app.services.scheduling_service import create_session
from core.models.scheduling import SchedulingSession
from evaluation.scenario import (
    RESULTS_DIR, FrozenInputs, buffer_configs, load_inputs, load_scenario, parse_time,
)

STRATEGIES = {
    "D": "max_pass_duration",
    "T": "max_downlink_throughput",
    "U": "buffer_overflow_avoidance",
}
OPTIMA = {"Optimum (min. loss)": "min_loss", "Optimum (max. downlink)": "max_downlink"}


def _overlap(start_a, end_a, start_b, end_b) -> bool:
    return start_a < end_b and start_b < end_a


def count_resource_conflicts(links) -> int:
    """Overlapping selected pairs that share an asset, checked without the conflict graph."""
    return sum(
        (a.satellite_name == b.satellite_name or a.groundstation_name == b.groundstation_name)
        and _overlap(a.start_time, a.end_time, b.start_time, b.end_time)
        for a, b in combinations(links, 2)
    )


def count_baseline_conflicts(links, asset_schedules) -> int:
    """Selected links that overlap a baseline activity on their satellite or ground station."""
    return sum(
        any(
            _overlap(link.start_time, link.end_time, activity.start_event.timestamp, activity.end_event.timestamp)
            for asset in (link.satellite_name, link.groundstation_name)
            for activity in asset_schedules.get(asset, [])
        )
        for link in links
    )


def run_once(scenario: dict, inputs: FrozenInputs, configuration: str, strategy: str, scheduler=None):
    """Plan once through the same service the app uses. Returns (session, seconds)."""
    started = time.perf_counter()
    session = create_session(
        filter_run_id="evaluation",
        candidate_links=inputs.links,
        scenario_start=parse_time(scenario["start_time"]),
        scenario_end=parse_time(scenario["end_time"]),
        asset_schedules=inputs.asset_schedules,
        satellite_configs=buffer_configs(scenario, configuration),
        scoring_strategy=strategy,
        scoring_parameters=scenario["urgency"] if strategy == STRATEGIES["U"] else None,
        scheduler=scheduler,
    )
    seconds = time.perf_counter() - started
    SchedulingSessionRepository.clear()
    return session, seconds


def collect_metrics(session: SchedulingSession, satellites: list[str]) -> dict:
    links = [status.link for status in session.current_plan.values() if status.is_scheduled]
    profiles = session.satellite_buffer_profiles
    for name, profile in profiles.items():
        balance = (
            session.satellite_configs[name].initial_level_mb + profile.total_generated_mb
            - profile.total_downlinked_mb - profile.total_lost_mb - profile.final_level_mb
        )
        if abs(balance) > 0.1:
            raise RuntimeError(f"Data balance of {name} is off by {balance:.2f} MB.")
    return {
        "Selected links": len(links),
        "Useful downlink (MB)": round(sum(p.total_downlinked_mb for p in profiles.values()), 1),
        "Data loss (MB)": round(sum(p.total_lost_mb for p in profiles.values()), 1),
        "Final storage S1/S2/S3 (%)": " / ".join(
            f"{100 * profiles[name].final_level_mb / profiles[name].capacity_mb:.1f}" for name in satellites
        ),
        "Resource conflicts": count_resource_conflicts(links),
        "Baseline conflicts": count_baseline_conflicts(links, session.asset_schedules),
    }


def evaluate(scenario: dict, inputs: FrozenInputs, with_optimum: bool = True) -> tuple[list[dict], list[dict]]:
    """Return the rows of Table 2 and the rows of the comparison with the optimum."""
    table, comparison = [], []
    for configuration in scenario["initial_storage_percent"]:
        rows = []
        for label, strategy in STRATEGIES.items():
            session, seconds = run_once(scenario, inputs, configuration, strategy)
            rows.append({
                "Configuration": configuration,
                "Strategy": label,
                **collect_metrics(session, scenario["satellites"]),
                "Planning time (ms)": round(1000 * seconds, 1),
            })
        table.extend(rows)
        if not with_optimum:
            continue

        from evaluation.optimal_scheduler import OptimalScheduler

        optima = {}
        for label, objective in OPTIMA.items():
            session, seconds = run_once(
                scenario, inputs, configuration, STRATEGIES["T"], scheduler=OptimalScheduler(objective),
            )
            optima[label] = {
                "Configuration": configuration,
                "Strategy": label,
                **collect_metrics(session, scenario["satellites"]),
                "Planning time (ms)": round(1000 * seconds, 1),
            }
        least_loss = optima["Optimum (min. loss)"]["Data loss (MB)"]
        most_downlink = optima["Optimum (max. downlink)"]["Useful downlink (MB)"]
        for row in [*rows, *optima.values()]:
            downlink = row["Useful downlink (MB)"]
            comparison.append({
                **row,
                "Downlink vs. optimum (%)": round(100 * downlink / most_downlink, 1) if most_downlink else "",
                "Extra loss vs. optimum (MB)": round(row["Data loss (MB)"] - least_loss, 1),
            })
    return table, comparison


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig so that Excel detects the encoding
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the evaluation of the paper.")
    parser.add_argument("--no-optimum", action="store_true", help="skip the MILP comparison (no scipy needed)")
    args = parser.parse_args()

    scenario = load_scenario()
    inputs = load_inputs(scenario)
    table, comparison = evaluate(scenario, inputs, with_optimum=not args.no_optimum)

    prefix = "PLACEHOLDER_" if scenario["placeholder"] else ""
    if prefix:
        print("NOTE: scenario.json still contains placeholder values. Do not use these numbers in the paper.")
    write_csv(RESULTS_DIR / f"{prefix}table2.csv", table)
    if comparison:
        write_csv(RESULTS_DIR / f"{prefix}optimum.csv", comparison)


if __name__ == "__main__":
    main()
