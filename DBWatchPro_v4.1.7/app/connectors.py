"""app/connectors.py

PURPOSE:
    Talks to the databases that DBWatch Pro monitors (Oracle, SQL Server, MongoDB).
    Each database type has a "connector" class that knows how to connect, check that
    the connection is alive (ping), run a query, and run ready-made health-check
    queries (blocking sessions, tablespace usage, wait stats ...). The bottom of the
    file keeps a small "pool" (a dictionary) so a connection is reused instead of
    reopened every time, and offers test_connection() for the add-database wizard.

WHERE IT FITS:
    Backend layer. The user never sees this file directly, but it powers: the
    "Test Connection" button in the Databases screen, the monitoring agents that
    poll each database, and the AI DBA Chat / RCA reports that run queries.

IMPORTS (our files):
    - app.config  : setup_logger (log file writer); decrypt_password (used lazily
                    in _create_connector to decrypt the saved DB password).
    - app.database: get_session, DbConnection (lazy import) to read saved connections.
    - app.security: execute_action, MongoActionError (lazy import) for safe,
                    whitelisted MongoDB actions.

IMPORTS (packages):
    - threading : a Lock so several threads do not corrupt the connection pool.
    - abc       : ABC/abstractmethod, to define BaseConnector as a "template" class.
    - typing    : type hints only (documentation for humans/editors, no behaviour).
    - oracledb  : Oracle driver (imported lazily inside OracleConnector.connect).
    - pyodbc    : SQL Server ODBC driver (lazy import in MSSQLConnector).
    - pymongo   : MongoDB driver (lazy import in MongoDBConnector).

USED BY:
    main.py (release_all on shutdown), ui/database_panel.py (test_connection),
    app/agents.py (get_connector), app/ai.py (get_connector).

TOUCHES:
    READS table db_connections (via DbConnection) to build connection settings.
    NETWORK: opens connections to the monitored Oracle / SQL Server / MongoDB servers.
    No files written except log lines through the logger. No environment variables.

IF YOU WANT TO CHANGE ...:
    - Add a new database type: write a new XxxConnector(BaseConnector) class and add
      it to BOTH the if/elif chain in _create_connector() and in test_connection().
    - Add a new health-check query: add a get_xxx() method to the connector class
      (the agents in app/agents.py call these by name).
    - Change connection timeouts: Oracle tcp_connect_timeout / call_timeout,
      MSSQL timeout=10, MongoDB serverSelectionTimeoutMS.
    - Change friendly error text: the _friendly_*_error() functions.
"""
# threading: gives us threading.Lock to protect the shared connection pool (see _pool/_lock at the bottom).
import threading
# ABC/abstractmethod: let BaseConnector declare methods that every child class MUST implement.
from abc import ABC, abstractmethod
# Type hints only (e.g. Tuple[bool, str] = a pair of a True/False and a text). They do not change behaviour.
from typing import Tuple, List, Any, Optional, Dict
# setup_logger: builds the logger that writes errors to the application log file.
from app.config import setup_logger


# ============================================================================
# SECTION: formerly app/connectors/base.py
# ============================================================================
# WHAT: the common "template" every database connector must follow. It cannot be used directly;
#       OracleConnector, MSSQLConnector and MongoDBConnector inherit from it.
# Main methods: connect, disconnect, ping, execute_query, is_connected (property).
# STATE: self.config = dict of host/port/database/username/password/additional_params;
#        self._connected = True/False flag of the last known connection state.
class BaseConnector(ABC):
    # WHAT: stores the connection settings and marks the connector as not connected yet.
    # INPUTS: config - dict built in _create_connector() / test_connection(). CALLED BY: child classes via super().__init__.
    def __init__(self, config: dict):
        self.config = config
        self._connected = False

    @abstractmethod
    # Abstract: child classes open the real connection. RETURNS (True/False, message to show the user).
    def connect(self) -> Tuple[bool, str]:
        """Returns (success, message)."""
        pass

    @abstractmethod
    # Abstract: child classes close the connection and reset state.
    def disconnect(self):
        pass

    @abstractmethod
    # Abstract: child classes run a cheap check; RETURNS True if the connection is still alive.
    def ping(self) -> bool:
        pass

    @abstractmethod
    # Abstract: run a query, RETURN (column_names, rows). `timeout` is in seconds.
    def execute_query(self, sql: str, timeout: int = 10) -> Tuple[List[str], List[tuple]]:
        """Returns (columns, rows)."""
        pass

    # @property lets callers write connector.is_connected (no brackets) as if it were a plain variable.
    @property
    def is_connected(self) -> bool:
        return self._connected


# ============================================================================
# SECTION: formerly app/connectors/oracle.py
# ============================================================================
# Module logger: used by every connector below to log connect errors to the log file.
logger = setup_logger(__name__)


# WHAT: turns a raw Oracle error (ORA-xxxxx codes) into a plain-English hint for the user.
# INPUTS: err - the exception caught. RETURNS: short message text (shown in the Test Connection result / logs).
# CALLED BY: OracleConnector.connect(). To support another ORA code, add another `if` here.
def _friendly_oracle_error(err: Exception) -> str:
    msg = str(err)
    if "ORA-01017" in msg:
        return "ORA-01017: Invalid username/password — login denied."
    if "ORA-12541" in msg:
        return "ORA-12541: No listener at specified host/port — check hostname and port."
    if "ORA-12514" in msg:
        return "ORA-12514: Listener does not know service — check service name/SID."
    if "ORA-12170" in msg or "ORA-12535" in msg:
        return "ORA-12170/12535: Connection timed out — check network/firewall."
    if "ORA-01109" in msg:
        return "ORA-01109: Database not open — database may be in restricted mode."
    if "ORA-28000" in msg:
        return "ORA-28000: Account is locked — unlock the Oracle account."
    if "ORA-28001" in msg:
        return "ORA-28001: Password has expired — reset the Oracle password."
    if "ORA-00942" in msg:
        return "ORA-00942: Table or view does not exist — insufficient privileges."
    if "ORA-01031" in msg:
        return "ORA-01031: Insufficient privileges — monitoring user needs SELECT grants."
    if "DPY-" in msg:
        return f"Oracle driver error: {msg[:250]}"
    return msg[:300]


