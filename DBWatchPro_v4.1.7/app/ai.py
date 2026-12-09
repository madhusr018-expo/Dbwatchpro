"""
app/ai.py  --  everything about talking to AI models and using them to investigate alerts

PURPOSE:
    This file holds (1) small client classes that send chat messages to different AI providers
    (Azure AI Foundry, OpenAI, Anthropic, Gemini, Ollama), (2) AIManager which picks the active
    provider, (3) the prompt texts and helper functions that build the messages we send to the AI,
    (4) QueryEngine which safely runs the SQL / MongoDB actions the AI proposes against a monitored
    database, (5) the starter knowledge-base rows, and (6) RCAOrchestrator, which runs the multi-round
    "Root Cause Analysis" loop: ask AI for queries -> run them -> show results to AI -> repeat -> final report.

WHERE IT FITS:
    Backend layer (no screens here). The user sees its results in: the Alerts screen (the button that starts
    an RCA), the RCA Reports screen (the saved report), the AI DBA Chat screen (chat + query running), and
    Settings -> AI Configuration (choose backend / test connection).

IMPORTS (our files):
    app.config   -> `config` (API keys, endpoints, saved settings) and `setup_logger` (log messages).
    app.security -> validate_query (block unsafe queries), add_row_limit (cap rows returned),
                    format_result (mask sensitive columns + shape the result), log_action (write audit log).
    Lazy imports inside functions (done late on purpose, to start faster / avoid circular imports):
    app.database (get_session, DbConnection, RcaReport, Alert, MetricSnapshot, KnowledgeBase),
    app.connectors (get_connector), app.services (send_rca_notification).

IMPORTS (packages):
    threading -> run a query in a helper thread so we can give up after a timeout.
    json      -> convert Python data to/from JSON text (AI replies, saved report columns).
    re        -> regular expressions, used to cut the JSON out of an AI reply.
    typing    -> type hints only (List, Dict, Optional, Callable); they do not change behaviour.
    datetime  -> timestamps (created_at / completed_at of an RCA report).
    openai, anthropic, google.generativeai, requests, azure.identity -> the real provider SDKs,
        each imported lazily only when that provider is actually used.

USED BY:
    main.py (seed_knowledge_base at start-up), ui/alert_panel.py (get_rca_orchestrator),
    ui/settings_panel.py (get_ai_manager, BACKENDS), ui/ai_dba_chat_panel.py (get_ai_manager,
    build_chat_system_prompt, get_query_engine).

TOUCHES:
    Network: the chosen AI provider's API (Ollama: local http server). Monitored databases: through
    QueryEngine -> app.connectors. Local SQLite tables: app_config (key "ai_backend"), db_connections (read),
    metric_snapshots (read), rca_reports (write), alerts (write rca_report_id), knowledge_base (seed),
    audit log (via log_action). Teams notification after an RCA completes (app.services).
    Settings used: AZURE_FOUNDRY_ENDPOINT / _API_KEY / _DEPLOYMENT, OPENAI_API_KEY, ANTHROPIC_API_KEY,
    GEMINI_API_KEY, OLLAMA_URL, OLLAMA_MODEL (all read from `config`).

IF YOU WANT TO CHANGE ...:
    - Add a new AI provider: write a new XxxClient class (chat / is_configured / test), add its name to
      BACKENDS, and add an `elif` in AIManager._get_client and a row in AIManager.get_all_status.
    - Change which model is used: edit the model name inside that provider's chat() method
      (OpenAI "gpt-4o", Anthropic "claude-sonnet-4-6", Gemini "gemini-1.5-pro"); Azure and Ollama read theirs from config.
    - Change what the AI is told: edit SYSTEM_PROMPTS / RCA_FINAL_PROMPT (carefully: the {rounds} placeholder
      and doubled {{ }} braces are required by Python's format()).
    - Change how many investigation rounds RCA does: MAX_ROUNDS. Change query timeout: QueryEngine.TIMEOUT.
"""
# threading: lets QueryEngine run a database query in a helper thread with a timeout.
import threading
# json: encode/decode JSON (AI replies, report columns). re: regular expressions to pull JSON out of AI text.
import json
import re
# Type hints only (documentation for readers/IDEs); they do not change how the code runs.
from typing import List, Dict, Optional, Callable
# datetime: current UTC time for RCA report created_at / completed_at.
from datetime import datetime
# config = global settings object (API keys, endpoints, DB-saved settings); setup_logger = creates a log writer.
from app.config import config, setup_logger
# Safety helpers used by QueryEngine: validate_query (is it read-only?), add_row_limit (cap rows),
# format_result (mask sensitive data, build result dict), log_action (write an audit-log entry).
from app.security import validate_query, add_row_limit, format_result, log_action


# ============================================================================
# SECTION: formerly app/ai/azure_ai.py
# ============================================================================
# This section: the client for Azure AI Foundry (the default AI provider). It also creates the module `logger`.
# WHAT: `logger` writes messages to the app log file; used by every class in this file.
logger = setup_logger(__name__)


