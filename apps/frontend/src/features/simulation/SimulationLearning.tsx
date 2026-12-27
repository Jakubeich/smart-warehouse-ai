import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Bar,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { ErrorPanel, Picker } from "@/components/shared";
import { api, format } from "@/lib/api";
import type { Simulation } from "@/types/domain";
import { LearningCurve, type RunResult } from "./NeuralModelPanel";

export interface ProgressPoint {
  tick: number;
  completed: number;
  steps: number;
  waiting: number;
  collision_attempts: number;
  decisions: number;
  followed: number;
  explored: number;
}
export interface RunProgress {
  run: number;
  attempt: number | null;
  status: string;
  points: ProgressPoint[];
  roles?: ("first" | "best" | "previous")[];
}
export interface WeightUpdate {
  update: number;
  run: number;
  tick: number;
  samples: number;
  move_return: number | null;
  dispatch_reward: number | null;
  conflicts: number;
  kl: number | null;
  step: number | null;
  saturated?: number | null;
}
export interface LayoutLearning {
  rollback_after: number;
  trust_streak: number;
  updates: number;
  learning_rate: number;
  failures: number;
  rollbacks: number;
  restarts: number;
  reliability: number | null;
  recent_runs: number;
  trusted: number;
  best: { model_id: string; streak: number; ticks: number; restores: number } | null;
}
export interface SimulationLearningData {
  simulation_id: string;
  layout: string;
  model_id: string | null;
  updates: number;
  update_ticks: number;
  exploration: number;
  /** Missing from a server without the learning safeguards. */
  layout_learning?: LayoutLearning;
  runs: RunResult[];
  layout_runs: RunResult[];
  current: RunProgress;
  references: RunProgress[];
  weight_updates: WeightUpdate[];
}

const tooltip = { background: "var(--popover)", borderColor: "var(--border)" };
const roleLabels = { first: "první", best: "nejlepší", previous: "předchozí" };
const referenceColors = ["#94a3b8", "#15803d", "#a16207"];

const progressMetrics = {
  completed: {
    label: "Doručené úkoly",
    note: "Čím strmější a dřív končící křivka, tím rychleji flotila úkoly doručuje.",
    value: (point: ProgressPoint) => point.completed,
  },
  steps: {
    label: "Ujeté buňky",
    note: "Kratší trasy znamenají méně ujetých buněk pro stejný počet doručení.",
    value: (point: ProgressPoint) => point.steps,
  },
  collision_attempts: {
    label: "Kolizní návrhy",
    note: "Tahy, které by vedly ke srážce. Validátor je nikdy neprovede, síť za ně dostane trest.",
    value: (point: ProgressPoint) => point.collision_attempts,
  },
  waiting: {
    label: "Čekání",
    note: "Kroky, kdy robot s úkolem stál na místě.",
    value: (point: ProgressPoint) => point.waiting,
  },
  followed: {
    label: "První volba sítě (%)",
    note: "Podíl kroků, kdy robot provedl přesně tah, který síť ohodnotila nejvýš. Zbytek změnil průzkum nebo řešení konfliktů.",
    value: (point: ProgressPoint) =>
      point.decisions ? (point.followed / point.decisions) * 100 : null,
  },
} as const;
type ProgressMetric = keyof typeof progressMetrics;

function runLabel(progress: RunProgress, live = false) {
  const roles = (progress.roles ?? []).map((role) => roleLabels[role]);
  const suffix = live ? "aktuální" : roles.join(", ");
  return `Běh ${progress.run}${suffix ? ` (${suffix})` : ""}`;
}

const mean = (values: number[]) =>
  values.reduce((sum, value) => sum + value, 0) / values.length;

/**
 * Mean of the first and of the latest runs. Exploration makes single runs noisy, so
 * up to three runs on each side are averaged (never overlapping).
 */
