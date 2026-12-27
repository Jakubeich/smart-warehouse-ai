"""Reinforcement learning of the fleet network from every live run.

The network scores candidate actions. Its softmax over one decision's candidates is the
policy. Each live run records, for every decision, all candidates, the chosen one and
the reward that followed. Every ``UPDATE_TICKS`` ticks and at the end of a run the
weights move along the policy gradient (REINFORCE with a running baseline):

* motion: progress toward the goal minus a per-tick time cost, plus a goal bonus,
  summed over the next ``HORIZON`` ticks with discount ``GAMMA``. The return is compared
  with what an unobstructed shortest route would earn from the same place, so a choice
  is judged by what it lost and not by how close to its goal the robot already was;
* collision attempts: a proposal the central validator had to reject is penalised;
* dispatch: share of the measured trip that did useful work (carrying, loading or
  charging, without the empty drive there), so a nearby task or charger reached without
  delay is reinforced; a choice left unfinished when a run fails is penalised.

The updated weights are saved in PostgreSQL and used from the next tick on by every
running simulation and by all later runs.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray
from sqlalchemy.exc import SQLAlchemyError

from app.neural.policy import NeuralPolicy, load_policy, overview

UPDATE_TICKS = 64
HORIZON = 12
GAMMA = 0.9
STEP_COST = 0.2
GOAL_BONUS = 1.5
CONFLICT_PENALTY = 1.0
# Part of the return too, so routes that lead into contested cells earn less.
TRAFFIC_PENALTY = 1.0
FAILED_DISPATCH = -1.0
LEARNING_RATE = 0.01
# Step size shrinks with the updates already learned on a layout, so the weights settle
# instead of drifting: rate / sqrt(1 + updates / RATE_DECAY_UPDATES), at least MIN_RATE.
RATE_DECAY_UPDATES = 500
MIN_RATE = 0.002
# Trust region: one update may change the policy by at most this mean KL divergence per
# decision; a larger step is halved until it fits. Typical steps are 1e-4 to 4e-4.
MAX_KL = 0.0005
LINE_SEARCH_STEPS = 8
# Rollback to trusted weights. Weights become trusted on a layout after TRUST_STREAK
# completed runs in a row; up to MAX_CHECKPOINTS are kept, longest streak first. After
# ROLLBACK_FAILURES failed runs in a row, or when fewer than MIN_RELIABILITY of the last
# RELIABILITY_WINDOW runs completed on a layout that was completed before, learning
# continues from the best trusted weights. Restored weights that fail ROLLBACK_FAILURES
# times before completing again, or that were restored MAX_RESTORES times, are discarded.
# Without trusted weights, a layout starts over from the pretrained weights when its
# restored weights were just discarded or its recent runs are unreliable as above.
ROLLBACK_FAILURES = 3
TRUST_STREAK = 3
MAX_CHECKPOINTS = 3
MAX_RESTORES = 3
RELIABILITY_WINDOW = 15
MIN_RELIABILITY = 1 / 3
MAX_LAYOUT_RECORDS = 16
ANCHOR = 0.0005
MAX_GRADIENT_NORM = 1.0
ADVANTAGE_CLIP = 3.0
BASELINE_DECAY = 0.98
# Explored moves are really driven. With 2 % or more, 32 robots on a 64x64 map kept jamming
# and the network did not learn its way out (docs/experiments/neural-online-rl/report.md).
EXPLORATION = 0.01
# A decision is saturated when one candidate has more than this softmax probability.
SATURATED = 0.999
# Softmax temperature of the learned policy. Scores of the pretrained network differ by
# several units, so a temperature above one keeps greedy choices learnable.
TEMPERATURE = 3.0
MAX_HISTORY = 400
CHECKPOINT_KIND = "neural_online"
CHECKPOINT_KEY = "fleet"

Kind = Literal["move", "dispatch", "conflict"]
Candidates = tuple[tuple[float, ...], ...]


@dataclass(frozen=True)
class Experience:
    """One decision: every candidate the network scored, the chosen index and its return."""

    candidates: Candidates
    chosen: int
    reward: float
    kind: Kind
    # Return an unobstructed shortest route would have earned from the same place.
    reference: float = 0.0


@dataclass
class _Step:
    candidates: Candidates
    chosen: int
    reward: float
    distance: int | None = None


@dataclass
class _Dispatch:
    candidates: Candidates
    chosen: int
    tick: int
    useful_ticks: float


def discounted(rewards: Sequence[float]) -> float:
    total = 0.0
    for reward in reversed(rewards):
        total = reward + GAMMA * total
    return total


def ideal_return(distance: int | None, steps: int) -> float:
    """Return of ``steps`` ticks on an unobstructed shortest route ``distance`` cells long."""
    if distance is None:
        return 0.0
    moves = min(distance, steps)
    rewards = [1 - STEP_COST] * moves
    if moves and moves == distance:
        rewards[-1] += GOAL_BONUS
    return discounted(rewards)


@dataclass
class ExperienceBuffer:
    """Experience of one run, turned into returns once enough future ticks are known."""

    ready: list[Experience] = field(default_factory=list)
    traces: dict[str, list[_Step]] = field(default_factory=dict)
    pending: dict[str, _Dispatch] = field(default_factory=dict)

    def motion(
        self,
        robot_id: str,
        candidates: Candidates,
        chosen: int,
        reward: float,
        *,
        arrived: bool,
        distance: int | None = None,
    ) -> None:
        trace = self.traces.setdefault(robot_id, [])
        trace.append(_Step(candidates, chosen, reward, distance))
        if arrived:
            self._flush(robot_id)
        elif len(trace) >= HORIZON:
            first = trace.pop(0)
            rewards = [first.reward, *(step.reward for step in trace[: HORIZON - 1])]
            self._returned(first, rewards)

    def _flush(self, robot_id: str) -> None:
        trace = self.traces.pop(robot_id, [])
        for index, step in enumerate(trace):
            rewards = [s.reward for s in trace[index : index + HORIZON]]
            self._returned(step, rewards)

    def _returned(self, step: _Step, rewards: list[float]) -> None:
        self.ready.append(
            Experience(
                step.candidates,
                step.chosen,
                discounted(rewards),
                "move",
                ideal_return(step.distance, len(rewards)),
            )
        )

    def conflict(self, candidates: Candidates, chosen: int) -> None:
        self.ready.append(Experience(candidates, chosen, -CONFLICT_PENALTY, "conflict"))

    def dispatch_started(
        self, robot_id: str, candidates: Candidates, chosen: int, tick: int, useful: float
    ) -> None:
        self.pending[robot_id] = _Dispatch(candidates, chosen, tick, useful)

    def dispatch_finished(self, robot_id: str, tick: int) -> None:
        if entry := self.pending.pop(robot_id, None):
            ratio = entry.useful_ticks / max(tick - entry.tick, 1)
            self.ready.append(
                Experience(entry.candidates, entry.chosen, min(1.0, ratio), "dispatch")
            )

    def dispatch_failed(self) -> None:
        for entry in self.pending.values():
            self.ready.append(
                Experience(entry.candidates, entry.chosen, FAILED_DISPATCH, "dispatch")
            )
        self.pending.clear()

    def drain(self, *, final: bool = False) -> list[Experience]:
        if final:
            for robot_id in list(self.traces):
                self._flush(robot_id)
        samples, self.ready = self.ready, []
        return samples


@dataclass
class Baseline:
    mean: float = 0.0
    variance: float = 1.0
    count: int = 0

    def advantages(self, returns: NDArray[np.float64]) -> NDArray[np.float64]:
        if not self.count:
            self.mean, self.variance = float(returns.mean()), float(returns.var()) or 1.0
        advantage = (returns - self.mean) / np.sqrt(self.variance + 1e-6)
        for value in returns:
            self.mean = BASELINE_DECAY * self.mean + (1 - BASELINE_DECAY) * float(value)
            delta = float(value) - self.mean
            self.variance = BASELINE_DECAY * self.variance + (1 - BASELINE_DECAY) * delta * delta
        self.count += len(returns)
        clipped: NDArray[np.float64] = np.clip(advantage, -ADVANTAGE_CLIP, ADVANTAGE_CLIP)
        return clipped


def new_layout_record() -> dict[str, Any]:
    return {
        "updates": 0,
        "failures": 0,
        "rollbacks": 0,
        "restarts": 0,
        "streak": 0,
        "streak_ticks": [],
        "streak_id": 0,
        "checkpoints": [],
        "restored": None,
        "recent": [],
        "completed_before": False,
    }


def layout_record(stored: dict[str, Any] | None) -> dict[str, Any]:
    """A layout record in the current format; an older single-run "best" is not trusted."""
    record = new_layout_record()
    if stored:
        record.update({key: value for key, value in stored.items() if key in record})
    record["checkpoints"] = list(record["checkpoints"])
    return record


def judge_run(
    record: dict[str, Any], *, completed: bool, ticks: int, candidate: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[str]]:
    """Update a layout record with one run's outcome.

    ``candidate`` describes the current weights (``model``, ``model_id``, ``updates``).
    Returns the weights to continue from (a checkpoint, ``{"seed": True}`` or None to keep
    the current ones) and the ids of discarded checkpoints. Mutates ``record``.
    """
    rejected: list[str] = []
    recent = [*record["recent"], completed][-RELIABILITY_WINDOW:]
    record["recent"] = recent
    if completed:
        record["failures"] = 0
        record["restored"] = None
        record["completed_before"] = True
        if record["streak"] == 0:
            record["streak_id"] += 1
        record["streak"] += 1
        record["streak_ticks"] = [*record["streak_ticks"], ticks]
        if record["streak"] >= TRUST_STREAK:
            checkpoint = {
                **candidate,
                "streak": record["streak"],
                "ticks": round(sum(record["streak_ticks"]) / record["streak"]),
                "streak_id": record["streak_id"],
                "restores": 0,
            }
            others = [c for c in record["checkpoints"] if c["streak_id"] != record["streak_id"]]
            record["checkpoints"] = sorted(
                [*others, checkpoint], key=lambda c: (-c["streak"], c["ticks"])
            )[:MAX_CHECKPOINTS]
        return None, rejected

    record["streak"], record["streak_ticks"] = 0, []
    record["failures"] += 1
    unreliable = (
        record["completed_before"]
        and len(recent) == RELIABILITY_WINDOW
        and sum(recent) < MIN_RELIABILITY * RELIABILITY_WINDOW
    )
    if record["failures"] < ROLLBACK_FAILURES and not unreliable:
        return None, rejected
    record["failures"] = 0
    checkpoints = record["checkpoints"]
    if record["restored"] is not None:
        # The restored weights failed again before completing a run: they are not reliable.
        rejected.append(record["restored"])
    while checkpoints and (
        checkpoints[0]["model_id"] in rejected or checkpoints[0]["restores"] >= MAX_RESTORES
    ):
        if checkpoints[0]["model_id"] not in rejected:
            rejected.append(checkpoints[0]["model_id"])
        checkpoints = checkpoints[1:]
    record["checkpoints"] = [c for c in checkpoints if c["model_id"] not in rejected]
    if record["checkpoints"]:
        best = {**record["checkpoints"][0]}
        best["restores"] += 1
        record["checkpoints"] = [best, *record["checkpoints"][1:]]
        record["restored"] = best["model_id"]
        record["rollbacks"] += 1
        target: dict[str, Any] | None = best
    elif rejected or unreliable:
        # Nothing trusted is left: start this layout over from the pretrained weights.
        record["restored"] = None
        record["restarts"] += 1
        record["completed_before"] = False
        target = {"seed": True}
    else:
        return None, rejected
    record["recent"] = []
    return target, rejected


@dataclass
class UpdateStats:
    samples: int
    mean_return: float
    gradient_norm: float
    kl: float = 0.0
    step: float = 1.0
    # Share of the decisions with a choice where one candidate is all but certain.
    saturated: float = 0.0
    # False when no step satisfied the trust region and the weights stayed as they were.
    accepted: bool = True


@dataclass(frozen=True)
class LearningCommit:
    """What one saved call of ``OnlineLearning.learn`` led to."""

    policy: NeuralPolicy
    updates: int
    stats: UpdateStats | None


def layout_rate(updates: int) -> float:
    """Learning rate after ``updates`` updates learned on one layout."""
    return max(MIN_RATE, LEARNING_RATE / float(np.sqrt(1 + updates / RATE_DECAY_UPDATES)))


def _probabilities(
    layers: Sequence[tuple[NDArray[np.float64], NDArray[np.float64]]],
    rows: NDArray[np.float64],
    segment: NDArray[np.intp],
    count: int,
) -> tuple[list[NDArray[np.float64]], NDArray[np.float64]]:
    """Hidden activations and the softmax over each decision's candidates."""
    activations = [rows]
    for weights, bias in layers[:-1]:
        activations.append(np.maximum(activations[-1] @ weights + bias, 0))
    weights, bias = layers[-1]
    scores = (activations[-1] @ weights + bias).ravel() / TEMPERATURE
    peak = np.full(count, -np.inf)
    np.maximum.at(peak, segment, scores)
    exp = np.exp(scores - peak[segment])
    total = np.zeros(count)
    np.add.at(total, segment, exp)
    return activations, exp / total[segment]


