import type { Palette } from "./canvas";
import { seeded } from "./rng";

/** The project grows from this many documents to the last. */
export const MIN_DOCS = 20;
export const MAX_DOCS = 2000;
/** Up to about this many documents an agent's own search reaches the whole project. */
const CONTEXT_DOCS = 100;
/** The reach of search over a small project, as a fraction of the field's inner radius. */
const WHOLE = 0.98;
const MAX_DOTS = 640;
const MIN_DOTS = 14;
const NARROW = 640;
const PAD = 18;
const HEAD = 34;
const FOOT = 10;

/** A spot around the task, -1..1 on each axis of a panel's field. */
interface Spot {
  x: number;
  y: number;
}

/** The facts one task needs, as a fraction of the field's inner radius and an angle: near ones first. */
const FACTS: { r: number; a: number }[] = [
  { r: 0.16, a: -0.6 },
  { r: 0.36, a: 2.4 },
  { r: 0.56, a: 0.9 },
  { r: 0.76, a: -2.3 },
  { r: 0.93, a: 0.05 },
];
/** A node the graph passes through on the way to a fact. */
const HOP = { r: 0.42, a: -2.9 };
/** The links of the graph: task (-1), the hop (-2), the facts by index. */
const LINKS: [number, number][] = [
  [-1, 0],
  [0, 2],
  [2, 4],
  [-1, -2],
  [-2, 1],
  [-2, 3],
];

export interface ScaleField {
  dots: Spot[];
}

/** The seeded documents: every viewer sees the same field; the first ones are shown first. */
export function buildField(): ScaleField {
  const random = seeded(11);
  const dots: Spot[] = [];
  while (dots.length < MAX_DOTS) {
    const x = random() * 2 - 1;
    const y = random() * 2 - 1;
    if (Math.hypot(x, y) < 0.08) continue;
    dots.push({ x, y });
  }
  return { dots };
}

const FIELD_DOTS = buildField().dots;

/** The project size at progress 0..1, even steps on a log scale. */
export const docsAt = (progress: number): number => MIN_DOCS * (MAX_DOCS / MIN_DOCS) ** progress;

const docsText = (docs: number): string => {
  const shown = docs < 100 ? Math.round(docs) : Math.round(docs / 10) * 10;
  return `${shown.toLocaleString("en-US")} documents`;
};

/** The canvas height for a width: side by side when wide, one over the other when narrow. */
export function sceneHeight(width: number): number {
  return width < NARROW ? 620 : 410;
}

interface Panel {
  x: number;
  y: number;
  w: number;
  h: number;
}

interface Field {
  cx: number;
  cy: number;
  hw: number;
  hh: number;
  /** The radius of the largest circle in the field. */
  inner: number;
}

function fieldOf(p: Panel): Field {
  const hw = p.w / 2 - PAD;
  const hh = (p.h - HEAD - FOOT) / 2 - PAD / 2;
  return {
    cx: p.x + p.w / 2,
    cy: p.y + HEAD + (p.h - HEAD - FOOT) / 2,
    hw,
    hh,
    inner: Math.min(hw, hh),
  };
}

const dotAt = (f: Field, d: Spot) => ({ x: f.cx + d.x * f.hw, y: f.cy + d.y * f.hh });
const polar = (f: Field, s: { r: number; a: number }) => ({ x: f.cx + Math.cos(s.a) * s.r * f.inner, y: f.cy + Math.sin(s.a) * s.r * f.inner });

type Context = CanvasRenderingContext2D;

function text(ctx: Context, value: string, x: number, y: number, font: string, colour: string, align: CanvasTextAlign = "left"): void {
  ctx.font = font;
  ctx.textAlign = align;
  ctx.textBaseline = "middle";
  ctx.fillStyle = colour;
  ctx.fillText(value, x, y);
  ctx.textAlign = "left";
}

function chrome(ctx: Context, pal: Palette, p: Panel, title: string, docs: number): void {
  text(ctx, title.toUpperCase(), p.x + PAD, p.y + HEAD / 2 + 2, `600 11.5px ${pal.mono}`, pal.ink);
  text(ctx, docsText(docs), p.x + p.w - PAD, p.y + HEAD / 2 + 2, `11.5px ${pal.mono}`, pal.ink3, "right");
}

/** The documents in the order they appear: the small project's first ones sit inside the circle search reaches. */
function ordered(f: Field): Spot[] {
  const fits = (d: Spot) => Math.hypot(d.x * f.hw, d.y * f.hh) < (WHOLE - 0.06) * f.inner;
  const first = FIELD_DOTS.filter(fits).slice(0, MIN_DOTS);
  return first.concat(FIELD_DOTS.filter((d) => !first.includes(d)));
}

function documents(ctx: Context, pal: Palette, f: Field, count: number, inside: ((x: number, y: number) => boolean) | null): void {
  const dots = ordered(f);
  for (let i = 0; i < count; i++) {
    const { x, y } = dotAt(f, dots[i]);
    const near = inside?.(x, y) === true;
    ctx.beginPath();
    ctx.arc(x, y, near ? 2.6 : 2.2, 0, Math.PI * 2);
    ctx.fillStyle = near ? pal.ink : pal.ink3;
    ctx.globalAlpha = near ? 0.75 : 0.4;
    ctx.fill();
  }
  ctx.globalAlpha = 1;
}

