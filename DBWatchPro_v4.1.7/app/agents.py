"""
app/agents.py  --  the background "monitoring agents" and the health-check list.

PURPOSE:
    This file contains the engine that watches your databases in the background.
    An "agent" is a small worker (a Python thread) that wakes up every few minutes, asks one
    monitored database (Oracle, SQL Server or MongoDB) a set of health questions, saves the
    answers, compares them with limits (thresholds) and raises Alerts when something is wrong.
    It also holds the default list of health checks and a small "agent manager" that starts,
    stops and reports on the agents.

WHERE IT FITS:
    Backend (no screens of its own). The results appear in the Alerts screen, the Databases
    screen (Connected / Not Connected status), the Agents screen (Running/Stopped, last run,
    errors) and the Health Checks screen (the seeded definitions).

IMPORTS (our files):
    app.config      -> setup_logger (writes to the log file / console).
    app.security    -> log_action (writes a row to the audit log: "ALERT_CREATED", "AGENT_STARTED" ...).
    app.database    -> (imported inside functions) get_session and the tables HealthCheckDefinition,
                       DbConnection, MetricSnapshot, Alert, Schedule.
    app.services    -> (inside _process_alerts) send_alert_notification, sends Teams/email messages.
    app.connectors  -> (inside _get_connector) get_connector, which returns an object that can run
                       the real queries against the monitored database.

IMPORTS (packages):
    time       -> time.sleep(1) between stop-checks.
    json       -> turn metric dictionaries into text to store in the database.
    threading  -> each agent runs in its own background thread; Lock/Event keep threads safe.
    datetime   -> timestamps for runs, alerts and "next run" times.
    abc        -> ABC/abstractmethod: BaseAgent is a template that Oracle/MSSQL/Mongo agents fill in.
    typing     -> type hints only (they do not change behaviour).

USED BY:
    main.py (seed_health_checks on startup; stop_agent for every agent on shutdown),
    ui/app_window.py (start_all_enabled_agents in a background thread, 2s after the window opens),
    ui/agent_panel.py (start/stop/restart/get states), ui/database_panel.py (get_genuine_connection_status,
    start/stop), ui/schedule_panel.py (restart_agent / stop_agent when a schedule changes).

TOUCHES:
    READS  table db_connections (name, type, interval, status), schedules, health_check_definitions (count).
    WRITES table health_check_definitions (seed), metric_snapshots (every cycle), alerts (create/bump/auto-clear),
           db_connections.connection_status / last_connected_at, and audit log rows via log_action.
    NETWORK: asks the monitored databases questions (through app.connectors); alerts may trigger Teams/email.
    No environment variables, no files, no widgets.

IF YOU WANT TO CHANGE ...:
    - Add or edit a default health check: edit DEFAULT_CHECKS. NOTE: it is only inserted into an EMPTY table.
    - Change when an alert fires (e.g. CPU > 85): edit the numbers inside the matching _evaluate_thresholds
      method of the right agent class. These limits are written in the code; they do NOT read the
      threshold_value stored in health_check_definitions.
    - Add a new check: add a conn.get_xxx method in app/connectors.py, add it to that agent's `checks`
      list in collect_metrics, and add an `if` block in its _evaluate_thresholds.
    - Add a new database type: write a new BaseAgent subclass and add it to _get_agent_class.
"""
# WHAT: time.sleep(1) - pause between 'should I stop?' checks.
import time
# WHAT: json.dumps turns the metrics dictionary into text for the metric_snapshots table.
import json
# WHAT: threads (one per agent), a Lock to protect shared state and Events to ask a thread to stop.
import threading
# WHAT: current time and 'now + N minutes' for run timestamps and alert times.
from datetime import datetime, timedelta
# WHAT: lets BaseAgent be an abstract template; subclasses MUST provide the @abstractmethod methods.
from abc import ABC, abstractmethod
# WHAT: type hints only (documentation for readers/editors, no effect at run time).
from typing import Callable, Optional, Dict
# WHAT: builds a logger so messages go to the app log file/console.
from app.config import setup_logger
# WHAT: writes an entry to the audit log (who/what happened). Used for alert and agent events.
from app.security import log_action


# ============================================================================
# SECTION: formerly app/health_checks/framework.py
# ============================================================================
# This section: the default health-check catalogue (DEFAULT_CHECKS) and seed_health_checks(), which loads it into the database once.
# WHAT: module-level logger shared by all functions in this file; __name__ makes log lines say 'app.agents'.
logger = setup_logger(__name__)

# WHAT: the built-in health-check catalogue, one list per database type ("mssql", "oracle", "mongodb").
# # Each tuple is: (check name shown to users, check key, description, severity, category, threshold number).
# # READ BY: seed_health_checks() below, which copies these into the table health_check_definitions
# #          (shown on the Health Checks screen).
# # NOTE (observed, not changed): the agents below do NOT read these thresholds; their limits are
# #       hard-coded inside each _evaluate_thresholds method. Some keys here (e.g. "login_failures" for
# #       Oracle) differ from the metric keys the Oracle agent uses ("login_fail").
DEFAULT_CHECKS = {
    "mssql": [
        ("Blocking Chains",       "blocking",        "Sessions blocking other sessions",            "Critical", "Blocking",    0),
        ("Deadlocks",             "deadlocks",        "Deadlock graph events detected",              "Critical", "Concurrency", 0),
        ("Long Running Queries",  "long_queries",     "Queries running longer than 30 minutes",      "Warning",  "Performance", 30),
        ("User Job Failures",     "failed_jobs",      "SQL Agent job failures",                       "High",     "Jobs",        0),
        ("Maintenance Job Failures","maint_jobs",     "Maintenance/backup job failures",              "High",     "Jobs",        0),
        ("Replication Issues",    "replication",      "Replication latency or errors",                "High",     "Replication", 0),
        ("AG Synchronization",    "ag_status",        "Always On AG synchronization health",          "Critical", "Availability",0),
        ("Log File Full",         "log_usage",        "Transaction log usage above 90%",              "Critical", "Storage",     90),
        ("Orphan Users",          "orphan_users",     "Database users without server login",          "Warning",  "Security",    0),
        ("Login Failures",        "login_failures",   "Failed login attempts (error 18456)",          "Warning",  "Security",    5),
        ("Database Corruption",   "dbcc_status",      "DBCC CHECKDB integrity errors",                "Critical", "Integrity",   0),
        ("TempDB Full",           "tempdb",           "TempDB space usage above 85%",                 "Critical", "Storage",     85),
        ("Disk Full",             "disk_space",       "Disk free space below 10%",                    "Critical", "Storage",     10),
        ("CPU/IO Bottlenecks",    "cpu",              "SQL Server CPU usage above 80%",               "High",     "Performance", 80),
        ("Memory Usage High",     "memory",           "Buffer pool memory utilization above 90%",     "High",     "Performance", 90),
        ("Network Connection Failure","network",      "Connection timeouts and failures",             "Warning",  "Network",     0),
        ("Index Fragmentation",   "index_frag",       "Indexes fragmented above 30%",                 "Warning",  "Maintenance", 30),
        ("Outdated Statistics",   "outdated_stats",   "Statistics not updated in 7+ days",            "Warning",  "Maintenance", 7),
        ("DBCC CHECKDB Monitor",  "dbcc_status",      "Scheduled DBCC CHECKDB status",                "Info",     "Integrity",   0),
    ],
    "oracle": [
        ("Blocking Sessions",     "blocking",         "Sessions blocked longer than 5 minutes",       "Critical", "Concurrency", 5),
        ("Deadlocks",             "deadlocks",        "Lock conflicts and deadlock events",           "Critical", "Concurrency", 0),
        ("CPU Alerts",            "cpu",              "Host CPU utilization above 85%",               "High",     "Performance", 85),
        ("SGA/PGA Usage",         "sga_pga",          "Memory usage above configured threshold",      "Warning",  "Memory",      0),
        ("Tablespace Usage",      "tablespace",       "Tablespace usage above 85%",                   "High",     "Storage",     85),
        ("Long Running Queries",  "long_queries",     "Queries running longer than 5 hours",          "Warning",  "Performance", 5),
        ("Data Guard Lag",        "dataguard",        "Apply lag exceeding 5 minutes",                "Critical", "Availability",5),
        ("FRA Issues",            "fra",              "Fast Recovery Area usage above 80%",           "High",     "Storage",     80),
        ("Job Failures",         "failed_jobs",      "DBMS_SCHEDULER job failures",                  "High",     "Jobs",        0),
        ("Login Failures",        "login_failures",   "Failed login / wrong password attempts",       "Warning",  "Security",    5),
        ("DBA Monitoring Alerts", "dba_alerts",       "Entries in dba_outstanding_alerts",            "Warning",  "Monitoring",  0),
    ],
    "mongodb": [
        ("Replication Lag",       "replication",      "Replica set member lag above 60 seconds",      "High",     "Replication", 60),
        ("Slow Queries",          "slow_queries",     "Queries slower than 100ms in profiler",        "Warning",  "Performance", 100),
        ("Connection Usage",      "connections",      "Connection pool usage above 80%",              "High",     "Performance", 80),
        ("Memory Usage",          "memory",           "WiredTiger cache dirty bytes above 20%",       "Warning",  "Memory",      20),
        ("Disk Usage",            "disk",             "Data directory usage above 80%",               "High",     "Storage",     80),
    ]
}


