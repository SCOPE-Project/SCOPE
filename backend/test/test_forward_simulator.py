import random
import pytest
import uuid
from datetime import datetime, timedelta, timezone

from core.models.scheduling import (
    LinkBlock,
    OverrideState,
    SatelliteBufferConfig,
    ConflictStructure,
    BufferEventType,
)
from core.scheduling.conflict_builder import build_conflict_structure
from core.scheduling.forward_simulator import run_forward_simulation, ForwardSimulationScheduler
from core.scheduling.strategy import BufferUrgencyScoringRule, ThroughputScoringRule, DurationScoringRule
from core.models.activities import Activity
from pydantic_models.schedule_event import ScheduleEventModel


def test_forward_simulator_payload_inflow_and_downlink():
    """
    Tests that a payload activity increases the buffer level,
    and a subsequent downlink pass drains the buffer.
    """
    t0 = datetime(2026, 8, 18, 10, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 8, 18, 10, 10, 0, tzinfo=timezone.utc)  # Payload 10:00 -> 10:10 (600s * 0.5 MB/s = 300 MB)
    t2 = datetime(2026, 8, 18, 11, 0, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 8, 18, 11, 10, 0, tzinfo=timezone.utc)  # Downlink 11:00 -> 11:10 (600s * 1 MB/s = 600 MB)

    sat_configs = {
        "Sat-1": SatelliteBufferConfig(
            satellite_name="Sat-1",
            capacity_mb=1000.0,
            initial_level_mb=100.0,
            payload_generation_rate_mbps=0.5,
            downlink_rate_mbps=1.0,
        )
    }

    act = Activity(
        uuid=uuid.uuid4(),
        schedule_name="Sat-1",
        status=1,
        start_event=ScheduleEventModel(uuid=uuid.uuid4(), id="ACT_START", name="Payload", timestamp=t0, schedule_1="Sat-1"),
        end_event=ScheduleEventModel(uuid=uuid.uuid4(), id="ACT_END", name="Payload End", timestamp=t1, schedule_1="Sat-1"),
        name="Payload Observation",
    )
    asset_schedules = {"Sat-1": [act]}

    link = LinkBlock(
        link_id="L1_Sat1",
        overpass_id="op1",
        satellite_name="Sat-1",
        groundstation_name="GS-1",
        start_time=t2,
        end_time=t3,
        duration_seconds=600.0,
        max_elevation_deg=50.0,
    )
    candidate_links = {"L1_Sat1": link}
    conflict_struct = build_conflict_structure([link])

    plan, profiles = run_forward_simulation(
        candidate_links=candidate_links,
        user_overrides={},
        satellite_configs=sat_configs,
        conflict_structure=conflict_struct,
        asset_schedules=asset_schedules,
        scenario_start=t0,
        scenario_end=t3,
    )

    assert plan["L1_Sat1"].is_scheduled is True
    assert plan["L1_Sat1"].useful_data_offloaded_mb == 400.0
    assert plan["L1_Sat1"].score > 0.0

    profile = profiles["Sat-1"]
    assert profile.total_generated_mb == 300.0
    assert profile.total_downlinked_mb == 400.0
    assert profile.final_level_mb == 0.0
    assert profile.total_lost_mb == 0.0
    assert profile.profile_points[0].event_type == BufferEventType.SCENARIO_START
    assert profile.profile_points[0].timestamp == t0
    assert profile.profile_points[-1].event_type == BufferEventType.SCENARIO_END
    assert profile.profile_points[-1].timestamp == t3
    assert profile.profile_points[-1].level_mb == 0.0


