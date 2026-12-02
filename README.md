# LabServe

LabServe is a rule-enforced planning and execution workspace for a fabrication lab. Operators submit a plain-language request; the system checks clearance, stock, budgets, opening hours, and bay conflicts before changing lab state.

The project implements the features in the team abstract: six deterministic MCP tools and a live rulebook resource, a LangGraph planner/executor, cost-aware planning, substitute recovery, bay arbitration, Chief approval for purchases above ₹2,000, persistent pause/resume, resettable seed data, live rule updates, prompt-injection resistance, and an append-only audit trail.

## Run locally

Use the Python already installed on your computer (3.11 or newer). In PowerShell:

```powershell
python --version
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Gemini is optional. Add a Google API key to `.env` to use structured language extraction. Without it, LabServe uses its local parser and keeps all rule checks, cost comparison, and state changes deterministic.

Start the API in one terminal:

```powershell
python -m uvicorn backend.app:app --reload
```

Start the workspace in another terminal:

```powershell
python -m streamlit run frontend/app.py
```

Open the local Streamlit URL shown in the terminal. The API documentation is at `http://127.0.0.1:8000/docs`.

For detailed setup, architecture, concepts, manual steps, API examples, and a feature-by-feature walkthrough, read [the project guide](docs/PROJECT_GUIDE.md).

## Run the MCP server directly

From the project root:

```powershell
python -m backend.mcp_server
```

This starts the standard input/output MCP transport for an MCP host. The server exposes `foundry://rulebook` and the six tools documented in the project guide.

## Data files

The application creates `data/lab_state.sqlite3` for inventory, bookings, budgets, rules, borrowings, orders, and audit entries. LangGraph stores paused workflow checkpoints in `data/checkpoints.sqlite`. Both files are local runtime data and are excluded from Git.

## Scope note

LabServe is a working event prototype. Local requests and deterministic enforcement are implemented. A production deployment that serves multiple authenticated people should add the organization's identity provider, TLS termination, backups, and a shared production database before exposing the service beyond a trusted machine or network.
