# WorkPilot — Tool-Using AI Agent for Workspace Operations

Live Demo-https://workpilot-a8rz.onrender.com

WorkPilot is a full-stack, tool-using AI agent for Google Workspace (Gmail, Google Sheets, and Google Calendar) built with Python, FastAPI, Groq tool-calling LLMs, SQLite, and a responsive HTML/CSS/Vanilla JS dashboard.

Every sensitive write operation (sending emails, creating calendar events, updating spreadsheet cells) is strictly gated behind a backend-enforced **Human-in-the-Loop (HITL) Approval System** bound by SHA-256 payload hashing, ownership verification, expiration, and audit logging.

---

## Features

- **Natural-Language Agent Orchestration**: Custom Python agent loop (`AgentOrchestrator`) using native Groq function/tool calling with configurable model selection, bounded iterations (`AGENT_MAX_ITERATIONS`), infinite-loop detection, and Pydantic argument validation.
- **11 Google Workspace Tools**:
  - **Gmail**: `search_emails` (read-only), `read_email` (read-only), `create_email_draft` (draft, non-sending), `send_email` (sensitive — requires approval).
  - **Google Sheets**: `list_spreadsheets` (read-only), `read_sheet` (read-only), `search_sheet` (read-only), `update_sheet_cell` (sensitive — requires approval).
  - **Google Calendar**: `list_events` (read-only), `check_availability` (read-only), `create_calendar_event` (sensitive — requires approval).
- **Backend-Enforced Human Approval Center**:
  - `PendingApprovals` persisted in SQLite with unique UUIDs, SHA-256 `payload_hash`, and expiration timestamps.
  - Strict ownership enforcement via signed HttpOnly session cookies.
  - Atomic state transitions (`pending` -> `approved` -> `executed` / `failed`, or `rejected` / `expired`) preventing duplicate execution, replay, or payload tampering.
  - Full `ActionLogs` audit trail.
- **Google OAuth 2.0 Security**:
  - PKCE (`code_verifier` / `code_challenge`) + CSRF `state` verification.
  - Fernet-encrypted OAuth credentials at rest in SQLite (`oauth_tokens`).
  - Automatic access token refresh without exposing secrets or tokens to frontend JavaScript.
- **Modern Workspace Dashboard**:
  - Sidebar with New Conversation, Chat History, Workspace Integrations, and Settings & Health.
  - Main chat stream with tool execution badges and agent status indicators.
  - Live Approval Center and filterable Activity History.

---

## Architecture Diagram

```text
+-------------------+        HTTPS / Same-Origin        +-------------------------------+
|  Browser Dashboard| <-------------------------------> | FastAPI Backend (Uvicorn)     |
|  HTML / CSS / JS  |   Signed HttpOnly Session Cookie  |  - /api/chat                  |
+-------------------+                                   |  - /api/approvals/*           |
                                                        |  - /api/actions               |
                                                        |  - /auth/google & /callback   |
                                                        +---------------+---------------+
                                                                        |
                                                                        v
+---------------------------------------------------------------------------------------+
|                          Custom Python Agent Orchestrator                             |
|                                                                                       |
|  User Input -> Context Builder -> Groq LLM (Native Tool Calling)                      |
|                                        |                                              |
|                                        v                                              |
|                                  Tool Router                                          |
|                      +-----------------+-----------------+                            |
|                      |                                   |                            |
|             READ_ONLY / DRAFT                        SENSITIVE                        |
|          (search/read/list/draft)             (send_email / create_event /            |
|                      |                         update_sheet_cell)                     |
|                      v                                   |                            |
|           Execute Google API Tool                        v                            |
|                      |                         ApprovalManager                        |
|                      v                     (Create PendingApproval +                  |
|            Observation -> LLM               SHA-256 payload_hash in SQLite)           |
+----------------------------------------------------------+----------------------------+
                                                           |
                               User Reviews in UI & Clicks Approve / Reject
                                                           |
                                                           v
                                               +-----------------------+
                                               |   ApprovalExecutor    |
                                               | - Verify Ownership    |
                                               | - Verify Not Expired  |
                                               | - Verify payload_hash |
                                               | - Atomic Status Lock  |
                                               | - Execute Google API  |
                                               | - Write ActionLog     |
                                               +-----------------------+
```

---

## Technology Stack

