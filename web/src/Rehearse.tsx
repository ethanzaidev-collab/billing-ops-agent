import { useEffect, useState, type FormEvent } from "react";
import { ask } from "./api";
import { cents, NODES, situation, usd } from "./format";
import { Ledger } from "./Ledger";
import type { Checkpoint, Ending, Policy, Rehearsal, Step } from "./types";

export function Rehearse({ id, original }: { id: string; original: Step[] }) {
  const [open, setOpen] = useState(false);
  const [policy, setPolicy] = useState<Policy | null>(null);
  const [points, setPoints] = useState<Checkpoint[]>([]);
  const [start, setStart] = useState("");
  const [limit, setLimit] = useState("");
  const [month, setMonth] = useState("");
  const [year, setYear] = useState("");
  const [assume, setAssume] = useState("");
  const [result, setResult] = useState<Rehearsal | null>(null);
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const base = `/tickets/${encodeURIComponent(id)}`;

  useEffect(() => {
    if (!open) return;
    Promise.all([ask<Policy>("/policy"), ask<Checkpoint[]>(`${base}/checkpoints`)]).then(
      ([rules, found]) => {
        // Only checkpoints before the policy was applied: after that, another policy would come too late.
        const early = found.filter((point) => point.policy_still_open && point.steps > 0);
        setPolicy(rules);
        setPoints(early);
        setStart(early.at(-1)?.checkpoint_id ?? "");
        setLimit((rules.auto_refund_limit_cents / 100).toFixed(2));
        setMonth(String(rules.refund_window_days.month));
        setYear(String(rules.refund_window_days.year));
      },
      (error: Error) => setProblem(error.message),
    );
  }, [open, base]);

  if (!open)
    return (
      <p className="rehearse-door">
        <button onClick={() => setOpen(true)}>Run it again under another policy</button>
        <span className="hint">A rehearsal: it uses what the first run saw and carries nothing out.</span>
      </p>
    );
  if (!policy) return <p className="hint">{problem || "Reading the checkpoints"}</p>;

  const limitCents = cents(limit);
  const whole = (text: string) => (/^\d{1,4}$/.test(text.trim()) ? Number(text) : null);
  const [monthDays, yearDays] = [whole(month), whole(year)];
  const valid = limitCents !== null && monthDays !== null && yearDays !== null && start !== "";
  const run = (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setProblem("");
    const changes = {
      ...(limitCents !== policy.auto_refund_limit_cents && { auto_refund_limit_cents: limitCents }),
      ...(monthDays !== policy.refund_window_days.month && { refund_window_month_days: monthDays }),
      ...(yearDays !== policy.refund_window_days.year && { refund_window_year_days: yearDays }),
    };
    ask<Rehearsal>(`${base}/rehearsals`, "POST", { checkpoint_id: start, changes, assume: assume || null })
      .then(setResult, (error: Error) => setProblem(error.message))
      .finally(() => setBusy(false));
  };

  return (
    <div className="rehearsal">
      <h3>Run it again under another policy</h3>
      <form onSubmit={run}>
        <label>
          Start after
          <select value={start} onChange={(event) => setStart(event.target.value)}>
            {points.map((point) => (
              <option key={point.checkpoint_id} value={point.checkpoint_id}>
                {NODES[point.after ?? ""] ?? point.after}
              </option>
            ))}
          </select>
        </label>
        <label>
          No approval up to ($)
          <input inputMode="decimal" value={limit} onChange={(event) => setLimit(event.target.value)} />
        </label>
        <label>
          Monthly plans, days
          <input inputMode="numeric" value={month} onChange={(event) => setMonth(event.target.value)} />
        </label>
        <label>
          Yearly plans, days
          <input inputMode="numeric" value={year} onChange={(event) => setYear(event.target.value)} />
        </label>
        <label>
          If it needs approval
          <select value={assume} onChange={(event) => setAssume(event.target.value)}>
            <option value="">stop there</option>
            <option value="approve">assume a yes</option>
            <option value="reject">assume a no</option>
          </select>
        </label>
        <button className="main" disabled={!valid || busy}>
          Run the rehearsal
        </button>
      </form>
      {!valid && <p className="problem">Amounts look like 250 or 99.50, days like 30.</p>}
      {problem && <p className="problem">{problem}</p>}
      {result && <Comparison result={result} original={original} />}
    </div>
  );
}

function Comparison({ result, original }: { result: Rehearsal; original: Step[] }) {
  const lines: [string, string, (ending: Ending) => string][] = [
    ["Outcome", "situation", (e) => (e.status === "waiting" ? "Stops for an approval" : situation(e.situation))],
    ["Needs approval", "needs_approval", (e) => (e.needs_approval ? "Yes" : "No")],
    ["Paid back", "refunded_cents", (e) => usd(e.refunded_cents)],
  ];
  const same = result.differs.length === 0;
  return (
    <div className="comparison">
      <table>
        <thead>
          <tr>
            <th scope="col" />
            <th scope="col">As it happened</th>
            <th scope="col">In the rehearsal</th>
          </tr>
        </thead>
        <tbody>
          {lines.map(([label, , show]) => {
            const [before, after] = [show(result.original), show(result.rehearsal)];
            return (
              <tr key={label} className={before === after ? undefined : "differs"}>
                <th scope="row">{label}</th>
                <td>{before}</td>
                <td>{after}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="hint">
        {same ? "The other policy makes no difference here. " : ""}
        {result.would_do.length > 0 ? "Nothing was paid or sent. " : ""}
        {original.length} steps then, {result.steps.length} in the rehearsal:
      </p>
      <Ledger steps={result.steps} />
    </div>
  );
}