class AzureAIClient:
    # WHAT: Talks to Azure AI Foundry using the OpenAI Python SDK and the "Responses" API.
    # Main methods: _get_client (build/cache SDK client), _flatten_messages, chat, is_configured, test.
    # CALLED BY: AIManager._get_client creates it when the saved backend is "azure".
    def __init__(self):
        # Cached SDK client (None until first use) so we do not re-authenticate on every call.
        self._client = None
        self._auth_mode = None  # "api_key" or "az_cli"


    def _get_client(self):
        # WHAT: builds (once) and returns the OpenAI-SDK client pointed at the Azure endpoint.
        # READS: config.AZURE_FOUNDRY_ENDPOINT and config.AZURE_FOUNDRY_API_KEY.
        # RETURNS: the SDK client object. CALLED BY: self.chat().
        # Re-use the cached client if we already made one.
        if self._client:
            return self._client
        # Lazy import: the openai package is only loaded if Azure is really used.
        from openai import OpenAI

        # If an API key was entered in Settings, use it; otherwise fall back to the Azure CLI login.
        if config.AZURE_FOUNDRY_API_KEY.strip():
            # Static API key mode
            self._auth_mode = "api_key"
            self._client = OpenAI(
                base_url=config.AZURE_FOUNDRY_ENDPOINT,
                api_key=config.AZURE_FOUNDRY_API_KEY
            )
        else:
            # az login / DefaultAzureCredential mode
            # azure.identity finds the credentials of whoever ran `az login` and turns them into tokens.
            from azure.identity import DefaultAzureCredential, get_bearer_token_provider
            self._auth_mode = "az_cli"
            token_provider = get_bearer_token_provider(
                DefaultAzureCredential(),
                "https://ai.azure.com/.default"
            )
            self._client = OpenAI(
                base_url=config.AZURE_FOUNDRY_ENDPOINT,
                api_key=token_provider
            )
        return self._client

    @staticmethod
    def _flatten_messages(messages: List[Dict]) -> str:
        """Flatten a chat-style messages list into a single transcript
        string for the Responses API's 'input' parameter.

        INPUTS: list of {"role": ..., "content": ...} dicts. RETURNS: one text string like "[SYSTEM]\n...".
        AFFECTS: nothing (pure text formatting). CALLED BY: self.chat().
        """
        # Each message becomes "[ROLE]" + newline + its text; they are joined with blank lines below.
        parts = []
        for m in messages:
            role = m.get("role", "user").upper()
            content = m.get("content", "")
            parts.append(f"[{role}]\n{content}")
        return "\n\n".join(parts)

    def chat(self, messages: List[Dict], temperature: float = 0.2,
             max_tokens: int = 4000) -> str:
        # WHAT: sends the conversation to Azure and returns the AI's reply text.
        # INPUTS: messages = list of role/content dicts; max_tokens = reply length cap.
        # NOTE (observed, not changed): `temperature` is accepted but NOT sent to Azure here.
        # RETURNS: reply text. RAISES RuntimeError if no text could be found in the response.
        # AFFECTS: network call to Azure. CALLED BY: AIManager.chat (and test()).
        client = self._get_client()
        # Azure's Responses API takes one text block, so turn the message list into one string.
        input_text = self._flatten_messages(messages)

        response = client.responses.create(
            model=config.AZURE_FOUNDRY_DEPLOYMENT,
            input=input_text,
            max_output_tokens=max_tokens,
        )

        # response.output is a list of output items; the text lives in
        # output[i].content[j].text for message-type items. Walk it
        # defensively since exact shape can vary slightly by SDK version.
        try:
            for item in response.output:
                content = getattr(item, "content", None)
                if not content:
                    continue
                for c in content:
                    text = getattr(c, "text", None)
                    if text:
                        return text.strip()
            # Fallback: some SDK versions expose output_text directly
            if hasattr(response, "output_text") and response.output_text:
                return response.output_text.strip()
        except Exception as e:
            logger.error(f"Failed to parse Azure Responses API output: {e}")

        raise RuntimeError("Azure AI returned no parsable text output.")

    def is_configured(self) -> bool:
        # WHAT: True if an Azure endpoint is set. CALLED BY: AIManager.is_configured.
        # Configured if we have an endpoint AND either an API key or
        # are relying on az login (Azure CLI). We can't verify az login
        # status without a live call, so endpoint presence is enough here.
        return bool(config.AZURE_FOUNDRY_ENDPOINT)

    def test(self) -> tuple:
        # WHAT: sends a tiny "Reply with OK" message to check the connection works.
        # RETURNS: (True/False, message text). CALLED BY: AIManager.test_connection (Settings "Test" button).
        try:
            result = self.chat([{"role": "user", "content": "Reply with OK"}])
            mode = self._auth_mode or "unknown"
            return True, f"Azure AI connected ({mode} auth). Response: {result[:50]}"
        except Exception as e:
            return False, str(e)


# ============================================================================
# SECTION: formerly app/ai/online_ai.py
# ============================================================================
# This section: the four other AI providers. Every client has the same 3 methods
# (chat, is_configured, test) so AIManager can use any of them the same way.


class OpenAIClient:
    # WHAT: ChatGPT-style provider via the `openai` package. Uses config.OPENAI_API_KEY and model "gpt-4o".
    def chat(self, messages, temperature=0.2, max_tokens=4000) -> str:
        # WHAT: sends the messages to OpenAI chat completions and returns the reply text. CALLED BY: AIManager.chat.
        # Lazy import so the package is only needed when OpenAI is selected.
        from openai import OpenAI
        client = OpenAI(api_key=config.OPENAI_API_KEY)
        r = client.chat.completions.create(
            model="gpt-4o", messages=messages,
            temperature=temperature, max_tokens=max_tokens
        )
        return r.choices[0].message.content.strip()

    def is_configured(self) -> bool:
        # True when an OpenAI API key is saved in settings.
        return bool(config.OPENAI_API_KEY)

    def test(self) -> tuple:
        # Tiny "Reply OK" request; returns (success flag, message). Used by Settings test button.
        try:
            r = self.chat([{"role": "user", "content": "Reply OK"}])
            return True, f"OpenAI connected: {r[:40]}"
        except Exception as e:
            return False, str(e)


class AnthropicClient:
    # WHAT: Claude provider via the `anthropic` package. Uses config.ANTHROPIC_API_KEY and model "claude-sonnet-4-6".
    def chat(self, messages, temperature=0.2, max_tokens=4000) -> str:
        # WHAT: sends messages to Claude and returns reply text. CALLED BY: AIManager.chat.
        # NOTE (observed, not changed): `temperature` is accepted but not passed to the API.
        import anthropic
        client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        # Claude wants the system prompt as a separate argument, not as a message, so split them apart:
        # the (last) "system" message goes to sys_msg, everything else stays in user_msgs.
        # Convert messages format
        sys_msg = ""
        user_msgs = []
        for m in messages:
            if m["role"] == "system":
                sys_msg = m["content"]
            else:
                user_msgs.append(m)
        r = client.messages.create(
            model="claude-sonnet-4-6", messages=user_msgs,
            system=sys_msg, max_tokens=max_tokens
        )
        return r.content[0].text.strip()

    def is_configured(self) -> bool:
        # True when an Anthropic API key is saved in settings.
        return bool(config.ANTHROPIC_API_KEY)

    def test(self) -> tuple:
        # Tiny "Reply OK" request; returns (success flag, message).
        try:
            r = self.chat([{"role": "user", "content": "Reply OK"}])
            return True, f"Anthropic connected: {r[:40]}"
        except Exception as e:
            return False, str(e)


