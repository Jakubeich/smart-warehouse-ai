"""Learned candidate ranking for dispatch, charging and joint grid movement."""

import hashlib
import json
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from heapq import heappop, heappush
from itertools import count
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
from numpy.typing import NDArray

from app.domain.grid import Grid, manhattan
from app.domain.models import (
    CellType,
    Point,
    Robot,
    SimulationState,
    TaskStatus,
    TransportTask,
)
from app.scheduling.assignment import INFEASIBLE, energy_needed, hungarian

Mode = Literal["task", "charge", "park", "idle", "move"]
KINDS = ("task", "charge", "park", "idle", "move")
# Dispatch and motion share the network. Feature slots beyond the common
# context are specific to their decision type.
FEATURE_VERSION = 1
FEATURE_COUNT = 44
DISPATCH_AGE_CAP = 400
MAX_DISPATCH_FLEET_CONTEXT = 20
MODEL_PATH = Path(__file__).with_name("fleet-policy.json")
REPORT_PATH = Path(__file__).with_name("fleet-evaluation.json")


@dataclass(frozen=True)
class Action:
    kind: Mode
    target: Point
    values: tuple[float, ...]
    task: TransportTask | None = None


class Policy(Protocol):
    id: str

    def scores(self, actions: Sequence[Action]) -> list[float]: ...


