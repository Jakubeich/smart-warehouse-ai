import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.core.demos import demo
from app.core.generator import GeneratorRequest, generate
from app.domain.models import Point
from app.main import create_app
from app.neural.online import (
    GAMMA,
    GOAL_BONUS,
    HORIZON,
    LEARNING_RATE,
    MAX_RESTORES,
    MIN_RATE,
    RELIABILITY_WINDOW,
    ROLLBACK_FAILURES,
    STEP_COST,
    TRUST_STREAK,
    UPDATE_TICKS,
    Baseline,
    Experience,
    ExperienceBuffer,
    OnlineLearning,
    discounted,
    judge_run,
    layout_rate,
    layout_record,
    new_layout_record,
    policy_gradient,
)
from app.neural.policy import (
    FEATURE_COUNT,
    Action,
    NeuralPolicy,
    joint_moves,
    load_policy,
    motion_actions,
    resolve_moves,
)
from app.persistence.database import Base, Repository
from app.simulation.engine import TRAINING_STALL_MESSAGE, TRAINING_STALL_TICKS, Engine
from app.simulation.service import PROGRESS_POINTS, RunProgress

TERMINAL = {"COMPLETED", "FAILED", "STOPPED"}


def run(engine: Engine) -> Engine:
    while engine.state.status not in TERMINAL:
        engine.step()
    return engine


def softmax(policy: NeuralPolicy, candidates: Sequence[tuple[float, ...]]) -> np.ndarray:
    scores = policy.raw_scores(np.asarray(candidates))
    exp = np.exp(scores - scores.max())
    return exp / exp.sum()


def test_live_runs_update_the_network_and_survive_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Neural control invoked a classical planner or scheduler")

    monkeypatch.setattr("app.simulation.engine.plan", forbidden)
    monkeypatch.setattr("app.simulation.engine.assign", forbidden)
    repo = Repository(f"sqlite:///{tmp_path}/neural.db")
    Base.metadata.create_all(repo.engine)
    scenario = generate(
        GeneratorRequest(
            seed=900001,
            width=20,
            height=18,
            robot_count=4,
            task_count=8,
            bottlenecks=True,
            passage_count=1,
            traffic="bidirectional",
        )
    )
    scenario.robots[0].battery = 12
    with TestClient(create_app(repo)) as client:
        info = client.get("/api/neural").json()
        assert info["updates"] == 0 and info["history"] == []
        created = client.post(
            "/api/simulations",
            json={
                "scenario": scenario.model_dump(mode="json"),
                "config": {"control": "classical", "planner": "cbs", "scheduler": "learned"},
            },
        )
        assert created.status_code == 201, created.text
        initial = created.json()
        model = initial["config"]["neural_model_id"]
        assert initial["config"]["control"] == "neural"
        assert model == info["id"] == info["initial_model_id"]
        endpoint = "/api/simulations/" + initial["id"]
        first = client.post(endpoint + "/step").json()
        assert {d["action"] for d in first["neural_decisions"]} >= {"task", "charge", "move"}
        for _ in range(UPDATE_TICKS - 1):
            current = client.post(endpoint + "/step").json()
        assert current["tick"] == UPDATE_TICKS
        # The run itself changed the weights, and the next tick already uses them.
        assert current["neural_updates"] == 1
        assert current["neural_learned_samples"] > 0
        assert current["config"]["neural_model_id"] != model
        following = client.post(endpoint + "/step").json()
        assert following["neural_last_model_id"] == current["config"]["neural_model_id"]
        for _ in range(500):
            current = client.post(endpoint + "/step").json()
            if current["status"] in TERMINAL:
                break
        assert current["status"] == "COMPLETED", current["error"]
        assert current["metrics"]["completed_tasks"] == 8
        assert current["metrics"]["executed_collisions"] == 0

        end = client.get("/api/neural").json()
        assert end["updates"] >= 2 and end["id"] == current["config"]["neural_model_id"]
        [result] = end["history"]
        assert result["status"] == "COMPLETED" and result["delivered"] == 8
        assert result["ticks"] == current["tick"] and result["model_id"] == end["id"]
        learning = client.get(endpoint + "/learning").raise_for_status().json()
        assert learning["runs"] == end["history"] and learning["runs"][0]["run"] == 1
        assert [u["update"] for u in learning["weight_updates"]] == list(
            range(1, end["updates"] + 1)
        )
        assert learning["weight_updates"][0]["tick"] == UPDATE_TICKS
        assert learning["layout_learning"]["updates"] == end["updates"]
        assert learning["layout_learning"]["trusted"] == 0
        assert learning["layout_learning"]["reliability"] == 1.0
        live = learning["current"]
        assert live["run"] == 1 and live["status"] == "COMPLETED"
        last = live["points"][-1]
        assert last["tick"] == current["tick"] and last["completed"] == 8
        assert 0 < last["followed"] <= last["decisions"] == result["network_decisions"]
        reset = client.post(endpoint + "/reset").json()
        assert reset["tick"] == 0 and reset["config"]["neural_model_id"] == end["id"]
        again = client.get(endpoint + "/learning").raise_for_status().json()
        assert again["current"] == {"run": 2, "attempt": None, "status": "READY", "points": []}
        assert again["references"] == [{**live, "roles": ["first", "best", "previous"]}]
        client.delete(endpoint).raise_for_status()
    with TestClient(create_app(repo)) as restarted:
        assert restarted.get("/api/neural").json() == end
        new = restarted.post(
            "/api/simulations", json={"scenario": scenario.model_dump(mode="json")}
        ).json()
        assert new["config"]["neural_model_id"] == end["id"]
        forgotten = restarted.post("/api/neural/reset").raise_for_status().json()
        assert forgotten["id"] == model and forgotten["updates"] == 0
        assert forgotten["history"] == []
        reopened = restarted.get(f"/api/simulations/{new['id']}").json()
        assert reopened["config"]["neural_model_id"] == model


