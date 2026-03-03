"""
CRM Log Exception Extractor — Main Entry Point

Modes:
  analyze  — Parse log file(s), filter noise, show significant exceptions
  watch    — Tail a log file in real-time, alert on significant exceptions

Input:
  Can be a FILE path or a DIRECTORY path.
  - File:      Directly analyzes/watches that specific file.
  - Directory:  Auto-detects the latest log file (the 0-suffix file).
                Use --type to pick which log type (default: application).

Usage:
  python main.py analyze /path/to/zoho-crm-application0.txt       # single file
  python main.py analyze /path/to/logs/                            # directory, auto-picks application0.txt
  python main.py analyze /path/to/logs/ --type debug               # directory, picks debug0.txt
  python main.py watch /path/to/logs/                              # watch directory
  python main.py watch /path/to/zoho-crm-application0.txt          # watch single file
"""

import argparse
import logging
import sys
import os
from collections import Counter
from datetime import datetime

from log_parser import LogEntry, parse_log_block, parse_log_line
from noise_filter import NoiseFilter, SignificanceResult
from file_watcher import LogFileWatcher, resolve_log_path, list_log_types, list_all_files_for_type
from config_loader import load_config, get_display, get_cliq
from cliq_auth import CliqAuth
from cliq_search import CliqSearcher
from ai_ranker import get_default_provider, rank_results, rank_keyword_results
from pathlib import Path
import re

# ─── Logging Setup ───────────────────────────────────────────────────────────

LOG_FILE = Path(__file__).parent / "app.log"

def setup_logging(debug: bool = False):
    """Configure logging to file (always) and console (if --debug)."""
    log_level = logging.DEBUG if debug else logging.INFO
    handlers = [
        logging.FileHandler(LOG_FILE, mode="a", encoding="utf-8"),
    ]
    if debug:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)-5s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )

logger = logging.getLogger("main")

# ─── ANSI Colors ──────────────────────────────────────────────────────────────
# Using raw ANSI since we want zero external dependencies for now

class Colors:
    RED = "\033[91m"
    YELLOW = "\033[93m"
    GREEN = "\033[92m"
    CYAN = "\033[96m"
    DIM = "\033[2m"
    BOLD = "\033[1m"
    RESET = "\033[0m"
    BG_RED = "\033[41m"
    WHITE = "\033[97m"


def colored(text: str, color: str) -> str:
    return f"{color}{text}{Colors.RESET}"


def hyperlink(url: str, display_text: str = None) -> str:
    """Wrap URL in OSC 8 escape sequence to make it clickable in terminal.

    Format: \033]8;;URL\033\\DISPLAY_TEXT\033]8;;\033\\
    Supported by iTerm2, macOS Terminal, GNOME Terminal, Windows Terminal, etc.

    Plugin translation:
      - IntelliJ: Use HTML <a href="URL">text</a> in JEditorPane/HyperlinkListener
      - VS Code:  Use TerminalLink API or markdown links in webview
    """
    text = display_text or url
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


# ─── Display Helpers ──────────────────────────────────────────────────────────

def print_header():
    print()
    print(colored("╔══════════════════════════════════════════════════════════════╗", Colors.CYAN))
    print(colored("║          CRM Log Exception Extractor                        ║", Colors.CYAN))
    print(colored("╚══════════════════════════════════════════════════════════════╝", Colors.CYAN))
    print()


def print_separator():
    print(colored("─" * 70, Colors.DIM))


def format_result(result: SignificanceResult, index: int = 0, display_cfg: dict = None) -> str:
    """Format a single significance result for terminal display."""
    entry = result.entry
    lines = []
    dcfg = display_cfg or {}
    msg_max = dcfg.get("message_max_length", 150)
    stack_max = dcfg.get("stack_trace_max_length", 120)
    max_cliq = dcfg.get("max_cliq_per_exception", 5)

    if result.is_significant:
        # ── Exception header ──
        level_color = Colors.RED if entry.level == "SEVERE" else Colors.YELLOW
        exc_name = entry.short_exception_class or "(no exception)"
        lines.append(
            f"  {colored(f'#{index+1}', Colors.BOLD)} "
            f"{colored(f'[{entry.level}]', level_color)} "
            f"{colored(exc_name, Colors.RED)}  "
            f"{colored(entry.timestamp, Colors.DIM)}"
        )

        # Class.method
        lines.append(
            f"     {colored(entry.short_class_name, Colors.CYAN)}"
            f".{colored(entry.method, Colors.WHITE)}"
        )

        # Message (truncated)
        msg = entry.message[:msg_max] if entry.message else "(no message)"
        lines.append(f"     {msg}")

        # Stack trace first line (if available)
        if entry.throwable and entry.throwable != "-":
            first_stack_line = entry.throwable.split('\n')[0][:stack_max]
            lines.append(f"     {colored(first_stack_line, Colors.DIM)}")

        # ── Cliq links (one per line) ──
        if result.cliq_results:
            lines.append("")
            for i, cr in enumerate(result.cliq_results[:max_cliq], 1):
                sender = f"@{cr.sender_name}" if cr.sender_name else ""
                channel = cr.chat_name or ""
                # Show AI relevance score if available
                ai_tag = ""
                if hasattr(cr, 'ai_score') and cr.ai_score >= 0:
                    score_color = Colors.GREEN if cr.ai_score >= 70 else (
                        Colors.YELLOW if cr.ai_score >= 40 else Colors.DIM
                    )
                    ai_tag = f" {colored(f'[AI:{cr.ai_score}]', score_color)}"
                lines.append(
                    f"     {colored(f'{i}.', Colors.BOLD)} "
                    f"{colored(channel, Colors.CYAN)} "
                    f"{colored(sender, Colors.DIM)}{ai_tag}"
                )
                if cr.link:
                    # OSC 8 clickable link (https for terminal compatibility)
                    link_text = hyperlink(cr.link, cr.link)
                    lines.append(f"        {link_text}")

    return "\n".join(lines)


