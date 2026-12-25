import { useState } from "react";
import { ask, useLive } from "./api";
import { cents, left, moment, name, plain, usd } from "./format";
import type { Decided, Waiting } from "./types";

export function Approvals({
  waiting,
  error,
  decided,
  person,
}: {
  waiting: Waiting[] | null;
  error: string;
  decided: () => void;
  person: string;
}) {
  const past = useLive<Decided[]>("/decisions", 3000);
  const [message, setMessage] = useState("");
  if (!waiting) return <p className="empty-page">{error}</p>;
  const done = (text: string) => {
    setMessage(text);
    decided();
    past.again();
  };
  return (
    <div className="approvals">
      {message && (
        <p className="message" role="status">
          {message}
        </p>
      )}
      {waiting.length === 0 ? (
        <div className="empty-page">
          <h2>Nothing waits for you, {name(person)}</h2>
          <p>Refunds above the limit and tickets that give orders stop here until somebody decides.</p>
        </div>
      ) : (
        waiting.map((question) => <Proposal key={question.ticket_id + question.proposal} question={question} done={done} />)
      )}
      {past.data && past.data.length > 0 && (
        <section className="past">
          <h2>Decided earlier</h2>
          <table>
            <tbody>
              {past.data.map((entry, index) => (
                <tr key={index}>
                  <td>
                    <a href={`#/tickets/${entry.ticket_id}`}>{entry.ticket_id}</a>
                  </td>
                  <td>
                    {plain(entry.what)}
                    {entry.note && <span className="note"> Note: {plain(entry.note)}</span>}
                  </td>
                  <td>
                    <time dateTime={entry.at}>{moment(entry.at)}</time>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
    </div>
  );
}

function Proposal({ question, done }: { question: Waiting; done: (message: string) => void }) {
  const refund = question.amount_cents > 0;
  const [typed, setTyped] = useState((question.amount_cents / 100).toFixed(2));
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const amount = cents(typed);
  const wrong = !refund
    ? ""
    : amount === null
      ? "Type an amount such as 1500 or 99.50."
      : amount === 0
        ? "To pay nothing, reject it."
        : amount > question.amount_cents
          ? `The amount can be lowered, not raised above ${usd(question.amount_cents)}.`
          : "";
  const decide = (verdict: "approve" | "reject") => {
    setBusy(true);
    setProblem("");
    const lowered = verdict === "approve" && refund && amount !== question.amount_cents;
    ask(`/tickets/${encodeURIComponent(question.ticket_id)}/decision`, "POST", {
      verdict,
      proposal: question.proposal,
      amount_cents: lowered ? amount : null,
      note,
    }).then(
      () =>
        done(
          verdict === "approve"
            ? `${question.ticket_id} approved${refund ? ` at ${usd(amount ?? 0)}` : ""}. A worker carries on from the checkpoint.`
            : `${question.ticket_id} rejected. The customer gets a reply, and nothing is carried out.`,
        ),
      (error: Error) => {
        setProblem(error.message);
        setBusy(false);
      },
    );
  };
  const field = `amount-${question.ticket_id}`;
  return (
    <article className="proposal">
      <div className="case">
        <h2>{question.action}</h2>
        <p className="from">
          For {plain(question.customer)}, <a href={`#/tickets/${question.ticket_id}`}>ticket {question.ticket_id}</a>
        </p>
        <h3>Why it waits</h3>
        <ul>
          {question.reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
        <h3>What the account shows</h3>
        <ul>
          {question.evidence.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
        <h3>What the policy says</h3>
        {question.policy.map((clause) => (
          <p key={clause.title} className="clause">
            {clause.text} <cite>{clause.title}</cite>
          </p>
        ))}
        <h3>What the customer wrote</h3>
        <blockquote>
          <strong>
            <bdi>{plain(question.ticket.subject)}</bdi>
          </strong>
          <bdi>{plain(question.ticket.body)}</bdi>
        </blockquote>
      </div>
      <form className="verdict" onSubmit={(event) => event.preventDefault()}>
        {refund && (
          <>
            <label htmlFor={field}>Amount to refund</label>
            <span className="money">
              <span aria-hidden="true">$</span>
              <input
                id={field}
                inputMode="decimal"
                value={typed}
                aria-invalid={!!wrong}
                onChange={(event) => setTyped(event.target.value)}
              />
            </span>
            <p className={wrong ? "problem" : "hint"}>
              {wrong || `Proposed: ${usd(question.amount_cents)}. You can lower it.`}
            </p>
          </>
        )}
        <label htmlFor={`note-${question.ticket_id}`}>Note for the record</label>
        <textarea
          id={`note-${question.ticket_id}`}
          rows={3}
          maxLength={500}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
        <button className="main" disabled={busy || !!wrong} onClick={() => decide("approve")}>
          {refund && amount !== null && !wrong ? `Approve ${usd(amount)}` : "Approve"}
        </button>
        <button disabled={busy} onClick={() => decide("reject")}>
          Reject
        </button>
        {problem && <p className="problem">{problem}</p>}
        <p className="hint">
          {question.seconds_left !== null && question.passes_to
            ? `Passes to ${name(question.passes_to)} ${left(question.seconds_left)} if you do not answer.`
            : "You are the last on the list. It stays with you until you answer."}
        </p>
      </form>
    </article>
  );
}