def test_forward_simulator_clamping_out_of_window_activities():
    """
    Verifies that SatOS activities outside the scenario time window [T_start, T_end]
    are ignored and do not pollute the simulation.
    """
    t_scenario_s = datetime(2026, 8, 18, 10, 0, 0, tzinfo=timezone.utc)
    t_scenario_e = datetime(2026, 8, 18, 11, 0, 0, tzinfo=timezone.utc)
    t_pass_s = datetime(2026, 8, 18, 10, 20, 0, tzinfo=timezone.utc)
    t_pass_e = datetime(2026, 8, 18, 10, 30, 0, tzinfo=timezone.utc)

    # Activity preceding scenario_start (e.g. 1 hour before scenario_start)
    t_pre_s = datetime(2026, 8, 18, 8, 0, 0, tzinfo=timezone.utc)
    t_pre_e = datetime(2026, 8, 18, 9, 0, 0, tzinfo=timezone.utc)

    act_pre = Activity(
        uuid=uuid.uuid4(),
        schedule_name="Sat-1",
        status=1,
        start_event=ScheduleEventModel(uuid=uuid.uuid4(), id="OLD_START", name="Old Act", timestamp=t_pre_s, schedule_1="Sat-1"),
        end_event=ScheduleEventModel(uuid=uuid.uuid4(), id="OLD_END", name="Old Act End", timestamp=t_pre_e, schedule_1="Sat-1"),
        name="Preceding Payload Activity",
    )

    sat_configs = {
        "Sat-1": SatelliteBufferConfig(
            satellite_name="Sat-1",
            capacity_mb=1000.0,
            initial_level_mb=0.0,
            payload_generation_rate_mbps=1.0,
            downlink_rate_mbps=1.0,
        )
    }

    link = LinkBlock(
        link_id="L_Now",
        overpass_id="op1",
        satellite_name="Sat-1",
        groundstation_name="GS-1",
        start_time=t_pass_s,
        end_time=t_pass_e,
        duration_seconds=600.0,
        max_elevation_deg=50.0,
    )

    plan, profiles = run_forward_simulation(
        candidate_links={"L_Now": link},
        user_overrides={},
        satellite_configs=sat_configs,
        conflict_structure=build_conflict_structure([link]),
        asset_schedules={"Sat-1": [act_pre]},
        scenario_start=t_scenario_s,
        scenario_end=t_scenario_e,
    )

    prof = profiles["Sat-1"]
    # Preceding activity must NOT be counted in total_generated_mb
    assert prof.total_generated_mb == 0.0
    # Buffer start point must be exactly at t_scenario_s with initial_level_mb (0.0)
    assert prof.profile_points[0].timestamp == t_scenario_s
    assert prof.profile_points[0].level_mb == 0.0
    assert prof.profile_points[0].event_type == BufferEventType.SCENARIO_START
    # Buffer end point must be exactly at t_scenario_e with final_level_mb (0.0)
    assert prof.profile_points[-1].timestamp == t_scenario_e
    assert prof.profile_points[-1].level_mb == 0.0
    assert prof.profile_points[-1].event_type == BufferEventType.SCENARIO_END


def test_forward_simulator_fails_hard_without_scenario_bounds():
    """Verifies that ForwardSimulationScheduler raises ValueError if scenario bounds are missing."""
    scheduler = ForwardSimulationScheduler()
    with pytest.raises(ValueError, match="explicit scenario_start and scenario_end"):
        scheduler.solve(
            candidate_links={},
            user_overrides={},
            satellite_configs={},
            conflict_structure=ConflictStructure(),
            asset_schedules={},
            scenario_start=None,
            scenario_end=None,
        )