function trend(runs: RunResult[], pick: (run: RunResult) => number | null) {
  const values = runs
    .map(pick)
    .filter((value): value is number => value !== null);
  if (!values.length) return null;
  const window = Math.max(1, Math.min(3, Math.floor(values.length / 2)));
  const first = mean(values.slice(0, window));
  const last = mean(values.slice(-window));
  return {
    window,
    first,
    last,
    change: first ? ((last - first) / first) * 100 : 0,
  };
}

function TrendStat({
  label,
  values,
  unit,
}: {
  label: string;
  values: ReturnType<typeof trend>;
  unit?: string;
}) {
  return (
    <div className="learning-stat">
      <span>{label}</span>
      {values ? (
        <>
          <strong>
            {format(values.last, 1)} {unit && <small>{unit}</small>}
          </strong>
          <small>
            {values.window === 1
              ? `první běh ${format(values.first, 1)}`
              : `prvních ${values.window} běhů ${format(values.first, 1)}`}
            {values.first !== values.last && (
              <b className={values.change < 0 ? "good" : "bad"}>
                {" "}
                {values.change > 0 ? "+" : ""}
                {format(values.change, 1)} %
              </b>
            )}
          </small>
        </>
      ) : (
        <strong>–</strong>
      )}
    </div>
  );
}

function RunProgressChart({
  current,
  references,
}: {
  current: RunProgress;
  references: RunProgress[];
}) {
  const [metric, setMetric] = useState<ProgressMetric>("completed");
  const chosen = progressMetrics[metric];
  const series = (progress: RunProgress) =>
    progress.points.map((point) => ({
      tick: point.tick,
      value: chosen.value(point),
    }));
  return (
    <section className="panel chart-panel" data-testid="run-progress">
      <div className="chart-heading">
        <div>
          <h3>Průběh běhu v porovnání s dřívějšími</h3>
          <p>{chosen.note}</p>
        </div>
        <Picker
          label="Sledovaná veličina"
          value={metric}
          onChange={(value) => setMetric(value as ProgressMetric)}
          options={Object.entries(progressMetrics).map(([value, entry]) => ({
            value,
            label: entry.label,
          }))}
        />
      </div>
      <ResponsiveContainer width="100%" height={280}>
        <LineChart>
          <CartesianGrid stroke="var(--border)" />
          <XAxis
            dataKey="tick"
            type="number"
            domain={[0, "dataMax"]}
            allowDecimals={false}
            label={{ value: "Krok", position: "insideBottomRight", offset: -4 }}
          />
          <YAxis allowDecimals={false} domain={["auto", "auto"]} />
          <Tooltip
            contentStyle={tooltip}
            labelFormatter={(tick) => `Krok ${tick}`}
            formatter={(value) => format(Number(value), 1)}
          />
          <Legend />
          {references.map((progress, index) => (
            <Line
              key={progress.run}
              data={series(progress)}
              dataKey="value"
              name={runLabel(progress)}
              stroke={referenceColors[index % referenceColors.length]}
              strokeWidth={1.5}
              strokeDasharray="5 4"
              dot={false}
              isAnimationActive={false}
            />
          ))}
          <Line
            data={series(current)}
            dataKey="value"
            name={runLabel(current, true)}
            stroke="#1d4ed8"
            strokeWidth={2.5}
            dot={false}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
    </section>
  );
}

