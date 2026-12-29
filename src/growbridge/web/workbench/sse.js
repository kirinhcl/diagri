// SSE client for /wb/projects/{id}/events and /wb/me/events with Last-Event-ID tracking,
// exponential backoff reconnect, and graceful polling fallback when SSE is unavailable or drops.

export const EVENT_TYPES = [
  "bot.state",
  "bot.report",
  "action.applied",
  "action.reverted",
  "action.needs_review",
  "chamber.state",
  "chamber.takeover",
  "queue.position",
  "imaging.done",
  "stream.resync",
];

const INITIAL_RETRY_MS = 2000;
const MAX_RETRY_MS = 15000;
const FALLBACK_POLL_MS = 6000;

function parseData(raw) {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export function buildEventUrl(path, lastEventId) {
  if (!lastEventId) return path;
  const sep = path.includes("?") ? "&" : "?";
  return `${path}${sep}last_event_id=${encodeURIComponent(String(lastEventId))}`;
}

export function createEventStream(
  path,
  {
    onEvent,
    onState,
    onFallbackPoll,
    initialLastEventId = "",
    eventTypes = EVENT_TYPES,
    EventSourceCtor = typeof EventSource === "function" ? EventSource : null,
    initialRetryMs = INITIAL_RETRY_MS,
    maxRetryMs = MAX_RETRY_MS,
    fallbackPollMs = FALLBACK_POLL_MS,
  } = {},
) {
  let closed = false;
  let source = null;
  let lastEventId = initialLastEventId ? String(initialLastEventId) : "";
  let retryDelay = initialRetryMs;
  let reconnectTimer = null;
  let fallbackTimer = null;

  const setState = (next) => {
    if (!closed && typeof onState === "function") onState(next);
  };

  const stopFallback = () => {
    if (fallbackTimer !== null) {
      clearInterval(fallbackTimer);
      fallbackTimer = null;
    }
  };

  const startFallback = () => {
    if (closed || fallbackTimer !== null || typeof onFallbackPoll !== "function") return;
    fallbackTimer = setInterval(() => {
      if (!closed) onFallbackPoll();
    }, fallbackPollMs);
    if (fallbackTimer && typeof fallbackTimer.unref === "function") fallbackTimer.unref();
  };

  const handleMessage = (event) => {
    if (closed) return;
    if (event && event.lastEventId) lastEventId = String(event.lastEventId);
    const parsed = parseData(event && event.data);
    if (parsed && parsed.seq !== undefined && parsed.seq !== null) {
      lastEventId = String(parsed.seq);
    }
    if (typeof onEvent === "function") {
      onEvent({
        type: (parsed && parsed.type) || (event && event.type) || "message",
        id: lastEventId || null,
        envelope: parsed,
      });
    }
  };

  const scheduleReconnect = () => {
    if (closed || reconnectTimer !== null) return;
    const wait = retryDelay;
    retryDelay = Math.min(maxRetryMs, retryDelay * 2);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, wait);
    if (reconnectTimer && typeof reconnectTimer.unref === "function") reconnectTimer.unref();
  };

  const disconnect = () => {
    if (source) {
      try {
        source.close();
      } catch {
        // ignore close errors on already-closed streams
      }
      source = null;
    }
  };

  const connect = () => {
    if (closed) return;
    disconnect();
    if (!EventSourceCtor) {
      setState("fallback");
      startFallback();
      return;
    }
    setState(lastEventId ? "reconnecting" : "connecting");
    try {
      source = new EventSourceCtor(buildEventUrl(path, lastEventId));
    } catch {
      setState("fallback");
      startFallback();
      scheduleReconnect();
      return;
    }
    source.onopen = () => {
      if (closed) return;
      retryDelay = initialRetryMs;
      stopFallback();
      setState("live");
    };
    source.onerror = () => {
      if (closed) return;
      disconnect();
      setState("reconnecting");
      startFallback();
      scheduleReconnect();
    };
    for (const type of eventTypes) {
      source.addEventListener(type, handleMessage);
    }
    source.onmessage = handleMessage;
  };

  const close = () => {
    closed = true;
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    stopFallback();
    disconnect();
  };

  connect();
  return {
    close,
    getLastEventId: () => lastEventId,
  };
}
