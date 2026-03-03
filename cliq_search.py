"""
Zoho Cliq Message Search client.

Searches for exception-related discussions in Cliq channels/chats
and returns matching messages with thread links.

Uses the /messagesearch API with error-driven token refresh via CliqAuth.
Zero external dependencies — uses urllib from stdlib.
"""

import logging
import urllib.parse
from dataclasses import dataclass
from typing import Optional

from cliq_auth import CliqAuth

logger = logging.getLogger("cliq_search")


@dataclass
class CliqResult:
    """A single Cliq message search result."""
    text: str
    sender_name: str = ""
    chat_name: str = ""        # ctitle from API (already has # for channels)
    chat_id: str = ""
    message_id: str = ""
    timestamp: int = 0
    link: str = ""             # https:// link (display text / fallback)
    app_link: str = ""         # zohocliqapp:// link (opens desktop app)
    msg_type: str = ""          # "dm", "channel", "thread"
    channel_type: str = ""       # channeltype from API: 3=open/dev, 1=org/support
    parent_chat_title: str = ""  # for threads: the parent channel name

    def display_text(self, max_len: int = 120) -> str:
        """Format for terminal display."""
        preview = self.text[:max_len].replace("\n", " ").strip()
        if len(self.text) > max_len:
            preview += "..."
        parts = [f'"{preview}"']
        if self.sender_name:
            parts.append(f"— @{self.sender_name}")
        if self.msg_type == "thread" and self.parent_chat_title:
            parts.append(f"in {self.parent_chat_title} → thread: {self.chat_name}")
        elif self.chat_name:
            # ctitle already has # for channels, plain name for DMs
            prefix = "in " if self.chat_name.startswith("#") else "DM with "
            parts.append(f"{prefix}{self.chat_name}")
        return " ".join(parts)