# WHAT: first-run setup. Fills the health_check_definitions table with DEFAULT_CHECKS.
# # INPUTS: none.  RETURNS: nothing.
# # WRITES: table health_check_definitions (one row per default check, all enabled).
# # NOTE: if the table already has ANY rows, it does nothing - so editing DEFAULT_CHECKS later does not
# #       change an existing database.
# # CALLED BY: main.py at startup (right after init_db).
def seed_health_checks():
    # Lazy import (inside the function) avoids circular imports between app modules.
    from app.database import get_session
    from app.database import HealthCheckDefinition

    # Open a short-lived database session; it is closed automatically when the `with` block ends.
    with get_session() as session:
        # Count rows already in health_check_definitions.
        existing_count = session.query(HealthCheckDefinition).count()
        if existing_count > 0:
            return

        # Loop over each database type, then each check tuple, unpacking the 6 values into names.
        for db_type, checks in DEFAULT_CHECKS.items():
            for name, key, desc, severity, category, threshold in checks:
                # Build one new row object (not saved yet) from the tuple values.
                chk = HealthCheckDefinition(
                    db_type=db_type,
                    check_name=name,
                    check_key=key,
                    description=desc,
                    is_enabled=True,
                    severity=severity,
                    threshold_value=float(threshold),
                    category=category
                )
                # Queue the row for saving.
                session.add(chk)
        # Save all queued rows to the SQLite database in one go.
        session.commit()
        logger.info("Health check definitions seeded.")


# ============================================================================
# SECTION: formerly app/agents/base_agent.py
# ============================================================================
# This section: BaseAgent, the common template (loop, snapshots, alerts) that every database-specific agent builds on.