# WHAT: connector for Oracle databases, using the `oracledb` driver.
# Main methods: connect, disconnect, ping, execute_query, plus get_* health-check queries
#   (each returns (columns, rows) and is called by the Oracle agent in app/agents.py).
class OracleConnector(BaseConnector):
    def __init__(self, config: dict):
        super().__init__(config)
        # Holds the live oracledb connection object (None until connect() succeeds).
        self._connection = None

    # WHAT: opens a connection to Oracle. RETURNS (True, "Connected successfully.") or (False, friendly error).
    # AFFECTS: network connection to the Oracle server; sets self._connected.
    # CALLED BY: _create_connector() and test_connection().
    def connect(self) -> Tuple[bool, str]:
        try:
            # Lazy import: the Oracle driver is only loaded when an Oracle connection is really needed.
            import oracledb
            # Read each setting from the config dict; the second argument of .get() is the default if missing.
            host = self.config.get("host", "")
            port = self.config.get("port", 1521)
            username = self.config.get("username", "")
            password = self.config.get("password", "")
            # extra = optional settings typed in the wizard (service_name, sid ...).
            extra = self.config.get("additional_params", {})
            service_name = extra.get("service_name", self.config.get("database", ""))
            sid = extra.get("sid", "")

            # A SID and a service name are two ways Oracle names a database; SID wins when given.
            if sid:
                dsn = oracledb.makedsn(host, port, sid=sid)
            else:
                dsn = oracledb.makedsn(host, port, service_name=service_name)

            # Open the real connection (network call).
            self._connection = oracledb.connect(
                user=username, password=password, dsn=dsn,
                # Perf/hang fix: without this, an unreachable host or a
                # blocked firewall port makes oracledb fall back to the OS
                # TCP timeout (can be 60-120+ seconds) before it fails,
                # which froze whichever thread was waiting on it (the
                # connection wizard, an agent poll, etc). 8s is generous
                # for a real LAN/VPN connection and fails fast otherwise.
                tcp_connect_timeout=8.0
            )
            # Also cap any individual round-trip (query, ping, etc.) so a
            # health-check query against a struggling server can't hang the
            # monitoring agent's poll cycle forever either.
            # Second safety limit: cap each query round-trip at 15 seconds (value is in milliseconds).
            try:
                self._connection.call_timeout = 15000  # milliseconds
            except Exception:
                pass
            # Remember that we are connected.
            self._connected = True
            return True, "Connected successfully."
        # Any failure: mark disconnected, translate the error to friendly text, log the raw one.
        except Exception as e:
            self._connected = False
            msg = _friendly_oracle_error(e)
            logger.error(f"Oracle connect error: {e}")
            return False, msg

    # WHAT: closes the Oracle connection quietly (errors ignored) and resets state. CALLED BY: pool release functions / test_connection.
    def disconnect(self):
        try:
            if self._connection:
                self._connection.close()
        except Exception:
            pass
        finally:
            self._connection = None
            self._connected = False

    # WHAT: runs `SELECT 1 FROM DUAL` to check the connection works. RETURNS True/False; sets _connected False on failure.
    # CALLED BY: get_connector() before reusing a pooled connection.
    def ping(self) -> bool:
        try:
            cursor = self._connection.cursor()
            cursor.execute("SELECT 1 FROM DUAL")
            cursor.close()
            return True
        except Exception:
            self._connected = False
            return False

    # WHAT: runs one SQL statement on Oracle. INPUTS: sql text, timeout in seconds. RETURNS (column_names, list of row tuples).
    # NOTE: exceptions are NOT caught here; the caller must handle them. CALLED BY: agents, AI query engine, get_* methods below.
    def execute_query(self, sql: str, timeout: int = 10) -> Tuple[List[str], List[tuple]]:
        # Enforce this call's timeout (in addition to the connection-level
        # default set in connect()) so a slow/hanging query can't block the
        # calling thread indefinitely.
        try:
            self._connection.call_timeout = timeout * 1000
        except Exception:
            pass
        # A cursor is the object used to send SQL and read results.
        cursor = self._connection.cursor()
        cursor.execute(sql)
        # cursor.description lists the result columns; take just the names (empty list if the statement returns no table).
        columns = [desc[0] for desc in cursor.description] if cursor.description else []
        rows = cursor.fetchall()
        cursor.close()
        return columns, [tuple(r) for r in rows]

    # The methods below are ready-made monitoring queries on Oracle system views (v$..., dba_...).
    # Each RETURNS (columns, rows). Called by the Oracle agent in app/agents.py. Some swallow errors and return ([], []) when the view is not available.
    # ── Health check queries ──────────────────────────────────

    # WHAT: sessions blocked by another session for longer than threshold_minutes (v$session, v$sql). Max 50 rows.
    def get_blocking_sessions(self, threshold_minutes: int = 5):
        sql = f"""
        SELECT s.sid, s.serial#, s.username, s.status, s.wait_class,
               s.event, ROUND(s.seconds_in_wait/60,2) wait_minutes,
               s.blocking_session, s.machine, s.program,
               SUBSTR(sq.sql_text,1,150) sql_text
        FROM v$session s
        LEFT JOIN v$sql sq ON sq.sql_id = s.sql_id
        WHERE s.blocking_session IS NOT NULL
          AND s.seconds_in_wait > {threshold_minutes * 60}
        ORDER BY s.seconds_in_wait DESC
        FETCH FIRST 50 ROWS ONLY
        """
        return self.execute_query(sql)

    # WHAT: locks that are blocking others (v$lock, v$session, dba_objects). Max 50 rows.
    def get_deadlocks(self):
        sql = """
        SELECT l.sid, s.username, s.machine, s.program,
               l.type, l.lmode, l.request, l.block,
               o.object_name, s.status
        FROM v$lock l
        JOIN v$session s ON s.sid = l.sid
        LEFT JOIN dba_objects o ON o.object_id = l.id1
        WHERE l.block > 0
        ORDER BY l.sid
        FETCH FIRST 50 ROWS ONLY
        """
        return self.execute_query(sql)

    # WHAT: current CPU metrics (v$sysmetric).
    def get_cpu_usage(self):
        sql = """
        SELECT metric_name, value, metric_unit
        FROM v$sysmetric
        WHERE metric_name IN ('CPU Usage Per Sec','CPU Usage Per Call',
                              'Host CPU Utilization (%)','Database CPU Time Ratio')
          AND group_id = 2
        """
        return self.execute_query(sql)

    # WHAT: Oracle memory use, SGA and PGA, in MB (v$sgastat, v$pgastat).
    def get_sga_pga_usage(self):
        sql = """
        SELECT 'SGA' component,
               SUM(bytes)/1024/1024 total_mb,
               SUM(DECODE(name,'free memory',bytes,0))/1024/1024 free_mb
        FROM v$sgastat
        UNION ALL
        SELECT 'PGA' component,
               value/1024/1024 total_mb,
               NULL free_mb
        FROM v$pgastat
        WHERE name = 'total PGA allocated'
        """
        return self.execute_query(sql)

    # WHAT: size, used, free and percent used per tablespace (dba_data_files, dba_free_space). Fullest first.
    def get_tablespace_usage(self):
        sql = """
        SELECT df.tablespace_name,
               ROUND(df.total_mb,2) total_mb,
               ROUND(df.total_mb - NVL(fs.free_mb,0),2) used_mb,
               ROUND(NVL(fs.free_mb,0),2) free_mb,
               ROUND((df.total_mb - NVL(fs.free_mb,0))/df.total_mb*100,2) pct_used
        FROM (SELECT tablespace_name, SUM(bytes)/1024/1024 total_mb
              FROM dba_data_files GROUP BY tablespace_name) df
        LEFT JOIN (SELECT tablespace_name, SUM(bytes)/1024/1024 free_mb
                   FROM dba_free_space GROUP BY tablespace_name) fs
          ON df.tablespace_name = fs.tablespace_name
        ORDER BY pct_used DESC NULLS LAST
        FETCH FIRST 50 ROWS ONLY
        """
        return self.execute_query(sql)

    # WHAT: ACTIVE user queries running longer than threshold_hours (v$session, v$sqlarea). Max 30 rows.
    def get_long_running_queries(self, threshold_hours: int = 5):
        sql = f"""
        SELECT s.sid, s.serial#, s.username, s.status,
               ROUND(a.elapsed_seconds/3600,2) elapsed_hours,
               s.machine, s.program,
               SUBSTR(a.sql_text,1,200) sql_text
        FROM v$session s
        JOIN v$sqlarea a ON a.sql_id = s.sql_id
        WHERE a.elapsed_seconds > {threshold_hours * 3600}
          AND s.status = 'ACTIVE'
          AND s.username IS NOT NULL
        ORDER BY a.elapsed_seconds DESC
        FETCH FIRST 30 ROWS ONLY
        """
        return self.execute_query(sql)

    # WHAT: Data Guard apply/transport lag (v$dataguard_stats). Returns ([], []) if not a Data Guard setup.
    def get_dataguard_lag(self):
        sql = """
        SELECT name, value, datum_time
        FROM v$dataguard_stats
        WHERE name IN ('apply lag','transport lag','redo accumulated')
        """
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []

    # WHAT: Fast Recovery Area space limit/used/percent (v$recovery_file_dest). Returns ([], []) on error.
    def get_fra_usage(self):
        sql = """
        SELECT space_limit/1024/1024/1024 limit_gb,
               space_used/1024/1024/1024 used_gb,
               space_reclaimable/1024/1024/1024 reclaimable_gb,
               ROUND(space_used/space_limit*100,2) pct_used
        FROM v$recovery_file_dest
        """
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []

    # WHAT: scheduler jobs that FAILED in the last day (dba_scheduler_job_run_details). Max 50 rows.
    def get_failed_jobs(self):
        sql = """
        SELECT job_name, status, error#, actual_start_date,
               run_duration, failure_count, owner
        FROM dba_scheduler_job_run_details
        WHERE status = 'FAILED'
          AND actual_start_date > SYSDATE - 1
        ORDER BY actual_start_date DESC
        FETCH FIRST 50 ROWS ONLY
        """
        return self.execute_query(sql)

    # WHAT: failed logins (wrong password / locked account) in the last day (dba_audit_trail). Returns ([], []) on error.
    def get_login_failures(self):
        sql = """
        SELECT username, userhost, timestamp, returncode
        FROM dba_audit_trail
        WHERE returncode IN (1017, 28000)
          AND timestamp > SYSDATE - 1
        ORDER BY timestamp DESC
        FETCH FIRST 100 ROWS ONLY
        """
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []

    # WHAT: Oracle's own outstanding alerts (dba_outstanding_alerts). Returns ([], []) on error.
    def get_dba_alerts(self):
        sql = """
        SELECT reason, object_name, subobject_name, metric_value,
               creation_time, severity, message_type
        FROM dba_outstanding_alerts
        ORDER BY creation_time DESC
        FETCH FIRST 50 ROWS ONLY
        """
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []


