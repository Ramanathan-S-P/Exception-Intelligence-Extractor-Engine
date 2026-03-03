# CRM Log Exception Extractor — Project Handoff

---

## ⚠️ AGENT INSTRUCTIONS (Read First)

**For AI coding assistants (Copilot, Claude, etc.):**

1. **ALWAYS ADD TESTS**: When implementing any change to the app, also add corresponding unit tests to `tests.py`. Do not wait for the user to ask — proactively add tests.

2. **ASK ABOUT TESTS**: If uncertain, ask the user: "Should I add tests for this change in tests.py?"

3. **TEST BEFORE COMMIT**: After making changes, run `python3 tests.py -v` to ensure all tests pass.

4. **CONFIG IS KING**: All configuration values live in `config.toml`. Never hardcode values that could be configurable.

5. **STDLIB ONLY**: This project uses Python stdlib only. NO pip dependencies. Use `tomllib`, `urllib.request`, `http.server`, `json`, `re`, `logging`, etc.

6. **FOLLOW PATTERNS**: Look at existing code patterns (dataclasses, type hints, docstrings) and follow them.

---

## What This Tool Does

Automates a manual workflow: scrolling through Zoho CRM application logs, finding significant exceptions, searching Zoho Cliq for existing fix threads, and surfacing the most relevant results — all from the terminal.

**Pipeline:** Log files → Parse → Score & filter noise → Search Cliq → AI-rank results → Display with clickable links

---

## Project Location

```
/Users/ram-24274/Documents/exception-extracter/
```

---

## Prerequisites to Run

### Required

1. **Python 3.13+** (for `tomllib` — built into stdlib)
   ```bash
   python3 --version  # Should be 3.11+
   ```

### Optional (for full features)

2. **Ollama** (for AI relevance ranking):

   ```bash
   brew install ollama
   ollama pull llama3.2
   brew services start ollama
   # Verify: curl http://localhost:11434/api/tags
   ```

3. **Zoho Cliq OAuth** (for Cliq search):
   ```bash
   python3 main.py login   # Opens browser for authorization
   python3 main.py status  # Check if logged in
   ```

---

## File Inventory

| File               | Purpose                                                                     |
| ------------------ | --------------------------------------------------------------------------- |
| `main.py`          | CLI entry point — `analyze`, `watch`, `search`, `login`, `logout`, `status` |
| `log_parser.py`    | Parses space-delimited log format into `LogEntry` dataclass                 |
| `noise_filter.py`  | Scores entries (0-100+), suppresses noise, extracts search terms            |
| `file_watcher.py`  | Tails log files with rotation detection, directory mode                     |
| `cliq_auth.py`     | Full Zoho OAuth2 lifecycle (browser login → token refresh)                  |
| `cliq_search.py`   | Multi-strategy Cliq message search, channel prioritization                  |
| `ai_ranker.py`     | AI relevance ranking via local Ollama (llama3.2)                            |
| `config.toml`      | All configurable values — scoring, display, Cliq, AI, noise lists           |
| `config_loader.py` | TOML loader with deep-merge over defaults                                   |
| `tests.py`         | Unit test suite (20+ tests across 6 test classes)                           |
| `HANDOFF.md`       | This file — project documentation                                           |
| `PLAN.md`          | Original project planning doc                                               |

---

## Running the Tests

```bash
cd /Users/ram-24274/Documents/exception-extracter

# Run all tests
python3 tests.py

# Verbose output
python3 tests.py -v

# Run specific test class
python3 tests.py TestLogParser
python3 tests.py TestNoiseFilter

# Run specific test method
python3 tests.py TestSearchQueryParser.test_parse_class_method
```

### Test Classes

| Class                   | Tests | What It Tests                                            |
| ----------------------- | ----- | -------------------------------------------------------- |
| `TestLogParser`         | 4     | Log line parsing, multiline stack traces, levels         |
| `TestNoiseFilter`       | 3     | Blocklist filtering, scoring, search term generation     |
| `TestConfigLoader`      | 3     | Config loading, defaults, error handling                 |
| `TestSearchQueryParser` | 5     | Query parsing, exception abbreviations, keyword fallback |
| `TestAIRanker`          | 3     | Score parsing, fallback handling, provider init          |
| `TestFileWatcher`       | 2     | Log type detection, rotated file listing                 |

---