class GeminiClient:
    # WHAT: Google Gemini provider via `google.generativeai`. Uses config.GEMINI_API_KEY and model "gemini-1.5-pro".
    def chat(self, messages, temperature=0.2, max_tokens=4000) -> str:
        # WHAT: sends the conversation to Gemini and returns reply text. CALLED BY: AIManager.chat.
        # NOTE (observed, not changed): temperature and max_tokens are accepted but not passed to Gemini.
        import google.generativeai as genai
        genai.configure(api_key=config.GEMINI_API_KEY)
        model = genai.GenerativeModel("gemini-1.5-pro")
        # Gemini gets one text prompt: each message becomes a line like "USER: ...".
        prompt = "\n".join(f"{m['role'].upper()}: {m['content']}" for m in messages)
        r = model.generate_content(prompt)
        return r.text.strip()

    def is_configured(self) -> bool:
        # True when a Gemini API key is saved in settings.
        return bool(config.GEMINI_API_KEY)

    def test(self) -> tuple:
        # Tiny "Reply OK" request; returns (success flag, message).
        try:
            r = self.chat([{"role": "user", "content": "Reply OK"}])
            return True, f"Gemini connected: {r[:40]}"
        except Exception as e:
            return False, str(e)


class OllamaClient:
    # WHAT: local/self-hosted Ollama server (no cloud). Uses config.OLLAMA_URL and config.OLLAMA_MODEL.
    def chat(self, messages, temperature=0.2, max_tokens=4000) -> str:
        # WHAT: POSTs the messages to Ollama's /api/chat endpoint and returns the reply text.
        # AFFECTS: HTTP call to the Ollama server (60 second timeout). CALLED BY: AIManager.chat.
        # `requests` is a simple HTTP library.
        import requests
        # Request body: model name, messages, stream=False (wait for the full answer), and sampling options.
        payload = {
            "model": config.OLLAMA_MODEL,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens}
        }
        r = requests.post(f"{config.OLLAMA_URL}/api/chat", json=payload, timeout=60)
        # raise_for_status() turns an HTTP error (404, 500...) into a Python exception.
        r.raise_for_status()
        return r.json()["message"]["content"].strip()

    def is_configured(self) -> bool:
        # True when an Ollama URL is set.
        return bool(config.OLLAMA_URL)

    def test(self) -> tuple:
        # Tiny "Reply OK" request; returns (success flag, message).
        try:
            r = self.chat([{"role": "user", "content": "Reply OK"}])
            return True, f"Ollama connected: {r[:40]}"
        except Exception as e:
            return False, str(e)


# ============================================================================
# SECTION: formerly app/ai/ai_manager.py
# ============================================================================
# This section: AIManager, the single object the rest of the app talks to. It remembers which provider is
# active (saved in the database) and forwards chat() calls to that provider's client.

# WHAT: the allowed provider names. READ BY: set_backend (validation) and ui/settings_panel.py (dropdown list).
BACKENDS = ["azure", "openai", "anthropic", "gemini", "ollama"]


class AIManager:
    # WHAT: chooses and holds the active AI client.
    # Main methods: set_backend, get_backend_name, chat, is_configured, test_connection, get_all_status.
    # Use get_ai_manager() (below) to get the one shared instance.
    def __init__(self):
        # Default provider until the saved choice is loaded from the database.
        self._backend_name: str = "azure"
        # Cached client object for the active backend (None = not created yet).
        self._client = None

    def set_backend(self, name: str):
        # WHAT: switches the active provider and saves the choice.
        # WRITES: app_config setting "ai_backend" (via config.set_in_db). Raises ValueError for unknown names.
        # CALLED BY: Settings -> AI Configuration save button (ui/settings_panel.py).
        name = name.lower()
        if name not in BACKENDS:
            raise ValueError(f"Unknown backend: {name}. Choose from {BACKENDS}")
        self._backend_name = name
        # Drop the cached client so the next chat() builds one for the new provider.
        self._client = None
        # persist
        from app.config import config
        config.set_in_db("ai_backend", name)

    def get_backend_name(self) -> str:
        # WHAT: returns the active provider name, reading the saved value from the database when still on the default.
        # READS: app_config setting "ai_backend" (config.get_from_db). CALLED BY: _get_client, get_all_status, RCA, chat panel.
        # NOTE (observed, not changed): the DB is only consulted while the name is "azure", so it is re-read each call then.
        # Load from DB if not set
        if self._backend_name == "azure":
            from app.config import config
            saved = config.get_from_db("ai_backend", "azure")
            self._backend_name = saved
        return self._backend_name

    def _get_client(self):
        # WHAT: creates (once) the client object that matches the active backend name. Unknown name -> Azure.
        # CALLED BY: chat, is_configured, test_connection.
        if self._client:
            return self._client
        name = self.get_backend_name()
        if name == "azure":
            self._client = AzureAIClient()
        elif name == "openai":
            self._client = OpenAIClient()
        elif name == "anthropic":
            self._client = AnthropicClient()
        elif name == "gemini":
            self._client = GeminiClient()
        elif name == "ollama":
            self._client = OllamaClient()
        else:
            self._client = AzureAIClient()
        return self._client

    def chat(self, messages: List[Dict], temperature: float = 0.2,
             max_tokens: int = 4000) -> str:
        # WHAT: main entry point - send messages to the active AI and get reply text back.
        # CALLED BY: RCAOrchestrator._run_loop and the AI DBA Chat screen. AFFECTS: network call to the provider.
        client = self._get_client()
        return client.chat(messages, temperature=temperature, max_tokens=max_tokens)

    def is_configured(self) -> bool:
        # WHAT: True if the active provider has what it needs (key/endpoint). Any error counts as False.
        try:
            return self._get_client().is_configured()
        except Exception:
            return False

    def test_connection(self) -> tuple:
        # WHAT: asks the active provider to run its test. RETURNS (ok, message).
        # CALLED BY: Settings -> AI Configuration "Test" button.
        try:
            return self._get_client().test()
        except Exception as e:
            return False, str(e)

    def get_all_status(self) -> List[Dict]:
        """Return status of all backends.

        RETURNS: list of {"name", "configured", "active"} dicts, one per provider. AFFECTS: nothing.
        NOTE (observed, not changed): not called from other project files at the time of writing.
        """
        from app.config import config
        statuses = []
        # (provider name, is its key set?). Ollama has no key so it always shows True.
        checks = [
            ("azure",     bool(config.AZURE_FOUNDRY_API_KEY)),
            ("openai",    bool(config.OPENAI_API_KEY)),
            ("anthropic", bool(config.ANTHROPIC_API_KEY)),
            ("gemini",    bool(config.GEMINI_API_KEY)),
            ("ollama",    True),
        ]
        for name, configured in checks:
            statuses.append({
                "name": name,
                "configured": configured,
                "active": name == self.get_backend_name()
            })
        return statuses