# ============================================================================
# SECTION: formerly app/connectors/mssql.py
# ============================================================================


# WHAT: finds the newest SQL Server ODBC driver installed on this computer.
# RETURNS: driver name text; falls back to "ODBC Driver 17 for SQL Server" if none found.
# CALLED BY: MSSQLConnector.connect().
def _get_best_driver() -> str:
    try:
        # Lazy import of the SQL Server driver library.
        import pyodbc
        # Driver names in order of preference (newest first).
        preferred = [
            "ODBC Driver 18 for SQL Server",
            "ODBC Driver 17 for SQL Server",
            "ODBC Driver 13 for SQL Server",
            "SQL Server Native Client 11.0",
            "SQL Server",
        ]
        # Ask Windows/ODBC which drivers are installed.
        drivers = pyodbc.drivers()
        # Pick the first preferred driver that is actually installed.
        for drv in preferred:
            if drv in drivers:
                return drv
        # Otherwise accept any driver with "SQL Server" in its name.
        for drv in drivers:
            if "SQL Server" in drv:
                return drv
    except Exception:
        pass
    return "ODBC Driver 17 for SQL Server"


# WHAT: turns a raw SQL Server/ODBC error into a plain-English hint. INPUTS: exception. RETURNS: text.
# CALLED BY: MSSQLConnector.connect().
def _friendly_mssql_error(err: Exception) -> str:
    msg = str(err)
    if "Login failed" in msg or "18456" in msg:
        return "Login failed: incorrect username or password."
    if "Cannot open database" in msg or "4060" in msg:
        return "Cannot open database — check database name."
    if "server was not found" in msg.lower() or "10061" in msg or "10060" in msg:
        return "Server not found or not accessible — check hostname/port/firewall."
    if "SSL" in msg or "certificate" in msg.lower():
        return "SSL/TLS error — try enabling 'Trust Server Certificate' in additional params."
    if "network-related" in msg.lower() or "named pipes" in msg.lower():
        return "Network error — ensure SQL Server is listening on TCP/IP."
    if "password" in msg.lower() and "expired" in msg.lower():
        return "Password has expired — reset the SQL Server password."
    if "driver" in msg.lower():
        return f"ODBC driver issue: {msg[:200]}"
    return msg[:300]