def policy_gradient(
    policy: NeuralPolicy,
    seed: NeuralPolicy,
    samples: Sequence[Experience],
    baselines: dict[str, Baseline],
    *,
    rate: float | None = None,
    max_kl: float | None = MAX_KL,
    exploration: float = EXPLORATION,
) -> tuple[NeuralPolicy, UpdateStats]:
    """One REINFORCE step on the softmax over each decision's candidates.

    The fleet does not sample from the softmax: it takes the best-scored candidate and,
    with probability ``exploration``, a uniformly chosen one. A choice that turned out
    worse than usual (negative advantage) is weighted by the truncated importance ratio
    min(1, p / b) of the chosen candidate, where p is its softmax probability and b the
    probability that the fleet's rule chose it. Without the weight, explored candidates
    the network all but rules out are learned from as often as likely ones: their mostly
    negative advantages push their scores down without limit, the softmax saturates and
    stops responding to rewards. A choice that turned out better keeps its full weight:
    an explored candidate that beat the network's own pick is what it should learn.

    With ``max_kl`` the step is halved until the mean KL divergence between the old and
    the new policy on these decisions is within the limit (a backtracking trust region).
    If no tried step fits, ``policy`` itself is returned and the stats are not accepted.
    """
    rate = LEARNING_RATE if rate is None else rate
    advantages = np.zeros(len(samples))
    for kind in ("move", "dispatch"):
        index = [i for i, sample in enumerate(samples) if sample.kind == kind]
        if index:
            returns = np.asarray([samples[i].reward - samples[i].reference for i in index])
            advantages[index] = baselines.setdefault(kind, Baseline()).advantages(returns)
    for i, sample in enumerate(samples):
        if sample.kind == "conflict":
            advantages[i] = sample.reward
    rows = np.asarray([row for sample in samples for row in sample.candidates], dtype=np.float64)
    segment = np.repeat(np.arange(len(samples)), [len(sample.candidates) for sample in samples])
    starts = np.concatenate(([0], np.cumsum([len(sample.candidates) for sample in samples])[:-1]))

    activations, probability = _probabilities(policy.layers, rows, segment, len(samples))
    picked = starts + np.asarray([sample.chosen for sample in samples])
    chosen = np.zeros(len(rows))
    chosen[picked] = 1.0
    sizes = np.asarray([len(sample.candidates) for sample in samples], dtype=np.float64)
    top = np.full(len(samples), -np.inf)
    np.maximum.at(top, segment, probability)
    greedy = probability[picked] >= top - 1e-12
    behaviour = np.where(
        sizes > 1, (1 - exploration) * greedy + exploration / np.maximum(sizes, 1), 1.0
    )
    ratio = np.minimum(1.0, probability[picked] / behaviour)
    advantages = np.where(advantages < 0, advantages * ratio, advantages)
    choices = sizes > 1
    saturated = float(np.mean(top[choices] > SATURATED)) if choices.any() else 0.0
    # d(-A log p_chosen)/d score = -A (1[chosen] - p), averaged over decisions.
    error = (-(advantages[segment]) * (chosen - probability) / (TEMPERATURE * len(samples)))[
        :, None
    ]

    gradients: list[tuple[NDArray[np.float64], NDArray[np.float64]]] = []
    for i in reversed(range(len(policy.layers))):
        layer_weights, _ = policy.layers[i]
        gradients.append((activations[i].T @ error, error.sum(axis=0)))
        if i:
            error = (error @ layer_weights.T) * (activations[i] > 0)
    gradients.reverse()
    norm = float(np.sqrt(sum((dw**2).sum() + (db**2).sum() for dw, db in gradients)))
    scale = rate / max(1.0, norm / MAX_GRADIENT_NORM)

    def stepped(fraction: float) -> list[tuple[NDArray[np.float64], NDArray[np.float64]]]:
        layers = []
        for (layer_weights, layer_bias), (seed_weights, seed_bias), (dw, db) in zip(
            policy.layers, seed.layers, gradients, strict=True
        ):
            # A weak pull toward the pretrained weights limits forgetting between layouts.
            layers.append(
                (
                    layer_weights
                    - fraction * (scale * dw + rate * ANCHOR * (layer_weights - seed_weights)),
                    layer_bias - fraction * (scale * db + rate * ANCHOR * (layer_bias - seed_bias)),
                )
            )
        return layers

    def divergence(layers: list[tuple[NDArray[np.float64], NDArray[np.float64]]]) -> float:
        _, updated = _probabilities(layers, rows, segment, len(samples))
        terms = probability * (np.log(probability + 1e-12) - np.log(updated + 1e-12))
        per_decision = np.zeros(len(samples))
        np.add.at(per_decision, segment, terms)
        return float(per_decision.mean())

    fraction = 1.0
    layers = stepped(fraction)
    kl = divergence(layers)
    if max_kl is not None:
        for _ in range(LINE_SEARCH_STEPS):
            if kl <= max_kl:
                break
            fraction /= 2
            layers = stepped(fraction)
            kl = divergence(layers)
    # Written so that a divergence that is not a number is rejected too.
    accepted = max_kl is None or kl <= max_kl
    training = {
        **seed.training,
        "status": "online_reinforcement",
        "initial_model_id": seed.id,
    }
    stats = UpdateStats(
        len(samples),
        float(np.mean([sample.reward for sample in samples])),
        norm,
        kl,
        fraction if accepted else 0.0,
        saturated,
        accepted,
    )
    if not accepted:
        return policy, stats
    return NeuralPolicy.from_layers(layers, training), stats


