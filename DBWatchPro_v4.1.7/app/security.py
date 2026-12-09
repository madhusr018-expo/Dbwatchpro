"""
app/security.py  --  everything about SAFETY and WHO-IS-LOGGED-IN

PURPOSE
    This file holds all the "guard" code of DBWatch Pro. It (1) limits what the AI may run
    against a MongoDB database, (2) checks that SQL written by the AI is read-only,
    (3) hides sensitive values (passwords, emails, card numbers ...) in query results,
    (4) handles login, lockout, the in-memory login session and permission (RBAC) checks,
    and (5) writes entries to the audit log. It never shows anything on screen itself.

WHERE IT FITS
    Backend / security layer. The user sees its effects in: the Login screen (authenticate),
    the sidebar (which screens are allowed - has_permission), the Users & Roles screen
    (password hashing), the Audit Log screen (log_action rows), and the AI DBA Chat / RCA
    (query validation and masking of results).

IMPORTS (our files)
    app.config   -> setup_logger (creates the logger used for log messages here) and, inside
                    functions, `config` (settings such as session timeout and lockout rules).
    app.database -> imported INSIDE functions only (get_session, User, Role, AuditEvent,
                    infer_category, infer_severity) to read/write the local SQLite tables.

IMPORTS (packages)
    json      -> read/write JSON text (MongoDB actions, role permission lists).
    re        -> regular expressions: find forbidden SQL words and sensitive column names.
    uuid      -> make a random unique login token.
    typing    -> only type hints (Any, Dict, List, Optional, Tuple); no effect at run time.
    datetime  -> current time (datetime.utcnow) and time differences (timedelta) for sessions/lockout.
    bcrypt    -> (imported inside the functions) one-way password hashing and checking.

USED BY
    main.py (seed_admin_user), ui/login_window.py (authenticate, log_action),
    ui/app_window.py (get_current_user, has_permission, _get_user_permissions,
    invalidate_session, log_action), ui/alert_panel.py and ui/audit_log_panel.py
    (get_current_user, log_action), ui/users_roles_panel.py (hash_password),
    ui/database_panel.py (log_action), app/agents.py (log_action),
    app/ai.py (validate_query, add_row_limit, format_result, log_action),
    app/connectors.py (execute_action, MongoActionError).

TOUCHES
    DB tables: users (read + write login counters), roles (read), audit_events (write).
    No files, no network. Environment variables are read indirectly through `config`
    (DBWATCH_SESSION_TIMEOUT_HOURS, DBWATCH_MAX_LOGIN_ATTEMPTS, DBWATCH_LOCKOUT_MINUTES,
    DBWATCH_ADMIN_USER, DBWATCH_ADMIN_PASS). Login sessions live only in memory (lost on restart).

IF YOU WANT TO CHANGE ...
    - Allow another MongoDB action: write a `_act_...` function and add it to ALLOWED_ACTIONS.
    - Block/allow more SQL words: edit BLOCKED_PATTERNS / ALLOWED_STARTS_BY_DB.
    - Mask another kind of column: add a word to SENSITIVE_COLUMN_PATTERNS.
    - Add a new permission name: add it to the admin set in _get_user_permissions() and to the
      role editor in ui/users_roles_panel.py.
    - Lockout rules / session length: change the DBWATCH_* settings (app/config.py), not this file.
"""
# json: parse the JSON "action" text the AI sends for MongoDB, and read role permission lists.
import json
# re: regular expressions (pattern matching on text) for SQL keyword blocking and column-name masking.
import re
# uuid: generates the random token that identifies a logged-in session.
import uuid
# typing: type hints only - they document what a function takes/returns, they do not change behaviour.
from typing import Any, Dict, List, Optional, Tuple
# datetime/timedelta: "now" and "now + N hours/minutes" for session expiry and account lockout.
from datetime import datetime, timedelta
# setup_logger: builds the logger used in the login/audit part of this file (writes to the app log).
from app.config import setup_logger


# ============================================================================
# SECTION: formerly app/security/mongo_actions.py
# ----------------------------------------------------------------------------
# WHAT: a "whitelist" of the only MongoDB operations the AI is allowed to run. The AI
#       must send a small JSON object like {"action": "list_collections"}; nothing else
#       can ever execute. All actions are read-only.
# CALLED BY: execute_action() is called from MongoDBConnector.execute_query (app/connectors.py);
#            parse_action()/validate_action() are also used by validate_query() further down.
# ============================================================================
# Hard upper limit of rows any MongoDB action may return (the AI cannot ask for more).
# READ BY: _clamp_limit() and add_row_limit().
MAX_ROW_LIMIT = 1000
# Row limit used when the AI gives no limit, or gives a nonsense one (zero, negative, text).
# READ BY: _clamp_limit() and add_row_limit().
DEFAULT_ROW_LIMIT = 100

# Keys that, if found anywhere inside a user-supplied filter/projection/sort/
# pipeline structure (at any nesting depth), indicate an attempt to run code
# or a write/destructive operation through an otherwise read-only-looking
# action (e.g. smuggling $out/$merge into an aggregate pipeline, or $where/
# $function/$accumulator to run arbitrary JS). Checked recursively as defense
# in depth, even though the action whitelist below already means none of
# these had a code path of their own to reach.
# READ BY: _scan_for_blocked_operators(). To block one more operator, add its name here.
_BLOCKED_OPERATOR_KEYS = {
    "$where", "$function", "$accumulator", "$out", "$merge",
    "$currentOp", "$listSessions", "$listLocalSessions", "$planCacheStats",
}


