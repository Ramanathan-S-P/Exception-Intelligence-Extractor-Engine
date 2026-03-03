"""
Log Parser for Zoho CRM application log files.
Parses the space-delimited log format with quoted MESSAGE/THROWABLE fields.
Handles multi-line stack traces (continuation lines start with \t).
"""

import re
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class LogEntry:
    """Represents a single parsed log entry."""
    service_name: str = "-"
    host: str = "-"
    account: str = "-"
    zuid: str = "-"
    req_id: str = "-"
    ticket_digest: str = "-"
    thread_id: str = "-"
    class_name: str = ""
    method: str = ""
    level: str = ""
    timestamp: str = ""
    line_no: str = "-"
    message: str = ""
    throwable: str = ""
    custom_fields: str = ""
    # Derived fields
    exception_class: str = ""
    exception_message: str = ""
    thread_name: str = ""
    raw_line: str = ""
    line_number_in_file: int = 0

    def __post_init__(self):
        self._extract_exception_info()
        self._extract_thread_name()

    def _extract_exception_info(self):
        """Extract exception class and message from THROWABLE or MESSAGE."""
        text = self.throwable if self.throwable and self.throwable != "-" else self.message

        # Pattern: com.some.package.SomeException: some message
        match = re.search(r'([\w.]+(?:Exception|Error))\s*:\s*(.*?)(?:\n|\t|$)', text)
        if match:
            self.exception_class = match.group(1)
            self.exception_message = match.group(2).strip()
        else:
            # Try just exception class without message
            match = re.search(r'([\w.]+(?:Exception|Error))', text)
            if match:
                self.exception_class = match.group(1)

    def _extract_thread_name(self):
        """Extract thread_name from custom fields."""
        match = re.search(r'thread_name=(\S+)', self.custom_fields)
        if match:
            self.thread_name = match.group(1)

    @property
    def short_class_name(self) -> str:
        """Get the simple class name without package."""
        if self.class_name:
            return self.class_name.rsplit('.', 1)[-1]
        return ""

    @property
    def short_exception_class(self) -> str:
        """Get the simple exception class name without package."""
        if self.exception_class:
            return self.exception_class.rsplit('.', 1)[-1]
        return ""

    def summary(self, max_message_len: int = 100) -> str:
        """One-line summary for display."""
        parts = [self.timestamp, self.level, self.short_class_name, self.method]
        if self.short_exception_class:
            parts.append(f"[{self.short_exception_class}]")
        parts.append(self.message[:max_message_len] if self.message else "")
        return " | ".join(p for p in parts if p)


# Regex to parse a log line:
# Fields 0-9 are simple space-separated tokens
# Field 10 (TIMESTAMP) is quoted: "dd-mm-yyyy HH:MM:SS:mmm"
# Field 11 (LINE_NO) is a simple token
# Field 12 (MESSAGE) is quoted: "..."
# Field 13 (THROWABLE) is either quoted "..." or a simple "-"
# Remaining fields follow
LOG_LINE_PATTERN = re.compile(
    r'^(\S+)\s+'        # 0: SERVICE_NAME
    r'(\S+)\s+'         # 1: _ZL_HOST
    r'(\S+)\s+'         # 2: ACCOUNT
    r'(\S+)\s+'         # 3: ZUID
    r'(\S+)\s+'         # 4: REQ_ID
    r'(\S+)\s+'         # 5: TICKET_DIGEST
    r'(\S+)\s+'         # 6: THREAD_ID
    r'(\S+)\s+'         # 7: CLASS_NAME
    r'(\S+)\s+'         # 8: METHOD
    r'(\S+)\s+'         # 9: LEVEL
    r'"([^"]*)"\s+'     # 10: _ZL_TIMESTAMP (quoted)
    r'(\S+)\s+'         # 11: LINE_NO
    r'"((?:[^"\\]|\\.)*)"\s+'  # 12: MESSAGE (quoted, may contain escaped quotes)
)


def _extract_quoted_field(text: str, start: int) -> tuple[str, int]:
    """
    Extract a quoted field starting at position `start`.
    Returns (field_value, position_after_closing_quote_and_space).
    Handles the case where the quoted string contains escaped quotes.
    """
    if start >= len(text) or text[start] != '"':
        return "", start

    end = start + 1
    while end < len(text):
        if text[end] == '"':
            # Check if this is the closing quote
            # Look ahead: next char should be space or end of string
            if end + 1 >= len(text) or text[end + 1] == ' ':
                return text[start + 1:end], end + 2  # skip closing quote + space
        end += 1

    # If we reach here, unclosed quote — take everything
    return text[start + 1:], len(text)


def parse_log_line(line: str, line_number: int = 0) -> Optional[LogEntry]:
    """
    Parse a single log line into a LogEntry.
    Returns None if the line is a header, continuation line, or unparseable.
    """
    # Skip header line
    if line.startswith('SERVICE_NAME'):
        return None

    # Skip continuation lines (stack trace lines starting with tab/spaces + 'at ')
    stripped = line.lstrip()
    if stripped.startswith('at ') or stripped.startswith('...') or stripped.startswith('Caused by:'):
        return None

    # Quick sanity check: a valid data line starts with a token (usually "-")
    if not line or line[0] == '\t':
        return None

    try:
        return _parse_structured_line(line, line_number)
    except Exception:
        return None