class OnlineLearning:
    """The shared fleet network, updated in place from the experience of every run."""

    def __init__(self, repository: Any):
        self.repository = repository
        self.seed = load_policy()
        self._policy = self.seed
        self.updates = 0
        self.samples = 0
        self.baselines: dict[str, Baseline] = {}
        self.history: list[dict[str, Any]] = []
        # Per layout: updates learned there, consecutive failures, rollbacks and the
        # best measured weights.
        self.layouts: dict[str, dict[str, Any]] = {}
        self.lock = Lock()

    def restore(self) -> None:
        checkpoint = self.repository.get(CHECKPOINT_KIND, CHECKPOINT_KEY)
        if not checkpoint or checkpoint.get("initial_model_id") != self.seed.id:
            return
        with self.lock:
            self._policy = NeuralPolicy(checkpoint["model"])
            self.updates = checkpoint["updates"]
            self.samples = checkpoint["samples"]
            self.baselines = {
                kind: Baseline(**values) for kind, values in checkpoint["baselines"].items()
            }
            self.history = checkpoint.get("history", [])
            self.layouts = checkpoint.get("layouts", {})

    def current(self) -> NeuralPolicy:
        # Read without the lock: the reference is replaced in one step after a save, and
        # every simulation checks it before every tick, also while another one is saving.
        return self._policy

    def summary(self) -> dict[str, Any]:
        with self.lock:
            return {
                "id": self._policy.id,
                "initial_model_id": self.seed.id,
                "updates": self.updates,
                "learned_samples": self.samples,
                "update_ticks": UPDATE_TICKS,
                "exploration": EXPLORATION,
                "rollbacks": sum(record["rollbacks"] for record in self.layouts.values()),
                "restarts": sum(record.get("restarts", 0) for record in self.layouts.values()),
            }

    def layout_view(self, layout: str) -> dict[str, Any]:
        """Learning state of one layout, without the stored weights."""
        with self.lock:
            record = layout_record(self.layouts.get(layout))
            checkpoints = record["checkpoints"]
            recent = record["recent"]
            return {
                "rollback_after": ROLLBACK_FAILURES,
                "trust_streak": TRUST_STREAK,
                "updates": record["updates"],
                "learning_rate": layout_rate(record["updates"]),
                "failures": record["failures"],
                "rollbacks": record["rollbacks"],
                "restarts": record["restarts"],
                "reliability": sum(recent) / len(recent) if recent else None,
                "recent_runs": len(recent),
                "trusted": len(checkpoints),
                "best": {key: value for key, value in checkpoints[0].items() if key != "model"}
                if checkpoints
                else None,
            }

    def _layouts_with(self, layout: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        """A copy of the layout records with ``layout`` as the most recent; its record.

        Records are copied one level deep: stored best weights are replaced, never mutated.
        """
        layouts = {key: dict(record) for key, record in self.layouts.items() if key != layout}
        record = layout_record(self.layouts.get(layout))
        layouts[layout] = record
        while len(layouts) > MAX_LAYOUT_RECORDS:
            layouts.pop(next(iter(layouts)))
        return layouts, record

    def overview(self) -> dict[str, Any]:
        with self.lock:
            history = list(self.history)
        return {**overview(), **self.summary(), "history": history}

    def _save(
        self,
        policy: NeuralPolicy,
        updates: int,
        samples: int,
        baselines: dict[str, Baseline],
        history: list[dict[str, Any]],
        layouts: dict[str, dict[str, Any]],
    ) -> None:
        self.repository.save(
            CHECKPOINT_KIND,
            CHECKPOINT_KEY,
            {
                "initial_model_id": self.seed.id,
                "model": policy.artifact,
                "updates": updates,
                "samples": samples,
                "baselines": {
                    kind: {"mean": b.mean, "variance": b.variance, "count": b.count}
                    for kind, b in baselines.items()
                },
                "history": history,
                "layouts": layouts,
            },
        )

    def learn(
        self,
        samples: list[Experience],
        layout: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> LearningCommit | None:
        """Apply one gradient step and, at the end of a run, record its measured outcome.

        Both happen under one lock and in one save, so the outcome is judged with the
        weights this very step produced, never with another simulation's, and a failed
        save (None) leaves everything unchanged: the caller retries the same call.

        On its layout the outcome may make the weights trusted or move learning back to
        trusted or pretrained weights (see ``judge_run``). Runs stopped by the user and
        runs marked ``valid: False`` say nothing about the weights and are only listed.
        """
        with self.lock:
            policy, stats = self._policy, None
            updates, learned = self.updates, self.samples
            baselines, history, layouts = self.baselines, self.history, self.layouts
            record = None
            if not samples and result is None:
                return LearningCommit(policy, updates, None)
            if layout:
                layouts, record = self._layouts_with(layout)
            if samples:
                baselines = {
                    kind: Baseline(b.mean, b.variance, b.count) for kind, b in baselines.items()
                }
                rate = layout_rate(record["updates"]) if record else LEARNING_RATE
                policy, stats = policy_gradient(policy, self.seed, samples, baselines, rate=rate)
                if stats.accepted:
                    updates += 1
                    learned += len(samples)
                    if record:
                        record["updates"] += 1
            if result is not None:
                entry = {
                    **result,
                    "model_id": policy.id,
                    "updates": updates,
                    "finished_at": datetime.now(UTC).isoformat(),
                }
                if (
                    record
                    and result.get("status") in {"COMPLETED", "FAILED"}
                    and result.get("valid", True)
                ):
                    target, rejected = judge_run(
                        record,
                        completed=result["status"] == "COMPLETED",
                        ticks=int(result["ticks"]),
                        candidate={
                            "model": policy.artifact,
                            "model_id": policy.id,
                            "updates": updates,
                        },
                    )
                    if rejected:
                        entry["rejected"] = rejected
                    if target is not None:
                        policy = self.seed if target.get("seed") else NeuralPolicy(target["model"])
                        entry["rolled_back_to"] = policy.id
                        entry["restarted"] = bool(target.get("seed"))
                history = [*history, entry][-MAX_HISTORY:]
            try:
                self._save(policy, updates, learned, baselines, history, layouts)
            except SQLAlchemyError:
                logging.getLogger("warehouse").warning("Neural checkpoint save failed; will retry")
                return None
            self._policy, self.updates, self.samples = policy, updates, learned
            self.baselines, self.history, self.layouts = baselines, history, layouts
            return LearningCommit(policy, updates, stats)

    def reset(self) -> NeuralPolicy:
        """Return to the pretrained weights and forget all online updates and history."""
        with self.lock:
            self._save(self.seed, 0, 0, {}, [], {})
            self._policy, self.updates, self.samples = self.seed, 0, 0
            self.baselines, self.history, self.layouts = {}, [], {}
            return self.seed
