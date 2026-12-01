"use client";
// The part every integration's set-up dialog shares: what the app is connected as, the rule it runs by, the Disconnect confirmation, the
// caller's "Forget my <app> account" (their own stored sign-in, every project that acts through it) and the foot with Done. The body of the
// app (connect button, repositories, the Slack command) is the children.
import { useState, type ReactNode } from "react";
import { Button, ConfirmPanel, DialogFoot, Notice, Row } from "@graphico/ui";
import type { SetupProps } from "./setup-props";
import { V2_COPY } from "../v2-copy";

type Asking = "disconnect" | "forget" | null;

export function SetupFrame({ props, children }: Readonly<{ props: SetupProps; children: ReactNode }>) {
  const { integration: i } = props;
  const [asking, setAsking] = useState<Asking>(null);
  const [busy, setBusy] = useState(false);
  const bound = i.connectedBy !== null || i.workspace !== null;
  const stopped = bound && i.health !== "active";
  const app = V2_COPY.appNames[i.app];
  const named = (text: string) => text.replaceAll("{app}", app);
  const line = [i.workspace?.name, i.connectedBy === null ? undefined : `${V2_COPY.connectedBy} ${i.connectedBy.name}`]
    .filter(Boolean)
    .join(" · ");
  const confirm = (action: () => Promise<boolean>, closes: boolean) => () => {
    setBusy(true);
    void action().then((done) => {
      setBusy(false);
      if (done && closes) props.onClose();
      setAsking(null);
    });
  };
  const keep = () => {
    setAsking(null);
  };
  return (
    <>
      {bound && line !== "" ? <Notice>{line}</Notice> : null}
      {stopped ? <Notice>{V2_COPY.stoppedBody}</Notice> : null}
      {children}
      {i.app === "slack" && !bound ? null : <Notice>{V2_COPY.actsAs}</Notice>}
      {props.ownConnection && asking === null ? (
        <Row>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setAsking("forget");
            }}
          >
            {named(V2_COPY.forgetAccount)}
          </Button>
        </Row>
      ) : null}
      {asking === "forget" ? (
        <ConfirmPanel
          title={named(V2_COPY.forgetTitle)}
          body={named(V2_COPY.forgetBody)}
          confirmLabel={V2_COPY.forget}
          keepLabel={V2_COPY.keep}
          busy={busy}
          onKeep={keep}
          onConfirm={confirm(props.onForget, false)}
        />
      ) : null}
      {asking === "disconnect" ? (
        <ConfirmPanel
          title={`${V2_COPY.disconnect} ${app}?`}
          body={V2_COPY.disconnectBody}
          confirmLabel={V2_COPY.disconnect}
          keepLabel={V2_COPY.keep}
          busy={busy}
          onKeep={keep}
          onConfirm={confirm(props.onDisconnect, true)}
        />
      ) : null}
      <DialogFoot>
        {props.canDisconnect && asking === null ? (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setAsking("disconnect");
            }}
          >
            {V2_COPY.disconnect}
          </Button>
        ) : (
          <span />
        )}
        <Button variant="ghost" onClick={props.onDone}>
          {V2_COPY.done}
        </Button>
      </DialogFoot>
    </>
  );
}