def test_forward_simulator_custom_scoring_rule_injection():
    """Tests that a custom scoring rule can be injected directly into the scheduler."""
    t_start = datetime(2026, 8, 18, 14, 0, 0, tzinfo=timezone.utc)
    t_end = datetime(2026, 8, 18, 14, 10, 0, tzinfo=timezone.utc)

    l1 = LinkBlock(link_id="L1", overpass_id="op1", satellite_name="Sat-1", groundstation_name="GS-1", start_time=t_start, end_time=t_end, duration_seconds=600.0, max_elevation_deg=50.0)
    l2 = LinkBlock(link_id="L2", overpass_id="op2", satellite_name="Sat-2", groundstation_name="GS-1", start_time=t_start, end_time=t_end, duration_seconds=300.0, max_elevation_deg=50.0)

    sat_configs = {
        "Sat-1": SatelliteBufferConfig(satellite_name="Sat-1", capacity_mb=1000.0, initial_level_mb=100.0, downlink_rate_mbps=1.0, payload_generation_rate_mbps=1.0),
        "Sat-2": SatelliteBufferConfig(satellite_name="Sat-2", capacity_mb=1000.0, initial_level_mb=100.0, downlink_rate_mbps=1.0, payload_generation_rate_mbps=1.0),
    }

    scheduler = ForwardSimulationScheduler()
    # Using DurationScoringRule (L1 is 600s, L2 is 300s -> L1 wins)
    plan, _ = scheduler.solve(
        candidate_links={"L1": l1, "L2": l2},
        user_overrides={},
        satellite_configs=sat_configs,
        conflict_structure=build_conflict_structure([l1, l2]),
        asset_schedules={},
        scoring_rule=DurationScoringRule(),
        scenario_start=t_start,
        scenario_end=t_end,
    )

    assert plan["L1"].is_scheduled is True
    assert plan["L2"].is_scheduled is False


def test_forward_simulator_buffer_overflow_detection():
    """
    Tests that when payload generation exceeds capacity, an overflow is recorded.
    """
    t0 = datetime(2026, 8, 18, 8, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 8, 18, 9, 0, 0, tzinfo=timezone.utc)  # 3600 seconds * 1 MB/s = 3600 MB

    sat_configs = {
        "Sat-1": SatelliteBufferConfig(
            satellite_name="Sat-1",
            capacity_mb=1000.0,
            initial_level_mb=0.0,
            payload_generation_rate_mbps=1.0,
            downlink_rate_mbps=2.0,
        )
    }

    act = Activity(
        uuid=uuid.uuid4(),
        schedule_name="Sat-1",
        status=1,
        start_event=ScheduleEventModel(uuid=uuid.uuid4(), id="ACT_START", name="Payload", timestamp=t0, schedule_1="Sat-1"),
        end_event=ScheduleEventModel(uuid=uuid.uuid4(), id="ACT_END", name="Payload End", timestamp=t1, schedule_1="Sat-1"),
        name="Massive Payload",
    )

    dummy_link = LinkBlock(
        link_id="L_Dummy", overpass_id="op1", satellite_name="Sat-1", groundstation_name="GS-1",
        start_time=t0, end_time=t1, duration_seconds=3600.0, max_elevation_deg=50.0
    )

    plan, profiles = run_forward_simulation(
        candidate_links={"L_Dummy": dummy_link},
        user_overrides={"L_Dummy": OverrideState.EXCLUDED},
        satellite_configs=sat_configs,
        conflict_structure=ConflictStructure(),
        asset_schedules={"Sat-1": [act]},
        scenario_start=t0,
        scenario_end=t1,
    )

    prof = profiles["Sat-1"]
    assert prof.total_generated_mb == 3600.0
    assert prof.final_level_mb == 1000.0
    assert prof.total_lost_mb == 2600.0
    assert len(prof.overflow_events) == 1
    assert prof.overflow_events[0].lost_data_mb == 2600.0