def test_failed_checkpoint_keeps_the_weights_until_it_is_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(f"sqlite:///{tmp_path}/retry.db")
    Base.metadata.create_all(repo.engine)
    learner = OnlineLearning(repo)
    base = learner.current()
    wait = (0.0,) * FEATURE_COUNT
    step = (1.0,) + (0.0,) * (FEATURE_COUNT - 1)
    samples = [Experience((wait, step), 1, -1.0, "conflict")]

    def failed_save(*args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("temporarily unavailable")

    with monkeypatch.context() as control:
        control.setattr(repo, "save", failed_save)
        assert learner.learn(samples) is None
        assert learner.current() is base and learner.summary()["updates"] == 0
    commit = learner.learn(samples)
    assert commit is not None and commit.policy.id != base.id
    assert learner.summary()["updates"] == 1 and learner.summary()["learned_samples"] == 1
    restored = OnlineLearning(repo)
    restored.restore()
    assert restored.current().id == commit.policy.id
    repo.engine.dispose()


def test_policy_scores_are_the_network_output_alone() -> None:
    policy = load_policy()
    values = [tuple(np.linspace(-1, 1, FEATURE_COUNT) * i) for i in range(3)]
    actions = [Action("move", (i, 0), row) for i, row in enumerate(values)]
    hidden = np.asarray(values)
    for weights, bias in policy.layers[:-1]:
        hidden = np.maximum(hidden @ weights + bias, 0)
    weights, bias = policy.layers[-1]
    assert policy.scores(actions) == pytest.approx((hidden @ weights + bias).ravel().tolist())
    assert set(policy.artifact) == {"id", "feature_version", "layers", "training"}


def test_policy_gradient_reinforces_good_and_discourages_colliding_choices() -> None:
    policy = load_policy()
    rng = np.random.default_rng(4)
    candidates = tuple(tuple(rng.uniform(0, 1, FEATURE_COUNT)) for _ in range(3))
    before = softmax(policy, candidates)
    favoured = int(np.argmin(before))
    # One good outcome among ordinary ones gives the rare choice a positive advantage.
    samples = [Experience(candidates, favoured, 5.0, "move")] + [
        Experience(candidates, int(np.argmax(before)), 0.0, "move") for _ in range(3)
    ]
    learned, stats = policy_gradient(policy, policy, samples, {}, rate=0.05)
    assert stats.samples == 4 and learned.id != policy.id
    assert softmax(learned, candidates)[favoured] > before[favoured]

    top = int(np.argmax(before))
    discouraged, _ = policy_gradient(
        policy, policy, [Experience(candidates, top, -1.0, "conflict")], {}, rate=0.05
    )
    assert softmax(discouraged, candidates)[top] < before[top]


def test_trust_region_limits_how_far_one_update_moves_the_policy() -> None:
    policy = load_policy()
    rng = np.random.default_rng(7)
    samples = [
        Experience(
            tuple(tuple(rng.uniform(0, 1, FEATURE_COUNT)) for _ in range(4)), 0, -3.0, "conflict"
        )
        for _ in range(16)
    ]
    free, unlimited = policy_gradient(policy, policy, samples, {}, rate=0.5, max_kl=None)
    limited, stats = policy_gradient(policy, policy, samples, {}, rate=0.5, max_kl=1e-4)
    assert unlimited.step == 1.0 and unlimited.kl > 1e-4
    assert stats.step < 1.0 and stats.kl <= 1e-4
    # The limited step goes in the same direction, only shorter.
    for (w0, _), (w1, _), (w2, _) in zip(policy.layers, free.layers, limited.layers, strict=True):
        assert np.allclose(w2 - w0, (w1 - w0) * stats.step)


def scaled_policy(gap: float) -> NeuralPolicy:
    """A network whose score is ``gap`` times the first feature."""
    first = np.zeros((FEATURE_COUNT, 2))
    first[0, 0] = 1.0
    output = np.asarray([[gap], [0.0]])
    return NeuralPolicy.from_layers([(first, np.zeros(2)), (output, np.zeros(1))], {})


def test_explored_choices_the_network_rules_out_do_not_saturate_it() -> None:
    likely, unlikely = (1.0,) + (0.0,) * (FEATURE_COUNT - 1), (0.0,) * FEATURE_COUNT
    # The fleet explored the candidate the network gives almost no chance, and it went
    # badly. Without importance weighting that would push its score down as hard as for
    # a likely candidate, again and again: the gap grows and the softmax saturates.
    samples = [Experience((likely, unlikely), 1, -1.0, "conflict")] * 8
    for gap, moved in ((300.0, False), (3.0, True)):
        policy = scaled_policy(gap)
        updated, stats = policy_gradient(policy, policy, samples, {}, rate=0.5, max_kl=None)
        change = sum(
            float(np.abs(w1 - w0).sum()) for (w0, _), (w1, _) in zip(policy.layers, updated.layers)
        )
        assert (change > 1e-3) is moved
        assert stats.saturated == (0.0 if moved else 1.0)
    # An explored candidate that turned out better is learned from in full, however
    # unlikely the network found it.
    policy = scaled_policy(300.0)
    better = [Experience((likely, unlikely), 1, 1.0, "conflict")] * 8
    updated, _ = policy_gradient(policy, policy, better, {}, rate=0.5, max_kl=None)
    assert updated.layers[-1][0][0, 0] < policy.layers[-1][0][0, 0] - 1e-3


def test_learning_rate_settles_per_layout() -> None:
    assert layout_rate(0) == LEARNING_RATE
    assert LEARNING_RATE > layout_rate(500) > layout_rate(5000) >= MIN_RATE
    assert layout_rate(10**7) == MIN_RATE


def judge(record: dict[str, object], outcomes: str) -> list[object]:
    """Feed runs ("C" completed, "F" failed) to judge_run; collect what each one decided."""
    decisions: list[object] = []
    for index, outcome in enumerate(outcomes):
        target, rejected = judge_run(
            record,
            completed=outcome == "C",
            ticks=100 + index,
            candidate={"model": None, "model_id": f"w{index}", "updates": index},
        )
        decision = "seed" if target and target.get("seed") else target and target["model_id"]
        decisions.append((decision, rejected) if rejected else decision)
    return decisions


def test_only_weights_that_completed_several_runs_in_a_row_are_trusted() -> None:
    record = new_layout_record()
    judge(record, "CC" + "F" * ROLLBACK_FAILURES)
    # Two lucky completions are not enough: nothing to return to, learning goes on.
    assert record["checkpoints"] == [] and record["rollbacks"] == 0
    judge(record, "C" * (TRUST_STREAK + 1))
    [trusted] = record["checkpoints"]
    # The weights after the latest run of the streak; ticks are the streak's mean.
    assert trusted["streak"] == TRUST_STREAK + 1 and trusted["model_id"] == f"w{TRUST_STREAK}"
    assert trusted["ticks"] == round(sum(range(100, 101 + TRUST_STREAK)) / (TRUST_STREAK + 1))


def test_restored_weights_that_fail_again_are_discarded_then_learning_starts_over() -> None:
    record = new_layout_record()
    decisions = judge(record, "CCCC" + "F" * ROLLBACK_FAILURES)
    assert decisions[-1] == "w3" and record["restored"] == "w3" and record["rollbacks"] == 1
    # The restored weights fail again before completing a run: discard them. Nothing
    # trusted is left, so the layout starts over from the pretrained weights.
    decisions = judge(record, "F" * ROLLBACK_FAILURES)
    assert decisions[-1] == ("seed", ["w3"])
    assert record["checkpoints"] == [] and record["restarts"] == 1
    assert record["completed_before"] is False and record["recent"] == []


def test_weights_restored_too_often_are_discarded_for_the_next_trusted_ones() -> None:
    record = new_layout_record()
    judge(record, "CCCCC" + "F" + "CCC")  # two streaks: w4 (5 runs), w8 (3 runs)
    assert [c["model_id"] for c in record["checkpoints"]] == ["w4", "w8"]
    for _ in range(MAX_RESTORES):
        # Each restore completes once, so it is not rejected for failing straight away.
        assert judge(record, "F" * ROLLBACK_FAILURES)[-1] == "w4"
        judge(record, "C")
    assert judge(record, "F" * ROLLBACK_FAILURES)[-1] == ("w8", ["w4"])


def test_an_unreliable_layout_without_trusted_weights_starts_over() -> None:
    record = new_layout_record()
    # Never completed: no restart however long it fails.
    assert "seed" not in judge(record, "F" * 2 * RELIABILITY_WINDOW)
    record = new_layout_record()
    # Completed, but in fewer than a third of the last runs and never three in a row.
    decisions = judge(record, "CFF" * 4 + "FFF")
    assert decisions[:-1] == [None] * (RELIABILITY_WINDOW - 1)
    assert decisions[-1] == "seed" and record["restarts"] == 1
    healthy = new_layout_record()
    assert set(judge(healthy, "FFFFFF" + "CCCF" * 10)) == {None}


def test_an_older_single_run_best_is_not_trusted() -> None:
    record = layout_record({"updates": 7, "failures": 2, "rollbacks": 3, "best": {"ticks": 1}})
    assert record["updates"] == 7 and record["rollbacks"] == 3
    assert "best" not in record and record["checkpoints"] == []


def test_learner_returns_to_trusted_weights_and_saves_the_records(tmp_path: Path) -> None:
    repo = Repository(f"sqlite:///{tmp_path}/rollback.db")
    Base.metadata.create_all(repo.engine)
    learner = OnlineLearning(repo)
    wait = (0.0,) * FEATURE_COUNT
    step = (1.0,) + (0.0,) * (FEATURE_COUNT - 1)
    samples = [Experience((wait, step), 1, -1.0, "conflict")]

    def run(status: str) -> None:
        result = {"layout": "a", "status": status, "ticks": 120, "delivered": 1}
        assert learner.learn(samples, "a", result)

    for _ in range(TRUST_STREAK):
        run("COMPLETED")
    trusted = learner.current().id
    for _ in range(ROLLBACK_FAILURES):
        run("FAILED")
        assert learner.current().id != trusted or learner.layout_view("a")["rollbacks"]
    view = learner.layout_view("a")
    assert learner.current().id == trusted and view["rollbacks"] == 1
    assert learner.history[-1]["rolled_back_to"] == trusted
    assert view["best"]["model_id"] == trusted and view["trusted"] == 1
    assert view["updates"] == TRUST_STREAK + ROLLBACK_FAILURES
    assert view["learning_rate"] == layout_rate(view["updates"])
    assert view["reliability"] is None and view["recent_runs"] == 0
    for _ in range(ROLLBACK_FAILURES):
        run("FAILED")
    assert learner.current().id == learner.seed.id
    assert learner.history[-1]["restarted"] is True
    assert learner.history[-1]["rejected"] == [trusted]
    assert learner.summary()["restarts"] == 1
    restored = OnlineLearning(repo)
    restored.restore()
    assert restored.current().id == learner.seed.id
    assert restored.layout_view("a") == learner.layout_view("a")
    restored.reset()
    assert restored.layout_view("a")["updates"] == 0
    repo.engine.dispose()


def test_baseline_turns_returns_into_bounded_advantages() -> None:
    baseline = Baseline()
    advantages = baseline.advantages(np.asarray([0.0, 1.0, 2.0]))
    assert advantages[0] < 0 < advantages[2] and abs(advantages[1]) < 1e-9
    assert baseline.count == 3
    assert np.all(np.abs(baseline.advantages(np.asarray([1e6]))) <= 3.0)


def test_motion_returns_reward_shorter_routes_and_arrival() -> None:
    assert discounted([1.0, 1.0]) == pytest.approx(1 + GAMMA)
    buffer = ExperienceBuffer()
    row = ((0.0,) * FEATURE_COUNT,)
    for _ in range(HORIZON + 1):
        buffer.motion("a", row, 0, 1 - STEP_COST, arrived=False)
    complete = buffer.drain()
    # Each decision gets its return once HORIZON rewards are known.
    assert len(complete) == 2
    assert complete[0].reward == pytest.approx(discounted([1 - STEP_COST] * HORIZON))
    buffer.motion("a", row, 0, 1 - STEP_COST + GOAL_BONUS, arrived=True)
    flushed = buffer.drain()
    assert len(flushed) == HORIZON and not buffer.traces
    assert flushed[-1].reward == pytest.approx(1 - STEP_COST + GOAL_BONUS)
    # A wait ranks below a step toward the goal.
    waiting = ExperienceBuffer()
    waiting.motion("b", row, 0, -STEP_COST, arrived=False)
    assert waiting.drain(final=True)[0].reward < flushed[-1].reward


def test_engine_records_rewards_for_executed_steps_and_rejected_proposals() -> None:
    scene = demo("small", robot_count=2, task_count=2)
    scene.config.control = "neural"
    experience = ExperienceBuffer()
    engine = Engine(scene, "rewards", policy=load_policy(), experience=experience)
    for _ in range(30):
        engine.step()
    samples = experience.drain(final=True)
    moves = [s for s in samples if s.kind == "move"]
    assert moves and all(0 <= s.chosen < len(s.candidates) for s in samples)
    assert max(s.reward for s in moves) > 0
    assert engine.state.metrics.executed_collisions == 0


def test_exploration_is_reproducible_for_a_seed() -> None:
    def explored(seed: int) -> list[tuple[str, Point]]:
        scene = demo("small", robot_count=3, task_count=4)
        scene.config.control = "neural"
        engine = Engine(
            scene,
            "explore",
            policy=load_policy(),
            experience=ExperienceBuffer(),
            exploration=0.5,
            exploration_seed=seed,
        )
        for _ in range(40):
            engine.step()
        return [(r.id, r.position) for r in engine.state.robots]

    assert explored(7) == explored(7)
    greedy = Engine(demo("small", robot_count=3, task_count=4), "greedy", policy=load_policy())
    assert greedy.exploration == 0.0


@pytest.mark.parametrize("should_complete", [True, False])
def test_repeated_training_restarts_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, should_complete: bool
) -> None:
    monkeypatch.setattr("app.simulation.service.TRAINING_RESTART_DELAY", 0.15)
    repo = Repository(f"sqlite:///{tmp_path}/repeat.db")
    Base.metadata.create_all(repo.engine)
    scenario = demo("small")
    if should_complete:
        # Several trips: a single ideal one would leave the network nothing to learn.
        scenario.tasks = scenario.tasks[:4]
    else:
        for task in scenario.tasks:
            task.payload_weight = 1000

    with TestClient(create_app(repo)) as client:
        initial = (
            client.post("/api/simulations", json={"scenario": scenario.model_dump(mode="json")})
            .raise_for_status()
            .json()
        )
        endpoint = f"/api/simulations/{initial['id']}"
        client.post(endpoint + "/stop").raise_for_status()
        archived = repo.get("run", initial["id"])
        assert archived and archived["status"] == "STOPPED"
        client.post(endpoint + "/speed", json={"speed": 512}).raise_for_status()
        first = client.post(endpoint + "/training-start").raise_for_status().json()
        assert first["training_loop"]["attempt"] == 1 and first["status"] == "RUNNING"
        [listed] = client.get("/api/simulations").raise_for_status().json()
        assert listed["training"]["active"] is True and listed["training"]["attempt"] == 1

        for _ in range(300):
            current = client.get(endpoint).raise_for_status().json()
            if current["training_loop"]["finished_attempts"] == 1:
                break
            time.sleep(0.01)
        outcome = current["training_loop"]["last_result"]
        assert outcome["status"] == ("COMPLETED" if should_complete else "FAILED")
        model_id = current["config"]["neural_model_id"]
        if should_complete:
            # The finished attempt taught the network; the next attempt starts from it.
            assert outcome["checkpoint"] == "saved" and outcome["model_updates"] >= 1
            assert model_id != initial["config"]["neural_model_id"]
        else:
            assert outcome["checkpoint"] == "kept" and outcome["model_updates"] == 0
            assert model_id == initial["config"]["neural_model_id"]

        for _ in range(300):
            restarted = client.get(endpoint).raise_for_status().json()
            if restarted["training_loop"]["attempt"] == 2:
                break
            time.sleep(0.01)
        assert restarted["training_loop"]["attempt"] == 2
        assert restarted["sequence"] > current["sequence"]
        assert restarted["speed"] == 512 and restarted["id"] == initial["id"]
        assert restarted["config"]["neural_model_id"] == model_id

        stopped = client.post(endpoint + "/training-stop").raise_for_status().json()
        assert stopped["training_loop"]["active"] is False
        time.sleep(0.3)
        latest = client.get(endpoint).raise_for_status().json()
        assert latest["training_loop"]["attempt"] == stopped["training_loop"]["attempt"]
        assert latest["tick"] == stopped["tick"]
        assert repo.get("run", initial["id"]) == archived
        history = client.get("/api/neural").raise_for_status().json()["history"]
        assert [entry["training_attempt"] for entry in history][:2] == [None, 1]

    with TestClient(create_app(repo)) as client:
        restored = client.get("/api/neural").raise_for_status().json()
        normal = (
            client.post("/api/simulations", json={"scenario": scenario.model_dump(mode="json")})
            .raise_for_status()
            .json()
        )
        assert normal["config"]["neural_model_id"] == restored["id"]