function WeightUpdatesChart({
  updates,
  every,
}: {
  updates: WeightUpdate[];
  every: number;
}) {
  return (
    <section className="panel chart-panel" data-testid="weight-updates">
      <h3>Aktualizace vah z této simulace</h3>
      <p>
        Každých {every} kroků a na konci běhu se síť přeučí z nasbíraných
        rozhodnutí. Průměrná odměna za tah roste, když roboti jezdí kratšími
        trasami a méně čekají.
      </p>
      {updates.length ? (
        <ResponsiveContainer width="100%" height={260}>
          <ComposedChart data={updates}>
            <CartesianGrid stroke="var(--border)" />
            <XAxis
              dataKey="update"
              allowDecimals={false}
              label={{
                value: "Aktualizace",
                position: "insideBottomRight",
                offset: -4,
              }}
            />
            <YAxis yAxisId="reward" domain={["auto", "auto"]} />
            <YAxis yAxisId="count" orientation="right" allowDecimals={false} />
            <Tooltip
              contentStyle={tooltip}
              labelFormatter={(update) => `Aktualizace ${update}`}
              formatter={(value) => format(Number(value), 3)}
            />
            <Legend />
            <Bar
              yAxisId="count"
              dataKey="conflicts"
              name="Kolizní návrhy v dávce"
              fill="#fca5a5"
              isAnimationActive={false}
            />
            <Line
              yAxisId="reward"
              dataKey="move_return"
              name="Průměrná odměna za tah"
              stroke="#1d4ed8"
              strokeWidth={2}
              dot={false}
              connectNulls
              isAnimationActive={false}
            />
            <Line
              yAxisId="reward"
              dataKey="dispatch_reward"
              name="Odměna za přidělení úkolu"
              stroke="#15803d"
              strokeWidth={2}
              dot={false}
              connectNulls
              isAnimationActive={false}
            />
          </ComposedChart>
        </ResponsiveContainer>
      ) : (
        <p className="panel-empty">
          Síť se z této simulace ještě neučila. První aktualizace přijde po{" "}
          {every} krocích.
        </p>
      )}
    </section>
  );
}

function DecisionSummary({
  current,
  exploration,
}: {
  current: RunProgress;
  exploration: number;
}) {
  const last = current.points[current.points.length - 1];
  const share = (part: number) =>
    last && last.decisions ? `${format((part / last.decisions) * 100, 1)} %` : "–";
  return (
    <section className="panel chart-panel" data-testid="decision-summary">
      <h3>Kdo v tomto běhu rozhodoval</h3>
      <p>
        Každý krok každého robota vybírá síť. Kód nabídne jen tahy, které jsou
        bezpečné (zeď, energie), a centrální validátor zamítne srážku.
      </p>
      <div className="detail-row">
        <span>Rozhodnutí o pohybu</span>
        <strong>{format(last?.decisions ?? 0)}</strong>
      </div>
      <div className="detail-row">
        <span>Provedena první volba sítě</span>
        <strong>{share(last?.followed ?? 0)}</strong>
      </div>
      <div className="detail-row">
        <span>Průzkumné tahy ({format(exploration * 100)} % náhodně)</span>
        <strong>{share(last?.explored ?? 0)}</strong>
      </div>
      <div className="detail-row">
        <span>Kolizní návrhy zamítnuté validátorem</span>
        <strong>{format(last?.collision_attempts ?? 0)}</strong>
      </div>
      <p className="table-note">
        Když dva roboti chtějí stejnou buňku, vybere se kombinace tahů bez
        srážky s nejvyšším součtem skóre sítě. Robot pak jede podle své druhé
        nejlepší volby, nebo počká.
      </p>
    </section>
  );
}

function SafeguardFacts({
  layout,
  saturated,
}: {
  layout: LayoutLearning;
  saturated: number | null | undefined;
}) {
  return (
    <dl className="learning-facts" data-testid="learning-safeguards">
      <div>
        <dt>Spolehlivost posledních běhů</dt>
        <dd>
          {layout.reliability === null
            ? "–"
            : `${format(layout.reliability * 100)} % z ${format(layout.recent_runs)}`}
        </dd>
      </div>
      <div>
        <dt>Ověřené váhy</dt>
        <dd>
          {layout.best
            ? `${format(layout.best.streak)} dokončení v řadě, ø ${format(layout.best.ticks)} kroků`
            : "zatím žádné"}
        </dd>
      </div>
      <div>
        <dt>Návraty / nové začátky</dt>
        <dd>
          {format(layout.rollbacks)} / {format(layout.restarts)}
        </dd>
      </div>
      <div>
        <dt>Krok učení ({format(layout.updates)} aktualizací)</dt>
        <dd>{format(layout.learning_rate, 4)}</dd>
      </div>
      <div>
        <dt>Jistá rozhodnutí v poslední dávce</dt>
        <dd>
          {saturated === null || saturated === undefined
            ? "–"
            : `${format(saturated * 100)} %`}
        </dd>
      </div>
      <p className="table-note">
        Váhy se stanou ověřenými po {format(layout.trust_streak)} dokončených
        bězích za sebou. Po {format(layout.rollback_after)} neúspěšných bězích
        za sebou se síť vrátí k nejlepším ověřeným vahám. Když ty znovu selžou,
        zahodí je, a bez ověřených vah začne na této mapě znovu od výchozích
        vah. Krok učení se s každou aktualizací na mapě zmenšuje. Jistá
        rozhodnutí jsou ta, kde síť dává jedné možnosti přes 99,9 %. Když
        jejich podíl stále roste, síť přestává reagovat na odměny.
      </p>
    </dl>
  );
}