class MongoActionError(Exception):
    """Raised for any problem with a Mongo action — bad JSON, unknown
    action, missing parameters, or a blocked operator. Always carries a
    message aimed at steering the AI back onto the JSON schema, never a bare
    Python traceback.

    WHAT: a custom error type. Its text is sent back to the AI so it can fix its command.
    RAISED BY: the helpers in this section. CAUGHT BY: validate_query() below and
    MongoDBConnector.execute_query in app/connectors.py."""
    pass


def _scan_for_blocked_operators(obj: Any) -> Optional[str]:
    """Recursively walk a filter/projection/sort/pipeline structure looking
    for blocked operator keys. Returns the offending key if found, else
    None.

    WHAT: checks a (possibly deeply nested) dict/list for any key in _BLOCKED_OPERATOR_KEYS.
    INPUTS: obj - a dict, list or plain value taken from the AI's JSON.
    RETURNS: the first forbidden key name found (e.g. "$out"), or None if it is clean.
    AFFECTS: nothing (pure check). CALLED BY: validate_action and the _act_* handlers."""
    # If it is a dict, look at every key; then dive into each value (nested dicts/lists).
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k in _BLOCKED_OPERATOR_KEYS:
                return k
            # Recursion = the function calls itself to check the inner level.
            found = _scan_for_blocked_operators(v)
            if found:
                return found
    # If it is a list (e.g. aggregate pipeline stages), check every item.
    elif isinstance(obj, list):
        for item in obj:
            found = _scan_for_blocked_operators(item)
            if found:
                return found
    return None


def _clamp_limit(limit: Any) -> int:
    """WHAT: turns whatever "limit" the AI gave into a safe number of rows.
    INPUTS: limit - anything (number, text, None).
    RETURNS: DEFAULT_ROW_LIMIT if it is missing/not a number/<=0, otherwise the number but never above MAX_ROW_LIMIT.
    AFFECTS: nothing. CALLED BY: _act_find, _act_aggregate, _act_profile_slow_queries."""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return DEFAULT_ROW_LIMIT
    if limit <= 0:
        return DEFAULT_ROW_LIMIT
    return min(limit, MAX_ROW_LIMIT)


def _resolve_database(client, default_db, params: dict):
    """Resolve which database to target. Supports switching database context
    per-command via an optional "database" param, since there is no
    persistent session to run a mongosh-style `use <db>` against.

    INPUTS: client - the MongoClient; default_db - the database configured for this connection;
            params - the AI's action dict. RETURNS: a pymongo Database object.
    CALLED BY: most _act_* handlers below."""
    name = params.get("database")
    if name:
        return client[name]
    return default_db


def _require(params: dict, *keys):
    """WHAT: makes sure the AI supplied every required parameter (e.g. "collection").
    RAISES: MongoActionError listing the missing names, which is shown back to the AI.
    CALLED BY: the _act_* handlers that need a collection/pipeline."""
    missing = [k for k in keys if not params.get(k)]
    if missing:
        raise MongoActionError(f"Missing required parameter(s): {', '.join(missing)}")


def _rows_from_docs(docs: List[dict], empty_columns=None):
    """WHAT: converts a list of MongoDB documents (dicts) into the (columns, rows) table shape
    used everywhere else in the app. Columns come from the FIRST document's keys.
    RETURNS: (list_of_column_names, list_of_row_tuples). Empty input -> a single "result" column, no rows."""
    if not docs:
        return (empty_columns or ["result"]), []
    columns = list(docs[0].keys())
    rows = [tuple(d.get(c, "") for c in columns) for d in docs]
    return columns, rows


def _rows_from_dict(d: dict):
    """WHAT: converts ONE dict (e.g. server status) into (columns, rows) with a single row.
    RETURNS: (column_names, [one_row_tuple]); empty dict -> (["result"], [])."""
    if not d:
        return ["result"], []
    columns = list(d.keys())
    rows = [tuple(d.values())]
    return columns, rows


def _rows_from_strings(values: List[str], column_name="name"):
    """WHAT: converts a plain list of names (e.g. database names) into a one-column table.
    RETURNS: ([column_name], [(value,), ...])."""
    return [column_name], [(v,) for v in values]


# ── Action handlers ─────────────────────────────────────────────
# Every handler has the same shape: (db, client, params) -> (columns, rows)
# `db` is this connection's configured default database; `client` is the
# MongoClient. Handlers never accept or execute arbitrary code — every
# parameter they read is a plain JSON value (a name, a filter dict, a
# pipeline list, a number).
# NOTE: each handler below is one allowed action. They are reached only through ALLOWED_ACTIONS
#       (further down) from execute_action(). All of them only READ from MongoDB.

def _act_list_databases(db, client, params):
    # ACTION "list_databases": names of all databases on the server -> one column "database".
    return _rows_from_strings(client.list_database_names(), "database")


def _act_list_collections(db, client, params):
    # ACTION "list_collections": collections (like tables) in the chosen database -> column "collection".
    target = _resolve_database(client, db, params)
    return _rows_from_strings(target.list_collection_names(), "collection")


def _act_list_indexes(db, client, params):
    # ACTION "list_indexes": needs "collection"; lists that collection's indexes.
    _require(params, "collection")
    target = _resolve_database(client, db, params)
    return _rows_from_docs(list(target[params["collection"]].list_indexes()))


def _act_db_stats(db, client, params):
    # ACTION "db_stats": runs MongoDB's `dbStats` command (size, object counts) for the database.
    target = _resolve_database(client, db, params)
    return _rows_from_dict(target.command("dbStats"))


