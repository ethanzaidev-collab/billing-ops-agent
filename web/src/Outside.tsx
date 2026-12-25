import { useState } from "react";
import { ask, useLive } from "./api";
import { name, usd } from "./format";
import type { PlaygroundState } from "./types";

const WORKER: Record<PlaygroundState["worker"], string> = {
  running: "One worker is running.",
  armed: "One worker is running. It will be killed right after the provider has taken the next refund.",
  killed: "The worker is dead. It was killed after the provider had taken a refund and before that was saved.",
  stopped: "No worker is running.",
};

/** The world around the agent, and the few controls that only the playground has. */
export function Outside({ person, people, switched }: { person: string; people: string[]; switched: () => void }) {
  const { data: state, again } = useLive<PlaygroundState>("/playground", 1000);
  const [problem, setProblem] = useState("");
  const act = (path: string, body: unknown, then: (answer: unknown) => void = again) => {
    setProblem("");
    ask(path, "POST", body).then(then, (error: Error) => setProblem(error.message));
  };
  if (!state) return <aside className="outside" />;
  const { refunds, plan_changes: plans, mail, requests } = state.ledger;
  return (
    <aside className="outside" aria-label="Playground">
      <p className="about">
        <strong>Playground</strong> The world around the agent, and controls that only this demo has.
      </p>
      <section>
        <h2>Send a ticket</h2>
        <ul className="to-send">
          {state.tickets.map((ticket) => (
            <li key={ticket.id}>
              <button
                disabled={ticket.sent}
                onClick={() =>
                  act("/playground/tickets", { id: ticket.id }, () => {
                    location.hash = `#/tickets/${ticket.id}`;
                    again();
                  })
                }
              >
                {ticket.subject}
              </button>
            </li>
          ))}
        </ul>
      </section>
      <section>
        <h2>The worker</h2>
        <p className={state.worker === "killed" ? "attention" : undefined} role="status">
          {WORKER[state.worker]}
        </p>
        {state.worker === "running" && (
          <button onClick={() => act("/playground/worker", { order: "kill_in_next_refund" })}>
            Kill it during the next refund
          </button>
        )}
        {state.worker !== "running" && (
          <button onClick={() => act("/playground/worker", { order: "start" })}>
            {state.worker === "armed" ? "Leave it alone" : "Start a new worker"}
          </button>
        )}
      </section>
      <section>
        <h2>The provider's own record</h2>
        {refunds.length === 0 ? (
          <p>No refunds yet.</p>
        ) : (
          <table>
            <thead>
              <tr>
                <th scope="col">Payment</th>
                <th scope="col">Asked</th>
                <th scope="col">Paid back</th>
              </tr>
            </thead>
            <tbody>
              {refunds.map((refund) => (
                <tr key={refund.id}>
                  <th scope="row">{refund.charge_id}</th>
                  <td>{requests.filter((r) => r.idempotency_key === refund.idempotency_key).length}×</td>
                  <td>{usd(refund.amount_cents)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p>
          {plans.length === 1 ? "1 plan change" : `${plans.length} plan changes`},{" "}
          {mail.length === 1 ? "1 reply sent" : `${mail.length} replies sent`}
        </p>
      </section>
      <section>
        <h2>Time and people</h2>
        <p>{state.hours_ahead > 0 ? `The clock is ${Math.round(state.hours_ahead)} hours ahead.` : "The clock is right."}</p>
        <button onClick={() => act("/playground/clock", { hours: 25 })}>Move it 25 hours ahead</button>
        <p className="seats">
          {people
            .filter((other) => other !== person)
            .map((other) => (
              <button key={other} onClick={() => act("/playground/sign-in", { person: other }, switched)}>
                Change to {name(other)}
              </button>
            ))}
        </p>
      </section>
      {problem && <p className="problem">{problem}</p>}
    </aside>
  );
}
