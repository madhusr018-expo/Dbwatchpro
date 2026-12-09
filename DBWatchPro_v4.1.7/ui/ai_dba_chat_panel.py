"""
ui/ai_dba_chat_panel.py  --  the "AI DBA Chat" screen.

PURPOSE:
    A chat window where the user picks one monitored database and asks questions in plain English
    (for example "Show tablespace usage"). The AI turns the question into read-only queries, the
    Query Engine runs them on the LIVE database, and the AI then summarises the results in the chat.
    Result tables are shown under the AI answer and can be copied to the clipboard.

WHERE IT FITS:
    UI layer. One of the sidebar screens ("AI DBA Chat"). The main window creates it through the
    PANEL_MAP table in ui/app_window.py. The conversation lives only in memory (it is lost when you
    leave the screen or press "Clear Chat").

IMPORTS (our files):
    app.fonts    - F() gives scaled font sizes so text follows the user's font-size setting.
    app.config   - `config` (colors + small key/value settings stored in the DB), run_in_thread
                   (lazy import; runs slow work off the UI thread).
    app.database - get_session() opens a database session; DbConnection is the table model (lazy import).
    app.ai       - (lazy imports) get_ai_manager (talks to the AI provider), build_chat_system_prompt
                   (the instructions given to the AI), get_query_engine (runs the AI's queries safely).

IMPORTS (packages):
    json               - parses the AI's reply (a JSON list of queries) and turns results into text.
    threading          - runs the AI call in a background thread so the window does not freeze.
    re                 - (lazy import) finds the JSON list inside the AI's reply text.
    pyperclip          - (lazy import) copies text to the clipboard for the Copy buttons.
    customtkinter (ctk)- the GUI toolkit (frames, labels, buttons, textbox, option menu).
    datetime           - time stamps ("14:05") on chat messages.

USED BY:
    ui/app_window.py (PANEL_MAP entry "AI DBA Chat" -> "ui.ai_dba_chat_panel:AIDBAchatPanel").
    ui/database_panel.py writes the setting "ai_chat_db_id" so this screen opens with that database selected.

TOUCHES:
    READS table db_connections (model DbConnection) to fill the database drop-down.
    READS then CLEARS the app_config setting "ai_chat_db_id" (config.get_from_db / set_in_db).
    Network: the AI provider (via get_ai_manager().chat) and the selected monitored database
    (via the Query Engine's execute_batch). Nothing is written to the monitored database by this file.
    Clipboard: the Copy buttons.

IF YOU WANT TO CHANGE ...:
    - the quick-prompt buttons: edit the `quick_prompts` list in _build.
    - how much history the AI sees: change `self._messages[-20:]` in _process.
    - AI creativity / answer length: change temperature / max_tokens in the two ai.chat(...) calls in _process.
    - what the AI is told to do: edit build_chat_system_prompt in app/ai.py (not here).
    - how many result rows show in a table: change `rows[:15]` in _result_table_inline.
"""
# Standard library: parse the AI's JSON reply and dump query results to text.
import json
# Standard library: background thread so the AI call does not freeze the window.
import threading
# The GUI toolkit; every widget below (ctk.CTkFrame, CTkLabel, CTkButton...) comes from here.
import customtkinter as ctk
# Standard library: current time for the "HH:MM" stamp on each message.
from datetime import datetime
# Font helper: fonts.F(size, weight) returns a font scaled to the user's size setting.
from app import fonts
# config = colors (C.CARD_COLOR ...) and key/value settings stored in the DB.
from app.config import config
# get_session() opens a short-lived database session (used with `with`).
from app.database import get_session