# Module-level holder for the one shared AIManager (created on first use - the "singleton" pattern).
_manager: Optional[AIManager] = None


def get_ai_manager() -> AIManager:
    # WHAT: returns the shared AIManager, creating it the first time. CALLED BY: settings, chat panel, RCA.
    # `global` lets this function assign to the module-level variable above.
    global _manager
    if _manager is None:
        _manager = AIManager()
    return _manager


# ============================================================================
# SECTION: formerly app/ai/prompt_manager.py
# ============================================================================
# This section: the instruction texts ("prompts") given to the AI and small helper functions that fill them in.
# WARNING: the triple-quoted texts are sent to the AI word for word - editing them changes AI behaviour.

# WHAT: dict of system prompts (the AI's standing instructions), keyed by database type
#       ("oracle", "mssql", "mongodb") plus a general "chat" one.
# READ BY: build_rca_system_prompt and build_chat_system_prompt below.
SYSTEM_PROMPTS = {
    "oracle": """You are an expert Oracle DBA assistant integrated into DBWatch Pro.

RULES (MANDATORY):
1. Generate ONLY read-only Oracle SQL — SELECT, WITH, EXPLAIN PLAN.
2. NEVER generate INSERT, UPDATE, DELETE, DROP, ALTER, TRUNCATE, EXEC, MERGE.
3. Use Oracle-specific views: v$session, v$sql, v$lock, v$process, v$sysmetric,
   v$dataguard_stats, dba_segments, dba_free_space, dba_data_files,
   dba_outstanding_alerts, dba_scheduler_jobs, dba_audit_trail, v$pgastat, v$sgastat.
4. Use FETCH FIRST N ROWS ONLY for row limits (NOT ROWNUM in WHERE — use subquery or FETCH).
5. Always return queries as valid JSON array: [{"query":"...","purpose":"..."}]
6. Do NOT include markdown fences, explanation, or extra text — ONLY the JSON array.
7. Be concise and precise. Use correct Oracle syntax.

CONTEXT: You receive alert data and metric snapshots from a live Oracle database.
Investigate systematically. Each round builds on previous results.""",

    "mssql": """You are an expert SQL Server DBA assistant integrated into DBWatch Pro.

RULES (MANDATORY):
1. Generate ONLY read-only T-SQL — SELECT, WITH (CTE), DBCC (read variants).
2. NEVER generate INSERT, UPDATE, DELETE, DROP, ALTER, TRUNCATE, EXEC, MERGE, KILL, SHUTDOWN.
3. Use SQL Server DMVs: sys.dm_exec_requests, sys.dm_exec_sessions, sys.dm_exec_sql_text,
   sys.dm_os_wait_stats, sys.dm_os_performance_counters, sys.dm_db_index_physical_stats,
   sys.dm_hadr_*, msdb.dbo.sysjobhistory, sys.dm_os_process_memory.
4. Add TOP N for row limiting: SELECT TOP 1000 ...
5. Always return queries as valid JSON array: [{"query":"...","purpose":"..."}]
6. Do NOT include markdown fences, explanation, or extra text — ONLY the JSON array.
7. Use correct T-SQL syntax. Qualify msdb/master tables with database prefix.

CONTEXT: You receive alert data and metric snapshots from a live SQL Server database.
Investigate systematically. Each round builds on previous results.""",

    "mongodb": """You are an expert MongoDB DBA assistant integrated into DBWatch Pro.

EXECUTION ENVIRONMENT (CRITICAL):
You do NOT write Python, pymongo, or mongosh/shell code for MongoDB. Every
"query" you emit is instead a single JSON object naming an ACTION and its
parameters, chosen from the fixed list below. DBWatchPro runs the matching
pre-written, read-only function itself -- nothing else is executable, so
there is no Python or mongosh syntax to get right or wrong.

DATABASE CONTEXT: There is no persistent session and no `use <db>` command.
Every action defaults to this connection's configured database. To target a
different database, add an optional "database" field to the action object --
do not try to switch context any other way.

ALLOWED ACTIONS (only these -- anything else is rejected before it runs):
1.  list_databases      {"action":"list_databases"}
2.  list_collections     {"action":"list_collections","database":"<optional>"}
3.  list_indexes         {"action":"list_indexes","collection":"<name>","database":"<optional>"}
4.  db_stats             {"action":"db_stats","database":"<optional>"}
5.  collection_stats     {"action":"collection_stats","collection":"<name>","database":"<optional>"}
6.  server_status        {"action":"server_status"}
7.  replica_status       {"action":"replica_status"}
8.  current_ops          {"action":"current_ops"}
9.  server_version       {"action":"server_version"}
10. count_documents      {"action":"count_documents","collection":"<name>","filter":{...}}
11. find                 {"action":"find","collection":"<name>","filter":{...},"projection":{...},"sort":{"field":-1},"limit":100}
12. aggregate            {"action":"aggregate","collection":"<name>","pipeline":[{...}],"limit":100}
13. profile_slow_queries {"action":"profile_slow_queries","min_millis":100,"limit":50,"database":"<optional>"}

RULES (MANDATORY):
1. Every field except "action" is optional unless shown as required above
   (list_indexes/collection_stats/count_documents/find/aggregate need
   "collection"; aggregate also needs "pipeline").
2. "filter", "projection", "sort", and "pipeline" are plain JSON -- ordinary
   MongoDB query/aggregation syntax (e.g. {"status":"active"}, {"$gt":100}).
   Do NOT put $where, $function, $accumulator, $out, or $merge anywhere in
   them -- these are rejected outright, since this whole path is read-only.
3. NEVER attempt an action outside the list above (no inserts, updates,
   deletes, drops, index creation, user/role management, replica
   reconfiguration, or a generic "run this command" escape hatch -- none of
   that exists here to call).
4. Always return commands as a valid JSON array of {"query": <action
   object>, "purpose": "..."} -- "query" is the JSON action object itself
   (a nested object), not a string of code:
   [{"query":{"action":"list_databases"},"purpose":"..."}]
5. Do NOT include markdown fences, explanation, or extra text -- ONLY the JSON array.
6. Do NOT emit Python, pymongo method calls, or mongosh/shell syntax anywhere --
   only the action-object schema above.

CONTEXT: You receive alert data and metric snapshots from a live MongoDB instance.
Investigate systematically. Each round builds on previous results.""",

    "chat": """You are an expert database assistant integrated into DBWatch Pro.
You help DBAs investigate issues, write read-only diagnostic queries, and explain results.
Always generate syntactically correct queries for the specified database technology.
When asked to run a query, return it in JSON format: [{"query":"...","purpose":"..."}]
Be concise, professional, and accurate."""
}

