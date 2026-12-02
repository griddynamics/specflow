"use client";

import { useEffect, useRef, type JSX } from "react";
import { fitCanvas, prefersReducedMotion, readPalette, useRedrawOnTheme } from "../lib/canvas";
import { drawScale, sceneHeight } from "../lib/scale-draw";

/** A longer gap between frames (a hidden tab) counts as this much, so the loop does not skip phases. */
const MAX_FRAME_MS = 100;

interface Phase {
  ms: number;
  from: number;
  to: number;
}

/** The loop: a small project, the project grows, hold the large one, back to small. */
const PHASES: Phase[] = [
  { ms: 1800, from: 0, to: 0 },
  { ms: 9000, from: 0, to: 1 },
  { ms: 3500, from: 1, to: 1 },
  { ms: 1200, from: 1, to: 0 },
];
const CYCLE_MS = PHASES.reduce((sum, ph) => sum + ph.ms, 0);

const ease = (t: number) => (t < 0.5 ? 2 * t * t : 1 - (-2 * t + 2) ** 2 / 2);

/** An agent's own search and Graphico at the same project size, while the project grows. Reduced motion shows the largest project. */
export function Scale(): JSX.Element {
  const canvas = useRef<HTMLCanvasElement>(null);
  const redrawRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    const el = canvas.current;
    if (!el) return undefined;
    const still = prefersReducedMotion();
    let progress = still ? 1 : 0;
    let elapsed = 0;
    let last = 0;
    let frame = 0;
    let visible = false;
    let size = { w: 0, h: 0 };
    const redraw = () => {
      const ctx = size.w ? el.getContext("2d") : null;
      if (ctx) drawScale(ctx, readPalette(el), size, progress);
    };
    redrawRef.current = redraw;

    function step(now: number) {
      elapsed = (elapsed + Math.min(MAX_FRAME_MS, last ? now - last : 0)) % CYCLE_MS;
      last = now;
      let at = elapsed;
      const ph = PHASES.find((p) => (at < p.ms ? true : ((at -= p.ms), false))) ?? PHASES[0];
      progress = ph.from + (ph.to - ph.from) * ease(at / ph.ms);
      redraw();
      frame = requestAnimationFrame(step);
    }
    const run = (on: boolean) => {
      cancelAnimationFrame(frame);
      last = 0;
      if (on && !still) frame = requestAnimationFrame(step);
    };

    const box = el.parentElement ?? el;
    const resize = new ResizeObserver(() => {
      const w = Math.floor(box.clientWidth);
      if (!w || w === size.w) return;
      size = { w, h: sceneHeight(w) };
      fitCanvas(el, size.w, size.h);
      redraw();
    });
    resize.observe(box);
    const onScreen = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting === visible) return;
      visible = entry.isIntersecting;
      run(visible);
    });
    onScreen.observe(el);
    return () => {
      resize.disconnect();
      onScreen.disconnect();
      cancelAnimationFrame(frame);
      redrawRef.current = null;
    };
  }, []);

  useRedrawOnTheme(() => redrawRef.current?.());

  return (
    <figure className="panel-box scale" aria-label="An agent's own search and Graphico while a project grows from 20 to 2,000 documents">
      <div className="scale__field">
        <canvas
          ref={canvas}
          role="img"
          aria-label="As the project grows, the part of it an agent's own search reaches shrinks around the task and the facts the task needs fall out of reach. In Graphico the task links to the same facts at every size."
        />
      </div>
      <figcaption className="scale__legend">
        <span>
          <i className="task" />
          Task
        </span>
        <span>
          <i className="need" />
          Fact the task needs
        </span>
        <span>
          <i className="miss" />
          Fact out of reach
        </span>
        <span>
          <i className="reach" />
          What the agent&apos;s search reaches
        </span>
        <span>
          <i className="line" />
          Link in the graph
        </span>
      </figcaption>
    </figure>
  );
}
