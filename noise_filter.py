"""
Noise Filter & Significance Scorer for Zoho CRM log entries.

Strategy:
1. Static blocklist — known noise patterns from local CSEZ setup
2. Frequency-based suppression — auto-suppress high-frequency exception combos
3. Exception novelty — flag never-before-seen exception classes
4. First-occurrence rule — flag first SEVERE after process restart
5. Scoring system (0-100) — threshold-based significance decision

All tunables are loaded from config.toml via config_loader.
"""

import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Optional

from log_parser import LogEntry

logger = logging.getLogger("noise_filter")
from config_loader import (
    get_scoring,
    get_weights,
    get_level_scores,
    get_frequency,
)


@dataclass
class FrequencyWindow:
    """Sliding window counter for (exception_class, message_prefix) combos."""
    window_seconds: int = 300  # 5 minutes
    counts: dict = field(default_factory=lambda: defaultdict(list))

    def record(self, key: str, timestamp: float):
        """Record an occurrence of a key."""
        self.counts[key].append(timestamp)

    def get_count(self, key: str, now: float = None) -> int:
        """Get the count of occurrences within the window."""
        now = now or time.time()
        cutoff = now - self.window_seconds
        # Prune old entries
        self.counts[key] = [t for t in self.counts[key] if t > cutoff]
        return len(self.counts[key])

    def clear(self):
        """Reset all counters."""
        self.counts.clear()


@dataclass
class SignificanceResult:
    """Result of scoring a log entry for significance."""
    entry: LogEntry
    score: int
    reasons: list[str]
    is_significant: bool
    search_terms: str = ""
    suppression_reason: str = ""
    cliq_results: list = field(default_factory=list)  # populated by cliq_search

    def summary(self) -> str:
        status = "🔴 SIGNIFICANT" if self.is_significant else "⚪ suppressed"
        reasons_str = ", ".join(self.reasons) if self.reasons else self.suppression_reason
        return (
            f"{status} [score={self.score}] {self.entry.timestamp} "
            f"{self.entry.level} {self.entry.short_class_name}.{self.entry.method} "
            f"| {reasons_str}\n"
            f"  Message: {self.entry.message[:120]}\n"
            f"  Search: \"{self.search_terms}\""
        )


