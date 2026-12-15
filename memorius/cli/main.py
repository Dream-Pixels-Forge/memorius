"""memorius CLI — interact with your memory vault from the terminal.

Usage:
  memorius init              Initialize a new vault
  memorius setup             Download ONNX model and initialize vault
  memorius status            Show vault status
  memorius store <text>      Store a memory
  memorius search <query>    Semantic search across memories
  memorius mine <file>       Mine memories from a transcript file
  memorius diary <session>   Write a diary entry (interactive)
  memorius diaries           List recent diary entries
  memorius ls [vault]        Explore vault hierarchy
  memorius get <id>          Get a memory by ID
  memorius update <id>       Update a memory's content or metadata
  memorius delete <id>       Delete a memory by ID (validation + confirmation)
  memorius prune             Find and archive stale memories by decay score
  memorius serve             Start the MCP server (stdio)
  memorius serve-rest        Start the REST API server
  memorius bookcase          Launch the 3D vault bookcase (browser, loopback)
  memorius config            Show current config
  memorius obsidian list     List notes in an Obsidian vault
  memorius obsidian import   Import Obsidian notes as memories
  memorius obsidian export   Export memories as Obsidian notes
  memorius graph view        Open interactive knowledge graph in browser
  memorius graph export-html Export standalone interactive HTML graph
  memorius web <query>     Search the internet (web fallback)
  memorius learn <text>      Store an agent learning
  memorius recall <query>    Recall past agent learnings
  memorius learnings         List all agent learnings with stats
  memorius apply-learning    Mark a learning as applied
  memorius learning-stats    Get learning statistics
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from memorius import __version__
from memorius.config import DEFAULT_CONFIG_DIR, DEFAULT_CONFIG_PATH, load_config
from memorius.vault import VaultEngine
from memorius.web_search import should_fallback, web_fallback_enabled

logging.basicConfig(
    level=logging.WARNING,
    format="%(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("memorius.cli")


def _ensure_utf8_streams():
    """Force UTF-8 on stdout/stderr so emoji/icons (e.g. the factcheck verdict
    glyphs) don't crash on Windows cp1252 consoles. Best-effort: a stream
    that can't be reconfigured (e.g. piped to a file) is left untouched."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def main():
    """CLI entry point: run the command; never end in a raw traceback (#59).

    Unexpected errors print one clean line plus a remediation hint and exit
    1; ``--debug`` re-raises so the full traceback stays available; Ctrl-C
    exits 130 with "Aborted.".
    """
    debug = "--debug" in sys.argv[1:]
    try:
        _main()
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:  # top-level CLI safety net (SystemExit passes through)
        if debug:
            raise
        print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        hint = _remediation(exc)
        if hint:
            print(f"   {hint}", file=sys.stderr)
        print("   Re-run with --debug for the full traceback.", file=sys.stderr)
        raise SystemExit(1)


def _remediation(exc: BaseException) -> str | None:
    """A next step to suggest for an unexpected error (None = message says it all)."""
    import sqlite3

    text = str(exc).lower()
    if isinstance(exc, sqlite3.OperationalError) and "locked" in text:
        return ("The vault database is busy: stop other memorius processes "
                "(e.g. a running `memorius serve`) and retry.")
    if isinstance(exc, sqlite3.DatabaseError) or "drift" in text or "inconsisten" in text:
        return ("The vault may be inconsistent: run `memorius doctor`, then "
                "`memorius repair` if it reports drift.")
    if isinstance(exc, PermissionError):
        return ("Check permissions on the storage path (`memorius config` shows it) "
                "or point MEMORIUS_STORAGE_PATH somewhere writable.")
    if isinstance(exc, FileNotFoundError):
        return "Run `memorius init` to create the config and storage directory."
    if isinstance(exc, ImportError):
        return "A dependency is missing or broken: reinstall with `pip install -U memorius`."
    if isinstance(exc, ValueError):
        return None  # validation errors already say what to fix
    return "If this keeps happening, run `memorius doctor` to check the vault."


def _prompt(label: str, usage: str, *, required: bool = True) -> str | None:
    """input() that survives piped / closed stdin (#59).

    On EOF a required prompt prints how to pass the value as an argument and
    returns None (caller aborts); an optional prompt just returns "".
    """
    try:
        return input(label).strip()
    except EOFError:
        if not required:
            return ""
        print(f"\nAborted. No input on stdin; pass it as an argument: {usage}")
        return None