# WHAT: the shared TEMPLATE for all monitoring agents. It owns the loop, the saving of snapshots,
# # the alert logic and the status updates. The database-specific parts (which questions to ask and which
# # limits to use) are left to subclasses: collect_metrics() and _evaluate_thresholds().
# # MAIN METHODS: run_loop, collect_metrics*, _load_db_info, _update_connection_status, _save_snapshot,
# #               _process_alerts, _evaluate_thresholds*, _get_connector.   (* = abstract, subclass fills in)
# # SUBCLASSES: OracleAgent, MSSQLAgent, MongoDBAgent (below).
class BaseAgent(ABC):
    # WHAT: remember which database this agent watches and how often.
    # # INPUTS: db_connection_id = id (primary key) of the row in table db_connections;
    # #         interval_minutes = minutes between checks (later overridden by the database's own setting).
    # # CALLED BY: start_agent() -> _run() inside agent_manager section.
    def __init__(self, db_connection_id: int, interval_minutes: int = 5):
        self.db_connection_id = db_connection_id
        self.interval_minutes = interval_minutes
        # Filled in later by _load_db_info(): the type (oracle/mssql/mongodb) and the display name, used in logs and alerts.
        self._db_type = ""
        self._db_name = ""

    # WHAT: the agent's heartbeat. Repeats forever until stop_event is set: collect metrics -> save snapshot ->
    # #       raise/clear alerts -> update connection status -> sleep.
    # # INPUTS: stop_event = threading.Event; when someone calls .set() on it the loop ends.
    # #         callback   = function(event_name, data) used to report progress ("last_run", "success", "error")
    # #                      to the agent manager so the Agents screen can show it.
    # # RUNS IN: a background thread created by start_agent(); it never runs on the UI thread.
    # # WRITES: metric_snapshots, alerts, db_connections.connection_status (via the helper methods).
    # # CALLED BY: start_agent()._run()
    def run_loop(self, stop_event, callback: Optional[Callable] = None):
        """Main loop — runs collect_metrics() every interval_minutes."""
        # Read the database's name/type/interval from the db_connections table before starting.
        self._load_db_info()
        logger.info(f"Agent started: {self._db_name} ({self._db_type}) every {self.interval_minutes}m")

        # Keep looping until somebody asks this agent to stop.
        while not stop_event.is_set():
            now = datetime.now()
            # Work out when the next cycle will start (only used for display).
            next_run = now + timedelta(minutes=self.interval_minutes)

            # Tell the agent manager when this cycle started and when the next one is due (shown on the Agents screen).
            if callback:
                callback("last_run", {
                    "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "next": next_run.strftime("%Y-%m-%d %H:%M:%S")
                })

            try:
                # One monitoring cycle. Any error in these steps is caught below so the loop keeps going.
                # # collect_metrics = ask the monitored database (subclass code); _save_snapshot = store the answers;
                # # _process_alerts = compare with limits and create/clear alerts.
                metrics = self.collect_metrics()
                self._save_snapshot(metrics)
                self._process_alerts(metrics)
                # Bug fix: this column was only ever written once, when
                # someone clicked "Test" in the connection wizard. The
                # agent could be successfully polling this database every
                # cycle for days and the stored status would still say
                # whatever it said at that first Test click -- which is
                # why dashboards kept showing "Not Connected" for
                # databases that were actually fine. Now every successful
                # poll cycle refreshes it.
                self._update_connection_status("CONNECTED")
                if callback:
                    callback("success", {})
            # A failure in the cycle (e.g. database unreachable): log it, mark the database NOT CONNECTED and report the error.
            except Exception as e:
                logger.error(f"Agent {self._db_name} collect error: {e}", exc_info=True)
                self._update_connection_status("NOT CONNECTED")
                if callback:
                    callback("error", {"message": str(e)[:200]})

            # WHY: sleeping one second at a time (instead of one long sleep) lets Stop take effect within about a second.
            # Sleep until next run, checking stop_event every second
            for _ in range(self.interval_minutes * 60):
                if stop_event.is_set():
                    break
                time.sleep(1)

        logger.info(f"Agent stopped: {self._db_name}")

    @abstractmethod
    # WHAT (abstract): subclasses run their health queries and return {check_key: {"columns":[...], "rows":[...]}}.
    # # CALLED BY: run_loop().
    def collect_metrics(self) -> dict:
        """Collect all health check metrics. Returns dict."""
        pass

    # WHAT: copy name, type and monitoring interval for this agent's database from the DB into the agent.
    # # READS: table db_connections (name, db_type, monitoring_interval_minutes) for id = db_connection_id.
    # # AFFECTS: only the agent object's own fields. CALLED BY: run_loop() once at start.
    def _load_db_info(self):
        from app.database import get_session
        from app.database import DbConnection
        with get_session() as session:
            # SELECT the one db_connections row with this id (or None if it was removed).
            db = session.query(DbConnection).filter_by(id=self.db_connection_id).first()
            if db:
                self._db_name = db.name
                self._db_type = db.db_type
                self.interval_minutes = db.monitoring_interval_minutes or self.interval_minutes

    # WHAT: store "CONNECTED" or "NOT CONNECTED" on the database's row so the Databases screen can show it.
    # # INPUTS: status text. WRITES: db_connections.connection_status (and last_connected_at when CONNECTED),
    # #         only if the value actually changed. Errors are logged, never raised.
    # # CALLED BY: run_loop() after every cycle.
    def _update_connection_status(self, status: str):
        from app.database import get_session
        from app.database import DbConnection
        try:
            with get_session() as session:
                db = session.query(DbConnection).filter_by(id=self.db_connection_id).first()
                # Only write when the status really changed - avoids pointless database writes every cycle.
                if db and db.connection_status != status:
                    db.connection_status = status
                    if status == "CONNECTED":
                        db.last_connected_at = datetime.utcnow()
                    session.commit()
        except Exception as e:
            # A failed status write should never take down the monitoring
            # loop itself -- just log and move on, next cycle will retry.
            logger.warning(f"Could not update connection_status for {self._db_name}: {e}")

    # WHAT: store this cycle's full metrics as one row of JSON text.
    # # WRITES: table metric_snapshots (db_connection_id, snapshot_json, collected_at). Errors are logged only.
    # # CALLED BY: run_loop(). The AI chat / RCA features can later read these snapshots.
    def _save_snapshot(self, metrics: dict):
        from app.database import get_session
        from app.database import MetricSnapshot
        try:
            with get_session() as session:
                snap = MetricSnapshot(
                    db_connection_id=self.db_connection_id,
                    # json.dumps converts the dict to text; default=str turns un-JSON-able values (dates, decimals) into strings.
                    snapshot_json=json.dumps(metrics, default=str),
                    collected_at=datetime.utcnow()
                )
                session.add(snap)
                session.commit()
        except Exception as e:
            logger.error(f"Failed to save snapshot: {e}")

    # WHAT: turn the metrics into alerts: (1) auto-clear old alerts whose problem has gone, (2) bump the counter
    # #       of alerts that are still firing, (3) create new alerts, notify Teams/email and write the audit log.
    # # INPUTS: metrics dict from collect_metrics().
    # # READS/WRITES: table alerts (status, occurrence_count, message, resolved_at, cleared_by ...).
    # # NETWORK: send_alert_notification may post to Teams / send email.
    # # CALLED BY: run_loop(), every cycle.
    def _process_alerts(self, metrics: dict):
        """Evaluate metrics against thresholds, create/bump alerts for
        anything still wrong, and auto-clear alerts for anything that WAS
        wrong last cycle but isn't anymore."""
        # Ask the subclass which limits were crossed; returns a list of alert dictionaries (may be empty).
        alerts = self._evaluate_thresholds(metrics)

        from app.database import get_session
        from app.database import Alert
        # Lazy import: the function that sends the Teams/email notification.
        from app.services import send_alert_notification

        # How often to re-send a notification for a persistent, still-active
        # issue so people aren't spammed every single poll cycle but also
        # aren't left unaware a problem has been going on for hours.
        # Setting: re-send a notification every 10th repeat of the same active alert. Change this number to notify more/less often.
        RENOTIFY_EVERY_N_OCCURRENCES = 10

        # A set of the alert categories firing right now; used to decide which old alerts can be auto-cleared.
        triggered_categories = {a.get("category") for a in alerts}

        with get_session() as session:
            # --- Auto-clear: this is the "next pre-check" mechanism -- if
            # a category that previously had an open alert doesn't show up
            # in this cycle's results at all, the underlying issue is gone,
            # so the alert clears itself instead of sitting Active forever
            # waiting for someone to notice and clear it by hand.
            # Fetch this database's alerts that are still Active or Acknowledged (the .in_ list is an SQL IN (...)).
            open_alerts = session.query(Alert).filter(
                Alert.db_connection_id == self.db_connection_id,
                Alert.status.in_(["Active", "Acknowledged"])
            ).all()
            for open_alert in open_alerts:
                # The problem is gone this cycle -> mark the alert Cleared by the system and write an audit-log entry.
                if open_alert.category not in triggered_categories:
                    open_alert.status = "Cleared"
                    open_alert.resolved_at = datetime.utcnow()
                    open_alert.cleared_by = "System (auto — issue no longer detected)"
                    session.commit()
                    log_action("ALERT_AUTO_CLEARED",
                               f"db={self._db_name} category={open_alert.category} "
                               f"title={open_alert.title} occurrences={open_alert.occurrence_count}")

            # Nothing wrong this cycle: stop here (auto-clear above has already been done).
            if not alerts:
                return

            # Handle each triggered alert dictionary: either bump the existing Active alert or create a new row.
            for alert_data in alerts:
                # De-duplicate: if this exact issue (same db + category) is
                # still Active, this is the *same* alert firing again -- bump
                # its occurrence counter instead of creating a new row. Only
                # a fresh Active alert is created once the previous one has
                # been cleared.
                # Look for the newest Active alert with the same database + category (the 'same issue firing again' check).
                existing = session.query(Alert).filter_by(
                    db_connection_id=self.db_connection_id,
                    category=alert_data.get("category"),
                    status="Active"
                ).order_by(Alert.created_at.desc()).first()

                if existing:
                    existing.occurrence_count = (existing.occurrence_count or 1) + 1
                    existing.last_occurred_at = datetime.utcnow()
                    # Keep the message/metric fresh so the row reflects the
                    # latest reading, not the first one from hours ago.
                    existing.message = alert_data.get("message", existing.message)
                    existing.metric_value = alert_data.get("metric_value", existing.metric_value)
                    session.commit()

                    # `%` is the remainder; remainder 0 means every 10th, 20th ... occurrence -> send a repeat notification.
                    if existing.occurrence_count % RENOTIFY_EVERY_N_OCCURRENCES == 0:
                        try:
                            send_alert_notification(existing, self._db_name,
                                                     repeat_count=existing.occurrence_count)
                        except Exception as e:
                            logger.warning(f"Repeat alert notification failed: {e}")
                    continue

                # No active alert for this issue yet: build a brand-new row in the alerts table from the dictionary (with defaults for missing keys).
                alert = Alert(
                    db_connection_id=self.db_connection_id,
                    severity=alert_data.get("severity", "Warning"),
                    category=alert_data.get("category", "Performance"),
                    title=alert_data.get("title", "Alert"),
                    message=alert_data.get("message", ""),
                    metric_value=alert_data.get("metric_value"),
                    threshold_value=alert_data.get("threshold_value"),
                    extra_data=json.dumps(alert_data.get("extra", {})),
                    created_at=datetime.utcnow(),
                    occurrence_count=1,
                    last_occurred_at=datetime.utcnow()
                )
                session.add(alert)
                session.commit()

                # NOTE: send_alert_notification (app/services.py) decides which channels (Teams, email) are used.
                # Send Teams notification
                try:
                    send_alert_notification(alert, self._db_name)
                except Exception as e:
                    logger.warning(f"Alert notification failed: {e}")

                # Record the new alert in the audit log.
                log_action("ALERT_CREATED",
                           f"db={self._db_name} severity={alert_data['severity']} title={alert_data['title']}")

    @abstractmethod
    # WHAT (abstract): subclasses compare the metrics with their limits and return a list of alert dicts with keys
    # #       severity, category, title, message, metric_value, threshold_value (optional "extra").
    # # CALLED BY: _process_alerts().
    def _evaluate_thresholds(self, metrics: dict) -> list:
        """Return list of alert dicts for triggered thresholds."""
        pass

    # WHAT: get an object that can run queries on this agent's monitored database (Oracle/MSSQL/Mongo specific).
    # # CALLED BY: each subclass's collect_metrics().
    def _get_connector(self):
        from app.connectors import get_connector
        return get_connector(self.db_connection_id)