# WHAT: connector for Microsoft SQL Server using `pyodbc` (ODBC).
# Main methods: connect, disconnect, ping, execute_query, plus get_* health-check queries on sys.dm_* views.
class MSSQLConnector(BaseConnector):
    def __init__(self, config: dict):
        super().__init__(config)
        # Holds the live pyodbc connection (None until connect() succeeds).
        self._connection = None

    # WHAT: opens a SQL Server connection. RETURNS (True/False, message).
    # AFFECTS: network connection; sets self._connected. CALLED BY: _create_connector(), test_connection().
    def connect(self) -> Tuple[bool, str]:
        try:
            # Lazy import of pyodbc.
            import pyodbc
            driver = _get_best_driver()
            host = self.config.get("host", "")
            port = self.config.get("port", 1433)
            database = self.config.get("database", "")
            username = self.config.get("username", "")
            password = self.config.get("password", "")
            extra = self.config.get("additional_params", {})
            # Whether to trust the server's SSL certificate (default yes; editable in the wizard's additional params).
            trust_cert = extra.get("trust_server_certificate", "yes")

            # Build the ODBC connection string (semicolon-separated KEY=value text). NOTE: password is placed in plain text here, in memory only.
            conn_str = (
                f"DRIVER={{{driver}}};"
                f"SERVER=tcp:{host},{port};"
                f"DATABASE={database};"
                f"UID={username};"
                f"PWD={password};"
                f"TrustServerCertificate={trust_cert};"
                f"Connection Timeout=10;"
            )
            # Open the connection; give up after 10 seconds.
            self._connection = pyodbc.connect(conn_str, timeout=10)
            self._connected = True
            return True, "Connected successfully."
        # Failure: mark disconnected, translate error, log raw error.
        except Exception as e:
            self._connected = False
            msg = _friendly_mssql_error(e)
            logger.error(f"MSSQL connect error: {e}")
            return False, msg

    # WHAT: closes the SQL Server connection quietly and resets state.
    def disconnect(self):
        try:
            if self._connection:
                self._connection.close()
        except Exception:
            pass
        finally:
            self._connection = None
            self._connected = False

    # WHAT: runs `SELECT 1` to check the connection is alive. RETURNS True/False.
    def ping(self) -> bool:
        try:
            cursor = self._connection.cursor()
            cursor.execute("SELECT 1")
            cursor.close()
            return True
        except Exception:
            self._connected = False
            return False

    # WHAT: runs one SQL statement on SQL Server. INPUTS: sql, timeout seconds. RETURNS (column_names, rows).
    # NOTE: exceptions are not caught here; callers handle them.
    def execute_query(self, sql: str, timeout: int = 10) -> Tuple[List[str], List[tuple]]:
        cursor = self._connection.cursor()
        # Perf/hang fix: the `timeout` parameter was accepted but never
        # actually applied to the cursor, so a health-check query against a
        # struggling server could run indefinitely and tie up the agent's
        # poll thread. Now it's enforced.
        try:
            cursor.timeout = timeout
        except Exception:
            pass
        # Turn off SQL Server's cost-based query blocking for this session so monitoring queries are never refused.
        cursor.execute(f"SET QUERY_GOVERNOR_COST_LIMIT 0")
        cursor.execute(sql)
        columns = [desc[0] for desc in cursor.description] if cursor.description else []
        rows = cursor.fetchall()
        cursor.close()
        return columns, [tuple(r) for r in rows]

    # Ready-made monitoring queries on SQL Server system views (sys.dm_*, msdb...). Each RETURNS (columns, rows).
    # Called by the MSSQL agent in app/agents.py. Many return ([], []) when the feature is not set up.
    # ── Health check queries ──────────────────────────────────

    # WHAT: requests currently blocked by another session (sys.dm_exec_requests).
    def get_blocking_chains(self):
        sql = """
        SELECT blocking_session_id, session_id, wait_type, wait_time/1000 wait_sec,
               DB_NAME(database_id) db_name, status, cpu_time, logical_reads
        FROM sys.dm_exec_requests
        WHERE blocking_session_id > 0
        """
        return self.execute_query(sql)

    # WHAT: recent deadlock reports from the system_health Extended Events session (top 20).
    def get_deadlocks(self):
        sql = """
        SELECT TOP 20 xdr.value('@timestamp','datetime2') AS deadlock_time,
               xdr.query('.') AS deadlock_graph
        FROM (
            SELECT CAST(target_data AS XML) AS target_data
            FROM sys.dm_xe_session_targets xst
            JOIN sys.dm_xe_sessions xs ON xs.address = xst.event_session_address
            WHERE xs.name = 'system_health' AND xst.target_name = 'ring_buffer'
        ) AS data
        CROSS APPLY target_data.nodes('RingBufferTarget/event[@name="xml_deadlock_report"]') AS xdr(xdr)
        ORDER BY deadlock_time DESC
        """
        return self.execute_query(sql)

    # WHAT: requests running longer than threshold_minutes (sys.dm_exec_requests + sql text).
    def get_long_running_queries(self, threshold_minutes: int = 30):
        sql = f"""
        SELECT r.session_id, r.blocking_session_id,
               DATEDIFF(MINUTE, r.start_time, GETDATE()) elapsed_minutes,
               r.status, r.command, r.wait_type, DB_NAME(r.database_id) db_name,
               SUBSTRING(st.text, (r.statement_start_offset/2)+1, 200) query_text
        FROM sys.dm_exec_requests r
        CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) st
        WHERE DATEDIFF(MINUTE, r.start_time, GETDATE()) > {threshold_minutes}
          AND r.session_id <> @@SPID
        """
        return self.execute_query(sql)

    # WHAT: SQL Agent jobs that failed in the last day (msdb.dbo.sysjobhistory). Top 50.
    def get_failed_jobs(self):
        sql = """
        SELECT TOP 50 j.name job_name, jh.step_name, jh.run_date, jh.run_time,
               jh.run_duration, jh.message,
               CASE jh.run_status WHEN 0 THEN 'Failed' WHEN 1 THEN 'Succeeded'
                                  WHEN 2 THEN 'Retry' WHEN 3 THEN 'Cancelled' END status
        FROM msdb.dbo.sysjobhistory jh
        JOIN msdb.dbo.sysjobs j ON j.job_id = jh.job_id
        WHERE jh.run_status = 0
          AND jh.run_date >= CONVERT(INT, CONVERT(VARCHAR, DATEADD(DAY,-1,GETDATE()),112))
        ORDER BY jh.run_date DESC, jh.run_time DESC
        """
        return self.execute_query(sql)

    # WHAT: replication status (distribution DB). Returns ([], []) if replication is not configured.
    def get_replication_status(self):
        sql = """
        SELECT publication, subscriber, subscriber_db, status,
               last_sync_time, latency
        FROM distribution.dbo.MSdistribution_status
        """
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []

    # WHAT: Always On Availability Group health. Returns ([], []) if not in use.
    def get_ag_status(self):
        sql = """
        SELECT ag.name ag_name, ar.replica_server_name, ars.role_desc,
               drs.synchronization_state_desc, drs.synchronization_health_desc,
               drs.log_send_queue_size, drs.redo_queue_size
        FROM sys.availability_groups ag
        JOIN sys.availability_replicas ar ON ar.group_id = ag.group_id
        JOIN sys.dm_hadr_availability_replica_states ars ON ars.replica_id = ar.replica_id
        JOIN sys.dm_hadr_database_replica_states drs ON drs.group_id = ag.group_id
          AND drs.replica_id = ar.replica_id
        """
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []

    # WHAT: transaction log usage. Falls back to DBCC SQLPERF(LOGSPACE) if the first query fails.
    def get_log_file_usage(self):
        sql = """
        SELECT DB_NAME(database_id) db_name, name log_file,
               size*8/1024 size_mb, used_log_kb*1.0/(size*4) pct_used,
               log_reuse_wait_desc
        FROM sys.databases
        CROSS APPLY sys.dm_db_log_space_usage
        WHERE database_id = DB_ID()
        """
        try:
            return self.execute_query(sql)
        except Exception:
            sql2 = "DBCC SQLPERF(LOGSPACE)"
            return self.execute_query(sql2)

    # WHAT: database users with no matching server login ("orphans").
    def get_orphan_users(self):
        sql = """
        SELECT name orphan_user, type_desc, create_date
        FROM sys.database_principals
        WHERE type IN ('S','U')
          AND authentication_type_desc = 'DATABASE'
          AND sid NOT IN (SELECT sid FROM sys.server_principals WHERE type IN ('S','U'))
          AND name NOT IN ('dbo','guest','INFORMATION_SCHEMA','sys')
        """
        return self.execute_query(sql)

    # WHAT: failed logins (error 18456) from Extended Events files. Returns ([], []) on error.
    def get_login_failures(self):
        sql = """
        SELECT TOP 100 EventTime, LoginName, ClientHost, IsSystem
        FROM sys.fn_xe_file_target_read_file(N'*.xel', NULL, NULL, NULL)
        CROSS APPLY (SELECT CAST(event_data AS XML) xd) ca
        CROSS APPLY (
            SELECT xd.value('(event/@timestamp)[1]','datetime2') EventTime,
                   xd.value('(event/action[@name="nt_username"]/value)[1]','nvarchar(256)') LoginName,
                   xd.value('(event/action[@name="client_hostname"]/value)[1]','nvarchar(256)') ClientHost,
                   xd.value('(event/data[@name="is_system"]/value)[1]','bit') IsSystem
            WHERE xd.value('(event/@name)[1]','varchar(100)') = 'error_reported'
              AND xd.value('(event/data[@name="error_number"]/value)[1]','int') = 18456
        ) d
        ORDER BY EventTime DESC
        """
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []

    # WHAT: sessions using the most tempdb space (top 20).
    def get_tempdb_usage(self):
        sql = """
        SELECT TOP 20 session_id, user_objects_alloc_page_count*8/1024 user_obj_mb,
               internal_objects_alloc_page_count*8/1024 internal_obj_mb,
               task_alloc_page_count*8/1024 task_alloc_mb
        FROM sys.dm_db_task_space_usage
        WHERE session_id > 50
        ORDER BY (user_objects_alloc_page_count + internal_objects_alloc_page_count) DESC
        """
        return self.execute_query(sql)

    # WHAT: free disk space per drive via xp_fixeddrives. Returns ([], []) on error.
    def get_disk_space(self):
        sql = "EXEC xp_fixeddrives"
        try:
            return self.execute_query(sql)
        except Exception:
            return [], []

    # WHAT: recent SQL Server vs other-process CPU % from the scheduler ring buffer.
    def get_cpu_usage(self):
        sql = """
        SELECT TOP 1
            record.value('(./Record/SchedulerMonitorEvent/SystemHealth/ProcessUtilization)[1]', 'int') sql_cpu_pct,
            record.value('(./Record/SchedulerMonitorEvent/SystemHealth/SystemIdle)[1]', 'int') idle_pct,
            100 - record.value('(./Record/SchedulerMonitorEvent/SystemHealth/SystemIdle)[1]', 'int')
                - record.value('(./Record/SchedulerMonitorEvent/SystemHealth/ProcessUtilization)[1]', 'int') other_cpu_pct,
            [timestamp]
        FROM (
            SELECT [timestamp], CONVERT(XML, record) AS record
            FROM sys.dm_os_ring_buffers
            WHERE ring_buffer_type = N'RING_BUFFER_SCHEDULER_MONITOR'
        ) AS ring
        ORDER BY [timestamp] DESC
        """
        return self.execute_query(sql)

    # WHAT: SQL Server process memory use (sys.dm_os_process_memory).
    def get_memory_usage(self):
        sql = """
        SELECT physical_memory_in_use_kb/1024 memory_used_mb,
               page_fault_count, memory_utilization_percentage
        FROM sys.dm_os_process_memory
        """
        return self.execute_query(sql)

    # WHAT: indexes more than 30% fragmented with over 1000 pages (top 30).
    def get_index_fragmentation(self):
        sql = """
        SELECT TOP 30 DB_NAME() db_name,
               OBJECT_NAME(ps.object_id) table_name,
               i.name index_name,
               ps.avg_fragmentation_in_percent,
               ps.page_count
        FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED') ps
        JOIN sys.indexes i ON i.object_id = ps.object_id AND i.index_id = ps.index_id
        WHERE ps.avg_fragmentation_in_percent > 30
          AND ps.page_count > 1000
          AND ps.index_id > 0
        ORDER BY ps.avg_fragmentation_in_percent DESC
        """
        return self.execute_query(sql)

    # WHAT: statistics not updated for over 7 days on tables over 10000 rows (top 30).
    def get_outdated_statistics(self):
        sql = """
        SELECT TOP 30 OBJECT_NAME(s.object_id) table_name, s.name stat_name,
               sp.last_updated, sp.rows, sp.rows_sampled,
               DATEDIFF(DAY, sp.last_updated, GETDATE()) days_since_update
        FROM sys.stats s
        CROSS APPLY sys.dm_db_stats_properties(s.object_id, s.stats_id) sp
        WHERE DATEDIFF(DAY, sp.last_updated, GETDATE()) > 7
          AND sp.rows > 10000
        ORDER BY days_since_update DESC
        """
        return self.execute_query(sql)

    # WHAT: lists ONLINE databases with their status (does not actually run CHECKDB).
    def get_dbcc_checkdb_status(self):
        sql = """
        SELECT name db_name,
               DATABASEPROPERTYEX(name, 'Status') db_status,
               create_date
        FROM sys.databases
        WHERE state_desc = 'ONLINE'
        ORDER BY name
        """
        return self.execute_query(sql)

    # WHAT: top 20 wait types by time, ignoring harmless idle waits listed in the NOT IN (...) list.
    def get_wait_stats(self):
        sql = """
        SELECT TOP 20 wait_type, wait_time_ms/1000.0 wait_sec,
               signal_wait_time_ms/1000.0 signal_sec,
               waiting_tasks_count,
               100.0 * wait_time_ms / SUM(wait_time_ms) OVER() pct
        FROM sys.dm_os_wait_stats
        WHERE wait_type NOT IN (
            'SLEEP_TASK','BROKER_TO_FLUSH','BROKER_TASK_STOP','CLR_AUTO_EVENT',
            'DISPATCHER_QUEUE_SEMAPHORE','FT_IFTS_SCHEDULER_IDLE_WAIT',
            'HADR_FILESTREAM_IOMGR_IOCOMPLETION','HADR_WORK_QUEUE',
            'LAZYWRITER_SLEEP','ONDEMAND_TASK_QUEUE','REQUEST_FOR_DEADLOCK_MONITOR',
            'SERVER_IDLE_CHECK','SLEEP_DBSTARTUP','SLEEP_DCOMSTARTUP',
            'SLEEP_MASTERDBREADY','SLEEP_MASTERMDREADY','SLEEP_MASTERUPGRADED',
            'SLEEP_MSDBSTARTUP','SLEEP_SYSTEMTASK','SLEEP_TEMPDBSTARTUP',
            'SNI_HTTP_ACCEPT','SP_SERVER_DIAGNOSTICS_SLEEP','SQLTRACE_BUFFER_FLUSH',
            'WAITFOR','XE_DISPATCHER_WAIT','XE_TIMER_EVENT','BROKER_EVENTHANDLER',
            'CHECKPOINT_QUEUE','DBMIRROR_EVENTS_QUEUE','SQLTRACE_INCREMENTAL_FLUSH_SLEEP',
            'WAIT_XTP_OFFLINE_CKPT_NEW_LOG'
        )
        ORDER BY wait_time_ms DESC
        """
        return self.execute_query(sql)

    # WHAT: Page Life Expectancy (seconds data stays in memory; low = memory pressure).
    def get_page_life_expectancy(self):
        sql = """
        SELECT object_name, counter_name, cntr_value ple_seconds
        FROM sys.dm_os_performance_counters
        WHERE counter_name = 'Page life expectancy'
          AND object_name LIKE '%Buffer Manager%'
        """
        return self.execute_query(sql)


