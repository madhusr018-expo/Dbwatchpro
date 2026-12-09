"""app/database.py

PURPOSE:
    This file is the "storage layer" of DBWatch Pro. It (1) creates the connection to the local
    SQLite file (dbwatch.db) that holds everything the app remembers, (2) hands out short-lived
    "sessions" used to read/write that file, (3) creates the tables on first start, and (4) defines
    every table as a Python class (an "ORM model"). ORM = Object Relational Mapper: one class
    = one table, one object = one row, one `Column(...)` = one column.

WHERE IT FITS:
    Backend / storage. The user never sees this file directly, but every screen (Databases, Alerts,
    RCA Reports, Agents, Health Checks, Schedules, Users & Roles, Audit Log, Settings) reads and
    writes the tables defined here.

IMPORTS (our files):
    app.config (config) - gives the database file location (config.get_db_url(), config.DB_PATH).

IMPORTS (packages):
    os                  - creates the folder that will hold the database file.
    contextlib          - `contextmanager` lets get_session() be used with `with ... as session:`.
    typing              - `Generator` is only a type hint for get_session().
    sqlalchemy          - the ORM / database toolkit (engine, Column types, ForeignKey, event hooks).
    sqlalchemy.orm      - sessionmaker/Session/DeclarativeBase (the parent class of all models).
    sqlalchemy.pool     - StaticPool: one single shared connection (used only for in-memory DBs).
    datetime            - timestamps stored in `created_at` style columns.
    json (lazy imports) - used inside functions to read/write the JSON text columns.

USED BY:
    main.py (init_db), app/config.py (AppConfig), app/security.py (User, Role, AuditEvent, infer_*),
    app/agents.py, app/ai.py, app/connectors.py, app/services.py, and every ui/*_panel.py
    (get_session + the models they show).

TOUCHES:
    The SQLite file at config.DB_PATH. Tables: roles, users, folders, db_connections, alerts,
    metric_snapshots, rca_reports, health_check_definitions, schedules, knowledge_base,
    audit_logs, app_config, audit_events. Creates the data folder on disk if missing.

IF YOU WANT TO CHANGE ...:
    - Add a column: add a `Column(...)` line to the model class below. NOTE: existing databases are
      NOT modified automatically; _check_schema_drift() will stop the app and tell the user to
      delete/back up the old dbwatch.db so a fresh one is created.
    - Add a new table: create a new class inheriting from `Base` with a `__tablename__`; it is
      created automatically by init_db() (create_all).
    - Change default roles/permissions: edit the `default_roles` list in _seed_roles().
    - Change how audit actions are grouped: edit _CATEGORY_PREFIXES / _SEVERITY_OVERRIDES.
"""
# Standard library: os = folders/paths on disk.
import os
# contextmanager turns a generator function into something usable in a `with` block.
from contextlib import contextmanager
# Generator is only used as a type hint (documentation for readers/editors).
from typing import Generator
# SQLAlchemy building blocks: create_engine = open the database, event = run code when a
# connection opens, Column + the types below = describe table columns, ForeignKey = link tables.
from sqlalchemy import (
    create_engine,
    event,
    Column,
    Integer,
    String,
    Boolean,
    Text,
    DateTime,
    ForeignKey,
    Float,
)
# sessionmaker builds Session objects (a "conversation" with the DB); DeclarativeBase is the
# parent class all table models inherit from.
from sqlalchemy.orm import sessionmaker, Session, DeclarativeBase
# StaticPool = keep exactly one connection (needed for in-memory SQLite only).
from sqlalchemy.pool import StaticPool
# datetime = used for created_at / last_login style timestamp defaults.
from datetime import datetime
# Our settings object: tells us where the database file lives.
from app.config import config


# ============================================================================
# SECTION: formerly app/core/database.py
# ============================================================================
# WHAT THIS SECTION IS: the engine (connection to the SQLite file), the session helper used
# everywhere (`with get_session() as session:`), and table creation / first-run seeding.