- **Backend**: Python 3.11+ (verified on Python 3.14), FastAPI, Pydantic v2, Pydantic Settings, Uvicorn, SQLAlchemy 2.x
- **LLM**: Groq Python SDK (`groq`) with native function/tool calling (`GROQ_MODEL` via environment variable)
- **Integrations**: Google OAuth 2.0 (`google-auth`, `google-auth-oauthlib`), Google API Python Client (`google-api-python-client`)
- **Security**: `cryptography` (Fernet encryption), HMAC-SHA256 signed HttpOnly cookies, sliding-window rate limiter
- **Database**: SQLite (`users`, `conversations`, `messages`, `pending_approvals`, `action_logs`, `oauth_tokens`)
- **Frontend**: HTML5, CSS3, Vanilla JavaScript (served directly by FastAPI — no React, Next.js, or Docker)
- **Testing**: Pytest + FastAPI `TestClient`

---

## Folder Structure

```text
WorkPilot/
├── backend/
│   ├── __init__.py
│   ├── main.py                  # FastAPI app, middleware, static frontend, error handlers
│   ├── config.py                # Environment-based Pydantic Settings
│   ├── database.py              # SQLite engine, PRAGMA foreign_keys=ON, session factory
│   ├── requirements.txt
│   ├── models/
│   │   ├── __init__.py
│   │   └── entities.py          # User, Conversation, Message, PendingApproval, ActionLog, OAuthToken
│   ├── schemas/
│   │   ├── __init__.py
│   │   ├── approval.py          # Approval and ActionLog response/request schemas
│   │   ├── auth.py              # Integration status & logout schemas
│   │   ├── chat.py              # Chat & conversation schemas
│   │   └── common.py            # Health & structured ErrorResponse schemas
│   ├── api/
│   │   ├── __init__.py
│   │   ├── approvals.py         # /api/approvals/* and /api/actions endpoints
│   │   ├── auth.py              # /auth/google, /auth/callback, /auth/logout, /api/integrations/status
│   │   ├── chat.py              # /api/chat and /api/conversations/* endpoints
│   │   ├── dependencies.py      # Session resolution and user ownership dependencies
│   │   ├── health.py            # /api/health endpoint
│   │   └── rate_limit.py        # Sliding-window per-IP rate limiter
│   ├── agent/
│   │   ├── __init__.py
│   │   ├── llm.py               # GroqLLMClient with native tool calling & typed errors
│   │   ├── orchestrator.py      # Bounded agent loop & duplicate-call protection
│   │   ├── prompts.py           # System prompt & context window builder
│   │   ├── tool_registry.py     # ToolDefinition, PermissionLevel, ToolRegistry
│   │   └── tool_router.py       # Pydantic validation & permission-gated routing
│   ├── tools/
│   │   ├── __init__.py          # build_default_tool_registry() (11 tools)
│   │   ├── common.py            # Google discovery client builder & error handling
│   │   ├── gmail_tool.py        # search_emails, read_email, create_email_draft, send_email
│   │   ├── sheets_tool.py       # list_spreadsheets, read_sheet, search_sheet, update_sheet_cell
│   │   └── calendar_tool.py     # list_events, check_availability, create_calendar_event
│   ├── approval/
│   │   ├── __init__.py
│   │   ├── manager.py           # ApprovalManager (SHA-256 binding, expiry, atomic claims)
│   │   └── executor.py          # ApprovalExecutor (verified post-approval execution)
│   └── integrations/
│       ├── __init__.py
│       └── google_auth.py       # OAuth 2.0 PKCE flow, TokenCipher, SessionManager
├── frontend/
│   ├── index.html               # Workspace Dashboard markup
│   ├── privacy.html             # Public Privacy Policy page (/privacy)
│   ├── terms.html               # Public Terms of Service page (/terms)
│   ├── css/
│   │   └── style.css            # Responsive dark SaaS styling
│   └── js/
│       └── app.js               # Vanilla JS client & XSS-safe rendering
├── tests/
│   ├── __init__.py
│   ├── test_phase1_foundation.py
│   ├── test_phase2_orchestration.py
│   ├── test_phase3_tools.py
│   ├── test_phase4_oauth.py
│   ├── test_phase5_approvals.py
│   ├── test_phase6_frontend.py
│   └── test_phase7_security_and_e2e.py
├── credentials/
│   └── .gitkeep
├── .env.example
├── .gitignore
├── LICENSE
├── Procfile
├── render.yaml
└── README.md
```

---

## Installation Instructions

1. **Clone the repository and enter the project folder**:
   ```powershell
   git clone <your-repo-url>
   cd WorkPilot
   ```