# ============================================================================
# SECTION: formerly ui/panels/ai_dba_chat_panel.py
# ============================================================================
# This section is the whole file: the single class AIDBAchatPanel that draws the AI DBA Chat screen.
# WHAT: the whole AI DBA Chat screen (a frame that the main window places in its content area).
# Layout: top bar (title, database drop-down, status text, Clear Chat) / scrollable chat history /
#         bottom area (quick-prompt buttons, text box, Send button).
# Main methods: _build, _load_databases, _check_context_db, _on_db_select, _send, _process (background
#   thread: AI + Query Engine), _add_user_message / _add_ai_message / _add_system_message /
#   _add_thinking_indicator (draw chat bubbles), _result_table_inline, _copy / _copy_results, _clear_chat.
class AIDBAchatPanel(ctk.CTkFrame):
    # WHAT: sets up the frame, creates the empty chat state, builds widgets and loads the database list.
    # INPUTS: parent = the container widget supplied by the main window.
    # CALLED BY: ui/app_window.py when the user clicks "AI DBA Chat" in the sidebar.
    def __init__(self, parent):
        super().__init__(parent, fg_color=config.BG_COLOR, corner_radius=0)
        # id and type ("oracle"/"mssql"/"mongodb") of the database chosen in the drop-down (None = none yet).
        self._selected_db_id = None
        self._selected_db_type = None
        # Chat history for this visit: list of dicts {"role", "content_text", "time", ...}.
        # Also used to give the AI recent context (see _process).
        self._messages = []   # Permanent in session
        # Create all widgets, then fetch the database list in the background.
        self._build()
        self._load_databases()
        # Auto-select from navigation context
        # After 200 ms (when the database list has probably loaded) check if another screen asked
        # for a specific database to be pre-selected.
        # NOTE (observed, not changed): self._db_map is only created when the background load finishes;
        # if it is not ready yet, _check_context_db silently does nothing (its errors are swallowed).
        self.after(200, self._check_context_db)

    # WHAT: builds all static widgets: top bar, chat area, quick prompts, input box and Send button.
    # CALLED BY: __init__ only.
    def _build(self):
        C = config   # short name so colors read as C.CARD_COLOR etc.
        # Top bar: DB selector
        top = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, height=54, corner_radius=0)
        # fill="x" = stretch across the full width. pack_propagate(False) keeps the fixed 54 px height.
        top.pack(fill="x")
        top.pack_propagate(False)

        # Screen title on the left of the top bar.
        ctk.CTkLabel(top, text="AI DBA Chat",
                     font=fonts.F(15, "bold"),
                     text_color=C.TEXT_PRIMARY).pack(side="left", padx=16)

        # Small "Database:" caption next to the drop-down.
        ctk.CTkLabel(top, text="Database:",
                     font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY).pack(side="left", padx=(20, 4))

        # Drop-down of monitored databases. Starts with "Loading..." and is filled by _load_databases.
        # Choosing an item calls self._on_db_select(choice).
        self.db_var = ctk.StringVar(value="Select database...")
        self.db_menu = ctk.CTkOptionMenu(top, variable=self.db_var,
                                          values=["Loading..."],
                                          width=280, height=34,
                                          fg_color=C.INPUT_COLOR,
                                          button_color=C.BORDER_COLOR,
                                          command=self._on_db_select)
        self.db_menu.pack(side="left", padx=4)

        # Status indicator
        # Small text showing e.g. "✓ ORACLE | AI: azure" once a database is chosen (set in _on_db_select).
        self.ai_status = ctk.CTkLabel(top, text="",
                                       font=fonts.F(10),
                                       text_color=C.TEXT_SECONDARY)
        self.ai_status.pack(side="left", padx=12)

        # Clear chat
        # Button on the right of the top bar; click -> self._clear_chat (wipes history, shows welcome again).
        ctk.CTkButton(top, text="🗑 Clear Chat", width=100, height=32,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(10),
                      command=self._clear_chat).pack(side="right", padx=12)

        # A 1-pixel high frame used as a thin separator line.
        ctk.CTkFrame(self, height=1, fg_color=C.BORDER_COLOR).pack(fill="x")

        # Chat messages area
        # Scrollable container; every chat bubble is added as a child of this frame.
        self.chat_scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.chat_scroll.pack(fill="both", expand=True, padx=0, pady=0)

        # Show the first "Welcome" box inside the chat area.
        self._welcome_msg()

        # Input area
        # Bottom block; side="bottom" pins it to the bottom edge of the panel.
        input_frame = ctk.CTkFrame(self, fg_color=C.CARD_COLOR, corner_radius=0)
        input_frame.pack(fill="x", side="bottom")
        ctk.CTkFrame(input_frame, height=1, fg_color=C.BORDER_COLOR).pack(fill="x")

        # Quick prompts
        quick_frame = ctk.CTkFrame(input_frame, fg_color="transparent")
        quick_frame.pack(fill="x", padx=12, pady=(6, 0))
        # Texts of the shortcut buttons. Edit this list to add/remove shortcuts.
        quick_prompts = ["Show tablespace usage", "Check blocking sessions",
                         "Show slow queries", "Check replication status", "Show CPU usage"]
        # One small button per quick prompt, laid out left-to-right.
        # `lambda p=qp:` copies the current text into the lambda NOW (default-argument trick);
        # without it every button would send the last prompt in the list.
        # Click -> self._quick_send(text) puts the text in the box and sends it.
        for qp in quick_prompts:
            ctk.CTkButton(quick_frame, text=qp, height=24,
                          fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                          font=fonts.F(9), text_color=C.TEXT_SECONDARY,
                          command=lambda p=qp: self._quick_send(p)).pack(
                side="left", padx=2)

        # Input box + send
        # Row holding the multi-line text box (left, stretches) and the Send button (right).
        inp_row = ctk.CTkFrame(input_frame, fg_color="transparent")
        inp_row.pack(fill="x", padx=12, pady=8)

        self.input_box = ctk.CTkTextbox(inp_row, height=60,
                                         font=fonts.F(12),
                                         fg_color=C.INPUT_COLOR,
                                         text_color=C.TEXT_PRIMARY,
                                         border_color=C.BORDER_COLOR,
                                         border_width=1)
        self.input_box.pack(side="left", fill="x", expand=True)
        # Enter key sends the message (see _on_enter); Shift+Enter is bound to a do-nothing function
        # so a new line can still be typed.
        self.input_box.bind("<Return>", self._on_enter)
        self.input_box.bind("<Shift-Return>", lambda e: None)

        # Send button; click -> self._send. It is disabled while the AI is working (see _send/_process).
        self.send_btn = ctk.CTkButton(inp_row, text="Send ▶", width=90, height=60,
                                       fg_color=C.PRIMARY_RED, hover_color=C.PRIMARY_RED_HOVER,
                                       font=fonts.F(12, "bold"),
                                       command=self._send)
        self.send_btn.pack(side="left", padx=(6, 0))

    # WHAT: shows the grey "Welcome" instruction box at the top of the chat.
    # CALLED BY: _build (first time) and _clear_chat (after wiping the chat).
    def _welcome_msg(self):
        self._add_system_message(
            "👋 Welcome to AI DBA Chat!\n\n"
            "Select a database above, then ask questions like:\n"
            "• 'Show tablespace usage'\n"
            "• 'Check active blocking sessions'\n"
            "• 'What queries are running longer than 30 minutes?'\n\n"
            "AI generates read-only queries → Query Engine executes on live DB → results shown here."
        )

    # WHAT: loads the list of active monitored databases into the drop-down (database work runs in the background).
    # READS: table db_connections (model DbConnection), only rows with is_active=True (not deleted).
    # AFFECTS: sets self._db_map ({"Name (TYPE)": (id, db_type)}) and refills the drop-down. Nothing is written.
    # CALLED BY: __init__.
    def _load_databases(self):
        # Lazy import (inside the function) avoids circular imports and speeds up start-up.
        from app.config import run_in_thread
        # _fetch runs in a background thread, so it must NOT touch any widget.
        def _fetch():
            from app.database import DbConnection
            # Open a short-lived session; it closes automatically when the `with` block ends.
            with get_session() as session:
                # SELECT * FROM db_connections WHERE is_active = 1
                dbs = session.query(DbConnection).filter_by(is_active=True).all()
                # Build {"Prod (ORACLE)": (id, "oracle"), ...} -- the label is what the user sees.
                return {f"{d.name} ({d.db_type.upper()})": (d.id, d.db_type) for d in dbs}
        # _done runs back on the UI thread with _fetch's result, so it may update widgets.
        def _done(db_map):
            self._db_map = db_map
            options = list(db_map.keys()) or ["No databases configured"]
            self.db_menu.configure(values=options)
            self.db_var.set("Select database...")
        # Start _fetch in a thread; when it returns, run _done(result) on the UI thread.
        run_in_thread(self, _fetch, _done)

    # WHAT: if another screen (the Databases panel's "AI Chat" action) asked for a specific database,
    #       pre-select it in the drop-down.
    # READS: app_config key "ai_chat_db_id". WRITES: clears that key (sets it to "") so it only applies once.
    # CALLED BY: self.after(200, ...) in __init__.
    def _check_context_db(self):
        try:
            db_id_str = config.get_from_db("ai_chat_db_id")
            if db_id_str:
                # Clear the request so it is not re-applied next time the screen opens.
                config.set_in_db("ai_chat_db_id", "")
                db_id = int(db_id_str)
                # Find the drop-down label whose database id matches, select it and run the same code
                # as a manual selection.
                for label, (did, dtype) in self._db_map.items():
                    if did == db_id:
                        self.db_var.set(label)
                        self._on_db_select(label)
                        break
        except Exception:
            # Ignore any problem (e.g. list not loaded yet): pre-selection is only a convenience.
            pass

    # WHAT: remembers which database the user picked and shows "✓ TYPE | AI: backend" in the top bar.
    # INPUTS: choice = the drop-down label text, e.g. "Prod (ORACLE)".
    # AFFECTS: sets self._selected_db_id / self._selected_db_type (used later by _send/_process).
    # CALLED BY: the drop-down (command=) and _check_context_db.
    def _on_db_select(self, choice: str):
        if choice in self._db_map:
            self._selected_db_id, self._selected_db_type = self._db_map[choice]
            from app.ai import get_ai_manager
            # Name of the currently active AI provider (e.g. "azure"), shown as information only.
            backend = get_ai_manager().get_backend_name()
            self.ai_status.configure(
                text=f"✓ {self._selected_db_type.upper()} | AI: {backend}",
                text_color=config.SUCCESS_GREEN)

    # WHAT: handles the Enter key in the text box: plain Enter sends; Shift+Enter inserts a new line.
    # INPUTS: event = Tk key event (event.state bit 0x1 is set when Shift is held).
    # RETURNS: "break" to stop Tk from also inserting a newline character.
    # CALLED BY: the "<Return>" binding in _build.
    def _on_enter(self, event):
        if not event.state & 0x1:  # No shift
            self._send()
            return "break"

    # WHAT: puts a quick-prompt text into the input box and sends it immediately.
    # CALLED BY: the quick-prompt buttons in _build.
    def _quick_send(self, prompt: str):
        # "1.0" means line 1, character 0 = the very start of the text box.
        self.input_box.delete("1.0", "end")
        self.input_box.insert("1.0", prompt)
        self._send()

    # WHAT: validates the typed question, shows it in the chat and starts the AI work in a background thread.
    # AFFECTS: clears the input box, disables the Send button until _process finishes, adds a user bubble.
    # CALLED BY: Send button, Enter key (_on_enter), _quick_send.
    def _send(self):
        # Read everything typed in the box (Tk adds a trailing newline, .strip() removes it).
        text = self.input_box.get("1.0", "end").strip()
        if not text:
            return
        # A database must be chosen first, otherwise there is nothing to run queries on.
        if not self._selected_db_id:
            self._add_system_message("⚠️ Please select a database first.")
            return

        self.input_box.delete("1.0", "end")
        # Disable the button so the user cannot send twice while waiting.
        self.send_btn.configure(state="disabled", text="...")
        self._add_user_message(text)
        # daemon=True means the thread will not keep the app alive when the window is closed.
        threading.Thread(target=self._process, args=(text,), daemon=True).start()

    # WHAT: THE MAIN WORK. Runs in a BACKGROUND thread (so the window never freezes):
    #   1) builds the conversation (system prompt + recent history + the new question),
    #   2) asks the AI; 3) if the AI replied with a JSON list of queries, runs them on the live database
    #   through the Query Engine; 4) asks the AI again to summarise the results in plain text;
    #   5) shows the answer (and result tables) in the chat.
    # INPUTS: user_text = the question typed by the user.
    # AFFECTS: network calls to the AI provider and to the monitored database (read-only queries,
    #          validated by the Query Engine). All UI updates are handed to the UI thread with self.after(0, ...).
    # CALLED BY: _send (via threading.Thread).
    def _process(self, user_text: str):
        try:
            from app.ai import get_ai_manager
            from app.ai import build_chat_system_prompt
            from app.ai import get_query_engine

            # ai = the AI provider wrapper; qe = the Query Engine that safely runs queries on the live DB.
            ai = get_ai_manager()
            qe = get_query_engine()
            db_type = self._selected_db_type

            # Build conversation
            # The system prompt tells the AI how to behave for this database type (defined in app/ai.py).
            system_prompt = build_chat_system_prompt(db_type)
            messages = [{"role": "system", "content": system_prompt}]
            # Add last 10 exchanges for context
            # (the last 20 stored messages = 10 user/assistant pairs, so the AI remembers the conversation)
            for m in self._messages[-20:]:
                if m["role"] in ("user", "assistant"):
                    messages.append({"role": m["role"], "content": m["content_text"]})
            messages.append({"role": "user", "content": user_text})

            # self.after(0, f) = "run f on the UI thread as soon as possible" (widgets must only be
            # touched from the UI thread, never from this background thread).
            self.after(0, lambda: self._add_thinking_indicator())

            # First AI call. Low temperature (0.15) = more predictable output; max_tokens caps the reply length.
            ai_response = ai.chat(messages, temperature=0.15, max_tokens=3000)

            # Check if AI returned queries
            # The AI is instructed to answer with a JSON list like [{"query": "...", "purpose": "..."}].
            # This regex finds the text from the first "[" to the last "]" (DOTALL = across several lines).
            import re
            query_match = re.search(r'\[.*\]', ai_response, re.DOTALL)
            executed_results = []

            if query_match:
                try:
                    # Convert the matched text into a Python list. Raises JSONDecodeError if it is not valid JSON.
                    queries_raw = json.loads(query_match.group())
                    # Only treat it as queries if it is a non-empty list whose first item has a "query" key.
                    if isinstance(queries_raw, list) and queries_raw and "query" in queries_raw[0]:
                        # Execute via Query Engine
                        # AFFECTS: runs the queries on the selected live database; returns a list of
                        # dicts with columns/rows/error/purpose for each query.
                        results = qe.execute_batch(self._selected_db_id, queries_raw, db_type)
                        executed_results = results

                        # Ask AI to format results for user
                        # Second AI call: send the raw results back and ask for a plain-text summary.
                        # default=str lets json.dumps handle dates/decimals that are not JSON types.
                        result_str = json.dumps(results, indent=2, default=str)
                        format_messages = messages + [
                            {"role": "assistant", "content": ai_response},
                            {"role": "user",
                             "content": f"Query results:\n{result_str}\n\nSummarize findings in plain text for the user."}
                        ]
                        final_response = ai.chat(format_messages, temperature=0.2, max_tokens=2000)
                        # Show the summary + result tables on the UI thread (r=/res= copy the values now).
                        self.after(0, lambda r=final_response, res=executed_results:
                                   self._remove_thinking_and_show(r, res, queries_raw))
                        return
                except (json.JSONDecodeError, KeyError):
                    # Not valid query JSON: fall through and show the AI's reply as ordinary text.
                    pass

            # No queries were run: just show the AI's text answer.
            self.after(0, lambda r=ai_response: self._remove_thinking_and_show(r, [], []))

        except Exception as e:
            # Any failure (AI down, DB error...) is shown to the user as an error bubble.
            # NOTE (observed, not changed): the lambda uses `e` after the except block has ended; Python
            # deletes `e` at that point, so this may raise NameError instead of showing the message.
            self.after(0, lambda: self._remove_thinking_and_show(f"❌ Error: {e}", [], []))
        finally:
            # Always re-enable the Send button, whether the request succeeded or failed.
            self.after(0, lambda: self.send_btn.configure(state="normal", text="Send ▶"))

    # WHAT: adds a small "🤖 AI is thinking..." box at the bottom of the chat.
    # AFFECTS: stores the box in self._thinking_frame so it can be removed later.
    # CALLED BY: _process (through self.after, on the UI thread).
    def _add_thinking_indicator(self):
        C = config
        frame = ctk.CTkFrame(self.chat_scroll, fg_color=C.CARD_COLOR,
                              corner_radius=8, height=40)
        frame.pack(fill="x", padx=12, pady=4, anchor="w")
        frame.pack_propagate(False)
        self._thinking_frame = frame
        ctk.CTkLabel(frame, text="🤖 AI is thinking...",
                     font=fonts.F(11),
                     text_color=C.TEXT_SECONDARY).pack(padx=12, pady=8)
        self._scroll_to_bottom()

    # WHAT: removes the "thinking" box and then draws the AI answer bubble.
    # INPUTS: response = text to show; results = list of query result dicts; queries = the queries the AI ran.
    # CALLED BY: _process (through self.after, on the UI thread).
    def _remove_thinking_and_show(self, response: str, results: list, queries: list):
        if hasattr(self, "_thinking_frame") and self._thinking_frame:
            try:
                self._thinking_frame.destroy()
            except Exception:
                pass
        self._add_ai_message(response, results, queries)

    # WHAT: draws the user's message as a red bubble on the right and records it in the history.
    # AFFECTS: appends to self._messages (so it becomes context for the next AI call).
    # CALLED BY: _send.
    def _add_user_message(self, text: str):
        C = config
        self._messages.append({"role": "user", "content_text": text,
                                "time": datetime.now().strftime("%H:%M")})
        # One row (frame) per message; the bubble is packed to the right side of that row.
        frame = ctk.CTkFrame(self.chat_scroll, fg_color="transparent")
        frame.pack(fill="x", padx=12, pady=4)

        bubble = ctk.CTkFrame(frame, fg_color=C.PRIMARY_RED, corner_radius=10)
        bubble.pack(side="right", anchor="e")
        ctk.CTkLabel(bubble, text=text, font=fonts.F(11),
                     text_color="white", wraplength=500, justify="left").pack(
            padx=12, pady=8)
        ctk.CTkLabel(frame, text=datetime.now().strftime("%H:%M"),
                     font=fonts.F(9),
                     text_color=C.TEXT_SECONDARY).pack(side="right", anchor="se", padx=4)
        self._scroll_to_bottom()

    # WHAT: draws the AI answer as a card on the left: header (name + time), the text, a small table for
    #       each query result (or an error line), and Copy / Copy Results buttons.
    # INPUTS: text = answer; results = list of dicts (keys: error, columns, rows, purpose); queries = unused here.
    # AFFECTS: appends to self._messages (role "assistant").
    # CALLED BY: _remove_thinking_and_show.
    def _add_ai_message(self, text: str, results: list, queries: list):
        C = config
        self._messages.append({"role": "assistant", "content_text": text,
                                "time": datetime.now().strftime("%H:%M"),
                                "results": results})
        frame = ctk.CTkFrame(self.chat_scroll, fg_color="transparent")
        frame.pack(fill="x", padx=12, pady=4)

        bubble = ctk.CTkFrame(frame, fg_color=C.CARD_COLOR, corner_radius=10)
        bubble.pack(side="left", anchor="w", fill="x", expand=True)

        # Header row
        hdr = ctk.CTkFrame(bubble, fg_color="transparent")
        hdr.pack(fill="x", padx=12, pady=(8, 4))
        ctk.CTkLabel(hdr, text="🤖 AI DBA",
                     font=fonts.F(10, "bold"),
                     text_color=C.PRIMARY_RED).pack(side="left")
        ctk.CTkLabel(hdr, text=datetime.now().strftime("%H:%M"),
                     font=fonts.F(9),
                     text_color=C.TEXT_SECONDARY).pack(side="right")

        # AI text
        ctk.CTkLabel(bubble, text=text, font=fonts.F(11),
                     text_color=C.TEXT_PRIMARY, wraplength=600,
                     justify="left", anchor="w").pack(
            anchor="w", padx=12, pady=(0, 6))

        # Query results tables
        # For each query result: show the error text if it failed, otherwise draw a table when it has data.
        if results:
            for i, r in enumerate(results):
                if r.get("error"):
                    ctk.CTkLabel(bubble, text=f"Query {i+1} error: {r['error']}",
                                 font=fonts.F(9),
                                 text_color=C.CRITICAL_RED).pack(anchor="w", padx=12)
                elif r.get("columns") and r.get("rows"):
                    self._result_table_inline(bubble, r["columns"], r["rows"], r.get("purpose", ""))

        # Copy button
        # `lambda t=text:` / `lambda r=results:` freeze the current values for the click handler.
        btn_row = ctk.CTkFrame(bubble, fg_color="transparent")
        btn_row.pack(fill="x", padx=12, pady=(2, 8))
        ctk.CTkButton(btn_row, text="📋 Copy", width=70, height=24,
                      fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                      font=fonts.F(9),
                      command=lambda t=text: self._copy(t)).pack(side="left")
        if results:
            ctk.CTkButton(btn_row, text="📋 Copy Results", width=100, height=24,
                          fg_color=C.INPUT_COLOR, hover_color=C.BORDER_COLOR,
                          font=fonts.F(9),
                          command=lambda r=results: self._copy_results(r)).pack(side="left", padx=4)

        self._scroll_to_bottom()

    # WHAT: draws one query result as a small table (header row + up to 15 data rows) inside an AI bubble.
    # INPUTS: parent = bubble frame; columns = list of column names; rows = list of row lists;
    #         purpose = short description of the query (shown as a title, cut to 60 characters).
    # NOTE: long values are cut (column names 20 chars, cell values 25 chars) so the table stays narrow.
    # CALLED BY: _add_ai_message.
    def _result_table_inline(self, parent, columns: list, rows: list, purpose: str):
        C = config
        if purpose:
            ctk.CTkLabel(parent, text=f"Results: {purpose[:60]}",
                         font=fonts.F(9, "bold"),
                         text_color=C.TEXT_SECONDARY).pack(anchor="w", padx=12, pady=(4, 2))

        tbl_frame = ctk.CTkFrame(parent, fg_color=C.BG_COLOR, corner_radius=4)
        tbl_frame.pack(fill="x", padx=12, pady=(0, 4))

        # Width of each column in pixels: share ~650 px between the columns, but keep it between 60 and 140.
        col_w = max(60, min(140, 650 // max(len(columns), 1)))

        # Header
        hdr = ctk.CTkFrame(tbl_frame, fg_color=C.INPUT_COLOR)
        hdr.pack(fill="x")
        for col in columns:
            ctk.CTkLabel(hdr, text=str(col)[:20],
                         font=fonts.F(9, "bold"),
                         text_color=C.TEXT_SECONDARY, width=col_w).pack(side="left", padx=3, pady=4)

        # Data rows
        # Only the first 15 rows are drawn; alternate two background colours (zebra stripes) for readability.
        for j, row in enumerate(rows[:15]):
            bg = C.CARD_COLOR if j % 2 == 0 else C.INPUT_COLOR
            r = ctk.CTkFrame(tbl_frame, fg_color=bg, height=24)
            r.pack(fill="x")
            r.pack_propagate(False)
            for val in row:
                ctk.CTkLabel(r, text=str(val)[:25],
                             font=fonts.F(9),
                             text_color=C.TEXT_PRIMARY, width=col_w).pack(
                    side="left", padx=3, pady=2)

        # Tell the user how many rows were left out.
        if len(rows) > 15:
            ctk.CTkLabel(tbl_frame, text=f"... {len(rows) - 15} more rows",
                         font=fonts.F(8),
                         text_color=C.TEXT_SECONDARY).pack(anchor="w", padx=6, pady=2)

    # WHAT: draws a grey info box (welcome text or warnings such as "select a database first").
    # NOTE: not stored in self._messages, so it is never sent to the AI.
    # CALLED BY: _welcome_msg, _send.
    def _add_system_message(self, text: str):
        C = config
        frame = ctk.CTkFrame(self.chat_scroll, fg_color=C.INPUT_COLOR, corner_radius=8)
        frame.pack(fill="x", padx=30, pady=6)
        ctk.CTkLabel(frame, text=text, font=fonts.F(10),
                     text_color=C.TEXT_SECONDARY, wraplength=650,
                     justify="left", anchor="w").pack(padx=14, pady=10)

    # WHAT: copies the AI answer text to the clipboard. Silently does nothing if pyperclip is unavailable.
    # CALLED BY: the "Copy" button in an AI bubble.
    def _copy(self, text: str):
        try:
            import pyperclip
            pyperclip.copy(text)
        except Exception:
            pass

    # WHAT: copies all result tables to the clipboard as tab-separated text (paste-able into Excel).
    # CALLED BY: the "Copy Results" button in an AI bubble.
    def _copy_results(self, results: list):
        try:
            import pyperclip
            # Build the text line by line: a header line of column names, then one line per row,
            # then an empty line between tables.
            lines = []
            for r in results:
                if r.get("columns") and r.get("rows"):
                    lines.append("\t".join(str(c) for c in r["columns"]))
                    for row in r["rows"]:
                        lines.append("\t".join(str(v) for v in row))
                    lines.append("")
            pyperclip.copy("\n".join(lines))
        except Exception:
            pass

    # WHAT: wipes the conversation (memory and screen) and shows the welcome box again.
    # CALLED BY: the "Clear Chat" button.
    def _clear_chat(self):
        self._messages = []
        # Destroy every widget inside the chat area (all bubbles).
        for w in self.chat_scroll.winfo_children():
            w.destroy()
        self._welcome_msg()

    # WHAT: scrolls the chat to the newest message.
    # NOTE: waits 100 ms so the new widgets are laid out first; uses a private attribute
    #       (_parent_canvas) of CTkScrollableFrame, which may change in future customtkinter versions.
    # CALLED BY: the _add_* methods.
    def _scroll_to_bottom(self):
        self.after(100, lambda: self.chat_scroll._parent_canvas.yview_moveto(1.0))
