import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Play, RotateCcw } from "lucide-react";
import { useNavigate } from "react-router-dom";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  Button,
  ErrorPanel,
  Loading,
  Picker,
  Status,
  useAction,
} from "@/components/shared";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { api, format, post } from "@/lib/api";
import type { Scenario } from "@/types/domain";
import { createRun } from "./actions";

type Methods<T> = { classical: T; neural: T };
export interface RunResult {
  simulation_id: string;
  layout: string;
  name: string;
  status: string;
  ticks: number;
  delivered: number;
  tasks: number;
  robots: number;
  steps: number;
  waiting: number;
  collision_attempts: number;
  training_attempt: number | null;
  model_id: string;
  updates: number;
  finished_at: string;
}
export interface NeuralModel {
  id: string;
  initial_model_id: string;
  updates: number;
  learned_samples: number;
  update_ticks: number;
  exploration: number;
  history: RunResult[];
  architecture: number[];
  training: { maps: number; rows: number; epochs: number };
  evaluation: {
    pairs: number;
    both_completed: number;
    completed: Methods<number>;
    mean_ticks: Methods<number | null>;
    executed_collisions: number;
  } | null;
}

const tooltip = { background: "var(--popover)", borderColor: "var(--border)" };

export function LearningCurve({ history }: { history: RunResult[] }) {
  const layouts = useMemo(() => {
    const groups = new Map<string, RunResult[]>();
    for (const run of history) {
      groups.set(run.layout, [...(groups.get(run.layout) ?? []), run]);
    }
    return [...groups.entries()]
      .map(([layout, runs]) => ({
        value: layout,
        label: `${runs[0].name} · ${runs[0].robots} robotů, ${runs[0].tasks} úkolů (${runs.length}×)`,
        runs,
      }))
      .sort((a, b) => b.runs.length - a.runs.length);
  }, [history]);
  const [selected, setSelected] = useState<string | null>(null);
  const current =
    layouts.find((layout) => layout.value === selected) ?? layouts[0];
  if (!current) {
    return (
      <p className="subtle">
        Zatím žádný dokončený běh. Spusťte simulaci nebo samoběžný trénink;
        každý doběhnutý běh se tu objeví jako bod křivky učení.
      </p>
    );
  }
  const points = current.runs.map((run, index) => ({
    run: index + 1,
    ticks: run.status === "COMPLETED" ? run.ticks : null,
    steps: run.steps,
    collisions: run.collision_attempts,
  }));
  return (
    <div className="flex flex-col gap-3" data-testid="learning-curve">
      {layouts.length > 1 && (
        <Picker
          label="Sklad pro křivku učení"
          value={current.value}
          onChange={setSelected}
          options={layouts.map(({ value, label }) => ({ value, label }))}
        />
      )}
      <ResponsiveContainer width="100%" height={260}>
        <LineChart data={points}>
          <CartesianGrid stroke="var(--border)" />
          <XAxis
            dataKey="run"
            allowDecimals={false}
            label={{ value: "Běh", position: "insideBottomRight", offset: -4 }}
          />
          <YAxis
            yAxisId="time"
            allowDecimals={false}
            domain={["auto", "auto"]}
          />
          <YAxis yAxisId="count" orientation="right" allowDecimals={false} />
          <Tooltip contentStyle={tooltip} />
          <Legend />
          <Line
            yAxisId="time"
            dataKey="ticks"
            name="Kroky do dokončení"
            stroke="#1d4ed8"
            strokeWidth={2}
            connectNulls
            isAnimationActive={false}
          />
          <Line
            yAxisId="count"
            dataKey="steps"
            name="Ujeté buňky"
            stroke="#15803d"
            strokeWidth={2}
            isAnimationActive={false}
          />
          <Line
            yAxisId="count"
            dataKey="collisions"
            name="Kolizní návrhy"
            stroke="#b91c1c"
            strokeWidth={2}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
      <p className="subtle">
        Každý bod je jeden doběhnutý běh na tomto skladu, včetně průzkumných
        tahů. Kroky do dokončení se ukazují jen u dokončených běhů.
      </p>
    </div>
  );
}