class CliqSearcher:
    """
    Searches Zoho Cliq for messages related to exceptions.

    Multi-strategy search: tries different term combinations
    to maximize relevant results. Uses CliqAuth.call_api()
    which handles 401 → refresh → retry automatically.
    """

    def __init__(self, auth: CliqAuth, cliq_config: dict, app_config: dict = None):
        self.auth = auth
        self.cliq_url = cliq_config.get("cliq_url", "https://cliq.zoho.in")
        self.org_id = cliq_config.get("org_id", "")
        self.max_results = cliq_config.get("max_results", 5)
        self.min_results_threshold = cliq_config.get("min_results_threshold", 3)
        self.min_results_classmethod = cliq_config.get("min_results_classmethod", 2)
        self.short_query_length = cliq_config.get("short_query_length", 40)
        self.max_query_length = cliq_config.get("max_query_length", 100)
        self.display_max_length = cliq_config.get("display_max_length", 120)
        self.channel_priority = cliq_config.get("channel_priority", {"3": 0, "2": 1, "default": 2, "1": 3})
        # Load noise channels from top-level config
        raw = (app_config or {}).get("noise_channels", [])
        self.noise_channels = [ch.lower() for ch in raw]
        # Load generic exception classes (NPE, etc. that need class.method context)
        generic_raw = (app_config or {}).get("generic_exception_classes", [])
        self.generic_exceptions = set(exc.lower() for exc in generic_raw)

    def search(self, search_terms: str, exception_class: str = "",
               class_method: str = "", is_generic: bool = False, include_dm: bool = True) -> list[CliqResult]:
        """
        Search Cliq using 'ClassName methodName' (space-separated), with fallbacks.

        Strategy:
        - Primary: Search by 'ClassName methodName' (space-separated, matches log format)
        - Fallback 1: Search by just class name
        - Fallback 2: Search by exception class name
        - AI will score results for relevance based on exception context

        Returns all results - AI handles relevance filtering.
        """
        logger.info("[SEARCH] Starting Cliq search — class_method='%s', exception_class='%s', search_terms='%s'",
                    class_method, exception_class, search_terms)
        
        results: list[CliqResult] = []
        seen_ids: set[str] = set()

        def _collect(query: str, strategy: str) -> int:
            """Search and collect unique results. Returns count of new results."""
            if not query or not query.strip():
                return 0
            logger.info("[SEARCH] Strategy '%s': querying Cliq for '%s'", strategy, query.strip())
            hits = self._do_search(query.strip(), include_dm=include_dm)
            new_count = 0
            for r in hits:
                if r.message_id not in seen_ids:
                    results.append(r)
                    seen_ids.add(r.message_id)
                    new_count += 1
            logger.info("[SEARCH] Strategy '%s': got %d results (%d new, %d total)",
                        strategy, len(hits), new_count, len(results))
            return new_count

        # Primary strategy: Search by 'ClassName methodName' (space-separated)
        if class_method:
            _collect(class_method, "ClassName methodName")
        
        # Fallback 1: If no results, search by just the class name
        if not results and class_method and " " in class_method:
            class_name = class_method.split()[0]  # First part before space
            if class_name:
                logger.info("[SEARCH] No results for '%s', falling back to class name only: '%s'", class_method, class_name)
                _collect(class_name, "ClassName-fallback")
        
        # Fallback 2: If still no results, search by exception class
        if not results and exception_class:
            logger.info("[SEARCH] No results for class name, falling back to exception class: '%s'", exception_class)
            _collect(exception_class, "ExceptionClass-fallback")

        # Filter out results from noise channels
        if self.noise_channels:
            before = len(results)
            results = [
                r for r in results
                if not any(nc in (r.chat_name or "").lower() for nc in self.noise_channels)
            ]
            filtered = before - len(results)
            if filtered:
                logger.info("[SEARCH] Filtered %d results from noise channels (remaining: %d)", filtered, len(results))

        # Prioritize by channel type:
        #   channeltype=3 (open/developer channels) first
        #   channeltype=1 (org/support channels) last
        #   threads (ctype=11) get a slight boost
        default_priority = self.channel_priority.get("default", 2)
        results.sort(key=lambda r: (
            self.channel_priority.get(r.channel_type, default_priority),
            0 if r.msg_type == "thread" else 1,
        ))

        final_results = results[:self.max_results]
        logger.info("[SEARCH] Final result count: %d (max_results=%d)", len(final_results), self.max_results)
        return final_results

    def _sanitize_query(self, query: str) -> str:
        """Clean query for Cliq API: strip special chars, limit length."""
        import re
        # Remove chars that Cliq rejects (*, ->, =, ;, brackets, etc.)
        cleaned = re.sub(r'[*<>=;{}\[\]()!@#$%^&]+', ' ', query)
        # Collapse whitespace
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        # Limit to configured max length
        max_len = self.max_query_length
        if len(cleaned) > max_len:
            cleaned = cleaned[:max_len].rsplit(' ', 1)[0]  # break at word boundary
        return cleaned

    def _do_search(self, query: str, include_dm: bool = False) -> list[CliqResult]:
        """
        Execute a single search against the Cliq messagesearch API.
        
        Args:
            query: Search term
            include_dm: If True, include DM results (for keyword search).
                        If False, only channels/threads (for exception search).
        """
        original = query
        query = self._sanitize_query(query)
        if not query:
            logger.info("[SEARCH] Query empty after sanitize (original: '%s')", original)
            return []

        logger.info("[SEARCH] Calling Cliq API: query='%s' (include_dm=%s)", query, include_dm)

        params = urllib.parse.urlencode({
            "message": query,
            "lim": str(self.max_results),
        })

        url = f"{self.cliq_url}/company/{self.org_id}/v1/messagesearch?{params}"

        # call_api handles 401 → refresh → retry automatically
        data = self.auth.call_api(url)
        if data is None:
            logger.warning("[SEARCH] Cliq API returned None for query: '%s'", query)
            return []

        results = self._parse_response(data, include_dm=include_dm)
        logger.info("[SEARCH] API returned %d results for query='%s'", len(results), query)
        for i, r in enumerate(results):
            logger.debug("[SEARCH]   result[%d]: type=%s chat=%s sender=%s text=%.80s",
                         i, r.msg_type, r.chat_name, r.sender_name, r.text[:80])
        return results

    def _parse_response(self, data: dict, include_dm: bool = False) -> list[CliqResult]:
        """
        Parse the Cliq messagesearch API response into CliqResult objects.

        Args:
            data: Raw API response dict
            include_dm: If True, include DM results (ctype=1,9).
                        If False, only channels/threads.
        """
        results: list[CliqResult] = []

        # Try common response structures
        messages = []
        if isinstance(data, list):
            messages = data
        elif isinstance(data, dict):
            # Actual Cliq response: { "data": { "messages": [...] } }
            inner = data.get("data", {})
            if isinstance(inner, dict):
                messages = inner.get("messages", [])
            elif isinstance(inner, list):
                messages = inner
            if not messages:
                messages = (
                    data.get("messages", [])
                    or data.get("search_results", [])
                    or data.get("chats", [])
                )

        for msg in messages:
            if not isinstance(msg, dict):
                continue

            # Get message text - different fields for different message types
            # messagetype=3 (file attachment) uses fcomment
            text = (
                msg.get("text", "")
                or msg.get("content", "")
                or msg.get("message", "")
                or msg.get("fcomment", "")  # file attachment comment
            )
            if not text:
                continue

            # Determine message type from ctype
            # ctype: 1 = DM, 8 = channel, 9 = bot/taz, 11 = thread
            ctype = str(msg.get("ctype", ""))
            if ctype == "11":
                msg_type = "thread"
            elif ctype == "8":
                msg_type = "channel"
            elif ctype in ("1", "9"):
                if not include_dm:
                    continue  # skip DMs for exception search
                msg_type = "dm"
            else:
                continue  # skip unknown types

            chat_id = str(msg.get("chid", "") or "")
            message_id = str(msg.get("msguid", "") or "")
            sender_name = str(msg.get("sendername", "") or "")
            chat_name = str(msg.get("ctitle", "") or "")
            channel_type = str(msg.get("channeltype", "") or "")
            timestamp = int(msg.get("time", 0) or 0)

            # Thread-specific fields
            parent_chat_title = ""
            parent_chat_id = ""
            if msg_type == "thread":
                parent_chat_title = str(msg.get("parent_chat_title", "") or "")
                parent_chat_id = str(msg.get("parent_chat_id", "") or "")

            # Build Cliq links with message ID for deep linking
            link = ""
            app_link = ""
            app_base = self.cliq_url.replace("https://", "zohocliqapp://")
            
            # URL-decode the message ID if needed (it comes URL-encoded from API)
            clean_msguid = message_id.replace("%20", "_") if message_id else ""
            
            if msg_type == "thread" and parent_chat_id:
                base = f"{self.cliq_url}/company/{self.org_id}/chats/{parent_chat_id}"
                link = f"{base}/messages/{clean_msguid}" if clean_msguid else base
                app_link = f"{app_base}/company/{self.org_id}/chats/{parent_chat_id}"
            elif chat_id:
                base = f"{self.cliq_url}/company/{self.org_id}/chats/{chat_id}"
                link = f"{base}/messages/{clean_msguid}" if clean_msguid else base
                app_link = f"{app_base}/company/{self.org_id}/chats/{chat_id}"

            results.append(CliqResult(
                text=text,
                sender_name=sender_name,
                chat_name=chat_name,
                chat_id=chat_id,
                message_id=message_id or str(hash(text)),
                timestamp=timestamp,
                link=link,
                app_link=app_link,
                msg_type=msg_type,
                channel_type=channel_type,
                parent_chat_title=parent_chat_title,
            ))

        return results

    def search_for_result(self, sig_result) -> list[CliqResult]:
        """
        Search Cliq for a SignificanceResult.
        Uses the entry's metadata for multi-strategy search.
        Automatically detects generic exceptions like NPE.
        """
        entry = sig_result.entry
        exc_class = entry.short_exception_class or ""
        # Use space-separated format: 'ClassName methodName' (matches log format)
        class_method = f"{entry.short_class_name} {entry.method}" if entry.short_class_name and entry.method else ""
        
        logger.info("[SEARCH] search_for_result called — search_terms='%s', exception='%s', class_method='%s'",
                    sig_result.search_terms, exc_class, class_method)
        
        # Check if this is a generic exception (needs class.method context)
        is_generic = exc_class.lower() in self.generic_exceptions
        if is_generic:
            logger.info("[SEARCH] Detected generic exception '%s' — will prioritize class methodName search", exc_class)
        
        return self.search(
            search_terms=sig_result.search_terms,
            exception_class=exc_class,
            class_method=(
                f"{entry.short_class_name} {entry.method}"
                if entry.short_class_name and entry.method else ""
            ),
            is_generic=is_generic,
        )


if __name__ == "__main__":
    from config_loader import load_config, get_cliq
    import sys

    cfg = load_config()
    cliq_cfg = get_cliq(cfg)
    auth = CliqAuth(cliq_cfg)

    if not auth.is_authenticated():
        print("  Not logged in. Run: python main.py login")
        sys.exit(1)

    query = " ".join(sys.argv[1:]) or "NullPointerException"
    print(f"  Searching Cliq for: {query}\n")

    searcher = CliqSearcher(auth, cliq_cfg)
    results = searcher.search(query)

    if results:
        for i, r in enumerate(results, 1):
            print(f"  #{i} {r.display_text()}")
            if r.link:
                print(f"     🔗 {r.link}")
            print()
    else:
        print("  No results found.")
