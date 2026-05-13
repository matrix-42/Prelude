# Prelude — Claude Code Instructions

## Starting the server

**Always use the start script or source `.env` first. Never hardcode port numbers.**

```bash
./scripts/start.sh          # starts both backend (FastAPI) and frontend (Next.js)
```

Ports come from `.env` / `.env.local`:
- `PORT=8001` — FastAPI backend
- `FRONT_PORT=3000` — Next.js frontend
- `NEXT_PUBLIC_BACKEND_PORT=8001` — backend port exposed to the browser and Next.js API routes

If restarting the backend manually, source the env first:
```bash
source scripts/_load_env.sh
api/.venv/bin/python -m api.main --port $PORT
```

**Do NOT use `--port 8000`** — that is the wrong port and will make the frontend unable to reach the backend (it will show an empty home page with no repos).

## Running with a specific OAuth token

Store the token in `.env.local` as `CLAUDE_CODE_OAUTH_TOKEN=<token>` — `start.sh` loads `.env.local`
automatically and passes the token to the backend process.  `start.sh` prints whether the token is
set on each launch.

To run manually with the token:
```bash
source scripts/_load_env.sh
api/.venv/bin/python -m api.main --port $PORT
```

The wiki generation subprocess automatically strips `CLAUDECODE` and `CLAUDE_CODE_SESSION_ID` from its environment so it does not share the parent Claude Code session's rate-limit pool.