def test_forward_simulator_user_overrides():
    """
    Tests that user overrides PINNED and EXCLUDED are strictly enforced.
    """
    t_start = datetime(2026, 8, 18, 14, 0, 0, tzinfo=timezone.utc)
    t_end = datetime(2026, 8, 18, 14, 10, 0, tzinfo=timezone.utc)

    l1 = LinkBlock(link_id="L1", overpass_id="op1", satellite_name="Sat-1", groundstation_name="GS-1", start_time=t_start, end_time=t_end, duration_seconds=600.0, max_elevation_deg=50.0)
    l2 = LinkBlock(link_id="L2", overpass_id="op2", satellite_name="Sat-2", groundstation_name="GS-1", start_time=t_start, end_time=t_end, duration_seconds=600.0, max_elevation_deg=50.0)

    sat_configs = {
        "Sat-1": SatelliteBufferConfig(satellite_name="Sat-1", capacity_mb=1000.0, initial_level_mb=100.0, downlink_rate_mbps=1.0, payload_generation_rate_mbps=1.0),
        "Sat-2": SatelliteBufferConfig(satellite_name="Sat-2", capacity_mb=1000.0, initial_level_mb=900.0, downlink_rate_mbps=1.0, payload_generation_rate_mbps=1.0),
    }

    conflict_struct = build_conflict_structure([l1, l2])

    # Case A: Default auto solver would pick Sat-2 (due to higher buffer level)
    plan_auto, _ = run_forward_simulation(
        candidate_links={"L1": l1, "L2": l2},
        user_overrides={},
        satellite_configs=sat_configs,
        conflict_structure=conflict_struct,
        asset_schedules={},
        scenario_start=t_start,
        scenario_end=t_end,
    )
    assert plan_auto["L2"].is_scheduled is True
    assert plan_auto["L1"].is_scheduled is False

    # Case B: User pins L1 (forces L1 ON, forcing L2 OFF)
    plan_pinned, _ = run_forward_simulation(
        candidate_links={"L1": l1, "L2": l2},
        user_overrides={"L1": OverrideState.PINNED},
        satellite_configs=sat_configs,
        conflict_structure=conflict_struct,
        asset_schedules={},
        scenario_start=t_start,
        scenario_end=t_end,
    )
    assert plan_pinned["L1"].is_scheduled is True
    rejection = plan_pinned["L2"].rejection_reason
    assert rejection is not None
    assert "pinned" in rejection.lower()


def test_forward_simulator_profile_has_scenario_start_and_end_points():
    """
    Verifies that each satellite's buffer profile includes both the first point
    at scenario_start (SCENARIO_START) and the final point at scenario_end (SCENARIO_END).
    """
    t_start = datetime(2026, 8, 18, 10, 0, 0, tzinfo=timezone.utc)
    t_end = datetime(2026, 8, 18, 12, 0, 0, tzinfo=timezone.utc)

    sat_configs = {
        "Sat-A": SatelliteBufferConfig(
            satellite_name="Sat-A",
            capacity_mb=1000.0,
            initial_level_mb=250.0,
            payload_generation_rate_mbps=1.0,
            downlink_rate_mbps=1.0,
        ),
        "Sat-B": SatelliteBufferConfig(
            satellite_name="Sat-B",
            capacity_mb=2000.0,
            initial_level_mb=500.0,
            payload_generation_rate_mbps=2.0,
            downlink_rate_mbps=2.0,
        ),
    }

    plan, profiles = run_forward_simulation(
        candidate_links={},
        user_overrides={},
        satellite_configs=sat_configs,
        conflict_structure=ConflictStructure(),
        asset_schedules={},
        scenario_start=t_start,
        scenario_end=t_end,
    )

    for sat_name, prof in profiles.items():
        assert len(prof.profile_points) >= 2
        # First point at scenario_start
        first_pt = prof.profile_points[0]
        assert first_pt.event_type == BufferEventType.SCENARIO_START
        assert first_pt.timestamp == t_start
        assert first_pt.level_mb == sat_configs[sat_name].initial_level_mb

        # Last point at scenario_end
        last_pt = prof.profile_points[-1]
        assert last_pt.event_type == BufferEventType.SCENARIO_END
        assert last_pt.timestamp == t_end
        assert last_pt.level_mb == prof.final_level_mb