def format_suppressed_summary(results: list[SignificanceResult], display_cfg: dict = None) -> str:
    """Summary of suppressed entries."""
    suppressed = [r for r in results if not r.is_significant]
    if not suppressed:
        return ""

    dcfg = display_cfg or {}
    key_len = dcfg.get("suppressed_key_length", 50)
    max_groups = dcfg.get("max_suppressed_groups", 5)

    # Group by exception class or message prefix
    groups = Counter()
    for r in suppressed:
        key = r.entry.short_exception_class or r.entry.message[:key_len]
        groups[key] += 1

    lines = [colored(f"\n  ⚪ {len(suppressed)} entries suppressed (noise):", Colors.DIM)]
    for key, count in groups.most_common(max_groups):
        lines.append(colored(f"     {key}: {count}x", Colors.DIM))
    if len(groups) > max_groups:
        lines.append(colored(f"     ... and {len(groups) - max_groups} more types", Colors.DIM))

    return "\n".join(lines)


# ─── Interactive Link Opener ──────────────────────────────────────────────────

def _interactive_open_links(links: list[tuple[str, str]]):
    """
    Prompt user to open Cliq links in the desktop app.
    Uses `open -a Cliq <url>` on macOS to force-open in Cliq app.

    Plugin translation:
      - IntelliJ/Kotlin: Desktop.getDesktop().browse(URI) or
      - IntelliJ/Kotlin: Desktop.getDesktop().browse(URI) with HyperlinkListener on click
      - VS Code: vscode.env.openExternal(Uri.parse(url))
    """
    import subprocess
    import platform
    import webbrowser

    print(colored("  💬 Open a link in browser? Enter number (or 'q' to skip):", Colors.CYAN))
    for idx, (label, url) in enumerate(links, 1):
        print(f"     {colored(str(idx), Colors.BOLD)}. {label}")

    while True:
        try:
            choice = input(colored("\n  ➜ ", Colors.GREEN)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not choice or choice.lower() in ('q', 'quit', 'exit'):
            break

        try:
            num = int(choice)
            if 1 <= num <= len(links):
                label, url = links[num - 1]
                print(f"     Opening {colored(label, Colors.CYAN)} in browser...")
                webbrowser.open(url)
            else:
                print(colored(f"     Invalid number (1-{len(links)})", Colors.RED))
        except ValueError:
            print(colored("     Enter a number or 'q' to quit", Colors.DIM))


# ─── Analyze Mode ─────────────────────────────────────────────────────────────

def _analyze_single_file(log_file: str, noise_filter: NoiseFilter) -> tuple[list[SignificanceResult], int]:
    """Parse and filter a single log file. Returns (all_results, entry_count)."""
    with open(log_file, 'r', errors='replace') as f:
        lines = f.readlines()

    clean_lines = [l.rstrip('\n\r') for l in lines]
    if clean_lines and clean_lines[0].startswith('SERVICE_NAME'):
        clean_lines = clean_lines[1:]

    entries = parse_log_block(clean_lines, start_line_number=2)
    results = noise_filter.filter_entries(entries)
    return results, len(entries)


def cmd_analyze(path: str, log_type: str = "application", show_all: bool = False,
                limit: int = 25, depth: int = 1, config: dict = None,
                no_cliq: bool = False, no_ai: bool = False):
    """
    Analyze log file(s).
    - If path is a file: analyze that single file.
    - If path is a directory: auto-detect the latest file for log_type,
      and optionally analyze older rotated files too (--depth N).
    """
    cfg = config or {}
    display_cfg = get_display(cfg)
    print_header()

    is_dir = os.path.isdir(path)

    if is_dir:
        # Directory mode
        directory = Path(path)
        available_types = list_log_types(directory)
        print(f"  📁 Directory: {directory}")
        print(f"  📋 Available log types: {', '.join(available_types)}")
        print(f"  🔍 Selected type: {log_type}")

        all_files = list_all_files_for_type(
            directory, log_type,
            max_rotated=cfg.get("watcher", {}).get("max_rotated_files", 10),
        )
        if not all_files:
            print(colored(f"\n  ❌ No '{log_type}' log files found in {directory}", Colors.RED))
            print(f"  Available types: {', '.join(available_types)}")
            sys.exit(1)

        # Pick how many files to analyze (depth)
        files_to_analyze = all_files[:depth]
        print(f"  📄 Files to analyze ({depth} of {len(all_files)} available):")
        for f in files_to_analyze:
            size_mb = os.path.getsize(f) / (1024 * 1024)
            label = " ← latest" if f == all_files[0] else ""
            print(f"     {f.name} ({size_mb:.1f} MB){label}")

    else:
        # Single file mode
        if not os.path.exists(path):
            print(colored(f"  ❌ File not found: {path}", Colors.RED))
            sys.exit(1)
        files_to_analyze = [Path(path)]
        print(f"  📄 File: {path}")

    # Parse and filter all files
    noise_filter = NoiseFilter(config=cfg)
    all_results = []
    total_entries = 0

    for log_file in files_to_analyze:
        print(f"\n  ⏳ Processing {log_file.name}...")
        results, entry_count = _analyze_single_file(str(log_file), noise_filter)
        all_results.extend(results)
        total_entries += entry_count

        level_counts = Counter(r.entry.level for r in results)
        print(f"     {entry_count} entries | "
              + " ".join(f"{lvl}={level_counts.get(lvl, 0)}" for lvl in ['SEVERE', 'WARNING', 'INFO']))

    print(f"\n  ✅ Total: {total_entries} log entries across {len(files_to_analyze)} file(s)")

    # Stats
    exc_counts = Counter(r.entry.short_exception_class for r in all_results if r.entry.exception_class)
    print(f"  Exception types: {len(exc_counts)} distinct")

    # Sort all results by significance
    all_results.sort(key=lambda r: (-int(r.is_significant), -r.score))
    significant = [r for r in all_results if r.is_significant]

    # ── Cliq search (if authenticated and not skipped) ────────
    cliq_cfg = get_cliq(cfg)
    if not no_cliq and cliq_cfg.get("client_id"):
        auth = CliqAuth(cliq_cfg)
        if auth.is_authenticated():
            searcher = CliqSearcher(auth, cliq_cfg, app_config=cfg)
            # Collect unique search terms
            unique_terms: dict[str, list] = {}
            for r in significant[:limit]:
                if r.search_terms and r.search_terms not in unique_terms:
                    unique_terms[r.search_terms] = []

            if unique_terms:
                print(colored(f"\n  🔍 Searching Cliq for {len(unique_terms)} unique exceptions...", Colors.CYAN))
                logger.info("[ANALYZE] Starting Cliq search for %d unique search terms", len(unique_terms))
                for terms in unique_terms:
                    # Find the first result with these terms for metadata
                    representative = next(r for r in significant if r.search_terms == terms)
                    logger.info("[ANALYZE] Searching Cliq for term: '%s' (class=%s, method=%s)",
                                terms, representative.entry.short_class_name, representative.entry.method)
                    cliq_hits = searcher.search_for_result(representative)
                    logger.info("[ANALYZE] Got %d Cliq results for '%s'", len(cliq_hits), terms)
                    unique_terms[terms] = cliq_hits

                # Attach results to all matching SignificanceResults
                for r in significant:
                    if r.search_terms in unique_terms:
                        r.cliq_results = unique_terms[r.search_terms]

                total_hits = sum(1 for r in significant if r.cliq_results)
                print(f"     Found Cliq threads for {total_hits}/{len(significant)} exceptions")

                # ── AI relevance ranking (skip if ≤5 results per exception) ──
                if not no_ai:
                    ai_provider = get_default_provider(cfg)
                    if ai_provider.is_available():
                        logger.info("[ANALYZE] Flow: AI provider available (%s) → Starting AI ranking", ai_provider.model)
                        ai_cfg = cfg.get("ai", {})
                        ai_threshold = ai_cfg.get("relevance_threshold", 30)
                        ranked_count = 0
                        skipped_count = 0
                        total_before = 0
                        for r in significant:
                            if r.cliq_results:
                                count = len(r.cliq_results)
                                total_before += count
                                # Skip AI if ≤5 results for this exception
                                if count <= AI_SKIP_THRESHOLD:
                                    logger.info("[ANALYZE] Flow: Exception '%s' has %d results ≤ %d → Skipping AI",
                                                r.search_terms, count, AI_SKIP_THRESHOLD)
                                    skipped_count += count
                                    continue
                                logger.info("[ANALYZE] Flow: Exception '%s' has %d results > %d → Running AI",
                                            r.search_terms, count, AI_SKIP_THRESHOLD)
                                entry = r.entry
                                r.cliq_results = rank_results(
                                    provider=ai_provider,
                                    exception_class=entry.short_exception_class or "",
                                    message=entry.message or "",
                                    class_method=(
                                        f"{entry.short_class_name}.{entry.method}"
                                        if entry.short_class_name else ""
                                    ),
                                    stack_trace=entry.throwable or "",
                                    cliq_results=r.cliq_results,
                                    relevance_threshold=ai_threshold,
                                    ai_cfg=ai_cfg,
                                )
                                ranked_count += len(r.cliq_results)
                        logger.info("[ANALYZE] Flow: AI ranking complete — ranked=%d, skipped=%d, total_before=%d",
                                    ranked_count, skipped_count, total_before)
                        if total_before > 0:
                            if skipped_count == total_before:
                                print(colored(f"\n  🤖 AI skipped (all {total_before} results in small sets ≤{AI_SKIP_THRESHOLD})", Colors.DIM))
                            else:
                                print(colored(f"\n  🤖 Ranking Cliq results with AI ({ai_provider.model})...", Colors.CYAN))
                                filtered_out = total_before - ranked_count - skipped_count
                                if filtered_out > 0:
                                    print(f"     AI kept {ranked_count}/{total_before - skipped_count} results (filtered {filtered_out} irrelevant, skipped {skipped_count} small sets)")
                                else:
                                    print(f"     AI scored {ranked_count} results (skipped {skipped_count} in small sets)")
                    else:
                        logger.info("[ANALYZE] Flow: AI provider not available → Skipping ranking")
                else:
                    logger.info("[ANALYZE] Flow: --no-ai flag set → Skipping AI ranking")
        else:
            print(colored(f"\n  💡 Tip: Run `python main.py login` to auto-search Cliq for fix threads", Colors.DIM))

    print_separator()
    print(
        colored(f"\n  🎯 {len(significant)} SIGNIFICANT entries", Colors.BOLD)
        + f" out of {total_entries} total"
        + colored(f" ({total_entries - len(significant)} suppressed as noise)\n", Colors.DIM)
    )
    print_separator()

    # Display significant entries
    display = all_results if show_all else significant
    for i, result in enumerate(display[:limit]):
        if result.is_significant:
            print(format_result(result, i, display_cfg=display_cfg))
            print()

    # Suppressed summary
    if not show_all and display_cfg.get("show_suppressed_summary", True):
        print(format_suppressed_summary(all_results, display_cfg=display_cfg))

    if len(significant) > limit:
        print(colored(f"\n  ... {len(significant) - limit} more significant entries (use --limit N)", Colors.DIM))

    print_separator()
    stats = noise_filter.get_stats()
    print(colored(f"  Filter stats: {stats['seen_exception_classes']} exception types seen, "
                  f"blocklist size={stats['blocklist_size']}", Colors.DIM))
    print()

    # ── Interactive: open links in Cliq desktop app ──
    # Collect all displayed links for quick-open
    displayed_links = []  # list of (label, https_url)
    max_cliq = display_cfg.get("max_cliq_per_exception", 5)
    for i, result in enumerate(display[:limit]):
        if result.is_significant and result.cliq_results:
            for j, cr in enumerate(result.cliq_results[:max_cliq], 1):
                if cr.link:
                    label = f"#{i+1}.{j} {cr.chat_name} @{cr.sender_name}"
                    displayed_links.append((label, cr.link))

    if displayed_links:
        _interactive_open_links(displayed_links)


# ─── Watch Mode ───────────────────────────────────────────────────────────────

def cmd_watch(path: str, log_type: str = "application", skip_existing: bool = False,
              config: dict = None, no_cliq: bool = False, no_ai: bool = False):
    """
    Watch log file(s) in real-time.
    - If path is a file: watch that specific file.
    - If path is a directory: auto-detect latest file, handle rotation seamlessly.
    """
    cfg = config or {}
    print_header()

    # Set up Cliq search if available
    cliq_cfg = get_cliq(cfg)
    searcher = None
    ai_provider = None
    if not no_cliq and cliq_cfg.get("client_id"):
        auth = CliqAuth(cliq_cfg)
        if auth.is_authenticated():
            searcher = CliqSearcher(auth, cliq_cfg, app_config=cfg)
            print(colored(f"  🔗 Cliq search: enabled (auto-searches for fix threads)", Colors.GREEN))
            logger.info("[WATCH] Flow: Cliq search enabled")
            # Set up AI ranking for watch mode too
            if not no_ai:
                ai_provider = get_default_provider(cfg)
                if ai_provider.is_available():
                    print(colored(f"  🤖 AI ranking: enabled ({ai_provider.model})", Colors.GREEN))
                    logger.info("[WATCH] Flow: AI provider available (%s)", ai_provider.model)
                else:
                    print(colored(f"  🤖 AI ranking: Ollama not available (install/start ollama)", Colors.DIM))
                    logger.info("[WATCH] Flow: AI provider not available → Will show raw results")
                    ai_provider = None
            else:
                logger.info("[WATCH] Flow: --no-ai flag set → AI disabled")
        else:
            print(colored(f"  💡 Tip: Run `python main.py login` to auto-search Cliq for fix threads", Colors.DIM))
            logger.info("[WATCH] Flow: Not authenticated → Cliq search disabled")

    is_dir = os.path.isdir(path)

    if is_dir:
        directory = Path(path)
        available_types = list_log_types(directory)
        print(f"  📁 Directory mode: {directory}")
        print(f"  📋 Available log types: {', '.join(available_types)}")
        print(f"  🔍 Watching type: {log_type}")
    else:
        print(f"  📄 File mode: {path}")
        if not os.path.exists(path):
            print(colored(f"  ⚠️  File not found yet, waiting for it to appear...", Colors.YELLOW))

    noise_filter = NoiseFilter(config=cfg)
    watcher_cfg = cfg.get("watcher", {})
    watcher = LogFileWatcher(
        path,
        log_type=log_type,
        poll_interval=watcher_cfg.get("poll_interval", 1.0),
        debounce_seconds=watcher_cfg.get("debounce_seconds", 0.5),
    )

    print(f"  📄 Active file: {watcher.log_file_path.name}")

    significant_count = 0
    suppressed_count = 0

    if not skip_existing:
        # Process existing content first
        print(f"  ⏳ Processing existing log content...")
        existing_entries = watcher.read_existing()
        if existing_entries:
            results = noise_filter.filter_entries(existing_entries)
            sig = [r for r in results if r.is_significant]
            sup = len(results) - len(sig)

            print(f"  ✅ Processed {len(existing_entries)} existing entries: "
                  f"{len(sig)} significant, {sup} noise")

            # Show last few significant from existing
            if sig:
                watch_preview = cfg.get("display", {}).get("watch_existing_preview", 5)
                print(colored(f"\n  📌 Last {min(watch_preview, len(sig))} significant entries from existing log:\n", Colors.BOLD))
                for i, result in enumerate(sig[-watch_preview:]):
                    print(format_result(result, i, display_cfg=cfg.get("display", {})))
                    print()

            significant_count += len(sig)
            suppressed_count += sup
    else:
        # Skip to end
        watcher.read_existing()
        print(f"  ⏩ Skipped existing content, watching for new entries only...")

    print_separator()
    print(colored("  ⌛ Waiting for new log entries... (Ctrl+C to stop)\n", Colors.CYAN))

    def on_new_entries(entries: list[LogEntry], was_rotated: bool):
        nonlocal significant_count, suppressed_count

        if was_rotated:
            # Reset filter state on rotation since it's a fresh log
            noise_filter.frequency_window.clear()
            noise_filter.seen_exception_classes.clear()
            print(colored("  🔄 Log rotated — filter state reset\n", Colors.YELLOW))

        results = noise_filter.filter_entries(entries)
        sig = [r for r in results if r.is_significant]
        sup = len(results) - len(sig)

        significant_count += len(sig)
        suppressed_count += sup

        for i, result in enumerate(sig):
            now = datetime.now().strftime("%H:%M:%S")
            print(colored(f"  ⚡ [{now}] NEW significant exception detected!", Colors.BG_RED + Colors.WHITE))
            logger.info("[WATCH] New significant exception: %s.%s — search_terms='%s'",
                        result.entry.short_class_name, result.entry.method, result.search_terms)

            # Search Cliq for related threads
            if searcher and result.search_terms:
                class_method = f"{result.entry.short_class_name}.{result.entry.method}" if result.entry.short_class_name else ""
                logger.info("[WATCH] Flow: Searching Cliq for class_method='%s', search_terms='%s'",
                            class_method, result.search_terms)
                result.cliq_results = searcher.search_for_result(result)
                logger.info("[WATCH] Flow: Got %d Cliq results", len(result.cliq_results))
            elif searcher and not result.search_terms:
                logger.info("[WATCH] Flow: No search_terms → Skipping Cliq search")
            elif not searcher:
                logger.info("[WATCH] Flow: No Cliq searcher → Skipping Cliq search")
                # AI-rank the results
                if ai_provider and result.cliq_results:
                    logger.info("[WATCH] Flow: AI provider available & %d results → Running AI ranking", len(result.cliq_results))
                    ai_cfg = cfg.get("ai", {})
                    ai_threshold = ai_cfg.get("relevance_threshold", 30)
                    entry = result.entry
                    before_count = len(result.cliq_results)
                    result.cliq_results = rank_results(
                        provider=ai_provider,
                        exception_class=entry.short_exception_class or "",
                        message=entry.message or "",
                        class_method=(
                            f"{entry.short_class_name}.{entry.method}"
                            if entry.short_class_name else ""
                        ),
                        stack_trace=entry.throwable or "",
                        cliq_results=result.cliq_results,
                        relevance_threshold=ai_threshold,
                        ai_cfg=ai_cfg,
                    )
                    logger.info("[WATCH] Flow: AI kept %d/%d results (threshold=%d)", len(result.cliq_results), before_count, ai_threshold)
                elif ai_provider and not result.cliq_results:
                    logger.info("[WATCH] Flow: No Cliq results → Skipping AI")
                elif not ai_provider:
                    logger.info("[WATCH] Flow: AI not available → Showing raw results")

            print(format_result(result, significant_count - len(sig) + i, display_cfg=cfg.get("display", {})))
            print()

        if sup > 0:
            print(colored(f"  ... +{sup} noise entries suppressed", Colors.DIM))

    # Start watching
    watcher.watch(on_new_entries)

    # After stop
    print(f"\n  📊 Session totals: {significant_count} significant, {suppressed_count} noise")


# ─── Search Mode ──────────────────────────────────────────────────────────────

def _parse_search_query(query: str) -> list[dict]:
    """
    Parse search query into test cases.
    
    Modes:
    - Raw log line: Auto-detect and parse → exception mode with AI
    - Everything else: Treat as keyword → use --keyword mode
    """
    # Try parsing as raw log line (has log structure with class/method)
    entry = parse_log_line(query)
    if entry and entry.short_class_name and entry.method:
        # Successfully parsed as log line → exception mode
        class_method = f"{entry.short_class_name} {entry.method}"  # Space-separated
        exc = entry.short_exception_class or "Exception"
        logger.info("[PARSE] Detected raw log line → class_method='%s', exception='%s'", class_method, exc)
        return [{
            "class_method": class_method,
            "exception_class": exc,
            "message": entry.message[:100] if entry.message else f"Exception in {class_method}",
        }]
    
    # Not a log line → treat as keyword search
    logger.info("[PARSE] Not a log line → use --keyword mode for: '%s'", query[:60])
    return [{
        "keyword": query,
    }]


def cmd_search(query: str, keyword_mode: bool = False, threshold: int = 30,
               no_ai: bool = False, config: dict = None):
    """
    Search Cliq for exceptions or keywords.
    
    - Raw log line: Auto-parsed → searches ClassName methodName with AI ranking
    - Keyword mode (--keyword or fallback): plain text search, no AI
    """
    cfg = config or {}
    cliq_cfg = get_cliq(cfg)
    ai_cfg = cfg.get("ai", {})
    display_cfg = get_display(cfg)
    max_results = display_cfg.get("max_cliq_per_exception", 5)
    
    print_header()
    
    # Check auth
    auth = CliqAuth(cliq_cfg)
    if not auth.is_authenticated():
        print(colored("  ❌ Not authenticated. Run: python main.py login", Colors.RED))
        sys.exit(1)
    
    searcher = CliqSearcher(auth, cliq_cfg, app_config=cfg)
    
    # AI ranking: ON for exception mode, OFF for keyword mode (API returns truncated text)
    ai_provider = None
    if not no_ai and not keyword_mode:
        ai_provider = get_default_provider(cfg)
        if not ai_provider.is_available():
            logger.info("[CLI SEARCH] Flow: AI provider not available → Will show raw results")
            print(colored("  ⚠️  AI not available (Ollama not running). Showing all results without ranking.", Colors.YELLOW))
            ai_provider = None
        else:
            logger.info("[CLI SEARCH] Flow: AI provider available (%s)", ai_provider.model)
    elif keyword_mode:
        logger.info("[CLI SEARCH] Flow: Keyword mode → AI disabled (API returns truncated text)")
    elif no_ai:
        logger.info("[CLI SEARCH] Flow: --no-ai flag set → AI disabled")
    
    if keyword_mode:
        logger.info("[CLI SEARCH] Flow: KEYWORD MODE — searching for: '%s'", query)
        # Keyword mode: split by semicolon, search each
        keywords = [k.strip() for k in query.split(';') if k.strip()]
        for kw in keywords:
            _search_keyword(kw, searcher, max_results)
    else:
        logger.info("[CLI SEARCH] Flow: EXCEPTION MODE — parsing query: '%s'", query)
        # Exception mode: parse into class.method cases
        cases = _parse_search_query(query)
        for case in cases:
            if "keyword" in case:
                # Fallback to keyword mode if no class.method pattern found
                _search_keyword(case["keyword"], searcher, max_results)
            else:
                _search_exception(
                    case["class_method"], case["exception_class"], case["message"],
                    searcher, ai_provider, threshold, max_results, ai_cfg
                )
    
    print_separator()


# Threshold: skip AI if results ≤ this count (small result sets don't need filtering)
AI_SKIP_THRESHOLD = 5


def _search_exception(class_method: str, exception_class: str, message: str,
                      searcher, ai_provider, threshold: int, max_results: int, ai_cfg: dict):
    """Search for a Class.method exception pattern."""
    print(f"\n  🔍 Searching: {colored(class_method, Colors.CYAN)} ({exception_class})")
    logger.info("[CLI SEARCH] Exception search: class_method='%s', exception='%s'", class_method, exception_class)
    
    # Use search() method to get fallback behavior (ClassName.method → ClassName)
    results = searcher.search(
        search_terms="",
        exception_class=exception_class,
        class_method=class_method,
        include_dm=True
    )
    print(f"     Found {len(results)} raw results")
    logger.info("[CLI SEARCH] Got %d results for '%s'", len(results), class_method)
    
    if not results:
        logger.info("[CLI SEARCH] Flow: No results found, ending search")
        return
    
    # AI ranking: skip if ≤5 results (small sets don't need filtering)
    if ai_provider and len(results) > AI_SKIP_THRESHOLD:
        logger.info("[CLI SEARCH] Flow: %d results > %d threshold → Running AI ranking", len(results), AI_SKIP_THRESHOLD)
        results = rank_results(
            provider=ai_provider,
            exception_class=exception_class,
            message=message,
            class_method=class_method,
            stack_trace=f"{exception_class}\n    at {class_method}",
            cliq_results=results,
            relevance_threshold=threshold,
            ai_cfg=ai_cfg,
        )
        logger.info("[CLI SEARCH] Flow: AI kept %d results (threshold=%d)", len(results), threshold)
        print(f"     AI kept {len(results)} results (relevance score ≥ {threshold}/100)")
    elif ai_provider:
        logger.info("[CLI SEARCH] Flow: %d results ≤ %d threshold → Skipping AI (small result set)", len(results), AI_SKIP_THRESHOLD)
        print(f"     Skipping AI (≤{AI_SKIP_THRESHOLD} results)")
    elif not ai_provider:
        logger.info("[CLI SEARCH] Flow: AI provider not available → Showing raw results")
    
    # Display results
    for i, r in enumerate(results[:max_results], 1):
        ai_tag = ""
        if hasattr(r, 'ai_score') and r.ai_score >= 0:
            score_color = Colors.GREEN if r.ai_score >= 70 else (
                Colors.YELLOW if r.ai_score >= 40 else Colors.DIM
            )
            ai_tag = f" {colored(f'[AI:{r.ai_score}]', score_color)}"
        print(f"     {colored(str(i) + '.', Colors.BOLD)} {colored(r.chat_name, Colors.CYAN)} @{r.sender_name}{ai_tag}")
        if hasattr(r, 'ai_reason') and r.ai_reason:
            print(f"        {colored(r.ai_reason, Colors.DIM)}")
        if r.link:
            print(f"        {hyperlink(r.link, r.link)}")


def _search_keyword(keyword: str, searcher, max_results: int):
    """Search for a plain keyword (includes DMs since they're user's own conversations)."""
    print(f"\n  🔑 Keyword search: {colored(keyword, Colors.CYAN)}")
    logger.info("[CLI SEARCH] Keyword search: '%s'", keyword)
    
    results = searcher._do_search(keyword, include_dm=True)
    print(f"     Found {len(results)} results")
    logger.info("[CLI SEARCH] Got %d results for keyword '%s'", len(results), keyword)
    
    if not results:
        return
    
    # Display results (no AI for keyword search - API returns truncated text)
    for i, r in enumerate(results[:max_results], 1):
        print(f"     {colored(str(i) + '.', Colors.BOLD)} {colored(r.chat_name, Colors.CYAN)} @{r.sender_name}")
        if r.link:
            print(f"        {hyperlink(r.link, r.link)}")


# ─── CLI ──────────────────────────────────────────────────────────────────────


def main():
    # Load config early so we can use its defaults for CLI args
    cfg = load_config()

    default_log_path = cfg.get("log_dir", "")
    default_log_type = cfg.get("log_type", "application")
    display_cfg = get_display(cfg)
    default_limit = display_cfg.get("limit", 25)

    parser = argparse.ArgumentParser(
        description="CRM Log Exception Extractor — find significant exceptions in CRM logs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Input can be a FILE or a DIRECTORY:
  File mode:       Analyzes/watches that specific file.
  Directory mode:  Auto-detects the latest log file (the 0-suffix file).
                   Handles rotation seamlessly in watch mode.

Config:
  Edit config.toml (next to this script) to customize the noise blocklist,
  scoring weights, app packages, and display settings.

Examples:
  # Analyze (one-shot scan)
  python main.py analyze                                 # default dir, application type
  python main.py analyze /path/to/logs/                  # directory, auto-picks application0.txt
  python main.py analyze /path/to/logs/ --type debug     # directory, picks debug0.txt
  python main.py analyze /path/to/app0.txt               # specific file
  python main.py analyze /path/to/logs/ --depth 3        # analyze latest 3 rotated files
  python main.py analyze --limit 50                      # show more results

  # Watch (real-time tail)
  python main.py watch                                   # default dir, application type
  python main.py watch /path/to/logs/                    # directory mode
  python main.py watch /path/to/logs/ --type access      # watch access logs
  python main.py watch /path/to/app0.txt                 # watch specific file
  python main.py watch --skip-existing                   # only show NEW entries

  # Search Cliq (exception or keyword)
  python main.py search "MassActionScheduleListener.complete"  # exception mode
  python main.py search "NPE ClassA.method; ISE ClassB.method" # multiple exceptions
  python main.py search --keyword "fortify; redis config"      # keyword mode
        """
    )

    # Global options (must come BEFORE subcommand on CLI)
    parser.add_argument("--config", default=None,
                        help="Path to config.toml (default: config.toml next to script)")
    parser.add_argument("--debug", action="store_true",
                        help="Enable debug logging (also prints to stderr). Logs always written to app.log")

    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # Analyze command
    analyze_parser = subparsers.add_parser("analyze", help="Analyze log file(s) — one-shot scan")
    analyze_parser.add_argument("path", nargs="?", default=default_log_path,
                                help="Path to log file or log directory (default: from config.toml)")
    analyze_parser.add_argument("--type", dest="log_type", default=default_log_type,
                                help=f"Log type when using directory mode (default: {default_log_type})")
    analyze_parser.add_argument("--depth", type=int, default=1,
                                help="How many rotated files to analyze in directory mode (default: 1 = latest only)")
    analyze_parser.add_argument("--limit", type=int, default=default_limit,
                                help=f"Max significant entries to display (default: {default_limit})")
    analyze_parser.add_argument("--all", action="store_true",
                                help="Show all entries including suppressed")
    analyze_parser.add_argument("--no-cliq", action="store_true",
                                help="Skip Cliq search even if logged in")
    analyze_parser.add_argument("--no-ai", action="store_true",
                                help="Skip AI relevance ranking of Cliq results")

    # Watch command
    watch_parser = subparsers.add_parser("watch", help="Watch log file in real-time")
    watch_parser.add_argument("path", nargs="?", default=default_log_path,
                              help="Path to log file or log directory to watch")
    watch_parser.add_argument("--type", dest="log_type", default=default_log_type,
                              help=f"Log type when using directory mode (default: {default_log_type})")
    watch_parser.add_argument("--skip-existing", action="store_true",
                              help="Skip existing content, only show new entries")
    watch_parser.add_argument("--no-cliq", action="store_true",
                              help="Skip Cliq search even if logged in")
    watch_parser.add_argument("--no-ai", action="store_true",
                              help="Skip AI relevance ranking of Cliq results")

    # Search command
    search_parser = subparsers.add_parser("search", help="Search Cliq for exceptions or keywords")
    search_parser.add_argument("query", nargs="?", default="",
                               help="Search query: 'Class.method' or 'NPE Class.method; ISE Other.method'")
    search_parser.add_argument("--stdin", action="store_true",
                               help="Read query from stdin (avoids shell escaping issues with ! chars)")
    search_parser.add_argument("--keyword", action="store_true",
                               help="Keyword mode: search plain text (no AI ranking)")
    search_parser.add_argument("--threshold", type=int, default=30,
                               help="AI relevance threshold for exception search (0-100, default: 30)")
    search_parser.add_argument("--no-ai", action="store_true",
                               help="Skip AI ranking for exception search")

    # Login command
    subparsers.add_parser("login", help="Log in to Zoho Cliq (opens browser for OAuth)")

    # Logout command
    subparsers.add_parser("logout", help="Log out and revoke Cliq tokens")

    # Status command
    subparsers.add_parser("status", help="Show Cliq authentication status")

    args = parser.parse_args()

    # Setup logging (always logs to app.log; --debug also prints to stderr)
    setup_logging(debug=args.debug)
    logger.info("=" * 60)
    logger.info("Command: %s", " ".join(sys.argv))

    # Reload config if user specified a custom path
    if args.config:
        cfg = load_config(args.config)

    if args.command == "analyze":
        cmd_analyze(args.path, log_type=args.log_type, show_all=args.all,
                    limit=args.limit, depth=args.depth, config=cfg,
                    no_cliq=args.no_cliq, no_ai=args.no_ai)
    elif args.command == "search":
        query = args.query
        if args.stdin:
            import sys as sys_stdin
            query = sys_stdin.stdin.read().strip()
        if not query:
            print("Error: No query provided. Use 'search QUERY' or 'search --stdin'")
            sys.exit(1)
        cmd_search(query, keyword_mode=args.keyword, threshold=args.threshold,
                   no_ai=args.no_ai, config=cfg)
    elif args.command == "watch":
        cmd_watch(args.path, log_type=args.log_type, skip_existing=args.skip_existing,
                  config=cfg, no_cliq=args.no_cliq, no_ai=args.no_ai)
    elif args.command == "login":
        cliq_cfg = get_cliq(cfg)
        auth = CliqAuth(cliq_cfg)
        auth.login()
    elif args.command == "logout":
        cliq_cfg = get_cliq(cfg)
        auth = CliqAuth(cliq_cfg)
        auth.logout()
    elif args.command == "status":
        cliq_cfg = get_cliq(cfg)
        auth = CliqAuth(cliq_cfg)
        if auth.is_authenticated():
            print("✅ Logged in to Zoho Cliq")
            print(f"   Token file: {auth.store.path}")
        else:
            print("❌ Not logged in. Run: python3 main.py login")
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