def _main():
    _ensure_utf8_streams()
    parser = argparse.ArgumentParser(
        "memorius",
        description="Memory vault for any AI agent — store, search, and organize memories.",
    )
    parser.add_argument("--version", action="store_true", help="Show version")
    parser.add_argument("--config", default=None, help="Path to config file")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")

    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("init", help="Initialize a new vault")
    
    setup_p = subparsers.add_parser("setup", help="Download ONNX model and initialize vault")
    setup_p.add_argument("--force", action="store_true", help="Re-download model even if exists")
    setup_p.add_argument("--skip-model", action="store_true", help="Skip model download, only init vault")
    
    status_p = subparsers.add_parser("status", help="Show vault status")
    status_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    store_p = subparsers.add_parser("store", help="Store a memory")
    store_p.add_argument("content", nargs="?", default=None, help="Memory content")
    store_p.add_argument("--vault", default="main", help="Vault name")
    store_p.add_argument("--shelf", default="default", help="Shelf name")
    store_p.add_argument("--folder", default="default", help="Folder name")
    store_p.add_argument("--note", default="default", help="Note name")
    store_p.add_argument("--ttl", type=int, default=None, metavar="DAYS",
                         help="Time-to-live in days; memory expires after N days")
    store_p.add_argument("--agent", default=None,
                         help="Writer identity to record (default: agent.name config, MEMORIUS_AGENT, or 'cli')")
    store_p.add_argument("--writer-key", default=None,
                         help="Optional writer key recorded in provenance")
    store_p.add_argument("--evidence", default=None,
                         help="Optional JSON object with evidence (quote/url/span) for this memory")

    search_p = subparsers.add_parser("search", help="Semantic search")
    search_p.add_argument("query", nargs="?", default=None, help="Search query")
    search_p.add_argument("--n", type=int, default=10, help="Number of results")
    search_p.add_argument("--vault", default=None, help="Filter by vault")
    search_p.add_argument("--shelf", default=None, help="Filter by shelf")
    search_p.add_argument("--folder", default=None, help="Filter by folder (Chroma metadata)")
    search_p.add_argument("--note", default=None, help="Filter by note (Chroma metadata)")
    search_p.add_argument("--tag", action="append", default=None, help="Filter by tag (repeatable; memory must carry ALL supplied tags)")
    search_p.add_argument("--expand-graph", action="store_true", help="Also pull in 1-hop graph-linked memories (\"you also worked on X\")")
    search_p.add_argument("--rerank", action="store_true", help="Cross-encoder rerank results (requires memorius[ranker])")
    search_p.add_argument("--web", action="store_true", help="Fall back to web search if local recall is thin")
    search_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")
    search_p.add_argument(
        "--redact-evidence",
        dest="redact_evidence",
        action="store_true",
        help="Redact evidence quotes/URLs from provenance in the output",
    )

    mine_p = subparsers.add_parser("mine", help="Mine memories from a transcript")
    mine_p.add_argument("file", nargs="?", default=None, help="Transcript file path")
    mine_p.add_argument("--vault", default="main", help="Vault name")
    mine_p.add_argument("--text", default=None, help="Transcript text (inline)")
    mine_p.add_argument("--agent", default=None,
                        help="Writer identity to record (default: agent.name config, MEMORIUS_AGENT, or 'cli')")
    mine_p.add_argument("--writer-key", default=None,
                        help="Optional writer key recorded in provenance")
    mine_p.add_argument("--evidence", default=None,
                        help="Optional JSON object with evidence (quote/url/span) for these memories")

    diary_p = subparsers.add_parser("diary", help="Write a diary entry")
    diary_p.add_argument("session_id", nargs="?", default=None, help="Session ID")
    diary_p.add_argument("--title", default="", help="Diary title")
    diary_p.add_argument("--summary", default="", help="Diary summary")
    diary_p.add_argument("--content", default="", help="Diary content")
    diary_p.add_argument("--vault", default="main", help="Vault name")
    diary_p.add_argument("--exchange-count", type=int, default=0, help="Number of exchanges in session")

    subparsers.add_parser("diaries", help="List recent diary entries")
    p = subparsers.add_parser("ls", help="Explore vault hierarchy")
    p.add_argument("--vault", default=None, help="Vault to explore (default: all)")

    serve_p = subparsers.add_parser("serve", help="Start MCP server (stdio)")
    serve_p.add_argument("--port", type=int, default=8911, help="Not used for stdio")
    serve_p.add_argument(
        "--reclaim",
        action="store_true",
        help="Reclaim the lock from an orphaned memorius serve instance",
    )

    serve_rest_p = subparsers.add_parser("serve-rest", help="Start REST API server")
    serve_rest_p.add_argument("--port", type=int, default=None, help="Port")
    serve_rest_p.add_argument("--host", default=None, help="Host (default: 127.0.0.1)")
    serve_rest_p.add_argument("--daemon", action="store_true", help="Run as background daemon")
    serve_rest_p.add_argument("--stop", action="store_true", help="Stop running daemon")
    serve_rest_p.add_argument("--pid-file", default=None, help="PID file path")
    serve_rest_p.add_argument("--tls-cert", default=None, help="Path to TLS certificate file (PEM)")
    serve_rest_p.add_argument("--tls-key", default=None, help="Path to TLS private key file (PEM)")
    serve_rest_p.add_argument("--insecure", action="store_true", help="Run without TLS (plaintext HTTP). Not recommended for production.")

    bookcase_p = subparsers.add_parser("bookcase", help="Launch the 3D vault bookcase (browser, loopback)")
    bookcase_p.add_argument("--port", type=int, default=None, help="REST API port (default: 8912)")
    bookcase_p.add_argument("--static-port", dest="static_port", type=int, default=None,
                            help="Static asset port for the bookcase page (default: 8400)")
    bookcase_p.add_argument("--no-browser", action="store_true",
                            help="Print the URL but don't open a browser")

    config_p = subparsers.add_parser("config", help="Show configuration")
    config_p.add_argument("--show", action="store_true", default=True, help="Show config")
    config_p.add_argument("--path", action="store_true", help="Show config file path")

    # ── New v0.2.0 commands ──
    consolidate_p = subparsers.add_parser("consolidate", help="Consolidate similar memories")
    consolidate_p.add_argument("--vault", default=None, help="Filter by vault")
    consolidate_p.add_argument("--threshold", type=float, default=0.80, help="Similarity threshold (0-1)")
    consolidate_p.add_argument("--dry-run", action="store_true", help="Preview without changes")
    consolidate_p.add_argument("--snapshot-dir", default=None, help="Directory to save consolidation snapshot before archiving")

    extract_p = subparsers.add_parser("extract", help="Extract memories from conversation")
    extract_p.add_argument("file", nargs="?", default=None, help="Conversation file path")
    extract_p.add_argument("--text", default=None, help="Conversation text (inline)")
    extract_p.add_argument("--vault", default="main", help="Target vault")
    extract_p.add_argument("--shelf", default="extracted", help="Target shelf")
    extract_p.add_argument("--backend", default="auto", choices=["auto", "openai", "ollama", "regex"], help="LLM backend")

    factcheck_p = subparsers.add_parser("factcheck", help="Fact-check against stored memories")
    factcheck_p.add_argument("statement", nargs="?", default=None, help="Statement to verify")
    factcheck_p.add_argument("--vault", default=None, help="Filter by vault")
    factcheck_p.add_argument("--web", action="store_true", help="Cross-check uncertain claims against the web")

    context_p = subparsers.add_parser("context", help="Get memory context for injection")
    context_p.add_argument("query", nargs="?", default=None, help="Topic to search for")
    context_p.add_argument("--vault", default=None, help="Filter by vault")
    context_p.add_argument("--max", type=int, default=5, help="Max items")
    context_p.add_argument("--web", action="store_true", help="Augment with web results if no local context")

    web_p = subparsers.add_parser("web", help="Search the internet (web fallback)")
    web_p.add_argument("query", nargs="?", default=None, help="Search query")
    web_p.add_argument("--max", type=int, default=5, help="Max results")
    web_p.add_argument("--provider", default=None, help="Provider override (duckduckgo|mock)")

    profile_p = subparsers.add_parser("profile", help="Build session memory profile")
    profile_p.add_argument("session_id", nargs="?", default=None, help="Session ID")
    profile_p.add_argument("--vault", default="main", help="Vault name")

    stats_p = subparsers.add_parser("stats", help="Show memory statistics")
    stats_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    delete_p = subparsers.add_parser("delete", help="Delete a memory by ID")
    delete_p.add_argument("memory_id", help="Memory UUID to delete")
    delete_p.add_argument("--vault", default=None, help="Vault scope (must match memory's vault)")
    delete_p.add_argument("--shelf", default=None, help="Shelf scope (must match memory's shelf)")
    delete_p.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    delete_p.add_argument("--dry-run", action="store_true", help="Preview without deleting")

    get_p = subparsers.add_parser("get", help="Get a memory by ID")
    get_p.add_argument("memory_id", help="Memory UUID to retrieve")
    get_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")
    get_p.add_argument(
        "--redact-evidence",
        dest="redact_evidence",
        action="store_true",
        help="Redact evidence quotes/URLs from provenance in the output",
    )

    update_p = subparsers.add_parser("update", help="Update a memory's content or metadata")
    update_p.add_argument("memory_id", help="Memory UUID to update")
    update_p.add_argument("--content", default=None, help="New content (omit to keep existing)")
    update_p.add_argument("--metadata", default=None, help="JSON metadata to shallow-merge")
    update_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    prune_p = subparsers.add_parser("prune", help="Find and archive stale memories")
    prune_p.add_argument("--threshold", type=float, default=0.1, help="Decay score threshold (default: 0.1)")
    prune_p.add_argument("--dry-run", action="store_true", help="Preview without touching memories")
    prune_p.add_argument("--delete", dest="hard_delete", action="store_true", help="Hard-delete instead of soft-archive")
    prune_p.add_argument("--confirm", action="store_true", help="Confirm hard-delete (required with --delete)")
    prune_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    export_p = subparsers.add_parser("export", help="Export vault to JSON or Markdown")
    export_p.add_argument("dest", help="Output file path (.json) or directory (for markdown)")
    export_p.add_argument("--format", choices=["json", "markdown"], default="json", help="Export format (default: json)")

    import_p = subparsers.add_parser("import", help="Import vault from a JSON export")
    import_p.add_argument("src", help="JSON export file to import")
    import_p.add_argument("--replace", action="store_true", help="Overwrite existing memories instead of skipping")

    subparsers.add_parser("doctor", help="Run health checks on the vault")

    repair_p = subparsers.add_parser(
        "repair",
        help="Report vector/metadata drift — optionally re-embed missing vectors or remove orphaned ones",
    )
    repair_p.add_argument("--vault", default=None, help="Restrict the repair to a single vault")
    repair_p.add_argument("--reindex", action="store_true",
                          help="Re-embed content for metadata rows whose vector is missing. "
                               "Stop everything else using Memorius first")
    repair_p.add_argument("--remove-orphans", action="store_true",
                          help="Permanently delete vectors with no metadata row. These may be "
                               "valid memories from very old versions: review with "
                               "--dry-run --json, stop everything else using Memorius and "
                               "back up the storage directory first")
    repair_p.add_argument("--dry-run", action="store_true",
                          help="Preview changes without touching the vector store")
    repair_p.add_argument("--backfill-provenance", action="store_true",
                          help="Stamp method=legacy on records without provenance (opt-in; idempotent)")
    repair_p.add_argument("--json", dest="output_json", action="store_true",
                         help="Output as JSON")

    list_p = subparsers.add_parser("list", help="List memories with cursor pagination")
    list_p.add_argument("--vault", help="Filter by vault")
    list_p.add_argument("--limit", type=int, default=10, help="Max results per page (default: 10)")
    list_p.add_argument("--cursor", help="Cursor for next page (timestamp)")

    # ── Graph subcommands ──
    graph_p = subparsers.add_parser("graph", help="Visualize and inspect the knowledge graph")
    graph_sub = graph_p.add_subparsers(dest="subcommand")

    g_view_p = graph_sub.add_parser("view", help="Open interactive knowledge graph visualizer in browser")
    g_view_p.add_argument("--vault", default=None, help="Filter by vault")
    g_view_p.add_argument("--shelf", default=None, help="Filter by shelf")
    g_view_p.add_argument("--relation", default=None, help="Filter by relation type (related, references, contradicts, co_occurs)")
    g_view_p.add_argument("--min-weight", type=float, default=0.0, help="Minimum edge weight (default: 0.0)")
    g_view_p.add_argument("--limit", type=int, default=500, help="Max nodes to display (default: 500)")
    g_view_p.add_argument("--no-open", action="store_true", help="Don't open browser automatically")

    g_export_p = graph_sub.add_parser("export-html", help="Export standalone interactive HTML visualization")
    g_export_p.add_argument("--output", "-o", default="graph.html", help="Output file path (default: graph.html)")
    g_export_p.add_argument("--vault", default=None, help="Filter by vault")
    g_export_p.add_argument("--shelf", default=None, help="Filter by shelf")
    g_export_p.add_argument("--relation", default=None, help="Filter by relation type")
    g_export_p.add_argument("--min-weight", type=float, default=0.0, help="Minimum edge weight")
    g_export_p.add_argument("--limit", type=int, default=500, help="Max nodes to export")

    graph_sub.add_parser("stats", help="Display knowledge graph statistics")

    g_json_p = graph_sub.add_parser("json", help="Output graph topology as JSON")
    g_json_p.add_argument("--vault", default=None, help="Filter by vault")
    g_json_p.add_argument("--shelf", default=None, help="Filter by shelf")
    g_json_p.add_argument("--relation", default=None, help="Filter by relation type")
    g_json_p.add_argument("--min-weight", type=float, default=0.0, help="Minimum edge weight")
    g_json_p.add_argument("--limit", type=int, default=500, help="Max nodes")

    # ── Obsidian subcommands ──
    obsidian_p = subparsers.add_parser("obsidian", help="Interact with Obsidian vaults")
    obsidian_sub = obsidian_p.add_subparsers(dest="subcommand")

    list_p = obsidian_sub.add_parser("list", help="List notes in Obsidian vault")
    list_p.add_argument("--vault", dest="obsidian_vault", default=None, help="Path to Obsidian vault (default: $OBSIDIAN_VAULT_PATH or ~/Documents/Obsidian Vault)")

    import_p = obsidian_sub.add_parser("import", help="Import Obsidian notes as memories")
    import_p.add_argument("--vault", dest="obsidian_vault", default=None, help="Path to Obsidian vault")
    import_p.add_argument("--target-vault", default="main", help="Target memorius vault (default: main)")
    import_p.add_argument("--target-shelf", default="obsidian", help="Target memorius shelf (default: obsidian)")
    import_p.add_argument("--tag", default=None, help="Only import notes with this tag")
    import_p.add_argument("--dry-run", action="store_true", help="Show what would be imported without writing")

    export_p = obsidian_sub.add_parser("export", help="Export memorius memories as Obsidian notes")
    export_p.add_argument("--vault", dest="obsidian_vault", default=None, help="Path to Obsidian vault")
    export_p.add_argument("--source-vault", default="main", help="Source memorius vault (default: main)")
    export_p.add_argument("--source-shelf", default=None, help="Filter by shelf (default: all)")
    export_p.add_argument("--dry-run", action="store_true", help="Show what would be exported without writing")

    # ── Learning subcommands ──
    learn_p = subparsers.add_parser("learn", help="Store an agent learning")
    learn_p.add_argument("content", nargs="?", default=None, help="Learning content")
    learn_p.add_argument("--category", required=True,
                         choices=["bug_fix", "strategy", "pattern", "self_improvement",
                                  "tool_usage", "code_snippet", "workflow"],
                         help="Learning category")
    learn_p.add_argument("--context", default="", help="What was the situation/problem")
    learn_p.add_argument("--solution", default="", help="How it was solved")
    learn_p.add_argument("--tag", action="append", default=None, help="Additional tags (repeatable)")
    learn_p.add_argument("--vault", default="main", help="Target vault")
    learn_p.add_argument("--confidence", type=float, default=1.0, help="Confidence score 0-1")

    recall_p = subparsers.add_parser("recall", help="Recall past agent learnings")
    recall_p.add_argument("query", nargs="?", default=None, help="What to search for")
    recall_p.add_argument("--category", default=None,
                          choices=["bug_fix", "strategy", "pattern", "self_improvement",
                                   "tool_usage", "code_snippet", "workflow"],
                          help="Filter by category")
    recall_p.add_argument("--tag", action="append", default=None, help="Filter by tags (repeatable)")
    recall_p.add_argument("--vault", default=None, help="Filter by vault")
    recall_p.add_argument("--limit", type=int, default=10, help="Max results")

    learnings_p = subparsers.add_parser("learnings", help="List all agent learnings with stats")
    learnings_p.add_argument("--category", default=None,
                             choices=["bug_fix", "strategy", "pattern", "self_improvement",
                                      "tool_usage", "code_snippet", "workflow"],
                             help="Filter by category")
    learnings_p.add_argument("--vault", default=None, help="Filter by vault")
    learnings_p.add_argument("--limit", type=int, default=50, help="Max results")
    learnings_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    apply_p = subparsers.add_parser("apply-learning", help="Mark a learning as applied")
    apply_p.add_argument("learning_id", help="Memory UUID of the learning to mark")

    learning_stats_p = subparsers.add_parser("learning-stats", help="Get learning statistics")
    learning_stats_p.add_argument("--vault", default=None, help="Filter by vault")
    learning_stats_p.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    args = parser.parse_args()

    if args.version:
        print(f"memorius v{__version__}")
        return

    if args.debug:
        logging.getLogger("memorius").setLevel(logging.DEBUG)

    if args.command is None:
        parser.print_help()
        return

    # Load config and create engine
    config = load_config(args.config)

    # Single-instance guard (issue #43): a second `memorius serve` against
    # the same storage dir must fail fast instead of joining a
    # cross-process WAL lock-contention pool. Runs BEFORE VaultEngine so
    # a losing process opens no vault files.
    if args.command == "serve":
        from memorius.single_instance import (
            ServeAlreadyRunningError,
            acquire_serve_lock,
        )

        try:
            _serve_lock = acquire_serve_lock(config, reclaim=getattr(args, "reclaim", False))
        except ServeAlreadyRunningError as exc:
            print(
                f"memorius: {exc}",
                file=sys.stderr,
            )
            print(
                f"   Stop that instance (kill {exc.pid} or stop its MCP host) and retry,\n"
                f"   or rerun with `memorius serve --reclaim` to take over an orphaned instance,\n"
                f"   or point this instance at a different storage path via MEMORIUS_STORAGE_PATH.",
                file=sys.stderr,
            )
            raise SystemExit(1)

    engine = VaultEngine(config)

    # Dispatch
    commands = {
        "init": cmd_init,
        "setup": cmd_setup,
        "status": cmd_status,
        "store": cmd_store,
        "search": cmd_search,
        "mine": cmd_mine,
        "diary": cmd_diary,
        "diaries": cmd_diaries,
        "ls": cmd_ls,
        "serve": cmd_serve,
        "serve-rest": cmd_serve_rest,
        "bookcase": cmd_bookcase,
        "config": cmd_config,
        "obsidian": cmd_obsidian,
        "consolidate": cmd_consolidate,
        "extract": cmd_extract,
        "factcheck": cmd_factcheck,
        "context": cmd_context,
        "web": cmd_web,
        "profile": cmd_profile,
        "stats": cmd_stats,
        "delete": cmd_delete,
        "get": cmd_get,
        "update": cmd_update,
        "prune": cmd_prune,
        "export": cmd_export,
        "import": cmd_import,
        "doctor": cmd_doctor,
        "repair": cmd_repair,
        "list": cmd_list,
        "graph": cmd_graph,
        "learn": cmd_learn,
        "recall": cmd_recall,
        "learnings": cmd_learnings,
        "apply-learning": cmd_apply_learning,
        "learning-stats": cmd_learning_stats,
    }
    handler = commands.get(args.command)
    if handler:
        handler(engine, args, config)  # errors reach main()'s handler (#59)
    else:
        print(f"Unknown command: {args.command}")


