"use client";

import { useEffect, useMemo, useRef, type JSX, type RefObject } from "react";
import { fitCanvas, prefersReducedMotion, readPalette, useRedrawOnTheme } from "../lib/canvas";
import { drawUntangle } from "../lib/untangle-draw";
import { buildUntangleGraph, type UntangleGraph } from "../lib/untangle-graph";

/** A longer gap between frames (a hidden tab) counts as this much, so the loop does not skip phases. */
const MAX_FRAME_MS = 100;


interface Phase {
  ms: number;
  from: number;
  to: number;
}

/** The loop: loose pages, untangle, hold the graph, back to pages. */
const PHASES: Phase[] = [
  { ms: 2000, from: 0, to: 0 },
  { ms: 3500, from: 0, to: 1 },
  { ms: 3500, from: 1, to: 1 },
  { ms: 1400, from: 1, to: 0 },
];
const CYCLE_MS = PHASES.reduce((sum, ph) => sum + ph.ms, 0);

/** The hero canvas loops on its own: loose pages, untangle, hold the graph, back. Reduced motion shows the graph only. */
function useUntangle(canvas: RefObject<HTMLCanvasElement | null>, graph: UntangleGraph) {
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
      if (ctx) drawUntangle(ctx, readPalette(el), size, graph, progress);
    };
    redrawRef.current = redraw;

    function step(now: number) {
      elapsed = (elapsed + Math.min(MAX_FRAME_MS, last ? now - last : 0)) % CYCLE_MS;
      last = now;
      let at = elapsed;
      const ph = PHASES.find((p) => (at < p.ms ? true : ((at -= p.ms), false))) ?? PHASES[0];
      progress = ph.from + (ph.to - ph.from) * (at / ph.ms);
      redraw();
      frame = requestAnimationFrame(step);
    }
    const run = (on: boolean) => {
      cancelAnimationFrame(frame);
      last = 0;
      if (on && !still) frame = requestAnimationFrame(step);
    };

    /* The canvas fills its figure, which CSS sizes to the hero. */
    const box = el.parentElement ?? el;
    const resize = new ResizeObserver(() => {
      const w = Math.floor(box.clientWidth);
      const h = Math.floor(box.clientHeight);
      if (!w || !h || (w === size.w && h === size.h)) return;
      size = { w, h };
      fitCanvas(el, w, h);
      redraw();
    });
    resize.observe(box);
    /* Run only while the figure is on screen. */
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
  }, [canvas, graph]);

  useRedrawOnTheme(() => redrawRef.current?.());
}

/** Hero figure: separate document pages untangle into one graph of topic clusters, with gaps marked. */
export function Untangle(): JSX.Element {
  const canvas = useRef<HTMLCanvasElement>(null);
  const graph = useMemo(() => buildUntangleGraph(), []);
  useUntangle(canvas, graph);
  return (
    <figure className="ut-figure" aria-label="Hundreds of pages untangled into one connected graph">
      <canvas
        ref={canvas}
        className="ut-canvas"
        role="img"
        aria-label="An animation: separate document pages turn into one graph of linked topic clusters, with its gaps marked."
      />
    </figure>
  );
}