def test_excluded_and_losing_links_retain_objective_score():
    """
    Regression test: Verifies that excluded, losing, or unselected links in a trade-off group
    retain their objective score computed against the pre-decision buffer snapshot, rather than
    receiving score=0.00 due to a winning sibling link draining the satellite buffer first.
    """
    t_start = datetime(2026, 8, 18, 10, 0, 0, tzinfo=timezone.utc)
    t_end = datetime(2026, 8, 18, 10, 10, 0, tzinfo=timezone.utc)

    sat_configs = {
        "Sat-1": SatelliteBufferConfig(
            satellite_name="Sat-1",
            capacity_mb=1000.0,
            initial_level_mb=500.0,
            payload_generation_rate_mbps=0.0,
            downlink_rate_mbps=1.0,
        )
    }

    # Two mutually exclusive passes for the same satellite (Sat-1 to GS-1 vs Sat-1 to GS-2)
    l1 = LinkBlock(
        link_id="L1_Sat1_GS1",
        overpass_id="op1",
        satellite_name="Sat-1",
        groundstation_name="GS-1",
        start_time=t_start,
        end_time=t_end,
        duration_seconds=600.0,
        max_elevation_deg=50.0,
        estimated_data_capacity_mb=600.0,
    )
    l2 = LinkBlock(
        link_id="L2_Sat1_GS2",
        overpass_id="op2",
        satellite_name="Sat-1",
        groundstation_name="GS-2",
        start_time=t_start,
        end_time=t_end,
        duration_seconds=600.0,
        max_elevation_deg=40.0,
        estimated_data_capacity_mb=600.0,
    )

    candidate_links = {"L1_Sat1_GS1": l1, "L2_Sat1_GS2": l2}
    conflict_struct = build_conflict_structure([l1, l2])

    # Case A: Auto solver (one wins and drains buffer, one loses)
    plan_auto, _ = run_forward_simulation(
        candidate_links=candidate_links,
        user_overrides={},
        satellite_configs=sat_configs,
        conflict_structure=conflict_struct,
        asset_schedules={},
        scenario_start=t_start,
        scenario_end=t_end,
    )

    # Both links should have the exact same objective score based on 500 MB buffer
    expected_score = plan_auto["L1_Sat1_GS1"].score
    assert expected_score > 0.0
    assert plan_auto["L2_Sat1_GS2"].score == expected_score
    assert plan_auto["L1_Sat1_GS1"].is_scheduled != plan_auto["L2_Sat1_GS2"].is_scheduled

    # Case B: User manually excludes the competing link L2
    plan_excluded, _ = run_forward_simulation(
        candidate_links=candidate_links,
        user_overrides={"L2_Sat1_GS2": OverrideState.EXCLUDED},
        satellite_configs=sat_configs,
        conflict_structure=conflict_struct,
        asset_schedules={},
        scenario_start=t_start,
        scenario_end=t_end,
    )

    assert plan_excluded["L1_Sat1_GS1"].is_scheduled is True
    assert plan_excluded["L2_Sat1_GS2"].is_scheduled is False
    assert plan_excluded["L2_Sat1_GS2"].score == expected_score

    # Case C: User manually pins L2 (inverting selection)
    plan_pinned, _ = run_forward_simulation(
        candidate_links=candidate_links,
        user_overrides={"L2_Sat1_GS2": OverrideState.PINNED},
        satellite_configs=sat_configs,
        conflict_structure=conflict_struct,
        asset_schedules={},
        scenario_start=t_start,
        scenario_end=t_end,
    )

    assert plan_pinned["L2_Sat1_GS2"].is_scheduled is True
    assert plan_pinned["L1_Sat1_GS1"].is_scheduled is False
    assert plan_pinned["L1_Sat1_GS1"].score == expected_score
    assert plan_pinned["L2_Sat1_GS2"].score == expected_score


# =====================================================================
# Data balance (regression: links of one group must not offload data twice)
# =====================================================================

def _balance_link(link_id, sat, gs, start_s, end_s, t0):
    return LinkBlock(
        link_id=link_id,
        satellite_name=sat,
        groundstation_name=gs,
        start_time=t0 + timedelta(seconds=start_s),
        end_time=t0 + timedelta(seconds=end_s),
        duration_seconds=float(end_s - start_s),
        estimated_data_capacity_mb=(end_s - start_s) * 10.0,
    )


