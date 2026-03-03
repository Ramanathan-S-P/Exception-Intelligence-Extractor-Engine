# CRM Log Exception Extractor — Plan

## Problem Statement

Running a legacy Zoho CRM project locally in IntelliJ. When the CSEZ setup UI breaks or the app fails during a debug run, the current workflow is:

1. Open `zoho-crm-application0.txt` (the latest rotated log file)
2. Scroll through hundreds of log entries manually
3. Mentally filter out the **common/noise exceptions** (JBoss DB scope errors, Txn rollbacks, etc.)
4. Spot the **unusual/significant exception** that's actually causing the problem
5. Copy significant terms from the exception
6. Paste into **Zoho Cliq** search
7. Find relevant messages/threads from teammates who've hit the same issue
8. Read the thread replies for the fix

**Goal:** Automate steps 1–7 into a single tool.

---

## Log File Details

- **Path:** `/Users/ram-24274/Documents/deployment/zoho-crm-909/AdventNet/Sas/logs/`
- **Active file:** `zoho-crm-application0.txt` (latest logs)
- **Rotation:** `application0.txt` → `application1.txt` → ... → `application9.txt`
- **Format:** Space-delimited with quoted fields for MESSAGE and THROWABLE
- **Multi-line:** Stack traces span multiple lines (continuation lines start with `\t` + `at `)

### Log Fields (28 columns)

| #     | Field          | Example                                                       |
| ----- | -------------- | ------------------------------------------------------------- |
| 1     | SERVICE_NAME   | `-`                                                           |
| 2     | \_ZL_HOST      | `10.74.80.18`                                                 |
| 3     | ACCOUNT        | `ram-24274`                                                   |
| 4     | ZUID           | `-`                                                           |
| 5     | REQ_ID         | `374`                                                         |
| 6     | TICKET_DIGEST  | `-`                                                           |
| 7     | THREAD_ID      | `572`                                                         |
| 8     | CLASS_NAME     | `com.adventnet.crm.cache.segment.CrmCache`                    |
| 9     | METHOD         | `getCachedDO`                                                 |
| 10    | LEVEL          | `INFO` / `SEVERE` / `WARNING`                                 |
| 11    | \_ZL_TIMESTAMP | `"28-02-2026 22:46:20:058"`                                   |
| 12    | LINE_NO        | `-`                                                           |
| 13    | MESSAGE        | `"Exception occurred in getting dataobject..."`               |
| 14    | THROWABLE      | `"com.adventnet.persistence.DataAccessException: ..."` or `-` |
| 15-28 | Metadata       | `_ZL_SOURCE`, `BUILD_LABEL`, `_CUSTOM_FIELDS`, etc.           |

### Noise Profile (from `application0.txt` analysis)

| Exception / Message                                                        | Count     | % of SEVERE+WARNING |
| -------------------------------------------------------------------------- | --------- | ------------------- |
| `Txn rollback occurs`                                                      | 2,473     | 62.4%               |
| `Exception while fetching spaceId during orgScoping`                       | 826       | 20.8%               |
| `Mass Action Schedule Complete Listener - Exception While Cleanup Context` | 295       | 7.4%                |
| `Issue while fetching the Admin access details from job`                   | 274       | 6.9%                |
| **All noise combined**                                                     | **3,868** | **97.5%**           |

Remaining ~2.5% are the **significant** exceptions (e.g., `SearchLatencyException`, `WMSException`, `ClassNotFoundException`, job-specific errors).

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│               IntelliJ Plugin (final form)              │
│                                                         │
│  ┌──────────────┐   ┌────────────────┐   ┌───────────┐ │
│  │ File Watcher │──▶│  Log Parser &  │──▶│ Cliq API  │ │
│  │ (tail mode)  │   │  Noise Filter  │   │ Search +  │ │
│  │              │   │  & Scorer      │   │ Thread UI │ │
│  └──────────────┘   └────────────────┘   └───────────┘ │
│       │                    │                    │       │
│  java.nio.file         Significance          Zoho      │
│  .WatchService         Score ≥ 40            Cliq      │
│  on app0.txt           → pass through        REST API  │
└─────────────────────────────────────────────────────────┘
```

---

## Component Plan

### 1. File Watcher (`file_watcher.py`)

| Aspect                | Decision                                                         |
| --------------------- | ---------------------------------------------------------------- |
| **Mechanism**         | `watchdog` library (cross-platform file system events)           |
| **Tail logic**        | Track file offset; on modify event, read from last offset to EOF |
| **Rotation handling** | Detect file size < last offset → file was rotated → reset to 0   |
| **Debounce**          | 500ms debounce window to batch rapid writes                      |
| **Scope**             | Watch only `zoho-crm-application0.txt`                           |

### 2. Log Parser (`log_parser.py`) ✅ Done

| Aspect         | Decision                                                                                        |
| -------------- | ----------------------------------------------------------------------------------------------- |
| **Format**     | Space-delimited, quoted MESSAGE/THROWABLE fields                                                |
| **Multi-line** | Continuation lines (stack traces) merged into parent entry's `throwable`                        |
| **Output**     | `LogEntry` dataclass with derived fields: `exception_class`, `exception_message`, `thread_name` |

### 3. Noise Filter & Significance Scorer (`noise_filter.py`) ✅ Done

**Scoring system (0–100):**

```
score = 0

# Level-based
if SEVERE:                      score += 30
if WARNING:                     score += 15

