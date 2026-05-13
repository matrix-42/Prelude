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
PYTHONPATH=. api/.venv/bin/python -m uvicorn api.api:app --host 0.0.0.0 --port $PORT
```

**Do NOT use `--port 8000`** — that is the wrong port and will make the frontend unable to reach the backend (it will show an empty home page with no repos).

## Running with a specific OAuth token

To use a company/alternate Claude Code subscription for wiki generation (instead of the local CLI's personal account):

```bash
CLAUDE_CODE_OAUTH_TOKEN="<token>" PYTHONPATH=. api/.venv/bin/python -m uvicorn api.api:app --host 0.0.0.0 --port $PORT
```

The wiki generation subprocess automatically strips `CLAUDECODE` and `CLAUDE_CODE_SESSION_ID` from its environment so it does not share the parent Claude Code session's rate-limit pool.
