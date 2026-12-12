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
