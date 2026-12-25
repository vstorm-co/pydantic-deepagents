"""Opt-in client and pydantic-ai toolset for the local Claude-Mem worker (``:37777``).

This integration is strictly opt-in: importing it makes no network calls and
does not alter ``create_deep_agent`` defaults. All requests enforce loopback-only
validation (unless ``allow_remote=True``), disable redirects/env-proxies/``.netrc``,
cap response sizes, degrade gracefully when offline, isolate reads and writes by
project, and redact ``<private>`` tags and credentials before ``save_memory``.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

__all__ = [
    "CLAUDE_MEM_USER_AGENT",
    "DEFAULT_CLAUDE_MEM_WORKER_URL",
    "MAX_RESPONSE_BYTES",
    "ClaudeMemClient",
    "ClaudeMemConfig",
    "create_claude_mem_toolset",
    "extract_timeline_observation_ids",
    "redact_memory_payload",
    "redact_private_tags",
    "redact_secrets",
    "resolve_project_id",
    "validate_worker_url",
]

DEFAULT_CLAUDE_MEM_WORKER_URL = "http://127.0.0.1:37777"
CLAUDE_MEM_USER_AGENT = "claude-mem-pydantic-deepagents/0.1.0"
MAX_RESPONSE_BYTES = 1_048_576  # 1 MiB

_FORBIDDEN_CONTROL_CHARS = ("\r", "\n", "\x00")

# Linear-time regexes bounded with [^<>]* for safe <private> tag scrubbing.
_INNER_PRIVATE_RE = re.compile(
    r"<private(?:\s[^<>]*)?>(?:(?!<private(?:\s[^<>]*)?>).)*?</private(?:\s[^<>]*)?>",
    re.IGNORECASE | re.DOTALL,
)
_STRAY_CLOSE_PRIVATE_RE = re.compile(r"</private(?:\s[^<>]*)?>", re.IGNORECASE)
_UNCLOSED_PRIVATE_RE = re.compile(
    r"<private(?:\s[\s\S]*|>[\s\S]*|$)",
    re.IGNORECASE,
)

# Secret redaction patterns using non-alphanumeric boundaries so Markdown
# wrappers like `_sk-..._` are matched reliably.
_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|[\s\S]*)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(
    r"(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:"
    r"github_pat_[A-Za-z0-9_]{10,}"
    r"|gh[pousr]_[A-Za-z0-9_]{6,}"
    r"|sk-[A-Za-z0-9_-]{6,}"
    r"|AIza[A-Za-z0-9_-]{10,}"
    r"|AKIA[A-Z0-9]{8,}"
    r"|xox[bpas]-[A-Za-z0-9-]{6,}"
    r")"
    r"(?![A-Za-z0-9])",
)

_USER_PROMPT_HEADING_RE = re.compile(
    r"(?im)^[^\S\r\n]*#*\s*User\s+Prompt\s*#\d+.*$",
)
_USER_PROMPT_INLINE_RE = re.compile(r"(?i)\bUser\s+Prompt\s*#\d+")
_OBS_HASH_ID_RE = re.compile(r"(?<![A-Za-z0-9])#(\d+)(?![A-Za-z0-9])")


def _validate_header_safe(value: str, *, field_name: str) -> str:
    """Reject CR, LF, or NUL bytes in header/query values."""
    if any(ch in value for ch in _FORBIDDEN_CONTROL_CHARS):
        raise ValueError(f"{field_name} must not contain CR, LF, or NUL characters")
    return value


def _is_loopback_host(hostname: str) -> bool:
    """Return True if *hostname* is ``localhost`` or a loopback IP address."""
    if hostname.lower() == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return (
        isinstance(addr, ipaddress.IPv6Address)
        and addr.ipv4_mapped is not None
        and addr.ipv4_mapped.is_loopback
    )


def validate_worker_url(url: str, *, allow_remote: bool = False) -> str:
    """Validate and normalize the Claude-Mem worker URL.

    Allows only ``http``/``https`` URLs without embedded credentials, and
    enforces loopback hosts (``127.0.0.1``, ``localhost``, ``::1``, etc.)
    unless ``allow_remote=True`` is explicitly set.
    """
    cleaned = _validate_header_safe(url.strip(), field_name="worker_url")
    if not cleaned:
        raise ValueError("worker_url must not be empty")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"worker_url scheme must be http or https, got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("worker_url must not contain embedded credentials")
    if not parsed.hostname:
        raise ValueError("worker_url must include a hostname")
    if not allow_remote and not _is_loopback_host(parsed.hostname):
        raise ValueError(
            f"worker_url host {parsed.hostname!r} is not loopback "
            "(set allow_remote=True to allow non-loopback hosts)"
        )
    normalized_path = parsed.path.rstrip("/")
    return f"{scheme}://{parsed.netloc}{normalized_path}"


def resolve_project_id(
    project: str | None = None,
    *,
    workspace_dir: str | Path | None = None,
) -> str:
    """Resolve and validate a fail-closed project identifier.

    When ``project`` is provided it must be non-empty and free of control
    characters. Otherwise, when ``workspace_dir`` is provided, it produces
    ``<basename>-<sha256_8>`` from the resolved path to avoid basename
    collisions. Raises ``ValueError`` if neither produces a valid project.
    """
    if project is not None:
        _validate_header_safe(project, field_name="project")
        stripped = project.strip()
        if not stripped:
            raise ValueError("project must not be empty or whitespace-only")
        return stripped
    if workspace_dir is not None:
        resolved = Path(workspace_dir).resolve()
        digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", resolved.name).strip("-") or "workspace"
        return f"{safe_name}-{digest}"
    raise ValueError("project is required (provide a non-empty project or workspace_dir)")


def redact_private_tags(text: str) -> str:
    """Strip ``<private>...</private>``, stray closers, and unclosed openers.

    Runs to a fixed point (case-insensitive, innermost-first), normalizing stray
    ``</private>`` tags inside the loop before stripping unclosed ``<private``
    tags to EOF so split/reconstructed openers cannot leak.
    """
    current = text
    while True:
        updated = _INNER_PRIVATE_RE.sub("", current)
        if updated != current:
            current = updated
            continue
        updated = _STRAY_CLOSE_PRIVATE_RE.sub("", current)
        if updated != current:
            current = updated
            continue
        break
    return _UNCLOSED_PRIVATE_RE.sub("", current)


def redact_secrets(text: str) -> str:
    """Scrub private tags, Bearer tokens, API keys, and PEM keys from text."""
    scrubbed = redact_private_tags(text)
    scrubbed = _PEM_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", scrubbed)
    scrubbed = _BEARER_RE.sub("Bearer [REDACTED]", scrubbed)
    return _API_KEY_RE.sub("[REDACTED]", scrubbed)


def _redact_value(value: Any) -> Any:
    """Recursively redact strings inside dicts (keys and values) and sequences."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {
            (redact_secrets(k) if isinstance(k, str) else k): _redact_value(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return value


def redact_memory_payload(
    text: str,
    *,
    title: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Redact ``<private>`` tags and secrets across ``text``, ``title``, and ``metadata``."""
    redacted_text = redact_secrets(text)
    redacted_title = redact_secrets(title) if title is not None else None
    redacted_metadata = _redact_value(metadata) if metadata is not None else None
    return redacted_text, redacted_title, redacted_metadata


def _extract_ids_from_text(text: str) -> list[int]:
    """Extract observation IDs from timeline text while ignoring ``User Prompt #N``."""
    cleaned = _USER_PROMPT_HEADING_RE.sub("", text)
    cleaned = _USER_PROMPT_INLINE_RE.sub("", cleaned)
    return [int(match) for match in _OBS_HASH_ID_RE.findall(cleaned)]


def _collect_structured_ids(items: Any) -> list[int]:
    """Collect integer observation IDs from structured timeline entry lists."""
    ids: list[int] = []
    if not isinstance(items, list):
        return ids
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type", "")).lower()
        if item_type in ("user_prompt", "prompt"):
            continue
        raw_id = item.get("id")
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            ids.append(raw_id)
        elif isinstance(raw_id, str) and raw_id.isdigit():
            ids.append(int(raw_id))
    return ids


def extract_timeline_observation_ids(
    payload: dict[str, Any],
    *,
    project: str | None = None,
) -> list[int]:
    """Extract observation IDs from a ``/api/timeline`` response.

    Returns ``[]`` whenever ``payload.get("isError") is True`` (never parsing
    missing anchor IDs from error text) and ignores ``User Prompt #<n>`` headings.
    When ``project`` is provided, structured items from other projects are excluded.
    """
    if payload.get("isError") is True:
        return []

    seen: set[int] = set()
    ordered: list[int] = []

    def _add(obs_id: int) -> None:
        if obs_id not in seen:
            seen.add(obs_id)
            ordered.append(obs_id)

    for key in ("observations", "items", "entries"):
        raw_items = payload.get(key)
        items = _filter_items_by_project(raw_items, project) if project is not None else raw_items
        for obs_id in _collect_structured_ids(items):
            _add(obs_id)

    content = payload.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                for obs_id in _extract_ids_from_text(block["text"]):
                    _add(obs_id)
    if isinstance(payload.get("text"), str):
        for obs_id in _extract_ids_from_text(payload["text"]):
            _add(obs_id)
    return ordered


def _filter_items_by_project(items: Any, project: str) -> list[dict[str, Any]]:
    """Defensively filter dict items by matching ``project`` when present."""
    if not isinstance(items, list):
        return []
    filtered: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_project = item.get("project")
        if item_project in (None, "", project):
            filtered.append(item)
    return filtered


def _parse_content_length(headers: Any) -> int | None:
    """Parse a non-negative Content-Length header value when present."""
    raw_len = headers.get("Content-Length") if headers is not None else None
    if isinstance(raw_len, str) and raw_len.strip().isdigit():
        return int(raw_len.strip())
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic HTTP redirects so 3xx responses fail closed."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


@dataclass
class ClaudeMemConfig:
    """Configuration for the opt-in Claude-Mem ``:37777`` worker client."""

    project: str | None = None
    workspace_dir: str | Path | None = None
    worker_url: str = DEFAULT_CLAUDE_MEM_WORKER_URL
    token: str | None = None
    allow_remote: bool = False
    allow_save: bool = False
    timeout: float = 5.0
    max_response_bytes: int = MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        self.project = resolve_project_id(self.project, workspace_dir=self.workspace_dir)
        self.worker_url = validate_worker_url(self.worker_url, allow_remote=self.allow_remote)
        if self.token is not None:
            _validate_header_safe(self.token, field_name="token")
        if self.timeout <= 0:
            raise ValueError("timeout must be positive")
        if self.max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")

    @property
    def resolved_project(self) -> str:
        """Return the validated non-empty project identifier."""
        return resolve_project_id(self.project, workspace_dir=self.workspace_dir)


class ClaudeMemClient:
    """Stdlib HTTP client for the Claude-Mem ``:37777`` worker API."""

    def __init__(self, config: ClaudeMemConfig) -> None:
        self.config = config
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _build_headers(self, *, include_auth: bool, has_body: bool) -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": CLAUDE_MEM_USER_AGENT,
            "Accept": "application/json",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        if include_auth and self.config.token:
            token = _validate_header_safe(self.config.token, field_name="token")
            headers["X-Claude-Mem-Token"] = token
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        include_auth: bool = True,
    ) -> dict[str, Any]:
        base_url = validate_worker_url(
            self.config.worker_url,
            allow_remote=self.config.allow_remote,
        )
        full_url = f"{base_url}{path}"
        if params:
            full_url = f"{full_url}?{urllib.parse.urlencode(params)}"

        body_bytes = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._build_headers(
            include_auth=include_auth,
            has_body=body_bytes is not None,
        )
        req = urllib.request.Request(
            full_url,
            data=body_bytes,
            headers=headers,
            method=method,
        )

        status: int | None = None
        expected_length: int | None = None
        try:
            with self._opener.open(req, timeout=self.config.timeout) as resp:  # nosec B310 - scheme/host validated by validate_worker_url
                status = getattr(resp, "status", None)
                expected_length = _parse_content_length(getattr(resp, "headers", None))
                raw = resp.read(self.config.max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            err_status = exc.code
            err_reason = str(exc.reason)
            exc.close()
            return {
                "ok": False,
                "offline": False,
                "status": err_status,
                "error": f"HTTP {err_status}: {err_reason}",
            }
        except http.client.IncompleteRead:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": "Incomplete HTTP response from worker",
            }
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return {
                "ok": False,
                "offline": True,
                "status": None,
                "error": str(exc),
            }

        if len(raw) > self.config.max_response_bytes:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": f"Response exceeded max_response_bytes ({self.config.max_response_bytes})",
            }

        if expected_length is not None and len(raw) < expected_length:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": (
                    f"Incomplete HTTP response from worker "
                    f"(expected {expected_length} bytes, got {len(raw)})"
                ),
            }

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "offline": False,
                "status": status,
                "error": f"Invalid JSON response: {exc}",
            }

        return {
            "ok": True,
            "offline": False,
            "status": status,
            "data": parsed,
        }

    def health(self) -> dict[str, Any]:
        """Check ``GET /api/health`` without sending any auth headers."""
        res = self._request_json("GET", "/api/health", include_auth=False)
        if not res["ok"]:
            return {
                "ok": False,
                "offline": res["offline"],
                "status": res["status"],
                "error": res["error"],
            }
        return {
            "ok": True,
            "offline": False,
            "status": res["status"],
            "health": res["data"],
        }

    def search(
        self,
        query: str = "",
        *,
        obs_type: str | None = None,
        result_type: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> dict[str, Any]:
        """Query ``GET /api/search?format=json`` with project isolation."""
        project = self.config.resolved_project
        params: dict[str, str] = {"format": "json", "project": project}
        if query:
            params["query"] = query
        if obs_type:
            params["obs_type"] = obs_type
        if result_type:
            params["type"] = result_type
        if limit is not None:
            params["limit"] = str(limit)
        if offset is not None:
            params["offset"] = str(offset)

        res = self._request_json("GET", "/api/search", params=params)
        if not res["ok"]:
            return {
                "ok": False,
                "offline": res["offline"],
                "project": project,
                "observations": [],
                "sessions": [],
                "prompts": [],
                "error": res["error"],
            }

        data = res["data"]
        if isinstance(data, list):
            observations = _filter_items_by_project(data, project)
            sessions: list[dict[str, Any]] = []
            prompts: list[dict[str, Any]] = []
        elif isinstance(data, dict):
            obs_source = data.get("observations")
            if obs_source is None:
                obs_source = data.get("results")
            observations = _filter_items_by_project(obs_source, project)
            sessions = _filter_items_by_project(data.get("sessions"), project)
            prompts = _filter_items_by_project(data.get("prompts"), project)
        else:
            observations, sessions, prompts = [], [], []

        return {
            "ok": True,
            "offline": False,
            "project": project,
            "observations": observations,
            "sessions": sessions,
            "prompts": prompts,
        }

    def semantic_search(
        self,
        query: str,
        *,
        obs_type: str | None = None,
        result_type: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Run ``POST /api/context/semantic`` when ``len(query.strip()) >= 3``.

        Shorter non-empty queries fall back cleanly to :meth:`search`; empty
        queries return an empty result without hitting the worker.
        """
        project = self.config.resolved_project
        stripped = query.strip()
        if not stripped:
            return {
                "ok": True,
                "offline": False,
                "project": project,
                "observations": [],
                "fallback": "empty",
            }
        if len(stripped) < 3:
            fallback = self.search(
                query=stripped,
                obs_type=obs_type,
                result_type=result_type,
                limit=limit,
            )
            fallback["fallback"] = "search"
            return fallback

        payload: dict[str, Any] = {"query": stripped, "project": project}
        if obs_type:
            payload["obs_type"] = obs_type
        if result_type:
            payload["type"] = result_type
        if limit is not None:
            payload["limit"] = limit

        res = self._request_json("POST", "/api/context/semantic", body=payload)
        if not res["ok"]:
            return {
                "ok": False,
                "offline": res["offline"],
                "project": project,
                "observations": [],
                "error": res["error"],
            }

        data = res["data"]
        if isinstance(data, list):
            observations = _filter_items_by_project(data, project)
        elif isinstance(data, dict):
            obs_source = data.get("observations")
            if obs_source is None:
                obs_source = data.get("results")
            observations = _filter_items_by_project(obs_source, project)
        else:
            observations = []

        return {
            "ok": True,
            "offline": False,
            "project": project,
            "observations": observations,
        }

    def timeline(
        self,
        *,
        anchor: int | str | None = None,
        query: str | None = None,
        depth_before: int = 5,
        depth_after: int = 5,
    ) -> dict[str, Any]:
        """Fetch ``GET /api/timeline`` requiring ``anchor`` XOR ``query``."""
        project = self.config.resolved_project
        has_anchor = anchor is not None and str(anchor).strip() != ""
        has_query = query is not None and query.strip() != ""
        if has_anchor == has_query:
            raise ValueError("timeline requires exactly one of 'anchor' or 'query'")

        params: dict[str, str] = {
            "project": project,
            "depth_before": str(depth_before),
            "depth_after": str(depth_after),
        }
        if has_anchor:
            params["anchor"] = str(anchor).strip()
        else:
            params["query"] = str(query).strip()

        res = self._request_json("GET", "/api/timeline", params=params)
        if not res["ok"]:
            return {
                "ok": False,
                "offline": res["offline"],
                "project": project,
                "observation_ids": [],
                "observations": [],
                "error": res["error"],
            }

        data = res["data"]
        if not isinstance(data, dict):
            return {
                "ok": False,
                "offline": False,
                "project": project,
                "observation_ids": [],
                "observations": [],
                "error": "Unexpected non-object timeline response",
            }
        if data.get("isError") is True:
            return {
                "ok": False,
                "offline": False,
                "project": project,
                "observation_ids": [],
                "observations": [],
                "error": "Worker reported timeline error",
            }

        obs_ids = extract_timeline_observation_ids(data, project=project)
        observations = _filter_items_by_project(
            data.get("observations") or data.get("items") or data.get("entries"),
            project,
        )
        return {
            "ok": True,
            "offline": False,
            "project": project,
            "observation_ids": obs_ids,
            "observations": observations,
        }

    def get_observations(self, ids: Sequence[int | str]) -> dict[str, Any]:
        """Fetch full observations via ``POST /api/observations/batch``.

        Always sends ``"countAccess": False`` and supports both raw JSON list
        ``[...]`` and ``{"observations": [...]}`` response shapes.
        """
        project = self.config.resolved_project
        id_list = list(ids)
        if not id_list:
            return {
                "ok": True,
                "offline": False,
                "project": project,
                "observations": [],
            }

        res = self._request_json(
            "POST",
            "/api/observations/batch",
            body={"ids": id_list, "countAccess": False, "project": project},
        )
        if not res["ok"]:
            return {
                "ok": False,
                "offline": res["offline"],
                "project": project,
                "observations": [],
                "error": res["error"],
            }

        data = res["data"]
        if isinstance(data, list):
            observations = _filter_items_by_project(data, project)
        elif isinstance(data, dict):
            observations = _filter_items_by_project(data.get("observations"), project)
        else:
            observations = []

        return {
            "ok": True,
            "offline": False,
            "project": project,
            "observations": observations,
        }

    def save_memory(
        self,
        text: str,
        *,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        allow_save: bool | None = None,
    ) -> dict[str, Any]:
        """Save an observation via ``POST /api/memory/save`` (opt-in only).

        Disabled by default (``allow_save=False``). When enabled, scrubs
        ``<private>`` tags and secrets recursively across ``text``, ``title``,
        and ``metadata`` before sending, and skips the network call if the
        redacted ``text`` is empty/whitespace.
        """
        project = self.config.resolved_project
        effective_allow = self.config.allow_save if allow_save is None else allow_save
        if not effective_allow:
            return {
                "ok": False,
                "saved": False,
                "skipped": True,
                "offline": False,
                "project": project,
                "reason": "save_disabled",
            }

        redacted_text, redacted_title, redacted_metadata = redact_memory_payload(
            text,
            title=title,
            metadata=metadata,
        )
        if not redacted_text.strip():
            return {
                "ok": True,
                "saved": False,
                "skipped": True,
                "offline": False,
                "project": project,
                "reason": "empty_after_redaction",
            }

        payload: dict[str, Any] = {"text": redacted_text, "project": project}
        if redacted_title is not None:
            payload["title"] = redacted_title
        if redacted_metadata is not None:
            payload["metadata"] = redacted_metadata

        res = self._request_json("POST", "/api/memory/save", body=payload)
        if not res["ok"]:
            return {
                "ok": False,
                "saved": False,
                "skipped": False,
                "offline": res["offline"],
                "project": project,
                "error": res["error"],
            }

        data = res["data"]
        if isinstance(data, dict) and (data.get("success") is False or data.get("saved") is False):
            return {
                "ok": False,
                "saved": False,
                "skipped": False,
                "offline": False,
                "project": project,
                "error": str(data.get("error") or "Worker refused memory save"),
                "response": data,
            }

        return {
            "ok": True,
            "saved": True,
            "skipped": False,
            "offline": False,
            "project": project,
            "response": data,
        }


def create_claude_mem_toolset(config: ClaudeMemConfig) -> FunctionToolset[Any]:
    """Create an opt-in ``FunctionToolset`` backed by :class:`ClaudeMemClient`.

    Exposes progressive disclosure tools (``claude_mem_health``,
    ``claude_mem_search``, ``claude_mem_semantic_search``,
    ``claude_mem_timeline``, ``claude_mem_get_observations``). Registers
    ``claude_mem_save_memory`` only when ``config.allow_save`` is ``True``.
    """
    client = ClaudeMemClient(config)
    toolset: FunctionToolset[Any] = FunctionToolset(id="claude-mem")

    @toolset.tool
    async def claude_mem_health(_ctx: RunContext[Any]) -> str:
        """Check whether the local Claude-Mem worker is reachable."""
        result = await asyncio.to_thread(client.health)
        return json.dumps(result)

    @toolset.tool
    async def claude_mem_search(
        _ctx: RunContext[Any],
        query: str = "",
        obs_type: str | None = None,
        result_type: str | None = None,
        limit: int = 10,
    ) -> str:
        """Search the Claude-Mem index for compact observation summaries."""
        result = await asyncio.to_thread(
            client.search,
            query,
            obs_type=obs_type,
            result_type=result_type,
            limit=limit,
        )
        return json.dumps(result)

    @toolset.tool
    async def claude_mem_semantic_search(
        _ctx: RunContext[Any],
        query: str,
        obs_type: str | None = None,
        result_type: str | None = None,
        limit: int = 10,
    ) -> str:
        """Run semantic context recall (falls back to keyword search for <3 chars)."""
        result = await asyncio.to_thread(
            client.semantic_search,
            query,
            obs_type=obs_type,
            result_type=result_type,
            limit=limit,
        )
        return json.dumps(result)

    @toolset.tool
    async def claude_mem_timeline(
        _ctx: RunContext[Any],
        anchor: int | None = None,
        query: str | None = None,
        depth_before: int = 5,
        depth_after: int = 5,
    ) -> str:
        """Fetch chronological timeline context around an anchor ID or query."""
        try:
            result = await asyncio.to_thread(
                client.timeline,
                anchor=anchor,
                query=query,
                depth_before=depth_before,
                depth_after=depth_after,
            )
        except ValueError as exc:
            result = {
                "ok": False,
                "offline": False,
                "project": config.resolved_project,
                "observation_ids": [],
                "observations": [],
                "error": str(exc),
            }
        return json.dumps(result)

    @toolset.tool
    async def claude_mem_get_observations(_ctx: RunContext[Any], ids: list[int]) -> str:
        """Fetch full observation records by ID (with countAccess=False)."""
        result = await asyncio.to_thread(client.get_observations, ids)
        return json.dumps(result)

    if config.allow_save:

        @toolset.tool
        async def claude_mem_save_memory(
            _ctx: RunContext[Any],
            text: str,
            title: str | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> str:
            """Save an explicit note to Claude-Mem after redacting private tags and secrets."""
            result = await asyncio.to_thread(
                client.save_memory,
                text,
                title=title,
                metadata=metadata,
            )
            return json.dumps(result)

    return toolset
