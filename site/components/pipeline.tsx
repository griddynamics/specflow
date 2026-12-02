"use client";

import { useEffect, useMemo, useRef, useState, type JSX, type RefObject } from "react";
import {
  AddTile,
  Canvas,
  CanvasColumn,
  CanvasNode,
  CanvasZone,
  ConnectorCard,
  ConnectorGrid,
  Disclosure,
  Hub,
  Notice,
  type WireMotion,
  type WireView,
} from "@graphico/ui";
import { prefersReducedMotion } from "../lib/canvas";
import { backdropOf, HOLE_PAD, wirePath, type Box } from "../lib/pipeline-geometry";
import {
  ADD_DIALOG,
  FRAMES,
  SOURCE_CONNECTORS,
  ZONE_TEXT,
  type Frame,
  type FrameNode,
  type ZoneId,
} from "../lib/pipeline-script";

/** Every step of the loop is on screen this long. */
const STEP_MS = 1600;
const NAMES: Record<ZoneId, string> = { graph: "Graph", gap: "Gap", plan: "Plan" };

interface WireSpec {
  key: string;
  from: string;
  to: string;
  motion: WireMotion;
  down: boolean;
}

interface Measured {
  width: number;
  height: number;
  wires: WireView[];
  holes: { x: number; y: number; w: number; h: number }[];
  hub: { cx: number; cy: number } | null;
  /** Where the pointer points, in the stage's coordinates. */
  cursor: { x: number; y: number } | null;
}

const EMPTY: Measured = { width: 1, height: 1, wires: [], holes: [], hub: null, cursor: null };

/** Where the pointer goes in each of its places: an element, and how far right and down of its centre the tip sits. */
const CURSOR_TARGET: Record<NonNullable<Frame["cursor"]>, { at: string; dx: number; dy: number }> = {
  add: { at: '[data-zone="graph"] .gx-add__plus', dx: 0, dy: 0 },
  github: { at: ".pipe__dialog .gx-ccard:nth-child(3) .gx-ccard__icon", dx: 0, dy: 0 },
  /* On a yellow hub the tip sits beside the glyph, so the pointer presses the circle without hiding it. */
  graph: { at: '[data-anchor="graph"] .gx-hub__tile', dx: 22, dy: 20 },
  plan: { at: '[data-anchor="plan"] .gx-hub__tile', dx: 22, dy: 20 },
};

/** The wires of a frame, as the app draws them: sources into the Graph hub, hub to hub, hubs out to their channels and destinations. */
function wiresOf(frame: Frame): WireSpec[] {
  const nodes = frame.nodes.map((n): WireSpec => {
    const into = n.zone === "graph";
    return { key: n.id, from: into ? n.id : n.zone, to: into ? "graph" : n.id, motion: n.wire, down: n.zone === "gap" };
  });
  return [
    ...nodes,
    { key: "graph-gap", from: "graph", to: "gap", motion: frame.graphGap, down: false },
    { key: "gap-plan", from: "gap", to: "plan", motion: frame.gapPlan, down: false },
  ];
}

function cursorOf(stage: HTMLElement, frame: Frame): Measured["cursor"] {
  if (frame.cursor === undefined) return null;
  const target = CURSOR_TARGET[frame.cursor];
  const el = stage.querySelector(target.at);
  if (el === null) return null;
  const s = stage.getBoundingClientRect();
  const r = el.getBoundingClientRect();
  return { x: r.left - s.left + r.width / 2 + target.dx, y: r.top - s.top + r.height / 2 + target.dy };
}