class Base(DeclarativeBase):
    # WHAT: the common parent of every table class below. SQLAlchemy collects all subclasses
    #       in Base.metadata, which init_db() uses to create the tables.
    pass


# Module-level cache of the one engine, created lazily by get_engine(). None = not made yet.
_engine = None
# Module-level cache of the session factory, created lazily by get_session_factory().
_SessionLocal = None


def get_engine():
    # WHAT: returns the single shared SQLAlchemy "engine" (the connection manager for the SQLite
    #       file), creating it the first time it is asked for.
    # INPUTS: none (the file location comes from config.get_db_url()).
    # RETURNS: the engine object.
    # AFFECTS: on first call opens/creates the SQLite file and registers PRAGMA settings
    #          (WAL mode, foreign keys, synchronous) that run on every new connection.
    # CALLED BY: get_session_factory(), init_db(), _check_schema_drift().
    # `global` lets this function assign the module-level variable _engine above.
    global _engine
    # Only build the engine once; later calls reuse it.
    if _engine is None:
        db_url = config.get_db_url()
        # ":memory:" means a throw-away database that lives in RAM (used for tests).
        is_memory = ":memory:" in db_url

        if is_memory:
            # An in-memory DB only exists inside one connection, so it must
            # stay a single shared connection.
            _engine = create_engine(
                db_url,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
                echo=False
            )
        else:
            # Perf fix (v4.1): this used to be StaticPool for the file-based
            # DB too, which means every agent thread (one per monitored
            # database) and every UI panel shared ONE physical sqlite3
            # connection. The sqlite3 module serializes access to a shared
            # connection internally, so a panel's read query had to queue
            # up behind whatever an agent was writing at that moment --
            # this is what made switching panels (especially Dashboard)
            # feel slow/laggy under load. A real pool of connections lets
            # WAL mode do what it's designed for: concurrent readers running
            # alongside a writer instead of everything single-filing through
            # one lock.
            # check_same_thread=False: allow other threads (agents, UI workers) to use a connection.
            # pool_size/max_overflow: up to 8 pooled + 8 extra connections at once.
            # pool_pre_ping: test a connection is alive before using it. echo=False: don't print SQL.
            _engine = create_engine(
                db_url,
                connect_args={
                    "check_same_thread": False,
                    "timeout": 15,  # wait up to 15s for a write lock instead of raising "database is locked"
                },
                pool_size=8,
                max_overflow=8,
                pool_timeout=30,
                pool_pre_ping=True,
                echo=False
            )

        # WHAT: the decorator below says "run set_sqlite_pragma every time a NEW connection to the
        #       database is opened". PRAGMAs are SQLite settings.
        @event.listens_for(_engine, "connect")
        def set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            # WAL = Write-Ahead Logging: lets readers and a writer work at the same time.
            cursor.execute("PRAGMA journal_mode=WAL")
            # SQLite ignores foreign keys unless told to enforce them.
            cursor.execute("PRAGMA foreign_keys=ON")
            # NORMAL is the recommended/safe pairing with WAL (still durable
            # across app crashes, just skips an extra fsync WAL already
            # protects against) -- meaningfully faster under the frequent
            # small writes the agents do every poll cycle.
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()
    return _engine


def get_session_factory():
    # WHAT: returns the (cached) factory that creates new Session objects bound to our engine.
    # RETURNS: a sessionmaker. CALLED BY: get_session().
    # AFFECTS: nothing in the DB. autocommit=False / autoflush=False: we commit explicitly
    #          (get_session does it) and queries do not silently push pending changes first.
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(
            autocommit=False,
            autoflush=False,
            bind=get_engine()
        )
    return _SessionLocal