def cmd_init(engine, args, config):
    """Initialize the vault — ensures config dir and storage exists."""
    DEFAULT_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not DEFAULT_CONFIG_PATH.exists():
        from memorius.config import DEFAULT_CONFIG_YAML
        DEFAULT_CONFIG_PATH.write_text(DEFAULT_CONFIG_YAML)
        print(f"Created config: {DEFAULT_CONFIG_PATH}")
    else:
        print(f"Config exists: {DEFAULT_CONFIG_PATH}")

    engine._meta.ensure_vault("main", "Main vault")
    print("Vault initialized: main")
    print(f"Storage: {config.get('storage', {}).get('path', '~/.memorius/data')}")
    print(f"Embeddings: {config.get('embeddings', {}).get('provider', 'chroma-default')}")


def cmd_setup(engine, args, config):
    """Download ONNX model and initialize vault."""
    from memorius.model_download import get_model_path, is_model_downloaded, setup_model
    
    print("memorius setup")
    print("=" * 50)
    
    # Step 1: Initialize vault
    print("\n1. Initializing vault...")
    DEFAULT_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not DEFAULT_CONFIG_PATH.exists():
        from memorius.config import DEFAULT_CONFIG_YAML
        DEFAULT_CONFIG_PATH.write_text(DEFAULT_CONFIG_YAML)
        print(f"   Created config: {DEFAULT_CONFIG_PATH}")
    else:
        print(f"   Config exists: {DEFAULT_CONFIG_PATH}")
    
    engine._meta.ensure_vault("main", "Main vault")
    print("   Vault initialized: main")
    
    # Step 2: Download ONNX model
    if args.skip_model:
        print("\n2. Skipping model download (--skip-model)")
    else:
        print("\n2. Setting up ONNX model...")
        if is_model_downloaded() and not args.force:
            print(f"   Model already downloaded: {get_model_path()}")
        else:
            if args.force:
                print("   Force mode: re-downloading model...")
            success = setup_model(force=args.force)
            if not success:
                print("\nSetup completed with errors.")
                print("The vault is ready, but the ONNX model failed to download.")
                print("You can try again later with: memorius setup --force")
                return
    
    # Step 3: Verify
    print("\n3. Verification...")
    status = engine.status()
    print(f"   Embeddings: {status['embedding_provider']} (dim={status['embedding_dimension']})")
    
    print("\n" + "=" * 50)
    print("Setup complete!")
    print("\nNext steps:")
    print("  memorius store 'My first memory'  # Store a memory")
    print("  memorius search 'first memory'    # Search for it")
    print("  memorius status                   # Check vault status")


