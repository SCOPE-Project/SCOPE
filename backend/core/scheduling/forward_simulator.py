import heapq
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple, Union
from collections import defaultdict
from itertools import count

from core.models.scheduling import (
    LinkBlock,
    OverrideState,
    TradeOffGroup,
    ConflictStructure,
    SatelliteBufferConfig,
    BufferEventType,
    BufferProfilePoint,
    BufferOverflowEvent,
    SatelliteBufferProfile,
    ScheduledLinkStatus,
)
from core.scheduling.strategy import BaseScoringRule, BaseScheduler, BufferUrgencyScoringRule, get_scoring_rule
from core.models.activities import Activity


@dataclass
class _PayloadSimEvent:
    start_time: datetime
    end_time: datetime
    satellite_name: str
    activity: Activity


@dataclass
class _CommittedDownlinkSimEvent:
    """Downlink that an earlier SCOPE run already committed to SatOS."""
    start_time: datetime
    end_time: datetime
    satellite_name: str
    activity: Activity


@dataclass
class _TradeoffGroupSimEvent:
    start_time: datetime
    end_time: datetime
    tradeoff_id: str
    group: TradeOffGroup


@dataclass
class _DownlinkSimEvent:
    """Execution of one selected link, queued when its trade-off group is resolved."""
    start_time: datetime
    end_time: datetime
    tradeoff_id: str
    link: LinkBlock
    score: float
    override_state: OverrideState


_SimEvent = Union[
    _PayloadSimEvent,
    _CommittedDownlinkSimEvent,
    _TradeoffGroupSimEvent,
    _DownlinkSimEvent,
]

# Processing order of events that start at the same instant: baseline activities first,
# then the trade-off decision, then the downlinks that decision selected.
_EVENT_PRIORITY = {
    _PayloadSimEvent: 0,
    _CommittedDownlinkSimEvent: 0,
    _TradeoffGroupSimEvent: 1,
    _DownlinkSimEvent: 2,
}