# ============================================================================
# SECTION: formerly app/connectors/mongodb.py
# ============================================================================


# WHAT: turns a raw MongoDB error into a plain-English hint. INPUTS: exception. RETURNS: text.
# CALLED BY: MongoDBConnector.connect().
def _friendly_mongo_error(err: Exception) -> str:
    msg = str(err)
    if "Authentication failed" in msg or "auth" in msg.lower():
        return "Authentication failed — check username and password."
    if "Connection refused" in msg or "timed out" in msg.lower():
        return "Connection refused or timed out — check hostname, port, and firewall."
    if "not authorized" in msg.lower():
        return "Not authorized — check user permissions on this database."
    if "No servers found" in msg or "ServerSelectionTimeoutError" in msg:
        return "Cannot reach MongoDB server — check hostname/port/network."
    if "SSL" in msg or "TLS" in msg:
        return "SSL/TLS error — check SSL settings."
    return msg[:300]


# WHAT: connector for MongoDB using `pymongo`.
# Main methods: connect, disconnect, ping, execute_query (safe whitelisted actions only), plus get_* health-check commands.
# STATE: self._client = MongoClient (server link), self._db = the selected database object.
class MongoDBConnector(BaseConnector):
    def __init__(self, config: dict):
        super().__init__(config)
        # MongoClient object (None until connected).
        self._client = None
        self._db = None

    # WHAT: opens a MongoDB connection and pings the server. RETURNS (True/False, message).
    # CALLED BY: _create_connector(), test_connection().
    def connect(self) -> Tuple[bool, str]:
        try:
            # Lazy imports of the MongoDB driver pieces.
            from pymongo import MongoClient
            from pymongo.errors import ConnectionFailure, OperationFailure

            extra = self.config.get("additional_params", {})
            # If the user gave a full mongodb:// connection string in the wizard, it is used instead of host/port fields.
            connection_string = extra.get("connection_string", "")

            # Option 1: use the full connection string (10s server-selection timeout).
            if connection_string:
                self._client = MongoClient(connection_string, serverSelectionTimeoutMS=10000)
            else:
                # Option 2: build the connection from separate fields.
                host = self.config.get("host", "localhost")
                port = self.config.get("port", 27017)
                username = self.config.get("username", "")
                password = self.config.get("password", "")
                database = self.config.get("database", "admin")
                auth_source = extra.get("auth_source", "admin")

                # With credentials: authenticate against auth_source; otherwise connect without login.
                if username and password:
                    self._client = MongoClient(
                        host=host, port=port,
                        username=username, password=password,
                        authSource=auth_source,
                        serverSelectionTimeoutMS=10000
                    )
                else:
                    self._client = MongoClient(
                        host=host, port=port,
                        serverSelectionTimeoutMS=10000
                    )

            # NOTE: MongoClient connects lazily; ping makes it really connect now (and fails fast if unreachable).
            # Force connection
            self._client.admin.command("ping")
            db_name = self.config.get("database", "admin")
            self._db = self._client[db_name]
            self._connected = True
            return True, "Connected successfully."
        # Failure: mark disconnected, translate error, log raw error.
        except Exception as e:
            self._connected = False
            msg = _friendly_mongo_error(e)
            logger.error(f"MongoDB connect error: {e}")
            return False, msg

    # WHAT: closes the MongoDB client quietly and resets state.
    def disconnect(self):
        try:
            if self._client:
                self._client.close()
        except Exception:
            pass
        finally:
            self._client = None
            self._db = None
            self._connected = False

    # WHAT: sends the MongoDB "ping" admin command. RETURNS True/False.
    def ping(self) -> bool:
        try:
            self._client.admin.command("ping")
            return True
        except Exception:
            self._connected = False
            return False

    # WHAT: runs a whitelisted MongoDB action (not raw SQL). INPUTS: query (JSON action description), timeout (NOTE observed, not changed: unused here).
    # RETURNS (columns, rows). RAISES RuntimeError with a readable message on failure. CALLED BY: agents / AI query engine.
    def execute_query(self, query, timeout: int = 10) -> Tuple[List[str], List[tuple]]:
        """Execute a MongoDB command.

        v4.1.7: `query` is a JSON object naming a whitelisted, read-only
        action (see app.security.mongo_actions), e.g.
        {"action": "find", "collection": "orders", "filter": {...}}.
        This replaced the previous design, where the AI wrote arbitrary
        Python/pymongo code that was run through eval() — that approach had
        an effectively unlimited number of ways to fail (the AI's training
        data is dominated by mongosh/JS shell syntax, not pymongo), and no
        eval()'d code ever runs here anymore. Every action is one of a fixed
        set of pre-written, tested functions; nothing else is executable.
        """
        # Lazy import (avoids circular import): the safe action runner from app/security.py.
        from app.security import execute_action, MongoActionError
        try:
            return execute_action(query, self._db, self._client)
        except MongoActionError as e:
            raise RuntimeError(str(e))
        except Exception as e:
            raise RuntimeError(f"MongoDB command failed: {e}")

    # Ready-made MongoDB monitoring commands. Each RETURNS (columns, rows) and returns ([], []) on any error.
    # Called by the MongoDB agent in app/agents.py.
    # ── Health check commands ─────────────────────────────────

    # WHAT: replica-set members with state, health and lag in seconds behind the primary (command replSetGetStatus).
    def get_replication_status(self):
        try:
            result = self._client.admin.command("replSetGetStatus")
            members = result.get("members", [])
            columns = ["name", "stateStr", "health", "optime_ts", "lag_seconds"]
            primary_optime = None
            for m in members:
                if m.get("stateStr") == "PRIMARY":
                    primary_optime = m.get("optime", {}).get("ts")
                    break
            rows = []
            for m in members:
                lag = 0
                if primary_optime and m.get("stateStr") != "PRIMARY":
                    member_ts = m.get("optime", {}).get("ts")
                    if member_ts:
                        lag = max(0, primary_optime.as_datetime().timestamp() -
                                  member_ts.as_datetime().timestamp())
                rows.append((
                    m.get("name", ""),
                    m.get("stateStr", ""),
                    m.get("health", 0),
                    str(m.get("optime", {}).get("ts", "")),
                    round(lag, 1)
                ))
            return columns, rows
        except Exception:
            return [], []

    # WHAT: operations slower than 100 ms from the profiler collection system.profile (top 50). NOTE: needs profiling enabled on the DB.
    # NOTE (observed, not changed): the `result = ...command("profile", -1)` value is never used.
    def get_slow_queries(self):
        try:
            result = self._db.command("profile", -1)
            ops = list(self._db.system.profile.find(
                {"millis": {"$gt": 100}},
                {"ns": 1, "op": 1, "millis": 1, "ts": 1, "query": 1}
            ).sort("millis", -1).limit(50))
            if not ops:
                return [], []
            columns = ["namespace", "operation", "duration_ms", "timestamp"]
            rows = [(
                o.get("ns", ""), o.get("op", ""),
                o.get("millis", 0), str(o.get("ts", ""))
            ) for o in ops]
            return columns, rows
        except Exception:
            return [], []

    # WHAT: current/available/total connections and percent used (command serverStatus).
    def get_connection_stats(self):
        try:
            status = self._client.admin.command("serverStatus")
            conns = status.get("connections", {})
            columns = ["current", "available", "total_created", "pct_used"]
            current = conns.get("current", 0)
            available = conns.get("available", 1)
            total = current + available
            pct = round(current / total * 100, 1) if total > 0 else 0
            rows = [(current, available, conns.get("totalCreated", 0), pct)]
            return columns, rows
        except Exception:
            return [], []

    # WHAT: resident/virtual memory and WiredTiger cache use in MB (command serverStatus).
    def get_memory_stats(self):
        try:
            status = self._client.admin.command("serverStatus")
            mem = status.get("mem", {})
            wt = status.get("wiredTiger", {}).get("cache", {})
            columns = ["resident_mb", "virtual_mb", "wt_cache_used_mb", "wt_cache_dirty_mb"]
            rows = [(
                mem.get("resident", 0),
                mem.get("virtual", 0),
                wt.get("bytes currently in the cache", 0) // 1024 // 1024,
                wt.get("tracked dirty bytes in the cache", 0) // 1024 // 1024
            )]
            return columns, rows
        except Exception:
            return [], []

    # WHAT: data/storage/index size in MB and collection count (command dbStats).
    def get_disk_stats(self):
        try:
            result = self._client.admin.command("dbStats")
            columns = ["db_name", "data_size_mb", "storage_size_mb", "index_size_mb", "num_collections"]
            rows = [(
                result.get("db", ""),
                round(result.get("dataSize", 0) / 1024 / 1024, 2),
                round(result.get("storageSize", 0) / 1024 / 1024, 2),
                round(result.get("indexSize", 0) / 1024 / 1024, 2),
                result.get("collections", 0)
            )]
            return columns, rows
        except Exception:
            return [], []