function fact(ctx: Context, pal: Palette, x: number, y: number, reached: boolean): void {
  ctx.beginPath();
  ctx.arc(x, y, 6.5, 0, Math.PI * 2);
  ctx.fillStyle = reached ? pal.ink : pal.paper;
  ctx.fill();
  if (!reached) {
    ctx.save();
    ctx.setLineDash([3, 3]);
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = pal.ink;
    ctx.stroke();
    ctx.restore();
  }
}

function task(ctx: Context, pal: Palette, f: Field): void {
  ctx.fillStyle = pal.ink;
  ctx.fillRect(f.cx - 8, f.cy - 8, 16, 16);
  ctx.font = `700 12.5px ${pal.body}`;
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  ctx.lineWidth = 4;
  ctx.strokeStyle = pal.paper;
  ctx.lineJoin = "round";
  ctx.strokeText("Task", f.cx, f.cy + 12);
  ctx.fillStyle = pal.ink;
  ctx.fillText("Task", f.cx, f.cy + 12);
  ctx.textAlign = "left";
}

/** Agentic search: grep and lookups find what reads like the task, so as the project grows they reach a smaller part of it around the task. */
function searchPanel(ctx: Context, pal: Palette, p: Panel, docs: number, count: number): void {
  const f = fieldOf(p);
  const reach = WHOLE * f.inner * Math.min(1, Math.sqrt(CONTEXT_DOCS / docs));
  const inside = (x: number, y: number) => Math.hypot(x - f.cx, y - f.cy) <= reach;
  documents(ctx, pal, f, count, inside);
  ctx.save();
  ctx.beginPath();
  ctx.rect(p.x + 4, p.y + HEAD - 4, p.w - 8, p.h - HEAD - FOOT + 8);
  ctx.clip();
  ctx.setLineDash([6, 5]);
  ctx.lineWidth = 1.4;
  ctx.strokeStyle = pal.ink;
  ctx.beginPath();
  ctx.arc(f.cx, f.cy, reach, 0, Math.PI * 2);
  ctx.stroke();
  ctx.restore();
  for (const s of FACTS) {
    const at = polar(f, s);
    fact(ctx, pal, at.x, at.y, inside(at.x, at.y));
  }
  task(ctx, pal, f);
  chrome(ctx, pal, p, "Agentic search", docs);
}

/** Graphico: the task is a hub; its links lead to the facts it needs, at any size. */
function graphPanel(ctx: Context, pal: Palette, p: Panel, docs: number, count: number): void {
  const f = fieldOf(p);
  documents(ctx, pal, f, count, null);
  const node = (i: number) => (i === -1 ? { x: f.cx, y: f.cy } : i === -2 ? polar(f, HOP) : polar(f, FACTS[i]));
  ctx.lineWidth = 1.6;
  ctx.strokeStyle = pal.ink;
  for (const [a, b] of LINKS) {
    const A = node(a);
    const B = node(b);
    const bend = 0.12;
    const cx = (A.x + B.x) / 2 - (B.y - A.y) * bend;
    const cy = (A.y + B.y) / 2 + (B.x - A.x) * bend;
    ctx.beginPath();
    ctx.moveTo(A.x, A.y);
    ctx.quadraticCurveTo(cx, cy, B.x, B.y);
    ctx.stroke();
  }
  const hop = node(-2);
  ctx.beginPath();
  ctx.arc(hop.x, hop.y, 4.5, 0, Math.PI * 2);
  ctx.fillStyle = pal.paper;
  ctx.fill();
  ctx.stroke();
  for (const s of FACTS) {
    const at = polar(f, s);
    fact(ctx, pal, at.x, at.y, true);
  }
  task(ctx, pal, f);
  chrome(ctx, pal, p, "Graphico", docs);
}


/** One frame: both methods at the same project size, side by side (one over the other on a narrow screen). */
export function drawScale(ctx: Context, pal: Palette, size: { w: number; h: number }, progress: number): void {
  const { w, h } = size;
  ctx.fillStyle = pal.paper;
  ctx.fillRect(0, 0, w, h);
  const docs = docsAt(progress);
  const count = Math.round(MIN_DOTS + (MAX_DOTS - MIN_DOTS) * ((docs - MIN_DOCS) / (MAX_DOCS - MIN_DOCS)));
  const stacked = w < NARROW;
  const a: Panel = stacked ? { x: 0, y: 0, w, h: h / 2 } : { x: 0, y: 0, w: w / 2, h };
  const b: Panel = stacked ? { x: 0, y: h / 2, w, h: h / 2 } : { x: w / 2, y: 0, w: w / 2, h };
  searchPanel(ctx, pal, a, docs, count);
  graphPanel(ctx, pal, b, docs, count);
  ctx.fillStyle = pal.rule;
  if (stacked) ctx.fillRect(0, h / 2, w, 1);
  else ctx.fillRect(w / 2, 0, 1, h);
}
