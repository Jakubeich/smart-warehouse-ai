"""Measure whether online reinforcement learning improves the fleet network.

For each generated warehouse the script runs the same learning loop as a live session
(exploration, an update every 64 ticks and at the end of each run) for several
consecutive runs. Before and after learning it evaluates the greedy network (no
exploration, no learning) on the same layouts, so the comparison is not blurred by
exploration, and also on held-out layouts that were never used for learning.
Nothing is stored in the application database.

    uv run --directory apps/backend python ../../scripts/online-learning-curve.py \
        --runs 12 --output ../../docs/experiments/neural-online-rl/curve.json
"""

import argparse
import json
import platform
import sys
from pathlib import Path
from statistics import fmean
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "backend"))

from app.core.generator import GeneratorRequest, generate, layout_key  # noqa: E402
from app.domain.models import Scenario, TrainingLoop  # noqa: E402
from app.neural.online import (  # noqa: E402
    CONFLICT_PENALTY,
    EXPLORATION,
    GAMMA,
    GOAL_BONUS,
    HORIZON,
    LEARNING_RATE,
    MAX_KL,
    MIN_RATE,
    RATE_DECAY_UPDATES,
    ROLLBACK_FAILURES,
    STEP_COST,
    TEMPERATURE,
    TRAFFIC_PENALTY,
    UPDATE_TICKS,
    ExperienceBuffer,
    OnlineLearning,
)
from app.neural.policy import NeuralPolicy  # noqa: E402
from app.simulation.engine import Engine  # noqa: E402
from app.simulation.service import MAX_UPDATE_SAMPLES  # noqa: E402

TERMINAL = {"COMPLETED", "FAILED", "STOPPED"}


