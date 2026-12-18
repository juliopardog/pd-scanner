"""Credential detection shared by portal validation and audit logging."""
import re
from urllib.parse import parse_qsl, unquote

FORBIDDEN = re.compile(
    r"password|passwd|pwd|secret|token|api[ _-]?key|credential|private[ _-]?key|"
    r"ssn|access[ _-]?key|auth[ _-]?key|passphrase|(?<![a-z])pin|cvv", re.I)
SENSITIVE = re.compile(
    rf"(?:{FORBIDDEN.pattern})\b[\s\"']*[:=]|\bbearer\s+\S+|-----BEGIN .*PRIVATE KEY|"
    rf"\b(?:{FORBIDDEN.pattern})\s+(?:is\s+|[0-9]{{3,}})|"
    r"\b\d{3}-\d{2}-\d{4}\b|\b(?:AKIA[A-Z0-9]{16}|gh[pousr]_\w{20,}|sk-[\w-]{20,})|"
    r"\beyJ[\w-]+\.[\w-]+\.[\w-]+|//[^/\s?#]*@", re.I)


def has_secret_params(value: str) -> bool:
    # Also handle fragment routes and URLs embedded in free text.
    for section in re.split(r"[?#]", value)[1:]:
        for key, _ in parse_qsl(section, keep_blank_values=True):
            if FORBIDDEN.search(key) or key.strip().lower() in {"sig", "signature", "x-amz-signature"}:
                return True
    return False


def contains_secret(value: str) -> bool:
    decoded = unquote(value)
    return bool(SENSITIVE.search(decoded) or has_secret_params(value)
                or (decoded != value and has_secret_params(decoded)))
