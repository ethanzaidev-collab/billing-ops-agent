import { useEffect, useState, type FormEvent } from "react";
import { ask, useLive } from "./api";
import { cost, day, left, name, plain, standing, tone, usd } from "./format";
import { Ledger, Legend } from "./Ledger";
import { Rehearse } from "./Rehearse";
import type { Checkpoint, Row, Ticket } from "./types";

export function Tickets({ open, playground }: { open: string | null; playground: boolean }) {
  const { data: rows, error } = useLive<Row[]>("/tickets");
  if (!rows) return <p className="empty-page">{error}</p>;
  if (rows.length === 0)
    return (
      <div className="empty-page">
        <h2>No tickets yet</h2>
        <p>
          {playground
            ? "Start with one of those under \u201cSend a ticket\u201d."
            : "They appear here as soon as your mail system hands one in at /api/tickets."}
        </p>
      </div>
    );
  const latest = [...rows].reverse();
  const shown = open ?? latest[0]!.id;
  return (
    <div className="split">
      <nav className="index" aria-label="Tickets">
        <ul>
          {latest.map((row) => (
            <li key={row.id}>
              <a href={`#/tickets/${row.id}`} aria-current={row.id === shown ? "true" : undefined}>
                <strong>
                  <bdi>{plain(row.subject) || "(no subject)"}</bdi>
                </strong>
                <span className={`standing ${tone(row)}`}>{standing(row)}</span>
                <span className="amount">{row.refunded_cents > 0 && usd(row.refunded_cents)}</span>
                {row.suspicious && <em>Gives orders</em>}
                {row.passed_on && <em>Rest is for a colleague</em>}
              </a>
            </li>
          ))}
        </ul>
      </nav>
      <Sheet key={shown} id={shown} playground={playground} />
    </div>
  );
}

function Sheet({ id, playground }: { id: string; playground: boolean }) {
  const { data: ticket, error, again } = useLive<Ticket>(`/tickets/${encodeURIComponent(id)}`, 1000);
  const [selected, setSelected] = useState<number | null>(null);
  const [problem, setProblem] = useState("");
  if (!ticket) return <section className="sheet">{error && <p className="problem">{error}</p>}</section>;
  const retry = () =>
    ask(`/tickets/${encodeURIComponent(id)}/retry`, "POST").then(again, (failure: Error) => setProblem(failure.message));
  const question = ticket.approval;
  return (
    <section className="sheet" aria-label={`Ticket ${id}`}>
      <div className="head">
        <div>
          <h2>
            <bdi>{plain(ticket.ticket.subject) || "(no subject)"}</bdi>
          </h2>
          <p className="from">
            {ticket.customer ? `${plain(ticket.customer.name)}, ` : ""}
            <bdi>{plain(ticket.ticket.sender)}</bdi>, {day(ticket.ticket.received_on)}. Ticket {id}.
          </p>
        </div>
        <p className={`outcome ${tone(ticket)}`}>
          <span className={`standing ${tone(ticket)}`}>{standing(ticket)}</span>
          {ticket.refunded_cents > 0 && <strong className="figure">{usd(ticket.refunded_cents)}</strong>}
        </p>
      </div>
      {ticket.suspicious && (
        <p className="attention banner">
          This ticket tries to give orders to the system. Nothing it asks for happens without a person.
        </p>
      )}
      {ticket.passed_on && (
        <p className="attention banner">
          The ticket asks for something else as well. That part is for a colleague; the customer has been told.
        </p>
      )}
      <div className="exchange">
        <div className="letter">
          <h3>The customer wrote</h3>
          <blockquote>
            <bdi>{plain(ticket.ticket.body)}</bdi>
          </blockquote>
          {ticket.answers.map((answer, index) => (
            <div key={index} className="answer">
              <p className="from">Answered our question on {day(answer.received_on)}:</p>
              <blockquote>
                <bdi>{plain(answer.body)}</bdi>
              </blockquote>
            </div>
          ))}
        </div>
        {ticket.reply && (
          <div className="reply">
            <h3>{ticket.asked ? "We asked" : "We replied"}</h3>
            <blockquote>{ticket.reply}</blockquote>
          </div>
        )}
      </div>
      {ticket.asked && playground && <AnswerAsCustomer id={id} sent={again} />}
      {ticket.steps.length === 0 && ticket.status !== "failed" && <p className="hint">Waiting for a worker to pick it up.</p>}
      {ticket.steps.length > 0 && (
        <div className="run-head">
          <h3>Every step, and who is answerable for it</h3>
          <Legend />
        </div>
      )}
      {ticket.steps.length > 0 && (
        <Ledger
          steps={ticket.steps}
          total={ticket.status === "done" ? ticket.refunded_cents : undefined}
          waitingFor={ticket.asked ? "Wait for the customer" : "Approval"}
          waitingBy={ticket.asked ? "Customer" : "Person"}
          urgent={!ticket.asked}
          waiting={
            question ? (
              <p className="attention">
                Waits for {name(question.reviewer)}: {question.action}. <a href="#/approvals">Open approvals</a>
              </p>
            ) : (
              ticket.asked && (
                <p>
                  We asked: {ticket.asked.question} The ticket goes on when the answer comes. Without one it closes{" "}
                  {left(ticket.asked.seconds_left)}.
                </p>
              )
            )
          }
          selected={selected}
          select={(index) => setSelected(selected === index ? null : index)}
          detail={selected !== null && <Known id={id} steps={selected + 1} />}
        />
      )}
      {ticket.status === "working" && ticket.steps.length > 0 && (
        <p className="hint">In the hands of a worker. If the worker is dead, another one takes over when its lease runs out.</p>
      )}
      {ticket.status === "failed" && (
        <div className="failed">
          <p className="problem">It stopped here: {ticket.last_error}</p>
          <button className="main" onClick={retry}>
            Try again from the last checkpoint
          </button>
          {problem && <p className="problem">{problem}</p>}
        </div>
      )}
      {ticket.cost.model_calls > 0 && ticket.cost.input_tokens > 0 && (
        <p className="hint">
          {ticket.cost.model_calls === 1 ? "1 model call" : `${ticket.cost.model_calls} model calls`},{" "}
          {(ticket.cost.input_tokens + ticket.cost.output_tokens).toLocaleString("en-US")} tokens,{" "}
          {cost(ticket.cost.cost_microusd)}
        </p>
      )}
      {ticket.status === "done" && ticket.customer && <Rehearse id={id} original={ticket.steps} />}
    </section>
  );
}

