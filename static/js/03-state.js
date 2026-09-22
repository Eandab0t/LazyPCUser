/* ------------------------------------------------------------------ state */
const FEED_CAP = 200;   // rows kept in the live feed DOM (older are trimmed)
const HISTORY_CAP = 200; // rows rendered in the history list (newest first)

const state = {
  gateMode: "supervised",
  qs: { resultValidation: false, useVision: false, desktopControl: false,
        maxSteps: 40, busy: false }, // quick-settings popover (26-quick-settings.js)
  sessionId: null,
  cursor: 0,
  approvalId: null,
  editing: false,
  endTimer: null,
  es: null,          // the live per-session EventSource (recreated on reconnect)
  esGeneration: 0,   // +1 per connect; stale SSE callbacks are dropped
  bus: null,         // the one global EventSource (session-agnostic)
  busSeq: 0,         // last global event seq seen (for since_seq replay)
  busGeneration: 0,  // +1 per (re)connect; stale callbacks are dropped
};