@contextmanager
def get_session() -> Generator[Session, None, None]:
    # WHAT: THE way the whole app talks to the database. Used as:
    #           with get_session() as session:
    #               session.query(Model)...
    #       When the `with` block ends normally the changes are committed (saved); if an error
    #       happens they are rolled back (undone) and the error is re-raised; the session is
    #       always closed at the end.
    # RETURNS: (yields) a Session object.
    # AFFECTS: whatever tables the caller touches inside the block.
    # CALLED BY: nearly every file in app/ and ui/.
    SessionLocal = get_session_factory()
    # Open a new session (like opening a notebook to write DB changes in).
    session = SessionLocal()
    try:
        # Hand the session to the caller's `with` block; code resumes here when the block ends.
        yield session
        # No error -> save everything the caller changed.
        session.commit()
    except Exception:
        # Error -> throw away unsaved changes, then pass the error upward.
        session.rollback()
        raise
    finally:
        # Always release the connection back to the pool.
        session.close()


def init_db():
    """Initialize database — create all tables.

    WHAT: makes sure the data folder exists, creates any missing tables for every model in this
          file, checks the existing file is not from an older schema, and inserts default roles.
    CALLED BY: main.py at app start-up.
    AFFECTS: creates dbwatch.db (if missing) and the tables; may insert rows into `roles`.
    """

    # Create the folder that will contain the .db file (no error if it already exists).
    os.makedirs(os.path.dirname(config.DB_PATH), exist_ok=True)
    # Create every table that does not exist yet (existing tables are left untouched).
    Base.metadata.create_all(bind=get_engine())
    # Stop with a clear message if an old file is missing columns we now expect.
    _check_schema_drift()
    # Insert ADMINISTRATOR / DBA / VIEWER roles if they are not there yet.
    _seed_roles()


def _check_schema_drift():
    """Detect a stale dbwatch.db left over from an older/incomplete schema.

    WHAT: compares the columns each model expects with the columns really in the file.
    RAISES: RuntimeError with instructions (delete/back up the file) if columns are missing.
    AFFECTS: read-only; never modifies tables. CALLED BY: init_db().
    """
    # Lazy import (inside the function) - only needed here.
    from sqlalchemy import inspect

    engine = get_engine()
    # An "inspector" can look at the real tables/columns inside the SQLite file.
    inspector = inspect(engine)
    problems = []

    # Loop over every table defined by our models.
    for table in Base.metadata.sorted_tables:
        # Table not in the file at all -> nothing to compare.
        if table.name not in inspector.get_table_names():
            continue
        # Set of column names that really exist vs. column names the model wants.
        existing_cols = {c["name"] for c in inspector.get_columns(table.name)}
        expected_cols = {c.name for c in table.columns}
        # Set subtraction: columns we expect but the file does not have.
        missing = expected_cols - existing_cols
        if missing:
            problems.append(f"  - table '{table.name}' is missing columns: {', '.join(sorted(missing))}")

    if problems:
        msg = (
            "Your local database file is out of date with this version of DBWatch Pro.\n\n"
            f"File: {config.DB_PATH}\n\n"
            "Problems found:\n" + "\n".join(problems) + "\n\n"
            "DBWatch Pro never auto-modifies existing tables to avoid risking your data.\n\n"
            "Fix: close the app, delete (or rename/back up) the file above, then run "
            "'python main.py' again to create a fresh database with the correct schema."
        )
        raise RuntimeError(msg)


