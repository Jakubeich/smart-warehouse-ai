import { Input } from "../src/components/ui/input";
import { render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import { Button, ErrorPanel, EmptyState } from "../src/components/shared";
describe("accessible interactions", () => {
  it("disabled actions cannot submit", () => {
    const action = vi.fn();
    render(
      <Button disabled onClick={action}>
        Start
      </Button>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(action).not.toHaveBeenCalled();
  });
  it("surfaces actionable backend errors", () => {
    render(<ErrorPanel error={new Error("No robot can reach task pickup")} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Žádný robot se nedostane ke stanici nakládky",
    );
  });
  it("explains empty data without fabricated metrics", () => {
    render(
      <EmptyState
        title="No experiments"
        description="Run an experiment to collect data."
      />,
    );
    expect(screen.getByText("No experiments")).toBeVisible();
  });
});

it("Czech input validation clears after the value is corrected", () => {
  render(<Input aria-label="Počet" type="number" min={1} required />);
  const input = screen.getByRole("spinbutton", {
    name: "Počet",
  }) as HTMLInputElement;
  fireEvent.invalid(input);
  expect(input.validationMessage).toBe("Vyplňte toto pole.");
  fireEvent.input(input, { target: { value: "2" } });
  expect(input.checkValidity()).toBe(true);
});

it("lists every server simulation and stops one on request", async () => {
  const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
  const { MemoryRouter } = await import("react-router-dom");
  const { ActiveSimulations } = await import(
    "../src/features/simulation/ActiveSimulations"
  );
  const runs = [
    {
      id: "a", name: "Uličky", status: "RUNNING", tick: 945, speed: 512,
      robots: 12, tasks: 120, completed_tasks: 34,
      training: { active: true, attempt: 2, finished_attempts: 1, best_completed_tasks: 98 },
    },
  ];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "DELETE") {
      runs.length = 0;
      return new Response(null, { status: 204 });
    }
    expect(url).toBe("/api/simulations");
    return new Response(JSON.stringify(runs), { status: 200 });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <ActiveSimulations />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByText(/úkoly 34\/120/)).toBeVisible();
  expect(screen.getByText(/pokus 2, nejvíce 98 úkolů/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Ukončit simulaci Uličky" }));
  expect(
    await screen.findByText("Na serveru teď neběží žádná simulace."),
  ).toBeVisible();
  expect(fetchMock).toHaveBeenCalledWith(
    "/api/simulations/a",
    expect.objectContaining({ method: "DELETE" }),
  );
  vi.unstubAllGlobals();
});

describe("learning curve", () => {
  it("explains that no run has finished yet", async () => {
    const { LearningCurve } = await import(
      "../src/features/simulation/NeuralModelPanel"
    );
    render(<LearningCurve history={[]} />);
    expect(screen.getByText(/Zatím žádný dokončený běh/)).toBeVisible();
  });
  it("offers each warehouse that has finished runs", async () => {
    const { LearningCurve } = await import(
      "../src/features/simulation/NeuralModelPanel"
    );
    const run = {
      simulation_id: "s",
      status: "COMPLETED",
      ticks: 120,
      delivered: 4,
      tasks: 4,
      robots: 2,
      steps: 80,
      waiting: 3,
      collision_attempts: 1,
      training_attempt: null,
      model_id: "nn-1",
      updates: 2,
      finished_at: "2026-12-13T00:00:00Z",
    };
    render(
      <LearningCurve
        history={[
          { ...run, layout: "a", name: "Malý sklad" },
          { ...run, layout: "b", name: "Velký sklad" },
          { ...run, layout: "a", name: "Malý sklad" },
        ]}
      />,
    );
    expect(screen.getByTestId("learning-curve")).toBeVisible();
    expect(
      screen.getByRole("combobox", { name: "Sklad pro křivku učení" }),
    ).toHaveTextContent("Malý sklad · 2 robotů, 4 úkolů (2×)");
  });
});

it("shows how a live simulation learns its warehouse", async () => {
  const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
  const { SimulationLearning } = await import(
    "../src/features/simulation/SimulationLearning"
  );
  const result = (run: number, ticks: number, steps: number) => ({
    simulation_id: "sim", layout: "a", name: "Malý sklad", status: "COMPLETED",
    ticks, delivered: 10, tasks: 10, robots: 2, steps, waiting: 4,
    collision_attempts: 6, training_attempt: run, model_id: "nn-1", updates: run,
    finished_at: "2026-12-13T00:00:00Z", run,
  });
  const point = (tick: number) => ({
    tick, completed: tick / 10, steps: tick * 2, waiting: 0, collision_attempts: 1,
    decisions: tick * 2, followed: tick * 2 - 1, explored: 0,
  });
  const learning = {
    simulation_id: "sim", layout: "a", model_id: "nn-2", updates: 3,
    update_ticks: 64, exploration: 0.05,
    layout_learning: {
      rollback_after: 3, trust_streak: 3, updates: 640, learning_rate: 0.0045, failures: 1,
      rollbacks: 2, restarts: 1, reliability: 0.8, recent_runs: 10, trusted: 1,
      best: { model_id: "nn-1", streak: 4, ticks: 150, restores: 1 },
    },
    runs: [result(1, 200, 400), result(2, 150, 300)],
    layout_runs: [],
    current: { run: 3, attempt: 3, status: "RUNNING", points: [point(0), point(40)] },
    references: [{ run: 1, attempt: 1, status: "COMPLETED", points: [point(0)], roles: ["first"] }],
    weight_updates: [
      { update: 1, run: 1, tick: 64, samples: 90, move_return: -0.4, dispatch_reward: 0.6, conflicts: 2, kl: 0.0002, step: 1, saturated: 0.6 },
    ],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      expect(url).toBe("/api/simulations/sim/learning");
      return new Response(JSON.stringify(learning), { status: 200 });
    }),
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SimulationLearning
        simulation={{ id: "sim", status: "RUNNING", config: { control: "neural" } } as never}
      />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("Učení sítě v této simulaci")).toBeVisible();
  // Completion time and route length per task fell by a quarter between the two runs.
  expect(await screen.findAllByText(/-25 %/)).toHaveLength(2);
  expect(screen.getAllByText(/první běh 200/)).toHaveLength(1);
  expect(screen.getByTestId("run-progress")).toBeVisible();
  expect(screen.getByTestId("weight-updates")).toBeVisible();
  expect(screen.getByText("98,8 %")).toBeVisible();
  const safeguards = screen.getByTestId("learning-safeguards");
  expect(safeguards).toHaveTextContent("Spolehlivost posledních běhů80 % z 10");
  expect(safeguards).toHaveTextContent("4 dokončení v řadě, ø 150 kroků");
  expect(safeguards).toHaveTextContent("Návraty / nové začátky2 / 1");
  expect(safeguards).toHaveTextContent("Jistá rozhodnutí v poslední dávce60 %");
  expect(safeguards).toHaveTextContent("po 3 dokončených bězích za sebou");
  vi.unstubAllGlobals();
});