# ============================================================================
# SECTION: formerly app/agents/oracle_agent.py
# ============================================================================
# This section: OracleAgent - which Oracle checks to run and when to raise alerts.


# WHAT: the agent for Oracle databases. Fills in the two abstract methods: which Oracle checks to run and which limits raise alerts.
class OracleAgent(BaseAgent):

    # WHAT: run every Oracle health check and gather the results.
    # # RETURNS: dict like {"cpu": {"columns": [...], "rows": [[...]]}, "tablespace": {...}} - or {"error": "..."} for a check that failed.
    # # AFFECTS: runs real queries on the monitored Oracle database via the connector. CALLED BY: run_loop().
    def collect_metrics(self) -> dict:
        # Connector = our wrapper for talking to the Oracle database (see app/connectors.py).
        conn = self._get_connector()
        metrics = {}

        # List of (metric key, function that runs the check). `lambda:` wraps a call that needs an argument (e.g. 5 minutes / 5 hours) so it can be called later with no arguments.
        checks = [
            ("blocking",    lambda: conn.get_blocking_sessions(5)),
            ("deadlocks",   conn.get_deadlocks),
            ("cpu",         conn.get_cpu_usage),
            ("sga_pga",     conn.get_sga_pga_usage),
            ("tablespace",  conn.get_tablespace_usage),
            ("long_queries",lambda: conn.get_long_running_queries(5)),
            ("dataguard",   conn.get_dataguard_lag),
            ("fra",         conn.get_fra_usage),
            ("failed_jobs", conn.get_failed_jobs),
            ("login_fail",  conn.get_login_failures),
            ("dba_alerts",  conn.get_dba_alerts),
        ]

        # Run each check one by one; one failing check must not stop the others.
        for key, fn in checks:
            try:
                # Each check returns (column names, list of rows).
                cols, rows = fn()
                # Keep at most the first 100 rows (rows[:100]) and convert each row to a plain list so it can be saved as JSON.
                metrics[key] = {"columns": cols, "rows": [list(r) for r in rows[:100]]}
            except Exception as e:
                # Store a short error text (first 200 chars) instead of data; threshold code below sees no rows and so raises nothing.
                metrics[key] = {"error": str(e)[:200]}

        return metrics

    # WHAT: look at the Oracle metrics and build the list of alerts (limits are hard-coded in the numbers below).
    # # Pattern used for every check: read rows from metrics -> if the condition is met, append an alert dict
    # # -> `except Exception: pass` so a badly-shaped result for one check never breaks the others.
    # # RETURNS: list of alert dicts. CALLED BY: BaseAgent._process_alerts().
    def _evaluate_thresholds(self, metrics: dict) -> list:
        # Start with no alerts; each block below may add one.
        alerts = []

        # Any rows = at least one session blocked more than 5 minutes -> Critical.
        # Blocking sessions
        try:
            rows = metrics.get("blocking", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "Critical",
                    "category": "Blocking Sessions",
                    "title": f"Oracle blocking sessions ({len(rows)} sessions)",
                    "message": f"{len(rows)} session(s) blocked > 5 minutes.",
                    "metric_value": len(rows), "threshold_value": 0
                })
        except Exception:
            pass

        # Any lock-conflict rows -> Critical.
        # Deadlocks
        try:
            rows = metrics.get("deadlocks", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "Critical",
                    "category": "Deadlock",
                    "title": f"Oracle deadlocks detected ({len(rows)} locks)",
                    "message": f"Active lock conflicts detected.",
                    "metric_value": len(rows), "threshold_value": 0
                })
        except Exception:
            pass

        # Reads the host CPU number from the second column; alert if above 85%.
        # CPU > 85%
        try:
            rows = metrics.get("cpu", {}).get("rows", [])
            for r in rows:
                if "Host CPU Utilization" in str(r) or len(r) >= 2:
                    try:
                        val = float(r[1]) if r[1] else 0
                        if val > 85:
                            alerts.append({
                                "severity": "High",
                                "category": "CPU Alert",
                                "title": f"Oracle high CPU usage ({val:.0f}%)",
                                "message": f"Host CPU at {val:.0f}%.",
                                "metric_value": val, "threshold_value": 85
                            })
                        break
                    except Exception:
                        pass
        except Exception:
            pass

        # Finds the 'pct_used' column by name; High above 85%, Critical above 95%.
        # Tablespace > 85%
        try:
            rows = metrics.get("tablespace", {}).get("rows", [])
            cols = metrics.get("tablespace", {}).get("columns", [])
            if rows and cols:
                pct_idx = cols.index("pct_used") if "pct_used" in cols else -1
                name_idx = cols.index("tablespace_name") if "tablespace_name" in cols else 0
                if pct_idx >= 0:
                    for r in rows:
                        try:
                            pct = float(r[pct_idx])
                            if pct > 85:
                                alerts.append({
                                    "severity": "Critical" if pct > 95 else "High",
                                    "category": "Tablespace Usage",
                                    "title": f"Tablespace {r[name_idx]} at {pct:.1f}%",
                                    "message": f"Tablespace {r[name_idx]} is {pct:.1f}% full.",
                                    "metric_value": pct, "threshold_value": 85
                                })
                        except Exception:
                            pass
        except Exception:
            pass

        # One alert summarising all long queries, showing the longest in hours.
        # Long queries > 5 hours
        try:
            rows = metrics.get("long_queries", {}).get("rows", [])
            if rows:
                cols = metrics.get("long_queries", {}).get("columns", [])
                hrs_idx = cols.index("elapsed_hours") if "elapsed_hours" in cols else 4
                max_hrs = max((float(r[hrs_idx]) for r in rows if r[hrs_idx]), default=0)
                alerts.append({
                    "severity": "Warning",
                    "category": "Long Running Query",
                    "title": f"Long Oracle queries ({len(rows)} queries, max {max_hrs:.1f}h)",
                    "message": f"{len(rows)} query/queries running > 5 hours.",
                    "metric_value": max_hrs, "threshold_value": 5
                })
        except Exception:
            pass

        # Parses the 'apply lag' value (HH:MM:SS text) into minutes; Critical if more than 5.
        # Data Guard lag > 5 min
        try:
            rows = metrics.get("dataguard", {}).get("rows", [])
            for r in rows:
                if "apply lag" in str(r[0]).lower():
                    lag_str = str(r[1])
                    # Parse HH:MM:SS
                    parts = lag_str.split(":")
                    if len(parts) == 3:
                        total_min = int(parts[0]) * 60 + int(parts[1])
                        if total_min > 5:
                            alerts.append({
                                "severity": "Critical",
                                "category": "Data Guard Lag",
                                "title": f"Data Guard apply lag: {lag_str}",
                                "message": f"Data Guard apply lag exceeds 5 minutes: {lag_str}",
                                "metric_value": total_min, "threshold_value": 5
                            })
        except Exception:
            pass

        # Fast Recovery Area (backup/archive space) usage; High above 80%, Critical above 90%.
        # FRA > 80%
        try:
            rows = metrics.get("fra", {}).get("rows", [])
            if rows:
                cols = metrics.get("fra", {}).get("columns", [])
                pct_idx = cols.index("pct_used") if "pct_used" in cols else 3
                pct = float(rows[0][pct_idx]) if rows[0][pct_idx] else 0
                if pct > 80:
                    alerts.append({
                        "severity": "Critical" if pct > 90 else "High",
                        "category": "FRA Issues",
                        "title": f"Fast Recovery Area at {pct:.1f}%",
                        "message": f"FRA is {pct:.1f}% full. Risk of database suspension.",
                        "metric_value": pct, "threshold_value": 80
                    })
        except Exception:
            pass

        # Any failed DBMS_SCHEDULER jobs -> High.
        # Failed jobs
        try:
            rows = metrics.get("failed_jobs", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "High",
                    "category": "Job Failure",
                    "title": f"Oracle scheduler job failures ({len(rows)} jobs)",
                    "message": f"{len(rows)} DBMS_SCHEDULER job(s) failed in last 24h.",
                    "metric_value": len(rows), "threshold_value": 0
                })
        except Exception:
            pass

        # More than 5 failed logins in the audit trail -> Warning.
        # Login failures
        try:
            rows = metrics.get("login_fail", {}).get("rows", [])
            if len(rows) > 5:
                alerts.append({
                    "severity": "Warning",
                    "category": "Login Failures",
                    "title": f"Multiple Oracle login failures ({len(rows)} attempts)",
                    "message": f"{len(rows)} failed login attempts detected in audit trail.",
                    "metric_value": len(rows), "threshold_value": 5
                })
        except Exception:
            pass

        # Any entries in Oracle's dba_outstanding_alerts -> Warning.
        # DBA outstanding alerts
        try:
            rows = metrics.get("dba_alerts", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "Warning",
                    "category": "DBA Monitoring Alert",
                    "title": f"DBA outstanding alerts ({len(rows)} alerts)",
                    "message": f"{len(rows)} alert(s) in dba_outstanding_alerts.",
                    "metric_value": len(rows), "threshold_value": 0
                })
        except Exception:
            pass

        return alerts


