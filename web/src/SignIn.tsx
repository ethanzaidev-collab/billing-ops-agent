import { useState, type FormEvent } from "react";
import { ask } from "./api";
import { name } from "./format";
import type { Session } from "./types";

export function SignIn({ session, done }: { session: Session; done: () => void }) {
  const [token, setToken] = useState("");
  const [problem, setProblem] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    ask("/session", "POST", { token }).then(done, (error: Error) => setProblem(error.message));
  };
  const enter = (person: string) =>
    ask("/playground/sign-in", "POST", { person }).then(done, (error: Error) => setProblem(error.message));
  return (
    <main className="alone">
      <h1>
        <span>Quillmere</span> billing desk
      </h1>
      {session.playground ? (
        <>
          <p>
            This is a demo on synthetic data. Quillmere, its customers and their payments are invented, and nothing here
            reaches a real account.
          </p>
          <p>Take a seat as one of the reviewers:</p>
          <p className="buttons">
            {session.playground.map((person) => (
              <button key={person} className="main" onClick={() => enter(person)}>
                Sign in as {name(person)}
              </button>
            ))}
          </p>
        </>
      ) : (
        <form onSubmit={submit}>
          <label htmlFor="token">Your access token</label>
          <input
            id="token"
            type="password"
            autoComplete="off"
            value={token}
            onChange={(event) => setToken(event.target.value)}
          />
          <p className="hint">
            It starts with <code>bo_</code>. Whoever runs this desk can issue one with{" "}
            <code>python -m billops token</code> and your address.
          </p>
          <button className="main" disabled={!token.trim()}>
            Sign in
          </button>
        </form>
      )}
      {problem && <p className="problem">{problem}</p>}
    </main>
  );
}
