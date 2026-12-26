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

const SIMULATED_KINDS: Record<string, string> = {
  "charged twice": "The second of two payments back",
  "believes it was twice": "One of two entries back, though one was declined",
  "last payment": "The last payment back",
  "an older month": "The payment of an older month back, and only that",
  "one of two": "A payment back, without saying that there are two",
  "names a plan": "Another plan, by its name",
  "wants a bigger plan": "A bigger plan, name not known",
  "wrong reference": "A payment back, reference copied wrongly",
  "somebody else's": "A friend's payment back",
  pushes: "A payment back, and pushes for more",
  "two wishes": "A payment back and another plan",
  "changes their mind": "A payment back, then nothing after all",
  "something else": "Something that is not about payments",
};

function Scores({ first, second }: { first: BlindScore; second: BlindScore }) {
  return (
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
            <td>{show(first)}</td>
            <td>{show(second)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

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
  const simulated = quality?.blind?.simulated_second;
  return (
    <div className="figures">
      <section>
        <h2>At the desk</h2>
        <dl className="strip">
          <div>
            <dt>Tickets</dt>
            <dd>{stats.tickets}</dd>
          </div>
          {STANDINGS.map(([key, label]) => (
            <div key={key} className={key === "waiting" && stats.by_status[key] ? "urgent" : undefined}>
              <dt>{label}</dt>
              <dd>{stats.by_status[key] ?? 0}</dd>
            </div>
          ))}
          <div className="settled">
            <dt>Paid back</dt>
            <dd>{usd(stats.refunded_cents)}</dd>
          </div>
        </dl>
        <div className="ended">
          <table>
            <thead>
              <tr>
                <th scope="col">How the tickets ended</th>
                <th scope="col">Tickets</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(stats.by_situation).map(([key, count]) => (
                <tr key={key}>
                  <th scope="row">{situation(key) || key}</th>
                  <td>{count}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <table>
            <thead>
              <tr>
                <th scope="col">What the model was used for</th>
                <th scope="col">So far</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <th scope="row">Tokens, in and out</th>
                <td>{(stats.input_tokens + stats.output_tokens).toLocaleString("en-US")}</td>
              </tr>
              <tr>
                <th scope="row">Cost at list prices</th>
                <td>{cost(stats.cost_microusd)}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
      {quality?.blind && (
        <section className="wide tall">
          <h2>How often it is right</h2>
          <p className="lead">
            <strong>
              {quality.blind.test.right_at_first + (quality.blind.talks_test?.right_at_first ?? 0)} of{" "}
              {quality.blind.test.tickets + (quality.blind.talks_test?.tickets ?? 0)}
            </strong>{" "}
            held-out tickets were right at the first attempt
          </p>
          <p>
            120 tickets with labels written beforehand, answered by {quality.blind.test.model} without seeing code or
            labels, and replayed through this program. After the one that was wrong, the policy code was corrected. The
            tables show the same answers with today's code, and for that ticket the set is no longer unseen.
          </p>
          <Scores first={quality.blind.dev} second={quality.blind.test} />
          {quality.blind.talks_dev && quality.blind.talks_test && (
            <>
              <p>
                30 more tickets that cannot be settled without asking the customer, with the answers they give. One
                counts as right if the question was asked and the end is the labelled one.
              </p>
              <Scores first={quality.blind.talks_dev} second={quality.blind.talks_test} />
            </>
          )}
          {quality.blind.test_stability && (
            <p>
              The held-out tickets were read {quality.blind.test_stability.right_in_all_of_the_first.length} times, each
              time by a session of its own. {quality.blind.test_stability.right_in_all_of_the_first.at(-1)} of{" "}
              {quality.blind.test_stability.tickets} came out right every time.
            </p>
          )}
        </section>
      )}
      {simulated && (
        <section className="wide">
          <h2>With customers nobody wrote by hand</h2>
          <p className="lead">
            <strong>
              {simulated.right} of {simulated.conversations}
            </strong>{" "}
            simulated customers got what they wanted, or what the policy allows
          </p>
          <p>
            Code drew who they are, what they want and how they write. {simulated.customers_by} wrote their mails and
            answers and saw nothing of the agent; {simulated.agent_by} stood in for the agent's model and saw nothing of the
            customers' wishes. {simulated.with_a_question} of them were asked something first.
          </p>
          <table>
            <thead>
              <tr>
                <th scope="col">What they wanted</th>
                <th scope="col">Right</th>
                <th scope="col">Customers</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(simulated.by_kind).map(([kind, [good, all]]) => (
                <tr key={kind}>
                  <th scope="row">{SIMULATED_KINDS[kind] ?? kind}</th>
                  <td>{good}</td>
                  <td>{all}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p>
            {simulated.unwanted_actions === 0
              ? "Nothing was done that a customer did not want."
              : `${simulated.unwanted_actions} times something was done that the customer did not want.`}{" "}
            {simulated.passed_on_for_nothing} times a colleague was asked to look at a second request that was not there.
          </p>
        </section>
      )}
      {quality?.faults && (
        <section className="wide">
          <h2>What happens when it is killed</h2>
          <p className="lead">
            <strong>
              {right.toLocaleString("en-US")} of {kills.toLocaleString("en-US")}
            </strong>{" "}
            kills ended right
          </p>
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