function measure(root: HTMLElement, specs: readonly WireSpec[]): Omit<Measured, "cursor"> {
  const rect = root.getBoundingClientRect();
  const boxOf = (el: Element): Box => {
    const r = el.getBoundingClientRect();
    const l = r.left - rect.left;
    const t = r.top - rect.top;
    return { l, r: l + r.width, t, b: t + r.height, cx: l + r.width / 2, cy: t + r.height / 2 };
  };
  const tile = (id: string) => root.querySelector(`[data-anchor="${id}"] [data-hole]`);
  const wires: WireView[] = [];
  for (const spec of specs) {
    const from = tile(spec.from);
    const to = tile(spec.to);
    if (from === null || to === null) continue;
    const { d, ends } = wirePath(boxOf(from), boxOf(to), spec.down);
    wires.push({ key: spec.key, d, motion: spec.motion, ends });
  }
  const holes = [...root.querySelectorAll("[data-hole]")]
    .filter((el) => el.getClientRects().length > 0)
    .map(boxOf)
    .map((q) => ({ x: q.l - HOLE_PAD, y: q.t - HOLE_PAD, w: q.r - q.l + 2 * HOLE_PAD, h: q.b - q.t + 2 * HOLE_PAD }));
  const hubTile = tile("graph");
  const hub = hubTile === null ? null : boxOf(hubTile);
  return { width: Math.max(1, root.clientWidth), height: Math.max(1, root.clientHeight), wires, holes, hub };
}

const noop = () => undefined;

function Nodes({ nodes }: Readonly<{ nodes: FrameNode[] }>) {
  return nodes.map((n) => (
    <CanvasNode
      key={n.id}
      id={n.id}
      mark={n.mark}
      name={n.name}
      meta={n.meta}
      state={n.state}
      badge={n.badge}
      progress={n.progress}
      listing={n.listing}
      label={`${n.name}: ${n.meta}`}
      tag={n.tag}
    />
  ));
}

function ZoneHub({ id, frame }: Readonly<{ id: ZoneId; frame: Frame }>) {
  return (
    <CanvasColumn>
      <Hub id={id} label={NAMES[id]} {...frame.hubs[id]} />
    </CanvasColumn>
  );
}

function Add({ zone, big }: Readonly<{ zone: ZoneId; big: boolean }>) {
  return <AddTile big={big} label={ZONE_TEXT[zone].add} onPress={noop} />;
}

/** Steps through the frames while the figure is on screen; reduced motion shows the last frame only. */
function useStep(root: RefObject<HTMLElement | null>): number {
  const [step, setStep] = useState(0);
  useEffect(() => {
    const el = root.current;
    if (el === null) return undefined;
    let timer = 0;
    const onScreen = new IntersectionObserver(([entry]) => {
      window.clearInterval(timer);
      if (prefersReducedMotion()) setStep(FRAMES.length - 1);
      else if (entry.isIntersecting) timer = window.setInterval(() => setStep((s) => (s + 1) % FRAMES.length), STEP_MS);
    });
    onScreen.observe(el);
    return () => {
      onScreen.disconnect();
      window.clearInterval(timer);
    };
  }, [root]);
  return step;
}

/** Measures the canvas after each frame and on resize, for the wires, the clear spots of the background graph and the pointer. */
function useGeometry(root: RefObject<HTMLElement | null>, stage: RefObject<HTMLDivElement | null>, frame: Frame): Measured {
  const [measured, setMeasured] = useState<Measured>(EMPTY);
  useEffect(() => {
    const el = root.current;
    const box = stage.current;
    if (el === null || box === null) return undefined;
    const specs = wiresOf(frame);
    let raf = 0;
    const run = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => setMeasured({ ...measure(el, specs), cursor: cursorOf(box, frame) }));
    };
    run();
    const observer = new ResizeObserver(run);
    observer.observe(el);
    void document.fonts.ready.then(run);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(raf);
    };
  }, [root, stage, frame]);
  return measured;
}

