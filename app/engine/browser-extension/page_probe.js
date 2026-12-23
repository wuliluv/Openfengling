// Runs in the host page's MAIN world so it can read Suno's Clerk session.
// Chrome injects this file through manifest.json; never turn it into an inline
// page code, because Suno's Content Security Policy intentionally blocks it.
(() => {
  "use strict";

  const SLOT = "__fenglingLoginHelperProbe";
  const REVISION = "0.7.6";
  const previous = window[SLOT];
  if (previous && previous.revision === REVISION) return;
  if (previous && typeof previous.stop === "function") previous.stop();
  let stopped = false;
  const generation = { revision: REVISION, stop() { stopped = true; } };
  window[SLOT] = generation;
  const current = () => !stopped && window[SLOT] === generation;

  const BRIDGE_SOURCE = "fengling-suno-login-helper";
  const BRIDGE_VERSION = 1;
  const REQUEST_KIND = "request-page-token";
  const RESPONSE_KIND = "page-token";
  const TOKEN_TIMEOUT_MS = 2500;
  let probeInFlight = false;
  let queuedRequestId = "";

  function withTimeout(promise, timeoutMs) {
    return Promise.race([
      Promise.resolve(promise),
      new Promise((resolve) => setTimeout(() => resolve(""), timeoutMs))
    ]);
  }

  async function emitPageToken(requestId) {
    if (!current()) return;
    if (probeInFlight) {
      queuedRequestId = requestId;
      return;
    }
    probeInFlight = true;
    let clerkToken = "";
    const clerkMeta = {
      clerk: !!window.Clerk,
      session: !!window.Clerk?.session,
      ts: Date.now()
    };
    try {
      const session = window.Clerk?.session;
      if (session && typeof session.getToken === "function") {
        const result = await withTimeout(session.getToken({ skipCache: true }), TOKEN_TIMEOUT_MS);
        clerkToken = typeof result === "string" ? result : "";
      }
      clerkMeta.len = clerkToken ? String(clerkToken).length : 0;
    } catch (error) {
      clerkMeta.error = true;
    }
    try {
      if (!current()) return;
      window.postMessage({
        source: BRIDGE_SOURCE,
        version: BRIDGE_VERSION,
        kind: RESPONSE_KIND,
        requestId,
        payload: {
          token: clerkToken,
          tokenSource: clerkToken ? "suno-dev-extension-clerk" : "",
          tokenMeta: clerkMeta,
          href: location.href,
          ts: Date.now()
        }
      }, location.origin);
    } catch (_) {
      // The isolated content script will retry on its normal polling interval.
    } finally {
      probeInFlight = false;
      if (current() && queuedRequestId) {
        const nextRequestId = queuedRequestId;
        queuedRequestId = "";
        setTimeout(() => { void emitPageToken(nextRequestId); }, 0);
      }
    }
  }

  // Register synchronously at document_start, before Suno's application code
  // finishes booting. The isolated bridge retries the same request ID while
  // Clerk becomes available, so an early empty response is harmless.
  window.addEventListener("message", (event) => {
    if (!current()) return;
    if (event.source !== window) return;
    if (event.origin !== location.origin) return;
    const message = event.data;
    if (!message || message.source !== BRIDGE_SOURCE) return;
    if (message.version !== BRIDGE_VERSION || message.kind !== REQUEST_KIND) return;
    if (typeof message.requestId !== "string" || !/^[a-z0-9-]{8,80}$/i.test(message.requestId)) return;
    void emitPageToken(message.requestId);
  });
})();
