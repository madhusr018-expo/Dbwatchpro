# DBWatch Pro v4.1.7 — Roadmap & Architecture Guide

Written for a Python beginner. Read this first, then open the file you want to change — every
file starts with a header comment (PURPOSE / IMPORTS / USED BY / TOUCHES / IF YOU WANT TO CHANGE)
and every function says WHAT it does and what it AFFECTS.

---------------------------------------------------------------------------------------------
## 1. What this app is

A Windows desktop app (Python + CustomTkinter) that monitors **Oracle, SQL Server and MongoDB**
databases. Background "agents" poll each database, raise **alerts**, an **AI DBA** can answer
questions and do **Root Cause Analysis (RCA)**, and everything is stored in a small local SQLite file.

Run it:
```
pip install -r requirements.txt
python main.py          # default login comes from .env (DBWATCH_ADMIN_USER / DBWATCH_ADMIN_PASS)
```

---------------------------------------------------------------------------------------------
## 2. What changed in this version (your requested changes)

| Request | Result |
|---|---|
| Merge Dashboard + Databases | **Dashboard removed.** The **Databases** screen is unchanged and now shows 3 cards on top: **Total Databases / Connected / Not Connected**. Databases is the screen shown first after login. |
| Remove Project dashboard | **Projects screen removed.** (The `folders` table and the "Project" column / wizard step in Databases still exist — the Databases screen is "kept as is".) |
| Remove Oracle Reports | **Removed.** |
| Settings: remove Security Dashboard, Data Masking, Architecture, About | **Removed.** Settings now has 3 tabs: **AI Configuration, Notifications, Appearance.** (Data masking itself still runs inside the AI query engine — only its display tab was removed.) |
| Comments everywhere | Every file has a header block; every import, class, function and logic block has a comment (tags: `WHAT:` `WHY:` `AFFECTS:` `READS:` `WRITES:` `CALLED BY:` `NOTE:`). |
| Fewer files / folders | **~60 files in 15 folders → 24 files in 3 folders** (see §3). |
| No other logic change | Verified by script: for every file, the code (ignoring comments/docstrings) is identical to the merged baseline; the SQL/Mongo validator and data-masking give identical output to the original on test inputs. |

Two small adjustments the merge needed (both commented in the code):
1. `ui/app_window.py` → `_default_panel()`: the first screen is Databases; if a user's role cannot see Databases (e.g. VIEWER), it opens the first screen they can see instead.
2. `app/config.py` → `BASE_DIR` uses one fewer `.parent` because the file moved up one folder.

Also: all `logger = setup_logger(__name__)` lines inside a merged file became one logger per file (log lines now show e.g. `app.agents` instead of `app.agents.base_agent`).

---------------------------------------------------------------------------------------------
## 3. Folder & file map

```
DBWatchPro/
├── main.py              START HERE. Entry point: loads .env, creates DB, seeds data, shows login → main window.
├── requirements.txt     Python packages (pip install -r requirements.txt).
├── .env                 Your settings: admin login, encryption key, AI keys, SMTP, Teams.
├── ROADMAP.md           This file.
│
├── app/                 BACKEND — no screens, does the real work.
│   ├── __init__.py      Empty marker that makes `app` a Python package.
│   ├── config.py        Settings + colours/themes + log writer + password encryption + background-thread helpers.
│   ├── fonts.py         Global font-size scaling: fonts.F(size, weight).
│   ├── database.py      The app's OWN SQLite database: engine, get_session(), init_db(), and ALL 13 tables (models).
│   ├── security.py      Login/passwords/sessions/permissions, audit log writer, SQL & Mongo query safety, PII masking.
│   ├── connectors.py    Talking to the MONITORED databases (Oracle, MSSQL, MongoDB) + connection pool.
│   ├── services.py      Outbound: Teams/email notifications + PDF/DOCX report files.
│   ├── agents.py        Health-check definitions + the background monitoring agents + start/stop manager.
│   └── ai.py            AI providers, prompts, safe query engine, RCA orchestrator, AI knowledge seed.
│
└── ui/                  FRONTEND — everything the user sees.
    ├── __init__.py      Empty package marker.
    ├── login_window.py  Login screen.
    ├── app_window.py    Sidebar (menu) + main window + panel router (NAV_ITEMS, PANEL_MAP).
    ├── database_panel.py   "Databases" screen: summary cards, list, Add/Edit/Test/Delete, Start/Stop agent, Ask AI, wizard.
    ├── alert_panel.py      "Alerts" screen: list, acknowledge, clear, start RCA.
    ├── rca_panel.py        "RCA Reports" screen: browse/export AI root-cause reports.
    ├── ai_dba_chat_panel.py "AI DBA Chat": chat with the AI about one database.
    ├── agent_panel.py      "Agents" screen: start/stop/restart agents, see errors.
    ├── health_check_panel.py "Health Checks": enable/disable checks and thresholds.
    ├── schedule_panel.py   "Schedules": polling interval per database, Run Now.
    ├── users_roles_panel.py "Users & Roles": manage users, roles, permissions.
    ├── audit_log_panel.py  "Audit Log": searchable history of sensitive actions.
    └── settings_panel.py   "Settings": AI Configuration, Notifications, Appearance.
```