# ============================================================================
# SECTION: formerly app/agents/mssql_agent.py
# ============================================================================
# This section: MSSQLAgent - SQL Server checks and alert limits.


# WHAT: the agent for Microsoft SQL Server databases (same structure as OracleAgent, different checks and limits).
class MSSQLAgent(BaseAgent):

    # WHAT: run every SQL Server health check (blocking, deadlocks, jobs, AG, disk, CPU, memory, indexes ...).
    # # RETURNS: dict of {check_key: {"columns", "rows"}} or {"error"}. AFFECTS: runs queries on the monitored server.
    # # CALLED BY: BaseAgent.run_loop().
    def collect_metrics(self) -> dict:
        # Connector = our wrapper for the SQL Server connection (app/connectors.py).
        conn = self._get_connector()
        metrics = {}

        # (metric key, check function) pairs; the lambda passes 30 minutes to the long-query check.
        checks = [
            ("blocking",         conn.get_blocking_chains),
            ("deadlocks",        conn.get_deadlocks),
            ("long_queries",     lambda: conn.get_long_running_queries(30)),
            ("failed_jobs",      conn.get_failed_jobs),
            ("replication",      conn.get_replication_status),
            ("ag_status",        conn.get_ag_status),
            ("log_usage",        conn.get_log_file_usage),
            ("orphan_users",     conn.get_orphan_users),
            ("login_failures",   conn.get_login_failures),
            ("tempdb",           conn.get_tempdb_usage),
            ("disk_space",       conn.get_disk_space),
            ("cpu",              conn.get_cpu_usage),
            ("memory",           conn.get_memory_usage),
            ("index_frag",       conn.get_index_fragmentation),
            ("outdated_stats",   conn.get_outdated_statistics),
            ("dbcc_status",      conn.get_dbcc_checkdb_status),
            ("wait_stats",       conn.get_wait_stats),
            ("page_life",        conn.get_page_life_expectancy),
        ]

        # Same loop as the Oracle agent: run each check, keep up to 100 rows, or store an error text.
        for key, fn in checks:
            try:
                cols, rows = fn()
                metrics[key] = {"columns": cols, "rows": [list(r) for r in rows[:100]]}
            except Exception as e:
                metrics[key] = {"error": str(e)[:200]}

        return metrics

    # WHAT: turn SQL Server metrics into alerts using limits written directly in the code below.
    # # NOTE: wait_stats is collected but no alert is made from it; tempdb and disk_space are collected too
    # #       but have no alert block here (observed, not changed).
    # # RETURNS: list of alert dicts. CALLED BY: BaseAgent._process_alerts().
    def _evaluate_thresholds(self, metrics: dict) -> list:
        # Start with no alerts.
        alerts = []

        # Any blocked sessions -> Critical; the first row's first column is shown as the blocking session.
        # Blocking chains
        try:
            rows = metrics.get("blocking", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "Critical",
                    "category": "Blocking",
                    "title": f"Blocking chains detected ({len(rows)} sessions)",
                    "message": f"{len(rows)} session(s) are being blocked. "
                               f"Blocking session: {rows[0][0] if rows[0] else 'Unknown'}",
                    "metric_value": len(rows),
                    "threshold_value": 0,
                    "extra": {"rows": rows[:5]}
                })
        except Exception:
            pass

        # Any deadlock events -> Critical.
        # Deadlocks
        try:
            rows = metrics.get("deadlocks", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "Critical",
                    "category": "Deadlock",
                    "title": f"Deadlocks detected ({len(rows)} events)",
                    "message": f"{len(rows)} deadlock event(s) found in system health session.",
                    "metric_value": len(rows),
                    "threshold_value": 0
                })
        except Exception:
            pass

        # Any rows -> Warning; r[2] is the elapsed minutes column.
        # Long running queries (>30min)
        try:
            rows = metrics.get("long_queries", {}).get("rows", [])
            if rows:
                max_elapsed = max((r[2] for r in rows if r[2]), default=0)
                alerts.append({
                    "severity": "Warning",
                    "category": "Long Running Query",
                    "title": f"Long running queries ({len(rows)} queries, max {max_elapsed}min)",
                    "message": f"{len(rows)} query/queries running > 30 minutes.",
                    "metric_value": max_elapsed,
                    "threshold_value": 30
                })
        except Exception:
            pass

        # SQL Agent job failures in the last 24 hours -> High.
        # Failed jobs
        try:
            rows = metrics.get("failed_jobs", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "High",
                    "category": "Job Failure",
                    "title": f"SQL Agent job failures ({len(rows)} failed)",
                    "message": f"{len(rows)} SQL Agent job(s) failed in last 24 hours.",
                    "metric_value": len(rows),
                    "threshold_value": 0
                })
        except Exception:
            pass

        # Always On Availability Group: alert for each replica whose sync health is not HEALTHY -> Critical.
        # AG issues
        try:
            rows = metrics.get("ag_status", {}).get("rows", [])
            if rows:
                cols = metrics.get("ag_status", {}).get("columns", [])
                sync_idx = cols.index("synchronization_health_desc") if "synchronization_health_desc" in cols else -1
                if sync_idx >= 0:
                    unhealthy = [r for r in rows if r[sync_idx] != "HEALTHY"]
                    if unhealthy:
                        alerts.append({
                            "severity": "Critical",
                            "category": "AG Synchronization",
                            "title": f"Always On AG synchronization issue ({len(unhealthy)} replicas)",
                            "message": f"{len(unhealthy)} AG replica(s) not in HEALTHY state.",
                            "metric_value": len(unhealthy),
                            "threshold_value": 0
                        })
        except Exception:
            pass

        # If the value is 0-1 it is treated as a fraction and multiplied by 100; above 90% -> Critical per database.
        # Log file usage > 90%
        try:
            rows = metrics.get("log_usage", {}).get("rows", [])
            cols = metrics.get("log_usage", {}).get("columns", [])
            if rows and cols and "pct_used" in cols:
                pct_idx = cols.index("pct_used")
                name_idx = cols.index("db_name") if "db_name" in cols else 0
                for r in rows:
                    try:
                        pct = float(r[pct_idx]) * 100 if float(r[pct_idx]) <= 1 else float(r[pct_idx])
                        if pct > 90:
                            alerts.append({
                                "severity": "Critical",
                                "category": "Log File Full",
                                "title": f"Log file critical: {r[name_idx]} ({pct:.1f}% used)",
                                "message": f"Transaction log for {r[name_idx]} is {pct:.1f}% full.",
                                "metric_value": pct,
                                "threshold_value": 90
                            })
                    except Exception:
                        pass
        except Exception:
            pass

        # Database users with no server login; lists up to 5 names -> Warning.
        # Orphan users
        try:
            rows = metrics.get("orphan_users", {}).get("rows", [])
            if rows:
                users = ", ".join(str(r[0]) for r in rows[:5])
                alerts.append({
                    "severity": "Warning",
                    "category": "Orphan Users",
                    "title": f"Orphan users detected ({len(rows)} users)",
                    "message": f"Orphan users without server login: {users}",
                    "metric_value": len(rows),
                    "threshold_value": 0
                })
        except Exception:
            pass

        # SQL Server process CPU from the first row; above 80% -> High.
        # CPU > 80%
        try:
            rows = metrics.get("cpu", {}).get("rows", [])
            if rows and rows[0]:
                sql_cpu = float(rows[0][0]) if rows[0][0] else 0
                if sql_cpu > 80:
                    alerts.append({
                        "severity": "High",
                        "category": "CPU Bottleneck",
                        "title": f"High SQL Server CPU usage ({sql_cpu:.0f}%)",
                        "message": f"SQL Server process CPU at {sql_cpu:.0f}%.",
                        "metric_value": sql_cpu,
                        "threshold_value": 80
                    })
        except Exception:
            pass

        # Memory utilisation percent from the third column; above 90% -> High.
        # Memory pressure
        try:
            rows = metrics.get("memory", {}).get("rows", [])
            if rows and rows[0]:
                mem_pct = float(rows[0][2]) if rows[0][2] else 0
                if mem_pct > 90:
                    alerts.append({
                        "severity": "High",
                        "category": "Memory Usage High",
                        "title": f"High SQL Server memory usage ({mem_pct:.0f}%)",
                        "message": f"SQL Server memory utilization at {mem_pct:.0f}%.",
                        "metric_value": mem_pct,
                        "threshold_value": 90
                    })
        except Exception:
            pass

        # One alert with the worst fragmentation percent -> Warning.
        # Index fragmentation > 30%
        try:
            rows = metrics.get("index_frag", {}).get("rows", [])
            if rows:
                max_frag = max((float(r[3]) for r in rows if r[3]), default=0)
                alerts.append({
                    "severity": "Warning",
                    "category": "Index Fragmentation",
                    "title": f"High index fragmentation ({len(rows)} indexes, max {max_frag:.0f}%)",
                    "message": f"{len(rows)} index(es) with fragmentation > 30%.",
                    "metric_value": max_frag,
                    "threshold_value": 30
                })
        except Exception:
            pass

        # Tables with statistics older than 7 days -> Warning.
        # Outdated statistics
        try:
            rows = metrics.get("outdated_stats", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "Warning",
                    "category": "Outdated Statistics",
                    "title": f"Outdated statistics ({len(rows)} tables)",
                    "message": f"{len(rows)} table(s) with statistics older than 7 days.",
                    "metric_value": len(rows),
                    "threshold_value": 0
                })
        except Exception:
            pass

        # PLE is how long data stays in memory; under 300 seconds suggests memory pressure -> Warning.
        # Page Life Expectancy < 300
        try:
            rows = metrics.get("page_life", {}).get("rows", [])
            if rows and rows[0]:
                ple = float(rows[0][2]) if rows[0][2] else 9999
                if ple < 300:
                    alerts.append({
                        "severity": "Warning",
                        "category": "Memory Pressure",
                        "title": f"Low Page Life Expectancy ({ple:.0f} sec)",
                        "message": f"PLE is {ple:.0f} seconds (threshold: 300). Memory pressure suspected.",
                        "metric_value": ple,
                        "threshold_value": 300
                    })
        except Exception:
            pass

        return alerts