def _act_collection_stats(db, client, params):
    # ACTION "collection_stats": needs "collection"; runs `collStats` (size, document count ...).
    _require(params, "collection")
    target = _resolve_database(client, db, params)
    return _rows_from_dict(target.command("collStats", params["collection"]))


def _act_server_status(db, client, params):
    # ACTION "server_status": runs `serverStatus` on the admin database (connections, memory, uptime ...).
    return _rows_from_dict(client.admin.command("serverStatus"))


def _act_replica_status(db, client, params):
    # ACTION "replica_status": replica-set health. Shows one row per member with
    # name, state, health and uptime. If there are no members, shows the raw text instead.
    result = client.admin.command("replSetGetStatus")
    members = result.get("members", [])
    if not members:
        return ["result"], [(str(result),)]
    columns = ["name", "stateStr", "health", "uptime"]
    rows = [(m.get("name", ""), m.get("stateStr", ""), m.get("health", 0), m.get("uptime", 0))
            for m in members]
    return columns, rows


def _act_current_ops(db, client, params):
    # ACTION "current_ops": operations running on the server right now (`currentOp` -> "inprog" list).
    result = client.admin.command("currentOp")
    return _rows_from_docs(result.get("inprog", []))


def _act_server_version(db, client, params):
    # ACTION "server_version": MongoDB version and git build id (`buildInfo`).
    info = client.admin.command("buildInfo")
    return ["version", "gitVersion"], [(info.get("version", ""), info.get("gitVersion", ""))]


def _act_count_documents(db, client, params):
    # ACTION "count_documents": needs "collection"; optional "filter". Returns one number.
    # The filter is scanned first so blocked operators ($where, $out ...) are rejected.
    _require(params, "collection")
    target = _resolve_database(client, db, params)
    filt = params.get("filter") or {}
    bad = _scan_for_blocked_operators(filt)
    if bad:
        raise MongoActionError(f"Blocked operator in filter: {bad}")
    count = target[params["collection"]].count_documents(filt)
    return ["count"], [(count,)]


def _act_find(db, client, params):
    # ACTION "find": needs "collection"; optional "filter", "projection" (which fields),
    # "sort" and "limit". The result is always capped by _clamp_limit (max MAX_ROW_LIMIT rows).
    _require(params, "collection")
    target = _resolve_database(client, db, params)
    filt = params.get("filter") or {}
    projection = params.get("projection") or None
    # Reject forbidden operators in the filter or projection.
    bad = _scan_for_blocked_operators(filt) or _scan_for_blocked_operators(projection or {})
    if bad:
        raise MongoActionError(f"Blocked operator in filter/projection: {bad}")
    cursor = target[params["collection"]].find(filt, projection)
    sort = params.get("sort")
    if sort:
        # "sort" is a dict like {"field": 1}; pymongo wants a list of (field, direction) pairs.
        cursor = cursor.sort(list(sort.items()))
    cursor = cursor.limit(_clamp_limit(params.get("limit")))
    return _rows_from_docs(list(cursor))


def _act_aggregate(db, client, params):
    # ACTION "aggregate": needs "collection" and "pipeline" (a list of stages).
    # Every stage is scanned for blocked operators; a $limit stage is added if the AI forgot one.
    _require(params, "collection", "pipeline")
    target = _resolve_database(client, db, params)
    pipeline = params["pipeline"]
    if not isinstance(pipeline, list):
        raise MongoActionError("'pipeline' must be a list of stage objects.")
    bad = _scan_for_blocked_operators(pipeline)
    if bad:
        raise MongoActionError(f"Blocked stage/operator in pipeline: {bad}")
    # Enforce a row cap even when the AI's own pipeline has no $limit stage.
    if not any(isinstance(stage, dict) and "$limit" in stage for stage in pipeline):
        pipeline = pipeline + [{"$limit": _clamp_limit(params.get("limit"))}]
    cursor = target[params["collection"]].aggregate(pipeline)
    return _rows_from_docs(list(cursor))


def _act_profile_slow_queries(db, client, params):
    # ACTION "profile_slow_queries": reads the `system.profile` collection (needs MongoDB profiling
    # turned on) for operations slower than "min_millis" (default 100 ms), slowest first.
    target = _resolve_database(client, db, params)
    min_ms = params.get("min_millis", 100)
    limit = _clamp_limit(params.get("limit"))
    cursor = target.system.profile.find(
        {"millis": {"$gt": min_ms}},
        {"ns": 1, "op": 1, "millis": 1, "ts": 1}
    ).sort("millis", -1).limit(limit)
    return _rows_from_docs(list(cursor))


# The whitelist. Nothing not listed here can ever execute — this is the
# entire attack surface, and it is read-only by construction.
# WHAT: maps the action name the AI writes (left) to the Python function that runs it (right).
# READ BY: validate_action() (is the name allowed?) and execute_action() (which function to call).
ALLOWED_ACTIONS = {
    "list_databases": _act_list_databases,
    "list_collections": _act_list_collections,
    "list_indexes": _act_list_indexes,
    "db_stats": _act_db_stats,
    "collection_stats": _act_collection_stats,
    "server_status": _act_server_status,
    "replica_status": _act_replica_status,
    "current_ops": _act_current_ops,
    "server_version": _act_server_version,
    "count_documents": _act_count_documents,
    "find": _act_find,
    "aggregate": _act_aggregate,
    "profile_slow_queries": _act_profile_slow_queries,
}


