#!/usr/bin/env python3
"""
Unit tests for Exception Extractor.

Run all tests:
    python tests.py

Run specific test:
    python tests.py TestLogParser
    python tests.py TestNoiseFilter.test_blocklist
"""

import unittest
from unittest.mock import MagicMock, patch
import tempfile
import os

# ─── Test Log Parser ──────────────────────────────────────────────────────────

class TestLogParser(unittest.TestCase):
    """Tests for log_parser.py"""
    
    def _make_log_line(self, level="SEVERE", class_name="com.zoho.crm.api.UserService",
                       method="getUser", message="User not found",
                       throwable="java.lang.NullPointerException: null"):
        """Create a properly formatted log line."""
        # Format: SERVICE HOST ACCOUNT ZUID REQ_ID TICKET THREAD CLASS METHOD LEVEL "TIMESTAMP" LINE_NO "MESSAGE" "THROWABLE"
        return (f'- - - - - - - {class_name} {method} {level} '
                f'"2025-03-01 10:00:00" 42 "{message}" "{throwable}"')
    
    def test_parse_single_entry(self):
        from log_parser import parse_log_block
        
        lines = [self._make_log_line()]
        entries = parse_log_block(lines)
        
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.level, "SEVERE")
        self.assertEqual(entry.short_class_name, "UserService")
        self.assertEqual(entry.method, "getUser")
        self.assertEqual(entry.short_exception_class, "NullPointerException")
    
    def test_parse_multiline_stacktrace(self):
        from log_parser import parse_log_block
        
        lines = [
            self._make_log_line(),
            "\tat com.zoho.crm.api.UserService.getUser(UserService.java:42)",
            "\tat com.zoho.crm.api.Controller.handle(Controller.java:100)",
        ]
        entries = parse_log_block(lines)
        
        self.assertEqual(len(entries), 1)
        self.assertIn("UserService.java:42", entries[0].throwable)
    
    def test_parse_info_level(self):
        from log_parser import parse_log_block
        
        lines = [self._make_log_line(level="INFO", throwable="-")]
        entries = parse_log_block(lines)
        
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].level, "INFO")
        # No exception when throwable is "-"
        self.assertEqual(entries[0].exception_class, "")
    
    def test_parse_empty_lines(self):
        from log_parser import parse_log_block
        
        entries = parse_log_block([])
        self.assertEqual(len(entries), 0)


# ─── Test Noise Filter ────────────────────────────────────────────────────────