class MemoryRepository:
    def __init__(self) -> None:
        self.documents: dict[tuple[str, str], dict[str, Any]] = {}

    def get(self, kind: str, key: str) -> dict[str, Any] | None:
        return self.documents.get((kind, key))

    def save(self, kind: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.documents[(kind, key)] = payload
        return payload


def layouts(seed: int, count: int) -> list[Scenario]:
    shapes = [
        (20, 16, 4, 24, "aisles", False),
        (24, 18, 6, 32, "mixed", True),
        (28, 20, 8, 40, "islands", True),
    ]
    scenes = []
    for i in range(count):
        width, height, robots, tasks, mode, passages = shapes[i % len(shapes)]
        scenes.append(
            generate(
                GeneratorRequest(
                    width=width,
                    height=height,
                    robot_count=robots,
                    task_count=tasks,
                    density=0.3,
                    layout=mode,  # type: ignore[arg-type]
                    bottlenecks=passages,
                    passage_count=1,
                    passage_width=1,
                    traffic="bidirectional" if passages else "one_way",
                    seed=seed + i,
                )
            )
        )
    for scene in scenes:
        scene.config.control = "neural"
        scene.config.max_ticks = 2000
    return scenes


def outcome(engine: Engine) -> dict[str, Any]:
    state = engine.state
    return {
        "status": state.status,
        "ticks": state.tick,
        "delivered": state.metrics.completed_tasks,
        "tasks": len(state.tasks),
        "steps": sum(robot.distance for robot in state.robots),
        "waiting": state.metrics.total_waiting,
        "collision_attempts": state.neural_rejections,
        "explored": engine.motion_explored,
        "search_limits": engine.motion_search_limits,
    }


def evaluate(policy: NeuralPolicy, scene: Scenario) -> dict[str, Any]:
    engine = Engine(scene.model_copy(deep=True), "evaluation", policy=policy)
    while engine.state.status not in TERMINAL:
        engine.step()
    return outcome(engine)


def learning_run(
    online: OnlineLearning, scene: Scenario, run: int, offset: int = 0
) -> dict[str, Any]:
    """One run of the live repeated training: same updates, stall check and rollback."""
    layout = layout_key(scene.warehouse)
    experience = ExperienceBuffer()
    engine = Engine(
        scene.model_copy(deep=True),
        f"run-{run}",
        policy=online.current(),
        experience=experience,
        exploration=EXPLORATION,
        exploration_seed=scene.seed * 7919 + run + offset,
    )
    engine.state.training_loop = TrainingLoop()
    engine.state.status = "RUNNING"
    last = 0
    saturated = []
    skipped = 0
    while engine.state.status not in TERMINAL:
        engine.step()
        terminal = engine.state.status in TERMINAL
        if terminal or engine.state.tick - last >= UPDATE_TICKS:
            last = engine.state.tick
            samples = experience.drain(final=terminal)[-MAX_UPDATE_SAMPLES:]
            result = outcome(engine)
            commit = online.learn(samples, layout, result if terminal else None)
            assert commit is not None
            engine.policy = commit.policy
            if commit.stats:
                saturated.append(commit.stats.saturated)
                skipped += not commit.stats.accepted
    state = online.layout_view(layout)
    last = online.history[-1]
    return {
        **result,
        "updates": online.updates,
        "skipped_updates": skipped,
        "learning_rate": state["learning_rate"],
        "rolled_back": "rolled_back_to" in last and not last.get("restarted"),
        "restarted": bool(last.get("restarted")),
        "rejected": last.get("rejected", []),
        "trusted": state["trusted"],
        "saturated": round(sum(saturated) / len(saturated), 4) if saturated else None,
        "output_norm": round(float(np.linalg.norm(online.current().layers[-1][0])), 2),
    }


def summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    finished = [r for r in results if r["status"] == "COMPLETED"]
    return {
        "completed_runs": len(finished),
        "runs": len(results),
        "delivered": sum(r["delivered"] for r in results),
        "tasks": sum(r["tasks"] for r in results),
        "mean_ticks_completed": fmean(r["ticks"] for r in finished) if finished else None,
        "mean_steps": fmean(r["steps"] for r in results),
        "mean_waiting": fmean(r["waiting"] for r in results),
        "mean_collision_attempts": fmean(r["collision_attempts"] for r in results),
    }


def settings() -> dict[str, Any]:
    return {
        "learning_rate": LEARNING_RATE,
        "rate_decay_updates": RATE_DECAY_UPDATES,
        "min_rate": MIN_RATE,
        "max_kl": MAX_KL,
        "rollback_failures": ROLLBACK_FAILURES,
        "temperature": TEMPERATURE,
    }


def stability(
    path: Path, runs: int, output: Path | None, resume: Path | None = None, offset: int = 0
) -> None:
    """Repeated training on one scenario, like the live loop.

    Starts from the pretrained weights, or from a saved checkpoint with ``resume``.
    """
    scene = Scenario.model_validate_json(path.read_text())
    scene.config.control = "neural"
    scene.config.neural_model_id = None
    repository = MemoryRepository()
    online = OnlineLearning(repository)
    if resume:
        repository.save("neural_online", "fleet", json.loads(resume.read_text()))
        online.restore()
        assert online.updates, "the checkpoint does not continue the pretrained weights"
    initial, initial_updates = online.current(), online.updates
    curve = []
    for run in range(runs):
        result = {"run": run + 1, **learning_run(online, scene, run, offset)}
        curve.append(result)
        print(json.dumps(result), flush=True)
    report = {
        "scenario": path.name,
        "resumed_from": resume.name if resume else None,
        "initial_updates": initial_updates,
        "initial_model": initial.id,
        "learned_model": online.current().id,
        "updates": online.updates,
        "exploration": EXPLORATION,
        **settings(),
        "rollbacks": online.layout_view(layout_key(scene.warehouse))["rollbacks"],
        "python": platform.python_version(),
        "learning": curve,
    }
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=12, help="learning runs per layout")
    parser.add_argument("--layouts", type=int, default=3)
    parser.add_argument("--seed", type=int, default=930000)
    parser.add_argument("--holdout-seed", type=int, default=940000)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--scenario",
        type=Path,
        help="learn only on this scenario JSON for --runs runs (long-run stability)",
    )
    parser.add_argument(
        "--resume",
        type=Path,
        help="with --scenario: continue from a saved neural_online/fleet checkpoint JSON",
    )
    parser.add_argument("--exploration-offset", type=int, default=0)
    args = parser.parse_args()
    if args.scenario:
        stability(args.scenario, args.runs, args.output, args.resume, args.exploration_offset)
        return

    scenes = layouts(args.seed, args.layouts)
    holdout = layouts(args.holdout_seed, args.layouts)
    online = OnlineLearning(MemoryRepository())
    initial = online.current()
    before = [evaluate(initial, scene) for scene in scenes]
    holdout_before = [evaluate(initial, scene) for scene in holdout]
    print("before", summary(before), summary(holdout_before), flush=True)
    curve = []
    for run in range(args.runs):
        for index, scene in enumerate(scenes):
            result = {"run": run + 1, "layout": index, **learning_run(online, scene, run)}
            curve.append(result)
            print(json.dumps(result), flush=True)
    after = [evaluate(online.current(), scene) for scene in scenes]
    holdout_after = [evaluate(online.current(), scene) for scene in holdout]
    print("after", summary(after), summary(holdout_after), flush=True)
    report = {
        "initial_model": initial.id,
        "learned_model": online.current().id,
        "updates": online.updates,
        "learned_samples": online.samples,
        "exploration": EXPLORATION,
        **settings(),
        "rewards": {
            "step_cost": STEP_COST,
            "goal_bonus": GOAL_BONUS,
            "conflict_penalty": CONFLICT_PENALTY,
            "traffic_penalty": TRAFFIC_PENALTY,
            "horizon": HORIZON,
            "gamma": GAMMA,
        },
        "seeds": [scene.seed for scene in scenes],
        "holdout_seeds": [scene.seed for scene in holdout],
        "python": platform.python_version(),
        "before": {"summary": summary(before), "runs": before},
        "learning": curve,
        "after": {"summary": summary(after), "runs": after},
        "holdout_before": {"summary": summary(holdout_before), "runs": holdout_before},
        "holdout_after": {"summary": summary(holdout_after), "runs": holdout_after},
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
