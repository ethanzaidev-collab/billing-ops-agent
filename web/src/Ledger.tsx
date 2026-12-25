import { Fragment, type ReactNode } from "react";
import { moment, NODES, plain, usd } from "./format";
import type { Author, Step } from "./types";

const WHO: Record<Author, string> = { code: "Code", model: "Model", person: "Person" };

/** Who is answerable for a line: said once above the ledger, then shown by the mark on every line. */
export function Legend() {
  return (
    <ul className="legend" aria-label="Who is answerable for a step">
      <li>
        <span className="mark code">Code</span> works it out
      </li>
      <li>
        <span className="mark model">Model</span> reads and words
      </li>
      <li>
        <span className="mark person">Person</span> decides
      </li>
    </ul>
  );
}

/** One ticket as a ledger: a line for each step, marked with who is answerable for it, and the money in its own column. */
export function Ledger({
  steps,
  total,
  waiting,
  waitingFor = "Approval",
  waitingBy = "Person",
  urgent = true,
  selected,
  select,
  detail,
}: {
  steps: Step[];
  total?: number;
  waiting?: ReactNode;
  waitingFor?: string;
  waitingBy?: string;
  urgent?: boolean;
  selected?: number | null;
  select?: (index: number) => void;
  detail?: ReactNode;
}) {
  return (
    <table className="ledger">
      <thead>
        <tr>
          <th scope="col">Step</th>
          <th scope="col" className="by">
            By
          </th>
          <th scope="col">What happened</th>
          <th scope="col" className="amount">
            Amount
          </th>
        </tr>
      </thead>
      <tbody>
        {steps.map((step, index) => (
          <Fragment key={index}>
            <tr className={selected === index ? `by-${step.by} chosen` : `by-${step.by}`}>
              <th scope="row">
                {step.node === steps[index - 1]?.node && step.node.startsWith("read_") ? null : select ? (
                  <button className="step" aria-expanded={selected === index} onClick={() => select(index)}>
                    {NODES[step.node] ?? step.node}
                  </button>
                ) : (
                  (NODES[step.node] ?? step.node)
                )}
                {moment(step.at) !== moment(steps[index - 1]?.at ?? "") && <time dateTime={step.at}>{moment(step.at)}</time>}
              </th>
              <td className="by">
                <span className={`mark ${step.by}`}>{WHO[step.by]}</span>
              </td>
              <td className={step.by}>
                <Entry step={step} />
              </td>
              <td className={step.node === "execute" ? "amount paid" : "amount"}>
                {step.amount_cents !== undefined && usd(step.amount_cents)}
              </td>
            </tr>
            {selected === index && detail && (
              <tr className="detail">
                <td colSpan={4}>{detail}</td>
              </tr>
            )}
          </Fragment>
        ))}
        {waiting && (
          <tr className={urgent ? "open-entry urgent" : "open-entry"}>
            <th scope="row">{waitingFor}</th>
            <td className="by">
              <span className="mark person">{waitingBy}</span>
            </td>
            <td className="person">{waiting}</td>
            <td className="amount" />
          </tr>
        )}
      </tbody>
      {total !== undefined && (
        <tfoot>
          <tr>
            <th scope="row" colSpan={3}>
              Paid back
            </th>
            <td className="amount">{usd(total)}</td>
          </tr>
        </tfoot>
      )}
    </table>
  );
}

function Entry({ step }: { step: Step }) {
  return (
    <>
      <p>{plain(step.what)}</p>
      {step.basis && step.basis.length > 0 && (
        <ul>
          {step.basis.map((line, index) => (
            <li key={index}>
              <bdi>{plain(line)}</bdi>
            </li>
          ))}
        </ul>
      )}
      {step.note && (
        <p className="note">
          Note: <bdi>{plain(step.note)}</bdi>
        </p>
      )}
    </>
  );
}