def parse_action(query_text: Any) -> dict:
    """Parse incoming query text/object as a JSON action object.

    WHAT: turns the AI's text into a Python dict and checks it has an "action" field.
    INPUTS: query_text - JSON text (or already a dict, which is returned as is).
    RETURNS: the action dict. RAISES: MongoActionError if it is not valid JSON, not an object,
    or has no "action" key. CALLED BY: validate_query() and execute_action()."""
    # Already a dict -> nothing to parse.
    if isinstance(query_text, dict):
        return query_text
    try:
        # json.loads converts JSON text into Python objects.
        action = json.loads(query_text)
    except (json.JSONDecodeError, TypeError) as e:
        raise MongoActionError(
            "MongoDB commands must be a single JSON object naming an action, "
            f'e.g. {{"action": "list_databases"}} — got invalid JSON ({e}). '
            "Do not write Python or mongosh code."
        )
    if not isinstance(action, dict):
        raise MongoActionError("MongoDB command must be a JSON object, not a list or scalar.")
    if "action" not in action:
        raise MongoActionError('MongoDB command JSON must include an "action" field.')
    return action


def validate_action(action: dict) -> Tuple[bool, str]:
    """WHAT: checks an action dict is allowed: the name is in ALLOWED_ACTIONS and its
    "filter"/"projection"/"pipeline" contain no blocked operators.
    RETURNS: (True, "") if fine, otherwise (False, "reason text").
    CALLED BY: validate_query() (for MongoDB) and execute_action()."""
    name = action.get("action")
    if name not in ALLOWED_ACTIONS:
        return False, (f"Unknown or blocked action: {name!r}. Allowed actions: "
                        f"{', '.join(sorted(ALLOWED_ACTIONS))}.")
    for key in ("filter", "projection", "pipeline"):
        if key in action:
            bad = _scan_for_blocked_operators(action[key])
            if bad:
                return False, f"Blocked operator '{bad}' in '{key}'."
    return True, ""


def execute_action(query_text: Any, db, client) -> Tuple[List[str], List[tuple]]:
    """Entry point used by MongoDBConnector.execute_query. Parses, validates,
    and dispatches — the only path by which a Mongo action can ever run.

    INPUTS: query_text - the AI's JSON; db - default Database; client - MongoClient.
    RETURNS: (columns, rows) table. RAISES: MongoActionError on any problem.
    AFFECTS: runs ONE read-only command on the monitored MongoDB server (network call)."""
    action = parse_action(query_text)
    ok, reason = validate_action(action)
    if not ok:
        raise MongoActionError(reason)
    # Look up the function for this action name and run it.
    handler = ALLOWED_ACTIONS[action["action"]]
    try:
        return handler(db, client, action)
    except MongoActionError:
        # Our own friendly errors pass through unchanged.
        raise
    except Exception as e:
        # Any other failure (network, permissions ...) is wrapped so the AI gets a readable message.
        raise MongoActionError(f"MongoDB action '{action['action']}' failed: {e}")


# ============================================================================
# SECTION: formerly app/security/query_validator.py
# ----------------------------------------------------------------------------
# WHAT: checks SQL text written by the AI (Oracle / SQL Server) is read-only, and adds a
#       row limit. For MongoDB it hands over to the whitelist section above.
# CALLED BY: app/ai.py (QueryEngine) before any AI query is run on a monitored database.
# ============================================================================
# List of compiled regular expressions; each matches ONE forbidden SQL word (INSERT, DROP, ...).
# \b means "word boundary" so e.g. UPDATE matches the word but not "UPDATED_AT". IGNORECASE = any letter case.
# READ BY: validate_query(). To forbid another word, add a pattern here.
BLOCKED_PATTERNS = [re.compile(p, re.IGNORECASE) for p in [
    r'\bINSERT\b', r'\bUPDATE\b', r'\bDELETE\b', r'\bDROP\b',
    r'\bCREATE\b', r'\bALTER\b', r'\bTRUNCATE\b', r'\bMERGE\b',
    r'\bEXEC\b', r'\bEXECUTE\b', r'\bSHUTDOWN\b', r'\bKILL\b',
    r'\bGRANT\b', r'\bREVOKE\b', r'\bDENY\b',
    r'\bxp_cmdshell\b', r'\bsp_executesql\b', r'\bOPENROWSET\b',
    r'\bBULK\s+INSERT\b', r'\bSELECT\s+INTO\b',
]]

# The first word a query must start with, per database type. Only a "default" entry exists, so every
# database type uses that one set.
# READ BY: validate_query().
# NOTE (observed, not changed): "EXEC SP_HELP" can never match, because only the FIRST word
# ("EXEC") is compared and EXEC is already rejected by BLOCKED_PATTERNS.
ALLOWED_STARTS_BY_DB = {
    "default": {"SELECT", "WITH", "EXPLAIN", "SHOW", "DESCRIBE",
                "DESC", "PRAGMA", "CALL", "EXEC SP_HELP", "DBCC"},
}


