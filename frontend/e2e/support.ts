// Shared helpers for the browser-level specs. Secrets are read from the env FILE here and kept in
// memory; nothing is printed.
import { randomBytes } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test as base, expect, type BrowserContext, type Locator, type Page, type Request } from "@playwright/test";

export { expect };

// "The network is quiet": no request started, finished or failed for `quietMs` and none is in flight. This is what
// the runner's discouraged `waitForLoadState("networkidle")` waited for (500 ms without a connection), as an explicit,
// polled condition that a spec can read.
const QUIET_MS = 500;

export async function networkQuiet(page: Page, quietMs = QUIET_MS): Promise<void> {
  const inFlight = new Set<Request>();
  let lastActivity = Date.now();
  const started = (r: Request) => {
    inFlight.add(r);
    lastActivity = Date.now();
  };
  const ended = (r: Request) => {
    inFlight.delete(r);
    lastActivity = Date.now();
  };
  page.on("request", started);
  page.on("requestfinished", ended);
  page.on("requestfailed", ended);
  try {
    await expect.poll(() => inFlight.size === 0 && Date.now() - lastActivity >= quietMs, { message: "the network went quiet" }).toBe(true);
  } finally {
    page.off("request", started);
    page.off("requestfinished", ended);
    page.off("requestfailed", ended);
  }
}

const ROOT = path.resolve(__dirname, "../..");
export const FIXTURE_PDF = path.join(ROOT, "backend/tests/data/specs/extraction.pdf");
const OUT = path.resolve(__dirname, "..", process.env.E2E_OUT ?? "logs/e2e");
export const SHOTS = path.join(OUT, "shots");
const EVIDENCE = path.join(OUT, "evidence.jsonl");
const ENV_FILE = process.env.E2E_ENV_FILE ?? path.join(ROOT, ".env.local");

/** One JSON line per fact (ids, counts, names only). */
export function evidence(entry: Record<string, unknown>): void {
  fs.mkdirSync(OUT, { recursive: true });
  fs.appendFileSync(EVIDENCE, JSON.stringify({ at: new Date().toISOString(), ...entry }) + "\n");
}

export async function shot(page: Page, name: string): Promise<void> {
  fs.mkdirSync(SHOTS, { recursive: true });
  await page.screenshot({ path: path.join(SHOTS, `${name}.png`), fullPage: true });
}