def _balance_payload(sat, start_s, end_s, t0):
    return Activity(
        uuid=uuid.uuid4(),
        schedule_name=sat,
        status=1,
        start_event=ScheduleEventModel(uuid=uuid.uuid4(), id="S", name="Payload", timestamp=t0 + timedelta(seconds=start_s), schedule_1=sat),
        end_event=ScheduleEventModel(uuid=uuid.uuid4(), id="E", name="Payload End", timestamp=t0 + timedelta(seconds=end_s), schedule_1=sat),
        name="Payload",
    )


def _assert_balanced(profiles, configs):
    for sat, prof in profiles.items():
        inflow = configs[sat].initial_level_mb + prof.total_generated_mb
        outflow = prof.total_downlinked_mb + prof.total_lost_mb + prof.final_level_mb
        assert inflow == pytest.approx(outflow, abs=0.05)


@pytest.mark.parametrize("with_payload", [False, True])
def test_two_links_of_one_satellite_in_one_group_do_not_double_count(with_payload):
    """
    A (Sat-1) conflicts with B (Sat-2), and B conflicts with C (Sat-1). A and C are both
    scheduled within the same group. C may only offload what A left on board, plus what
    a payload activity between the two links generated.
    """
    t0 = datetime(2026, 8, 18, 10, 0, 0, tzinfo=timezone.utc)
    links = [
        _balance_link("A", "Sat-1", "GS-1", 0, 300, t0),
        _balance_link("B", "Sat-2", "GS-1", 290, 410, t0),
        _balance_link("C", "Sat-1", "GS-1", 400, 700, t0),
    ]
    configs = {
        "Sat-1": SatelliteBufferConfig("Sat-1", 5000.0, 3000.0, 4.0, 10.0),
        "Sat-2": SatelliteBufferConfig("Sat-2", 5000.0, 100.0, 4.0, 10.0),
    }
    schedules = {"Sat-1": [_balance_payload("Sat-1", 310, 390, t0)]} if with_payload else {}
    generated = 320.0 if with_payload else 0.0

    structure = build_conflict_structure(links)
    assert len(structure.trade_off_groups) == 1

    plan, profiles = ForwardSimulationScheduler().solve(
        candidate_links={l.link_id: l for l in links},
        user_overrides={},
        satellite_configs=configs,
        conflict_structure=structure,
        asset_schedules=schedules,
        scoring_rule=ThroughputScoringRule(),
        scenario_start=t0,
        scenario_end=t0 + timedelta(hours=1),
    )

    assert plan["A"].is_scheduled and plan["C"].is_scheduled and not plan["B"].is_scheduled
    assert plan["A"].useful_data_offloaded_mb == 3000.0
    assert plan["C"].useful_data_offloaded_mb == generated
    # Scores still use the level at the start of the group.
    assert plan["A"].score == plan["C"].score == 3000.0
    assert profiles["Sat-1"].total_downlinked_mb == 3000.0 + generated
    assert profiles["Sat-1"].final_level_mb == 0.0
    _assert_balanced(profiles, configs)


def test_data_balance_holds_for_random_scenarios():
    """initial + generated == downlinked + lost + final, whatever the scenario looks like."""
    t0 = datetime(2026, 8, 18, 0, 0, 0, tzinfo=timezone.utc)
    rng = random.Random(7)
    for _ in range(50):
        links = []
        for i in range(25):
            start = rng.randrange(0, 20_000)
            links.append(_balance_link(f"L{i}", f"Sat-{rng.randint(1, 3)}", f"GS-{rng.randint(1, 3)}", start, start + rng.randrange(60, 900), t0))
        configs = {
            f"Sat-{n}": SatelliteBufferConfig(f"Sat-{n}", 5000.0, rng.uniform(0, 5000), 4.0, 10.0)
            for n in (1, 2, 3)
        }
        schedules = {}
        for sat in configs:
            starts = [rng.randrange(0, 20_000) for _ in range(6)]
            schedules[sat] = [_balance_payload(sat, s, s + rng.randrange(60, 900), t0) for s in starts]

        _, profiles = ForwardSimulationScheduler().solve(
            candidate_links={l.link_id: l for l in links},
            user_overrides={},
            satellite_configs=configs,
            conflict_structure=build_conflict_structure(links),
            asset_schedules=schedules,
            scenario_start=t0,
            scenario_end=t0 + timedelta(hours=6),
        )
        _assert_balanced(profiles, configs)


