import { Fragment, type ReactNode } from "react";
import { moment, NODES, plain, usd } from "./format";
import type { Author, Step } from "./types";

export const AUTHORS: Record<Author, string> = { code: "Worked out by code", model: "By the model", person: "By a person" };
const ORDER: Author[] = ["code", "model", "person"];

/** One ticket as a page of an account book. An entry stands in the column of whoever is answerable for it. */
export function Ledger({
  steps,
  total,
  waiting,
  waitingFor = "Approval",
  selected,
  select,
  detail,
}: {
  steps: Step[];
  total?: number;
  waiting?: ReactNode;
  waitingFor?: string;
  selected?: number | null;
  select?: (index: number) => void;
  detail?: ReactNode;
}) {
  return (
    <table className="ledger">
      <thead>
        <tr>
          <th scope="col">Step</th>
          {ORDER.map((author) => (
            <th scope="col" key={author} className={author}>
              {AUTHORS[author]}
            </th>
          ))}
          <th scope="col" className="amount">
            Amount
          </th>
        </tr>
      </thead>
      <tbody>
        {steps.map((step, index) => (
          <Fragment key={index}>
            <tr className={selected === index ? "chosen" : undefined}>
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
              {ORDER.map((author) => (
                <td key={author} className={step.by === author ? author : "empty"} data-author={AUTHORS[author]}>
                  {step.by === author && <Entry step={step} />}
                </td>
              ))}
              <td className="amount">{step.amount_cents !== undefined && usd(step.amount_cents)}</td>
            </tr>
            {selected === index && detail && (
              <tr className="detail">
                <td colSpan={5}>{detail}</td>
              </tr>
            )}
          </Fragment>
        ))}
        {waiting && (
          <tr className="open-entry">
            <th scope="row">{waitingFor}</th>
            <td className="empty" />
            <td className="empty" />
            <td className="person" data-author={AUTHORS.person}>
              {waiting}
            </td>
            <td className="amount" />
          </tr>
        )}
      </tbody>
      {total !== undefined && (
        <tfoot>
          <tr>
            <th scope="row" colSpan={4}>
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