## CLI Usage

```bash
cd /Users/ram-24274/Documents/exception-extracter

# ─── ANALYZE (one-shot scan) ───
python3 main.py analyze                                   # default dir + type
python3 main.py analyze /path/to/logs/                    # directory mode
python3 main.py analyze /path/to/logs/ --type debug       # specific log type
python3 main.py analyze /path/to/app0.txt                 # specific file
python3 main.py analyze --depth 3                         # analyze 3 rotated files
python3 main.py analyze --limit 50                        # show more results
python3 main.py analyze --no-cliq                         # skip Cliq search
python3 main.py analyze --no-ai                           # skip AI ranking

# ─── WATCH (real-time tail) ───
python3 main.py watch                                     # default dir
python3 main.py watch /path/to/logs/ --type access        # watch access logs
python3 main.py watch --skip-existing                     # only new entries

# ─── SEARCH (Cliq search) ───
# Raw log line mode (paste full log line - auto-parsed)
echo '<log line>' | python3 main.py search --stdin        # handles ! and special chars
python3 main.py search --stdin                            # interactive: paste, then Ctrl+D

# Keyword mode (plain text search)
python3 main.py search --keyword "fortify"
python3 main.py search --keyword "cancelTrial; scheduler"

# With context (tells AI what you're looking for)
python3 main.py search --keyword "cancelTrial" --context "when it triggers"
python3 main.py search --keyword "cancelTrial; fortify" \
    --context "cancelTrial: trigger timing, fortify: security fix"

# Adjust AI threshold
python3 main.py search --keyword "test" --threshold 20    # more lenient
python3 main.py search --keyword "test" --threshold 60    # stricter

# Skip AI ranking
python3 main.py search --keyword "test" --no-ai

# ─── AUTH ───
python3 main.py login                                     # OAuth browser flow
python3 main.py logout                                    # revoke tokens
python3 main.py status                                    # check auth state

# ─── GLOBAL FLAGS ───
python3 main.py --debug analyze                           # debug to stderr
python3 main.py --config /path/to/custom.toml analyze     # custom config
```

---

## Application Flow — How It Works

### 1. Log Parsing (`log_parser.py`)

**Input:** Log file lines (space-delimited, 28 columns)
**Output:** `list[LogEntry]` dataclass objects

```
Log File → parse_log_block(lines) → [LogEntry, LogEntry, ...]
```

- Parses quoted `MESSAGE` and `THROWABLE` fields
- Merges multi-line stack traces into parent entry
- Extracts exception class name from throwable
- Handles continuation lines (`\t at`, `Caused by:`)

### 2. Noise Filtering & Scoring (`noise_filter.py`)

**Input:** `list[LogEntry]`
**Output:** `list[SignificanceResult]` with scores and `is_significant` flag

```
[LogEntry] → NoiseFilter.filter_entries() → [SignificanceResult(score=85, is_significant=True)]
```

**Scoring signals:**

| Signal                        | Points | Config key                               |
| ----------------------------- | ------ | ---------------------------------------- |
| SEVERE level                  | +30    | `scoring.level_scores.SEVERE`            |
| WARNING level                 | +15    | `scoring.level_scores.WARNING`           |
| Novel exception class         | +40    | `scoring.weights.novel_exception`        |
| Low frequency (≤2 in window)  | +20    | `scoring.weights.low_frequency`          |
| High frequency penalty        | -20    | `scoring.weights.high_frequency_penalty` |
| Blocklist match               | -60    | `scoring.weights.blocklist_penalty`      |
| First SEVERE after restart    | +15    | `scoring.weights.first_after_restart`    |
| App package in stack trace    | +10    | `scoring.weights.app_package_in_stack`   |
| NullPointerException          | +10    | `scoring.weights.npe_bonus`              |
| Conditionally significant msg | +15    | `scoring.weights.conditional_bonus`      |

**Threshold:** `scoring.threshold = 40` (entries ≥40 are significant)

### 3. File Watching (`file_watcher.py`)

**Two modes:**

- **File mode:** Watch specific file
- **Directory mode:** Auto-detect latest `*0.txt`, handle rotation

**Rotation detection:**

- File size shrinks (truncated)
- Inode changes (file recreated)
- Re-resolves latest file periodically

### 4. Cliq Authentication (`cliq_auth.py`)

**OAuth2 flow:**

