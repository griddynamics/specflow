"use client";
// Notion: connect with the caller's own account (per-user OAuth) and bind it to the project. Notion's consent page has the page picker, so
// pages are shared there; "Add pages in Notion" goes through it again. If the caller is connected already, the button only binds. Everything
// the app is used for (a page or database link, the plan's database) is added on the canvas. Forgetting the caller's account is the shared
// frame's action.
import { useCallback, useEffect, useState } from "react";
import { Button, Notice, Row } from "@graphico/ui";
import { usePorts } from "@/lib/data/provider";
import type { NotionConnection } from "@/lib/domain/notion-connection";
import { HowTo } from "../HowTo";
import { SetupFrame } from "./SetupFrame";
import type { SetupProps } from "./setup-props";
import { NOTION_WORDS, notionSetupViewOf } from "./notion-setup-logic";
import { CANVAS_COPY } from "../canvas/canvas-copy";
import { V2_COPY } from "../v2-copy";

const connectLabel = (busy: boolean, primary: "connect" | "reconnect" | null): string => {
  if (busy) return V2_COPY.connecting;
  return primary === "reconnect" ? V2_COPY.reconnectNotion : V2_COPY.connectNotion;
};

export function NotionSetup(props: Readonly<SetupProps>) {
  const { notionConnection } = usePorts();
  const [mine, setMine] = useState<NotionConnection | "failed" | null>(null);
  const [busy, setBusy] = useState(false);
  const view = notionSetupViewOf(props.integration, props.canDisconnect, mine);

  const load = useCallback(() => {
    notionConnection.connection().then(setMine, () => {
      setMine("failed");
    });
  }, [notionConnection]);
  useEffect(() => {
    load();
  }, [load]);

  const fail = (e: unknown) => {
    setBusy(false);
    props.onError(e);
  };
  const authorize = () => {
    setBusy(true);
    void notionConnection.authorize(props.returnTo).then(({ url }) => {
      try {
        window.location.assign(url); // the page is left; it returns with ?notion=<code>
      } catch (e: unknown) {
        fail(e);
      }
    }, fail);
  };
  const connect = () => {
    if (!view.bindsOnly) {
      authorize();
      return;
    }
    setBusy(true);
    props
      .onConnect()
      .catch(props.onError)
      .finally(() => {
        setBusy(false);
      });
  };

  return (
    <SetupFrame props={props}>
      {view.retry ? (
        <>
          <Notice role="alert">{NOTION_WORDS.loadFailed}</Notice>
          <Row>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setMine(null);
                load();
              }}
            >
              {NOTION_WORDS.tryAgain}
            </Button>
          </Row>
        </>
      ) : null}
      {view.stoppedNotice ? <Notice>{NOTION_WORDS.reconnectFirst}</Notice> : null}
      {view.state === "unavailable" ? <Notice>{NOTION_WORDS.unavailable}</Notice> : null}
      {view.howTo ? <HowTo steps={CANVAS_COPY.howNotion} /> : null}
      {view.primary === null ? null : (
        <Row>
          <Button onClick={connect} disabled={busy || view.state === "loading"}>
            {connectLabel(busy, view.primary)}
          </Button>
        </Row>
      )}
      {view.addPages ? (
        <Row>
          <Button variant="ghost" size="sm" onClick={authorize} disabled={busy}>
            {NOTION_WORDS.addPages}
          </Button>
        </Row>
      ) : null}
    </SetupFrame>
  );
}