def _status_json(engine) -> dict:
    """Gather what `memorius status` shows as a JSON-serializable dict."""
    status = engine.status()
    diaries = engine._meta.list_diaries(limit=5)
    return {
        "vaults": status["vaults"],
        "memories": status["memories"],
        "embedding": _embedding_json(status),
        "diaries": [
            {
                "created_at": d["created_at"],
                "session_id": d["session_id"],
                "title": d.get("title") or "",
            }
            for d in diaries
        ],
    }


def cmd_status(engine, args, config):
    """Show vault status."""
    if getattr(args, "output_json", False):
        print(json.dumps(_status_json(engine), sort_keys=True))
        return

    status = engine.status()
    print(f"  Vaults:       {status['vaults']}")
    print(f"  Memories:     {status['memories']}")
    print(f"  Embeddings:   {status['embedding_provider']} (dim={status['embedding_dimension']})")
    print()
    diaries = engine._meta.list_diaries(limit=5)
    if diaries:
        print("Recent diaries:")
        for d in diaries:
            print(f"  [{d['created_at'][:19]}] {d.get('title', 'untitled')} ({d['session_id']})")
    else:
        print("No diaries yet.")


from memorius.provenance import resolve_writer


def _cli_writer(args, config) -> str:
    """Writer identity for CLI writes: --agent, agent.name config, env, or 'cli'."""
    writer = resolve_writer(getattr(args, "agent", None), config)
    return writer if writer != "unknown" else "cli"


def _cli_evidence(args) -> dict | None:
    raw = getattr(args, "evidence", None)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        print("Error: --evidence must be valid JSON")
        return None
    if not isinstance(value, dict):
        print("Error: --evidence must be a JSON object")
        return None
    return value


def cmd_store(engine, args, config):
    """Store a memory. Reads from stdin if no content arg."""
    content = args.content
    if not content:
        content = sys.stdin.read().strip()
    if not content:
        print("Error: content required (pass as argument or pipe to stdin)")
        return

    memory = engine.store(
        content=content,
        vault=args.vault,
        shelf=args.shelf,
        folder=args.folder,
        note=args.note,
        ttl_days=args.ttl,
        writer=_cli_writer(args, config),
        writer_key=getattr(args, "writer_key", None),
        method="store",
        source={"type": "cli"},
        evidence=_cli_evidence(args),
    )
    print(f"Stored: {memory.id}")
    print(f"  Path: {memory.vault}/{memory.shelf}/{memory.folder}/{memory.note}")
    if args.ttl is not None:
        print(f"  Expires: {args.ttl} days")


def cmd_search(engine, args, config):
    """Semantic search across memories."""
    query = args.query
    if not query:
        query = sys.stdin.read().strip()
    if not query:
        print("Error: query required (pass as argument or pipe to stdin)")
        return

    results = engine.search(
        query=query,
        vault=args.vault,
        shelf=args.shelf,
        limit=args.n,
        expand_graph=getattr(args, "expand_graph", False),
        folder=getattr(args, "folder", None),
        note=getattr(args, "note", None),
        tags=getattr(args, "tag", None),
        rerank=getattr(args, "rerank", False),
    )
    if getattr(args, "output_json", False):
        redact = getattr(args, "redact_evidence", False)
        out = []
        for m in results:
            d = m.to_dict(redact_evidence=redact)
            d.pop("vector", None)
            out.append(d)
        print(json.dumps({"query": query, "count": len(results), "results": out}, indent=2))
        return
    print(f'Search: "{query}"')
    if getattr(args, "expand_graph", False):
        print("(graph expansion: on)")
    print(f"Results: {len(results)}")
    print()
    for i, m in enumerate(results, 1):
        print(f"{i}. [{m.vault}/{m.shelf}/{m.folder}/{m.note}]")
        print(f"   {m.content[:200]}")
        if len(m.content) > 200:
            print("   ...")
        print()

    # Web fallback — only if local recall is thin ("if needed").
    if web_fallback_enabled(args, config) and should_fallback(len(results), config):
        from memorius.web_search import get_web_provider
        provider = get_web_provider(config)
        if provider:
            web = provider.search(
                query,
                max_results=config.get("retrieval", {}).get("web_max_results", 5),
            )
            print("Web results (from internet):")
            if not web:
                print("  (no web results)")
            for r in web:
                print(f"  - {r.title}")
                print(f"    {r.url}")
                if r.snippet:
                    print(f"    {r.snippet[:160]}")


def cmd_mine(engine, args, config):
    """Mine memories from a transcript."""
    text = args.text
    if not text and args.file:
        text = Path(args.file).read_text()
    if not text:
        text = sys.stdin.read().strip()
    if not text:
        print("Error: transcript required (--text, <file>, or stdin)")
        return

    memories = engine.mine(
        text=text,
        vault=args.vault,
        writer=_cli_writer(args, config),
        writer_key=getattr(args, "writer_key", None),
        source={"type": "cli"},
        evidence=_cli_evidence(args),
    )
    print(f"Mined {len(memories)} memories into {args.vault}/conversations/mined/transcript")


def cmd_diary(engine, args, config):
    """Write a diary entry."""
    usage = "memorius diary <session_id> --title ... --summary ..."
    session_id = args.session_id or _prompt("Session ID: ", usage)
    if session_id is None:
        return
    if not session_id:
        print("Error: session_id required")
        return
    title = args.title or _prompt("Title: ", usage, required=False)
    summary = args.summary or _prompt("Summary: ", usage, required=False)

    entry = engine.write_diary(
        session_id=session_id,
        vault=args.vault,
        title=title,
        summary=summary,
        content=args.content,
        exchange_count=args.exchange_count,
    )
    print(f"Diary written: {entry['id']}")


def cmd_diaries(engine, args, config):
    """List recent diary entries."""
    diaries = engine._meta.list_diaries(limit=10)
    if not diaries:
        print("No diary entries.")
        return
    for d in diaries:
        print(f"[{d['created_at'][:19]}] {d['title'] or 'untitled'}")
        print(f"  Session: {d['session_id']} | Vault: {d['vault']}")
        if d['summary']:
            print(f"  Summary: {d['summary'][:200]}")
        print()


def cmd_ls(engine, args, config):
    """Explore vault hierarchy."""
    vaults = engine._meta.list_vaults()
    if not vaults:
        print("No vaults. Run: memorius init")
        return
    for v in vaults:
        print(f"{v['name']}/")
        shelves = engine._meta.list_shelves(v['name'])
        for sh in shelves:
            print(f"  {sh['name']}/")
            folders = engine._meta.list_folders(v['name'], sh['name'])
            for f in folders[:5]:
                print(f"    {f['name']}/")
                notes = engine._meta.list_notes(v['name'], sh['name'], f['name'])
                for n in notes:
                    print(f"      {n['name']} ({n['memory_count']} memories)")
            if len(folders) > 5:
                print(f"    ... and {len(folders) - 5} more folders")