/** Reads only the requested keys from the env file (simple KEY=VALUE lines). */
function readEnvFile(keys: string[]): Record<string, string> {
  const wanted = new Set(keys);
  const found: Record<string, string> = {};
  for (const line of fs.readFileSync(ENV_FILE, "utf8").split("\n")) {
    const m = /^([A-Z0-9_]+)=(.*)$/.exec(line.trim());
    if (m && wanted.has(m[1])) found[m[1]] = m[2].replace(/^["']|["']$/g, "");
  }
  return found;
}

export const uniqueName = (prefix: string) => `${prefix}-${Date.now().toString(36)}-${randomBytes(3).toString("hex")}`;

// ---------------------------------------------------------------- projects (AC-4.7, D6)
interface Fixtures {
  /** Registers a project id in the evidence. The app keeps no file of a project: there is no object to clean up. */
  track: (projectId: string) => void;
}

export const test = base.extend<Fixtures>({
  track: async ({}, provide, testInfo) => {
    await provide((id) => {
      evidence({ test: testInfo.title, event: "project.created", project_id: id });
    });
  },
});

// ---------------------------------------------------------------- UI helpers (P17: the new production screens)
/** The QA user of the live pack (the realm's `alice`); the password is `KEYCLOAK_QA_PASSWORD`, read from the env file or the shell. */
export const QA_USER = "alice";

/** The username field of Keycloak's sign-in form, found by its label (third-party markup). */
export const keycloakUsername = (page: Page): Locator => page.getByLabel("Username or email");

/** The Keycloak password of the QA users: shell first, then the env file; never printed. */
function qaPassword(): string {
  const value = process.env.KEYCLOAK_QA_PASSWORD ?? readEnvFile(["KEYCLOAK_QA_PASSWORD"]).KEYCLOAK_QA_PASSWORD;
  if (!value) throw new Error("KEYCLOAK_QA_PASSWORD is not set (shell or E2E_ENV_FILE)");
  return value;
}

/** Fills the Keycloak sign-in form (already on screen) as the QA user and submits it. */
export async function submitKeycloakForm(page: Page): Promise<void> {
  const username = keycloakUsername(page);
  await expect(username, "the Keycloak sign-in form is shown").toBeVisible();
  await username.fill(QA_USER);
  await page.getByLabel("Password", { exact: true }).fill(qaPassword());
  await page.getByRole("button", { name: "Sign In" }).click();
}

/** Sign-in on /login: it goes straight to the Keycloak form (no click), as alice -> back in the app; lands on `/` (the newest project's Mission Control, or the empty state). */
export async function login(page: Page): Promise<void> {
  await page.goto("/login");
  await submitKeycloakForm(page);
  await expect(page.getByTestId("app-shell")).toBeVisible();
  // `/` settles on the newest project's Mission Control, or the empty state when there is no project (O12).
  await expect(page.getByTestId("screen-mission-control").or(page.getByTestId("home-empty"))).toBeVisible();
}

/** FE-BP-03.AC4, B-08: "Sign out" from the avatar menu ends the app session and the Keycloak one: the browser returns to /login?signedout=idp, which signs in again at once, so the Keycloak form is shown. */
export async function signOut(page: Page): Promise<void> {
  await networkQuiet(page); // a BFF response in flight after the sign-out could write the session cookie again (GAPS G-P17-4)
  await page.getByRole("button", { name: /^Account/ }).click();
  await page.getByRole("menuitem", { name: "Sign out" }).click();
  await expect(keycloakUsername(page), "the Keycloak session ended: its form is shown").toBeVisible();
}

/** Calls the BFF the way the browser would (session cookie, Origin, X-Requested-With). */
export async function bffHeaders(context: BrowserContext, baseURL: string): Promise<Record<string, string>> {
  const cookies = await context.cookies(baseURL);
  return {
    cookie: cookies.map((c) => `${c.name}=${c.value}`).join("; "),
    origin: new URL(baseURL).origin,
    "x-requested-with": "specflow",
  };
}

// ---------------------------------------------------------------- 200 MiB fixture (AC-12.4)
/** Writes a synthetic file (`%PDF-` header + random bytes) of `bytes` to the temp dir; returns path + remover. */
export function syntheticPdf(bytes: number): Promise<{ file: string; remove: () => void }> {
  const file = path.join(os.tmpdir(), `specflow-e2e-${randomBytes(6).toString("hex")}.pdf`);
  const fd = fs.openSync(file, "w");
  try {
    fs.writeSync(fd, "%PDF-1.7\n");
    let left = bytes - 9;
    const chunk = 4 * 1024 * 1024;
    while (left > 0) {
      const n = Math.min(chunk, left);
      fs.writeSync(fd, randomBytes(n));
      left -= n;
    }
  } finally {
    fs.closeSync(fd);
  }
  return Promise.resolve({
    file,
    remove: () => {
      fs.rmSync(file, { force: true });
    },
  });
}

/** Streams a file as a fetch request body (1 MiB chunks), so a 200 MiB upload is never held in memory. */
export function fileBodyStream(file: string): ReadableStream<Uint8Array> {
  const handle = fs.promises.open(file, "r");
  const chunk = 1024 * 1024;
  return new ReadableStream<Uint8Array>({
    async pull(controller) {
      const open = await handle;
      const buf = Buffer.alloc(chunk);
      const { bytesRead } = await open.read(buf, 0, chunk, null);
      if (bytesRead === 0) {
        await open.close();
        controller.close();
        return;
      }
      controller.enqueue(buf.subarray(0, bytesRead));
    },
  });
}

/** Returns `value` once it is known to be present; fails the scenario with `what` otherwise. */
export function defined<T>(value: T | null | undefined, what = "value"): T {
  if (value === null || value === undefined) throw new Error(`expected ${what} to be present`);
  return value;
}
