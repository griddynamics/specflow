import type { JSX } from "react";
import { ButtonLink } from "@graphico/ui";
import { Pipeline } from "../components/pipeline";
import { Scale } from "../components/scale";
import { SectionHead } from "../components/section-head";
import { SiteFooter } from "../components/site-footer";
import { SiteHeader } from "../components/site-header";
import { Untangle } from "../components/untangle";
import { Why } from "../components/why";
import { DEMO_MAILTO } from "../lib/links";

const HERO_PROOF = ["Your organization knowledge", "Your coding agents", "Your cloud"];
const BENCH_POINTS = [
  "how many of the facts the task needs reach the agent,",
  "how much unneeded text comes with them,",
  "whether the finished work passes the task's checks.",
];

function Hero(): JSX.Element {
  return (
    <section className="hero">
      <div className="wrap hero-grid">
        <div className="hero-copy">
          <p className="gx-eyebrow">One shared knowledge base for agentic delivery</p>
          <h1 className="display">Spec-driven development at enterprise scale.</h1>
          <p className="lede">
            A large project starts with hundreds of pages: specs, tickets, decks and meeting notes, written by different people at different
            times. Graphico refines them into one verified specification and finds contradictions and missing decisions. Coding agents then
            build from how everything connects, not one page at a time.
          </p>
          <div className="btn-row">
            <ButtonLink href={DEMO_MAILTO}>Book a demo</ButtonLink>
            <ButtonLink variant="ghost" href="#how">
              See how it works
            </ButtonLink>
          </div>
          <div className="hero-proof">
            {HERO_PROOF.map((text) => (
              <span key={text}>{text}</span>
            ))}
          </div>
        </div>
        <Untangle />
      </div>
    </section>
  );
}

export default function Home(): JSX.Element {
  return (
    <>
      <SiteHeader />
      <main id="top">
        <Hero />

        <section className="section" id="how">
          <div className="wrap">
            <SectionHead label="How it works">
              <>
                <h2 className="h2">Graphico connects the tools your teams already use.</h2>
                <p className="lede">
                  Whether you start a new product or add a feature to a system that already runs, what your team needs to know is spread across
                  tools and people. Graphico gathers it into one graph your team can review, so you see what the project already knows and
                  what is still open. Open questions go to the people who can answer them, in the channels they already use. Your agents read
                  the plan over MCP, and your team follows it in the task tracker it already uses.
                </p>
              </>
            </SectionHead>
            <Pipeline />
          </div>
        </section>

        <Why />

        <section className="section" id="grounding">
          <div className="wrap">
            <SectionHead label="Designed to scale">
              <>
                <h2 className="h2">
                  The bigger the project,{" "}
                  <br />
                  the fewer details an agent&apos;s search can reach.
                </h2>
                <p className="lede">
                  On a small project, an agent&apos;s search finds almost everything a task needs. Once the project grows to hundreds of
                  documents, what matters is how facts depend on each other: a rule that relies on an integration, a decision that changes a
                  limit somewhere else. Search does not see those links. Graphico maps them, so the agent follows them from the task instead of
                  searching.
                </p>
              </>
            </SectionHead>
            <Scale />
            <p className="tiny muted mt-24">Illustration, not a measurement. Dots are the project&apos;s documents.</p>
          </div>
        </section>

        <section className="section inv team" id="team">
          <div className="wrap">
            <SectionHead label="Built for teams">
              <>
                <h2 className="display">Large projects are never one person&apos;s job.</h2>
                <p className="lede">
                  A large project is delivered by many teams, vendors and stakeholders, often across time zones. Its decisions are made in
                  comments, calls and chat threads that nobody can find a month later. Graphico keeps every answer, who gave it and why, in
                  one shared workspace, so every team and every agent works from what the project has already agreed.
                </p>
              </>
            </SectionHead>
          </div>
        </section>

        <section className="section" id="benchmark">
          <div className="wrap">
            <div className="bench">
              <div className="stack-12">
                <p className="gx-eyebrow">Benchmark · in progress</p>
                <h3 className="h3">We are measuring this on real projects.</h3>
                <p className="small muted">Results will appear here.</p>
              </div>
              <div className="stack-12">
                <p>Same documents, same tasks, same coding agent. Once with agent search, once with Graphico. For each task we measure:</p>
                <ul>
                  {BENCH_POINTS.map((point) => (
                    <li key={point}>{point}</li>
                  ))}
                </ul>
              </div>
            </div>
          </div>
        </section>
      </main>
      <SiteFooter />
    </>
  );
}