2. **Create and activate a virtual environment**:
   - **Windows (PowerShell)**:
     ```powershell
     python -m venv venv
     .\venv\Scripts\Activate.ps1
     ```
   - **macOS / Linux**:
     ```bash
     python3 -m venv venv
     source venv/bin/activate
     ```

3. **Install backend dependencies**:
   ```powershell
   pip install -r backend/requirements.txt
   ```

4. **Create your `.env` file**:
   ```powershell
   Copy-Item .env.example .env   # macOS/Linux: cp .env.example .env
   ```

---

## Google Cloud Console Setup & OAuth Configuration

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Navigate to **APIs & Services > Library** and enable:
   - **Gmail API**
   - **Google Sheets API**
   - **Google Drive API** (used only with `drive.metadata.readonly` to list spreadsheet IDs/names)
   - **Google Calendar API**
3. Navigate to **APIs & Services > OAuth consent screen**:
   - Choose **External** (or Internal for Google Workspace orgs).
   - Fill in App Name (`WorkPilot`), Support Email, and Developer Contact Email.
   - Under **Scopes**, add the least-privilege scopes listed below.
   - Under **Test users**, add the Google email address(es) you will test with.
4. Navigate to **APIs & Services > Credentials > Create Credentials > OAuth client ID**:
   - Application type: **Web application**
   - Name: `WorkPilot Local`
   - Authorized JavaScript origins: `http://127.0.0.1:8000`
   - Authorized redirect URIs: `http://127.0.0.1:8000/auth/callback`
5. Copy the **Client ID** and **Client Secret** into `.env`:
   ```env
   GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=your-client-secret
   GOOGLE_REDIRECT_URI=http://127.0.0.1:8000/auth/callback
   ```

### Least-Privilege Google API Scopes Explained

| Scope | Purpose |
|---|---|
| `openid`, `userinfo.email` | Identify and bind the authenticated user to conversations, approvals, and audit logs. |
| `https://www.googleapis.com/auth/gmail.readonly` | Search and read Gmail messages (`search_emails`, `read_email`). |
| `https://www.googleapis.com/auth/gmail.compose` | Create unsent drafts (`create_email_draft`) and send approved emails (`send_email`) without granting full mailbox deletion/settings permissions. |
| `https://www.googleapis.com/auth/spreadsheets` | Read, search, and perform approved cell updates (`read_sheet`, `search_sheet`, `update_sheet_cell`). |
| `https://www.googleapis.com/auth/drive.metadata.readonly` | List spreadsheet titles and IDs (`list_spreadsheets`) without access to read or modify non-spreadsheet Drive files. |
| `https://www.googleapis.com/auth/calendar.readonly` | List events and check free/busy availability (`list_events`, `check_availability`). |
| `https://www.googleapis.com/auth/calendar.events` | Create approved calendar events (`create_calendar_event`) without granting calendar ACL/settings administration. |

---

## Groq API Configuration