class NoiseFilter:
    """
    Filters and scores log entries for significance.

    Requires a config dict (from config_loader.load_config()).
    """

    def __init__(self, config: dict[str, Any]):
        cfg = config
        scoring = get_scoring(cfg)
        weights = get_weights(cfg)
        freq = get_frequency(cfg)

        # ── Lists from config ───────────────────────────────────────
        self.noise_messages: list[str] = cfg["noise_messages"]
        self.noise_exceptions: list[str] = cfg["noise_exception_classes"]
        self.noise_class_methods: list[str] = cfg.get("noise_class_methods", [])
        self.noise_class_names: list[str] = cfg.get("noise_class_names", [])
        self.conditionally_significant: list[str] = cfg["conditionally_significant"]
        self.app_packages: list[str] = cfg["app_packages"]

        # ── Scoring weights from config ─────────────────────────────
        self.threshold = scoring["threshold"]
        self.level_scores = get_level_scores(cfg)
        self.w_novel_exception = weights["novel_exception"]
        self.w_low_frequency = weights["low_frequency"]
        self.w_high_freq_penalty = weights["high_frequency_penalty"]
        self.w_blocklist_penalty = weights["blocklist_penalty"]
        self.w_first_after_restart = weights["first_after_restart"]
        self.w_app_package = weights["app_package_in_stack"]
        self.w_npe = weights["npe_bonus"]
        self.w_conditional = weights["conditional_bonus"]

        # ── Frequency tracking ──────────────────────────────────────
        self.frequency_window = FrequencyWindow(window_seconds=freq["window_seconds"])
        self.frequency_threshold = freq["threshold"]
        self.dedup_key_length = freq.get("dedup_key_length", 50)

        # ── Display config ──────────────────────────────────────────────────
        display = cfg["display"]
        self.summary_message_length = display["summary_message_length"]

        # ── Cliq search config ──────────────────────────────────────────────
        cliq = cfg["cliq"]
        self.search_term_message_length = cliq["search_term_message_length"]
        # ── Runtime state ───────────────────────────────────────────
        self.custom_blocklist: list[str] = []
        self.seen_exception_classes: set[str] = set()
        self.last_process_id: Optional[str] = None
        self.first_after_restart: bool = False

        # ── Compiled patterns ───────────────────────────────────────
        self._noise_patterns = [
            re.compile(re.escape(msg), re.IGNORECASE)
            for msg in self.noise_messages
        ]
        self._noise_exc_set = set(
            exc.lower().rsplit('.', 1)[-1] for exc in self.noise_exceptions
        )
        self._noise_cm_set = set(
            cm.lower() for cm in self.noise_class_methods
        )
        self._noise_class_set = set(
            cn.lower() for cn in self.noise_class_names
        )

    def score_entry(self, entry: LogEntry) -> SignificanceResult:
        """
        Score a log entry for significance. Returns a SignificanceResult.
        """
        score = 0
        reasons = []
        suppression_reason = ""
        
        entry_id = f"{entry.short_class_name}.{entry.method}" if entry.short_class_name else entry.timestamp
        logger.debug("[SCORE] Scoring entry: %s level=%s exception=%s",
                     entry_id, entry.level, entry.short_exception_class or "none")

        # ── Check static blocklist ──────────────────────────────
        if self._is_in_blocklist(entry):
            score -= self.w_blocklist_penalty
            suppression_reason = "blocklist match"
            logger.debug("[SCORE] %s: blocklist match, score -= %d", entry_id, self.w_blocklist_penalty)

        # ── Level-based scoring ─────────────────────────────────────
        level_pts = self.level_scores.get(entry.level, 0)
        if level_pts:
            score += level_pts
            reasons.append(entry.level)

        # ── Exception novelty ───────────────────────────────────────
        if entry.exception_class:
            short_exc = entry.short_exception_class.lower()
            if short_exc not in self.seen_exception_classes:
                score += self.w_novel_exception
                reasons.append(f"novel exception: {entry.short_exception_class}")
                self.seen_exception_classes.add(short_exc)
            else:
                self.seen_exception_classes.add(short_exc)

        # ── Frequency-based suppression ─────────────────────────────
        freq_key = self._frequency_key(entry)
        now = time.time()
        self.frequency_window.record(freq_key, now)
        freq_count = self.frequency_window.get_count(freq_key, now)

        if freq_count <= 2:
            score += self.w_low_frequency
            reasons.append(f"low frequency ({freq_count}x)")
        elif freq_count > self.frequency_threshold:
            score -= self.w_high_freq_penalty
            if not suppression_reason:
                suppression_reason = f"high frequency ({freq_count}x in window)"

        # ── First occurrence after restart ──────────────────────────
        process_id = self._extract_process_id(entry)
        if process_id and process_id != self.last_process_id:
            self.last_process_id = process_id
            self.first_after_restart = True
            # Reset frequency counters on restart
            self.frequency_window.clear()
            self.seen_exception_classes.clear()

        if self.first_after_restart and entry.level == "SEVERE":
            score += self.w_first_after_restart
            reasons.append("first SEVERE after restart")
            self.first_after_restart = False

        # ── Stack trace in your packages ────────────────────────────
        if entry.throwable and self._has_app_package_in_stack(entry.throwable):
            score += self.w_app_package
            reasons.append("app package in stack")

        # ── Conditionally significant messages ──────────────────────
        for msg in self.conditionally_significant:
            if msg.lower() in entry.message.lower():
                score += self.w_conditional
                reasons.append(f"conditional: {msg[:40]}")
                break

        # ── NullPointerException bonus ──────────────────────────────
        if "NullPointerException" in (entry.exception_class or ""):
            score += self.w_npe
            reasons.append("NPE")

        # ── Determine significance ──────────────────────────────────
        is_significant = score >= self.threshold

        # ── Extract search terms ────────────────────────────────────
        search_terms = self._extract_search_terms(entry) if is_significant else ""
        if is_significant and search_terms:
            logger.info("[SCORE] Entry significant (score=%d, threshold=%d) — search_terms='%s'",
                        score, self.threshold, search_terms)

        return SignificanceResult(
            entry=entry,
            score=score,
            reasons=reasons,
            is_significant=is_significant,
            search_terms=search_terms,
            suppression_reason=suppression_reason,
        )

    def _is_in_blocklist(self, entry: LogEntry) -> bool:
        """Check if the entry matches the static noise blocklist."""
        # Check exception class
        if entry.short_exception_class and entry.short_exception_class.lower() in self._noise_exc_set:
            return True

        # Check class name (all methods from this class)
        if entry.short_class_name and entry.short_class_name.lower() in self._noise_class_set:
            return True

        # Check class method combos (space-separated format)
        if entry.short_class_name and entry.method:
            cm_space = f"{entry.short_class_name} {entry.method}".lower()
            if cm_space in self._noise_cm_set:
                return True

        # Check message patterns
        text = (entry.message or "") + " " + (entry.throwable or "")
        for pattern in self._noise_patterns:
            if pattern.search(text):
                return True

        return False

    def _frequency_key(self, entry: LogEntry) -> str:
        """Generate a dedup key for frequency counting."""
        exc = entry.short_exception_class or "no_exc"
        # Use configured chars of message as prefix
        msg_prefix = (entry.message or "")[:self.dedup_key_length].strip()
        return f"{exc}::{msg_prefix}"

    def _extract_process_id(self, entry: LogEntry) -> Optional[str]:
        """Extract process ID from custom fields."""
        match = re.search(r'_zl_process_id=(\d+)', entry.custom_fields or "")
        return match.group(1) if match else None

    def _has_app_package_in_stack(self, throwable: str) -> bool:
        """Check if stack trace contains your app's packages."""
        for pkg in self.app_packages:
            if pkg in throwable:
                return True
        return False

    def _extract_search_terms(self, entry: LogEntry) -> str:
        """
        Extract meaningful search terms from a significant log entry.
        These will be used to search Zoho Cliq.
        """
        terms = []

        # Add exception class (short name)
        if entry.short_exception_class:
            terms.append(entry.short_exception_class)

        # Add the first meaningful part of the message
        msg = entry.message or ""
        # Remove common prefixes
        msg = re.sub(r'^(Exception\s+(while|occurred|in)\s+)', '', msg, flags=re.IGNORECASE)
        # Take configured chars of cleaned message
        msg_clean = msg.strip()[:self.search_term_message_length].strip()
        if msg_clean:
            terms.append(msg_clean)

        # Add the ClassName methodName for context (space-separated to match log format)
        if entry.short_class_name and entry.method:
            terms.append(f"{entry.short_class_name} {entry.method}")

        return " ".join(terms)

    def filter_entries(self, entries: list[LogEntry]) -> list[SignificanceResult]:
        """Score all entries and return results, sorted by score descending."""
        logger.info("[FILTER] Processing %d log entries", len(entries))
        results = [self.score_entry(entry) for entry in entries]
        significant = [r for r in results if r.is_significant]
        suppressed = len(results) - len(significant)
        logger.info("[FILTER] Results: %d significant, %d suppressed (threshold=%d)",
                    len(significant), suppressed, self.threshold)
        # Sort significant first, then by score
        results.sort(key=lambda r: (-int(r.is_significant), -r.score))
        return results

    def get_significant(self, entries: list[LogEntry]) -> list[SignificanceResult]:
        """Return only significant entries."""
        return [r for r in self.filter_entries(entries) if r.is_significant]

    def add_to_blocklist(self, message_pattern: str):
        """Dynamically add a pattern to the blocklist (user clicks 'suppress')."""
        self.custom_blocklist.append(message_pattern)
        self._noise_patterns.append(
            re.compile(re.escape(message_pattern), re.IGNORECASE)
        )

    def get_stats(self) -> dict:
        """Get filter statistics."""
        return {
            "seen_exception_classes": len(self.seen_exception_classes),
            "known_exceptions": list(self.seen_exception_classes),
            "blocklist_size": len(self._noise_patterns),
            "frequency_keys_tracked": len(self.frequency_window.counts),
            "process_id": self.last_process_id,
        }


if __name__ == "__main__":
    import sys
    from log_parser import parse_log_block
    from config_loader import load_config

    log_file = sys.argv[1] if len(sys.argv) > 1 else (
        "/Users/ram-24274/Documents/deployment/zoho-crm-909/AdventNet/Sas/logs/zoho-crm-application0.txt"
    )

    print(f"Reading {log_file}...")
    with open(log_file, 'r') as f:
        lines = f.readlines()

    print(f"Parsing {len(lines)} lines...")
    entries = parse_log_block(lines)
    print(f"Parsed {len(entries)} log entries")

    cfg = load_config()
    print(f"\nApplying noise filter (threshold={cfg['scoring']['threshold']})...")
    noise_filter = NoiseFilter(config=cfg)
    significant = noise_filter.get_significant(entries)

    print(f"\n{'='*80}")
    print(f"RESULTS: {len(significant)} significant entries out of {len(entries)} total")
    print(f"{'='*80}\n")

    for result in significant[:20]:  # Show top 20
        print(result.summary())
        print()

    print(f"\nFilter stats: {noise_filter.get_stats()}")