def _seed_roles():
    # WHAT: inserts the three built-in roles (ADMINISTRATOR, DBA, VIEWER) if they do not exist.
    #       Each role stores its permission names as a JSON list in `permissions_json`.
    # WRITES: table roles (model Role). Existing roles are never changed.
    # CALLED BY: init_db().
    # NOTE: the permission strings here are what the RBAC checks in app/security.py look for.
    import json

    # List of dictionaries, one per role; each key matches a Role column name.
    default_roles = [
        {
            "name": "ADMINISTRATOR",
            "description": "Full system access",
            "is_system_role": True,
            "permissions_json": json.dumps([
                "manage_users", "manage_roles", "manage_databases", "manage_folders",
                "manage_agents", "manage_scheduling", "manage_health_checks",
                "manage_ai_config", "manage_settings", "view_audit_log",
                "run_queries", "use_ai_chat", "run_rca", "view_rca",
                "generate_reports", "view_reports", "view_dashboards",
                "view_alerts", "acknowledge_alerts", "manage_security"
            ])
        },
        {
            "name": "DBA",
            "description": "Database administrator access",
            "is_system_role": True,
            "permissions_json": json.dumps([
                "manage_databases", "manage_folders", "manage_agents",
                "manage_scheduling", "manage_health_checks",
                "run_queries", "use_ai_chat", "run_rca", "view_rca",
                "generate_reports", "view_reports", "view_dashboards",
                "view_alerts", "acknowledge_alerts"
            ])
        },
        {
            "name": "VIEWER",
            "description": "Read-only access",
            "is_system_role": True,
            "permissions_json": json.dumps([
                "view_rca", "view_reports", "view_dashboards", "view_alerts"
            ])
        }
    ]

    with get_session() as session:
        for role_data in default_roles:
            # SELECT * FROM roles WHERE name = ... LIMIT 1 -> first match or None.
            existing = session.query(Role).filter_by(name=role_data["name"]).first()
            if not existing:
                # `Role(**role_data)` unpacks the dict into keyword arguments -> a new row object.
                r = Role(**role_data)
                session.add(r)
        session.commit()


# ============================================================================
# SECTION: formerly app/models/role.py
# ============================================================================
# WHAT THIS SECTION IS: the ORM TABLE MODELS start here. Each class below is one table; each
# `Column` is one column. `default=` is the value used when the code does not provide one;
# `nullable=False` means the column must always have a value; `ForeignKey` links to another table.
class Role(Base):
    # TABLE roles: a named set of permissions that can be given to users (Users & Roles screen).
    __tablename__ = "roles"
    # Unique number for the row, assigned automatically.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Role name, e.g. "DBA". Must be unique and present.
    name = Column(String(100), unique=True, nullable=False)
    # Short human description shown on the Users & Roles screen.
    description = Column(String(300), default="")
    # True for the 3 built-in roles (seeded by _seed_roles); intended to protect them from deletion.
    is_system_role = Column(Boolean, default=False)
    # JSON text list of permission names, e.g. '["manage_users", "view_alerts"]'.
    permissions_json = Column(Text, default="[]")
    # When the role was created, stored as an ISO text string (not a DateTime, unlike other tables).
    created_at = Column(String(50), default=lambda: datetime.utcnow().isoformat())


# ============================================================================
# SECTION: formerly app/models/user.py
# ============================================================================
class User(Base):
    # TABLE users: people who can log in to DBWatch Pro (Users & Roles screen, login window).
    __tablename__ = "users"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Login name; must be unique.
    username = Column(String(100), unique=True, nullable=False)
    # Hashed (not readable) password; the plain password is never stored.
    password_hash = Column(String(200), nullable=False)
    # Display name of the person.
    full_name = Column(String(200), default="")
    # Contact email (informational).
    email = Column(String(200), default="")
    # Which role (table roles, column id) this user has; decides what they may do. May be empty.
    role_id = Column(Integer, ForeignKey("roles.id"), nullable=True)
    # False = account disabled/removed and cannot log in.
    is_active = Column(Boolean, default=True)
    # Count of consecutive wrong-password attempts (used for lock-out).
    login_attempts = Column(Integer, default=0)
    # If set, the account is locked until this date/time.
    locked_until = Column(DateTime, nullable=True)
    # Time of the last successful login.
    last_login = Column(DateTime, nullable=True)
    # When the account was created.
    created_at = Column(DateTime, default=datetime.utcnow)