def _ensure_utc(dt: datetime) -> datetime:
    """Helper to ensure all datetimes are UTC aware."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ForwardSimulationScheduler(BaseScheduler):
    """
    Multi-Pass Dynamic Greedy Forward Simulation Scheduler.
    Steps chronologically through scenario events, updating satellite buffer state D(t),
    evaluating payload inflows and downlink offloads, and applying scoring rules.

    All links of a trade-off group are scored and selected against the buffer level at
    the start of the group, so a score does not depend on which sibling link wins. The
    selected links are then executed one by one at their own start time. Each link can
    therefore only offload data that is really on board at that moment, and for every
    satellite: initial + generated == downlinked + lost + final.

    Baseline activities on a satellite generate payload data, except downlinks committed
    by an earlier SCOPE run. Those offload data and count towards the downlinked total.
    """

    def solve(
        self,
        candidate_links: Dict[str, LinkBlock],
        user_overrides: Dict[str, OverrideState],
        satellite_configs: Dict[str, SatelliteBufferConfig],
        conflict_structure: ConflictStructure,
        asset_schedules: Dict[str, List[Activity]],
        scoring_rule: Optional[BaseScoringRule] = None,
        scenario_start: Optional[datetime] = None,
        scenario_end: Optional[datetime] = None,
    ) -> Tuple[Dict[str, ScheduledLinkStatus], Dict[str, SatelliteBufferProfile]]:
        if scoring_rule is None:
            scoring_rule = BufferUrgencyScoringRule()

        # 1. Validate Scenario Time Horizon Bounds [T_start, T_end]
        if scenario_start is None or scenario_end is None:
            raise ValueError(
                "Forward simulation requires explicit scenario_start and scenario_end boundaries. "
                "No fallback horizon expansion is permitted."
            )

        scenario_start = _ensure_utc(scenario_start)
        scenario_end = _ensure_utc(scenario_end)

        if scenario_end <= scenario_start:
            raise ValueError(
                f"scenario_end ({scenario_end.isoformat()}) must be strictly after scenario_start ({scenario_start.isoformat()})."
            )


        # 2. Initialize State Tracking for Satellites
        current_buffer: Dict[str, float] = {
            sat: cfg.initial_level_mb for sat, cfg in satellite_configs.items()
        }
        peak_buffer: Dict[str, float] = {
            sat: cfg.initial_level_mb for sat, cfg in satellite_configs.items()
        }
        total_generated: Dict[str, float] = defaultdict(float)
        total_downlinked: Dict[str, float] = defaultdict(float)
        total_lost: Dict[str, float] = defaultdict(float)

        profile_points: Dict[str, List[BufferProfilePoint]] = defaultdict(list)
        overflow_events: Dict[str, List[BufferOverflowEvent]] = defaultdict(list)

        # Record scenario start points
        for sat, config in satellite_configs.items():
            init_pct = (config.initial_level_mb / config.capacity_mb * 100.0) if config.capacity_mb > 0 else 0.0
            profile_points[sat].append(
                BufferProfilePoint(
                    timestamp=scenario_start,
                    level_mb=config.initial_level_mb,
                    percentage=round(init_pct, 2),
                    event_type=BufferEventType.SCENARIO_START,
                )
            )

        # 3. Build Unified Chronological Event Queue within Scenario Horizon
        events: List[_SimEvent] = []

        # Filter and add SatOS baseline activities overlapping [scenario_start, scenario_end]
        for sat_name, activities in asset_schedules.items():
            if sat_name in satellite_configs:
                for act in activities:
                    if not act.start_event or getattr(act.start_event, "timestamp", None) is None:
                        continue
                    if not act.end_event or getattr(act.end_event, "timestamp", None) is None:
                        continue
                    act_start = _ensure_utc(act.start_event.timestamp)
                    act_end = _ensure_utc(act.end_event.timestamp)

                    # Only ingest activities that overlap with the scenario time horizon
                    if act_start < scenario_end and act_end > scenario_start:
                        # Clamp activity interval to scenario boundaries
                        clamped_start = max(act_start, scenario_start)
                        clamped_end = min(act_end, scenario_end)
                        event_type = (
                            _CommittedDownlinkSimEvent if act.is_scope_downlink else _PayloadSimEvent
                        )
                        events.append(
                            event_type(
                                start_time=clamped_start,
                                end_time=clamped_end,
                                satellite_name=sat_name,
                                activity=act,
                            )
                        )

        # Add Trade-Off Groups
        for tradeoff_id, group in conflict_structure.trade_off_groups.items():
            events.append(
                _TradeoffGroupSimEvent(
                    start_time=group.start_time,
                    end_time=group.end_time,
                    tradeoff_id=tradeoff_id,
                    group=group,
                )
            )

        # Chronological queue. Selected links are pushed while the simulation runs.
        sequence = count()
        event_queue: List[Tuple[datetime, int, int, _SimEvent]] = []

        def _push(sim_event: _SimEvent) -> None:
            heapq.heappush(
                event_queue,
                (
                    _ensure_utc(sim_event.start_time),
                    _EVENT_PRIORITY[type(sim_event)],
                    next(sequence),
                    sim_event,
                ),
            )

        for sim_event in events:
            _push(sim_event)

        # 4. Output Plan Maps
        current_plan: Dict[str, ScheduledLinkStatus] = {}

        # Initialize unavailable or ineligible links in current_plan immediately
        for lid, link in candidate_links.items():
            if not link.is_available or not link.is_eligible:
                init_buf = satellite_configs[link.satellite_name].initial_level_mb if link.satellite_name in satellite_configs else 0.0
                current_plan[lid] = ScheduledLinkStatus(
                    link=link,
                    is_scheduled=False,
                    override_state=user_overrides.get(lid, OverrideState.AUTO),
                    tradeoff_id=None,
                    score=0.0,
                    useful_data_offloaded_mb=0.0,
                    incoming_buffer_mb=round(init_buf, 2),
                    potential_data_downlink_mb=0.0,
                    rejection_reason=link.ineligibility_reason or "Unavailable link",
                )

        # 5. Simulation Execution Loop
        while event_queue:
            event = heapq.heappop(event_queue)[-1]
            if isinstance(event, _PayloadSimEvent):
                sat_name = event.satellite_name
                config = satellite_configs[sat_name]
                act = event.activity
                start_t = event.start_time
                end_t = event.end_time

                duration_sec = max(0.0, (end_t - start_t).total_seconds())
                gen_data = duration_sec * config.payload_generation_rate_mbps
                total_generated[sat_name] += gen_data

                # Record start point
                curr_pct = (current_buffer[sat_name] / config.capacity_mb * 100.0) if config.capacity_mb > 0 else 0.0
                profile_points[sat_name].append(
                    BufferProfilePoint(
                        timestamp=start_t,
                        level_mb=round(current_buffer[sat_name], 2),
                        percentage=round(curr_pct, 2),
                        event_type=BufferEventType.PAYLOAD_START,
                        associated_id=str(act.uuid),
                    )
                )

                new_level = current_buffer[sat_name] + gen_data
                if new_level > config.capacity_mb:
                    lost_data = new_level - config.capacity_mb
                    total_lost[sat_name] += lost_data
                    current_buffer[sat_name] = config.capacity_mb
                    overflow_events[sat_name].append(
                        BufferOverflowEvent(
                            start_time=start_t,
                            end_time=end_t,
                            lost_data_mb=round(lost_data, 2),
                            satellite_name=sat_name,
                        )
                    )
                else:
                    current_buffer[sat_name] = new_level

                peak_buffer[sat_name] = max(peak_buffer[sat_name], current_buffer[sat_name])
                end_pct = (current_buffer[sat_name] / config.capacity_mb * 100.0) if config.capacity_mb > 0 else 0.0
                profile_points[sat_name].append(
                    BufferProfilePoint(
                        timestamp=end_t,
                        level_mb=round(current_buffer[sat_name], 2),
                        percentage=round(end_pct, 2),
                        event_type=BufferEventType.PAYLOAD_END,
                        associated_id=str(act.uuid),
                    )
                )

            elif isinstance(event, _CommittedDownlinkSimEvent):
                sat_name = event.satellite_name
                config = satellite_configs[sat_name]
                level_before = current_buffer[sat_name]
                duration_sec = max(0.0, (event.end_time - event.start_time).total_seconds())
                offload = min(level_before, duration_sec * config.downlink_rate_mbps)
                current_buffer[sat_name] = level_before - offload
                total_downlinked[sat_name] += offload

                for timestamp, level, event_type in (
                    (event.start_time, level_before, BufferEventType.DOWNLINK_START),
                    (event.end_time, current_buffer[sat_name], BufferEventType.DOWNLINK_END),
                ):
                    profile_points[sat_name].append(
                        BufferProfilePoint(
                            timestamp=timestamp,
                            level_mb=round(level, 2),
                            percentage=round(level / config.capacity_mb * 100.0, 2),
                            event_type=event_type,
                            associated_id=str(event.activity.uuid),
                        )
                    )

            elif isinstance(event, _DownlinkSimEvent):
                link = event.link
                lid = link.link_id
                sat_name = link.satellite_name
                config = satellite_configs[sat_name]

                # Offload what is on board now, not what was on board when the group started.
                incoming_buf = current_buffer[sat_name]
                _, useful_offload = scoring_rule.compute_score(link, incoming_buf, config)
                useful_offload = min(useful_offload, incoming_buf)
                total_downlinked[sat_name] += useful_offload

                start_pct = (incoming_buf / config.capacity_mb * 100.0) if config.capacity_mb > 0 else 0.0
                profile_points[sat_name].append(
                    BufferProfilePoint(
                        timestamp=link.start_time,
                        level_mb=round(incoming_buf, 2),
                        percentage=round(start_pct, 2),
                        event_type=BufferEventType.DOWNLINK_START,
                        associated_id=lid,
                    )
                )

                current_buffer[sat_name] = incoming_buf - useful_offload
                end_pct = (current_buffer[sat_name] / config.capacity_mb * 100.0) if config.capacity_mb > 0 else 0.0
                profile_points[sat_name].append(
                    BufferProfilePoint(
                        timestamp=link.end_time,
                        level_mb=round(current_buffer[sat_name], 2),
                        percentage=round(end_pct, 2),
                        event_type=BufferEventType.DOWNLINK_END,
                        associated_id=lid,
                    )
                )

                current_plan[lid] = ScheduledLinkStatus(
                    link=link,
                    is_scheduled=True,
                    override_state=event.override_state,
                    tradeoff_id=event.tradeoff_id,
                    score=round(event.score, 2),
                    useful_data_offloaded_mb=round(useful_offload, 2),
                    incoming_buffer_mb=round(incoming_buf, 2),
                    potential_data_downlink_mb=round(useful_offload, 2),
                    rejection_reason=None,
                )

            elif isinstance(event, _TradeoffGroupSimEvent):
                tradeoff_id = event.tradeoff_id
                group: TradeOffGroup = event.group
                group_link_ids = group.link_ids
                # Fixed order, because the group order comes from a set and changes between runs.
                # The score sort below is stable, so among equal scores the earlier link wins.
                group_links = sorted(
                    (candidate_links[lid] for lid in group_link_ids if lid in candidate_links),
                    key=lambda l: (_ensure_utc(l.start_time), l.link_id),
                )

                if not group_links:
                    continue

                # 1. Compute objective scores and potential useful data offload for ALL links in group
                # against the pre-decision buffer snapshot entering this trade-off window.
                group_evaluations: Dict[str, Tuple[float, float, float]] = {}
                for l in group_links:
                    sat_name = l.satellite_name
                    config = satellite_configs[sat_name]
                    curr_buf = current_buffer[sat_name]
                    score, useful_offload = scoring_rule.compute_score(l, curr_buf, config)
                    group_evaluations[l.link_id] = (score, useful_offload, curr_buf)

                # 2. Resolve scheduled links
                pinned_links = [l for l in group_links if user_overrides.get(l.link_id) == OverrideState.PINNED]
                excluded_link_ids = {l.link_id for l in group_links if user_overrides.get(l.link_id) == OverrideState.EXCLUDED}

                scheduled_link_ids: Set[str] = set()

                # Schedule PINNED links (honoring mutual exclusion if multiple pinned links conflict)
                for p_link in pinned_links:
                    pid = p_link.link_id
                    conflicts = conflict_structure.adjacency_list.get(pid, set())
                    if not any(conflict_id in scheduled_link_ids for conflict_id in conflicts):
                        scheduled_link_ids.add(pid)

                # For AUTO links, sort unassigned links by pre-computed objective score descending
                unassigned_links = [
                    l for l in group_links 
                    if l.link_id not in scheduled_link_ids and l.link_id not in excluded_link_ids
                ]

                sorted_unassigned = sorted(
                    unassigned_links,
                    key=lambda l: group_evaluations[l.link_id][0],
                    reverse=True
                )

                # Greedily allocate non-conflicting links
                for candidate in sorted_unassigned:
                    cid = candidate.link_id
                    conflicts = conflict_structure.adjacency_list.get(cid, set())

                    if not any(conflict_id in scheduled_link_ids for conflict_id in conflicts):
                        scheduled_link_ids.add(cid)

                # 3. Queue winners for chronological execution, record losers immediately
                for l in group_links:
                    lid = l.link_id
                    override = user_overrides.get(lid, OverrideState.AUTO)
                    score_val, useful_offload, incoming_buf = group_evaluations[lid]

                    if lid in scheduled_link_ids:
                        # The buffer is drained when the link itself is reached, so that
                        # earlier links and payload activities of the same satellite count.
                        _push(
                            _DownlinkSimEvent(
                                start_time=_ensure_utc(l.start_time),
                                end_time=_ensure_utc(l.end_time),
                                tradeoff_id=tradeoff_id,
                                link=l,
                                score=score_val,
                                override_state=override,
                            )
                        )
                    else:
                        if override == OverrideState.EXCLUDED:
                            reason = "Excluded by operator"
                        elif any(user_overrides.get(cid) == OverrideState.PINNED for cid in conflict_structure.adjacency_list.get(lid, set())):
                            reason = "Conflicts with an operator-pinned link"
                        else:
                            reason = "Lost trade-off to higher-scoring candidate"

                        current_plan[lid] = ScheduledLinkStatus(
                            link=l,
                            is_scheduled=False,
                            override_state=override,
                            tradeoff_id=tradeoff_id,
                            score=round(score_val, 2),
                            useful_data_offloaded_mb=0.0,
                            incoming_buffer_mb=round(incoming_buf, 2),
                            potential_data_downlink_mb=round(useful_offload, 2),
                            rejection_reason=reason,
                        )

        # 6. Assemble Satellite Profiles
        # Record scenario end points
        for sat, config in satellite_configs.items():
            final_pct = (current_buffer[sat] / config.capacity_mb * 100.0) if config.capacity_mb > 0 else 0.0
            profile_points[sat].append(
                BufferProfilePoint(
                    timestamp=scenario_end,
                    level_mb=round(current_buffer[sat], 2),
                    percentage=round(final_pct, 2),
                    event_type=BufferEventType.SCENARIO_END,
                )
            )

        satellite_buffer_profiles: Dict[str, SatelliteBufferProfile] = {}
        for sat, config in satellite_configs.items():
            pts = sorted(profile_points[sat], key=lambda p: p.timestamp)
            satellite_buffer_profiles[sat] = SatelliteBufferProfile(
                satellite_name=sat,
                capacity_mb=config.capacity_mb,
                profile_points=pts,
                overflow_events=overflow_events[sat],
                total_generated_mb=round(total_generated[sat], 2),
                total_downlinked_mb=round(total_downlinked[sat], 2),
                total_lost_mb=round(total_lost[sat], 2),
                final_level_mb=round(current_buffer[sat], 2),
                peak_level_mb=round(peak_buffer[sat], 2),
            )

        return current_plan, satellite_buffer_profiles


# Convenience function delegating to ForwardSimulationScheduler
def run_forward_simulation(
    candidate_links: Dict[str, LinkBlock],
    user_overrides: Dict[str, OverrideState],
    satellite_configs: Dict[str, SatelliteBufferConfig],
    conflict_structure: ConflictStructure,
    asset_schedules: Dict[str, List[Activity]],
    scoring_rule: Optional[BaseScoringRule] = None,
    urgency_alpha: float = 2.0,
    scoring_strategy: str = "buffer_overflow_avoidance",
    scenario_start: Optional[datetime] = None,
    scenario_end: Optional[datetime] = None,
) -> Tuple[Dict[str, ScheduledLinkStatus], Dict[str, SatelliteBufferProfile]]:
    if scoring_rule is None:
        scoring_rule = get_scoring_rule(scoring_strategy, urgency_alpha=urgency_alpha)
    scheduler = ForwardSimulationScheduler()
    return scheduler.solve(
        candidate_links=candidate_links,
        user_overrides=user_overrides,
        satellite_configs=satellite_configs,
        conflict_structure=conflict_structure,
        asset_schedules=asset_schedules,
        scoring_rule=scoring_rule,
        scenario_start=scenario_start,
        scenario_end=scenario_end,
    )
