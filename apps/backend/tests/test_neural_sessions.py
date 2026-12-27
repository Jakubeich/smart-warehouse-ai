"""Shared learning across simulations: exploration, atomic outcomes, retries and resets."""

import asyncio
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.core.demos import demo
from app.domain.models import Point, Scenario, TaskStatus
from app.main import create_app
from app.neural import policy as policy_module
from app.neural.online import (
    GOAL_BONUS,
    MAX_KL,
    ROLLBACK_FAILURES,
    STEP_COST,
    TRUST_STREAK,
    UPDATE_TICKS,
    Experience,
    ExperienceBuffer,
    OnlineLearning,
    policy_gradient,
)
from app.neural.policy import (
    FEATURE_COUNT,
    Action,
    NeuralPolicy,
    dispatch_actions,
    joint_moves,
    load_policy,
)
from app.persistence.database import Base, Repository
from app.simulation.engine import Engine
from app.simulation.service import SimulationSession

WAIT = (0.0,) * FEATURE_COUNT
STEP = (1.0,) + (0.0,) * (FEATURE_COUNT - 1)
SAMPLES = [Experience((WAIT, STEP), 1, -1.0, "conflict")]


class FlakyRepository(Repository):
    """A real SQLite repository whose saves can be switched off."""

    broken = False

    def save(self, kind: str, key: str, payload: dict[str, Any]) -> Any:
        if self.broken:
            raise SQLAlchemyError("temporarily unavailable")
        return super().save(kind, key, payload)


@pytest.fixture
def repo(tmp_path: Path) -> Any:
    repository = FlakyRepository(f"sqlite:///{tmp_path}/sessions.db")
    Base.metadata.create_all(repository.engine)
    yield repository
    repository.engine.dispose()


def outcome(status: str, layout: str = "a", **extra: object) -> dict[str, Any]:
    return {"layout": layout, "status": status, "ticks": 100, **extra}


def small(robots: int = 1, tasks: int = 1) -> Scenario:
    scene = demo("small", robot_count=robots, task_count=tasks)
    scene.config.control = "neural"
    return scene


class FixedScores:
    """Scores the first candidate 8 and every other one 2."""

    id = "fixed"

    def scores(self, actions: Sequence[Action]) -> list[float]:
        return [8.0] + [2.0] * (len(actions) - 1)


def test_an_explored_move_is_executed_and_is_not_a_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experience = ExperienceBuffer()
    engine = Engine(small(), "lone", policy=FixedScores(), experience=experience, exploration=1.0)
    robot = engine.state.robots[0]
    robot.mode, robot.goal = (
        "RETURN",
        next(cell for cell in engine.grid.neighbors(robot.position) if engine.grid.neighbors(cell)),
    )
    # Candidate 0 is waiting, which scores 8; explore the last one, a real step scoring 2.
    monkeypatch.setattr(engine, "_explore", lambda count: count - 1)
    before = robot.position
    moves, decisions = engine._neural_moves()
    assert moves[robot.id] != before
    [(_, actions, first, executed)] = decisions
    assert first == executed == len(actions) - 1
    assert engine.motion_explored == 1 and engine.motion_followed == 0
    assert engine.state.neural_rejections == 0
    engine._learn_motion({robot.id: before}, moves, decisions)
    assert not any(sample.kind == "conflict" for sample in experience.drain(final=True))
    # The preference given to exploration is not reported as the network's score.
    assert engine.state.neural_decisions[-1].score == 2.0


def swapping_pairs(count: int) -> tuple[dict[str, Point], dict[str, list[tuple[float, Point]]]]:
    origins: dict[str, Point] = {}
    ranked: dict[str, list[tuple[float, Point]]] = {}
    for i in range(count):
        a, b, side_a, side_b = (0, 3 * i), (1, 3 * i), (0, 3 * i + 1), (1, 3 * i + 1)
        origins[f"a{i}"], origins[f"b{i}"] = a, b
        ranked[f"a{i}"] = [(10.0, b), (9.0, side_a), (8.0, a)]
        ranked[f"b{i}"] = [(10.0, a), (9.0, side_b), (8.0, b)]
    return origins, ranked


def test_independent_groups_do_not_share_the_search_budget() -> None:
    origins, ranked = swapping_pairs(5)
    moves, exhausted = joint_moves(origins, ranked)
    total = sum(next(s for s, cell in ranked[r] if cell == moves[r]) for r in ranked)
    # In every pair one robot steps aside and the other follows.
    assert total == 95 and exhausted == []
    assert len(set(moves.values())) == len(moves)