# ============================================================================
# SECTION: formerly app/models/folder.py
# ============================================================================
class Folder(Base):
    # TABLE folders: "projects"/folders used to group databases (Databases wizard step 2 and the
    # "Project" column on the Databases screen).
    __tablename__ = "folders"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Folder / project name.
    name = Column(String(200), nullable=False)
    # Parent folder id (points to another row of this same table); empty = top level.
    parent_id = Column(Integer, ForeignKey("folders.id"), nullable=True)
    # Text path such as "/" built from parent names.
    path = Column(String(1000), nullable=False, default="/")  # materialized path
    # When the folder was created.
    created_at = Column(DateTime, default=datetime.utcnow)


# ============================================================================
# SECTION: formerly app/models/db_connection.py
# ============================================================================
class DbConnection(Base):
    # TABLE db_connections: one row per MONITORED database (Oracle / SQL Server / MongoDB) that the
    # user added on the Databases screen. Agents, alerts, RCA and schedules all point to these rows.
    __tablename__ = "db_connections"
    # Unique row number (other tables refer to it as db_connection_id).
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Friendly name shown in the UI.
    name = Column(String(200), nullable=False)
    # Which kind of database: oracle, mssql or mongodb (decides which connector/agent is used).
    db_type = Column(String(50), nullable=False)  # oracle, mssql, mongodb
    # Server host name or IP address.
    host = Column(String(500), nullable=False)
    # Network port number (e.g. 1521 Oracle, 1433 SQL Server, 27017 MongoDB).
    port = Column(Integer, nullable=False)
    # Database / service / schema name to connect to.
    database_name = Column(String(200), nullable=False)
    # Login user for the monitored database.
    username = Column(String(200), nullable=False)
    # Password for the monitored database, stored ENCRYPTED (see encrypt_password in app/config.py).
    encrypted_password = Column(Text, nullable=False)
    # Whether to use SSL/TLS when connecting.
    ssl_enabled = Column(Boolean, default=False)
    # Which folder/project (table folders) this database belongs to; may be empty.
    folder_id = Column(Integer, ForeignKey("folders.id"), nullable=True)
    # Last known state text, e.g. "NOT CONNECTED" / connected; shown in the Status column.
    connection_status = Column(String(50), default="NOT CONNECTED")
    # Time of the last successful connection.
    last_connected_at = Column(DateTime, nullable=True)
    # How often (minutes) the agent checks this database.
    monitoring_interval_minutes = Column(Integer, default=5)
    # False = "deleted" (soft delete: the row stays but screens hide it).
    is_active = Column(Boolean, default=True)
    # JSON text with extra connection options (Oracle service_name, Mongo auth_source, ...).
    additional_params = Column(Text, default="{}")  # JSON: service_name, auth_source, etc.
    # When the connection was added.
    created_at = Column(DateTime, default=datetime.utcnow)

    def get_additional_params(self) -> dict:
        # WHAT: turns the JSON text in `additional_params` into a normal Python dict.
        # RETURNS: the dict, or an empty dict {} if the text is empty or not valid JSON.
        # AFFECTS: nothing is written. CALLED BY: connectors/agents when building a connection.
        import json
        try:
            return json.loads(self.additional_params or "{}")
        except Exception:
            return {}