def cmd_serve(engine, args, config):
    """Start the MCP server (stdio)."""
    import faulthandler
    import signal

    from memorius.mcp_server import McpServer

    server = McpServer(engine)
    # A wedged server is otherwise undiagnosable: `kill -USR1 <pid>` now prints
    # every thread's stack, so the next hang can be attributed instead of
    # guessed at.
    try:
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    except (AttributeError, ValueError):  # Windows has no SIGUSR1; non-main thread
        pass
    print("memorius MCP server starting (stdio)...", file=sys.stderr)
    print("send SIGUSR1 to dump thread stacks", file=sys.stderr)
    server.run()


def cmd_serve_rest(engine, args, config):
    """Start the REST API server."""
    config_server = config.get("server", {})
    host = args.host or config_server.get("host", "127.0.0.1")
    port = args.port or config_server.get("rest_port", 8912)
    pid_file = Path(args.pid_file or (DEFAULT_CONFIG_DIR / "serve.pid"))
    insecure = getattr(args, "insecure", False)
    tls_cert = getattr(args, "tls_cert", None)
    tls_key = getattr(args, "tls_key", None)

    # TLS required unless --insecure is explicitly passed
    if not insecure and not (tls_cert and tls_key):
        print(
            "Error: TLS is required for memorius serve-rest. "
            "Provide --tls-cert and --tls-key, or use --insecure for plaintext HTTP.",
            file=sys.stderr,
        )
        sys.exit(1)

    if getattr(args, "stop", False):
        _stop_daemon(pid_file)
        return

    if getattr(args, "daemon", False):
        _start_daemon(
            engine, host, port, pid_file,
            tls_cert=tls_cert,
            tls_key=tls_key,
            insecure=insecure,
        )
    else:
        from memorius.rest_server import run_rest_server
        run_rest_server(
            engine, host=host, port=port,
            tls_cert=tls_cert,
            tls_key=tls_key,
            insecure=insecure,
        )


def _bc_port_in_use(port: int) -> bool:
    import socket
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def _bc_health_check(base: str, timeout: float) -> bool:
    import time as _time
    import urllib.request
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            _time.sleep(0.5)
    return False


def cmd_bookcase(engine, args, config):
    """Launch the 3D vault bookcase (loopback only).

    Health-checks the REST server (starts it via the existing serve path when
    down), serves memorius/bookcase/ on a loopback static port, prints the
    URL, and opens the browser unless --no-browser.
    """
    import signal
    import threading
    import webbrowser

    import memorius.bookcase as bookcase_pkg

    config_server = config.get("server", {})
    port = args.port or config_server.get("rest_port", 8912)
    static_port = args.static_port or config_server.get("static_port", 8400)
    api_base = f"http://127.0.0.1:{port}"

    # The REST API allow-lists this page's origin. Publish the ports actually
    # in use before the app is built so --port/--static-port do not leave the
    # page unable to reach its own API.
    config.setdefault("server", {}).update(
        {"rest_port": port, "static_port": static_port}
    )

    # 1. Health-check REST; start it (existing serve path) when down.
    uvicorn_server = None
    if _bc_health_check(api_base, timeout=3):
        print(f"Reusing REST API at {api_base}")
    else:
        if _bc_port_in_use(port):
            print(
                f"Port {port} is in use by a process that does not answer "
                f"/health. Stop it or pass --port <other>."
            )
            sys.exit(1)
        try:
            import uvicorn
        except ImportError:
            print("Error: REST server requires uvicorn. Install: pip install memorius")
            sys.exit(1)
        from memorius.rest_server import MemoriusAPI
        try:
            app = MemoriusAPI(engine).create_app()
        except ImportError as exc:
            print(f"Error: {exc}")
            print(
                "Install the REST dependencies: pip install 'memorius[rest]'"
                " or start a REST server first (memorius serve-rest)."
            )
            sys.exit(1)
        uvicorn_server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        threading.Thread(
            target=uvicorn_server.run, daemon=True, name="memorius-bookcase-rest"
        ).start()
        if not _bc_health_check(api_base, timeout=30):
            print(f"REST API did not become healthy on {api_base}")
            sys.exit(1)
        print(f"Started REST API at {api_base}")

    # 2. Serve the bookcase assets on loopback.
    if _bc_port_in_use(static_port):
        print(f"Static port {static_port} is in use — pass --static-port <other>.")
        sys.exit(1)
    static_dir = Path(bookcase_pkg.__file__).resolve().parent
    from memorius.bookcase.server import serve as serve_static

    httpd = serve_static(static_dir, static_port)
    threading.Thread(
        target=httpd.serve_forever, daemon=True, name="memorius-bookcase-static"
    ).start()

    url = f"http://127.0.0.1:{static_port}/bookcase.html?api={api_base}"
    print(f"Vault bookcase: {url}")
    if not args.no_browser:
        webbrowser.open(url)

    # 3. Wait until interrupted (Ctrl-C or SIGTERM), then clean up.
    stop = threading.Event()

    def _on_term(signum, frame):
        stop.set()

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):
        pass
    try:
        stop.wait()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
        if uvicorn_server is not None:
            uvicorn_server.should_exit = True
            for thread in threading.enumerate():
                if thread.name == "memorius-bookcase-rest":
                    thread.join(timeout=3)
        engine.close()
        print("Bookcase stopped.")


def _is_memorius_process(pid: int) -> bool:
    """Return True if /proc/<pid>/cmdline indicates a memorius process."""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ")
    except OSError:
        return False
    return b"memorius" in cmdline


def _stop_daemon(pid_file: Path):
    """Stop a running daemon by PID file.

    Only terminates processes that appear to be memorius daemons
    (checked via /proc/<pid>/cmdline on Linux) to avoid killing
    arbitrary processes if the PID file is tampered with.
    """
    import os
    import signal
    import time

    if not pid_file.exists():
        print("No daemon running (no PID file)")
        return

    try:
        pid = int(pid_file.read_text().strip())
    except (ValueError, OSError):
        pid_file.unlink(missing_ok=True)
        print("Invalid PID file, removed")
        return

    # Check if process is alive
    alive = True
    try:
        os.kill(pid, 0)
    except OSError:
        alive = False

    if not alive:
        print(f"PID {pid} not running, cleaning up")
        pid_file.unlink(missing_ok=True)
        return

    # Verify this is actually a memorius process before killing it.
    # Prevents killing an arbitrary process if the PID file was tampered with.
    if not _is_memorius_process(pid):
        print(f"PID {pid} is not a memorius process — refusing to kill")
        pid_file.unlink(missing_ok=True)
        return

    # Send termination signal
    if os.name == "nt":
        import subprocess
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
    else:
        os.kill(pid, signal.SIGTERM)

    print(f"Sent stop signal to PID {pid}")

    # Wait for process to exit
    for _ in range(30):
        try:
            os.kill(pid, 0)
            time.sleep(0.1)
        except OSError:
            break

    if pid_file.exists():
        pid_file.unlink(missing_ok=True)
    print("Daemon stopped")


