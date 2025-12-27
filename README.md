# Invest MVP (China stock analysis)

## Architecture (MVP)
- Backend: Python + FastAPI + PostgreSQL (remote on `xq.jjol.cn`)
- Frontend: TypeScript + React (Vite) + React Router

## Run backend
1) Configure DB
- Copy `backend/.env.example` to `backend/.env`

### Default: SSH tunnel (recommended)
We use SSH tunneling as the long-term default so the server does not need to expose port `5432` to the public internet.

Each developer starts their own tunnel on their own machine and connects the backend to `127.0.0.1:<local_port>`.

### One-click dev (Git Bash)
First time only (installs deps and generates `backend/.env` if possible):
- `bash scripts/setup.sh`

Run everything (tunnel + backend + frontend) with one command:
- `bash scripts/dev.sh`

If your shell already sets `HOSTNAME`, this script uses `DB_SSH_HOST` instead.

If `5433` is already used on your machine, pick another local port:
- `LOCAL_DB_PORT=5434 bash scripts/dev.sh`

Stop background processes:
- `bash scripts/stop.sh`

2) Install deps
- `C:/invest/.venv/Scripts/python.exe -m pip install -e backend`

3) Start API
- `C:/invest/.venv/Scripts/python.exe -m uvicorn app.main:app --reload --port 8000`

## Run frontend
- `cd frontend`
- `npm install`
- `npm run dev`

Open `http://localhost:5173` and go to the SMA page.

## Notes
- This MVP uses a free provider (AkShare) and stores results into Postgres.
- Switching to TuShare later is designed to be a provider swap in `backend/app/providers.py`.