def test_committed_scope_downlinks_drain_the_buffer_instead_of_filling_it():
    """
    Replanning a window whose downlinks are already in SatOS: the committed downlink must
    not generate payload data, and it leaves less data for a later link.
    """
    t0 = datetime(2026, 8, 18, 10, 0, 0, tzinfo=timezone.utc)
    committed = _balance_payload("Sat-1", 100, 200, t0)
    committed.initiator = "SCOPE_auto-scheduled"
    payload = _balance_payload("Sat-1", 300, 400, t0)
    payload.initiator = "PL Mission Planner"
    link = _balance_link("L", "Sat-1", "GS-1", 500, 800, t0)
    configs = {"Sat-1": SatelliteBufferConfig("Sat-1", 5000.0, 1500.0, 4.0, 10.0)}

    plan, profiles = ForwardSimulationScheduler().solve(
        candidate_links={"L": link},
        user_overrides={},
        satellite_configs=configs,
        conflict_structure=build_conflict_structure([link]),
        asset_schedules={"Sat-1": [committed, payload]},
        scenario_start=t0,
        scenario_end=t0 + timedelta(hours=1),
    )

    profile = profiles["Sat-1"]
    assert profile.total_generated_mb == 400.0  # payload only
    assert plan["L"].incoming_buffer_mb == 900.0  # 1500 - 100 s * 10 MB/s + 400
    assert plan["L"].useful_data_offloaded_mb == 900.0
    assert profile.total_downlinked_mb == 1900.0
    assert [p.event_type for p in profile.profile_points if p.associated_id == str(committed.uuid)] == [
        BufferEventType.DOWNLINK_START, BufferEventType.DOWNLINK_END,
    ]
    _assert_balanced(profiles, configs)


@pytest.mark.parametrize("override, user", [(None, None), (OverrideState.PINNED, "Jo"), (OverrideState.PINNED, None)])
def test_activities_created_by_scope_are_recognised_as_downlinks(override, user):
    from app.repositories import AssetRepository

    link = _balance_link("L", "Sat-1", "GS-1", 0, 300, datetime(2026, 8, 18, tzinfo=timezone.utc))
    pair = AssetRepository.create_activity_pair_from_link_block(link, override_state=override, user=user)
    assert all(activity.is_scope_downlink for activity in pair)


@pytest.mark.parametrize("reverse_group", [False, True])
def test_equal_scores_are_resolved_in_favour_of_the_earlier_link(reverse_group):
    """With empty storage all scores are zero. The result must not depend on the group order."""
    t0 = datetime(2026, 8, 18, 10, 0, 0, tzinfo=timezone.utc)
    links = [
        _balance_link("L_B_early", "Sat-1", "GS-1", 0, 300, t0),
        _balance_link("L_A_late", "Sat-2", "GS-1", 100, 400, t0),
    ]
    configs = {
        sat: SatelliteBufferConfig(
            satellite_name=sat,
            capacity_mb=1000.0,
            initial_level_mb=0.0,
            payload_generation_rate_mbps=1.0,
            downlink_rate_mbps=1.0,
        )
        for sat in ("Sat-1", "Sat-2")
    }
    structure = build_conflict_structure(links)
    for group in structure.trade_off_groups.values():
        group.link_ids.sort(reverse=reverse_group)

    plan, _ = run_forward_simulation(
        candidate_links={link.link_id: link for link in links},
        user_overrides={},
        satellite_configs=configs,
        conflict_structure=structure,
        asset_schedules={},
        scenario_start=t0,
        scenario_end=t0 + timedelta(seconds=600),
    )

    assert plan["L_B_early"].is_scheduled is True
    assert plan["L_A_late"].is_scheduled is False
