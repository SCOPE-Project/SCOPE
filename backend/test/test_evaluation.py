"""Evaluation package: MILP optimum, metrics and frozen inputs."""
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path

import pytest

backend_path = Path(__file__).resolve().parent.parent
if str(backend_path) not in sys.path:
    sys.path.insert(0, str(backend_path))

from pydantic_models.schedule_event import ScheduleEventModel

from core.models.activities import Activity
from core.models.scheduling import LinkBlock, OverrideState, SatelliteBufferConfig
from core.scheduling.conflict_builder import build_conflict_structure
from core.scheduling.forward_simulator import ForwardSimulationScheduler
from core.scheduling.strategy import get_scoring_rule
from evaluation.run_evaluation import count_baseline_conflicts, count_resource_conflicts, evaluate
from evaluation.scenario import load_inputs, load_scenario, save_inputs

T0 = datetime(2026, 9, 13, 18, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=4)


def _link(link_id, sat, gs, start, end):
    return LinkBlock(
        link_id=link_id, satellite_name=sat, groundstation_name=gs,
        start_time=T0 + timedelta(seconds=start), end_time=T0 + timedelta(seconds=end),
        duration_seconds=float(end - start), estimated_data_capacity_mb=(end - start) * 10.0,
    )


def _payload(sat, start, end, initiator="PL Mission Planner"):
    def event(second):
        return ScheduleEventModel(
            uuid=uuid.uuid4(), id="E", name="E", timestamp=T0 + timedelta(seconds=second), schedule_1=sat,
        )
    return Activity(
        uuid=uuid.uuid4(), schedule_name=sat, status=2, name="Payload",
        start_event=event(start), end_event=event(end), initiator=initiator,
    )


def _random_case(rng):
    satellites = ("S1", "S2")
    # Every fourth activity is a downlink that an earlier SCOPE run committed.
    initiators = ("PL Mission Planner",) * 3 + ("SCOPE_auto-scheduled",)
    schedules = {
        s: [_payload(s, t, t + 400, who) for t, who in zip(rng.sample(range(0, 12_000, 1_000), 4), initiators)]
        for s in satellites
    }
    links = []
    while len(links) < 9:
        start = rng.randrange(0, 12_000)
        link = _link(f"L{len(links)}", rng.choice(satellites), rng.choice(("G1", "G2")), start, start + rng.randrange(100, 600))
        if count_baseline_conflicts([link], schedules) == 0:
            links.append(link)
    configs = {s: SatelliteBufferConfig(s, 6000.0, rng.uniform(0, 6000), 8.0, 10.0) for s in satellites}
    return links, schedules, configs


def _totals(scheduler, links, schedules, configs, overrides=None, rule="max_downlink_throughput"):
    plan, profiles = scheduler.solve(
        candidate_links={link.link_id: link for link in links},
        user_overrides=overrides or {},
        satellite_configs=configs,
        conflict_structure=build_conflict_structure(links),
        asset_schedules=schedules,
        scoring_rule=get_scoring_rule(rule),
        scenario_start=T0,
        scenario_end=T1,
    )
    return (
        plan,
        sum(p.total_lost_mb for p in profiles.values()),
        sum(p.total_downlinked_mb for p in profiles.values()),
    )


def test_optimum_matches_brute_force_and_is_never_worse_than_the_heuristic():
    pytest.importorskip("scipy")
    from evaluation.optimal_scheduler import OptimalScheduler

    rng = random.Random(11)
    for _ in range(12):
        links, schedules, configs = _random_case(rng)
        outcomes = []
        for choice in product((True, False), repeat=len(links)):
            if count_resource_conflicts([link for link, chosen in zip(links, choice) if chosen]):
                continue
            fixed = {
                link.link_id: OverrideState.PINNED if chosen else OverrideState.EXCLUDED
                for link, chosen in zip(links, choice)
            }
            outcomes.append(_totals(ForwardSimulationScheduler(), links, schedules, configs, fixed)[1:])

        _, loss, downlink = _totals(OptimalScheduler("min_loss"), links, schedules, configs)
        best = min(outcomes, key=lambda o: (round(o[0], 1), -o[1]))
        assert (loss, downlink) == pytest.approx(best, abs=0.2)

        _, loss_d, downlink_d = _totals(OptimalScheduler("max_downlink"), links, schedules, configs)
        best_d = min(outcomes, key=lambda o: (-round(o[1], 1), o[0]))
        assert (loss_d, downlink_d) == pytest.approx(best_d, abs=0.2)

        for rule in ("max_pass_duration", "max_downlink_throughput", "buffer_overflow_avoidance"):
            _, heuristic_loss, heuristic_downlink = _totals(ForwardSimulationScheduler(), links, schedules, configs, rule=rule)
            assert heuristic_loss >= loss - 0.2
            assert heuristic_downlink <= downlink_d + 0.2