def weight_id(layers: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256(json.dumps(layers, separators=(",", ":")).encode()).hexdigest()
    return f"nn-{digest[:12]}"


class NeuralPolicy:
    """A multilayer perceptron that scores every candidate action.

    The score is the network output alone: no hand-written bonuses, penalties or
    rule overlays are added. Behaviour changes only by changing the weights.
    """

    def __init__(self, artifact: dict[str, Any]):
        if artifact["feature_version"] != FEATURE_VERSION:
            raise ValueError("Model neuronového řízení používá jinou verzi vstupů.")
        payload = artifact["layers"]
        if artifact["id"] != weight_id(payload):
            raise ValueError("Váhy neuronového řízení neodpovídají identifikátoru modelu.")
        self.feature_version = FEATURE_VERSION
        self.id = artifact["id"]
        self.artifact = artifact
        self.training = artifact["training"]
        self.layers: list[tuple[NDArray[np.float64], NDArray[np.float64]]] = []
        width = FEATURE_COUNT
        for layer in payload:
            weights = np.asarray(layer["weights"], dtype=np.float64)
            bias = np.asarray(layer["bias"], dtype=np.float64)
            if (
                weights.ndim != 2
                or weights.shape[0] != width
                or bias.shape != (weights.shape[1],)
                or not np.isfinite(weights).all()
                or not np.isfinite(bias).all()
            ):
                raise ValueError("Neplatné váhy neuronového řízení.")
            self.layers.append((weights, bias))
            width = weights.shape[1]
        if len(self.layers) < 2 or width != 1:
            raise ValueError("Neplatná architektura neuronového řízení.")

    @classmethod
    def from_layers(
        cls,
        layers: Sequence[tuple[NDArray[np.float64], NDArray[np.float64]]],
        training: dict[str, Any],
    ) -> "NeuralPolicy":
        payload = [{"weights": w.tolist(), "bias": b.tolist()} for w, b in layers]
        return cls(
            {
                "id": weight_id(payload),
                "feature_version": FEATURE_VERSION,
                "layers": payload,
                "training": training,
            }
        )

    def raw_scores(self, values: NDArray[np.float64]) -> NDArray[np.float64]:
        for weights, bias in self.layers[:-1]:
            values = np.maximum(values @ weights + bias, 0)
        weights, bias = self.layers[-1]
        result: NDArray[np.float64] = (values @ weights + bias).ravel()
        return result

    def scores(self, actions: Sequence[Action]) -> list[float]:
        values = np.asarray([a.values for a in actions], dtype=np.float64)
        scores: list[float] = self.raw_scores(values).tolist()
        return scores


@lru_cache(maxsize=1)
def load_policy() -> NeuralPolicy:
    try:
        return NeuralPolicy(json.loads(MODEL_PATH.read_text()))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("Model neuronového řízení se nepodařilo načíst.") from exc


def overview() -> dict[str, Any]:
    policy = load_policy()
    evaluation = json.loads(REPORT_PATH.read_text()) if REPORT_PATH.exists() else None
    return {
        "id": policy.id,
        "architecture": [FEATURE_COUNT, *(int(bias.size) for _, bias in policy.layers)],
        "training": {key: policy.training[key] for key in ("maps", "rows", "epochs", "status")},
        "evaluation": evaluation if evaluation and evaluation["model"] == policy.id else None,
    }


def context(kind: Mode, robot: Robot, state: SimulationState) -> tuple[float, ...]:
    fleet_size = len(state.robots)
    if kind != "move":
        # Saturate the dispatch input where the model still ranks feasible work above idle.
        fleet_size = min(fleet_size, MAX_DISPATCH_FLEET_CONTEXT)
    return (
        *(float(kind == name) for name in KINDS),
        robot.battery / robot.battery_capacity,
        min(robot.battery / 200, 2),
        robot.load / robot.capacity,
        fleet_size / 32,
    )


def action_features(
    kind: Mode, robot: Robot, state: SimulationState, variables: tuple[float, ...]
) -> tuple[float, ...]:
    values = context(kind, robot, state) + variables
    return values + (0.0,) * (FEATURE_COUNT - len(values))


def dispatch_actions(
    state: SimulationState,
    grid: Grid,
    robot: Robot,
    pending: Sequence[TransportTask],
    stations: set[Point],
    goals: set[Point],
    occupied: set[Point],
) -> list[Action]:
    """Every feasible dispatch choice of one idle robot; the network ranks them.

    Staying idle is not offered on a station an unfinished task needs while the robot has
    anywhere else to go: the network does not see that it blocks the station, and a robot
    delivering there would circle around it until its battery is empty.
    """
    actions = []
    eligible = []
    for task in pending:
        if {task.pickup, task.dropoff} & (stations | goals) or task.pickup in occupied:
            continue
        if task.payload_weight > robot.capacity:
            continue
        cost = energy_needed(robot, task, grid, state.config)
        if cost <= robot.battery:
            eligible.append((task, cost))
    for task, cost in eligible:
        pickup = grid.distance(robot.position, task.pickup)
        delivery = grid.distance(task.pickup, task.dropoff)
        assert pickup is not None and delivery is not None
        actions.append(
            Action(
                "task",
                task.pickup,
                action_features(
                    "task",
                    robot,
                    state,
                    (
                        float(bool(eligible)),
                        float(bool(pending)),
                        pickup / 32,
                        delivery / 32,
                        task.priority / 10,
                        min(state.tick - task.created_tick, DISPATCH_AGE_CAP) / 200,
                        (robot.battery - cost) / robot.battery_capacity,
                        task.payload_weight / robot.capacity,
                        (task.load_duration + task.unload_duration) / 20,
                        min(pickup + delivery, 160) / 80,
                        float(robot.position == robot.home),
                    ),
                ),
                task,
            )
        )

    options: list[tuple[Point, int, Mode]] = []
    for point in dict.fromkeys([*grid.chargers, robot.home]):
        if point is None or point in goals or point in stations or point in occupied:
            continue
        distance = grid.distance(robot.position, point)
        if distance is None or distance * state.config.move_energy > robot.battery:
            continue
        is_charger = grid.kind(point) == CellType.CHARGER
        if is_charger and robot.battery < robot.battery_capacity:
            kind: Mode = "charge"
        elif point == robot.home and distance:
            kind = "park"
        else:
            continue
        options.append((point, distance, kind))
    for point, distance, kind in options:
        actions.append(
            Action(
                kind,
                point,
                action_features(
                    kind,
                    robot,
                    state,
                    (
                        float(bool(eligible)),
                        float(bool(pending)),
                        distance / 32,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        float(robot.position == robot.home),
                        float(point == robot.home),
                        float(robot.battery < state.config.critical_threshold),
                        float(grid.kind(point) == CellType.CHARGER),
                        float(distance == 0),
                    ),
                ),
            )
        )
    needed = {
        p
        for task in state.tasks
        if task.status not in {TaskStatus.COMPLETED, TaskStatus.CANCELLED}
        for p in (task.pickup, task.dropoff)
    }
    if actions and robot.position in needed:
        return actions
    actions.append(
        Action(
            "idle",
            robot.position,
            action_features(
                "idle",
                robot,
                state,
                (
                    float(bool(eligible)),
                    float(bool(pending)),
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    float(robot.position == robot.home),
                    0,
                    float(robot.battery < state.config.critical_threshold),
                ),
            ),
        )
    )
    return actions


def motion_actions(
    state: SimulationState,
    grid: Grid,
    open_grid: Grid,
    robot: Robot,
    occupants: dict[Point, Robot],
    visits: deque[Point],
    charging: bool = False,
) -> list[Action]:
    """The robot's legal next cells (and waiting); the network ranks them.

    Only safety masks are applied here: walls, energy for a step and, on the way to a
    charger with a critically low battery, keeping enough energy to arrive.
    """
    if (
        robot.mode == "OFFLINE"
        or robot.goal is None
        or robot.goal == robot.position
        or robot.service_remaining
    ):
        return []
    goal = robot.goal
    origin = robot.position
    current = grid.distance(origin, goal)
    dynamic = open_grid.distance(origin, goal)
    route_remaining = dynamic if dynamic is not None else current
    energy = state.config.move_energy
    protected_distance = (
        route_remaining
        if charging
        and energy > 0
        and route_remaining is not None
        and robot.battery - route_remaining * energy <= state.config.critical_threshold
        else None
    )
    actions = []
    points = [origin, *open_grid.neighbors(origin)]
    for point in points:
        if point != origin and robot.battery + 1e-9 < energy:
            continue
        distance = grid.distance(point, goal)
        dynamic_next = open_grid.distance(point, goal)
        if protected_distance is not None and point != origin:
            # Keep the last battery reserve for reaching the charger. Wait if
            # traffic prevents a step along a shortest available route.
            next_remaining = dynamic_next if dynamic is not None else distance
            if next_remaining is None or next_remaining >= protected_distance:
                continue
        dx, dy = point[0] - origin[0], point[1] - origin[1]
        towards = (goal[0] - origin[0], goal[1] - origin[1])
        neighbor = occupants.get(point) if point != origin else None
        opposing = following = 0
        # Local view in the direction of travel includes the other robot's current intent.
        if dx or dy:
            for n in range(1, 7):
                seen = (origin[0] + n * dx, origin[1] + n * dy)
                if not grid.walkable(seen):
                    break
                other = occupants.get(seen)
                if other is not None and other.goal is not None:
                    desired = (other.goal[0] - seen[0]) * dx + (other.goal[1] - seen[1]) * dy
                    opposing += desired < 0
                    following += desired > 0
        adjacent = grid.neighbors(point)
        distance_gain = float(
            dynamic - dynamic_next if dynamic is not None and dynamic_next is not None else 0
        )
        recent_visits = visits.count(point) / 12
        values = (
            float(point == origin),
            float(point == goal),
            (distance if distance is not None else 256) / 64,
            (dynamic_next if dynamic_next is not None else 256) / 64,
            float((current - distance) if current is not None and distance is not None else 0),
            distance_gain,
            float(dynamic_next is None),
            float(distance is None),
            float(dx),
            float(dy),
            float(towards[0] * dx + towards[1] * dy) / 32,
            manhattan(point, goal) / 64,
            len(adjacent) / 4,
            len(grid.neighbors(origin)) / 4,
            float(neighbor is not None),
            float(neighbor is not None and neighbor.goal == origin),
            opposing / 3,
            following / 3,
            sum(q in occupants for q in adjacent) / 4,
            recent_visits,
            float(len(visits) > 1 and point == visits[-2]),
            float(robot.mode == "PICKUP"),
            float(robot.mode == "DROPOFF"),
            float(robot.mode == "RETURN"),
            float(origin[0] < grid.width // 2),
            float(goal[0] < grid.width // 2),
            abs(origin[0] - grid.width // 2) / 32,
            robot.service_remaining / 20,
            float(dynamic == current),
            float(dynamic is None),
            min(robot.waiting, 100) / 100,
        )
        actions.append(
            Action(
                "move",
                point,
                action_features("move", robot, state, values),
            )
        )
    return actions


# Partial assignments one group of robots may expand before its search gives up.
SEARCH_NODES = 30


def resolve_moves(
    origins: dict[str, Point],
    ranked: dict[str, list[tuple[float, Point]]],
) -> tuple[dict[str, Point], int]:
    """Reject colliding proposals and try the next neural choice, with wait as a legal action."""
    candidates = {rid: list(options) for rid, options in ranked.items()}
    chosen = {
        rid: candidates[rid][0][1] if rid in candidates else point for rid, point in origins.items()
    }
    rejected = 0
    while True:
        by_cell: dict[Point, list[str]] = {}
        for rid, point in chosen.items():
            by_cell.setdefault(point, []).append(rid)
        losers = set()
        for point, ids in by_cell.items():
            if len(ids) == 1:
                continue
            stationary = next((rid for rid in ids if origins[rid] == point), None)
            winner = stationary or max(ids, key=lambda rid: (candidates[rid][0][0], rid))
            losers.update(set(ids) - {winner})
        owners = {point: rid for rid, point in origins.items()}
        for rid, point in chosen.items():
            other = owners.get(point)
            if other is not None and rid != other and chosen[other] == origins[rid]:
                losers.update((rid, other))
        if not losers:
            return chosen, rejected
        for rid in losers:
            # Once a robot selects wait it has priority over any incoming robot.
            candidates[rid].pop(0)
            chosen[rid] = candidates[rid][0][1]
        rejected += len(losers)


def conflict_groups(ranked: dict[str, list[tuple[float, Point]]]) -> list[list[str]]:
    """Robots split into groups that share no candidate cell, so no move of one group can
    collide with another. A robot's own cell is a candidate (wait), which covers swaps."""
    parent = {robot: robot for robot in ranked}

    def root(robot: str) -> str:
        while parent[robot] != robot:
            parent[robot] = parent[parent[robot]]
            robot = parent[robot]
        return robot

    first: dict[Point, str] = {}
    for robot, choices in ranked.items():
        for _, cell in choices:
            parent[root(robot)] = root(first.setdefault(cell, robot))
    groups: dict[str, list[str]] = {}
    for robot in ranked:
        groups.setdefault(root(robot), []).append(robot)
    return list(groups.values())


def joint_moves(
    origins: dict[str, Point],
    ranked: dict[str, list[tuple[float, Point]]],
) -> tuple[dict[str, Point], list[str]]:
    """Choose the collision-free combination of moves with the highest summed network score.

    Independent groups of robots are solved separately, so the search budget of one group
    does not depend on the rest of the fleet. Returns the moves and the robots of groups
    whose search ran out of budget; those take the legal but possibly worse result of
    ``resolve_moves`` and the caller has to report them.
    """
    moves = origins.copy()
    exhausted: list[str] = []
    stationary = {robot: cell for robot, cell in origins.items() if robot not in ranked}
    for group in conflict_groups(ranked):
        options = {robot: ranked[robot] for robot in group}
        nearby = {**stationary, **{robot: origins[robot] for robot in group}}
        best = _best_group_moves(nearby, options)
        if best is None:
            exhausted.extend(group)
            best, _ = resolve_moves(nearby, options)
        moves.update(best)
    return moves, exhausted


def _best_group_moves(
    origins: dict[str, Point],
    ranked: dict[str, list[tuple[float, Point]]],
) -> dict[str, Point] | None:
    """The best joint moves of one group, or None when SEARCH_NODES were not enough.

    Each robot ranks its own options; the assignment (Hungarian) then lets one robot
    step aside when that serves the fleet better than both waiting.
    """
    robots = list(ranked)
    stationary = origins.keys() - ranked.keys()
    occupied = {origins[robot] for robot in stationary}
    cells = sorted({cell for choices in ranked.values() for _, cell in choices} - occupied)
    columns = {cell: index for index, cell in enumerate(cells)}
    owner = {cell: robot for robot, cell in origins.items()}
    row_index = {robot: index for index, robot in enumerate(robots)}
    costs = [[float(INFEASIBLE)] * len(cells) for _ in robots]
    for row, robot in enumerate(robots):
        best = ranked[robot][0][0]
        for score, cell in ranked[robot]:
            if cell in columns:
                costs[row][columns[cell]] = best - score

    def solve(forbidden: frozenset[tuple[int, int]]) -> tuple[float, dict[str, Point]]:
        matrix = [row.copy() for row in costs]
        for row, col in forbidden:
            matrix[row][col] = float(INFEASIBLE)
        pairs = hungarian(matrix)
        total = sum(matrix[row][col] for row, col in pairs)
        return total, {robots[row]: cells[col] for row, col in pairs}

    # Each swap requires at least one of its two assignments to change.
    order = count()
    initial: frozenset[tuple[int, int]] = frozenset()
    cost, moves = solve(initial)
    pending = [(cost, next(order), initial, moves)]
    visited = {initial}
    for _ in range(SEARCH_NODES):
        if not pending:
            break
        total, _, forbidden, moves = heappop(pending)
        if total >= INFEASIBLE:
            break
        swap = next(
            (
                (robot, other)
                for robot in robots
                if (other := owner.get(moves[robot])) is not None
                and other != robot
                and moves.get(other) == origins[robot]
            ),
            None,
        )
        if swap is None:
            return {**origins, **moves}
        for robot in swap:
            blocked = forbidden | {(row_index[robot], columns[moves[robot]])}
            if blocked not in visited:
                visited.add(blocked)
                cost, alternate = solve(blocked)
                heappush(pending, (cost, next(order), blocked, alternate))
    return None