```
login command → Browser → Zoho auth → Redirect to localhost:8877
→ Catch code → Exchange for tokens → Save to token.json
```

**Error-driven refresh:** Uses token until 401, then auto-refreshes and retries.

### 5. Cliq Search (`cliq_search.py`)

**API:** `GET /v1/messagesearch?message={query}&lim={max_results}`

**Search strategy (exception mode):**

1. Search by `ClassName methodName` (space-separated, matches log format)
2. Fallback chain: `ClassName methodName` → `ClassName` → `ExceptionClass`
3. AI ranks results for relevance (if >5 results)

**Filtering:**

- DMs skipped for exception search (channels/threads only)
- DMs included for keyword search (user's own conversations)
- Noise channels filtered (configurable)
- Results sorted: dev channels first, support channels last

### 6. AI Ranking (`ai_ranker.py`)

**Architecture:**

```
                    ┌─────────────────┐
                    │  LLMProvider    │ ← Abstract base
                    │  (interface)    │
                    └────────┬────────┘
                             │
              ┌──────────────┼──────────────┐
              │              │              │
       ┌──────┴──────┐ ┌─────┴─────┐ ┌──────┴──────┐
       │OllamaProvider│ │(Future)  │ │(Future)     │
       │localhost:11434│ │Copilot  │ │Claude/OpenAI│
       └─────────────┘ └───────────┘ └─────────────┘
```

**Flow:**

```
CliqResults + ExceptionContext → Build prompt → Ollama LLM → Parse JSON scores → Filter & sort
```

**Two ranking modes:**

1. **Exception mode:** Scores based on exception class, method, stack trace
2. **Keyword mode:** Scores based on keyword + optional user context

**Graceful degradation:** If Ollama unavailable, returns unranked results with `ai_score = -1`

### 7. Configuration (`config.toml` + `config_loader.py`)

**Single source of truth** for all app behavior. Deep-merge with defaults.

**Sections:**

- Top-level: `log_dir`, `log_type`, noise lists
- `[scoring]` + `[scoring.weights]`: Significance scoring
- `[frequency]`: Sliding window suppression
- `[display]`: Output formatting
- `[cliq]`: API config, search settings
- `[ai]`: Ollama settings, thresholds, prompts

---

## Business Logic Decisions

1. **Two thresholds:**
   - `[scoring].threshold = 40` — Log significance (SEVERE adds 30, so SEVERE alone ≈ passes)
   - `[ai].relevance_threshold = 30` — AI Cliq ranking (0-100 scale, 30+ kept)

2. **DM handling:**
   - Exception search: Excludes DMs (channels/threads only — public discussions)
   - Keyword search: Includes DMs (user's own conversations are relevant)

3. **Context for keyword search:**
   - Single context applies to all keywords
   - AI extracts keyword-specific hints if provided (e.g., `"kw1: hint1, kw2: hint2"`)

4. **Two search modes (simplified):**
   - **Raw log line:** Auto-parsed → exception mode with AI ranking
   - **Everything else:** Keyword mode (plain text, no AI)

5. **Channel priority:** Open/dev channels (type 3) ranked above support channels (type 1)

---

## Adding New Features — Checklist

When adding a new feature:

- [ ] **Add the feature code**
- [ ] **Add config options** to `config.toml` if configurable
- [ ] **Add unit tests** to `tests.py`
- [ ] **Run all tests:** `python3 tests.py -v`
- [ ] **Update HANDOFF.md** if it's a major feature
- [ ] **Check no pip dependencies** — stdlib only

---

## Test Pattern Examples

### Testing a parser function:

```python
class TestLogParser(unittest.TestCase):
    def test_parse_single_entry(self):
        from log_parser import parse_log_block
        lines = [self._make_log_line()]
        entries = parse_log_block(lines)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].level, "SEVERE")
```

### Testing with real config:

```python
class TestNoiseFilter(unittest.TestCase):
    def test_blocklist_filters(self):
        from config_loader import load_config
        cfg = load_config()  # Uses real config.toml
        nf = NoiseFilter(config=cfg)
        # ... test with real config values
```

### Testing with mock config:

```python
class TestConfigLoader(unittest.TestCase):
    def test_load_valid_config(self):
        with tempfile.NamedTemporaryFile(suffix='.toml') as f:
            f.write(b'log_dir = "/tmp"\n')
            f.flush()
            cfg = load_config(f.name)
            self.assertEqual(cfg["log_dir"], "/tmp")
```

---

## Config Keys → Code Location

| Config Key                       | Used In           | Purpose                            |
| -------------------------------- | ----------------- | ---------------------------------- |
| `scoring.threshold`              | `noise_filter.py` | Min score for significance         |
| `scoring.weights.*`              | `noise_filter.py` | Individual signal weights          |
| `frequency.*`                    | `noise_filter.py` | Sliding window suppression         |
| `noise_class_names`              | `noise_filter.py` | Filter all methods from class      |
| `noise_class_methods`            | `noise_filter.py` | Filter specific `ClassName method` |
| `display.limit`                  | `main.py`         | Max results shown                  |
| `display.max_cliq_per_exception` | `main.py`         | Cliq links per exception           |
| `cliq.max_results`               | `cliq_search.py`  | API limit param                    |
| `noise_channels`                 | `cliq_search.py`  | Channels to filter out             |
| `ai.model`                       | `ai_ranker.py`    | Ollama model name                  |
| `ai.relevance_threshold`         | `main.py`         | Min AI score to keep result        |

---

## Files Generated at Runtime

| File           | Purpose                                | Gitignored |
| -------------- | -------------------------------------- | ---------- |
| `token.json`   | OAuth access_token + refresh_token     | Yes        |
| `app.log`      | Application debug log (always written) | Yes        |
| `__pycache__/` | Python bytecode cache                  | Yes        |

---

## Architecture Diagram

```
┌────────────────┐     ┌──────────────┐     ┌──────────────┐
│  Log Files     │────▶│  log_parser  │────▶│ noise_filter │
│  (application, │     │  parse_log_  │     │  score_entry │
│   access, etc.)│     │  block()     │     │  0-100 score │
└────────────────┘     └──────────────┘     └──────┬───────┘
                                                   │
                       ┌──────────────┐            │  significant
                       │ file_watcher │            │  entries only
                       │ (tail/rotate)│            ▼
                       └──────────────┘     ┌──────────────┐     ┌──────────────┐
                                            │ cliq_search  │────▶│  ai_ranker   │
                       ┌──────────────┐     │ multi-strat  │     │  Ollama LLM  │
                       │  cliq_auth   │────▶│  search      │     │  0-100 score │
                       │  OAuth2      │     └──────────────┘     └──────────────┘
                       └──────────────┘                                 │
                                                                       ▼
                       ┌──────────────┐                         ┌──────────────┐
                       │ config.toml  │────────────────────────▶│   main.py    │
                       │ config_loader│                         │  CLI + UI    │
                       └──────────────┘                         │  OSC 8 links │
                                                                └──────────────┘
```

---

## Search Modes (Simplified)

| Input Type    | Mode      | Search Query                      | AI Ranking             |
| ------------- | --------- | --------------------------------- | ---------------------- |
| Raw log line  | Exception | `ClassName methodName` → fallback | ✅ Yes (if >5 results) |
| Anything else | Keyword   | Plain text                        | ❌ No                  |

**Usage:**

```bash
# Exception mode: paste raw log line via stdin
echo '<log line>' | python3 main.py search --stdin

# Keyword mode: plain text search
python3 main.py search --keyword "DataAccessException"
```

**Format:** Search uses space-separated `ClassName methodName` to match log file format.

---

## Troubleshooting

**"Ollama not available":**

```bash
brew services start ollama
curl http://localhost:11434/api/tags  # Should list models
ollama pull llama3.2                  # If model missing
```

**"Not authenticated":**

```bash
python3 main.py login   # Re-authenticate
python3 main.py status  # Check status
```

**"No results from Cliq":**

- Check if query is too specific
- Try shorter/simpler keywords
- Use `--no-ai` to see all raw results

**"Tests failing":**

```bash
python3 tests.py -v 2>&1 | grep FAIL  # Find failing tests
```

---

## Log Directory

```
/Users/ram-24274/Documents/deployment/zoho-crm-909/AdentNet/Sas/logs/
```

**Available log types:** `application`, `access`, `autoisu`, `cachedrop`, `cachetracker`, `crl`, `cstoremonitor`, ...

**Naming convention:** `zoho-crm-{type}0.txt` (latest) → `zoho-crm-{type}9.txt` (oldest)