def validate_query(sql: str, db_type: str = None) -> Tuple[bool, str]:
    """WHAT: decides whether an AI-written query may run.
    INPUTS: sql - the query text; db_type - "oracle", "mssql", "mongodb" ... (or None).
    RETURNS: (True, "") if allowed, else (False, "reason") - the reason is shown/sent back to the AI.
    AFFECTS: nothing (pure check). CALLED BY: app/ai.py before running a query."""
    # Empty text is never valid.
    if not sql or not str(sql).strip():
        return False, "Query is empty."

    # v4.1.7: MongoDB no longer takes freeform SQL-like text at all — it
    # takes a JSON object naming a whitelisted, read-only action (see
    # the MongoDB section at the top of this file (formerly mongo_actions)). None of the SQL keyword-blocklist or
    # "must start with SELECT/..." checks below make sense for that, so
    # Mongo is validated entirely through the action whitelist instead: only
    # actions on that list can ever run, so there's nothing here to blocklist.
    # This is a MongoDB-only branch — Oracle/MSSQL validation below this
    # block is completely unchanged.
    if (db_type or "").lower() == "mongodb":
        try:
            action = parse_action(sql)
        except MongoActionError as e:
            return False, str(e)
        return validate_action(action)

    # --- SQL-family validation (Oracle, MSSQL, ...) — unchanged ---
    # Step 1: reject the query if ANY forbidden word appears anywhere in the text.
    for pattern in BLOCKED_PATTERNS:
        match = pattern.search(sql)
        if match:
            kw = match.group().upper()
            return False, f"Blocked keyword: {kw}. Only read-only queries are permitted."
    # NOTE (observed, not changed): the search covers the whole text, including text inside quotes,
    # so a harmless query like  SELECT 'update' FROM dual  is also blocked.

    # Step 2: pick the set of allowed first words for this database type (falls back to "default").
    allowed = ALLOWED_STARTS_BY_DB.get((db_type or "").lower(), ALLOWED_STARTS_BY_DB["default"])

    # Step 3: grab the first word of the query (letters/digits/underscore after optional spaces).
    match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)", sql)
    first_word = match.group(1).upper() if match else ""

    # Step 4: the first word must be in the allowed set (DBCC... commands are also accepted).
    if first_word not in allowed and not first_word.startswith("DBCC"):
        return False, f"Query must start with {'/'.join(sorted(allowed))}. Got: {first_word or sql.strip()[:30]}"

    return True, ""


def add_row_limit(sql: str, db_type: str, limit: int = 1000) -> str:
    """Add row limit if not already present.

    WHAT: makes sure a query cannot return an unlimited number of rows.
    INPUTS: sql - query text; db_type - "oracle", "mssql" or "mongodb"; limit - max rows (default 1000).
    RETURNS: the (possibly rewritten) query text. Oracle gets FETCH FIRST n ROWS ONLY appended,
    SQL Server gets SELECT TOP n, MongoDB gets its JSON "limit" field set/clamped.
    CALLED BY: app/ai.py, after validate_query() and before the query runs."""
    db_type = db_type.lower()

    if db_type == "mongodb":
        # v4.1.7: no more string concatenation onto Python code (the old
        # `sql.rstrip(")") + f".limit({limit})"` only ever made sense when
        # `sql` was a pymongo expression). The query is now a JSON action
        # object, so set/clamp its "limit" field directly instead. Actions
        # with no notion of a row limit (list_databases, server_status, ...)
        # are left untouched.
        # NOTE (observed, not changed): the `limit` argument is ignored for MongoDB; the
        # DEFAULT_ROW_LIMIT / MAX_ROW_LIMIT constants are used instead. The `import json` below
        # repeats the import at the top of the file (harmless).
        import json
        try:
            action = json.loads(sql)
        except (json.JSONDecodeError, TypeError):
            return sql  # validate_query() already rejects invalid JSON before this runs
        if not isinstance(action, dict):
            return sql
        try:
            current = int(action.get("limit"))
        except (TypeError, ValueError):
            current = None
        # Missing/zero/negative -> default (100); too big -> capped at 1000; otherwise keep.
        action["limit"] = DEFAULT_ROW_LIMIT if not current or current <= 0 else min(current, MAX_ROW_LIMIT)
        return json.dumps(action)

    # SQL databases: work on an upper-case copy (without trailing ";") just to look for existing limits.
    sql_upper = sql.upper().strip().rstrip(";")
    if db_type == "oracle":
        # Oracle: append "FETCH FIRST n ROWS ONLY" unless a limit (FETCH FIRST / ROWNUM) is already there.
        if "FETCH FIRST" not in sql_upper and "ROWNUM" not in sql_upper:
            return sql.rstrip(";") + f"\nFETCH FIRST {limit} ROWS ONLY"
    elif db_type == "mssql":
        # SQL Server: turn the first "SELECT" into "SELECT TOP n" unless TOP already exists.
        if "TOP " not in sql_upper and "SELECT" in sql_upper:
            sql = re.sub(r'\bSELECT\b', f'SELECT TOP {limit}', sql, count=1, flags=re.IGNORECASE)

    return sql


# ============================================================================
# SECTION: formerly app/utils/data_sanitizer.py
# ----------------------------------------------------------------------------
# WHAT: hides sensitive data (masks it with *) in query results before they are shown or sent
#       to the AI. Masks by COLUMN NAME (e.g. "password") and by VALUE shape (card / SSN numbers).
# CALLED BY: format_result() below, which app/ai.py uses for every AI query result.
# ============================================================================
# Column names that should be masked
# (these are regex fragments; a column is sensitive if its name CONTAINS one of them, any letter case.
#  `.?` means "an optional single character", so credit.?card matches credit_card and creditcard.)
# READ BY: SENSITIVE_PATTERNS just below. To mask another column type, add a word here.
SENSITIVE_COLUMN_PATTERNS = [
    r'password', r'passwd', r'pwd', r'secret', r'token',
    r'ssn', r'social.?security', r'credit.?card', r'card.?number',
    r'cvv', r'pin\b', r'private.?key', r'api.?key',
    r'email', r'phone', r'mobile', r'salary', r'dob',
    r'date.?of.?birth', r'national.?id', r'passport',
]

