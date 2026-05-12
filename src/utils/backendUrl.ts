// Backend-URL derivation.
//
// Browser: host = window.location.hostname (whatever the user loaded the page from).
// Server (Next.js API routes, RSC): host = 127.0.0.1 (same process group as FastAPI).
// Port: NEXT_PUBLIC_BACKEND_PORT — required, no default. .env (committed)
// supplies it out of the box; fail loud if someone wires up an env that lacks it.

const PORT = process.env.NEXT_PUBLIC_BACKEND_PORT;
if (!PORT) {
  throw new Error(
    "NEXT_PUBLIC_BACKEND_PORT is not set. Copy .env.example to .env or " +
    "run via ./scripts/start.sh."
  );
}

export function backendHttpUrl(): string {
  if (typeof window === 'undefined') {
    return `http://localhost:${PORT}`;
  }
  return `${window.location.protocol}//${window.location.hostname}:${PORT}`;
}

export function backendWsUrl(path = '/ws/chat'): string {
  if (typeof window === 'undefined') {
    // WS isn't really used server-side, but give a sane loopback fallback.
    return `ws://localhost:${PORT}${path}`;
  }
  const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${wsProto}//${window.location.hostname}:${PORT}${path}`;
}