# ============================================================================
# SECTION: formerly app/connectors/pool.py
# ============================================================================

# THE POOL: dictionary {database id -> connector object} of connections already open. Read/written by the functions below.
_pool: Dict[int, object] = {}
# Lock: only one thread at a time may touch _pool (agents run in several threads).
_lock = threading.Lock()


# WHAT: returns a working, connected connector for a saved database (reuses one from the pool if it still pings).
# INPUTS: db_id - id (primary key) of a row in table db_connections. RETURNS: a connector object.
# RAISES ValueError/ConnectionError (from _create_connector) if the database is unknown or unreachable.
# CALLED BY: app/agents.py and app/ai.py.
def get_connector(db_id: int):
    """Get or create a connector for the given database ID."""
    # `with _lock:` = take the lock while the indented block runs, release it automatically after.
    with _lock:
        if db_id in _pool:
            conn = _pool[db_id]
            # Reuse the pooled connection only if it still answers.
            if conn.ping():
                return conn
            else:
                try:
                    conn.disconnect()
                except Exception:
                    pass
                # Dead connection: remove it so a fresh one is created below.
                del _pool[db_id]

    # Not pooled (or dead): build a new connector.
    return _create_connector(db_id)


# WHAT: reads the saved connection from the DB, builds the right connector class, connects, and stores it in the pool.
# READS: table db_connections (model DbConnection): host, port, database_name, username, encrypted_password, db_type, additional params.
# AFFECTS: adds an entry to _pool; opens a network connection. CALLED BY: get_connector().
def _create_connector(db_id: int):
    # Lazy imports (inside the function) avoid circular imports between modules.
    from app.database import get_session
    from app.database import DbConnection
    from app.config import decrypt_password

    # Open a short-lived DB session (auto-closes when the block ends).
    with get_session() as session:
        # Find the one active (not deleted) row with this id; None if missing.
        db = session.query(DbConnection).filter_by(id=db_id, is_active=True).first()
        if not db:
            raise ValueError(f"Database connection {db_id} not found.")

        # Settings dict handed to the connector. The password is decrypted here (stored encrypted in the table).
        cfg = {
            "host": db.host,
            "port": db.port,
            "database": db.database_name,
            "username": db.username,
            "password": decrypt_password(db.encrypted_password),
            "additional_params": db.get_additional_params()
        }
        # db_type is e.g. "mssql" / "oracle" / "mongodb".
        db_type = db.db_type.lower()

    # Choose the connector class matching the database type.
    if db_type == "mssql":
        connector = MSSQLConnector(cfg)
    elif db_type == "oracle":
        connector = OracleConnector(cfg)
    elif db_type == "mongodb":
        connector = MongoDBConnector(cfg)
    else:
        raise ValueError(f"Unsupported DB type: {db_type}")

    # Actually connect now; fail loudly so callers know.
    success, msg = connector.connect()
    if not success:
        raise ConnectionError(f"Failed to connect: {msg}")

    # Save the new connector in the pool under its database id.
    with _lock:
        _pool[db_id] = connector

    return connector