def test_an_exhausted_search_is_reported_and_stays_legal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy_module, "SEARCH_NODES", 0)
    origins, ranked = swapping_pairs(2)
    moves, exhausted = joint_moves(origins, ranked)
    assert sorted(exhausted) == sorted(origins)
    assert len(set(moves.values())) == len(moves)
    engine = Engine(small(2, 2), "limit", policy=load_policy())
    for _ in range(5):
        engine.step()
    # Every tick is counted, but a lasting jam does not flood the event log.
    reported = sum(event.type == "NEURAL_SEARCH_LIMIT" for event in engine.state.events)
    assert 1 <= reported < engine.motion_search_limits
    assert engine.state.metrics.executed_collisions == 0


def test_an_update_outside_the_trust_region_is_rejected(repo: Repository) -> None:
    # One huge activation and no preference yet: even the smallest tried step changes the
    # choice between the two candidates too much.
    first = np.zeros((FEATURE_COUNT, 2))
    first[0, 0] = 1.0
    layers = [(first, np.zeros(2)), (np.zeros((2, 1)), np.zeros(1))]
    seed = NeuralPolicy.from_layers(layers, {})
    huge = (1e4,) + (0.0,) * (FEATURE_COUNT - 1)
    samples = [Experience((huge, WAIT), 0, -1.0, "conflict")]
    policy, stats = policy_gradient(seed, seed, samples, {})
    assert stats.kl > MAX_KL
    assert not stats.accepted and stats.step == 0 and policy is seed
    learner = OnlineLearning(repo)
    learner.seed = learner._policy = seed
    commit = learner.learn(samples, "a", outcome("COMPLETED"))
    assert commit is not None and commit.stats is not None and not commit.stats.accepted
    assert commit.policy is learner.seed and commit.updates == 0
    assert learner.summary()["updates"] == learner.summary()["learned_samples"] == 0
    assert learner.layout_view("a")["updates"] == 0
    # The outcome of the run is still recorded.
    assert learner.layout_view("a")["reliability"] == 1.0 and len(learner.history) == 1


def test_stopped_and_invalid_runs_do_not_touch_the_safeguards(repo: Repository) -> None:
    learner = OnlineLearning(repo)
    for _ in range(TRUST_STREAK):
        assert learner.learn(SAMPLES, "a", outcome("COMPLETED"))
    learner.learn([], "a", outcome("FAILED"))
    before, model = learner.layout_view("a"), learner.current().id
    assert before["failures"] == 1 and before["trusted"] == 1
    for _ in range(2 * ROLLBACK_FAILURES):
        assert learner.learn([], "a", outcome("STOPPED"))
        assert learner.learn([], "a", outcome("FAILED", valid=False))
    assert learner.layout_view("a") == before and learner.current().id == model
    assert len(learner.history) == TRUST_STREAK + 1 + 4 * ROLLBACK_FAILURES


def test_outcomes_of_concurrent_runs_keep_their_own_weights(repo: Repository) -> None:
    learner = OnlineLearning(repo)

    def runs(layout: str) -> list[tuple[str, str, int]]:
        commits = []
        for _ in range(8):
            commit = learner.learn(SAMPLES, layout, outcome("COMPLETED", layout))
            assert commit is not None
            commits.append((layout, commit.policy.id, commit.updates))
        return commits

    with ThreadPoolExecutor(4) as pool:
        committed = {entry for done in pool.map(runs, "abcd") for entry in done}
    recorded = {(e["layout"], e["model_id"], e["updates"]) for e in learner.history}
    assert recorded == committed and len(recorded) == 32
    for layout in "abcd":
        best = learner.layout_view(layout)["best"]
        assert (layout, best["model_id"], best["updates"]) in committed


def test_a_session_uses_weights_another_simulation_restored(repo: Repository) -> None:
    async def scenario() -> None:
        online = OnlineLearning(repo)
        session = SimulationSession(small(), repo, online)
        await session.control("step")
        old = session.engine.policy
        assert online.learn(SAMPLES, "elsewhere")
        assert session.engine.policy is old
        state = await session.control("step")
        assert session.engine.policy is online.current() is not old
        assert state.neural_last_model_id == online.current().id
        assert state.neural_updates == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("learned", [True, False])