# ============================================================================
# SECTION: formerly app/models/alert.py
# ============================================================================
class Alert(Base):
    # TABLE alerts: problems found by the monitoring agents (Alerts screen).
    __tablename__ = "alerts"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Which monitored database (db_connections.id) the alert is about.
    db_connection_id = Column(Integer, ForeignKey("db_connections.id"), nullable=False)
    # How serious: Critical, High or Warning.
    severity = Column(String(20), nullable=False)   # Critical, High, Warning
    # Type of problem (e.g. Performance, Storage) - also used for de-duplication.
    category = Column(String(100), nullable=False)
    # Short headline of the alert.
    title = Column(String(300), nullable=False)
    # Longer explanation text.
    message = Column(Text, nullable=False)
    # The measured value that triggered the alert (e.g. 93.5 for CPU %).
    metric_value = Column(Float, nullable=True)
    # The limit that was crossed.
    threshold_value = Column(Float, nullable=True)
    # Life-cycle state: Active, Acknowledged or Cleared.
    status = Column(String(30), default="Active")   # Active, Acknowledged, Cleared
    # Username of the person who acknowledged it.
    acknowledged_by = Column(String(100), nullable=True)
    # When it was acknowledged.
    acknowledged_at = Column(DateTime, nullable=True)
    # Link to the RCA report (rca_reports.id) created for this alert, if any.
    rca_report_id = Column(Integer, ForeignKey("rca_reports.id"), nullable=True)
    # When the alert was first raised.
    created_at = Column(DateTime, default=datetime.utcnow)
    # When it was cleared/resolved.
    resolved_at = Column(DateTime, nullable=True)
    # JSON text with any extra details the agent attached.
    extra_data = Column(Text, default="{}")  # JSON

    # v4.1: alert de-duplication. When the same issue (same db + category)
    # keeps firing while the original alert is still Active, we bump this
    # counter and last_occurred_at instead of inserting a brand-new row --
    # avoids flooding the Alert Dashboard with N copies of one problem.
    # occurrence_count = how many times this issue has fired; last_occurred_at = latest time.
    occurrence_count = Column(Integer, default=1)
    last_occurred_at = Column(DateTime, default=datetime.utcnow)

    # v4.1.2: manual + automatic clearing. cleared_by is either a username
    # (manual clear from the Alert Dashboard) or "System (auto)" when the
    # agent's next check no longer finds the issue and clears it on its
    # own -- resolved_at doubles as the clear timestamp either way.
    cleared_by = Column(String(100), nullable=True)


# ============================================================================
# SECTION: formerly app/models/metric_snapshot.py
# ============================================================================
class MetricSnapshot(Base):
    # TABLE metric_snapshots: a saved copy of the metrics an agent collected in one check cycle
    # (used later as evidence for AI/RCA analysis).
    __tablename__ = "metric_snapshots"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Which monitored database the metrics came from.
    db_connection_id = Column(Integer, ForeignKey("db_connections.id"), nullable=False)
    # All collected metrics as JSON text.
    snapshot_json = Column(Text, default="{}")
    # When the metrics were collected.
    collected_at = Column(DateTime, default=datetime.utcnow)


# ============================================================================
# SECTION: formerly app/models/rca_report.py
# ============================================================================
class RcaReport(Base):
    # TABLE rca_reports: Root Cause Analysis results produced by the AI (RCA Reports screen).
    __tablename__ = "rca_reports"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # The alert (alerts.id) that triggered this analysis; may be empty for manual runs.
    alert_id = Column(Integer, ForeignKey("alerts.id"), nullable=True)
    # The database that was analysed.
    db_connection_id = Column(Integer, ForeignKey("db_connections.id"), nullable=False)
    # Progress: Running, Completed or Failed.
    status = Column(String(30), default="Running")  # Running, Completed, Failed
    # The AI's conclusion in plain text.
    root_cause = Column(Text, default="")
    # How sure the AI is (a number, 0.0 by default).
    confidence_score = Column(Float, default=0.0)
    # JSON list of evidence items supporting the conclusion.
    evidence_json = Column(Text, default="[]")
    # JSON list of diagnostic queries that were run.
    queries_used_json = Column(Text, default="[]")
    # JSON list of findings from the investigation.
    findings_json = Column(Text, default="[]")
    # JSON list of recommended fix steps.
    resolution_steps_json = Column(Text, default="[]")
    # JSON list of advice to prevent it happening again.
    preventive_measures_json = Column(Text, default="[]")
    # How many investigation rounds the AI performed.
    rounds_completed = Column(Integer, default=0)
    # Which AI provider produced it (default "azure").
    ai_backend = Column(String(50), default="azure")
    # When the analysis started.
    created_at = Column(DateTime, default=datetime.utcnow)
    # When it finished.
    completed_at = Column(DateTime, nullable=True)
    # File path of the exported PDF/DOCX report, if one was saved.
    report_path = Column(String(500), nullable=True)  # path to saved PDF/DOCX