def test_runs_respect_default_and_explicit_step_limits() -> None:
    scene = demo("small", robot_count=1, task_count=23)
    scene.config.control = "neural"
    scene.robots[0].battery_capacity = scene.robots[0].battery = 500
    for task in scene.tasks:
        task.load_duration = task.unload_duration = 100
    limited = run(Engine(scene.model_copy(deep=True), "limit", policy=load_policy())).state
    assert limited.status == "FAILED" and limited.tick == 4000
    assert 0 < limited.metrics.completed_tasks < 23

    scene.config.max_ticks = 5638
    result = run(Engine(scene, "explicit", policy=load_policy())).state
    assert result.status == "COMPLETED" and result.metrics.completed_tasks == 23
    assert result.tick <= 5638


@pytest.mark.parametrize("depleted", [1, 2])
def test_fleet_stops_for_a_depleted_majority(depleted: int) -> None:
    scene = demo("small", robot_count=3, task_count=1)
    scene.config.control = "neural"
    scene.config.wait_energy = 0.1
    for x, robot in enumerate(scene.robots[:depleted], 1):
        robot.position = (x, 1)
        robot.battery = 0
    engine = Engine(scene, "fleet-energy")
    if depleted == 1:
        state = run(engine).state
        assert state.status == "COMPLETED" and state.metrics.completed_tasks == 1
    else:
        state = engine.step()
        assert (
            state.status == "FAILED" and state.error == "Most available robots are out of energy."
        )


