"""Hardened 3-stage ordered, idempotent secret redactor with ReDoS chunking and allowlists."""

import base64
import math
import re

_CHUNK_LIMIT = 65536  # 64 KB ReDoS guard for non-PEM regexes

# Allowlists (never redact)
_PLACEHOLDER_RE = re.compile(r"\A\[REDACTED:[A-Z0-9_]+\]\Z")
_UUID_RE = re.compile(r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
_GIT_SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z|\A[0-9a-fA-F]{64}\Z")
_SRI_HASH_RE = re.compile(r"\Asha(?:256|384|512)-[A-Za-z0-9+/=]{32,}\Z")

# Stage 1: Multiline PEMs (full & truncated, including JSON-escaped \n PEMs)
_PEM_FULL_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_PEM_ESCAPED_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:\\n|[A-Za-z0-9+/=\s])*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PEM_TRUNCATED_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:\\n|[\r\n])[A-Za-z0-9+/=\\n\r\n]{16,}"
)

# Stage 1: URI-embedded credentials (preserve scheme and host)
_URI_CRED_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+\-.]{1,15}://)([^\s/@:]{1,128}):([^\s/@]{1,256})@([A-Za-z0-9.\-:\[\]]+)"
)

# Stage 1: Auth & Cookie headers
_AUTH_HEADER_RE = re.compile(
    r"(?im)^((?:Proxy-)?Authorization\s*:\s*(?:Bearer|Basic|Token|ApiKey)\s+)([^\r\n]+)$"
)
_INLINE_BEARER_RE = re.compile(
    r"(?i)\b((?:Proxy-)?Authorization\s*:\s*(?:Bearer|Basic|Token)\s+|Bearer\s+)([A-Za-z0-9_\-\.=+/]{16,})"
)
_COOKIE_HEADER_RE = re.compile(
    r"(?im)^((?:Set-)?Cookie\s*:\s*)([^\r\n]+)$"
)

# Stage 1: Zero-FP provider prefixes & 3-part JWTs
_PROVIDER_PATTERNS = [
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED:ANTHROPIC_KEY]"),
    (re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}\b"), "[REDACTED:OPENAI_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), "[REDACTED:GOOGLE_KEY]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:AWS_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"), "[REDACTED:GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"), "[REDACTED:GITHUB_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"), "[REDACTED:SLACK_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"), "[REDACTED:JWT]"),
]

# Stage 2: Contextual KV assignments
_KV_SECRET_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY|PASSWORD|PASSWD|CLIENT_SECRET)\s*[=:]\s*['\"]?)"
    r"(?!\[REDACTED:)([^\s'\"`,;]{12,})(['\"]?)"
)

# Stage 2: Selective Base64 decode candidates (>= 24 chars)
_B64_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9+/]{24,}={0,2}\b")
_DECODED_SECRET_RE = re.compile(
    r"(?:sk-(?:proj-|ant-)|ghp_|github_pat_|AKIA[0-9A-Z]{16}|AIza|xox[baprs]-|-----BEGIN |^[^:\s]{2,32}:[^:\s]{6,64}$)"
)

# Stage 3: Gated entropy
_SENSITIVE_KW_RE = re.compile(
    r"(?i)\b(?:secret|token|apikey|api_key|password|passwd|credential|auth|bearer|private|key)\b"
)
_ENTROPY_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9_\-+/=]{24,}\b")
_HEX_RE = re.compile(r"\A[0-9a-fA-F]+\Z")


def shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    freq = {}
    for ch in s:
        freq[ch] = freq.get(ch, 0) + 1
    length = len(s)
    return -sum((c / length) * math.log2(c / length) for c in freq.values())


def _is_allowlisted(token: str) -> bool:
    if (
        _PLACEHOLDER_RE.fullmatch(token)
        or _UUID_RE.fullmatch(token)
        or _GIT_SHA_RE.fullmatch(token)
        or _SRI_HASH_RE.fullmatch(token)
    ):
        return True
    return False


def _stage1_pem(text: str) -> str:
    text = _PEM_FULL_RE.sub("[REDACTED:PRIVATE_KEY]", text)
    text = _PEM_ESCAPED_RE.sub("[REDACTED:PRIVATE_KEY]", text)
    text = _PEM_TRUNCATED_RE.sub("[REDACTED:PRIVATE_KEY]", text)
    return text


def _stage1_non_pem(chunk: str) -> str:
    chunk = _URI_CRED_RE.sub(r"\1[REDACTED:URI_CRED]@\4", chunk)
    chunk = _AUTH_HEADER_RE.sub(r"\1[REDACTED:AUTH_HEADER]", chunk)
    chunk = _COOKIE_HEADER_RE.sub(r"\1[REDACTED:COOKIE]", chunk)
    chunk = _INLINE_BEARER_RE.sub(
        lambda m: m.group(0) if m.group(2).startswith("[REDACTED:") else f"{m.group(1)}[REDACTED:AUTH_HEADER]",
        chunk,
    )
    for pat, repl in _PROVIDER_PATTERNS:
        chunk = pat.sub(repl, chunk)
    return chunk


def _check_b64_secret(match):
    tok = match.group(0)
    if _is_allowlisted(tok):
        return tok
    padded = tok + ("=" * ((4 - len(tok) % 4) % 4))
    try:
        decoded = base64.b64decode(padded, validate=True).decode("utf-8", errors="strict")
    except Exception:
        return tok
    if _DECODED_SECRET_RE.search(decoded):
        return "[REDACTED:B64_SECRET]"
    return tok


def _stage2_contextual(chunk: str) -> str:
    chunk = _KV_SECRET_RE.sub(r"\1[REDACTED:SECRET_KV]\3", chunk)
    chunk = _B64_CANDIDATE_RE.sub(_check_b64_secret, chunk)
    return chunk


def _stage3_gated_entropy(chunk: str) -> str:
    def _repl(match):
        tok = match.group(0)
        if _is_allowlisted(tok):
            return tok
        start = max(0, match.start() - 64)
        end = min(len(chunk), match.end() + 64)
        window = chunk[start:end]
        if not _SENSITIVE_KW_RE.search(window):
            return tok
        ent = shannon_entropy(tok)
        if _HEX_RE.fullmatch(tok):
            if ent >= 3.2:
                return "[REDACTED:HIGH_ENTROPY_HEX]"
        elif ent >= 4.5:
            return "[REDACTED:HIGH_ENTROPY]"
        return tok

    return _ENTROPY_CANDIDATE_RE.sub(_repl, chunk)


def _process_chunked(text: str) -> str:
    if len(text) <= _CHUNK_LIMIT:
        out = _stage1_non_pem(text)
        out = _stage2_contextual(out)
        out = _stage3_gated_entropy(out)
        return out
    parts = []
    for i in range(0, len(text), _CHUNK_LIMIT):
        chunk = text[i : i + _CHUNK_LIMIT]
        chunk = _stage1_non_pem(chunk)
        chunk = _stage2_contextual(chunk)
        chunk = _stage3_gated_entropy(chunk)
        parts.append(chunk)
    return "".join(parts)


def redact_secrets(text: str) -> str:
    """
    3-stage ordered, idempotent secret redactor:
    Stage 1: PEMs, URI creds, Auth/Cookie headers, zero-FP provider prefixes & JWTs.
    Stage 2: Contextual KV assignments & selective Base64 secret decoding.
    Stage 3: Keyword-gated entropy with SHA/UUID/SRI allowlist and 64KB chunking.
    """
    if not text:
        return ""
    out = _stage1_pem(text)
    out = _process_chunked(out)
    return out


redact_text = redact_secrets
