import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { Activity, Play, Square } from "lucide-react";
import { toast } from "sonner";
import { z } from "zod";
import { Badge } from "@/components/ui/badge";
import { Button, ErrorPanel, Status, useAction } from "@/components/shared";
import { api, format } from "@/lib/api";
import { counted, displayName } from "@/lib/i18n";
import { useSimulation } from "@/stores/simulation";
import { stateSchema } from "@/types/domain";

const activeSchema = z.array(
  z.object({
    id: z.string(),
    name: z.string(),
    status: z.string(),
    tick: z.number(),
    speed: z.number(),
    robots: z.number(),
    tasks: z.number(),
    completed_tasks: z.number(),
    training: z
      .object({
        active: z.boolean(),
        attempt: z.number(),
        finished_attempts: z.number(),
        best_completed_tasks: z.number(),
      })
      .nullable(),
  }),
);

/** Every simulation the server is running, including ones opened elsewhere. */
export function ActiveSimulations() {
  const query = useQuery({
    queryKey: ["active-simulations"],
    queryFn: async () => activeSchema.parse(await api("/simulations")),
    refetchInterval: 3000,
  });
  const currentId = useSimulation((s) => s.simulation?.id);
  const client = useQueryClient();
  const navigate = useNavigate();
  const { act, busy, error } = useAction();
  const runs = query.data ?? [];

  return (
    <section className="panel" aria-labelledby="active-simulations-title">
      <div className="panel-heading">
        <div>
          <h2 id="active-simulations-title">Běžící simulace</h2>
          <p className="subtle">
            Všechny simulace na serveru, i ty otevřené v jiné záložce. Každá
            sdílí výkon serveru.
          </p>
        </div>
        <span className="subtle">
          {runs.length} / 8 <Activity size={16} className="inline" />
        </span>
      </div>
      <ErrorPanel error={error || query.error} />
      {!runs.length ? (
        <p className="panel-empty">Na serveru teď neběží žádná simulace.</p>
      ) : (
        <div className="row-list" data-testid="active-simulations">
          {runs.map((run) => {
            const current = run.id === currentId;
            const training = run.training;
            return (
              <div key={run.id}>
                <div>
                  <strong>
                    {displayName(run.name)}{" "}
                    {current && <Badge variant="secondary" style={{ textTransform: "none" }}>Tato záložka</Badge>}
                  </strong>
                  <small>
                    Krok {format(run.tick)} · úkoly{" "}
                    {format(run.completed_tasks)}/{format(run.tasks)} ·{" "}
                    {counted(run.robots, "robot")} · {format(run.speed)}×
                    {training &&
                      ` · trénink ${training.active ? "běží" : "zastaven"}, pokus ${training.attempt}` +
                        (training.finished_attempts
                          ? `, nejvíce ${training.best_completed_tasks} úkolů`
                          : "")}
                  </small>
                </div>
                <div className="inline-actions">
                  <Status value={run.status} />
                  {!current && (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={busy}
                      onClick={() =>
                        void act(async () => {
                          const state = stateSchema.parse(
                            await api(`/simulations/${run.id}`),
                          );
                          useSimulation.getState().setSimulation(state);
                          navigate("/simulation");
                        })
                      }
                    >
                      <Play data-icon="inline-start" /> Otevřít
                    </Button>
                  )}
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={busy}
                    aria-label={`Ukončit simulaci ${displayName(run.name)}`}
                    onClick={() =>
                      void act(async () => {
                        await api(`/simulations/${run.id}`, {
                          method: "DELETE",
                        });
                        if (useSimulation.getState().simulation?.id === run.id)
                          useSimulation.getState().clear();
                        await client.invalidateQueries({
                          queryKey: ["active-simulations"],
                        });
                        toast.success("Simulace byla ukončena.");
                      })
                    }
                  >
                    <Square data-icon="inline-start" /> Ukončit
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