@pytest.mark.parametrize(
    ("depleted", "queued", "expected"),
    [
        (0, 1, (TRAINING_STALL_TICKS + 10, "Simulation step limit reached.")),
        (0, 3, (TRAINING_STALL_TICKS + 1, TRAINING_STALL_MESSAGE)),
        (2, 1, (TRAINING_STALL_TICKS + 1, TRAINING_STALL_MESSAGE)),
        (3, 0, (1, "Most available robots are out of energy.")),
    ],
)
def test_training_restarts_when_most_robots_cannot_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    depleted: int,
    queued: int,
    expected: tuple[int, str],
) -> None:
    scene = demo("small", robot_count=4, task_count=1)
    scene.config.max_ticks = TRAINING_STALL_TICKS + 10
    for x, robot in enumerate(scene.robots, 1):
        robot.position = (x + 5, 1)
        if x <= depleted:
            robot.battery = 0

    def simulate_queue(engine: Engine) -> tuple[dict[str, Point], list[object]]:
        robots = engine.state.robots
        for waiting in robots[3 - queued : 3]:
            waiting.goal = (waiting.position[0], 2)
        circling = robots[-1]
        circling.goal = (9, 7)
        moves = {robot.id: robot.position for robot in engine.state.robots}
        moves[circling.id] = (9, 2 if circling.position[1] == 1 else 1)
        return moves, []

    monkeypatch.setattr(Engine, "_neural_dispatch", lambda _: None)
    monkeypatch.setattr(Engine, "_neural_moves", simulate_queue)
    monkeypatch.setattr("app.simulation.service.TRAINING_RESTART_DELAY", 0.05)
    repo = Repository(f"sqlite:///{tmp_path}/blocked.db")
    Base.metadata.create_all(repo.engine)
    with TestClient(create_app(repo)) as client:
        state = (
            client.post("/api/simulations", json={"scenario": scene.model_dump(mode="json")})
            .raise_for_status()
            .json()
        )
        endpoint = f"/api/simulations/{state['id']}"
        client.post(endpoint + "/speed", json={"speed": 512}).raise_for_status()
        client.post(endpoint + "/training-start").raise_for_status()
        for _ in range(300):
            training = client.get(endpoint).raise_for_status().json()["training_loop"]
            if training["attempt"] == 2:
                break
            time.sleep(0.01)
        assert training["attempt"] == 2
        last = training["last_result"]
        assert last["status"] == "FAILED"
        assert (last["ticks"], last["error"]) == expected