# ============================================================================
# SECTION: formerly app/models/health_check.py
# ============================================================================
class HealthCheckDefinition(Base):
    # TABLE health_check_definitions: the list of checks agents can run per database type, with
    # on/off switch and thresholds (Health Checks screen).
    __tablename__ = "health_check_definitions"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Which database type the check applies to: oracle, mssql or mongodb.
    db_type = Column(String(50), nullable=False)   # oracle, mssql, mongodb
    # Human-readable name shown in the UI.
    check_name = Column(String(100), nullable=False)
    # Internal identifier the agent code uses to find the check's logic.
    check_key = Column(String(100), nullable=False)
    # Explanation of what the check does.
    description = Column(Text, default="")
    # False = the agent skips this check.
    is_enabled = Column(Boolean, default=True)
    # Severity of alerts this check creates (default "Warning").
    severity = Column(String(20), default="Warning")
    # Limit above/below which the check raises an alert.
    threshold_value = Column(Float, nullable=True)
    # Grouping label (default "Performance").
    category = Column(String(100), default="Performance")


# ============================================================================
# SECTION: formerly app/models/schedule.py
# ============================================================================
class Schedule(Base):
    # TABLE schedules: how often each monitored database is checked (Schedules screen).
    __tablename__ = "schedules"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Which monitored database this schedule belongs to.
    db_connection_id = Column(Integer, ForeignKey("db_connections.id"), nullable=False)
    # Minutes between runs.
    interval_minutes = Column(Integer, default=5)
    # False = schedule paused.
    is_enabled = Column(Boolean, default=True)
    # Time of the most recent run.
    last_run_at = Column(DateTime, nullable=True)
    # Time of the next planned run.
    next_run_at = Column(DateTime, nullable=True)
    # When the schedule was created.
    created_at = Column(DateTime, default=datetime.utcnow)


# ============================================================================
# SECTION: formerly app/models/knowledge_base.py
# ============================================================================
class KnowledgeBase(Base):
    # TABLE knowledge_base: built-in DBA tips/articles fed to the AI as background knowledge
    # (seeded by app/ai.py).
    __tablename__ = "knowledge_base"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Database type the article is about.
    db_type = Column(String(50), nullable=False)
    # Topic group.
    category = Column(String(100), nullable=False)
    # Article title.
    title = Column(String(300), nullable=False)
    # Article body text.
    content = Column(Text, nullable=False)
    # When it was added.
    created_at = Column(DateTime, default=datetime.utcnow)


# ============================================================================
# SECTION: formerly app/models/audit_log.py
# ============================================================================
class AuditLog(Base):
    # TABLE audit_logs: the OLDER, simple audit trail (username/action/details). The Audit Log
    # screen mainly uses the richer AuditEvent table further down; this one is still read by
    # ui/users_roles_panel.py.
    __tablename__ = "audit_logs"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Who did it.
    username = Column(String(100), nullable=False)
    # What they did (short code, e.g. LOGIN).
    action = Column(String(100), nullable=False)
    # Extra text about the action.
    details = Column(Text, default="")
    # Where the action came from (always "localhost" by default in this desktop app).
    ip_address = Column(String(50), default="localhost")
    # When it happened.
    created_at = Column(DateTime, default=datetime.utcnow)