### Where did the old files go? (old → new)
| Old file(s) | Now inside |
|---|---|
| app/core/config.py, logger.py, encryption.py, db_thread.py | **app/config.py** |
| app/core/fonts.py | **app/fonts.py** |
| app/core/database.py + app/models/*.py (13 tables) | **app/database.py** |
| app/core/security.py, app/security/audit_logger.py, query_validator.py, mongo_actions.py, app/utils/data_sanitizer.py | **app/security.py** |
| app/connectors/base, oracle, mssql, mongodb, pool | **app/connectors.py** |
| app/notifications/notifier.py, app/reports/report_builder.py | **app/services.py** |
| app/health_checks/framework.py, app/agents/* | **app/agents.py** |
| app/ai/* (azure, online, manager, prompts, query_engine, knowledge_base, rca_orchestrator) | **app/ai.py** |
| ui/sidebar.py, ui/app_window.py | **ui/app_window.py** |
| ui/panels/*.py | **ui/*_panel.py** (same names, one level up) |
| Deleted | dashboard_panel.py, folder_panel.py, oracle_reports_panel.py, the 4 Settings tabs |

Each big file is split by banners: `# SECTION: formerly app/core/logger.py` — search for "SECTION:" to jump between the old parts.

---------------------------------------------------------------------------------------------
## 4. How the pieces connect (dependency direction)

```
 ui/*  ──────────────►  app/ai.py ─────────┐
   │                        │              ▼
   │                        ├──► app/connectors.py ──► app/security.py (Mongo actions)
   ├──► app/agents.py ──────┤         │
   │        │               ├──► app/services.py      │
   │        ▼               ▼                         ▼
   └──► app/security.py ──► app/database.py ◄──── app/config.py   (config has no upward imports)
```
Rule of thumb: **ui may import app; app never imports ui.** `config.py` is the bottom layer. If you
add an import that points "upward" you will probably create a circular-import error.

---------------------------------------------------------------------------------------------
## 5. The main flows (what happens, in order)

**A. Start-up** (`main.py`): sys.path → load `.env` → `init_db()` (create tables, 3 default roles) →
apply theme → `seed_admin_user()`, `seed_health_checks()`, `seed_knowledge_base()` → `LoginWindow`.

**B. Login** (`ui/login_window.py` → `security.authenticate`): bcrypt-checks the password, enforces
lockout (5 tries / 15 min from `.env`), creates an in-memory session, writes `LOGIN`/`LOGIN_FAILED` to the audit log → `AppWindow` opens.

**C. Navigation** (`ui/app_window.py`): `NAV_ITEMS` = sidebar buttons (+ the permission needed to see them);
`PANEL_MAP` = which class draws each screen. Clicking a button destroys the old screen, shows "Loading…",
then builds the new one. Two seconds after the window opens, all enabled agents start in a background thread.

**D. Monitoring** (`app/agents.py`): one thread per database → every N minutes (Schedules screen) the agent
gets a connector (`connectors.get_connector`), runs its checks (Oracle/MSSQL/Mongo specific), evaluates them
against `health_check_definitions`, then **writes** `alerts` (de-duplicated with an ×N counter; auto-cleared when
the problem disappears) and `metric_snapshots`, and sends Teams/email via `services.py`. Agent state lives in memory;
`get_genuine_connection_status()` turns it into the "CONNECTED / NOT CONNECTED / DEGRADED" text shown on the Databases screen.

**E. Databases screen cards**: `DatabasePanel._fetch` reads all active `db_connections`, asks
`get_genuine_connection_status` for each → **Total** = all active rows, **Connected** = status confirmed OK, **Not Connected** = the rest.
The search box / type filter change the list only, not the cards.

**F. AI DBA Chat** (`ui/ai_dba_chat_panel.py` → `ai.py`): user question → `build_chat_system_prompt` →
`AIManager` (active provider) → AI answers with a query → **QueryEngine**: validate (read-only only) → add row limit →
run with timeout on the monitored DB → mask sensitive columns → show result. Every blocked/ran query goes to the audit log.

**G. RCA** (`alert_panel.py` → `ai.RCAOrchestrator`): gathers alert + recent metrics, loops up to 5 rounds
(AI asks for queries → QueryEngine runs them → results go back), then saves an `rca_reports` row and notifies Teams. `rca_panel.py` browses/exports (PDF/DOCX via `services.py`).

**H. Shutdown** (`main.py:_on_close`): release pooled DB connections, stop all agents, exit.

---------------------------------------------------------------------------------------------
## 6. The local database (app/database.py) — 13 tables

| Table (model) | Holds |
|---|---|
| users (User) / roles (Role) | logins, bcrypt hashes, role → permission list (JSON) |
| db_connections (DbConnection) | each monitored DB: host, port, type, encrypted password, folder_id, is_active (delete = set False) |
| folders (Folder) | "Projects" tree (only used by the Databases wizard / column now) |
| alerts (Alert) | alerts with severity, status Active/Acknowledged/Cleared, occurrence_count |
| metric_snapshots (MetricSnapshot) | metric history collected by agents |
| rca_reports (RcaReport) | AI root-cause reports |
| health_check_definitions | check names, thresholds, enabled flag |
| schedules (Schedule) | polling interval per database |
| knowledge_base (KnowledgeBase) | starter AI articles |
| app_config (AppConfig) | key/value settings saved from the UI (theme, font scale, AI backend, Teams URL) |
| audit_events (AuditEvent) | NEW categorised audit log shown in Audit Log screen |
| audit_logs (AuditLog) | old flat audit table (still read by Users & Roles) |

The SQLite file lives in `%APPDATA%\DBWatchPro\dbwatch.db`; logs in `%APPDATA%\DBWatchPro\logs\dbwatch.log`.
The app never alters existing tables: if you add a column, **delete the old `dbwatch.db`** so a new one is created.

---------------------------------------------------------------------------------------------
## 7. Recipes — "I want to change X, where do I go?"

| Goal | Edit |
|---|---|
| Add a sidebar screen | 1) new `ui/xxx_panel.py` (copy a small one like `health_check_panel.py`); 2) add a line in `NAV_ITEMS` and `PANEL_MAP` in `ui/app_window.py`; 3) if it needs a new permission, add it to the role lists in `database.py:_seed_roles` and the list in `users_roles_panel.py`. |
| Remove a sidebar screen | delete its `NAV_ITEMS` + `PANEL_MAP` lines (and the file). |
| Add a new summary card on Databases | `DatabasePanel._build` (the `stats_row` list), `_update_stats`, and the counting code in `_fetch`. |
| Change colours / theme | `Config` in `app/config.py` (`_THEMES`). |
| New database table or column | add/edit a class in `app/database.py`, delete old `dbwatch.db`. |
| New setting from `.env` | add a line in `.env`, then a `os.getenv(...)` attribute in `Config`. |
| New health check | `DEFAULT_CHECKS` in `app/agents.py` + the metric collection in the matching `OracleAgent/MSSQLAgent/MongoDBAgent`. |
| New alert behaviour | `BaseAgent` (alert create / de-duplicate / auto-clear) in `app/agents.py`. |
| Support a new database type | new connector class in `app/connectors.py` (+ `get_connector`/`test_connection`), new agent in `agents.py`, prompt branch in `ai.py`, validator branch in `security.py`, option in the Databases wizard. |
| Add an AI provider | new client class in `app/ai.py`, register it in `AIManager` / `BACKENDS`, key in `Config` + `.env`. |
| Change what the AI may run | `validate_query` / `add_row_limit` (`app/security.py`) and the prompts in `ai.py`. |
| Change who can do what | roles/permissions: `_seed_roles` (`database.py`), `has_permission` (`security.py`), `NAV_ITEMS`. |
| New notification channel | `app/services.py`, call it from `BaseAgent` where `send_alert_notification` is used. |
| Change report layout | `build_pdf` / `build_docx` in `app/services.py`. |

**Habit that saves you:** before changing a function, read its `CALLED BY:` comment, then search the project for its name (`Ctrl+Shift+F` in VS Code) to see everything it can affect.

---------------------------------------------------------------------------------------------
## 8. Things noticed while commenting (NOT changed — you asked for no logic changes)

Each is marked in the code as `NOTE (observed, not changed)`. You may want to fix these later:

- Azure/Anthropic/Gemini clients accept `temperature` but never send it; Settings → Azure fields are display-only (only "Save Backend" saves).
- If `DBWATCH_ENCRYPTION_KEY` in `.env` is empty, a random key is made each run → saved database passwords cannot be decrypted after a restart. **Set a key** (command is in `.env`).
- Teams/email notifications return early when no Teams webhook is set (email is skipped too).
- SQL validator also blocks words inside quotes (`SELECT 'update' ...`).
- Databases screen: edit mode doesn't prefill Username; non-numeric Port in the wizard's Test raises an error; delete doesn't stop a running agent.
- Audit Log filter still lists `PROJECT_CREATED` (harmless).
- With the Projects screen gone, new databases can only be placed in "/ (Root)" (existing project assignments still show).

---------------------------------------------------------------------------------------------
## 9. How this build was checked

- Every file compiles; an automated check shows each file's code is identical to the pre-comment merged baseline.
- Every `from x import y` between project files resolves; every module imports without error (third-party GUI/DB packages stubbed).
- The query validator, row limiter and masking give byte-identical results to the original v4.1.7 on test inputs.
- **Not done:** the GUI itself was not launched (the build sandbox has no display and no packages installed). Please run `python main.py` once and click through Databases, Alerts, Agents, Settings — and tell me if anything looks off.