def _start_daemon(engine, host: str, port: int, pid_file: Path,
                   tls_cert: str | None = None, tls_key: str | None = None,
                   insecure: bool = False):
    """Start REST server as a background daemon.

    Launches a detached subprocess that writes its own PID file and serves
    the REST API. A Popen-based detach (start_new_session on Unix,
    DETACHED_PROCESS on Windows) is used instead of a double-fork because
    fork() inherits the caller's interpreter state — under pytest, the
    forked child re-runs pytest's atexit handlers and dies with a
    spurious SystemExit, while the PID file write races the parent's
    assertions. The parent writes the PID file synchronously from
    proc.pid, so the file exists before this returns.
    """
    import os
    import subprocess
    import sys

    # Pass configuration via environment variables to avoid shell injection
    # through string interpolation in python -c commands.
    daemon_script = (
        "import os, sys; sys.stdin = open(os.devnull); "
        "from pathlib import Path; "
        "Path(os.environ['MEMORIUS_PID_FILE']).write_text(str(os.getpid())); "
        "from memorius.rest_server import run_rest_server; "
        "from memorius.vault import VaultEngine; "
        "from memorius.config import load_config; "
        "e = VaultEngine(load_config()); "
        "run_rest_server(e, host=os.environ['MEMORIUS_HOST'], "
        "port=int(os.environ['MEMORIUS_PORT']))"
    )
    env = os.environ.copy()
    env["MEMORIUS_HOST"] = host
    env["MEMORIUS_PORT"] = str(port)
    env["MEMORIUS_PID_FILE"] = str(pid_file)
    env["MEMORIUS_INSECURE"] = "1" if insecure else "0"
    if tls_cert and tls_key:
        env["MEMORIUS_TLS_CERT"] = tls_cert
        env["MEMORIUS_TLS_KEY"] = tls_key
        daemon_script = daemon_script.replace(
            "run_rest_server(e, host=os.environ['MEMORIUS_HOST'], "
            "port=int(os.environ['MEMORIUS_PORT']))",
            "run_rest_server(e, host=os.environ['MEMORIUS_HOST'], "
            "port=int(os.environ['MEMORIUS_PORT']), "
            "tls_cert=os.environ.get('MEMORIUS_TLS_CERT'), "
            "tls_key=os.environ.get('MEMORIUS_TLS_KEY'))",
        )
        daemon_script = daemon_script.replace(
            "run_rest_server(e, host=os.environ['MEMORIUS_HOST'], "
            "port=int(os.environ['MEMORIUS_PORT']), "
            "tls_cert=os.environ.get('MEMORIUS_TLS_CERT'), "
            "tls_key=os.environ.get('MEMORIUS_TLS_KEY'))",
            "run_rest_server(e, host=os.environ['MEMORIUS_HOST'], "
            "port=int(os.environ['MEMORIUS_PORT']), "
            "tls_cert=os.environ.get('MEMORIUS_TLS_CERT'), "
            "tls_key=os.environ.get('MEMORIUS_TLS_KEY'), "
            "insecure=os.environ.get('MEMORIUS_INSECURE') == '1')",
        )
    else:
        daemon_script = daemon_script.replace(
            "run_rest_server(e, host=os.environ['MEMORIUS_HOST'], "
            "port=int(os.environ['MEMORIUS_PORT']))",
            "run_rest_server(e, host=os.environ['MEMORIUS_HOST'], "
            "port=int(os.environ['MEMORIUS_PORT']), "
            "insecure=os.environ.get('MEMORIUS_INSECURE') == '1')",
        )
    cmd = [sys.executable, "-c", daemon_script]
    if os.name == "nt":
        proc = subprocess.Popen(
            cmd,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(proc.pid))
    print(f"Daemon started (PID {proc.pid})")


def cmd_config(engine, args, config):
    """Show current configuration."""
    if args.path:
        path = DEFAULT_CONFIG_PATH
        print(path)
        print(f"  Exists: {path.exists()}")
        return
    print(json.dumps(config, indent=2, default=str))


def cmd_obsidian(engine, args, config):
    """Dispatch obsidian subcommands."""
    from memorius.cli.obsidian import dispatch
    dispatch(engine, args, config)


# ── New v0.2.0 commands ──


def cmd_consolidate(engine, args, config):
    """Consolidate similar memories."""
    print("Consolidating memories...")
    result = engine.consolidate(
        vault=args.vault,
        similarity_threshold=args.threshold,
        dry_run=args.dry_run,
        snapshot_dir=args.snapshot_dir,
    )
    print(f"  Clusters found:    {result.clusters_found}")
    print(f"  Memories merged:   {result.memories_merged}")
    print(f"  Memories archived: {result.memories_archived}")
    if result.snapshot_path:
        print(f"  Snapshot saved:    {result.snapshot_path} ({result.snapshot_memory_count} memories)")
    if result.details:
        print("\n  Details:")
        for d in result.details[:5]:
            print(f"    - Cluster of {d['cluster_size']}: {d['insight_preview']}")


def cmd_extract(engine, args, config):
    """Extract memories from a conversation."""
    text = args.text
    if not text and args.file:
        text = Path(args.file).read_text()
    if not text:
        text = sys.stdin.read().strip()
    if not text:
        print("Error: conversation required (--text, <file>, or stdin)")
        return

    print(f"Extracting memories (backend: {args.backend})...")
    memories = engine.extract_memories(
        conversation=text,
        backend=args.backend,
        vault=args.vault,
        shelf=args.shelf,
    )
    print(f"Extracted {len(memories)} memories:")
    for m in memories:
        cat = m.metadata.get("category", "unknown")
        conf = m.metadata.get("confidence", 0)
        print(f"  [{cat}] ({conf:.0%}) {m.content[:80]}")


def cmd_factcheck(engine, args, config):
    """Fact-check a statement."""
    statement = args.statement
    if not statement:
        statement = sys.stdin.read().strip()
    if not statement:
        print("Error: statement required (pass as argument or pipe to stdin)")
        return

    result = engine.check_fact(statement, vault=args.vault)
    icons = {"verified": "✅", "contradicted": "❌", "uncertain": "⚠️", "no_match": "❓"}
    icon = icons.get(result.verdict, "❓")
    print(f"{icon} {result.verdict.upper()}")
    print(f"  Statement: {result.statement}")
    print(f"  Confidence: {result.confidence:.0%}")
    print(f"  {result.explanation}")
    if result.contradicting_memories:
        print("  Contradicting memories:")
        for m in result.contradicting_memories:
            print(f"    - [{m['vault']}/{m['shelf']}] {m['content'][:100]}")

    # Web cross-check when the vault can't settle the claim.
    if result.verdict in ("uncertain", "no_match") and web_fallback_enabled(args, config):
        from memorius.web_search import get_web_provider
        provider = get_web_provider(config)
        if provider:
            web = provider.search(
                result.statement,
                max_results=config.get("retrieval", {}).get("web_max_results", 5),
            )
            if web:
                print("  Web cross-check:")
                for r in web[:3]:
                    print(f"    - {r.title}: {r.url}")


def cmd_web(engine, args, config):
    """Search the internet (web fallback primitive)."""
    from memorius.web_search import get_web_provider

    query = args.query
    if not query:
        query = sys.stdin.read().strip()
    if not query:
        print("Error: query required (pass as argument or pipe to stdin)")
        return

    provider = get_web_provider(config, provider=args.provider)
    if not provider:
        print("Error: no web provider available")
        return

    results = provider.search(query, max_results=args.max)
    print(f'Web search: "{query}"')
    print(f"Results: {len(results)}")
    print()
    for i, r in enumerate(results, 1):
        print(f"{i}. {r.title}")
        print(f"   {r.url}")
        if r.snippet:
            print(f"   {r.snippet[:200]}")


def cmd_context(engine, args, config):
    """Get memory context for injection."""
    query = args.query
    if not query:
        query = sys.stdin.read().strip()
    if not query:
        print("Error: query required (pass as argument or pipe to stdin)")
        return

    context = engine.get_context(query, vault=args.vault, max_items=args.max)
    if context:
        print(context)
    elif web_fallback_enabled(args, config):
        from memorius.web_search import get_web_provider
        provider = get_web_provider(config)
        if provider:
            web = provider.search(
                query,
                max_results=config.get("retrieval", {}).get("web_max_results", 5),
            )
            if web:
                print("No matching memories. Web results (from internet):")
                for r in web:
                    print(f"- {r.title}")
                    print(f"  {r.url}")
                    if r.snippet:
                        print(f"  {r.snippet[:160]}")
            else:
                print("No relevant memories or web results found.")
    else:
        print("No relevant memories found.")


def cmd_profile(engine, args, config):
    """Build session memory profile."""
    session_id = args.session_id
    if not session_id:
        session_id = _prompt("Session ID: ", "memorius profile <session_id>")
        if session_id is None:
            return
    if not session_id:
        print("Error: session_id required")
        return

    from memorius.session import format_profile_for_context
    profile = engine.get_session_profile(session_id, vault=args.vault)
    print(format_profile_for_context(profile))


def _embedding_json(status: dict) -> dict:
    """Embedding provider name + dimension, as shown by text status/stats."""
    return {
        "provider": status["embedding_provider"],
        "dimension": status["embedding_dimension"],
    }


def _stats_json(engine) -> dict:
    """Gather the stat set shown by `memorius stats` as a JSON-serializable
    dict for `stats --json` (data only — formatting lives in cmd_stats)."""
    from memorius.doctor import run_checks

    status = engine.status()
    memory_stats = engine.get_memory_stats()
    graph_stats = engine.get_graph_stats()
    diaries = engine._meta.list_diaries(limit=1)
    report = run_checks(engine=engine)
    return {
        "vaults": status["vaults"],
        "memories": status["memories"],
        "embedding": _embedding_json(status),
        "memory_stats": memory_stats,
        "graph": {
            "nodes": graph_stats.get("unique_nodes", 0),
            "edges": graph_stats.get("total_edges", 0),
            "relations": graph_stats.get("relations", {}),
        },
        "diary": {
            "last_created_at": diaries[0]["created_at"] if diaries else None,
        },
        "doctor": {
            "checks": {c["name"]: c["status"] for c in report["checks"]},
            "healthy": report["healthy"],
            "warnings": sum(1 for c in report["checks"] if c["status"] == "warn"),
        },
    }