def test_optimum_respects_operator_overrides():
    pytest.importorskip("scipy")
    from evaluation.optimal_scheduler import OptimalScheduler

    links = [_link("long", "S1", "G1", 0, 500), _link("short", "S2", "G1", 100, 200)]
    configs = {s: SatelliteBufferConfig(s, 6000.0, 5000.0, 8.0, 10.0) for s in ("S1", "S2")}
    plan, _, _ = _totals(OptimalScheduler("max_downlink"), links, {}, configs)
    assert plan["long"].is_scheduled and not plan["short"].is_scheduled

    plan, _, _ = _totals(OptimalScheduler("max_downlink"), links, {}, configs, {"short": OverrideState.PINNED})
    assert plan["short"].is_scheduled and not plan["long"].is_scheduled
    assert plan["short"].override_state == OverrideState.PINNED
    assert plan["long"].override_state == OverrideState.AUTO


def test_conflict_counters():
    a, b, c = _link("a", "S1", "G1", 0, 100), _link("b", "S1", "G2", 50, 150), _link("c", "S2", "G1", 100, 200)
    assert count_resource_conflicts([a, b, c]) == 1  # a and c only touch
    assert count_baseline_conflicts([a, b, c], {"S1": [_payload("S1", 120, 130)], "G1": [_payload("G1", 190, 300)]}) == 2


@pytest.fixture
def small_scenario():
    scenario = load_scenario()
    scenario.update(
        start_time=T0.isoformat(), end_time=T1.isoformat(), satellites=["S1", "S2"],
        capacity_mb=6000.0, payload_generation_rate_mb_per_s=8.0, downlink_rate_mb_per_s=10.0,
        initial_storage_percent={"Low": [5, 5], "High": [90, 50]},
    )
    return scenario


def test_inputs_round_trip_and_stale_inputs_are_rejected(tmp_path, small_scenario):
    links, schedules, _ = _random_case(random.Random(3))
    path = tmp_path / "inputs.json"
    save_inputs(small_scenario, "local", links, schedules, path)
    inputs = load_inputs(small_scenario, path)

    assert [(l.link_id, l.start_time, l.end_time) for l in inputs.links] == [(l.link_id, l.start_time, l.end_time) for l in links]
    assert {s: len(a) for s, a in inputs.asset_schedules.items()} == {s: len(a) for s, a in schedules.items()}

    # Storage values may change without freezing again, the planning window may not.
    small_scenario["capacity_mb"] = 9000.0
    load_inputs(small_scenario, path)
    small_scenario["end_time"] = (T1 + timedelta(hours=1)).isoformat()
    with pytest.raises(SystemExit, match="end_time"):
        load_inputs(small_scenario, path)


def test_evaluate_builds_all_rows_without_conflicts(tmp_path, small_scenario):
    links, schedules, _ = _random_case(random.Random(5))
    path = tmp_path / "inputs.json"
    save_inputs(small_scenario, "local", links, schedules, path)
    table, comparison = evaluate(small_scenario, load_inputs(small_scenario, path), with_optimum=False)

    assert [(r["Configuration"], r["Strategy"]) for r in table] == list(product(("Low", "High"), "DTU"))
    assert comparison == []
    assert all(r["Resource conflicts"] == r["Baseline conflicts"] == 0 for r in table)


def test_satos_source_ignores_earlier_scope_downlinks(monkeypatch, small_scenario):
    from core.models.activities import AssetSchedule
    from core.models.assets import GroundStationInformation, SatelliteInformation
    from evaluation import freeze_inputs

    repository = freeze_inputs.AssetRepository
    small_scenario["groundstations"] = [{"name": "G1"}]
    schedule = AssetSchedule("S1", [_payload("S1", 0, 100), _payload("S1", 200, 300, initiator="SCOPE_auto-scheduled")])
    monkeypatch.setattr(repository, "initialize_repository", lambda force_refresh=False: False)
    monkeypatch.setattr(repository, "get_satellite_information", lambda name: SatelliteInformation(name, [1.0] * 3, [1.0] * 3, T0))
    monkeypatch.setattr(repository, "get_groundstation_information", lambda name: GroundStationInformation(name, 1.0, 1.0, 5.0))
    monkeypatch.setattr(repository, "get_asset_schedules", lambda: [schedule, AssetSchedule("Other", [])])

    satellites, stations, schedules = freeze_inputs.load_satos_assets(small_scenario)
    assert [s.name for s in satellites] == ["S1", "S2"]
    assert [g.name for g in stations] == ["G1"]
    assert list(schedules) == ["S1"]
    assert [a.initiator for a in schedules["S1"]] == ["PL Mission Planner"]
