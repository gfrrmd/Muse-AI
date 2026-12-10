"""Small redaction helpers. Secrets must never reach ordinary logs."""
import re

_PATTERNS = [
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"), "[REDACTED_BOT_TOKEN]"),
    (re.compile(r"(?i)\b(api_hash|session_string|bot_token|password)\s*[:=]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "[REDACTED_LONG_HEX]"),
]


def redact(value):
    """Return a log-safe string with common credential shapes removed."""
    text = str(value)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