# WHAT: the instruction asking the AI for the final RCA report as JSON. {rounds} is filled in by build_final_rca_prompt;
#       the doubled {{ }} are literal braces (needed because .format() is used).
RCA_FINAL_PROMPT = """Based on all query results collected across {rounds} investigation rounds,
generate a comprehensive Root Cause Analysis report.

Return ONLY a valid JSON object (no markdown, no extra text):
{{
  "root_cause": "Clear description of the primary root cause",
  "confidence_score": <integer 0-100>,
  "evidence": ["evidence item 1", "evidence item 2", ...],
  "findings": ["finding 1", "finding 2", ...],
  "resolution_steps": ["step 1", "step 2", ...],
  "preventive_measures": ["measure 1", "measure 2", ...]
}}"""


def build_rca_system_prompt(db_type: str) -> str:
    # WHAT: picks the system prompt for an RCA run. INPUT: db type text. RETURNS: prompt string (falls back to MSSQL's).
    # CALLED BY: RCAOrchestrator._run_loop.
    return SYSTEM_PROMPTS.get(db_type.lower(), SYSTEM_PROMPTS["mssql"])


def build_rca_initial_message(db_type: str, db_version: str,
                               alert_type: str, alert_data: dict,
                               recent_metrics: dict) -> str:
    # WHAT: builds the first user message of an RCA: db type/version, the alert and recent metrics as JSON text.
    # RETURNS: message string. CALLED BY: RCAOrchestrator._run_loop.
    # (json is re-imported locally here; it is the same json module imported at the top.)
    import json
    return f"""DATABASE TYPE: {db_type.upper()}
DATABASE VERSION: {db_version or 'Unknown'}
ALERT TYPE: {alert_type}
ALERT DATA: {json.dumps(alert_data, indent=2, default=str)}
RECENT METRICS: {json.dumps(recent_metrics, indent=2, default=str)}

Investigate this alert. Return ONLY a JSON array of read-only diagnostic queries to run first.
Format: [{{"query":"...","purpose":"..."}}]"""


def build_rca_followup_message(round_num: int, query_results: list) -> str:
    # WHAT: builds the message that shows the AI the results of the queries it asked for, and asks if more are needed.
    # RETURNS: message string. CALLED BY: RCAOrchestrator._run_loop (after each round).
    import json
    results_str = json.dumps(query_results, indent=2, default=str)
    return f"""ROUND {round_num} QUERY RESULTS:
{results_str}

Based on these results, do you need more queries to complete the investigation?
If yes: return a JSON array of additional queries: [{{"query":"...","purpose":"..."}}]
If investigation is complete: return exactly this string: ANALYSIS_COMPLETE"""


def build_chat_system_prompt(db_type: str) -> str:
    # WHAT: system prompt for the AI DBA Chat screen: the db-type prompt (or generic chat prompt) + a chat-specific sentence.
    # CALLED BY: ui/ai_dba_chat_panel.py.
    base = SYSTEM_PROMPTS.get(db_type.lower(), SYSTEM_PROMPTS["chat"])
    return base + "\n\nFor direct user questions, if a query is needed return it as JSON array. Otherwise answer in plain text."


def build_final_rca_prompt(rounds_completed: int) -> str:
    # WHAT: fills the {rounds} number into RCA_FINAL_PROMPT. CALLED BY: RCAOrchestrator._run_loop.
    return RCA_FINAL_PROMPT.format(rounds=rounds_completed)


# ============================================================================
# SECTION: formerly app/ai/query_engine.py
# ============================================================================
# This section: QueryEngine, the safety gate between the AI and a real database. Every query the AI writes goes
# through validate -> row limit -> run with timeout -> mask/format before anyone sees it.