class TestNoiseFilter(unittest.TestCase):
    """Tests for noise_filter.py — uses real config.toml"""
    
    def test_blocklist_filters(self):
        """Test that blocklisted exceptions are suppressed."""
        from noise_filter import NoiseFilter
        from log_parser import LogEntry
        from config_loader import load_config
        
        cfg = load_config()  # Use real config
        nf = NoiseFilter(config=cfg)
        
        # DataAccessException is in the blocklist per config.toml
        entry = LogEntry(
            timestamp="2025-03-01 10:00:00",
            level="SEVERE",
            class_name="com.zoho.crm.api.Service",
            method="call",
            message="DB error",
            throwable="com.adventnet.persistence.DataAccessException: error",
        )
        entry._extract_exception_info()
        
        results = nf.filter_entries([entry])
        self.assertEqual(len(results), 1)
        # Should be suppressed due to blocklist
        self.assertFalse(results[0].is_significant)
    
    def test_severe_is_significant(self):
        """Test that SEVERE level exceptions are significant."""
        from noise_filter import NoiseFilter
        from log_parser import LogEntry
        from config_loader import load_config
        
        cfg = load_config()
        nf = NoiseFilter(config=cfg)
        
        entry = LogEntry(
            timestamp="2025-03-01 10:00:00",
            level="SEVERE",
            class_name="com.zoho.crm.api.UserService",
            method="getUser",
            message="User not found",
            throwable="java.lang.RuntimeException: error",
        )
        entry._extract_exception_info()
        
        results = nf.filter_entries([entry])
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].is_significant)
    
    def test_search_terms_generated(self):
        """Test that search terms include ClassName methodName (space-separated)."""
        from noise_filter import NoiseFilter
        from log_parser import LogEntry
        from config_loader import load_config
        
        cfg = load_config()
        nf = NoiseFilter(config=cfg)
        
        entry = LogEntry(
            timestamp="2025-03-01 10:00:00",
            level="SEVERE",
            class_name="com.zoho.crm.api.UserService",
            method="getUser",
            message="User not found",
            throwable="java.lang.NullPointerException: null",
        )
        entry._extract_exception_info()
        
        results = nf.filter_entries([entry])
        # Search terms should include "ClassName methodName" (space-separated)
        self.assertIn("UserService getUser", results[0].search_terms)
    
    def test_noise_class_names_filters(self):
        """Test that noise_class_names filters all methods from a class."""
        from noise_filter import NoiseFilter
        from log_parser import LogEntry
        from config_loader import load_config
        
        cfg = load_config()
        # Add a noise class name
        cfg["noise_class_names"] = ["NoisyService"]
        nf = NoiseFilter(config=cfg)
        
        entry = LogEntry(
            timestamp="2025-03-01 10:00:00",
            level="SEVERE",
            class_name="com.zoho.crm.NoisyService",
            method="anyMethod",
            message="Some error",
            throwable="java.lang.RuntimeException: error",
        )
        entry._extract_exception_info()
        
        results = nf.filter_entries([entry])
        self.assertEqual(len(results), 1)
        # Should be suppressed due to class name blocklist
        self.assertFalse(results[0].is_significant)
    
    def test_noise_class_methods_space_format(self):
        """Test that noise_class_methods works with space-separated format."""
        from noise_filter import NoiseFilter
        from log_parser import LogEntry
        from config_loader import load_config
        
        cfg = load_config()
        # Add noise class methods in space format
        cfg["noise_class_methods"] = ["SomeClass someMethod", "OtherClass otherMethod"]
        nf = NoiseFilter(config=cfg)
        
        # Test space format match
        entry1 = LogEntry(
            timestamp="2025-03-01 10:00:00",
            level="SEVERE",
            class_name="com.zoho.SomeClass",
            method="someMethod",
            message="Error",
            throwable="java.lang.RuntimeException: error",
        )
        entry1._extract_exception_info()
        
        # Test another space format match
        entry2 = LogEntry(
            timestamp="2025-03-01 10:00:01",
            level="SEVERE",
            class_name="com.zoho.OtherClass",
            method="otherMethod",
            message="Error",
            throwable="java.lang.RuntimeException: error",
        )
        entry2._extract_exception_info()
        
        results = nf.filter_entries([entry1, entry2])
        self.assertEqual(len(results), 2)
        # Both should be suppressed
        self.assertFalse(results[0].is_significant)
        self.assertFalse(results[1].is_significant)


# ─── Test Config Loader ───────────────────────────────────────────────────────