# The same list, compiled once into regex objects so searching is fast. READ BY: is_sensitive_column().
SENSITIVE_PATTERNS = [re.compile(p, re.IGNORECASE) for p in SENSITIVE_COLUMN_PATTERNS]

# Value masking patterns (even if column name isn't caught)
# Each item is (pattern, replacement text). READ BY: mask_value_patterns().
VALUE_PATTERNS = [
    (re.compile(r'\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b'), '****-****-****-****'),  # CC
    (re.compile(r'\b\d{3}-\d{2}-\d{4}\b'), '***-**-****'),  # SSN
]


def is_sensitive_column(col_name: str) -> bool:
    """WHAT: True if the column name contains any word from SENSITIVE_COLUMN_PATTERNS.
    CALLED BY: sanitize_results()."""
    for p in SENSITIVE_PATTERNS:
        if p.search(col_name):
            return True
    return False


def mask_value(value) -> str:
    """WHAT: hides a whole value, keeping only its first and last character (e.g. "secret" -> "s****t").
    Values of 2 characters or fewer become "***"; None stays None.
    CALLED BY: sanitize_results() for cells in sensitive columns."""
    if value is None:
        return None
    s = str(value)
    if len(s) <= 2:
        return "***"
    return s[0] + "*" * (len(s) - 2) + s[-1]


def mask_value_patterns(value) -> str:
    """WHAT: replaces credit-card-like and SSN-like numbers found INSIDE a value with ****.
    Everything else in the value is kept. The result is returned as text (None stays None).
    CALLED BY: sanitize_results() for cells in non-sensitive columns."""
    if value is None:
        return None
    s = str(value)
    for pattern, replacement in VALUE_PATTERNS:
        s = pattern.sub(replacement, s)
    return s


def sanitize_results(columns: List[str], rows: List[tuple]) -> Tuple[List[str], List[tuple], List[str]]:
    """
    Mask sensitive columns. Returns (columns, sanitized_rows, masked_column_names).

    INPUTS: columns - list of column names; rows - list of row tuples.
    AFFECTS: builds new rows (does not change the originals). Note that every value in
    the returned rows is converted to text by the masking helpers.
    CALLED BY: format_result().
    """
    if not columns:
        return columns, rows, []

    # Which column names are sensitive, and at which positions (indices) they are in the row.
    masked_cols = [c for c in columns if is_sensitive_column(c)]
    sensitive_indices = {i for i, c in enumerate(columns) if is_sensitive_column(c)}

    if not sensitive_indices:
        # Still run value-pattern masking
        clean_rows = []
        for row in rows:
            clean_rows.append(tuple(mask_value_patterns(v) for v in row))
        return columns, clean_rows, []

    # Some columns are sensitive: fully mask those cells, pattern-mask the rest.
    clean_rows = []
    for row in rows:
        new_row = []
        for i, val in enumerate(row):
            if i in sensitive_indices:
                new_row.append(mask_value(val))
            else:
                new_row.append(mask_value_patterns(val))
        clean_rows.append(tuple(new_row))

    return columns, clean_rows, masked_cols


def truncate_rows(rows: List[tuple], max_rows: int = 1000) -> List[tuple]:
    """WHAT: keeps only the first `max_rows` rows (default 1000). CALLED BY: format_result()."""
    return rows[:max_rows]


def format_result(query: str, purpose: str, columns: List[str],
                  rows: List[tuple]) -> dict:
    """Full sanitize + format pipeline for Query Engine output.

    WHAT: cuts the rows to 1000, masks sensitive data, and packs everything in one dict.
    INPUTS: query - the query text that was run; purpose - why the AI ran it; columns / rows - the raw result.
    RETURNS: dict with keys query, purpose, columns, rows (list of lists), row_count, masked_columns.
    CALLED BY: app/ai.py (QueryEngine) - this dict is what the AI and RCA reports see."""
    rows = truncate_rows(rows)
    columns, rows, masked = sanitize_results(columns, rows)
    return {
        "query": query,
        "purpose": purpose,
        "columns": columns,
        "rows": [list(r) for r in rows],
        "row_count": len(rows),
        "masked_columns": masked
    }


# ============================================================================
# SECTION: formerly app/core/security.py
# ----------------------------------------------------------------------------
# WHAT: user login, in-memory sessions, password hashing, role-based access (RBAC) and the
#       first-run admin account.
# CALLED BY: ui/login_window.py (login), ui/app_window.py (menu permissions / logout), main.py (seed).
# ============================================================================
# Logger for this file; messages go to the application log. __name__ is this module's name.
logger = setup_logger(__name__)

# In-memory session store: {token: {user_id, username, role, expires_at}}
# WHAT: dictionary of logged-in sessions, kept only in RAM (everyone is logged out when the app closes).
# READ/WRITTEN BY: create_session, invalidate_session, get_current_user.
_sessions: Dict[str, dict] = {}
# The token of the user who is logged in right now in this app window (None = nobody).
# This is a desktop app, so there is just ONE current user at a time.
_current_token: Optional[str] = None


# ── Password hashing ──────────────────────────────────────────