def test_simulation_stops_when_fleet_motion_repeats_without_a_delivery() -> None:
    class CirclingPolicy:
        id = "circling"

        def scores(self, actions: Sequence[Action]) -> list[float]:
            neighbor = (3, 1) if actions[0].target == (2, 1) else (2, 1)
            return [
                float(
                    action.kind == "task" or (action.kind == "move" and action.target == neighbor)
                )
                for action in actions
            ]

    scene = demo("small", robot_count=1, task_count=1)
    scene.config.control = "neural"
    scene.config.move_energy = 0
    scene.robots[0].position = (2, 1)
    engine = Engine(scene, "fleet-loop", policy=CirclingPolicy())
    for _ in range(430):
        engine.step()
        if engine.state.status == "FAILED":
            break
    assert engine.state.status == "FAILED" and engine.stalled_ticks == 0
    assert (
        engine.state.error == "The fleet is repeating the same state without completing a delivery."
    )


def test_full_size_neural_fleet_accepts_work_on_generated_warehouse() -> None:
    scene = generate(
        GeneratorRequest(
            seed=3610735511,
            width=45,
            height=64,
            density=0.4,
            robot_count=32,
            task_count=200,
            bottlenecks=True,
            passage_width=2,
            passage_count=3,
            traffic="bidirectional",
        )
    )
    scene.config.control = "neural"
    engine = Engine(scene, "full-size-fleet", policy=load_policy())
    state = engine.step()

    assert any(decision.action == "task" for decision in state.neural_decisions)
    assert state.metrics.total_distance > 0
    assert state.metrics.executed_collisions == 0