# ============================================================================
# SECTION: formerly app/agents/mongodb_agent.py
# ============================================================================
# This section: MongoDBAgent - MongoDB checks and alert limits.


# WHAT: the agent for MongoDB (replication, slow queries, connections, cache memory, disk).
class MongoDBAgent(BaseAgent):

    # WHAT: run the five MongoDB checks and gather results (same shape as the other agents).
    # # CALLED BY: BaseAgent.run_loop(). AFFECTS: runs commands on the monitored MongoDB server.
    def collect_metrics(self) -> dict:
        conn = self._get_connector()
        metrics = {}
        checks = [
            ("replication",  conn.get_replication_status),
            ("slow_queries", conn.get_slow_queries),
            ("connections",  conn.get_connection_stats),
            ("memory",       conn.get_memory_stats),
            ("disk",         conn.get_disk_stats),
        ]
        for key, fn in checks:
            try:
                cols, rows = fn()
                metrics[key] = {"columns": cols, "rows": [list(r) for r in rows[:100]]}
            except Exception as e:
                metrics[key] = {"error": str(e)[:200]}
        return metrics

    # WHAT: turn MongoDB metrics into alerts using limits written in the code below. RETURNS: list of alert dicts.
    # # NOTE: the 'disk' metric is collected but no alert is created from it (observed, not changed).
    # # CALLED BY: BaseAgent._process_alerts().
    def _evaluate_thresholds(self, metrics: dict) -> list:
        # Start with no alerts.
        alerts = []

        # Per replica-set member: lag over 60 s -> High, over 300 s -> Critical.
        # Replication lag
        try:
            rows = metrics.get("replication", {}).get("rows", [])
            cols = metrics.get("replication", {}).get("columns", [])
            if rows and cols and "lag_seconds" in cols:
                lag_idx = cols.index("lag_seconds")
                for r in rows:
                    lag = float(r[lag_idx]) if r[lag_idx] else 0
                    if lag > 60:
                        alerts.append({
                            "severity": "Critical" if lag > 300 else "High",
                            "category": "Replication Lag",
                            "title": f"MongoDB replication lag: {lag:.0f}s ({r[0]})",
                            "message": f"Replica {r[0]} is {lag:.0f} seconds behind primary.",
                            "metric_value": lag, "threshold_value": 60
                        })
        except Exception:
            pass

        # Any slow queries found in the profiler -> Warning.
        # Slow queries
        try:
            rows = metrics.get("slow_queries", {}).get("rows", [])
            if rows:
                alerts.append({
                    "severity": "Warning",
                    "category": "Slow Queries",
                    "title": f"MongoDB slow queries ({len(rows)} queries > 100ms)",
                    "message": f"{len(rows)} slow query/queries detected in profiler.",
                    "metric_value": len(rows), "threshold_value": 0
                })
        except Exception:
            pass

        # Connection pool usage percent above 80 -> High.
        # Connections > 80%
        try:
            rows = metrics.get("connections", {}).get("rows", [])
            cols = metrics.get("connections", {}).get("columns", [])
            if rows and "pct_used" in cols:
                pct_idx = cols.index("pct_used")
                pct = float(rows[0][pct_idx])
                if pct > 80:
                    alerts.append({
                        "severity": "High",
                        "category": "Connection Usage",
                        "title": f"MongoDB connection usage at {pct:.1f}%",
                        "message": f"MongoDB connections at {pct:.1f}% of maximum.",
                        "metric_value": pct, "threshold_value": 80
                    })
        except Exception:
            pass

        # Dirty cache as a percent of used cache; above 20% -> Warning.
        # Memory pressure (WiredTiger cache)
        try:
            rows = metrics.get("memory", {}).get("rows", [])
            cols = metrics.get("memory", {}).get("columns", [])
            if rows and cols and "wt_cache_dirty_mb" in cols:
                dirty_idx = cols.index("wt_cache_dirty_mb")
                used_idx = cols.index("wt_cache_used_mb") if "wt_cache_used_mb" in cols else -1
                dirty = float(rows[0][dirty_idx]) if rows[0][dirty_idx] else 0
                used = float(rows[0][used_idx]) if used_idx >= 0 and rows[0][used_idx] else 1
                dirty_pct = (dirty / used * 100) if used > 0 else 0
                if dirty_pct > 20:
                    alerts.append({
                        "severity": "Warning",
                        "category": "Memory Usage",
                        "title": f"MongoDB WiredTiger cache pressure ({dirty_pct:.0f}% dirty)",
                        "message": f"WiredTiger dirty cache at {dirty_pct:.0f}% — potential I/O pressure.",
                        "metric_value": dirty_pct, "threshold_value": 20
                    })
        except Exception:
            pass

        return alerts


