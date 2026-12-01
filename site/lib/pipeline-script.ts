// The frames of the pipeline animation: the Mission Control canvas of the app, one project from empty to a synced plan.
// Every word, state and badge is one the app shows (frontend/components/v2/canvas); only the project data is made up.
import type { CanvasState, HubProps, NodeBadge, VendorKind, WireMotion } from "@graphico/ui";

export type ZoneId = "graph" | "gap" | "plan";

export interface FrameNode {
  id: string;
  zone: ZoneId;
  mark: VendorKind;
  name: string;
  meta: string;
  state: CanvasState;
  badge: NodeBadge | null;
  progress: number | null;
  listing?: boolean;
  tag?: string;
  wire: WireMotion;
}

export type FrameHub = Pick<HubProps, "state" | "tooltip" | "progress" | "pill" | "decision">;

export interface Frame {
  hubs: Record<ZoneId, FrameHub>;
  nodes: FrameNode[];
  /** Hub to hub wires: graph to gap, gap to plan. */
  graphGap: WireMotion;
  gapPlan: WireMotion;
  /** 0..1.01: how much of the background graph is lit. */
  reveal: number;
  /** What the pointer is on, if it shows: the plus of the sources, a card of the plus dialog, a yellow hub. */
  cursor?: "add" | "github" | "graph" | "plan";
  /** The plus dialog of the sources is open. */
  dialog?: boolean;
}

/** The source connections of the plus dialog, in the app's order and words (frontend/components/v2/connectors.ts). */
export const SOURCE_CONNECTORS: { kind: string; mark: VendorKind; name: string; line: string }[] = [
  { kind: "upload", mark: "upload", name: "Upload", line: "Files from your computer" },
  { kind: "gdrive", mark: "gdrive", name: "Google Drive", line: "A shared folder, read when it is added" },
  { kind: "github", mark: "github", name: "GitHub repository", line: "Cloned; not read by builds yet" },
  { kind: "confluence", mark: "confluence", name: "Confluence link", line: "A page or a space, following its links" },
  { kind: "jira_epic", mark: "jira", name: "Jira epic", line: "An epic and every issue under it" },
  { kind: "drawio", mark: "drawio", name: "diagrams.net link", line: "A diagram, one document per page" },
  { kind: "linear_project", mark: "linear", name: "Linear project", line: "A project or issue and its issues" },
  { kind: "box", mark: "box", name: "Box link", line: "A folder, a file or a shared link from Box" },
  { kind: "dropbox", mark: "dropbox", name: "Dropbox link", line: "A folder, a file or a shared link" },
  { kind: "notion", mark: "notion", name: "Notion pages", line: "Pages and databases, read once" },
];

/** The words of the plus dialog of the sources (frontend/components/v2/canvas/canvas-copy.ts). */
export const ADD_DIALOG = {
  eyebrow: "01 · Graph",
  title: "Add a source",
  intro: "Graphico imports what you add, once, and builds one graph from it. A changed document is added again.",
  tag: "Available",
  others: "Connections for the other stages",
  alwaysOn: "Always on: MCP for coding agents. Apps are connected in",
  integrations: "Integrations",
} as const;

export const ZONE_TEXT: Record<ZoneId, { label: string; add: string }> = {
  graph: { label: "01 · Graph", add: "Add source" },
  gap: { label: "02 · Gap", add: "Add channel" },
  plan: { label: "03 · Plan", add: "Add destination" },
};

const off = (tooltip: string): FrameHub => ({ state: "off", tooltip, progress: null });
const wait = (tooltip: string): FrameHub => ({ state: "wait", tooltip, progress: null });
const busy = (tooltip: string): FrameHub => ({ state: "busy", tooltip, progress: "unknown" });
const on = (tooltip: string, pill?: string): FrameHub => ({ state: "on", tooltip, progress: null, pill });
const ready = (tooltip: string, label: string): FrameHub => ({ state: "ready", tooltip, progress: null, decision: { label, yellow: true } });

const done = (id: string, mark: VendorKind, name: string, meta: string, zone: ZoneId = "graph"): FrameNode => ({
  id,
  zone,
  mark,
  name,
  meta,
  state: "on",
  badge: "ok",
  progress: null,
  wire: "on",
});
const importing = (id: string, mark: VendorKind, name: string, meta: string, progress: number | null): FrameNode => ({
  id,
  zone: "graph",
  mark,
  name,
  meta,
  state: "busy",
  badge: "spin",
  progress: progress ?? 0,
  listing: progress === null,
  wire: "flow",
});
const flowing = (n: FrameNode): FrameNode => ({ ...n, wire: "flow" });