def test_an_unsaved_outcome_is_retried_once_before_the_next_run(
    repo: FlakyRepository, learned: bool
) -> None:
    async def scenario() -> None:
        online = OnlineLearning(repo)
        session = SimulationSession(small(), repo, online)
        for _ in range(5):
            await session.control("step")
        if not learned:
            # Without samples only the outcome itself waits for the database.
            session.engine.experience = ExperienceBuffer()
        session.engine.state.status = "FAILED"
        repo.broken = True
        await session.learn(flush=True)
        assert session.save_pending and not session.result_recorded
        for action in ("reset", "training-start"):
            with pytest.raises(ValueError, match="could not be saved"):
                await session.control(action)
        assert online.summary()["updates"] == 0 and online.history == []
        repo.broken = False
        await session.control("reset")
        assert not session.save_pending and session.progress.run == 2
        assert online.summary()["updates"] == int(learned)
        assert [entry["status"] for entry in online.history] == ["FAILED"]
        assert online.layout_view(session.layout)["failures"] == 1

    asyncio.run(scenario())


def test_reset_forgets_learning_only_after_it_is_saved(repo: FlakyRepository) -> None:
    with TestClient(create_app(repo)) as client:
        created = client.post(
            "/api/simulations", json={"scenario": small(2, 6).model_dump(mode="json")}
        ).raise_for_status()
        endpoint = f"/api/simulations/{created.json()['id']}"
        for _ in range(UPDATE_TICKS + 3):
            client.post(endpoint + "/step").raise_for_status()
        client.post(endpoint + "/reset").raise_for_status()
        for _ in range(3):
            client.post(endpoint + "/step").raise_for_status()
        learned = client.get("/api/neural").json()
        view = client.get(endpoint + "/learning").json()
        assert learned["updates"] >= 1 and view["weight_updates"] and view["references"]
        repo.broken = True
        assert client.post("/api/neural/reset").status_code == 503
        assert client.get("/api/neural").json() == learned
        assert client.get(endpoint + "/learning").json() == view
        repo.broken = False
        fresh = client.post("/api/neural/reset").raise_for_status().json()
        assert fresh["updates"] == 0 and fresh["id"] == fresh["initial_model_id"]
        view = client.get(endpoint + "/learning").json()
        assert view["weight_updates"] == view["references"] == view["runs"] == []
        assert view["model_id"] == fresh["id"] and view["current"]["points"]


def test_moves_are_compared_with_the_shortest_route_from_the_same_place() -> None:
    def regrets(distances: Sequence[int], *, arrived: bool) -> list[float]:
        """Return minus reference for a robot whose distance to the goal went this way."""
        buffer = ExperienceBuffer()
        for i, (before, after) in enumerate(pairwise(distances)):
            done = arrived and i == len(distances) - 2
            reward = before - after - STEP_COST + (GOAL_BONUS if done else 0)
            buffer.motion("r", (WAIT, STEP), 0, reward, arrived=done, distance=before)
        return [s.reward - s.reference for s in buffer.drain(final=True)]

    # The ideal route loses nothing, near the goal or far from it, whole or cut off.
    assert regrets(range(5, -1, -1), arrived=True) == pytest.approx([0] * 5)
    assert regrets(range(40, 20, -1), arrived=False) == pytest.approx([0] * 19)
    # Waiting first costs the same choice something; the steps after it are ideal again.
    delayed = regrets([3, 3, 2, 1, 0], arrived=True)
    assert delayed[0] < -0.5 and delayed[1:] == pytest.approx([0] * 3)


def test_the_empty_drive_to_a_task_is_not_rewarded() -> None:
    engine = Engine(small(), "dispatch", policy=load_policy(), experience=ExperienceBuffer())
    engine.step()
    assert engine.experience is not None
    [trip] = engine.experience.pending.values()
    [task] = [t for t in engine.state.tasks if t.assigned_robot]
    carried = engine.grid.distance(task.pickup, task.dropoff)
    assert carried is not None
    assert trip.useful_ticks == carried + task.load_duration + task.unload_duration + 1


class IdleScores:
    """Prefers standing idle to any other dispatch choice."""

    id = "idle"

    def scores(self, actions: Sequence[Action]) -> list[float]:
        return [9.0 if action.kind == "idle" else 1.0 for action in actions]


def test_an_idle_robot_leaves_a_station_that_an_unfinished_task_needs() -> None:
    scene = small(robots=2, tasks=1)
    [task] = scene.tasks
    scene.robots[0].position = task.dropoff
    engine = Engine(scene, "blocked-station", policy=IdleScores())  # type: ignore[arg-type]
    blocker, other = engine.state.robots
    engine.step()
    assert blocker.mode != "IDLE" and other.mode == "IDLE"

    # Nobody needs the station once the task is over, so the choice is the network's again.
    engine.state.tasks[0].status = TaskStatus.CANCELLED
    blocker.position = task.dropoff
    choices = dispatch_actions(engine.state, engine.grid, blocker, [], set(), set(), set())
    assert "idle" in [choice.kind for choice in choices]
