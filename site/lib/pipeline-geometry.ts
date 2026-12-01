// Copied from frontend/components/v2/canvas (canvas-geometry.ts `wirePath`, canvas-backdrop.ts `backdropOf`), so the landing canvas draws
// its wires and background graph exactly as the app does. Keep the two in step until they move into @graphico/ui.
import type { BackdropView } from "@graphico/ui";

export interface Box {
  l: number;
  r: number;
  t: number;
  b: number;
  cx: number;
  cy: number;
}

const GAP = 6;
const MIN_REACH = 30;
/** Rooms kept clear around a tile or label. */
export const HOLE_PAD = 16;

type Point = readonly [number, number];

/** A curve from tile `a` to tile `b`: sideways when `b` is to the right of `a`, else straight down (or up); `down` forces it vertical. */
export function wirePath(a: Box, b: Box, down: boolean): { d: string; ends: readonly [Point, Point] } {
  if (!down && b.l >= a.r - 4) {
    const s: Point = [a.r + GAP, a.cy];
    const e: Point = [b.l - GAP, b.cy];
    const dx = Math.max(MIN_REACH, (e[0] - s[0]) / 2);
    return {
      d: `M${String(s[0])} ${String(s[1])} C${String(s[0] + dx)} ${String(s[1])} ${String(e[0] - dx)} ${String(e[1])} ${String(e[0])} ${String(e[1])}`,
      ends: [s, e],
    };
  }
  const below = b.t > a.b;
  const s: Point = [a.cx, below ? a.b + GAP : a.t - GAP];
  const e: Point = [b.cx, below ? b.t - GAP : b.b + GAP];
  const dy = (e[1] - s[1]) / 2;
  return {
    d: `M${String(s[0])} ${String(s[1])} C${String(s[0])} ${String(s[1] + dy)} ${String(e[0])} ${String(e[1] - dy)} ${String(e[0])} ${String(e[1])}`,
    ends: [s, e],
  };
}

interface Dot {
  x: number;
  y: number;
  /** A little jitter on the order the dots light up in. */
  j: number;
  r: number;
}

const COUNT = 60;
const SEED = 42;
const LINKS_PER_POINT = 2;
const MAX_LINK = 0.15;

function random(seed: number): () => number {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const GRAPH = (() => {
  const next = random(SEED);
  const points: Dot[] = Array.from({ length: COUNT }, () => ({
    x: 0.02 + next() * 0.96,
    y: 0.04 + next() * 0.92,
    j: next(),
    r: 1.2 + next() * 0.8,
  }));
  const links: [number, number][] = [];
  points.forEach((p, i) => {
    points
      .map((q, j) => ({ j, d: (p.x - q.x) ** 2 * 3 + (p.y - q.y) ** 2 }))
      .filter((o) => o.j !== i)
      .toSorted((a, b) => a.d - b.d)
      .slice(0, LINKS_PER_POINT)
      .forEach((o) => {
        if (!links.some(([a, b]) => a === o.j && b === i)) links.push([i, o.j]);
      });
  });
  return { points, links };
})();

export interface BackdropInput {
  width: number;
  height: number;
  hub: { cx: number; cy: number } | null;
  holes: BackdropView["holes"];
  clearPaths: readonly string[];
  /** 0..1.01: the share lit; above 1 everything. */
  reveal: number;
}

export function backdropOf(input: BackdropInput): BackdropView {
  const { width: w, height: h, reveal } = input;
  const c = input.hub ?? { cx: w * 0.25, cy: h / 2 };
  const dist = GRAPH.points.map((p) => Math.hypot(p.x * w - c.cx, p.y * h - c.cy));
  const far = Math.max(...dist) || 1;
  const lit = GRAPH.points.map((p, i) => 0.85 * ((dist[i] ?? 0) / far) + 0.15 * p.j < reveal);
  const dots = GRAPH.points.map((p, i) => ({ x: p.x * w, y: p.y * h, r: p.r, lit: lit[i] }));
  const lines = GRAPH.links
    .filter(
      ([a, b]) =>
        Math.hypot(
          ((GRAPH.points[a]?.x ?? 0) - (GRAPH.points[b]?.x ?? 0)) * w,
          ((GRAPH.points[a]?.y ?? 0) - (GRAPH.points[b]?.y ?? 0)) * h,
        ) <=
        MAX_LINK * w,
    )
    .map(([a, b]) => ({
      x1: (GRAPH.points[a]?.x ?? 0) * w,
      y1: (GRAPH.points[a]?.y ?? 0) * h,
      x2: (GRAPH.points[b]?.x ?? 0) * w,
      y2: (GRAPH.points[b]?.y ?? 0) * h,
      lit: lit[a] && lit[b],
    }));
  return { width: w, height: h, dots, lines, holes: input.holes, clearPaths: input.clearPaths };
}