/** Evidence that the network learns this warehouse, refreshed while the simulation runs. */
export function SimulationLearning({ simulation }: { simulation: Simulation }) {
  // A fixed period: during training the status flips every few seconds, and a
  // changing interval would restart the timer before it ever fires.
  const query = useQuery({
    queryKey: ["simulation-learning", simulation.id],
    queryFn: () =>
      api<SimulationLearningData>(`/simulations/${simulation.id}/learning`),
    refetchInterval: 2000,
  });
  if (simulation.config.control !== "neural") return null;
  const data = query.data;
  const runs = data?.runs ?? [];
  const completed = runs.filter((run) => run.status === "COMPLETED");
  return (
    <section
      className="panel learning-live"
      aria-labelledby="simulation-learning-title"
    >
      <div className="panel-heading">
        <div>
          <h2 id="simulation-learning-title">Učení sítě v této simulaci</h2>
          <p>
            Síť se učí z každého běhu na této mapě. Spusťte opakovaný trénink a
            sledujte, jak se běhy zkracují.
          </p>
        </div>
        {data && (
          <span className="subtle">
            {data.model_id} · {format(data.updates)} aktualizací celkem
          </span>
        )}
      </div>
      <ErrorPanel error={query.error} />
      {data && (
        <div className="learning-live-body">
          {runs.length > 1 && (
            <p className="subtle">
              Hodnoty jsou průměr posledních běhů, porovnané s průměrem prvních
              běhů této simulace. Pokles znamená zlepšení.
            </p>
          )}
          <div className="learning-stats">
            <div className="learning-stat">
              <span>Doběhnuté běhy</span>
              <strong>{format(runs.length)}</strong>
              <small>
                dokončeno {format(completed.length)}
                {data.layout_runs.length > 0 &&
                  ` · stejná mapa jinde ${format(data.layout_runs.length)}×`}
              </small>
            </div>
            <TrendStat
              label="Kroky do dokončení"
              values={trend(completed, (run) => run.ticks)}
            />
            <TrendStat
              label="Ujeté buňky na úkol"
              values={trend(runs, (run) =>
                run.delivered ? run.steps / run.delivered : null,
              )}
            />
            <TrendStat
              label="Kolizní návrhy"
              values={trend(runs, (run) => run.collision_attempts)}
            />
            <TrendStat
              label="Čekání"
              values={trend(runs, (run) => run.waiting)}
              unit="kroků"
            />
          </div>
          {data.layout_learning && (
            <SafeguardFacts
              layout={data.layout_learning}
              saturated={data.weight_updates.at(-1)?.saturated}
            />
          )}
          <div className="two-columns">
            <section className="panel chart-panel">
              <h3>Křivka učení této simulace</h3>
              <p>Výsledek každého doběhnutého běhu po sobě.</p>
              <LearningCurve history={runs} />
            </section>
            <RunProgressChart
              current={data.current}
              references={data.references}
            />
            <WeightUpdatesChart
              updates={data.weight_updates}
              every={data.update_ticks}
            />
            <DecisionSummary
              current={data.current}
              exploration={data.exploration}
            />
          </div>
        </div>
      )}
    </section>
  );
}