class TestConfigLoader(unittest.TestCase):
    """Tests for config_loader.py"""
    
    def test_load_valid_config(self):
        from config_loader import load_config
        
        config_content = """
log_dir = "/tmp/logs"
log_type = "application"

noise_exception_classes = ["TimeoutException"]

[cliq]
client_id = "test_id"

[scoring]
threshold = 40

[scoring.level_scores]
SEVERE = 30

[scoring.weights]
novel_exception = 40
"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
            f.write(config_content)
            f.flush()
            
            cfg = load_config(f.name)
            
            self.assertEqual(cfg["log_dir"], "/tmp/logs")
            self.assertEqual(cfg["noise_exception_classes"], ["TimeoutException"])
            self.assertEqual(cfg["cliq"]["client_id"], "test_id")
            self.assertEqual(cfg["scoring"]["threshold"], 40)
        
        os.unlink(f.name)
    
    def test_get_display_with_section(self):
        from config_loader import get_display
        
        # With display section
        cfg = {"display": {"limit": 50}}
        display = get_display(cfg)
        self.assertEqual(display["limit"], 50)
    
    def test_missing_config_raises(self):
        from config_loader import load_config, ConfigError
        
        with self.assertRaises(ConfigError):
            load_config("/nonexistent/path/config.toml")


# ─── Test Search Query Parser ─────────────────────────────────────────────────

class TestSearchQueryParser(unittest.TestCase):
    """Tests for _parse_search_query in main.py
    
    Simplified: Only raw log line → exception mode, everything else → keyword mode
    """
    
    def test_parse_raw_log_line(self):
        """Test that raw log lines are auto-detected and parsed."""
        from main import _parse_search_query
        
        log_line = '- 10.69.110.77 ram-24274 - 15331 - 5667 com.zoho.crm.core.cache.CrmHashingHandler getShardValue INFO "03-03-2026 10:56:19:023" - "Exception occured while fetching zgid: " "com.adventnet.persistence.DataAccessException: Unwanted Query"'
        
        cases = _parse_search_query(log_line)
        
        self.assertEqual(len(cases), 1)
        self.assertIn("class_method", cases[0])
        self.assertEqual(cases[0]["class_method"], "CrmHashingHandler getShardValue")
        self.assertEqual(cases[0]["exception_class"], "DataAccessException")
    
    def test_parse_keyword_fallback(self):
        """Test that non-log-line input becomes keyword search."""
        from main import _parse_search_query
        
        cases = _parse_search_query("fortify")
        
        self.assertEqual(len(cases), 1)
        self.assertIn("keyword", cases[0])
        self.assertEqual(cases[0]["keyword"], "fortify")
    
    def test_parse_classmethod_becomes_keyword(self):
        """Test that ClassName.method (not a log line) becomes keyword."""
        from main import _parse_search_query
        
        # This is NOT a log line, so it becomes keyword mode
        cases = _parse_search_query("UserService.getUser")
        
        self.assertEqual(len(cases), 1)
        self.assertIn("keyword", cases[0])
        self.assertEqual(cases[0]["keyword"], "UserService.getUser")
    
    def test_parse_exception_becomes_keyword(self):
        """Test that exception text (not a log line) becomes keyword."""
        from main import _parse_search_query
        
        cases = _parse_search_query("NullPointerException")
        
        self.assertEqual(len(cases), 1)
        self.assertIn("keyword", cases[0])
        self.assertEqual(cases[0]["keyword"], "NullPointerException")


# ─── Test AI Ranker ───────────────────────────────────────────────────────────

class TestAIRanker(unittest.TestCase):
    """Tests for ai_ranker.py"""
    
    def test_parse_scores_valid_json(self):
        from ai_ranker import _parse_scores
        
        response = '[{"result": 1, "score": 80, "reason": "relevant"}, {"result": 2, "score": 40, "reason": "maybe"}]'
        scores = _parse_scores(response, 2)
        
        self.assertEqual(len(scores), 2)
        # Returns list of (score, reason) tuples
        self.assertEqual(scores[0][0], 80)  # score
        self.assertEqual(scores[0][1], "relevant")  # reason
        self.assertEqual(scores[1][0], 40)
    
    def test_parse_scores_fallback(self):
        from ai_ranker import _parse_scores
        
        # Invalid JSON should return fallback scores
        response = "this is not json"
        scores = _parse_scores(response, 3)
        
        self.assertEqual(len(scores), 3)
        # Fallback score is 50
        for score, reason in scores:
            self.assertEqual(score, 50)
            self.assertIn("unparseable", reason)

    def test_parse_scores_all_same_index(self):
        """Test when LLM returns all result: 1 instead of 1,2,3..."""
        from ai_ranker import _parse_scores
        
        # LLM bug: returns all "result": 1
        response = '[{"result": 1, "score": 80, "reason": "a"}, {"result": 1, "score": 70, "reason": "b"}, {"result": 1, "score": 60, "reason": "c"}]'
        scores = _parse_scores(response, 3)
        
        self.assertEqual(len(scores), 3)
        # Should apply in order, not all to index 0
        self.assertEqual(scores[0][0], 80)
        self.assertEqual(scores[1][0], 70)
        self.assertEqual(scores[2][0], 60)
    
    def test_ollama_provider_url(self):
        from ai_ranker import OllamaProvider
        
        provider = OllamaProvider(model="llama3.2", base_url="http://localhost:11434")
        self.assertEqual(provider.base_url, "http://localhost:11434")
        self.assertEqual(provider.model, "llama3.2")


# ─── Test File Watcher ────────────────────────────────────────────────────────

class TestFileWatcher(unittest.TestCase):
    """Tests for file_watcher.py"""
    
    def test_list_log_types(self):
        from file_watcher import list_log_types
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create some log files
            Path(tmpdir, "zoho-crm-application0.txt").touch()
            Path(tmpdir, "zoho-crm-debug0.txt").touch()
            Path(tmpdir, "zoho-crm-access0.txt").touch()
            
            types = list_log_types(Path(tmpdir))
            
            self.assertIn("application", types)
            self.assertIn("debug", types)
            self.assertIn("access", types)
    
    def test_list_all_files_for_type(self):
        from file_watcher import list_all_files_for_type
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create rotated files
            Path(tmpdir, "zoho-crm-application0.txt").touch()
            Path(tmpdir, "zoho-crm-application1.txt").touch()
            Path(tmpdir, "zoho-crm-application2.txt").touch()
            
            files = list_all_files_for_type(Path(tmpdir), "application")
            
            self.assertEqual(len(files), 3)
            # Should be sorted: 0, 1, 2
            self.assertTrue(files[0].name.endswith("0.txt"))

    def test_resolve_log_path_file(self):
        from file_watcher import resolve_log_path
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir, "zoho-crm-application0.txt")
            log_file.touch()
            
            path, is_dir = resolve_log_path(str(log_file))
            
            self.assertEqual(path, log_file)
            self.assertFalse(is_dir)

    def test_resolve_log_path_directory(self):
        from file_watcher import resolve_log_path
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "zoho-crm-debug0.txt").touch()
            
            path, is_dir = resolve_log_path(tmpdir, log_type="debug")
            
            self.assertTrue(is_dir)
            self.assertTrue(path.name.endswith("0.txt"))

    def test_find_latest_log_in_dir(self):
        from file_watcher import find_latest_log_in_dir
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "zoho-crm-application0.txt").touch()
            Path(tmpdir, "zoho-crm-application1.txt").touch()
            
            latest = find_latest_log_in_dir(Path(tmpdir), "application")
            
            self.assertIsNotNone(latest)
            self.assertTrue(latest.name.endswith("0.txt"))


# ─── Test Cliq Search ─────────────────────────────────────────────────────────

class TestCliqSearch(unittest.TestCase):
    """Tests for cliq_search.py — unit tests without network"""

    def test_sanitize_query(self):
        from cliq_search import CliqSearcher
        from config_loader import load_config
        
        cfg = load_config()
        # Create mock auth
        mock_auth = MagicMock()
        searcher = CliqSearcher(mock_auth, cfg.get("cliq", {}), cfg)
        
        # Test removal of special chars
        result = searcher._sanitize_query("UserService->getUser()")
        self.assertNotIn("->", result)
        self.assertNotIn("()", result)
        
        # Test whitespace collapse
        result = searcher._sanitize_query("User   Service   method")
        self.assertEqual(result, "User Service method")
        
        # Test empty after sanitize
        result = searcher._sanitize_query("****")
        self.assertEqual(result, "")

    def test_parse_response_channel(self):
        from cliq_search import CliqSearcher
        from config_loader import load_config
        
        cfg = load_config()
        mock_auth = MagicMock()
        searcher = CliqSearcher(mock_auth, cfg.get("cliq", {}), cfg)
        
        # Simulate Cliq API response
        data = {
            "data": {
                "messages": [
                    {
                        "text": "Fixed NPE in UserService.getUser",
                        "ctype": "8",  # channel
                        "chid": "123",
                        "msguid": "msg1",
                        "sendername": "TestUser",
                        "ctitle": "dev-channel",
                        "channeltype": "3",
                        "time": 1704067200,
                    }
                ]
            }
        }
        
        results = searcher._parse_response(data)
        
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].msg_type, "channel")
        self.assertEqual(results[0].chat_name, "dev-channel")
        self.assertIn("NPE", results[0].text)

    def test_parse_response_dm_excluded(self):
        from cliq_search import CliqSearcher
        from config_loader import load_config
        
        cfg = load_config()
        mock_auth = MagicMock()
        searcher = CliqSearcher(mock_auth, cfg.get("cliq", {}), cfg)
        
        # DM message (ctype=1)
        data = {
            "data": {
                "messages": [
                    {
                        "text": "Check this out",
                        "ctype": "1",  # DM
                        "chid": "456",
                        "msguid": "msg2",
                        "sendername": "AnotherUser",
                        "ctitle": "DM",
                    }
                ]
            }
        }
        
        # Without include_dm, DMs are excluded
        results = searcher._parse_response(data, include_dm=False)
        self.assertEqual(len(results), 0)
        
        # With include_dm, DMs are included
        results = searcher._parse_response(data, include_dm=True)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].msg_type, "dm")

    def test_cliq_result_display_text(self):
        from cliq_search import CliqResult
        
        result = CliqResult(
            text="This is a very long message that should be truncated when displayed",
            chat_id="123",
            message_id="msg1",
            msg_type="channel",
            sender_name="TestUser",
            chat_name="#dev-channel",
        )
        
        display = result.display_text(max_len=30)
        # Display includes text + sender + channel info
        self.assertIn("...", display)  # text was truncated
        self.assertIn("@TestUser", display)
        self.assertIn("#dev-channel", display)

    def test_search_fallback_to_class_name(self):
        """Test that search falls back to just class name when 'ClassName methodName' yields no results."""
        from cliq_search import CliqSearcher, CliqResult
        from config_loader import load_config
        
        cfg = load_config()
        mock_auth = MagicMock()
        searcher = CliqSearcher(mock_auth, cfg.get("cliq", {}), cfg)
        
        # Track calls to _do_search
        search_calls = []
        
        def mock_do_search(query, include_dm=True):
            search_calls.append(query)
            # First call (ClassName methodName) returns nothing
            # Second call (ClassName) returns results
            if query == "UserService":
                return [CliqResult(
                    text="Found in UserService discussion",
                    chat_id="123",
                    message_id="msg1",
                    msg_type="channel",
                    sender_name="Dev",
                    chat_name="dev-channel",
                )]
            return []
        
        searcher._do_search = mock_do_search
        
        # Search with full class_method (space-separated)
        results = searcher.search(
            search_terms="",
            class_method="UserService getUser"
        )
        
        # Should have called search twice: first 'ClassName methodName', then ClassName
        self.assertEqual(len(search_calls), 2)
        self.assertEqual(search_calls[0], "UserService getUser")
        self.assertEqual(search_calls[1], "UserService")
        
        # Should get results from fallback
        self.assertEqual(len(results), 1)
        self.assertIn("UserService", results[0].text)

    def test_search_no_fallback_when_results_found(self):
        """Test that search does NOT fallback when 'ClassName methodName' yields results."""
        from cliq_search import CliqSearcher, CliqResult
        from config_loader import load_config
        
        cfg = load_config()
        mock_auth = MagicMock()
        searcher = CliqSearcher(mock_auth, cfg.get("cliq", {}), cfg)
        
        search_calls = []
        
        def mock_do_search(query, include_dm=True):
            search_calls.append(query)
            # First call returns results, so no fallback needed
            return [CliqResult(
                text="Found exact match",
                chat_id="123",
                message_id="msg1",
                msg_type="channel",
                sender_name="Dev",
                chat_name="dev-channel",
            )]
        
        searcher._do_search = mock_do_search
        
        results = searcher.search(
            search_terms="",
            class_method="UserService getUser"
        )
        
        # Should only call search once (no fallback needed)
        self.assertEqual(len(search_calls), 1)
        self.assertEqual(search_calls[0], "UserService getUser")
        self.assertEqual(len(results), 1)

    def test_search_fallback_to_exception_class(self):
        """Test that search falls back to exception class when ClassName and ClassName methodName yield no results."""
        from cliq_search import CliqSearcher, CliqResult
        from config_loader import load_config
        
        cfg = load_config()
        mock_auth = MagicMock()
        searcher = CliqSearcher(mock_auth, cfg.get("cliq", {}), cfg)
        
        search_calls = []
        
        def mock_do_search(query, include_dm=True):
            search_calls.append(query)
            # ClassName methodName and ClassName both return nothing
            # Only exception class returns results
            if query == "DataAccessException":
                return [CliqResult(
                    text="Found DataAccessException discussion",
                    chat_id="123",
                    message_id="msg1",
                    msg_type="channel",
                    sender_name="Dev",
                    chat_name="dev-channel",
                )]
            return []
        
        searcher._do_search = mock_do_search
        
        results = searcher.search(
            search_terms="",
            class_method="CrmHashingHandler getShardValue",
            exception_class="DataAccessException"
        )
        
        # Should have called search three times:
        # 1. CrmHashingHandler getShardValue (no results)
        # 2. CrmHashingHandler (no results)
        # 3. DataAccessException (found results)
        self.assertEqual(len(search_calls), 3)
        self.assertEqual(search_calls[0], "CrmHashingHandler getShardValue")
        self.assertEqual(search_calls[1], "CrmHashingHandler")
        self.assertEqual(search_calls[2], "DataAccessException")
        
        # Should get results from exception class fallback
        self.assertEqual(len(results), 1)
        self.assertIn("DataAccessException", results[0].text)


# ─── Test Token Store ─────────────────────────────────────────────────────────

class TestTokenStore(unittest.TestCase):
    """Tests for TokenStore in cliq_auth.py"""

    def test_save_and_load(self):
        from cliq_auth import TokenStore
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = Path(tmpdir, "token.json")
            store = TokenStore(path=token_path)
            
            store.access_token = "test_access"
            store.refresh_token = "test_refresh"
            store.api_domain = "https://cliq.zoho.in"
            store.save()
            
            # Load fresh
            store2 = TokenStore(path=token_path)
            self.assertEqual(store2.access_token, "test_access")
            self.assertEqual(store2.refresh_token, "test_refresh")
            self.assertEqual(store2.api_domain, "https://cliq.zoho.in")

    def test_clear(self):
        from cliq_auth import TokenStore
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            token_path = Path(tmpdir, "token.json")
            store = TokenStore(path=token_path)
            
            store.access_token = "test"
            store.refresh_token = "test"
            store.save()
            
            store.clear()
            
            self.assertIsNone(store.access_token)
            self.assertIsNone(store.refresh_token)
            self.assertFalse(token_path.exists())

    def test_has_refresh_token(self):
        from cliq_auth import TokenStore
        from pathlib import Path
        
        with tempfile.TemporaryDirectory() as tmpdir:
            store = TokenStore(path=Path(tmpdir, "token.json"))
            
            self.assertFalse(store.has_refresh_token())
            
            store.refresh_token = "test"
            self.assertTrue(store.has_refresh_token())


# ─── Test Frequency Window ────────────────────────────────────────────────────

class TestFrequencyWindow(unittest.TestCase):
    """Tests for FrequencyWindow in noise_filter.py"""

    def test_record_and_count(self):
        from noise_filter import FrequencyWindow
        import time
        
        window = FrequencyWindow(window_seconds=300)
        now = time.time()
        
        window.record("exception1", now)
        window.record("exception1", now)
        window.record("exception2", now)
        
        self.assertEqual(window.get_count("exception1", now), 2)
        self.assertEqual(window.get_count("exception2", now), 1)
        self.assertEqual(window.get_count("unknown", now), 0)

    def test_window_expiry(self):
        from noise_filter import FrequencyWindow
        import time
        
        # Window of 10 seconds
        window = FrequencyWindow(window_seconds=10)
        now = time.time()
        
        # Record in the past (expired)
        window.record("old", now - 20)
        # Record recent
        window.record("recent", now - 5)
        
        self.assertEqual(window.get_count("old", now), 0)  # expired
        self.assertEqual(window.get_count("recent", now), 1)  # still valid


# ─── Test AI Prompt Building ──────────────────────────────────────────────────

class TestAIPromptBuilding(unittest.TestCase):
    """Tests for prompt building in ai_ranker.py"""

    def test_build_keyword_prompt(self):
        from ai_ranker import _build_keyword_prompt
        
        prompt = _build_keyword_prompt(
            keyword="cancelTrial",
            cliq_texts=["Message about cancelTrial feature", "Another message"],
            context="when it triggers"
        )
        
        self.assertIn("cancelTrial", prompt)
        self.assertIn("when it triggers", prompt)
        self.assertIn("Message about cancelTrial", prompt)

    def test_build_keyword_prompt_no_context(self):
        from ai_ranker import _build_keyword_prompt
        
        prompt = _build_keyword_prompt(
            keyword="test",
            cliq_texts=["Test message"],
            context=""
        )
        
        self.assertIn("test", prompt)
        self.assertNotIn("Additional context", prompt.lower())

    def test_build_ranking_prompt(self):
        from ai_ranker import _build_ranking_prompt
        
        prompt = _build_ranking_prompt(
            exception_class="NullPointerException",
            message="User not found",
            class_method="UserService.getUser",
            stack_trace="at UserService.getUser(UserService.java:42)",
            cliq_texts=["NPE in UserService.getUser fixed"],
        )
        
        self.assertIn("UserService.getUser", prompt)
        self.assertIn("NullPointerException", prompt)


# ─── Run Tests ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    unittest.main(verbosity=2)