function ResetModel() {
  const queryClient = useQueryClient();
  const { act, busy, error } = useAction();
  const [open, setOpen] = useState(false);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="outline">
          <RotateCcw data-icon="inline-start" /> Začít učení znovu
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Začít učení znovu?</DialogTitle>
          <DialogDescription>
            Síť se vrátí k předtrénovaným vahám a smaže se historie běhů i
            všechny naučené aktualizace. Tento krok nelze vrátit. Běžící
            simulace pokračují s předtrénovanými vahami.
          </DialogDescription>
        </DialogHeader>
        <ErrorPanel error={error} />
        <DialogFooter>
          <DialogClose asChild>
            <Button variant="outline">Zrušit</Button>
          </DialogClose>
          <Button
            variant="destructive"
            disabled={busy}
            onClick={() =>
              void act(async () => {
                await post("/neural/reset");
                await queryClient.invalidateQueries({
                  queryKey: ["neural-policy"],
                });
                setOpen(false);
              })
            }
          >
            Smazat naučené váhy
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function NeuralModelPanel() {
  const navigate = useNavigate();
  const { act, busy, error } = useAction();
  const query = useQuery({
    queryKey: ["neural-policy"],
    queryFn: () => api<NeuralModel>("/neural"),
    refetchInterval: 3000,
  });
  const model = query.data;
  const results = model?.evaluation;
  const recent = model ? [...model.history].reverse().slice(0, 10) : [];

  return (
    <section
      className="panel learning-section"
      aria-labelledby="neural-model-title"
    >
      <div className="panel-heading flex-wrap gap-3">
        <div>
          <h2 id="neural-model-title">Neuronové řízení flotily</h2>
          <p className="subtle">
            Síť vybírá úkoly, nabíječky a jednotlivé kroky robotů a učí se z
            každého běhu.
          </p>
        </div>
        {model && (
          <div className="flex flex-wrap gap-2">
            <ResetModel />
            <Button
              disabled={busy}
              onClick={() =>
                void act(async () => {
                  const scenes = await post<Scenario[]>("/demos");
                  const demo = scenes.find(
                    (scene) => scene.id === "demo-small",
                  );
                  if (!demo) throw new Error("Ukázkový sklad není dostupný.");
                  await createRun(demo.id);
                  navigate("/simulation");
                })
              }
            >
              <Play data-icon="inline-start" /> Otevřít ukázkový sklad
            </Button>
          </div>
        )}
      </div>
      <ErrorPanel error={error || query.error} />
      {query.isPending && <Loading />}
      {model && (
        <>
          <dl className="learning-facts">
            <div>
              <dt>Společný model flotily</dt>
              <dd>{model.id}</dd>
            </div>
            <div>
              <dt>Aktualizace vah z jízd</dt>
              <dd data-testid="neural-updates">{format(model.updates)}</dd>
            </div>
            <div>
              <dt>Naučená rozhodnutí</dt>
              <dd>{format(model.learned_samples)}</dd>
            </div>
            <div>
              <dt>Doběhnuté běhy</dt>
              <dd>{format(model.history.length)}</dd>
            </div>
          </dl>
          <p className="subtle">
            Každá simulace mění váhy sítě po {model.update_ticks} krocích a na
            konci běhu (učení posilováním). Odměna roste za postup k cíli a
            doručení, klesá za každý krok navíc, čekání a návrh pohybu, který by
            vedl ke kolizi. V {format(model.exploration * 100)} % rozhodnutí
            síť zkusí jinou možnost, aby objevila kratší trasy. Nové váhy hned
            převezmou všechny běžící i další simulace a ukládají se do databáze.
            Bezpečnost hlídá centrální validátor: kolizní pohyb se nikdy
            neprovede.
          </p>
          <h3>Křivka učení</h3>
          <LearningCurve history={model.history} />
          {recent.length > 0 && (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>Sklad</th>
                    <th>Stav</th>
                    <th>Doručeno</th>
                    <th>Kroky</th>
                    <th>Ujeté buňky</th>
                    <th>Kolizní návrhy</th>
                    <th>Aktualizace vah</th>
                  </tr>
                </thead>
                <tbody>
                  {recent.map((run) => (
                    <tr key={`${run.simulation_id}-${run.finished_at}`}>
                      <td>{run.name}</td>
                      <td>
                        <Status value={run.status} />
                      </td>
                      <td>
                        {run.delivered}/{run.tasks}
                      </td>
                      <td>{format(run.ticks)}</td>
                      <td>{format(run.steps)}</td>
                      <td>{format(run.collision_attempts)}</td>
                      <td>{format(run.updates)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
      {results && (
        <>
          <h3>Výchozí měření předtrénované sítě</h3>
          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>Na nových mapách</th>
                  <th className="whitespace-normal">Klasické řízení</th>
                  <th className="whitespace-normal">Neuronová síť</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>Dokončené scénáře</td>
                  <td>
                    {results.completed.classical}/{results.pairs}
                  </td>
                  <td>
                    {results.completed.neural}/{results.pairs}
                  </td>
                </tr>
                <tr>
                  <td>Průměrná doba dokončení (kroky)</td>
                  <td>
                    {results.mean_ticks.classical === null
                      ? "—"
                      : format(results.mean_ticks.classical, 1)}
                  </td>
                  <td>
                    {results.mean_ticks.neural === null
                      ? "—"
                      : format(results.mean_ticks.neural, 1)}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p className="subtle">
            Archivní měření výchozích vah před učením za běhu (s původním
            výběrem tahů). Průměr z {results.both_completed} dvojic, kde
            dokončily obě metody. Vykonané kolize ve všech bězích:{" "}
            {results.executed_collisions}.
          </p>
        </>
      )}
    </section>
  );
}