def _parse_structured_line(line: str, line_number: int) -> Optional[LogEntry]:
    """Parse a structured log line by walking through fields."""
    parts = line.split(' ')
    if len(parts) < 13:
        return None

    # First 10 fields are simple space-separated
    service_name = parts[0]
    host = parts[1]
    account = parts[2]
    zuid = parts[3]
    req_id = parts[4]
    ticket_digest = parts[5]
    thread_id = parts[6]
    class_name = parts[7]
    method = parts[8]
    level = parts[9]

    # Reconstruct the rest of the line after the 10th field
    rest = ' '.join(parts[10:])

    # Extract TIMESTAMP (quoted)
    timestamp, pos = _extract_quoted_field(rest, 0)
    if not timestamp:
        return None

    # Skip space, get LINE_NO
    remaining = rest[pos:].lstrip()
    line_no_match = re.match(r'(\S+)\s+', remaining)
    if not line_no_match:
        return None
    line_no = line_no_match.group(1)
    remaining = remaining[line_no_match.end():]

    # Extract MESSAGE (quoted)
    message = ""
    if remaining.startswith('"'):
        message, pos = _extract_quoted_field(remaining, 0)
        remaining = remaining[pos:] if pos < len(remaining) else ""
    else:
        # MESSAGE might be a simple token
        msg_match = re.match(r'(\S+)\s*', remaining)
        if msg_match:
            message = msg_match.group(1)
            remaining = remaining[msg_match.end():]

    # Extract THROWABLE (quoted or "-")
    throwable = ""
    remaining = remaining.lstrip()
    if remaining.startswith('"'):
        throwable, pos = _extract_quoted_field(remaining, 0)
        remaining = remaining[pos:] if pos < len(remaining) else ""
    else:
        throw_match = re.match(r'(\S+)\s*', remaining)
        if throw_match:
            t = throw_match.group(1)
            if t != '-':
                throwable = t
            remaining = remaining[throw_match.end():]

    # The rest contains metadata fields and custom fields
    custom_fields = remaining.strip()

    return LogEntry(
        service_name=service_name,
        host=host,
        account=account,
        zuid=zuid,
        req_id=req_id,
        ticket_digest=ticket_digest,
        thread_id=thread_id,
        class_name=class_name,
        method=method,
        level=level,
        timestamp=timestamp,
        line_no=line_no,
        message=message,
        throwable=throwable,
        custom_fields=custom_fields,
        raw_line=line,
        line_number_in_file=line_number,
    )


def parse_log_block(lines: list[str], start_line_number: int = 1) -> list[LogEntry]:
    """
    Parse multiple log lines, merging multi-line stack traces
    into their parent log entry's throwable field.
    """
    entries: list[LogEntry] = []
    current_entry: Optional[LogEntry] = None

    for i, line in enumerate(lines):
        line_num = start_line_number + i

        # Check if this is a continuation line (stack trace)
        stripped = line.lstrip()
        if stripped.startswith('at ') or stripped.startswith('...') or stripped.startswith('Caused by:'):
            if current_entry:
                # Append to current entry's throwable
                current_entry.throwable += '\n' + line
            continue

        # Try to parse as a new log entry
        entry = parse_log_line(line, line_num)
        if entry:
            if current_entry:
                # Re-extract exception info after merging stack traces
                current_entry._extract_exception_info()
                entries.append(current_entry)
            current_entry = entry
        elif current_entry and line.strip():
            # Non-parseable, non-empty line — might be part of a multi-line throwable
            current_entry.throwable += '\n' + line

    # Don't forget the last entry
    if current_entry:
        current_entry._extract_exception_info()
        entries.append(current_entry)

    return entries


if __name__ == "__main__":
    # Quick test
    import sys

    log_file = sys.argv[1] if len(sys.argv) > 1 else (
        "/Users/ram-24274/Documents/deployment/zoho-crm-909/AdventNet/Sas/logs/zoho-crm-application0.txt"
    )

    with open(log_file, 'r') as f:
        lines = f.readlines()

    entries = parse_log_block(lines)
    print(f"Parsed {len(entries)} log entries from {len(lines)} lines")
    print()

    # Show level distribution
    from collections import Counter
    level_counts = Counter(e.level for e in entries)
    print("Level distribution:")
    for level, count in level_counts.most_common():
        print(f"  {level}: {count}")

    # Show exception class distribution
    exc_counts = Counter(e.short_exception_class for e in entries if e.exception_class)
    print("\nException classes:")
    for exc, count in exc_counts.most_common(10):
        print(f"  {exc}: {count}")

    # Show a few sample entries
    print("\nSample SEVERE entries:")
    severe = [e for e in entries if e.level == 'SEVERE']
    for e in severe[:3]:
        print(f"  {e.summary()}")