class AppConfig(Base):
    # TABLE app_config: simple key/value settings saved from the Settings screen (AI keys,
    # notification options, appearance...). Read/written by app/config.py's config cache.
    __tablename__ = "app_config"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Setting name; unique so each setting exists once.
    key = Column(String(100), unique=True, nullable=False)
    # Setting value stored as text.
    value = Column(Text, default="")
    # When the setting was last changed.
    updated_at = Column(DateTime, default=datetime.utcnow)


# ============================================================================
# SECTION: formerly app/models/audit_event.py
# ============================================================================
# WHAT THIS SECTION IS: the newer audit trail table (AuditEvent) plus two helper functions that
# work out a "category" and "severity" from an action code such as "LOGIN_FAILED".
# Ordered so the first matching prefix wins -- keep more specific
# prefixes (e.g. "AUDIT_LOG") above shorter ones (e.g. "AUDIT") if that
# ever matters.
# _CATEGORY_PREFIXES: (action-name prefix, category label). Read only by infer_category().
_CATEGORY_PREFIXES = [
    ("LOGIN", "Authentication"),
    ("LOGOUT", "Authentication"),
    ("PROJECT", "Project"),
    ("FOLDER", "Project"),
    ("DATABASE", "Database"),
    ("AGENT", "Agent"),
    ("ALERT", "Alert"),
    ("QUERY", "Query Safety"),
    ("RCA", "AI / RCA"),
    ("AI_", "AI / RCA"),
    ("USER", "User Management"),
    ("ROLE", "User Management"),
    ("SETTINGS", "Settings"),
    ("CONFIG", "Settings"),
    ("AUDIT", "Audit"),
    ("SCHEDULE", "Scheduling"),
    ("HEALTH_CHECK", "Health Checks"),
    ("REPORT", "Reports"),
]

# _SEVERITY_OVERRIDES: exact action code -> severity. Anything not listed is "Info".
# Read only by infer_severity().
_SEVERITY_OVERRIDES = {
    "LOGIN_FAILED": "Warning",
    "QUERY_BLOCKED": "Critical",
    "ALERT_CREATED": "Warning",
    "AGENT_CRASHED": "Critical",
    "AGENT_FAILED": "Critical",
    "DATABASE_DELETED": "Warning",
    "PROJECT_DELETED": "Warning",
    "AUDIT_LOG_CLEARED": "Warning",
    "ALERT_AUTO_CLEARED": "Info",
}


def infer_category(action: str) -> str:
    # WHAT: picks a category label for an audit action code by checking which prefix it starts with.
    # INPUTS: action - e.g. "LOGIN_FAILED". RETURNS: e.g. "Authentication", or "System" if no match.
    # CALLED BY: log_action() in app/security.py when saving an AuditEvent.
    for prefix, cat in _CATEGORY_PREFIXES:
        # str.startswith: True if the text begins with the prefix.
        if action.startswith(prefix):
            return cat
    return "System"


def infer_severity(action: str) -> str:
    # WHAT: looks the action code up in _SEVERITY_OVERRIDES; default is "Info".
    # RETURNS: "Info", "Warning" or "Critical". CALLED BY: log_action() in app/security.py.
    return _SEVERITY_OVERRIDES.get(action, "Info")


class AuditEvent(Base):
    # TABLE audit_events: the audit trail shown on the Audit Log screen (who did what, when).
    __tablename__ = "audit_events"
    # Unique row number.
    id = Column(Integer, primary_key=True, autoincrement=True)
    # Who performed the action.
    username = Column(String(100), nullable=False)
    # Action code, e.g. "DATABASE_DELETED".
    action = Column(String(100), nullable=False)
    # Group label from infer_category() (default "System").
    category = Column(String(50), nullable=False, default="System")
    # Importance from infer_severity() (default "Info").
    severity = Column(String(20), nullable=False, default="Info")
    # Free text with more detail.
    details = Column(Text, default="")
    # Source address ("localhost" for this desktop app).
    ip_address = Column(String(50), default="localhost")
    # When the event happened.
    created_at = Column(DateTime, default=datetime.utcnow)