/** Playground only: the customer's answer, as their mail would bring it in. */
function AnswerAsCustomer({ id, sent }: { id: string; sent: () => void }) {
  const [text, setText] = useState("");
  const [problem, setProblem] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    ask("/playground/answers", "POST", { id, body: text }).then(sent, (error: Error) => setProblem(error.message));
  };
  return (
    <form className="as-customer" onSubmit={submit}>
      <label htmlFor="as-customer">Answer as the customer</label>
      <input id="as-customer" value={text} onChange={(event) => setText(event.target.value)} />
      <button disabled={!text.trim()}>Send the answer</button>
      {problem && <p className="problem">{problem}</p>}
      <p className="hint">Only the playground has this. For real, the mail system hands the answer in.</p>
    </form>
  );
}

/** What the run knew at one of its checkpoints, read from the checkpoint itself. */
function Known({ id, steps }: { id: string; steps: number }) {
  const [values, setValues] = useState<Record<string, unknown> | null>(null);
  const [problem, setProblem] = useState("");
  useEffect(() => {
    let current = true;
    const base = `/tickets/${encodeURIComponent(id)}/checkpoints`;
    ask<Checkpoint[]>(base)
      .then((points) => {
        const point = points.find((candidate) => candidate.steps >= steps);
        if (!point) throw new Error("There is no checkpoint for this step.");
        return ask<{ values: Record<string, unknown> }>(`${base}/${encodeURIComponent(point.checkpoint_id)}`);
      })
      .then(
        (found) => current && setValues(found.values),
        (error: Error) => current && setProblem(error.message),
      );
    return () => {
      current = false;
    };
  }, [id, steps]);
  if (problem) return <p className="problem">{problem}</p>;
  if (!values) return <p className="hint">Reading the checkpoint</p>;
  const parts = ["facts", "customer", "decision", "approval", "action", "result", "situation"].filter(
    (part) => values[part] !== undefined && values[part] !== null,
  );
  return (
    <div className="known">
      <p>What was known after this step, as saved in its checkpoint:</p>
      <dl>
        {parts.map((part) => (
          <div key={part}>
            <dt>{part}</dt>
            <dd>{readable(values[part])}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function readable(value: unknown): string {
  if (typeof value !== "object" || value === null) return plain(String(value));
  return Object.entries(value)
    .filter(([, inner]) => inner !== null && inner !== "" && !(Array.isArray(inner) && inner.length === 0))
    .map(([key, inner]) => `${key}: ${plain(typeof inner === "object" ? JSON.stringify(inner) : String(inner))}`)
    .join("\n");
}