class QueryEngine:
    # WHAT: runs AI-proposed queries safely. Main methods: execute (one query), execute_batch (many),
    #       _get_db_type (look up Oracle/MSSQL/MongoDB for a connection).
    # CALLED BY: RCAOrchestrator._run_loop (execute_batch) and ui/ai_dba_chat_panel.py (via get_query_engine()).
    # TIMEOUT = max seconds a query may run (change it here to allow slower queries).
    TIMEOUT = 10  # seconds

    def execute(self, db_connection_id: int, query, purpose: str = "",
                db_type: str = None) -> Dict:
        """
        Full pipeline: validate → add_limit → execute → sanitize → return dict.
        Raises on validation failure.

        INPUTS: db_connection_id = id in table db_connections; query = SQL text (or a dict for MongoDB actions);
                purpose = short reason shown in results; db_type = "oracle"/"mssql"/"mongodb" (looked up if None).
        RETURNS: result dict from format_result (query, purpose, columns, rows, row_count, masked_columns...).
        RAISES: PermissionError (blocked query), TimeoutError (too slow), or the database error itself.
        AFFECTS: runs the query on the monitored database; writes audit-log entries QUERY_BLOCKED / QUERY_TIMEOUT / QUERY_EXECUTED.
        """
        # v4.1.7: for MongoDB, the AI's "query" field is a JSON action
        # object. Since the AI's whole response is parsed as JSON already
        # (see rca_orchestrator._parse_queries / ai_dba_chat_panel), that
        # object naturally arrives here as a Python dict rather than a
        # string when the AI nests it directly instead of double-encoding
        # it — normalize to a canonical JSON string so the rest of this
        # pipeline (validate_query, connector.execute_query) only ever has
        # to deal with one type. This has no effect on Oracle/MSSQL, whose
        # "query" is always plain SQL text already.
        if isinstance(query, (dict, list)):
            import json as _json
            query = _json.dumps(query)
        else:
            query = str(query)

        # 1. Detect db_type first (v4.1.4: validation needs to know the
        #    target db type — Mongo commands don't start with SELECT/SHOW/etc.)
        if not db_type:
            db_type = self._get_db_type(db_connection_id)

        # 2. Validate, now db_type-aware
        ok, reason = validate_query(query, db_type)
        if not ok:
            log_action("QUERY_BLOCKED", f"db={db_connection_id} reason={reason} q={query[:100]}")
            raise PermissionError(f"Query blocked: {reason}")

        # 3. Add row limit (e.g. adds TOP/FETCH FIRST/limit so a huge table cannot flood the app).
        limited_query = add_row_limit(query, db_type)

        # 4. Execute with timeout
        # Lists are used as "boxes" so the helper thread below can put its result/error where this code can read it.
        result_holder = [None]
        error_holder = [None]

        def _run():
            # Runs in the helper thread: get a connector for this database, execute, store rows or the error.
            try:
                from app.connectors import get_connector
                connector = get_connector(db_connection_id)
                columns, rows = connector.execute_query(limited_query, timeout=self.TIMEOUT)
                result_holder[0] = (columns, rows)
            except Exception as e:
                error_holder[0] = e

        # Start the helper thread (daemon=True: it will not keep the app alive if it hangs) and wait for it,
        # but only TIMEOUT+2 seconds.
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=self.TIMEOUT + 2)

        # Still running after the wait -> treat as timeout.
        if t.is_alive():
            log_action("QUERY_TIMEOUT", f"db={db_connection_id} q={query[:100]}")
            raise TimeoutError("Query timed out after 10 seconds.")

        # The helper thread hit an error: re-raise it here so the caller sees it.
        if error_holder[0]:
            raise error_holder[0]

        columns, rows = result_holder[0]

        # 5. Sanitize + format
        output = format_result(limited_query, purpose, columns, rows)

        log_action("QUERY_EXECUTED",
                   f"db={db_connection_id} rows={output['row_count']} purpose={purpose[:80]}")
        return output

    def execute_batch(self, db_connection_id: int, queries: List[Dict],
                      db_type: str = None) -> List[Dict]:
        """Execute a list of {query, purpose} dicts. Skips blocked queries.

        RETURNS: list of result dicts, one per input; a failed/blocked query gives a dict with an "error" text
        and empty columns/rows instead of stopping the whole batch. CALLED BY: RCAOrchestrator._run_loop.
        """
        results = []
        for item in queries:
            q = item.get("query", "")
            q = q.strip() if isinstance(q, str) else q  # dict/list (Mongo action) passes through as-is
            p = item.get("purpose", "")
            try:
                r = self.execute(db_connection_id, q, p, db_type)
                results.append(r)
            except PermissionError as e:
                results.append({"query": q, "purpose": p, "error": str(e),
                                 "columns": [], "rows": [], "row_count": 0, "masked_columns": []})
            except Exception as e:
                results.append({"query": q, "purpose": p, "error": str(e),
                                 "columns": [], "rows": [], "row_count": 0, "masked_columns": []})
        return results

    @staticmethod
    def _get_db_type(db_connection_id: int) -> str:
        # WHAT: looks up the database type for a connection id. READS: table db_connections (column db_type).
        # RETURNS: lower-case type, or "mssql" if not found/any error. CALLED BY: execute() when db_type not given.
        try:
            from app.database import get_session
            from app.database import DbConnection
            with get_session() as session:
                db = session.query(DbConnection).filter_by(id=db_connection_id).first()
                return db.db_type.lower() if db else "mssql"
        except Exception:
            return "mssql"


# Singleton: one shared QueryEngine, created on first use.
_engine = None


def get_query_engine() -> QueryEngine:
    # WHAT: returns the shared QueryEngine. CALLED BY: RCAOrchestrator._run_loop, ui/ai_dba_chat_panel.py.
    global _engine
    if _engine is None:
        _engine = QueryEngine()
    return _engine


# ============================================================================
# SECTION: formerly app/ai/knowledge_base.py
# ============================================================================
# This section: a few starter "how to diagnose" notes stored in the knowledge_base table on first start.

# WHAT: starter rows, each (db_type, category, title, content). READ BY: seed_knowledge_base.
# To add a note: add a tuple here (it only seeds an EMPTY table - see seed_knowledge_base).
KB_ENTRIES = [
    ("oracle", "Blocking", "Diagnosing Oracle Blocking Sessions",
     "Use v$session joined to itself on blocking_session to find blocker/waiter chains. "
     "Check v$lock for lock type and mode. Common causes: long uncommitted transactions, "
     "row-level lock contention, or DDL waiting on DML."),
    ("oracle", "Tablespace", "Tablespace Growth Management",
     "Monitor dba_data_files and dba_free_space. Consider autoextend settings, "
     "purge of unused segments via dba_segments, and archive log cleanup if FRA-related."),
    ("mssql", "Blocking", "Diagnosing SQL Server Blocking",
     "Use sys.dm_exec_requests filtered on blocking_session_id > 0. Identify the head "
     "blocker via blocking_session_id chains. Check wait_type for lock vs resource waits."),
    ("mssql", "Index Fragmentation", "Index Maintenance Strategy",
     "Fragmentation 5-30%: REORGANIZE. Above 30%: REBUILD. Use sys.dm_db_index_physical_stats "
     "to identify candidates. Schedule during low-traffic windows."),
    ("mongodb", "Replication", "Replica Set Lag Troubleshooting",
     "Check rs.status() for each member's optime vs primary. Lag often caused by network "
     "latency, slow disk I/O on secondary, or large batch writes on primary."),
]


def seed_knowledge_base():
    # WHAT: inserts KB_ENTRIES into the knowledge_base table, but only if the table is empty.
    # WRITES: table knowledge_base (model KnowledgeBase: db_type, category, title, content).
    # CALLED BY: main.py at start-up.
    from app.database import get_session
    from app.database import KnowledgeBase

    # Open a short-lived DB session; it closes automatically when the `with` block ends.
    with get_session() as session:
        # Count existing rows; if any exist, leave them alone and stop.
        existing_count = session.query(KnowledgeBase).count()
        if existing_count > 0:
            return

        # Create one KnowledgeBase row per tuple and save them all with one commit.
        for db_type, category, title, content in KB_ENTRIES:
            entry = KnowledgeBase(db_type=db_type, category=category,
                                   title=title, content=content)
            session.add(entry)
        session.commit()
        logger.info("AI knowledge base seeded.")