# ============================================================================
# SECTION: formerly app/agents/agent_manager.py
# ============================================================================
# This section: the agent manager - start/stop/restart agents in threads, keep their live status in memory,
# and work out the connection label shown on screens.

# WHAT: the manager keeps one dictionary entry per monitored database id describing its running agent.
# # READ/WRITTEN BY: every function in this section, from many threads at once.
# State per db_id: {status, last_run, next_run, error_log[], thread, stop_event}
# The shared in-memory registry (lost when the app closes; it is NOT stored in the database).
_agents: Dict[int, dict] = {}
# A lock: `with _lock:` lets only one thread touch _agents at a time, so data is never half-updated.
_lock = threading.Lock()


# WHAT: choose the agent class for a database type. INPUTS: "mssql"/"oracle"/"mongodb" (any letter case).
# # RETURNS: the class (not an instance). RAISES ValueError for unknown types. To support a new type, add a branch here.
# # CALLED BY: start_agent().
def _get_agent_class(db_type: str):
    db_type = db_type.lower()
    if db_type == "mssql":
        return MSSQLAgent
    elif db_type == "oracle":
        return OracleAgent
    elif db_type == "mongodb":
        return MongoDBAgent
    raise ValueError(f"No agent for db_type: {db_type}")


# WHAT: start the background monitoring thread for one database.
# # INPUTS: id of the db_connections row. RETURNS: (success True/False, message text).
# # READS: db_connections (active row: name, type, interval). WRITES: registry entry, audit log "AGENT_STARTED".
# # CALLED BY: Agents screen Start buttons, Databases screen, schedules (via restart_agent), start_all_enabled_agents().
def start_agent(db_connection_id: int) -> tuple:
    """Start monitoring agent for a DB. Returns (success, message)."""
    from app.database import get_session
    from app.database import DbConnection

    with get_session() as session:
        # Find the database row (ignoring ones that were 'deleted' = is_active False).
        db = session.query(DbConnection).filter_by(id=db_connection_id, is_active=True).first()
        if not db:
            return False, "Database not found."
        # Copy plain values out while the session is open (the db object cannot be used after the `with` ends).
        db_type = db.db_type
        db_name = db.name
        interval = db.monitoring_interval_minutes or 5

    with _lock:
        # Refuse to start a second agent if one is already Running for this database.
        existing = _agents.get(db_connection_id, {})
        if existing.get("status") == "Running":
            return False, "Agent already running."

    try:
        # Pick the right class and create the stop flag (Event) that stop_agent() will set.
        AgentClass = _get_agent_class(db_type)
        stop_event = threading.Event()

        # The function the new thread will execute (a nested function can see the variables above). It builds the agent, marks it Running and runs the loop; if the loop crashes it records the error and marks Failed.
        def _run():
            agent = AgentClass(db_connection_id, interval_minutes=interval)
            _set_status(db_connection_id, "Running")
            try:
                agent.run_loop(stop_event, _status_callback(db_connection_id))
            except Exception as e:
                logger.error(f"Agent {db_connection_id} crashed: {e}")
                _append_error(db_connection_id, str(e))
                _set_status(db_connection_id, "Failed")

        # Create the thread. daemon=True means it will not keep the app open when the window closes.
        t = threading.Thread(target=_run, daemon=True, name=f"agent-{db_connection_id}")
        with _lock:
            # Register the agent's state (status starts as 'Connecting') before the thread starts.
            _agents[db_connection_id] = {
                "status": "Connecting",
                "db_name": db_name,
                "db_type": db_type,
                "last_run": None,
                "next_run": None,
                "error_log": [],
                "last_poll_ok": None,  # None=never polled yet, True/False=outcome of the most recent cycle
                "thread": t,
                "stop_event": stop_event
            }
        # Actually start the thread; _run() now runs in the background.
        t.start()
        log_action("AGENT_STARTED", f"db_id={db_connection_id} db={db_name}")
        return True, f"Agent started for {db_name}."
    except Exception as e:
        return False, str(e)


