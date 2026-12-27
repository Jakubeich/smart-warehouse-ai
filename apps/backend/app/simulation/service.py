import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from statistics import fmean
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from app.core.generator import layout_key
from app.domain.models import Point, Scenario, SimulationState, TrainingAttempt, TrainingLoop
from app.neural.online import (
    EXPLORATION,
    UPDATE_TICKS,
    Experience,
    ExperienceBuffer,
    LearningCommit,
    OnlineLearning,
)
from app.persistence.database import Repository
from app.simulation.engine import Engine

TERMINAL = {"COMPLETED", "FAILED", "STOPPED"}
TRAINING_RESTART_DELAY = 2.0
SNAPSHOT_INTERVAL = 0.05
MAX_UPDATE_SAMPLES = 4096
PROGRESS_POINTS = 150
KEPT_RUN_CURVES = 30
KEPT_UPDATES = 400


@dataclass
class RunProgress:
    """Measured progress of one run, sampled so a long run keeps a bounded curve."""

    run: int
    attempt: int | None
    status: str = "READY"
    stride: int = 1
    points: list[dict[str, int]] = field(default_factory=list)

    def add(self, point: dict[str, int], *, final: bool = False) -> None:
        if self.points and self.points[-1]["tick"] == point["tick"]:
            self.points[-1] = point
        elif final or point["tick"] % self.stride == 0:
            self.points.append(point)
        if len(self.points) > 2 * PROGRESS_POINTS:
            self.points = [*self.points[:-1:2], self.points[-1]]
            self.stride *= 2

    def view(self) -> dict[str, object]:
        return {
            "run": self.run,
            "attempt": self.attempt,
            "status": self.status,
            "points": list(self.points),
        }