const NOTION = done("notion", "notion", "Checkout notes", "12 pages · Notion");
const DRIVE = done("drive", "gdrive", "Specs folder", "24 files · Google Drive");
const GITHUB = done("github", "github", "checkout-service", "Cloned · GitHub");
const SOURCES = [NOTION, DRIVE, GITHUB];
const SLACK_WAIT: FrameNode = {
  id: "slack",
  zone: "gap",
  mark: "slack",
  name: "#checkout-team",
  meta: "Waits for gaps",
  state: "wait",
  badge: null,
  progress: null,
  wire: "off",
};
const slack = (meta: string, wire: WireMotion): FrameNode => ({ ...done("slack", "slack", "#checkout-team", meta, "gap"), wire });
const mcp = (zone: "gap" | "plan", meta: string): FrameNode => ({
  id: `mcp-${zone}`,
  zone,
  mark: "mcp",
  name: "MCP",
  meta,
  state: "on",
  badge: null,
  progress: null,
  tag: "Automatic",
  wire: "on",
});
const JIRA_PLAN_WAIT: FrameNode = {
  id: "jira-plan",
  zone: "plan",
  mark: "jira",
  name: "Jira · NWO-12",
  meta: "Waits for the plan",
  state: "wait",
  badge: null,
  progress: null,
  wire: "off",
};

const GAP_OFF = off("Waits for the graph");
const PLAN_OFF = off("Waits for the graph");
const GAPS_FOUND = on("12 found · 0 answered", "3 critical");
const PLAN_WORDS = "9 stories · 31 tasks";

/** One frame per step; the loop shows each for the same time. */
const TWO = [NOTION, DRIVE];
const BUILD_GRAPH = ready("2 sources imported", "Build graph");
const START: Frame = {
  hubs: { graph: BUILD_GRAPH, gap: GAP_OFF, plan: PLAN_OFF },
  nodes: [...TWO, SLACK_WAIT, JIRA_PLAN_WAIT],
  graphGap: "off",
  gapPlan: "off",
  reveal: 0,
};

export const FRAMES: Frame[] = [
  START,
  { ...START, cursor: "add" },
  { ...START, dialog: true },
  { ...START, dialog: true, cursor: "github" },
  {
    ...START,
    nodes: [
      ...TWO,
      { ...importing("github", "github", "checkout-service", "Cloning", null), listing: false, progress: null },
      SLACK_WAIT,
      JIRA_PLAN_WAIT,
    ],
  },
  { ...START, nodes: [...SOURCES, SLACK_WAIT, JIRA_PLAN_WAIT], cursor: "graph" },
  {
    hubs: { graph: busy("Building the graph"), gap: GAP_OFF, plan: PLAN_OFF },
    nodes: [...SOURCES.map(flowing), SLACK_WAIT, JIRA_PLAN_WAIT],
    graphGap: "off",
    gapPlan: "off",
    reveal: 0.55,
  },
  {
    hubs: { graph: on("Graph built"), gap: busy("Looking for gaps"), plan: wait("Waits while the gaps are found") },
    nodes: [...SOURCES, SLACK_WAIT, JIRA_PLAN_WAIT],
    graphGap: "flow",
    gapPlan: "off",
    reveal: 1.01,
  },
  {
    hubs: { graph: on("Graph built"), gap: GAPS_FOUND, plan: wait("Waits while the gaps are found") },
    nodes: [...SOURCES, slack("12 found · 0 answered", "flow"), mcp("gap", "Agents answer gaps"), JIRA_PLAN_WAIT],
    graphGap: "on",
    gapPlan: "off",
    reveal: 1.01,
  },
  {
    hubs: {
      graph: on("Graph built"),
      gap: on("12 found · 9 answered"),
      plan: ready("Gaps found · ready to plan", "Build plan"),
    },
    nodes: [...SOURCES, slack("12 found · 9 answered", "on"), mcp("gap", "Agents answer gaps"), JIRA_PLAN_WAIT],
    graphGap: "on",
    gapPlan: "off",
    reveal: 1.01,
    cursor: "plan",
  },
  {
    hubs: { graph: on("Graph built"), gap: on("12 found · 9 answered"), plan: busy("Planning stories and tasks") },
    nodes: [...SOURCES, slack("12 found · 9 answered", "on"), mcp("gap", "Agents answer gaps"), JIRA_PLAN_WAIT],
    graphGap: "on",
    gapPlan: "flow",
    reveal: 1.01,
  },
  {
    hubs: { graph: on("Graph built"), gap: on("12 found · 9 answered"), plan: on(PLAN_WORDS) },
    nodes: [
      ...SOURCES,
      slack("12 found · 9 answered", "on"),
      mcp("gap", "Agents answer gaps"),
      { ...JIRA_PLAN_WAIT, meta: "Syncing…", state: "busy", badge: "spin", progress: 0.6, wire: "flow" },
      mcp("plan", "Agents claim stories"),
    ],
    graphGap: "on",
    gapPlan: "on",
    reveal: 1.01,
  },
  {
    hubs: { graph: on("Graph built"), gap: on("12 found · 9 answered"), plan: on(PLAN_WORDS) },
    nodes: [
      ...SOURCES,
      slack("12 found · 9 answered", "on"),
      mcp("gap", "Agents answer gaps"),
      done("jira-plan", "jira", "Jira · NWO-12", "Synced", "plan"),
      mcp("plan", "Agents claim stories"),
    ],
    graphGap: "on",
    gapPlan: "on",
    reveal: 1.01,
  },
];