def cmd_stats(engine, args, config):
    """Show memory statistics."""
    if getattr(args, "output_json", False):
        print(json.dumps(_stats_json(engine), sort_keys=True))
        return

    status = engine.status()
    meta_stats = engine.get_memory_stats()
    graph_stats = engine.get_graph_stats()

    print("  Vault Status:")
    print(f"    Vaults:       {status['vaults']}")
    print(f"    Memories:     {status['memories']}")
    print(f"    Embeddings:   {status['embedding_provider']} (dim={status['embedding_dimension']})")
    print()
    print("  Memory Tracking:")
    print(f"    Total:        {meta_stats['total']}")
    print(f"    Active:       {meta_stats['active']}")
    print(f"    Archived:     {meta_stats['archived']}")
    if meta_stats.get('by_vault'):
        print("    By vault:")
        for vault, count in meta_stats['by_vault'].items():
            print(f"      {vault}: {count}")
    print()
    print("  Knowledge Graph:")
    print(f"    Nodes:        {graph_stats.get('unique_nodes', 0)}")
    print(f"    Edges:        {graph_stats.get('total_edges', 0)}")
    relations = graph_stats.get('relations', {})
    if relations:
        print("    Relations:")
        for rel, count in relations.items():
            print(f"      {rel}: {count}")


def cmd_graph(engine, args, config):
    """Inspect or visualize knowledge graph."""
    sub = getattr(args, "subcommand", None)
    if sub == "stats" or sub is None:
        graph_stats = engine.get_graph_stats()
        print("  Knowledge Graph Statistics:")
        print(f"    Nodes:        {graph_stats.get('unique_nodes', 0)}")
        print(f"    Edges:        {graph_stats.get('total_edges', 0)}")
        relations = graph_stats.get('relations', {})
        if relations:
            print("    Relations:")
            for rel, count in relations.items():
                print(f"      {rel}: {count}")
    elif sub == "export-html":
        out_file = args.output
        engine.export_graph_html(
            dest=out_file,
            vault=args.vault,
            shelf=args.shelf,
            relation=args.relation,
            min_weight=args.min_weight,
            limit=args.limit,
        )
        print(f"Knowledge graph visualization saved to: {Path(out_file).resolve()}")
    elif sub == "view":
        import tempfile
        import webbrowser
        temp_dir = Path(tempfile.gettempdir())
        html_file = temp_dir / "memorius_graph.html"
        engine.export_graph_html(
            dest=str(html_file),
            vault=args.vault,
            shelf=args.shelf,
            relation=args.relation,
            min_weight=args.min_weight,
            limit=args.limit,
        )
        print(f"Generated visualization: {html_file}")
        if not getattr(args, "no_open", False):
            print("Opening in default browser...")
            webbrowser.open(f"file://{html_file.resolve()}")
    elif sub == "json":
        data = engine.get_graph_data(
            vault=args.vault,
            shelf=args.shelf,
            relation=args.relation,
            min_weight=args.min_weight,
            limit=args.limit,
        )
        print(json.dumps(data, indent=2))


def cmd_get(engine, args, config):
    """Get a single memory by ID."""
    from memorius.validation import validate_memory_id as _vid
    try:
        memory_id = _vid(args.memory_id)
    except ValueError as e:
        print(f"Error: {e}")
        return
    mem = engine.get_memory(memory_id)
    if mem is None:
        print(f"Error: memory not found: {memory_id}")
        return
    if getattr(args, "output_json", False):
        d = mem.to_dict(redact_evidence=getattr(args, "redact_evidence", False))
        d.pop("vector", None)
        print(json.dumps(d, indent=2))
    else:
        print(f"ID:      {mem.id}")
        print(f"Path:    {mem.vault}/{mem.shelf}/{mem.folder}/{mem.note}")
        print(f"Created: {mem.created_at or 'N/A'}")
        print(f"Updated: {mem.updated_at or 'N/A'}")
        print(f"\n{mem.content}")


def cmd_update(engine, args, config):
    """Update a memory's content and/or metadata."""
    from memorius.validation import validate_memory_id as _vid
    try:
        memory_id = _vid(args.memory_id)
    except ValueError as e:
        print(f"Error: {e}")
        return
    content = args.content
    metadata = None
    if args.metadata:
        try:
            metadata = json.loads(args.metadata)
        except json.JSONDecodeError as e:
            print(f"Error: invalid JSON for --metadata: {e}")
            return
    if content is None and metadata is None:
        print("Error: specify --content and/or --metadata to update")
        return
    mem = engine.update_memory(memory_id, content=content, metadata=metadata)
    if mem is None:
        print(f"Error: memory not found: {memory_id}")
        return
    if getattr(args, "output_json", False):
        d = mem.to_dict()
        d.pop("vector", None)
        print(json.dumps(d, indent=2))
    else:
        print(f"Updated: {mem.id}")
        print(f"  Path:    {mem.vault}/{mem.shelf}/{mem.folder}/{mem.note}")
        print(f"  Content: {mem.content[:120]}{'...' if len(mem.content) > 120 else ''}")


def cmd_prune(engine, args, config):
    """Find and archive stale memories."""
    # Hard-delete requires explicit confirmation
    if args.hard_delete and not args.confirm:
        print("Error: --delete requires --confirm to acknowledge data loss.")
        return
    result = engine.prune(
        threshold=args.threshold,
        dry_run=args.dry_run,
        archive=not args.hard_delete,
        confirm=args.confirm,
    )
    if getattr(args, "output_json", False):
        print(json.dumps(result, indent=2))
        return
    if result["count"] == 0:
        print("No stale memories found.")
        return
    label = "Would archive" if result["dry_run"] else "Archived"
    if args.hard_delete:
        label = "Would delete" if result["dry_run"] else "Deleted"
    print(f"{result['count']} stale memor{'y' if result['count'] == 1 else 'ies'} found:")
    for item in result["stale"]:
        preview = (item.get("content") or "")[:100]
        print(f"  [{item['decay_score']:.2f}] {item['id']}  {preview}")
    print(f"\n{label}: {result['archived_count']}")


def cmd_export(engine, args, config):
    """Export vault to JSON or Markdown."""
    from memorius.backup import export_json, export_markdown

    fmt = getattr(args, "format", "json")
    dest = args.dest

    if fmt == "json":
        path = export_json(engine, dest)
        print(f"Exported vault to {path}")
    else:
        path = export_markdown(engine, dest)
        print(f"Exported vault to {path}")


def cmd_import(engine, args, config):
    """Import vault from a JSON export."""
    from memorius.backup import import_json

    merge = not getattr(args, "replace", False)
    stats = import_json(engine, args.src, merge=merge)

    total = sum(stats.values())
    print(f"Import complete ({total} operations):")
    for k, v in stats.items():
        if v:
            print(f"  {k}: {v}")


def cmd_doctor(engine, args, config):
    """Run health checks on the vault."""
    from memorius.doctor import run_checks

    result = run_checks(engine=engine)
    print(result["summary"])
    if result["healthy"]:
        print("\nAll checks passed.")
    else:
        print("\nSome checks reported issues — review above.")