# Novelty
if exception_class never seen:  score += 40

# Frequency (sliding 5-min window)
if occurrences ≤ 2:             score += 20
if occurrences > threshold:     score -= 20

# Static blocklist hit
if in blocklist:                score -= 60

# First SEVERE after restart
if first_after_restart:         score += 15

# App package in stack trace
if com.zoho.crm.* in stack:     score += 10

# NPE bonus
if NullPointerException:        score += 10

─────────────────────────────────
SIGNIFICANT if score ≥ 40
```

**Static blocklist (known noise):**

- `"Txn rollback occurs"`
- `"Unwanted Query to JBoss DB"`
- `"Attempted to query Non-JBOSS tables in JBOSS DB"`
- `"Zgid is null, so proceeding"`
- `"Exception occurred in getting dataobject from Doadaptor flow ACCOUNT_DETAILS"`
- `"id not available in scope"`
- `"Exception while fetching spaceId during orgScoping"`
- `"Exception occured while fetching zgid"`
- `"Exception while updating Endtime in JobDetails"`
- Exception class: `DataAccessException`

**Search term extraction** (for Cliq queries):

```
search_query = ShortExceptionClass + " " + cleaned_message_first_60_chars + " " + ClassName.method
Example: "SearchLatencyException Search queue is overloaded CrmSchedulerConcurrencyAspect.proceedJobForExecution"
```

### 4. Zoho Cliq Integration (`cliq_search.py`) — TODO

| Aspect            | Decision                                                                  |
| ----------------- | ------------------------------------------------------------------------- |
| **API**           | Zoho Cliq REST API v2 (`/api/v2/search`)                                  |
| **Auth**          | OAuth2 via Zoho Accounts (refresh token stored locally)                   |
| **Search scope**  | Configurable channel list (team debug/support channels)                   |
| **Thread fetch**  | `GET /api/v2/channels/{id}/messages/{msg_id}/threads`                     |
| **Rate limiting** | Respect Cliq API rate limits; cache recent results                        |
| **Fallback**      | If API unavailable, open Cliq web search in browser with pre-filled query |

### 5. Main Entry Point (`main.py`) — TODO

- CLI interface for one-shot analysis or continuous watch mode
- `--watch` flag: tail the log file, filter in real-time, search Cliq on significant hits
- `--analyze` flag: parse existing log file, show significant entries
- `--search "terms"` flag: directly search Cliq with given terms
- Colored terminal output (rich/colorama)

---

## Tech Stack

### Phase 1: Python Prototype (current)

| Component     | Library                                             |
| ------------- | --------------------------------------------------- |
| File watching | `watchdog`                                          |
| Log parsing   | Custom (regex + string splitting)                   |
| HTTP client   | `requests` / `httpx`                                |
| OAuth2        | `requests-oauthlib` or manual token management      |
| Terminal UI   | `rich` (tables, colors, live display)               |
| Config        | `pyyaml` or `json` (for blocklist, channels, paths) |

### Phase 2: IntelliJ Plugin (later, after logic is validated)

| Component     | Technology                                |
| ------------- | ----------------------------------------- |
| Language      | Kotlin                                    |
| Plugin SDK    | IntelliJ Platform SDK                     |
| File watching | `java.nio.file.WatchService`              |
| HTTP          | OkHttp / `java.net.http.HttpClient`       |
| Auth storage  | IntelliJ `PasswordSafe`                   |
| UI            | Tool Window + `JBTable` + IntelliJ UI DSL |
| Async         | Kotlin Coroutines                         |

---

## Project Structure

```
exception-extracter/
├── PLAN.md                 ← this file
├── config.yaml             ← log path, Cliq channels, blocklist overrides
├── log_parser.py           ← ✅ parse log lines into LogEntry objects
├── noise_filter.py         ← ✅ score & filter for significance
├── file_watcher.py         ← tail log file, emit new entries
├── cliq_search.py          ← Zoho Cliq API search + thread fetch
├── main.py                 ← CLI entry point (watch / analyze / search)
└── requirements.txt        ← dependencies
```

---

## Implementation Phases

| Phase       | What                                                                      | Status    |
| ----------- | ------------------------------------------------------------------------- | --------- |
| **Phase 1** | Log parser — parse TSV log format, handle multi-line stack traces         | ✅ Done   |
| **Phase 2** | Noise filter — static blocklist, frequency suppression, novelty scoring   | ✅ Done   |
| **Phase 3** | File watcher — tail `application0.txt`, detect rotation, emit new entries | 🔲 Next   |
| **Phase 4** | Main CLI — wire parser + filter + watcher, colored terminal output        | 🔲        |
| **Phase 5** | Test against real logs — validate scoring thresholds, tune blocklist      | 🔲        |
| **Phase 6** | Cliq API integration — OAuth, search, thread fetch                        | 🔲        |
| **Phase 7** | Translate to Kotlin IntelliJ plugin                                       | 🔲 Future |

---

## Open Decisions

1. **Cliq API access** — Do you have OAuth API credentials, or is Cliq browser-only?
2. **Cliq channels** — Which specific channels to search in?
3. **Notification style** — Terminal-only for now, or also macOS notifications?
4. **Blocklist persistence** — Should user-suppressed patterns persist across runs?
5. **Multiple log types** — Monitor only `application0.txt`, or also `access`, `autoisu`, etc.?
