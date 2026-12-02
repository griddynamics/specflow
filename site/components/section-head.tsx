import type { JSX } from "react";

/** The head of a section: the short label over its line, then the title and the lede. */
export function SectionHead({ label, children }: Readonly<{ label: string; children: JSX.Element }>): JSX.Element {
  return (
    <div className="section-head">
      <p className="label">{label}</p>
      <div className="intro">{children}</div>
    </div>
  );
}
