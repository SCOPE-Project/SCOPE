"""Exact reference solution for the communication scheduling problem (MILP).

The model follows the forward simulation: links are taken completely or not at all,
overlapping links must not share a satellite or ground station, storage is finite, and a
link can only offload data that is on board. The solver returns the link selection only.
Storage levels and totals are then computed by the same ForwardSimulationScheduler that
evaluates the heuristic, so both are measured identically.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Literal

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csr_matrix

from core.models.scheduling import OverrideState
from core.scheduling.forward_simulator import ForwardSimulationScheduler
from core.scheduling.strategy import BaseScheduler, ThroughputScoringRule

Objective = Literal["min_loss", "max_downlink"]

# Slack in MB when the first objective is fixed for the second solver stage.
_STAGE_SLACK_MB = 1e-3
_MIN_USEFUL_MB = 0.01


class OptimalScheduler(BaseScheduler):
    """
    min_loss:      least data loss; among those plans, the most downlinked data.
    max_downlink:  most downlinked data; among those plans, the least data loss.
    """

    def __init__(self, objective: Objective = "min_loss", time_limit_seconds: float = 300.0):
        if objective not in ("min_loss", "max_downlink"):
            raise ValueError(f"Unknown objective '{objective}'.")
        self.objective = objective
        self.time_limit_seconds = time_limit_seconds

    def solve(
        self,
        candidate_links,
        user_overrides,
        satellite_configs,
        conflict_structure,
        asset_schedules,
        scoring_rule=None,
        scenario_start=None,
        scenario_end=None,
    ):
        selected = self._select_links(
            candidate_links, user_overrides, satellite_configs, conflict_structure,
            asset_schedules, scenario_start, scenario_end,
        )
        fixed = {
            link_id: OverrideState.PINNED if link_id in selected else OverrideState.EXCLUDED
            for link_id in conflict_structure.adjacency_list
        }
        plan, profiles = ForwardSimulationScheduler().solve(
            candidate_links=candidate_links,
            user_overrides=fixed,
            satellite_configs=satellite_configs,
            conflict_structure=conflict_structure,
            asset_schedules=asset_schedules,
            scoring_rule=scoring_rule or ThroughputScoringRule(),
            scenario_start=scenario_start,
            scenario_end=scenario_end,
        )
        # The overrides above only fix the selection; restore what the operator really set.
        for link_id in fixed:
            status = plan[link_id]
            plan[link_id] = replace(
                status,
                override_state=user_overrides.get(link_id, OverrideState.AUTO),
                rejection_reason=None if status.is_scheduled else "Not part of the optimal selection",
            )
        return plan, profiles

    def _select_links(
        self, candidate_links, user_overrides, satellite_configs, conflict_structure,
        asset_schedules, scenario_start, scenario_end,
    ) -> set[str]:
        link_ids = sorted(conflict_structure.adjacency_list)
        if not link_ids:
            return set()

        # Per satellite: (start, order, kind, volume in MB or link id), as in the simulation.
        events = {sat: [] for sat in satellite_configs}
        for sat, config in satellite_configs.items():
            for activity in asset_schedules.get(sat, []):
                start = getattr(activity.start_event, "timestamp", None)
                end = getattr(activity.end_event, "timestamp", None)
                if start is None or end is None or start >= scenario_end or end <= scenario_start:
                    continue
                start, end = max(start, scenario_start), min(end, scenario_end)
                seconds = max(0.0, (end - start).total_seconds())
                if activity.is_scope_downlink:
                    events[sat].append((start, 0, "committed", seconds * config.downlink_rate_mbps))
                else:
                    events[sat].append((start, 0, "payload", seconds * config.payload_generation_rate_mbps))
        for link_id in link_ids:
            link = candidate_links[link_id]
            events[link.satellite_name].append((link.start_time, 1, "link", link_id))

        # Variables: x (link selected), d (MB offloaded per link), then two per event: the
        # storage level afterwards and the loss (for committed downlinks: the offloaded MB).
        n = len(link_ids)
        index = {link_id: i for i, link_id in enumerate(link_ids)}
        event_count = sum(len(sat_events) for sat_events in events.values())
        size = 2 * n + 2 * event_count
        lower, upper = np.zeros(size), np.full(size, np.inf)
        upper[:n] = 1.0
        for link_id, state in user_overrides.items():
            if link_id in index and state == OverrideState.PINNED:
                lower[index[link_id]] = 1.0
            elif link_id in index and state == OverrideState.EXCLUDED:
                upper[index[link_id]] = 0.0

        rows, columns, values, row_lower, row_upper = [], [], [], [], []

        def add_row(terms: list[tuple[int, float]], low: float, high: float) -> None:
            for column, value in terms:
                rows.append(len(row_lower))
                columns.append(column)
                values.append(value)
            row_lower.append(low)
            row_upper.append(high)

        for link_id, conflicts in conflict_structure.adjacency_list.items():
            for other_id in conflicts:
                if link_id < other_id:
                    add_row([(index[link_id], 1.0), (index[other_id], 1.0)], -np.inf, 1.0)

        loss_columns, committed_columns = [], []
        column = 2 * n
        for sat, sat_events in events.items():
            config = satellite_configs[sat]
            previous = None  # column of the storage level before the event
            for _, _, kind, value in sorted(sat_events, key=lambda e: (e[0], e[1])):
                level, loss = column, column + 1
                column += 2
                upper[level] = config.capacity_mb
                before = [] if previous is None else [(previous, -1.0)]
                initial = config.initial_level_mb if previous is None else 0.0
                if kind == "payload":
                    # level = level_before + generated - loss
                    loss_columns.append(loss)
                    add_row([(level, 1.0), (loss, 1.0), *before], initial + value, initial + value)
                elif kind == "committed":
                    # level = level_before - offloaded
                    committed_columns.append(loss)
                    upper[loss] = value
                    add_row([(level, 1.0), (loss, 1.0), *before], initial, initial)
                else:
                    # level = level_before - d, and level >= 0 limits d to the data on board
                    upper[loss] = 0.0
                    offload = n + index[value]
                    link = candidate_links[value]
                    link_capacity = link.estimated_data_capacity_mb or link.duration_seconds * config.downlink_rate_mbps
                    add_row([(level, 1.0), (offload, 1.0), *before], initial, initial)
                    add_row([(offload, 1.0), (index[value], -link_capacity)], -np.inf, 0.0)
                previous = level

        total_loss, negative_downlink = np.zeros(size), np.zeros(size)
        total_loss[loss_columns] = 1.0
        negative_downlink[n:2 * n] = -1.0
        negative_downlink[committed_columns] = -1.0
        first, second = (
            (total_loss, negative_downlink)
            if self.objective == "min_loss"
            else (negative_downlink, total_loss)
        )

        integrality = np.zeros(size)
        integrality[:n] = 1
        constraints = [LinearConstraint(
            csr_matrix((values, (rows, columns)), shape=(len(row_lower), size)), row_lower, row_upper,
        )]
        bounds = Bounds(lower, upper)

        best = self._run(first, integrality, bounds, constraints)
        constraints.append(LinearConstraint(
            csr_matrix(first), -np.inf, float(first @ best) + _STAGE_SLACK_MB,
        ))
        solution = self._run(second, integrality, bounds, constraints)

        return {
            link_id for link_id, i in index.items()
            if solution[i] > 0.5
            and (solution[n + i] > _MIN_USEFUL_MB or user_overrides.get(link_id) == OverrideState.PINNED)
        }

    def _run(self, cost, integrality, bounds, constraints):
        result = milp(
            cost, integrality=integrality, bounds=bounds, constraints=constraints,
            options={"time_limit": self.time_limit_seconds, "mip_rel_gap": 0.0},
        )
        if result.status != 0:
            # Never report an unproven solution as the optimum.
            raise RuntimeError(f"No proven optimum found: {result.message}")
        return result.x
