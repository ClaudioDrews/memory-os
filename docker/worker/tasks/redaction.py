"""Secret redaction shared by the conversation index and the Icarus hook.

The worker redacts a conversation before it becomes searchable context
(tasks/session_index.py). The Icarus hook reads titles and snippets straight
from state.db for the keyword layer of [sessions], so it has to apply the
same patterns or a pasted key would be injected into a later prompt through
that path. One module, one list of patterns: the two cannot drift apart.

Standard library only — it is loaded by path from the installed plugin, where
neither qdrant_client nor the worker's services package exists.
"""
import re

# Common secret formats. Conversations are indexed verbatim otherwise, and a
# pasted key must not become searchable context for every later prompt.
#
# A variable or URL parameter whose name says it holds a secret. Names match as
# whole words (my_api_key, API-KEY, senha, X-Amz-Signature), so "monkey" and
# "keystone" do not qualify.
_SECRET_NAME = (
    r"(?:[A-Za-z0-9]+[_\-])*"
    r"(?:api[_\-]?key|token|secret|password|passwd|pwd|senha|chave|key|signature)[0-9]*"
    r"(?:[_\-][A-Za-z0-9]+)*"
)
# A PEM body line: base64, an encryption header, or blank. Anything else (prose)
# ends the block, so a BEGIN without its END cannot swallow the rest of the
# conversation the way a ".*?" with re.S did.
_PEM_LINE = r"(?:[A-Za-z0-9+/=]{4,}|Proc-Type:[^\r\n]*|DEK-Info:[^\r\n]*|)"
_PEM = (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"(?:(?:\r?\n" + _PEM_LINE + r"){0,200}?\r?\n-----END [A-Z ]*PRIVATE KEY-----"
    r"|(?:\r?\n" + _PEM_LINE + r"){0,200})"
)
# A standalone 40-character AWS secret access key: exactly 40 base64 characters
# with all three classes (a 40-character git SHA is lowercase hex and stays).
_AWS_SECRET = (
    r"(?<![A-Za-z0-9/+=])(?=[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=]))"
    r"(?=[A-Za-z0-9/+=]*[A-Z])(?=[A-Za-z0-9/+=]*[a-z])(?=[A-Za-z0-9/+=]*[0-9])"
    r"[A-Za-z0-9/+=]{40}"
)

# (pattern, replacement); \1 keeps the variable or parameter name.
_SECRET_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"), "[REDACTED]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{20,}"), "[REDACTED]"),
    (re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"), "[REDACTED]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_=\-]{8,}\.[A-Za-z0-9_=\-]{8,}\.[A-Za-z0-9_=\-]{8,}"), "[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{16,}"), "[REDACTED]"),
    (re.compile(_PEM), "[REDACTED]"),
    (re.compile(r"(?i)\b(" + _SECRET_NAME + r")\s*[=:]\s*(?:(['\"])(?:(?!\2).)+\2|[^\s'\"]{4,})"), r"\1=[REDACTED]"),
    (re.compile(_AWS_SECRET), "[REDACTED]"),
]


def redact(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text