# WHAT: closes and removes one pooled connection (e.g. after a database is edited/deleted). Does nothing if not pooled.
def release_connector(db_id: int):
    with _lock:
        if db_id in _pool:
            try:
                _pool[db_id].disconnect()
            except Exception:
                pass
            del _pool[db_id]


# WHAT: closes every pooled connection and empties the pool. CALLED BY: main.py on app shutdown.
def release_all():
    with _lock:
        for db_id, conn in list(_pool.items()):
            try:
                conn.disconnect()
            except Exception:
                pass
        _pool.clear()


# WHAT: tries to connect with typed-in settings WITHOUT saving or pooling, then disconnects.
# RETURNS (success True/False, message). CALLED BY: ui/database_panel.py (Test Connection button / add-database wizard).
# NOTE: not named a test; the name starts with test_ but it is real app code. Runs in whatever thread the UI started.
def test_connection(db_type: str, host: str, port: int, database: str,
                    username: str, password: str, additional_params: dict = None):
    """Test a connection without saving it. Returns (success, message)."""
    # Build the same kind of settings dict as _create_connector, but from the arguments (password is plain text here).
    cfg = {
        "host": host,
        "port": port,
        "database": database,
        "username": username,
        "password": password,
        "additional_params": additional_params or {}
    }
    db_type = db_type.lower()
    try:
        if db_type == "mssql":
            c = MSSQLConnector(cfg)
        elif db_type == "oracle":
            c = OracleConnector(cfg)
        elif db_type == "mongodb":
            c = MongoDBConnector(cfg)
        else:
            return False, f"Unsupported DB type: {db_type}"

        # Try the connection; close it right away if it worked (we only wanted to test).
        success, msg = c.connect()
        if success:
            c.disconnect()
        return success, msg
    except Exception as e:
        return False, str(e)
