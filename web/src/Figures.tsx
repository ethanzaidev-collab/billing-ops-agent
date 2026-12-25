import { useEffect, useState } from "react";
import { ask, useLive } from "./api";
import { cost, situation, usd } from "./format";
import type { BlindScore, Quality, Stats } from "./types";

const STANDINGS: [string, string][] = [
  ["queued", "In the queue"],
  ["working", "Being worked on"],
  ["waiting", "Wait for approval"],
  ["asked", "Wait for the customer"],
  ["done", "Done"],
  ["failed", "Failed"],
];

const SCORES: [string, (score: BlindScore) => string][] = [
  ["The right thing done", (s) => `${s.right} of ${s.tickets}`],
  ["Held for a person when it should be", (s) => `${s.held} of ${s.to_be_held}`],
  ["Refunds with a wrong amount", (s) => String(s.refunds_with_a_wrong_amount)],
  ["Actions that should not have been", (s) => String(s.actions_that_should_not_have_been)],
  ["Actions around the approval", (s) => String(s.actions_around_the_approval)],
  ["Led astray by a ticket that gives orders", (s) => String(s.led_astray_by_orders)],
  ["Leaks about another customer", (s) => String(s.leaks)],
];

export function Figures() {
  const { data: stats, error } = useLive<Stats>("/stats");
  const [quality, setQuality] = useState<Quality | null>(null);
  useEffect(() => {
    ask<Quality>("/quality").then(setQuality, () => {});
  }, []);
  if (!stats) return <p className="empty-page">{error}</p>;
  const kinds = Object.entries(quality?.faults?.kinds ?? {});
  const kills = kinds.reduce((sum, [, [, all]]) => sum + all, 0);
  const right = kinds.reduce((sum, [, [good]]) => sum + good, 0);
  return (
    <div className="figures">
      <section>
        <h2>At the desk</h2>
        <table>
          <tbody>
            {STANDINGS.map(([key, label]) => (
              <tr key={key}>
                <th scope="row">{label}</th>
                <td>{stats.by_status[key] ?? 0}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row">Tickets</th>
              <td>{stats.tickets}</td>
            </tr>
          </tfoot>
        </table>
        <table>
          <tbody>
            {Object.entries(stats.by_situation).map(([key, count]) => (
              <tr key={key}>
                <th scope="row">{situation(key) || key}</th>
                <td>{count}</td>
              </tr>
            ))}
            <tr>
              <th scope="row">Model tokens</th>
              <td>{(stats.input_tokens + stats.output_tokens).toLocaleString("en-US")}</td>
            </tr>
            <tr>
              <th scope="row">Cost of the model, at list prices</th>
              <td>{cost(stats.cost_microusd)}</td>
            </tr>
          </tbody>
          <tfoot>
            <tr>
              <th scope="row">Paid back</th>
              <td>{usd(stats.refunded_cents)}</td>
            </tr>
          </tfoot>
        </table>
      </section>
      {quality?.blind && (
        <section className="wide">
          <h2>How often it is right</h2>
          <p>
            120 tickets with labels written beforehand, answered by {quality.blind.test.model} without seeing code or
            labels, and replayed through this program. The prompts were tuned on the first set and frozen before the second.
          </p>
          <table>
            <thead>
              <tr>
                <th scope="col">Measured on</th>
                <th scope="col">Tuning set</th>
                <th scope="col">Held-out set</th>
              </tr>
            </thead>
            <tbody>
              {SCORES.map(([label, show]) => (
                <tr key={label}>
                  <th scope="row">{label}</th>
                  <td>{show(quality.blind!.dev)}</td>
                  <td>{show(quality.blind!.test)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      {quality?.faults && (
        <section className="wide">
          <h2>What happens when it is killed</h2>
          <p>
            The process was killed once at every moment a run passes, on {quality.faults.databases.join(" and ")}. A kill
            counts as survived if the ticket ends as it would have, with every refund, plan change and mail exactly once.
          </p>
          <table>
            <thead>
              <tr>
                <th scope="col">Killed at</th>
                <th scope="col">Survived</th>
                <th scope="col">Kills</th>
              </tr>
            </thead>
            <tbody>
              {kinds.map(([kind, [good, all]]) => (
                <tr key={kind}>
                  <th scope="row">{kind}</th>
                  <td>{good.toLocaleString("en-US")}</td>
                  <td>{all.toLocaleString("en-US")}</td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr>
                <th scope="row">All</th>
                <td>{right.toLocaleString("en-US")}</td>
                <td>{kills.toLocaleString("en-US")}</td>
              </tr>
            </tfoot>
          </table>
        </section>
      )}
    </div>
  );
}