def test_neural_motion_accounts_for_a_robot_that_cannot_move() -> None:
    scene = demo("small")
    scene.config.control = "neural"
    engine = Engine(scene, "depleted-robot")
    stuck = engine.state.robots[0]
    stuck.goal = engine.state.robots[1].position
    stuck.mode = "RETURN"
    stuck.battery = scene.config.move_energy / 2
    new, _ = engine._neural_moves()
    assert new[stuck.id] == stuck.position
    assert engine.motion_grid is not None
    assert not engine.motion_grid.walkable(stuck.position)


def test_low_battery_charging_keeps_wait_and_steps_toward_the_charger() -> None:
    engine = Engine(demo("small"), "charge-reserve")
    robot = engine.state.robots[0]
    assert robot.home is not None
    robot.mode, robot.goal = "RETURN", robot.home
    robot.position = (robot.home[0] + 2, robot.home[1])
    robot.battery = 4
    visits = deque([robot.position])
    grid = engine.grid
    actions = motion_actions(
        engine.state, grid, grid, robot, {robot.position: robot}, visits, charging=True
    )
    assert {action.target for action in actions} == {robot.position, (2, robot.home[1])}

    robot.battery = robot.battery_capacity
    actions = motion_actions(
        engine.state, grid, grid, robot, {robot.position: robot}, visits, charging=True
    )
    assert (4, robot.home[1]) in {action.target for action in actions}