# WHAT: ask a running agent to stop. INPUTS: db id. RETURNS: (success, message).
# # AFFECTS: sets the agent's stop_event (the loop ends within ~1 second) and marks status 'Stopped'; audit log "AGENT_STOPPED".
# # CALLED BY: Agents/Databases/Schedules screens and main.py at shutdown.
def stop_agent(db_connection_id: int) -> tuple:
    with _lock:
        state = _agents.get(db_connection_id)
        if not state:
            return False, "Agent not running."
        # Raise the stop flag the agent loop checks every second.
        state["stop_event"].set()
        state["status"] = "Stopped"

    log_action("AGENT_STOPPED", f"db_id={db_connection_id}")
    return True, "Agent stopped."


# WHAT: stop then start again (used after changing a database's schedule/interval so the new settings apply).
# # RETURNS: result of start_agent(). CALLED BY: Agents and Schedules screens.
# # NOTE (observed, not changed): `import time` inside is redundant (time is already imported at the top).
def restart_agent(db_connection_id: int) -> tuple:
    stop_agent(db_connection_id)
    import time
    # Short pause to let the old thread notice the stop flag.
    time.sleep(1)
    return start_agent(db_connection_id)


# WHAT: return a copy of every agent's state (status, db name/type, last/next run, last 10 errors, last_poll_ok).
# # RETURNS: {db_id: {...}}. Copies are returned so screens cannot accidentally change the registry.
# # CALLED BY: Agents screen, Databases screen, main.py (to stop all agents on exit).
def get_all_agent_states() -> Dict[int, dict]:
    with _lock:
        return {k: {
            "status": v["status"],
            "db_name": v.get("db_name", ""),
            "db_type": v.get("db_type", ""),
            "last_run": v.get("last_run"),
            "next_run": v.get("next_run"),
            "error_log": v.get("error_log", [])[-10:],
            "last_poll_ok": v.get("last_poll_ok"),
        } for k, v in _agents.items()}


# WHAT: same as get_all_agent_states but for one database. RETURNS: a dict, or None if no agent was ever started for it.
# # CALLED BY: get_genuine_connection_status() and the Agents screen.
def get_agent_state(db_connection_id: int) -> Optional[dict]:
    with _lock:
        s = _agents.get(db_connection_id)
        if not s:
            return None
        return {
            "status": s["status"],
            "db_name": s.get("db_name", ""),
            "last_run": s.get("last_run"),
            "next_run": s.get("next_run"),
            "error_log": s.get("error_log", [])[-10:],
            "last_poll_ok": s.get("last_poll_ok"),
        }


# WHAT: safely change the status text (Running/Connecting/Stopped/Failed) of one agent. CALLED BY: start_agent()._run().
def _set_status(db_id: int, status: str):
    with _lock:
        if db_id in _agents:
            _agents[db_id]["status"] = status


# WHAT: add a time-stamped error line to an agent's error_log and keep only the newest 50. CALLED BY: _run() and the status callback.
def _append_error(db_id: int, msg: str):
    with _lock:
        if db_id in _agents:
            log = _agents[db_id].setdefault("error_log", [])
            log.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
            if len(log) > 50:
                _agents[db_id]["error_log"] = log[-50:]


# WHAT: build the callback function handed to BaseAgent.run_loop. The agent calls it with
# #       "last_run", "error", "success" or "status" events and this updates the registry for that db id.
# # RETURNS: the inner function `callback`. This is how the Agents screen learns what the thread is doing.
def _status_callback(db_id: int):
    def callback(event: str, data: dict = None):
        with _lock:
            if db_id not in _agents:
                return
            if event == "last_run":
                _agents[db_id]["last_run"] = data.get("time")
                _agents[db_id]["next_run"] = data.get("next")
            elif event == "error":
                _append_error(db_id, data.get("message", ""))
                _agents[db_id]["last_poll_ok"] = False
            elif event == "success":
                _agents[db_id]["last_poll_ok"] = True
            elif event == "status":
                _agents[db_id]["status"] = data.get("status", "Running")
    return callback


# WHAT: decide what connection label to SHOW for a database (see the detailed explanation below).
# # INPUTS: db id and the stored db_connections.connection_status text (currently ignored in the logic).
# # RETURNS: (label, True/False/None) = CONNECTED/True, DEGRADED/None, CONNECTING/None, NOT CONNECTED/False.
# # CALLED BY: Databases screen (status column and the Total/Connected/Not Connected cards).
def get_genuine_connection_status(db_id: int, stored_status: str) -> tuple:
    """Return (label, is_connected_bool_or_None) using live agent evidence
    instead of trusting the (possibly stale) db_connections.connection_status
    column. A DB can sit at 'CONNECTED' in the database from the last time
    someone clicked 'Test' days ago even though the agent has been failing
    every cycle since — this reconciles the two so the UI shows what's
    actually true right now.

    Bug fix (v4.1): this used to look at error_log, which is a rolling log
    of the last 50 errors across the agent's *entire lifetime* -- so a
    database that hit one transient error hours ago and has been polling
    successfully every cycle since would get stuck showing "DEGRADED"
    forever. Genuine now means "what happened on the most recent poll",
    tracked separately as last_poll_ok, not "has this ever failed once".

    UX fix (v4.1.3): a stopped agent used to report
    "UNVERIFIED (last known: CONNECTED)", which (a) got truncated mid-word
    in narrow table columns and looked broken, and (b) was confusing --
    people expected a simple "stopped = not connected right now" instead
    of a hedge about stale history. A database with no agent actively
    verifying it right now is reported as NOT CONNECTED regardless of
    what an old manual "Test" click once said, which is the more honest
    reading of "genuine".
    """
    # Ask the manager what the live agent is doing right now.
    state = get_agent_state(db_id)
    if state:
        status = state.get("status")
        if status == "Running":
            last_ok = state.get("last_poll_ok")
            if last_ok is False:
                return "DEGRADED", None
            if last_ok is True:
                return "CONNECTED", True
            return "CONNECTING", None
        if status == "Connecting":
            return "CONNECTING", None
        # Stopped or Failed: nothing is actively verifying this database
        # right now, so don't claim a connection state we can't back up.
        return "NOT CONNECTED", False
    # No agent has ever run for this database in this session (e.g. app
    # just started and agents haven't been started yet). Same honesty
    # rule applies: nothing is actively verifying it right now.
    return "NOT CONNECTED", False


# WHAT: at app start, start an agent for every database that has an enabled schedule.
# # READS: table schedules (is_enabled=True) -> their db_connection_id. AFFECTS: starts one thread per database.
# # CALLED BY: ui/app_window.py (_start_agents), inside a background thread ~2 seconds after startup.
# # NOTE (observed, not changed): the docstring says "all active DBs" but the code only starts databases that
# #       have an enabled Schedule row; DbConnection is imported but unused.
def start_all_enabled_agents():
    """Called on app startup — start agents for all active DBs."""
    from app.database import get_session
    from app.database import DbConnection
    from app.database import Schedule

    with get_session() as session:
        # All schedule rows that are switched on.
        schedules = session.query(Schedule).filter_by(is_enabled=True).all()
        db_ids = [s.db_connection_id for s in schedules]

    # Start each one; one failure is logged and does not stop the rest.
    for db_id in db_ids:
        try:
            start_agent(db_id)
        except Exception as e:
            logger.error(f"Failed to auto-start agent {db_id}: {e}")