1. Create an API key at [Groq Console](https://console.groq.com/).
2. Configure `.env`:
   ```env
   GROQ_API_KEY=gsk_your_actual_groq_key
   GROQ_MODEL=openai/gpt-oss-120b
   ```
   The model name is read exclusively from `GROQ_MODEL` via `backend/config.py` and can be swapped to any Groq tool-calling model (e.g., `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`) without code changes.

---

## Environment Variables

| Variable | Description | Default |
|---|---|---|
| `APP_NAME` | Service display name | `WorkPilot` |
| `APP_ENV` | `development` or `production` (`Secure` cookie flag enabled in `production`) | `development` |
| `HOST` / `PORT` | Uvicorn bind host and port | `127.0.0.1` / `8000` |
| `SECRET_KEY` | Strong random secret used for HMAC session signing and Fernet token encryption | *(must change in production)* |
| `FRONTEND_URL` | Post-OAuth redirect base URL | `http://127.0.0.1:8000` |
| `CORS_ORIGINS` | Comma-separated allowed CORS origins | `http://127.0.0.1:8000,http://localhost:8000` |
| `DATABASE_URL` | SQLAlchemy SQLite connection URL | `sqlite:///./workpilot.db` |
| `GROQ_API_KEY` | Groq API secret key | *(required for chat)* |
| `GROQ_MODEL` | Groq tool-calling model name | `openai/gpt-oss-120b` |
| `GROQ_TIMEOUT_SECONDS` | Per-request LLM timeout in seconds | `30` |
| `AGENT_MAX_ITERATIONS` | Maximum agent tool/reasoning loop steps per prompt | `8` |
| `GOOGLE_CLIENT_ID` | Google OAuth 2.0 Web Client ID | *(required for Google Workspace)* |
| `GOOGLE_CLIENT_SECRET` | Google OAuth 2.0 Web Client Secret | *(required for Google Workspace)* |
| `GOOGLE_REDIRECT_URI` | OAuth callback URI matching Google Cloud Console | `http://127.0.0.1:8000/auth/callback` |
| `APPROVAL_EXPIRY_MINUTES` | Pending approval expiration window in minutes | `30` |
| `RATE_LIMIT_PER_MINUTE` | Sliding-window max requests/min per IP on `/api/chat` and `/auth/google` | `30` |

---

## Running the Backend and Frontend

FastAPI serves both the REST API and the static HTML/CSS/JS dashboard on the same origin:

```powershell
cd WorkPilot
.\venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

Open `http://127.0.0.1:8000/` in your browser.

---

## Live Cloud Deployment (HTTPS, No Docker)

WorkPilot includes [Procfile](Procfile) and [render.yaml](render.yaml) for direct Python deployment on Render, Railway, or similar platforms, plus built-in `/privacy` and `/terms` pages required for Google OAuth verification:

1. Deploy the repository using `pip install -r backend/requirements.txt` and start command:
   ```bash
   uvicorn backend.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips=*
   ```
2. Set production environment variables on your host:
   - `APP_ENV=production` *(enables `Secure` HttpOnly session & OAuth state cookies)*
   - `SECRET_KEY` *(strong random secret)*
   - `DATABASE_URL` *(managed PostgreSQL URL; `postgres://` and `postgresql://` are automatically normalized to `postgresql+psycopg://`)*
   - `FRONTEND_URL=https://your-domain.com`
   - `CORS_ORIGINS=https://your-domain.com`
   - `GOOGLE_REDIRECT_URI=https://your-domain.com/auth/callback`
   - `GROQ_API_KEY`, `GROQ_MODEL`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`
3. Update your Google Cloud OAuth Client with `https://your-domain.com` (Authorized JavaScript origin) and `https://your-domain.com/auth/callback` (Authorized redirect URI), and configure `/privacy` and `/terms` on the OAuth consent screen.

---

## Example Prompts

- **Multi-step workflow**:
  > *"Read my project spreadsheet, identify pending tasks, draft an email to the responsible team members, and schedule a review meeting."*
- **Read-only email triage**:
  > *"Search my unread emails from this week and summarize any urgent deadlines."*
- **Calendar availability check**:
  > *"Check my calendar availability tomorrow between 10:00 AM and 4:00 PM UTC."*
- **Spreadsheet cell update (approval-gated)**:
  > *"Find the 'Security Audit' task in my Project Tracker spreadsheet and mark its Status cell as Done."*

---

## Approval Workflow

1. **Proposal**: When the agent selects a `SENSITIVE` tool (`send_email`, `create_calendar_event`, `update_sheet_cell`), `ToolRouter` blocks automatic execution and invokes `ApprovalManager.create_approval()`.
2. **Cryptographic Binding**: Backend validates arguments via Pydantic, computes `SHA-256(canonical_json({action_type, action_arguments}))`, and stores a `pending` record in `pending_approvals` with an expiration timestamp.
3. **Human Review**: The **Approval Center** displays the exact action type, recipient/event/cell summary, full JSON payload, hash, and expiry.
4. **Verification & Execution**: Clicking **Approve & Execute** sends `POST /api/approvals/{id}/approve`. `ApprovalExecutor` verifies:
   - Authenticated session & record ownership (`401` / `403`).
   - Request is still `pending` and not expired (`409` / `410`).
   - Stored payload and optional client confirmation match `payload_hash` (`409` on any tampering).
   - Atomic SQL `UPDATE ... WHERE status = 'pending'` prevents duplicate/concurrent execution.
5. **Audit Log**: Success (`executed`), failure (`failed`), rejection (`rejected`), or expiration (`expired`) is recorded in `action_logs` and shown in **Activity History**.

---

## Screenshots / Dashboard Layout

When running at `http://127.0.0.1:8000/`, the dashboard provides:
- **Left Sidebar**: WorkPilot branding, `+ New Conversation`, view navigation (`Assistant & Approvals`, `Workspace Integrations`, `Settings & Health`), persisted Chat History, and Google account connection status.
- **Center Chat Panel**: Conversation stream with per-step tool badges (`read_sheet • executed`, `create_calendar_event • approval_required`), prompt chips, and live agent status pill.
- **Right Inspector**: **Approval Center** (pending count badge, full JSON payload inspection, `Approve & Execute` / `Reject` buttons) stacked above **Activity History** (filterable by `Completed`, `Failed`, `Rejected`, `Pending`, `Expired`).

---

## Testing Instructions

### 1. Automated Test Suite (Mocked Google & Groq APIs)

Run all 33 automated tests covering agent tool selection, Sheets/Gmail/Calendar tools, OAuth encryption & refresh, approval security boundaries, rate limiting, frontend serving, and end-to-end orchestration:

```powershell
cd WorkPilot
.\venv\Scripts\pytest.exe -v tests
```

### 2. Manual Integration-Testing Guide (Real Google Account)

1. Populate `.env` with valid `SECRET_KEY`, `GROQ_API_KEY`, `GROQ_MODEL`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GOOGLE_REDIRECT_URI=http://127.0.0.1:8000/auth/callback`.
2. Start the server:
   ```powershell
   .\venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
   ```
3. Open `http://127.0.0.1:8000/` and click **Connect Google**.
4. Complete the Google OAuth consent screen using a test account configured in Google Cloud Console.
5. Confirm redirect back to `/?auth=connected`, your email displayed in the sidebar, and **Online** status pills in **Workspace Integrations** for Gmail, Sheets, and Calendar.
6. **Test Read-Only & Draft Operations (no approval required)**:
   - Prompt: *"List my spreadsheets and read the most recent project tracker."* -> Verify tool pill `list_spreadsheets • executed` / `read_sheet • executed` and real spreadsheet summary.
   - Prompt: *"Create a Gmail draft to `<your-test-email>` with subject 'WorkPilot Test Draft' summarizing the sheet."* -> Verify `create_email_draft • executed` and confirm the unsent draft appears in your real Gmail **Drafts** folder (not Sent).
7. **Test Approval-Gated Sensitive Operations**:
   - Prompt: *"Send an email to `<your-test-email>` with subject 'WorkPilot Live Approval Test' and schedule a 30-minute review event on my calendar tomorrow at 15:00 UTC."*
   - Verify the agent pauses with **Awaiting Approval** and two pending items appear in the **Approval Center**.
   - Verify neither the email nor calendar event exists in Gmail Sent / Google Calendar yet.
   - Click **Reject** on the email item -> verify status changes to `rejected` in **Activity History** and no email is sent.
   - Click **Approve & Execute** on the calendar event -> verify status changes to `executed`, the event appears on your real Google Calendar, and clicking Approve again is rejected (`409 Conflict`).
8. **Test Disconnect / Logout**:
   - Click **Disconnect Google** -> verify integrations switch to `Disconnected` and `/api/approvals` returns `401 Unauthorized`.

---

## Security Considerations

- **No Arbitrary Execution**: The LLM can only invoke functions registered in `ToolRegistry`; arbitrary Python, SQL, shell commands, or arbitrary URLs are rejected (`unknown_tool`).
- **Untrusted LLM Outputs**: Approval decisions are never accepted from LLM outputs or tool arguments. Only authenticated HTTP calls to `/api/approvals/{id}/approve` from the owning user trigger `ApprovalExecutor`.
- **Credential Protection**: OAuth tokens are encrypted at rest with Fernet (`TokenCipher`), sessions use HMAC-SHA256 HttpOnly `SameSite=Lax` cookies, and secrets are never returned by API endpoints or embedded in frontend JavaScript.
- **Rate Limiting**: `POST /api/chat` and `GET /auth/google` enforce per-IP sliding-window limits (`RATE_LIMIT_PER_MINUTE`).

---

## Limitations & Future Improvements

- **Single-Node Rate Limiter & SQLite**: Suitable for local/single-instance deployments; multi-worker production deployments should migrate to PostgreSQL and Redis-backed rate limiting.
- **Google Token Revocation**: Logout deletes encrypted tokens locally from SQLite; adding an explicit HTTP POST to `https://oauth2.googleapis.com/revoke` on logout is a straightforward enhancement.
- **Streaming Responses**: Adding Server-Sent Events (SSE) for streaming token & tool-step progress into the chat UI would improve perceived latency on multi-step workflows.