def test_collision_filter_uses_next_ranked_neural_actions() -> None:
    original = {"a": (0, 0), "b": (1, 0), "c": (2, 1)}
    ranked = {
        "a": [(5, (1, 0)), (4, (0, 1)), (0, (0, 0))],
        "b": [(5, (0, 0)), (4, (1, 1)), (0, (1, 0))],
        "c": [(5, (1, 1)), (4, (2, 2)), (0, (2, 1))],
    }
    selected, rejected = resolve_moves(original, ranked)
    assert selected == {"a": (0, 1), "b": (1, 0), "c": (1, 1)}
    assert rejected == 3


def test_joint_neural_choice_can_clear_a_queue_without_allowing_a_swap() -> None:
    origins = {"a": (0, 0), "b": (1, 0), "parked": (0, 1)}
    ranked = {
        "a": [(9.0, (1, 0)), (0.0, (0, 0))],
        "b": [(8.0, (0, 0)), (6.0, (1, 0)), (3.0, (1, 1))],
    }
    assert resolve_moves(origins, ranked)[0] == origins
    assert joint_moves(origins, ranked) == ({"a": (1, 0), "b": (1, 1), "parked": (0, 1)}, [])


def test_run_progress_keeps_a_bounded_curve_with_the_latest_point() -> None:
    progress = RunProgress(run=1, attempt=None)
    for tick in range(1, 5001):
        progress.add({"tick": tick, "completed": tick // 100}, final=tick == 5000)
    assert len(progress.points) <= 2 * PROGRESS_POINTS
    assert progress.points[0]["tick"] == 1 and progress.points[-1]["tick"] == 5000
    ticks = [point["tick"] for point in progress.points]
    assert ticks == sorted(set(ticks))
