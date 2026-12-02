import type { JSX } from "react";
import { SectionHead } from "./section-head";

interface Reason {
  tag: string;
  text: string;
  /** What teams live with today. */
  without: string;
}

const REASONS: Reason[] = [
  {
    tag: "Faster",
    text: "Independent stories run in parallel. Each agent claims its own.",
    without: "Agents queue behind each other, or two pick up the same work.",
  },
  {
    tag: "Cheaper",
    text: "Agents do not read whole documents. Each task starts at its place in the graph and hops only to the facts linked to it.",
    without: "Every run reads the whole documentation again.",
  },
  {
    tag: "Better quality",
    text: "Unclear requirements fail fast: in the plan, not halfway through the build.",
    without: "Gaps show up halfway through the build.",
  },
];

/** Why Graphico: what teams live with today against Graphico, one row per reason. */
export function Why(): JSX.Element {
  return (
    <section className="section why" aria-label="Why Graphico">
      <div className="wrap">
        <SectionHead label="Why Graphico">
          <h2 className="h2">
            The missing link between your raw documents{" "}
            <br />
            and your coding agents.
          </h2>
        </SectionHead>
        <div className="why-c__table">
          <p className="why-c__th" aria-hidden="true" />
          <p className="why-c__th">Today</p>
          <p className="why-c__th">With Graphico</p>
          {REASONS.map((r) => (
            <div key={r.tag} className="why-c__row">
              <p className="why-c__tag">{r.tag}</p>
              <p className="why-c__without">{r.without}</p>
              <p className="why-c__with">{r.text}</p>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}