class SimulationSession:
    def __init__(
        self,
        scenario: Scenario,
        repository: Repository,
        online: OnlineLearning,
    ):
        self.online = online
        self.retry_samples: list[Experience] = []
        # A weight update or a run's outcome is not in the database yet and will be retried.
        self.save_pending = False
        self.last_update_tick = 0
        self.attempt_updates = 0
        self.attempt_samples = 0
        self.training_invalid = False
        self.restart_training_at: float | None = None
        self.run_index = 0
        self.result_recorded = False
        self.progress = RunProgress(run=1, attempt=None)
        self.finished_progress: deque[RunProgress] = deque(maxlen=KEPT_RUN_CURVES)
        self.first_progress: RunProgress | None = None
        self.update_log: deque[dict[str, object]] = deque(maxlen=KEPT_UPDATES)
        scenario = scenario.model_copy(deep=True)
        scenario.config.control = "neural"
        scenario.config.neural_model_id = None
        scenario.config.ml_model_id = None
        self.layout = layout_key(scenario.warehouse)
        self.engine = self.new_engine(scenario, str(uuid4()))
        self.update_learning_status()
        self.repository = repository
        self.lock = asyncio.Lock()
        self.closed = asyncio.Event()
        self.clients: set[asyncio.Queue[dict[str, object]]] = set()
        self.motion_frames: deque[tuple[int, list[Point]]] = deque(maxlen=32)
        self.last_snapshot_at = 0.0
        self.task: asyncio.Task[None] | None = None
        self.persisted = False
        self.persistence_warning = False

    def new_engine(self, scenario: Scenario, simulation_id: str) -> Engine:
        return Engine(
            scenario,
            simulation_id,
            policy=self.online.current(),
            experience=ExperienceBuffer(),
            exploration=EXPLORATION,
            exploration_seed=scenario.seed * 7919 + self.run_index,
        )

    def sync_policy(self) -> None:
        policy = self.online.current()
        self.engine.policy = policy
        self.engine.state.config.neural_model_id = policy.id
        self.update_learning_status()

    def update_learning_status(self) -> None:
        summary = self.online.summary()
        self.engine.state.neural_updates = summary["updates"]
        self.engine.state.neural_learned_samples = summary["learned_samples"]

    async def learn(self, *, flush: bool = False) -> None:
        experience = self.engine.experience
        assert experience is not None
        state = self.engine.state
        if not flush and state.tick - self.last_update_tick < UPDATE_TICKS:
            return
        self.last_update_tick = state.tick
        fresh = experience.drain(final=state.status in TERMINAL)
        samples = (self.retry_samples + ([] if self.training_invalid else fresh))[
            -MAX_UPDATE_SAMPLES:
        ]
        result = self.result() if state.status in TERMINAL and not self.result_recorded else None
        if samples or result:
            commit = await asyncio.to_thread(self.online.learn, samples, self.layout, result)
            if commit is None:
                self.retry_samples, self.save_pending = samples, True
                return
            self.retry_samples, self.save_pending = [], False
            self.result_recorded = self.result_recorded or result is not None
            if commit.stats:
                if commit.stats.accepted:
                    self.attempt_samples += len(samples)
                    self.attempt_updates += 1
                self.log_update(samples, commit)
        # After a rollback this already is the restored policy, for the next run.
        self.sync_policy()

    def forget_learning(self) -> None:
        """Drop everything learned or shown before the shared network was reset."""
        self.engine.experience = ExperienceBuffer()
        self.retry_samples, self.save_pending = [], False
        # An outcome that was still waiting to be saved belongs to the forgotten network.
        self.result_recorded = self.engine.state.status in TERMINAL
        self.attempt_updates = self.attempt_samples = 0
        self.update_log.clear()
        self.finished_progress.clear()
        self.first_progress = None
        self.sync_policy()

    def log_update(self, samples: list[Experience], commit: LearningCommit) -> None:
        """Summarise the rewards one weight update learned from."""

        def mean(kind: str) -> float | None:
            rewards = [sample.reward for sample in samples if sample.kind == kind]
            return round(fmean(rewards), 4) if rewards else None

        stats = commit.stats
        assert stats is not None
        self.update_log.append(
            {
                "update": commit.updates,
                "run": self.progress.run,
                "tick": self.engine.state.tick,
                "samples": len(samples),
                "move_return": mean("move"),
                "dispatch_reward": mean("dispatch"),
                "conflicts": sum(sample.kind == "conflict" for sample in samples),
                "accepted": stats.accepted,
                "kl": round(stats.kl, 6),
                "step": stats.step,
                "saturated": round(stats.saturated, 4),
            }
        )

    def progress_point(self) -> dict[str, int]:
        state, engine = self.engine.state, self.engine
        return {
            "tick": state.tick,
            "completed": state.metrics.completed_tasks,
            "steps": sum(robot.distance for robot in state.robots),
            "waiting": state.metrics.total_waiting,
            "collision_attempts": state.neural_rejections,
            "decisions": engine.motion_decisions,
            "followed": engine.motion_followed,
            "explored": engine.motion_explored,
        }

    def track_progress(self) -> None:
        state = self.engine.state
        self.progress.status = state.status
        self.progress.add(self.progress_point(), final=state.status in TERMINAL)

    def learning_view(self) -> dict[str, object]:
        """Live learning evidence for this simulation and its warehouse layout."""
        state = self.engine.state
        history = self.online.overview()["history"]
        return {
            "simulation_id": state.id,
            "layout": self.layout,
            "model_id": self.engine.policy.id if self.engine.policy else None,
            "updates": self.online.summary()["updates"],
            "update_ticks": UPDATE_TICKS,
            "exploration": EXPLORATION,
            "layout_learning": self.online.layout_view(self.layout),
            "runs": [entry for entry in history if entry.get("simulation_id") == state.id],
            "layout_runs": [
                entry
                for entry in history
                if entry.get("layout") == self.layout and entry.get("simulation_id") != state.id
            ],
            "current": self.progress.view(),
            "references": self.reference_runs(),
            "weight_updates": list(self.update_log),
        }

    def reference_runs(self) -> list[dict[str, object]]:
        """The first, the best and the previous finished run, to compare the live one with."""
        finished = list(self.finished_progress)
        if not finished or self.first_progress is None:
            return []

        def rank(progress: RunProgress) -> tuple[bool, int]:
            last = progress.points[-1]
            completed = progress.status == "COMPLETED"
            return (not completed, last["tick"] if completed else -last["completed"])

        picks = [
            ("first", self.first_progress),
            ("best", min(finished, key=rank)),
            ("previous", finished[-1]),
        ]
        references: dict[int, dict[str, object]] = {}
        for role, progress in picks:
            entry = references.setdefault(id(progress), {**progress.view(), "roles": []})
            roles = entry["roles"]
            assert isinstance(roles, list)
            roles.append(role)
        return list(references.values())

    def result(self) -> dict[str, object]:
        """Measured outcome of the finished run for the learning curve."""
        state = self.engine.state
        return {
            "simulation_id": state.id,
            "run": self.progress.run,
            "layout": self.layout,
            "name": state.name,
            "status": state.status,
            "valid": not self.training_invalid,
            "ticks": state.tick,
            "delivered": state.metrics.completed_tasks,
            "tasks": len(state.tasks),
            "robots": len(state.robots),
            "steps": sum(robot.distance for robot in state.robots),
            "waiting": state.metrics.total_waiting,
            "collision_attempts": state.neural_rejections,
            "network_decisions": self.engine.motion_decisions,
            "network_followed": self.engine.motion_followed,
            "search_limits": self.engine.motion_search_limits,
            "training_attempt": state.training_loop.attempt if state.training_loop else None,
            "error": state.error,
        }

    def reset_engine(self, training: TrainingLoop | None = None) -> None:
        previous = self.engine.state
        initial = self.engine.initial.model_copy(deep=True)
        initial.config.neural_model_id = None
        self.run_index += 1
        self.result_recorded = False
        if self.progress.points:
            self.finished_progress.append(self.progress)
            self.first_progress = self.first_progress or self.progress
        self.progress = RunProgress(
            run=self.run_index + 1, attempt=training.attempt if training else None
        )
        self.engine = self.new_engine(initial, previous.id)
        self.last_update_tick = 0
        self.attempt_updates = 0
        self.attempt_samples = 0
        self.training_invalid = False
        self.motion_frames.clear()
        self.restart_training_at = None
        self.update_learning_status()
        state = self.engine.state
        state.sequence, state.speed = previous.sequence, previous.speed
        state.training_loop = training
        self.persisted = self.persistence_warning = False
        self.engine.emit("SIMULATION_RESET", "Scenario reset to its initial state")

    def start_run(self) -> None:
        self.engine.state.status = "RUNNING"
        self.engine.emit("SIMULATION_STARTED", "Simulation running")
        if not self.progress.points:
            self.track_progress()

    def record_training_result(self) -> None:
        state = self.engine.state
        training = state.training_loop
        if not training or not training.active or self.save_pending:
            return
        if state.status != "COMPLETED" and state.status != "FAILED":
            return
        if training.finished_attempts == training.attempt:
            return
        training.best_completed_tasks = max(
            training.best_completed_tasks, state.metrics.completed_tasks
        )
        training.last_result = TrainingAttempt(
            status=state.status,
            ticks=state.tick,
            completed_tasks=state.metrics.completed_tasks,
            model_updates=self.attempt_updates,
            checkpoint=(
                "invalid_run"
                if self.training_invalid
                else "saved"
                if self.attempt_samples
                else "kept"
            ),
            error=state.error,
        )
        training.finished_attempts = training.attempt
        self.restart_training_at = asyncio.get_running_loop().time() + TRAINING_RESTART_DELAY

    def end_training_view(self) -> None:
        self.engine.state.training_loop = None

    async def publish(self) -> dict[str, object]:
        self.engine.state.sequence += 1
        # Keep the manual run archive independent of repeated training attempts.
        if (
            self.engine.state.status in TERMINAL
            and not self.persisted
            and self.engine.state.training_loop is None
        ):
            try:
                await asyncio.to_thread(
                    self.repository.save,
                    "run",
                    self.engine.state.id,
                    self.engine.state.model_dump(mode="json"),
                )
                self.persisted = True
                if self.persistence_warning:
                    self.engine.emit("PERSISTENCE_RECOVERED", "Run saved after database recovery")
                    self.persistence_warning = False
            except SQLAlchemyError as exc:
                logging.getLogger("warehouse").error(
                    json.dumps(
                        {
                            "event": "run_save_failed",
                            "simulation_id": self.engine.state.id,
                            "type": type(exc).__name__,
                        }
                    )
                )
                if not self.persistence_warning:
                    self.engine.emit(
                        "SIMULATION_ERROR",
                        "Run could not be saved. Export the snapshot; database save will retry.",
                    )
                    self.persistence_warning = True
        self.last_snapshot_at = asyncio.get_running_loop().time()
        payload = self.snapshot()
        for client in self.clients:
            if client.full():
                client.get_nowait()
            client.put_nowait(payload)
        return payload

    def snapshot(self) -> dict[str, object]:
        state = self.engine.state
        payload = state.model_dump(mode="json")
        if self.motion_frames:
            payload["view_motion"] = {
                "episode": self.engine.episode_id,
                "frames": list(self.motion_frames),
            }
        return {
            "version": 1,
            "type": "STATE_SNAPSHOT",
            "sequence": state.sequence,
            "state": payload,
        }

    async def step(self) -> None:
        state = self.engine.state
        before = state.tick

        def advance() -> None:
            # Another simulation may have updated or rolled back the shared weights.
            if self.online.current() is not self.engine.policy:
                self.sync_policy()
            self.engine.step()

        await asyncio.to_thread(advance)
        if state.tick > before:
            self.motion_frames.append((state.tick, [r.position for r in state.robots]))
        self.track_progress()

    async def tick_loop(self) -> None:
        clock = asyncio.get_running_loop().time
        try:
            while True:
                async with self.lock:
                    started = clock()
                    state = self.engine.state
                    training = state.training_loop
                    running = state.status == "RUNNING"
                    if running:
                        try:
                            await self.step()
                        except Exception as exc:
                            self.training_invalid = True
                            self.engine.fail(f"Simulation error: {type(exc).__name__}: {exc}")
                        terminal = state.status in TERMINAL
                        await self.learn(flush=terminal)
                        if terminal:
                            self.record_training_result()
                        if terminal or (
                            self.clients and clock() - self.last_snapshot_at >= SNAPSHOT_INTERVAL
                        ):
                            await self.publish()
                    elif (
                        training
                        and training.active
                        and self.restart_training_at is not None
                        and clock() >= self.restart_training_at
                    ):
                        training.attempt += 1
                        self.reset_engine(training)
                        self.start_run()
                        await self.publish()
                    elif self.save_pending or (
                        state.status in TERMINAL and not self.persisted and training is None
                    ):
                        await self.learn(flush=True)
                        self.record_training_result()
                        await self.publish()
                    state = self.engine.state
                    if self.persistence_warning or self.save_pending:
                        delay = 5.0
                    elif state.status == "RUNNING":
                        # Speed is the target period, including the work to execute the step.
                        elapsed = clock() - started if running else 0.0
                        delay = max(0.0, 0.35 / state.speed - elapsed)
                    else:
                        delay = SNAPSHOT_INTERVAL
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

    async def control(self, action: str) -> SimulationState:
        async with self.lock:
            state = self.engine.state
            training = state.training_loop
            if action == "training-start":
                if not training or not training.active:
                    await self.learn(flush=True)
                    if self.save_pending:
                        raise ValueError("Training progress could not be saved. Try again.")
                    self.reset_engine(TrainingLoop())
                    self.start_run()
            elif action == "reset":
                await self.learn(flush=True)
                if self.save_pending:
                    raise ValueError("Training progress could not be saved. Try again.")
                self.reset_engine()
            elif action == "start":
                if state.status in TERMINAL:
                    raise ValueError("Reset a finished run before starting it again")
                if training and not training.active:
                    self.end_training_view()
                self.start_run()
            elif action in {"pause", "training-stop"}:
                await self.learn(flush=True)
                if training and training.active:
                    self.record_training_result()
                    training.active = False
                    self.restart_training_at = None
                if state.status == "RUNNING" and (action == "pause" or training is not None):
                    state.status = "PAUSED"
                    self.engine.emit("SIMULATION_PAUSED", "Simulation paused")
            elif action == "step":
                if state.status == "RUNNING":
                    raise ValueError("Pause before single stepping")
                if state.status in TERMINAL:
                    raise ValueError("Reset a finished simulation before stepping")
                self.end_training_view()
                state.status = "PAUSED"
                await self.step()
                await self.learn(flush=state.status in {"COMPLETED", "FAILED"})
            elif action == "stop":
                if training:
                    training.active = False
                    self.restart_training_at = None
                state.status = "STOPPED"
                self.engine.emit("SIMULATION_STOPPED", "Simulation stopped by user")
                await self.learn(flush=True)
            else:
                raise ValueError("Unknown simulation action")
            await self.publish()
            return self.engine.state.model_copy(deep=True)