def hash_password(plaintext: str) -> str:
    """WHAT: turns a plain password into a bcrypt hash (a scrambled text that cannot be reversed).
    The hash is what gets stored in users.password_hash - never the real password.
    INPUTS: plaintext. RETURNS: hash string.
    CALLED BY: seed_admin_user() and ui/users_roles_panel.py (create user / reset password)."""
    # bcrypt is imported here (lazy import) so the app starts a bit faster.
    import bcrypt
    # gensalt(rounds=12) makes a random salt; 12 = how slow/strong the hashing is.
    return bcrypt.hashpw(plaintext.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(plaintext: str, hashed: str) -> bool:
    """WHAT: checks a typed password against a stored bcrypt hash.
    RETURNS: True if it matches; False if it does not, or if anything goes wrong (bad hash etc.).
    CALLED BY: authenticate()."""
    import bcrypt
    try:
        return bcrypt.checkpw(plaintext.encode(), hashed.encode())
    except Exception:
        return False


# ── Session management ────────────────────────────────────────

def create_session(user_id: int, username: str, role: str) -> str:
    """WHAT: registers a new logged-in session in memory and makes it the current one.
    INPUTS: user_id, username, role (role NAME such as "ADMINISTRATOR").
    RETURNS: a random token string. The session expires after config.SESSION_TIMEOUT_HOURS (default 8).
    AFFECTS: writes the module variables _sessions and _current_token (no database).
    CALLED BY: authenticate() after a successful login."""
    # Lazy import of settings (inside the function) - avoids loading config until needed.
    from app.config import config
    # `global` lets this function change the module-level variable _current_token.
    global _current_token
    token = str(uuid.uuid4())
    expires = datetime.utcnow() + timedelta(hours=config.SESSION_TIMEOUT_HOURS)
    _sessions[token] = {
        "user_id": user_id,
        "username": username,
        "role": role,
        "expires_at": expires
    }
    _current_token = token
    return token


def invalidate_session(token: Optional[str] = None):
    """WHAT: logs out - removes the session (the given token, or the current one) from memory.
    AFFECTS: _sessions and _current_token; afterwards get_current_user() returns None.
    CALLED BY: ui/app_window.py (Logout) and get_current_user() when a session has expired."""
    global _current_token
    t = token or _current_token
    if t and t in _sessions:
        del _sessions[t]
    _current_token = None


def get_current_user() -> Optional[dict]:
    """WHAT: tells who is logged in right now.
    RETURNS: the session dict {user_id, username, role, expires_at}, or None if nobody is logged in
    or the session has expired (an expired session is removed automatically).
    AFFECTS: nothing except the auto-removal above. CALLED BY: many screens, has_permission(), log_action()."""
    if not _current_token:
        return None
    session = _sessions.get(_current_token)
    if not session:
        return None
    if datetime.utcnow() > session["expires_at"]:
        invalidate_session(_current_token)
        return None
    return session


# ── Admin seed ────────────────────────────────────────────────

def seed_admin_user():
    """WHAT: on the very first run, creates the first administrator account.
    Does nothing if ANY user already exists, or if the "ADMINISTRATOR" role is missing.
    The username/password come from config.ADMIN_USER / config.ADMIN_PASS (env DBWATCH_ADMIN_USER /
    DBWATCH_ADMIN_PASS; defaults "admin" / "ChangeMe123!").
    READS: table users (count), table roles. WRITES: one new row in table users (password stored hashed).
    CALLED BY: main.py at start-up (after init_db() has created the roles)."""
    # Lazy imports (inside the function) keep start-up fast and avoid circular imports.
    from app.config import config
    from app.database import get_session
    from app.database import User
    from app.database import Role

    # Open a short-lived database session; it closes automatically when the `with` block ends.
    with get_session() as session:
        # SELECT COUNT(*) FROM users
        count = session.query(User).count()
        if count > 0:
            return

        # Find the role row named ADMINISTRATOR (first match or None).
        admin_role = session.query(Role).filter_by(name="ADMINISTRATOR").first()
        if not admin_role:
            return

        # Build the new user row (not saved yet).
        admin = User(
            username=config.ADMIN_USER,
            password_hash=hash_password(config.ADMIN_PASS),
            full_name="System Administrator",
            role_id=admin_role.id,
            is_active=True,
            created_at=datetime.utcnow()
        )
        # Add it to the session and commit = actually INSERT it into the users table.
        session.add(admin)
        session.commit()
        logger.info(f"Admin user '{config.ADMIN_USER}' created.")


# ── Login ─────────────────────────────────────────────────────

def authenticate(username: str, password: str) -> tuple[bool, str, Optional[dict]]:
    """
    Returns (success, message, user_dict).
    Handles lockout, wrong password, inactive account.

    WHAT: the login check used by the Login screen.
    INPUTS: username and password as typed.
    RETURNS: (True, "Login successful.", {user_id, username, role, permissions, token})
             or (False, "reason shown to the user", None).
    READS: table users (by username), table roles (the user's role and its permissions_json).
    WRITES: table users - login_attempts, locked_until, last_login. Also creates the in-memory session.
    RULES: config.MAX_LOGIN_ATTEMPTS wrong passwords lock the account for config.LOCKOUT_MINUTES.
    CALLED BY: ui/login_window.py when the Login button is pressed.
    """
    from app.config import config
    from app.database import get_session
    from app.database import User
    from app.database import Role

    with get_session() as session:
        # SELECT * FROM users WHERE username = ... (first match or None).
        user = session.query(User).filter_by(username=username).first()
        if not user:
            return False, "Invalid username or password.", None

        if not user.is_active:
            return False, "Account is disabled. Contact administrator.", None

        # Check lockout
        # If the lock time is still in the future, tell the user how many minutes remain (rounded up).
        if user.locked_until and datetime.utcnow() < user.locked_until:
            remaining = int((user.locked_until - datetime.utcnow()).total_seconds() / 60) + 1
            return False, f"Account locked. Try again in {remaining} minute(s).", None

        # Wrong password: count the failure; lock the account when the limit is reached.
        if not verify_password(password, user.password_hash):
            user.login_attempts = (user.login_attempts or 0) + 1
            if user.login_attempts >= config.MAX_LOGIN_ATTEMPTS:
                user.locked_until = datetime.utcnow() + timedelta(minutes=config.LOCKOUT_MINUTES)
                user.login_attempts = 0
                session.commit()
                return False, f"Too many failed attempts. Account locked for {config.LOCKOUT_MINUTES} minutes.", None
            # commit() saves the increased counter to the database.
            session.commit()
            remaining = config.MAX_LOGIN_ATTEMPTS - user.login_attempts
            return False, f"Invalid password. {remaining} attempt(s) remaining.", None

        # Success
        # Reset the failure counter / lock and remember the login time.
        user.login_attempts = 0
        user.locked_until = None
        user.last_login = datetime.utcnow()
        session.commit()

        # Load the user's role; fall back to "VIEWER" if the role row is missing.
        role = session.query(Role).filter_by(id=user.role_id).first()
        role_name = role.name if role else "VIEWER"
        # permissions_json holds a JSON list of permission names, e.g. ["run_queries", ...].
        perms = json.loads(role.permissions_json) if role and role.permissions_json else []

        # Start the in-memory session and return the user details to the UI.
        token = create_session(user.id, user.username, role_name)
        return True, "Login successful.", {
            "user_id": user.id,
            "username": user.username,
            "role": role_name,
            "permissions": perms,
            "token": token
        }


# ── RBAC ──────────────────────────────────────────────────────
# RBAC = role-based access control: what a user may do depends on the permissions of their role.

def has_permission(permission: str) -> bool:
    """WHAT: True if the logged-in user may do `permission` (e.g. "manage_users").
    INPUTS: permission name. RETURNS: bool. ADMINISTRATOR always gets True; nobody logged in -> False.
    READS: table roles (permissions_json of the user's role). Any error -> False (safe default).
    CALLED BY: ui/app_window.py and other screens to show/hide buttons and menu items."""
    from app.database import get_session
    from app.database import Role

    user = get_current_user()
    if not user:
        return False
    if user["role"] == "ADMINISTRATOR":
        return True

    try:
        with get_session() as session:
            role = session.query(Role).filter_by(name=user["role"]).first()
            if not role:
                return False
            perms = json.loads(role.permissions_json or "[]")
            return permission in perms
    except Exception:
        return False


def _get_user_permissions() -> set:
    """Return the full set of permission strings for the current user.
    Single DB read — call once and cache the result in the caller.

    READS: table roles (non-admin users only). RETURNS: a set of permission names (empty if not logged in).
    CALLED BY: ui/app_window.py (decides which sidebar screens to show)."""
    user = get_current_user()
    if not user:
        return set()
    if user["role"] == "ADMINISTRATOR":
        # Admin has everything — return all known permissions
        # NOTE: this hard-coded list must be kept in sync with the permissions offered in the
        # role editor (ui/users_roles_panel.py) when a new permission is introduced.
        return {
            "manage_users", "manage_roles", "manage_databases", "manage_folders",
            "manage_agents", "manage_scheduling", "manage_health_checks",
            "manage_ai_config", "manage_settings", "view_audit_log",
            "run_queries", "use_ai_chat", "run_rca", "view_rca",
            "generate_reports", "view_reports", "view_dashboards",
            "view_alerts", "acknowledge_alerts", "manage_security"
        }
    try:
        from app.database import get_session
        from app.database import Role
        with get_session() as session:
            role = session.query(Role).filter_by(name=user["role"]).first()
            if role:
                # json.loads turns the stored JSON text into a list; set() removes duplicates.
                return set(json.loads(role.permissions_json or "[]"))
    except Exception:
        pass
    return set()


# ============================================================================
# SECTION: formerly app/security/audit_logger.py
# ----------------------------------------------------------------------------
# WHAT: one function that records "who did what" in the audit log table.
# The rows appear on the Audit Log screen.
# ============================================================================


def log_action(action: str, details: str = "", username: str = None):
    """WHAT: writes one audit entry (login, logout, database added, agent started ...).
    INPUTS: action - short action name (also used to guess category/severity);
            details - free text (cut to 2000 characters); username - defaults to the logged-in user, or "system".
    WRITES: one new row in table audit_events (model AuditEvent): username, action, category, severity,
            details, created_at. category/severity are worked out by infer_category/infer_severity (app/database.py).
    RETURNS: nothing. It NEVER raises: if saving fails, the error is only written to the app log.
    CALLED BY: login/logout (ui), database panel, agents, AI/RCA code and others."""
    try:
        from app.database import get_session
        from app.database import AuditEvent, infer_category, infer_severity

        # No username given -> use the current user (or "system" for background work).
        if not username:
            user = get_current_user()
            username = user["username"] if user else "system"

        with get_session() as session:
            # Build the row, add it, and commit (= INSERT INTO audit_events ...).
            entry = AuditEvent(
                username=username,
                action=action,
                category=infer_category(action),
                severity=infer_severity(action),
                details=details[:2000],
                created_at=datetime.utcnow()
            )
            session.add(entry)
            session.commit()
    except Exception as e:
        logger.error(f"Audit log failed: {e}")