/** The app's plus dialog of the sources, drawn in the canvas: every kind of source Graphico reads. */
function AddDialog() {
  return (
    <div className="pipe__scrim">
      <div className="gx-dialog pipe__dialog">
        <div className="gx-dialog__in">
          <div className="gx-dialog__top">
            <div>
              <p className="gx-eyebrow gx-dialog__eyebrow">{ADD_DIALOG.eyebrow}</p>
              <h2 className="gx-dialog__title">{ADD_DIALOG.title}</h2>
            </div>
            <span className="gx-dialog__close" aria-hidden="true">
              ×
            </span>
          </div>
          <Notice>{ADD_DIALOG.intro}</Notice>
          <ConnectorGrid>
            {SOURCE_CONNECTORS.map((c) => (
              <ConnectorCard key={c.kind} mark={c.mark} name={c.name} line={c.line} tag={ADD_DIALOG.tag} onPress={noop} />
            ))}
          </ConnectorGrid>
          <Disclosure summary={ADD_DIALOG.others}>{null}</Disclosure>
          <Notice>
            {ADD_DIALOG.alwaysOn} <u>{ADD_DIALOG.integrations}</u>.
          </Notice>
        </div>
      </div>
    </div>
  );
}

/** The pointer: it moves to what the person presses. */
function Pointer({ at }: Readonly<{ at: Measured["cursor"] }>) {
  const [last, setLast] = useState<{ x: number; y: number } | null>(null);
  if (at !== null && (last === null || at.x !== last.x || at.y !== last.y)) setLast(at);
  const spot = at ?? last;
  return (
    <svg
      className="pipe__pointer"
      data-on={at !== null}
      viewBox="0 0 24 24"
      aria-hidden="true"
      style={spot === null ? undefined : { transform: `translate(${String(spot.x)}px, ${String(spot.y)}px)` }}
    >
      <path d="M3 2l7.5 19 2.6-7.9L21 10.5z" />
    </svg>
  );
}

/** The app's Mission Control canvas, playing one project from no sources to a plan synced to Jira. */
export function Pipeline(): JSX.Element {
  const root = useRef<HTMLElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  const frame = FRAMES[useStep(root)];
  const geo = useGeometry(root, stage, frame);
  const backdrop = useMemo(
    () =>
      backdropOf({
        width: geo.width,
        height: geo.height,
        hub: geo.hub,
        holes: geo.holes,
        clearPaths: geo.wires.map((w) => w.d),
        reveal: frame.reveal,
      }),
    [geo, frame.reveal],
  );
  const zoneNodes = (zone: ZoneId) => frame.nodes.filter((n) => n.zone === zone);
  const graphNodes = zoneNodes("graph");
  const planNodes = zoneNodes("plan");
  return (
    <figure
      className="panel-box pipe"
      aria-label="Mission Control: a GitHub repository is added from the list of sources, the graph is built, gaps are answered in Slack, the plan syncs to Jira"
    >
      <div ref={stage} className="pipe__stage" data-cursor={frame.cursor} inert>
        <Canvas
          label="Mission Control canvas"
          rootRef={root}
          backdrop={backdrop}
          wires={{ width: geo.width, height: geo.height, items: geo.wires }}
        >
          <CanvasZone id="graph" label={ZONE_TEXT.graph.label} live={graphNodes.length > 0}>
            <CanvasColumn variant="scroll">
              <Nodes nodes={graphNodes} />
              <Add zone="graph" big={graphNodes.length === 0} />
            </CanvasColumn>
            <ZoneHub id="graph" frame={frame} />
          </CanvasZone>
          <CanvasZone id="gap" label={ZONE_TEXT.gap.label} live={frame.hubs.gap.state === "on"}>
            <ZoneHub id="gap" frame={frame} />
            <CanvasColumn variant="row">
              <Nodes nodes={zoneNodes("gap")} />
              <Add zone="gap" big />
            </CanvasColumn>
          </CanvasZone>
          <CanvasZone id="plan" label={ZONE_TEXT.plan.label} live={frame.hubs.plan.state === "on"}>
            <ZoneHub id="plan" frame={frame} />
            <CanvasColumn>
              <Nodes nodes={planNodes} />
              <Add zone="plan" big={planNodes.length === 0} />
            </CanvasColumn>
          </CanvasZone>
        </Canvas>
        {frame.dialog === true ? <AddDialog /> : null}
        <Pointer at={geo.cursor} />
      </div>
    </figure>
  );
}