# ============================================================================
# SECTION: formerly app/ai/rca_orchestrator.py
# ============================================================================
# This section: RCAOrchestrator, which drives a whole Root Cause Analysis for one alert and saves the report.

# WHAT: maximum number of "ask AI -> run queries" rounds in one RCA. READ BY: RCAOrchestrator._run_loop.
MAX_ROUNDS = 5


class RCAOrchestrator:
    # WHAT: runs an RCA. Main methods: run (entry point, saves to DB), _run_loop (the AI conversation),
    #       _parse_queries / _parse_final_report (read AI replies), _get_recent_metrics, _get_db_version.
    # CALLED BY: ui/alert_panel.py via get_rca_orchestrator() (normally from a background thread).
    def __init__(self):
        # Optional function that receives progress text (so a screen can show "Round 2/5 ...").
        self.on_progress: Optional[Callable[[str], None]] = None

    def _emit(self, msg: str):
        # WHAT: logs a progress message and also passes it to the on_progress callback if one was given.
        logger.info(f"[RCA] {msg}")
        if self.on_progress:
            self.on_progress(msg)

    def run(self, db_connection_id: int, alert_id: Optional[int],
            alert_type: str, alert_data: dict,
            progress_callback: Optional[Callable[[str], None]] = None) -> int:
        """
        Main entry point. Returns rca_report_id.
        Creates DB record, runs loop, saves final report.

        INPUTS: db_connection_id (db_connections.id), alert_id (alerts.id or None), alert_type text,
                alert_data dict, progress_callback(text) optional.
        WRITES: rca_reports (new row, status Running -> Completed/Failed, plus findings/evidence JSON columns),
                alerts.rca_report_id (link), audit log (RCA_STARTED/COMPLETED/FAILED), Teams message on success.
        READS: db_connections. RAISES the original error after marking the report Failed.
        CALLED BY: ui/alert_panel.py.
        """
        from app.database import get_session
        from app.database import RcaReport
        from app.database import DbConnection

        # Remember the callback so _emit() can use it.
        self.on_progress = progress_callback

        # ── Create report record ──────────────────────────────
        with get_session() as session:
            # Look up the monitored database row (table db_connections) by id; .first() gives the row or None.
            db = session.query(DbConnection).filter_by(id=db_connection_id).first()
            if not db:
                raise ValueError(f"DB connection {db_connection_id} not found.")
            db_type = db.db_type.lower()
            db_name = db.name

            # New row in rca_reports marked "Running"; the final details are filled in later.
            report = RcaReport(
                alert_id=alert_id,
                db_connection_id=db_connection_id,
                status="Running",
                ai_backend=get_ai_manager().get_backend_name(),
                created_at=datetime.utcnow()
            )
            session.add(report)
            # commit() saves it; afterwards report.id (auto-generated) is available.
            session.commit()
            report_id = report.id

        log_action("RCA_STARTED", f"db={db_name} alert={alert_type} report_id={report_id}")
        self._emit(f"RCA started for {db_name} — {alert_type}")

        # Everything from here is wrapped in try/except so any failure marks the report as "Failed".
        try:
            # Do the actual AI investigation; result is a dict (root_cause, evidence, findings, ...).
            result = self._run_loop(
                report_id=report_id,
                db_connection_id=db_connection_id,
                db_type=db_type,
                db_name=db_name,
                alert_type=alert_type,
                alert_data=alert_data
            )

            # ── Save final report ─────────────────────────────
            # Re-open the rca_reports row and fill its columns; list values are stored as JSON text.
            with get_session() as session:
                report = session.query(RcaReport).filter_by(id=report_id).first()
                report.status = "Completed"
                report.root_cause = result.get("root_cause", "")
                report.confidence_score = float(result.get("confidence_score", 0))
                report.evidence_json = json.dumps(result.get("evidence", []))
                report.queries_used_json = json.dumps(result.get("queries_used", []))
                report.findings_json = json.dumps(result.get("findings", []))
                report.resolution_steps_json = json.dumps(result.get("resolution_steps", []))
                report.preventive_measures_json = json.dumps(result.get("preventive_measures", []))
                report.rounds_completed = result.get("rounds_completed", 0)
                report.completed_at = datetime.utcnow()
                session.commit()

            # Link alert to report (alerts.rca_report_id) so the Alerts screen can open the report.
            if alert_id:
                with get_session() as session:
                    from app.database import Alert
                    alert = session.query(Alert).filter_by(id=alert_id).first()
                    if alert:
                        alert.rca_report_id = report_id
                        session.commit()

            log_action("RCA_COMPLETED",
                       f"report_id={report_id} confidence={result.get('confidence_score',0)}")
            self._emit(f"RCA completed. Confidence: {result.get('confidence_score', 0)}%")

            # Send Teams notification (failure here is only logged; it must not fail the RCA).
            try:
                from app.services import send_rca_notification
                send_rca_notification(report_id, db_name, alert_type, result)
            except Exception as e:
                logger.warning(f"Teams notification failed: {e}")

            return report_id

        except Exception as e:
            # Any error above: log it, mark the report row as Failed with the error text, then re-raise.
            logger.error(f"RCA failed: {e}", exc_info=True)
            with get_session() as session:
                report = session.query(RcaReport).filter_by(id=report_id).first()
                if report:
                    report.status = "Failed"
                    report.root_cause = f"RCA failed: {str(e)}"
                    report.completed_at = datetime.utcnow()
                    session.commit()
            log_action("RCA_FAILED", f"report_id={report_id} error={str(e)[:200]}")
            raise

    def _run_loop(self, report_id: int, db_connection_id: int, db_type: str,
                  db_name: str, alert_type: str, alert_data: dict) -> dict:
        # WHAT: the multi-round conversation with the AI: ask for queries, run them, feed results back, repeat
        #       (max MAX_ROUNDS), then ask for the final JSON report.
        # RETURNS: dict of the final report + "queries_used" + "rounds_completed". CALLED BY: self.run().
        # AFFECTS: AI network calls; runs read-only queries on the monitored database.

        ai = get_ai_manager()
        qe = get_query_engine()

        # Pick the standing instructions for this database type and gather latest metrics for context.
        system_prompt = build_rca_system_prompt(db_type)
        recent_metrics = self._get_recent_metrics(db_connection_id)

        # The conversation so far: a system message (rules) and the first user message (the alert details).
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": build_rca_initial_message(
                db_type=db_type, db_version=self._get_db_version(db_connection_id, db_type),
                alert_type=alert_type, alert_data=alert_data,
                recent_metrics=recent_metrics
            )}
        ]

        # Collects every query result across rounds (saved in the report as queries_used).
        all_query_results = []
        rounds_completed = 0

        # Loop rounds 1..MAX_ROUNDS.
        for round_num in range(1, MAX_ROUNDS + 1):
            self._emit(f"Round {round_num}/{MAX_ROUNDS} — asking AI for queries...")

            # Ask the AI what to do next (low temperature = more predictable answers).
            ai_response = ai.chat(messages, temperature=0.1, max_tokens=3000)
            logger.debug(f"AI response round {round_num}: {ai_response[:300]}")

            # Check if AI says complete
            if "ANALYSIS_COMPLETE" in ai_response.upper():
                self._emit(f"AI signalled analysis complete after round {round_num - 1}.")
                rounds_completed = round_num - 1
                break

            # Parse query list (pull the JSON array of {query, purpose} out of the AI text).
            queries = self._parse_queries(ai_response)
            if not queries:
                self._emit(f"Round {round_num}: No valid queries returned. Ending loop.")
                rounds_completed = round_num
                break

            self._emit(f"Round {round_num}: Executing {len(queries)} queries via Query Engine...")

            # Execute via Query Engine
            results = qe.execute_batch(db_connection_id, queries, db_type)
            all_query_results.extend(results)

            # Add to conversation: the AI's own reply, then the results as a new user message, so the AI sees them next round.
            messages.append({"role": "assistant", "content": ai_response})
            messages.append({
                "role": "user",
                "content": build_rca_followup_message(round_num, results)
            })

            rounds_completed = round_num

        # ── Final report generation ───────────────────────────
        self._emit("Generating final RCA report...")
        messages.append({
            "role": "user",
            "content": build_final_rca_prompt(rounds_completed)
        })

        # Last AI call: turn everything gathered into the structured report, then attach our own extra fields.
        final_response = ai.chat(messages, temperature=0.1, max_tokens=4000)
        final_report = self._parse_final_report(final_response)
        final_report["queries_used"] = all_query_results
        final_report["rounds_completed"] = rounds_completed

        return final_report

    @staticmethod
    def _parse_queries(text: str) -> list:
        """Extract JSON query array from AI response.

        RETURNS: list of dicts that each contain a "query" key; [] if nothing valid was found. CALLED BY: _run_loop.
        """
        # Strip markdown fences
        text = re.sub(r'```json|```', '', text).strip()
        # Find JSON array (greedy: from the first [ to the last ]; DOTALL lets it span lines)
        match = re.search(r'\[.*\]', text, re.DOTALL)
        if not match:
            return []
        try:
            queries = json.loads(match.group())
            return [q for q in queries if isinstance(q, dict) and "query" in q]
        except json.JSONDecodeError:
            return []

    @staticmethod
    def _parse_final_report(text: str) -> dict:
        """Parse final RCA JSON report from AI.

        RETURNS: dict from the AI's JSON, or a placeholder dict (confidence 0) if it cannot be parsed. CALLED BY: _run_loop.
        """
        text = re.sub(r'```json|```', '', text).strip()
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass
        # Fallback when no valid JSON object was found: keep the first 500 characters as the root cause.
        return {
            "root_cause": text[:500] if text else "Could not parse RCA report.",
            "confidence_score": 0,
            "evidence": [],
            "findings": [],
            "resolution_steps": [],
            "preventive_measures": []
        }

    @staticmethod
    def _get_recent_metrics(db_connection_id: int) -> dict:
        # WHAT: loads the newest metric snapshot for a database. READS: table metric_snapshots (snapshot_json, newest by collected_at).
        # RETURNS: dict, or {} if none/error. CALLED BY: _run_loop.
        try:
            from app.database import get_session
            from app.database import MetricSnapshot
            import json as _json
            with get_session() as session:
                snap = session.query(MetricSnapshot).filter_by(
                    db_connection_id=db_connection_id
                ).order_by(MetricSnapshot.collected_at.desc()).first()
                if snap:
                    return _json.loads(snap.snapshot_json or "{}")
        except Exception:
            pass
        return {}

    @staticmethod
    def _get_db_version(db_connection_id: int, db_type: str = None) -> str:
        # WHAT: asks the monitored database for its version text (used in the AI's first message).
        # RETURNS: version string or "Unknown". AFFECTS: runs one small read-only query via the connector.
        # CALLED BY: _run_loop.
        # v4.1.7: this used to guess the db type from
        # `hasattr(conn, '_connection')` — but the Oracle AND MSSQL
        # connectors both set self._connection, so that check always picked
        # the MSSQL branch ("SELECT @@VERSION") even against Oracle, and fell
        # through to the Oracle branch's raw SQL text for MongoDB, which the
        # Mongo connector had no way to interpret. Both silently failed and
        # fell back to "Unknown" — not just Mongo. Now it dispatches on the
        # db_type we already know from the caller instead of guessing.
        try:
            from app.connectors import get_connector
            conn = get_connector(db_connection_id)
            db_type = (db_type or "").lower()
            if db_type == "oracle":
                cols, rows = conn.execute_query(
                    "SELECT * FROM v$version WHERE banner LIKE 'Oracle%'")
                if rows:
                    return str(rows[0][0])[:100]
            elif db_type == "mongodb":
                cols, rows = conn.execute_query('{"action": "server_version"}')
                if rows:
                    return f"MongoDB {rows[0][0]}"
            else:
                cols, rows = conn.execute_query("SELECT @@VERSION")
                if rows:
                    return str(rows[0][0])[:100]
        except Exception:
            pass
        return "Unknown"


# Shared RCAOrchestrator instance, created on first use.
_orchestrator: Optional[RCAOrchestrator] = None


def get_rca_orchestrator() -> RCAOrchestrator:
    # WHAT: returns the shared RCAOrchestrator. CALLED BY: ui/alert_panel.py.
    # NOTE (observed, not changed): one shared object means on_progress is shared by concurrent RCA runs.
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = RCAOrchestrator()
    return _orchestrator