def cmd_repair(engine, args, config):
    """Reconcile the vector store with the metadata store."""
    if getattr(args, "backfill_provenance", False):
        result = engine.backfill_provenance(
            vault=args.vault,
            dry_run=args.dry_run,
        )
        if getattr(args, "output_json", False):
            import json as _json
            print(_json.dumps(result, indent=2))
            return
        print(f"  records:           {result['total']}")
        print(f"  missing:           {result['missing']}")
        print(f"  backfilled:        {result['backfilled']}")
        print(f"  coverage before:   {result['coverage_before']}%")
        print(f"  coverage after:    {result['coverage_after']}%")
        if result["dry_run"]:
            print("\nDry run — no changes were made. Re-run without --dry-run to apply.")
        return

    result = engine.repair(
        vault=args.vault,
        reindex=args.reindex,
        dry_run=args.dry_run,
        remove_orphans=args.remove_orphans,
    )

    if getattr(args, "output_json", False):
        import json as _json
        print(_json.dumps(result, indent=2))
        return

    print(f"  meta_count:        {result['meta_count']}")
    print(f"  vector_count:      {result['vector_count']}")
    print(f"  orphans found:     {result['orphans_found']}")
    print(f"  orphans removed:   {result['orphans_removed']}")
    print(f"  conflicts found:   {result['conflicts_found']}")
    print(f"  missing found:     {result['missing_found']}")
    print(f"  missing reindexed: {result['missing_reindexed']}")

    if result["dry_run"]:
        print("\nDry run — no changes were made.")
    elif result["in_sync"]:
        print("\nIn sync — no drift detected.")
    else:
        print("\nNot in sync.")
    if result["missing_found"] > result["missing_reindexed"]:
        if args.reindex and not result["dry_run"]:
            print("Some vectors could not be rebuilt: the memory has no text, "
                  "or see the warnings above.")
        else:
            print("Missing vectors: stop everything else using Memorius, then "
                  "use --reindex to re-embed them.")
    if result["orphans_found"] > result["orphans_removed"]:
        print("Orphaned vectors may be valid old memories. Review them with "
              "--dry-run --json, stop everything else using Memorius and back "
              "up before using --remove-orphans.")
    if result["conflicts_found"]:
        print("Conflicting records may belong to another vault, so they are "
              "never deleted. List them with --dry-run --json.")


def cmd_list(engine, args, config):
    """List memories with cursor pagination."""
    result = engine.list_memories(
        vault=args.vault, limit=args.limit, with_vectors=False, cursor=args.cursor,
    )
    memories = result["memories"]
    next_cursor = result["next_cursor"]

    if not memories:
        print("No memories found.")
        return

    for m in memories:
        content_preview = (m.content[:80] + "...") if len(m.content or "") > 80 else (m.content or "")
        print(f"  {m.id[:8]}  {m.vault}/{m.shelf}/{m.folder}/{m.note}  {content_preview}")

    if next_cursor:
        print(f"\nNext page: memorius list --limit {args.limit} --cursor \"{next_cursor}\"")


def cmd_delete(engine, args, config):
    """Delete a memory by ID, with validation and confirmation."""
    from memorius.validation import validate_memory_id as _validate_memory_id

    # 1) Validate the ID up front — clear error before any side effect.
    try:
        memory_id = _validate_memory_id(args.memory_id)
    except ValueError as e:
        print(f"Error: {e}")
        return

    # 2) Existence + location so we can show the user exactly what they're deleting.
    meta = engine.meta.get_memory_meta(memory_id)
    if not meta:
        print(f"Error: memory not found: {memory_id}")
        return

    path = f"{meta['vault']}/{meta['shelf']}/{meta['folder']}/{meta['note']}"
    preview = (meta["content"] or "").replace("\n", " ").strip()
    if len(preview) > 120:
        preview = preview[:117] + "..."

    # 3) Dry-run: show what would be deleted, change nothing.
    if args.dry_run:
        print(f"[dry-run] Would delete: {memory_id}")
        print(f"  Path:    {path}")
        print(f"  Content: {preview}")
        return

    # 4) Confirmation gate (skipped with --yes). Non-interactive input => abort.
    if not args.yes:
        try:
            ans = input(
                f"Delete memory {memory_id} at {path}?\n"
                f'  "{preview}"\n'
                f"Are you sure? [y/N] "
            ).strip().lower()
        except EOFError:
            print("\nAborted (no confirmation).")
            return
        if ans not in ("y", "yes"):
            print("Aborted.")
            return

    # 5) Delete (engine re-validates and scopes to the memory's real location).
    result = engine.delete(memory_id, vault=args.vault, shelf=args.shelf)
    if result["deleted"]:
        print(f"Deleted: {memory_id}")
        print(f"  Path: {path}")
    else:
        print(f"Nothing deleted (found={result['found']}).")


def cmd_learn(engine, args, config):
    """Store an agent learning."""
    content = args.content
    if not content:
        content = sys.stdin.read().strip()
    if not content:
        print("Error: no content provided. Pass as argument or via stdin.")
        return

    try:
        memory = engine.store_learning(
            content=content,
            category=args.category,
            context=args.context,
            solution=args.solution,
            tags=args.tag or [],
            vault=args.vault,
            confidence=args.confidence,
        )
        print(f"Learning stored: {memory.id}")
        print(f"  Category: {args.category}")
        print(f"  Path: {memory.shelf}/{memory.folder}/{memory.note}")
        if args.context:
            print(f"  Context: {args.context[:100]}...")
        if args.solution:
            print(f"  Solution: {args.solution[:100]}...")
    except ValueError as e:
        print(f"Error: {e}")


def cmd_recall(engine, args, config):
    """Recall past agent learnings."""
    query = args.query
    if not query:
        query = _prompt("Search query: ", "memorius recall <query>")
        if query is None:
            return
    if not query:
        print("Error: no query provided.")
        return

    results = engine.recall_learnings(
        query=query,
        category=args.category,
        tags=args.tag or [],
        vault=args.vault,
        limit=args.limit,
    )

    if not results:
        print("No learnings found.")
        return

    print(f"Found {len(results)} learning(s):\n")
    for i, mem in enumerate(results, 1):
        cat = mem.metadata.get("category", "unknown")
        confidence = mem.metadata.get("confidence", 1.0)
        applied = mem.metadata.get("applied_count", 0)
        content_preview = (mem.content[:100] + "...") if len(mem.content or "") > 100 else (mem.content or "")

        print(f"  {i}. [{cat.upper()}] {mem.id[:8]}")
        print(f"     {content_preview}")
        if mem.metadata.get("context"):
            print(f"     Context: {mem.metadata['context'][:80]}...")
        if mem.metadata.get("solution"):
            print(f"     Solution: {mem.metadata['solution'][:80]}...")
        print(f"     Confidence: {confidence:.2f} | Applied: {applied} times")
        print()


def cmd_learnings(engine, args, config):
    """List all agent learnings with stats."""
    result = engine.list_learnings(
        category=args.category,
        vault=args.vault,
        limit=args.limit,
    )

    if getattr(args, "output_json", False):
        import json
        print(json.dumps(result, indent=2))
        return

    learnings = result["learnings"]
    summary = result["summary"]

    if not learnings:
        print("No learnings found.")
        return

    print(f"Agent Learnings: {summary['total']} total\n")

    # Category breakdown
    if summary["by_category"]:
        print("By category:")
        for cat, count in sorted(summary["by_category"].items()):
            print(f"  {cat}: {count}")
        print()

    # List learnings
    print("Learnings:")
    for i, learning in enumerate(learnings, 1):
        content_preview = (learning["content"][:80] + "...") if len(learning["content"] or "") > 80 else (learning["content"] or "")
        applied = learning.get("applied_count", 0)
        confidence = learning.get("confidence", 1.0)
        print(f"  {i}. [{learning['category'].upper()}] {learning['id'][:8]}")
        print(f"     {content_preview}")
        print(f"     Confidence: {confidence:.2f} | Applied: {applied} times")
        print()


def cmd_apply_learning(engine, args, config):
    """Mark a learning as applied."""
    from memorius.validation import validate_memory_id as _validate_memory_id

    try:
        learning_id = _validate_memory_id(args.learning_id)
    except ValueError as e:
        print(f"Error: {e}")
        return

    mem = engine.apply_learning(learning_id)
    if mem is None:
        print(f"Error: learning not found: {learning_id}")
        return

    applied_count = mem.metadata.get("applied_count", 0)
    print(f"Learning marked as applied: {learning_id}")
    print(f"  Total applications: {applied_count}")


def cmd_learning_stats(engine, args, config):
    """Get learning statistics."""
    stats = engine.get_learning_stats(vault=args.vault)

    if getattr(args, "output_json", False):
        import json
        print(json.dumps(stats, indent=2))
        return

    print("Learning Statistics:")
    print(f"  Total learnings: {stats['total']}")
    print(f"  Total applications: {stats['total_applied']}")
    print(f"  Average confidence: {stats['avg_confidence']:.3f}")

    if stats["by_category"]:
        print("\nBy category:")
        for cat, count in sorted(stats["by_category"].items()):
            print(f"  {cat}: {count}")

    if stats["most_applied"]:
        ma = stats["most_applied"]
        print("\nMost applied learning:")
        print(f"  {ma['id'][:8]} [{ma['category']}]")
        print(f"  {ma['content'][:80]}...")
        print(f"  Applied {ma['applied_count']} times")


if __name__ == "__main__":
    main()
