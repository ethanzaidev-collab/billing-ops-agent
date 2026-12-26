import { useEffect, useState } from "react";
import { ask, session as connection, useLive } from "./api";
import { Approvals } from "./Approvals";
import { Figures } from "./Figures";
import { name } from "./format";
import { Outside } from "./Outside";
import { SignIn } from "./SignIn";
import { Tickets } from "./Tickets";
import type { Session, Waiting } from "./types";

function useRoute(): string[] {
  const [hash, setHash] = useState(location.hash);
  useEffect(() => {
    const changed = () => setHash(location.hash);
    addEventListener("hashchange", changed);
    return () => removeEventListener("hashchange", changed);
  }, []);
  return hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
}

export function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [problem, setProblem] = useState("");
  const load = () =>
    ask<Session>("/session").then(
      (fresh) => {
        setSession(fresh);
        setProblem("");
      },
      (error: Error) => setProblem(error.message),
    );
  useEffect(() => {
    connection.ended = () => void load();
    void load();
  }, []);
  if (problem) return <p className="alone problem">{problem}</p>;
  if (!session) return null;
  if (!session.person) return <SignIn session={session} done={load} />;
  // Keyed by person: whoever takes the seat must not see, for a moment, what waited for the one before.
  return <Desk key={session.person} session={session} person={session.person} signedOut={load} />;
}

function Desk({ session, person, signedOut }: { session: Session; person: string; signedOut: () => void }) {
  const [page = "tickets", id] = useRoute();
  const waiting = useLive<Waiting[]>("/approvals");
  const count = waiting.data?.length ?? 0;
  const signOut = () => ask("/session", "DELETE").then(signedOut);
  const link = (target: string, label: string) => (
    <a href={`#/${target}`} aria-current={page === target ? "page" : undefined}>
      {label}
    </a>
  );
  return (
    <div className={session.playground ? "desk with-outside" : "desk"}>
      <header>
        <h1>
          <span>Quillmere</span> billing desk
        </h1>
        <nav aria-label="Pages">
          {link("tickets", "Tickets")}
          <a href="#/approvals" aria-current={page === "approvals" ? "page" : undefined}>
            Approvals{count > 0 && <b className="count">{count}</b>}
          </a>
          {link("figures", "Figures")}
        </nav>
        <p className="who">
          {session.offline && (
            <span className="mode" title="A few keyword rules stand in for the model. Set a key in .env to use a real one.">
              Offline mode, no real model
            </span>
          )}
          {!session.offline && <span className="mode">Model: {session.model}</span>}
          <span>{name(person)}</span>
          <button className="quiet" onClick={signOut}>
            Sign out
          </button>
        </p>
      </header>
      <main>
        {page === "approvals" ? (
          <Approvals waiting={waiting.data} error={waiting.error} decided={waiting.again} person={person} />
        ) : page === "figures" ? (
          <Figures />
        ) : (
          <Tickets open={id ?? null} playground={!!session.playground} />
        )}
      </main>
      {session.playground && <Outside person={person} people={session.playground} switched={signedOut} />}
    </div>
  );
}
