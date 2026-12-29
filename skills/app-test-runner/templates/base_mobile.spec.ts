// Default Bombadil External Specification for Mobile App Exploration (Android & iOS).
// Used by `local_device.py explore-fuzz` when no custom `--spec` is supplied.
//
// Custom business specs can copy this template, keep the universal baseline
// invariants below, and add PRD-specific LTL invariants (e.g. Back-key state
// consistency, cross-screen counts, or ThinkingData tracking assertions).

import { always } from "@antithesishq/bombadil";
import { actions, extract, string } from "@antithesishq/bombadil/external";

export interface MobileNode {
  key: string;
  role: string;
  label: string;
  text: string;
  resource_id: string;
  clickable: boolean;
  editable: boolean;
  enabled: boolean;
  occurrence: number;
  focused_scope?: boolean;
}

export interface MobileCrash {
  type: string;
  process: string;
  summary: string;
  time: string;
  stack?: string[];
}

export interface TrackingEvent {
  event_name: string;
  type: string;
  time: string;
  distinct_id: string;
  account_id: string;
  properties: Record<string, unknown>;
}

export interface MobileState {
  platform: "android" | "ios";
  target_app: string;
  foreground_app: string;
  is_in_target_app: boolean;
  screen_fingerprint: string;
  node_count: number;
  visible_texts: string[];
  nodes: MobileNode[];
  crashes: MobileCrash[];
  error_hints: string[];
  tracking_events: TrackingEvent[];
}

const state = extract((s: MobileState) => s);

// ---------------------------------------------------------------------------
// Universal Baseline Invariants (zero-config, works on any mobile app)
// ---------------------------------------------------------------------------

/** Target app must never emit a Java fatal crash, Native SIG crash, ANR, or unexpected iOS exit. */
export const noCrashOrAnr = always(() => state.current.crashes.length === 0);

/** App must never unexpectedly exit to launcher or another non-whitelisted app. */
export const staysInTargetApp = always(() => state.current.is_in_target_app);

/** Screen must never become completely blank or show a fatal crash/error dialog. */
export const noBlankOrFatalError = always(
  () => state.current.node_count > 0 && state.current.error_hints.length === 0,
);

// ---------------------------------------------------------------------------
// Semantic Action Generators (shrink-safe: use stable semantic selectors, not @refs)
// ---------------------------------------------------------------------------

/** Tap visible clickable controls (focused_scope controls appear twice for higher priority). */
export const tapVisibleControls = actions(() => {
  const out: Array<Record<string, unknown>> = [];
  for (const n of state.current.nodes) {
    if (!n.clickable || !n.enabled) continue;
    const selector = {
      key: n.key,
      label: n.label,
      resource_id: n.resource_id,
      role: n.role,
      occurrence: n.occurrence,
    };
    out.push({ Tap: selector });
    if (n.focused_scope) {
      out.push({ Tap: selector });
    }
  }
  return out;
});

/** Type generated boundary strings into visible editable fields. */
export const typeIntoEditableFields = actions(() => {
  const out: Array<Record<string, unknown>> = [];
  for (const n of state.current.nodes) {
    if (!n.editable || !n.enabled) continue;
    out.push({
      TypeText: {
        key: n.key,
        label: n.label,
        resource_id: n.resource_id,
        role: n.role,
        occurrence: n.occurrence,
        text: string({ Text: [0, 24] }),
      },
    });
  }
  return out;
});

/** Navigation & resilience actions: Back, Scroll, Wait, and occasional launch-v1 Relaunch. */
export const navigationActions = actions(() => [
  "Back",
  { Scroll: { direction: "down" } },
  { Scroll: { direction: "up" } },
  { Wait: { ms: 600 } },
]);
