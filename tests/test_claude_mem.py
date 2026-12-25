"""Tests for opt-in Claude-Mem integration (builtins, :37777 client, toolset)."""

from __future__ import annotations

import http.client
import http.server
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic_ai.models.test import TestModel

from pydantic_deep import DeepAgentDeps, MCPRegistry, builtin_mcp_servers, create_deep_agent
from pydantic_deep.mcp import (
    CLAUDE_MEM_USER_AGENT,
    DEFAULT_CLAUDE_MEM_WORKER_URL,
    ClaudeMemClient,
    ClaudeMemConfig,
    create_claude_mem_toolset,
    extract_timeline_observation_ids,
    redact_memory_payload,
    redact_private_tags,
    redact_secrets,
    resolve_project_id,
    validate_worker_url,
)
from tests.workspaces import Document, as_workspace, run_context


class _RecordedRequest:
    def __init__(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body


class _MockWorkerServer:
    """Thread-safe loopback HTTP server for testing the Claude-Mem :37777 contract."""

    def __init__(self) -> None:
        self.requests: list[_RecordedRequest] = []
        self.routes: dict[tuple[str, str], tuple[int, dict[str, str], bytes]] = {}
        server_ref = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                header_map = {k.lower(): v for k, v in self.headers.items()}
                server_ref.requests.append(
                    _RecordedRequest(
                        method=method,
                        path=self.path,
                        headers=header_map,
                        body=raw_body,
                    )
                )
                base_path = self.path.split("?", 1)[0]
                key = (method, base_path)
                if key not in server_ref.routes:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"not found"}')
                    return

                status, resp_headers, payload = server_ref.routes[key]
                self.send_response(status)
                for hk, hv in resp_headers.items():
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2]
        host_str = host.decode() if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{port}"

    def set_json(
        self,
        method: str,
        path: str,
        payload: Any,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload).encode("utf-8")
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        self.routes[(method, path)] = (status, hdrs, raw)

    def set_raw(
        self,
        method: str,
        path: str,
        payload: bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.routes[(method, path)] = (status, headers or {}, payload)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)


@pytest.fixture
def mock_worker() -> Iterator[_MockWorkerServer]:
    srv = _MockWorkerServer()
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


# ── built-in MCP templates ───────────────────────────────────────────────


def test_claude_mem_builtins_opt_in_and_pinned() -> None:
    servers = builtin_mcp_servers()
    by_name = {s.name: s for s in servers}

    hosted = by_name["claude-mem"]
    assert hosted.enabled is False
    assert hosted.builtin is True
    assert hosted.transport == "http"
    assert hosted.url == "https://cmem.ai/api/mcp"
    assert hosted.auth is not None
    assert hosted.auth.kind == "oauth"
    assert hosted.requires_auth is False

    local = by_name["claude-mem-local"]
    assert local.enabled is False
    assert local.builtin is True
    assert local.transport == "stdio"
    assert local.command == "npx"
    assert local.args == ["-y", "claude-mem@17.18.1", "mcp"]
    assert local.requires_auth is False

    registry = MCPRegistry(servers, resolver=lambda _k: None)
    assert registry.status(hosted) == "disabled"
    assert registry.status(local) == "disabled"
    assert registry.build_active() == []

    assert registry.set_enabled("claude-mem-local", True)
    assert registry.status(local) == "ready"
    built = registry.build_active()
    assert len(built) == 1


# ── URL, project, and config validation ──────────────────────────────────


def test_validate_worker_url_loopback_and_rejections() -> None:
    assert validate_worker_url(DEFAULT_CLAUDE_MEM_WORKER_URL) == "http://127.0.0.1:37777"
    assert validate_worker_url("http://localhost:37777/") == "http://localhost:37777"
    assert validate_worker_url("https://[::1]:37777/base/") == "https://[::1]:37777/base"
    assert validate_worker_url("http://[::ffff:127.0.0.1]:37777") == (
        "http://[::ffff:127.0.0.1]:37777"
    )

    for bad in (
        "",
        "   ",
        "http://127.0.0.1:37777\r\nX-Injected: 1",
        "ftp://127.0.0.1:37777",
        "http://user:pass@127.0.0.1:37777",
        "http:///api/health",
        "https://example.com:37777",
        "http://169.254.169.254:37777",
    ):
        with pytest.raises(ValueError):
            validate_worker_url(bad)

    assert validate_worker_url("https://worker.internal:37777/", allow_remote=True) == (
        "https://worker.internal:37777"
    )


def test_resolve_project_id_and_config_validation(tmp_path: Path) -> None:
    assert resolve_project_id(" my-proj ") == "my-proj"

    for bad in ("", "   ", "bad\nproj", "bad\rproj", "bad\x00proj"):
        with pytest.raises(ValueError):
            resolve_project_id(bad)

    with pytest.raises(ValueError):
        resolve_project_id()

    dir_a = tmp_path / "one" / "app"
    dir_b = tmp_path / "two" / "app"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    pid_a = resolve_project_id(workspace_dir=dir_a)
    pid_b = resolve_project_id(workspace_dir=dir_b)
    assert pid_a.startswith("app-") and pid_b.startswith("app-")
    assert pid_a != pid_b
    assert resolve_project_id(workspace_dir=Path("/")).startswith("workspace-")

    with pytest.raises(ValueError):
        ClaudeMemConfig(project="ok", token="bad\ntoken")
    with pytest.raises(ValueError):
        ClaudeMemConfig(project="ok", timeout=0)
    with pytest.raises(ValueError):
        ClaudeMemConfig(project="ok", max_response_bytes=0)


# ── privacy scrubbing & secret redaction ─────────────────────────────────


def test_redact_private_tags_edge_cases() -> None:
    assert redact_private_tags("<private>secret</private>") == ""
    assert redact_private_tags("a <private>b <private>c</private> d</private> e") == "a  e"
    assert redact_private_tags("<PRIVATE attr='1'>hidden</Private>") == ""
    assert redact_private_tags("keep <private>unclosed") == "keep "
    assert redact_private_tags("keep <private malformed without gt") == "keep "
    assert redact_private_tags("<pri</private>vate>SECRET</private>") == ""
    assert redact_private_tags("<pri</private>vate>SECRET</private> trailing") == ""
    assert redact_private_tags("safe </private> <private>x</private> end") == "safe   end"

    t0 = time.monotonic()
    res = redact_private_tags("<private " * 5000)
    assert time.monotonic() - t0 < 1.0
    assert "<private" not in res.lower()


def test_redact_secrets_and_payload_recursively() -> None:
    sample = (
        "auth bearer abc.def_123 and _sk-secretkey999_ and "
        "`ghp_abcdef123456` and github_pat_1234567890abcd and "
        "AIzaSyTestKey1234567 and AKIAIOSFODNN7EXAMPLE and xoxb-123456-abcdef\n"
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
        "keep this note"
    )
    redacted_text, redacted_title, redacted_meta = redact_memory_payload(
        sample,
        title="Token Bearer mysecret123 <private>internal</private>",
        metadata=cast(
            dict[str, Any],
            {
                "sk-keyname123": "AIzaSyValue12345678",
                123: ["gho_12345678", ("nested", 42, True)],
            },
        ),
    )
    for leaked in (
        "abc.def_123",
        "sk-secretkey999",
        "ghp_abcdef123456",
        "github_pat_1234567890abcd",
        "AIzaSyTestKey1234567",
        "AKIAIOSFODNN7EXAMPLE",
        "xoxb-123456-abcdef",
        "MIIEowIBAAKCAQEA",
        "mysecret123",
        "internal",
        "sk-keyname123",
        "AIzaSyValue12345678",
        "gho_12345678",
    ):
        assert leaked not in redacted_text
        assert leaked not in (redacted_title or "")
        assert leaked not in json.dumps(redacted_meta)

    assert "keep this note" in redacted_text
    assert redact_secrets("-----BEGIN PRIVATE KEY-----\ntruncated") == "[REDACTED_PRIVATE_KEY]"
    t_only, none_title, none_meta = redact_memory_payload("plain text")
    assert t_only == "plain text"
    assert none_title is None
    assert none_meta is None


# ── worker route contracts ───────────────────────────────────────────────


def test_health_sends_no_auth_and_safe_headers(mock_worker: _MockWorkerServer) -> None:
    mock_worker.set_json("GET", "/api/health", {"status": "ok", "version": "17.18.1"})
    client = ClaudeMemClient(
        ClaudeMemConfig(
            project="proj-a",
            worker_url=mock_worker.url,
            token="secret-token",
        )
    )
    res = client.health()
    assert res["ok"] is True
    assert res["health"]["status"] == "ok"

    req = mock_worker.requests[-1]
    assert req.headers["user-agent"] == CLAUDE_MEM_USER_AGENT
    assert "x-claude-mem-token" not in req.headers
    assert "authorization" not in req.headers
    for forbidden in ("origin", "referer", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest"):
        assert forbidden not in req.headers


def test_search_params_shapes_and_project_filtering(mock_worker: _MockWorkerServer) -> None:
    mock_worker.set_json(
        "GET",
        "/api/search",
        {
            "observations": [
                {"id": 1, "project": "proj-a", "title": "keep"},
                {"id": 2, "project": "proj-other", "title": "drop"},
                {"id": 3, "title": "no-project-field"},
                "non-dict-ignored",
            ],
            "sessions": [{"id": 10, "project": "proj-a"}, {"id": 11, "project": "proj-other"}],
            "prompts": [{"id": 20, "project": "proj-a"}, {"id": 21, "project": "proj-other"}],
        },
    )
    client = ClaudeMemClient(
        ClaudeMemConfig(
            project="proj-a",
            worker_url=mock_worker.url,
            token="tok",
        )
    )
    res = client.search("auth", obs_type="bugfix", result_type="observations", limit=5, offset=2)
    assert res["ok"] is True
    assert [o["id"] for o in res["observations"]] == [1, 3]
    assert [s["id"] for s in res["sessions"]] == [10]
    assert [p["id"] for p in res["prompts"]] == [20]

    req = mock_worker.requests[-1]
    assert "format=json" in req.path
    assert "obs_type=bugfix" in req.path
    assert "type=observations" in req.path
    assert "project=proj-a" in req.path
    assert "limit=5" in req.path
    assert "offset=2" in req.path
    assert req.headers["x-claude-mem-token"] == "tok"
    assert req.headers["authorization"] == "Bearer tok"

    # Alternative payload shapes (raw list, results key, scalar)
    mock_worker.set_json("GET", "/api/search", [{"id": 7, "project": "proj-a"}])
    assert [o["id"] for o in client.search()["observations"]] == [7]

    mock_worker.set_json("GET", "/api/search", {"results": [{"id": 8, "project": "proj-a"}]})
    assert [o["id"] for o in client.search()["observations"]] == [8]

    mock_worker.set_json("GET", "/api/search", "unexpected-scalar")
    assert client.search()["observations"] == []


def test_semantic_search_threshold_and_fallback(mock_worker: _MockWorkerServer) -> None:
    mock_worker.set_json(
        "GET",
        "/api/search",
        {"observations": [{"id": 1, "project": "proj-a"}]},
    )
    mock_worker.set_json(
        "POST",
        "/api/context/semantic",
        {"observations": [{"id": 9, "project": "proj-a"}, {"id": 10, "project": "other"}]},
    )
    client = ClaudeMemClient(ClaudeMemConfig(project="proj-a", worker_url=mock_worker.url))

    empty_res = client.semantic_search("   ")
    assert empty_res["fallback"] == "empty"
    assert mock_worker.requests == []

    short_res = client.semantic_search("ab")
    assert short_res["fallback"] == "search"
    assert short_res["observations"] == [{"id": 1, "project": "proj-a"}]
    assert mock_worker.requests[-1].path.startswith("/api/search?")

    sem_res = client.semantic_search(
        "auth flow", obs_type="decision", result_type="observations", limit=3
    )
    assert sem_res["ok"] is True
    assert sem_res["observations"] == [{"id": 9, "project": "proj-a"}]
    body = json.loads(mock_worker.requests[-1].body.decode("utf-8"))
    assert body == {
        "query": "auth flow",
        "project": "proj-a",
        "obs_type": "decision",
        "type": "observations",
        "limit": 3,
    }

    # Additional response shapes and error handling
    mock_worker.set_json("POST", "/api/context/semantic", [{"id": 12, "project": "proj-a"}])
    assert [o["id"] for o in client.semantic_search("abc")["observations"]] == [12]

    mock_worker.set_json(
        "POST", "/api/context/semantic", {"results": [{"id": 13, "project": "proj-a"}]}
    )
    assert [o["id"] for o in client.semantic_search("abc")["observations"]] == [13]

    mock_worker.set_json("POST", "/api/context/semantic", 42)
    assert client.semantic_search("abc")["observations"] == []

    mock_worker.set_json("POST", "/api/context/semantic", {"error": "down"}, status=503)
    assert client.semantic_search("abc")["ok"] is False


def test_timeline_xor_is_error_and_user_prompt_filtering(mock_worker: _MockWorkerServer) -> None:
    client = ClaudeMemClient(ClaudeMemConfig(project="proj-a", worker_url=mock_worker.url))

    with pytest.raises(ValueError):
        client.timeline()
    with pytest.raises(ValueError):
        client.timeline(anchor=10, query="both")

    # isError: true must fail without parsing missing anchor ID from error text
    mock_worker.set_json(
        "GET",
        "/api/timeline",
        {
            "isError": True,
            "content": [{"type": "text", "text": "Observation #999 not found"}],
        },
    )
    err_res = client.timeline(anchor=999)
    assert err_res["ok"] is False
    assert err_res["observation_ids"] == []
    assert (
        extract_timeline_observation_ids(
            {"isError": True, "content": [{"type": "text", "text": "#999"}]}
        )
        == []
    )

    # Ignore User Prompt #<n> headings & extract structured + text observation IDs
    mock_worker.set_json(
        "GET",
        "/api/timeline",
        {
            "observations": [
                {"id": 101, "type": "bugfix", "project": "proj-a"},
                {"id": "102", "type": "decision", "project": "proj-a"},
                {"id": 777, "type": "user_prompt", "project": "proj-a"},
                {"id": True, "type": "bugfix", "project": "proj-a"},
                {"id": 888, "type": "bugfix", "project": "other"},
                "ignored",
            ],
            "content": [
                {
                    "type": "text",
                    "text": (
                        "### User Prompt #42: explain auth\n"
                        "- #101 Fixed bug\n"
                        "- #103 Added tests (see User Prompt #42)\n"
                    ),
                },
                "non-dict",
            ],
            "text": "User Prompt #55\n- #101 duplicate\n- #104 extra",
        },
    )
    ok_res = client.timeline(query="explain auth")
    assert ok_res["ok"] is True
    assert ok_res["observation_ids"] == [101, 102, 103, 104]
    assert [o["id"] for o in ok_res["observations"]] == [101, "102", 777, True]
    assert extract_timeline_observation_ids({"observations": "not-a-list"}) == []
    assert extract_timeline_observation_ids({"observations": ["non-dict", {"id": 5}]}) == [5]

    # Non-dict timeline response
    mock_worker.set_json("GET", "/api/timeline", ["unexpected"])
    assert client.timeline(anchor=1)["ok"] is False


def test_observations_batch_shapes_and_count_access(mock_worker: _MockWorkerServer) -> None:
    client = ClaudeMemClient(ClaudeMemConfig(project="proj-a", worker_url=mock_worker.url))

    empty_res = client.get_observations([])
    assert empty_res["ok"] is True
    assert empty_res["observations"] == []
    assert mock_worker.requests == []

    # Raw array response shape
    mock_worker.set_json(
        "POST",
        "/api/observations/batch",
        [
            {"id": 1, "project": "proj-a", "text": "a"},
            {"id": 2, "project": "other", "text": "b"},
        ],
    )
    res_list = client.get_observations([1, 2])
    assert res_list["ok"] is True
    assert res_list["observations"] == [{"id": 1, "project": "proj-a", "text": "a"}]
    sent_body = json.loads(mock_worker.requests[-1].body.decode("utf-8"))
    assert sent_body == {"ids": [1, 2], "countAccess": False, "project": "proj-a"}

    # Wrapped {"observations": [...]} response shape
    mock_worker.set_json(
        "POST",
        "/api/observations/batch",
        {"observations": [{"id": 3, "project": "proj-a"}]},
    )
    res_dict = client.get_observations([3])
    assert res_dict["observations"] == [{"id": 3, "project": "proj-a"}]

    mock_worker.set_json("POST", "/api/observations/batch", "scalar")
    assert client.get_observations([3])["observations"] == []

    mock_worker.set_json("POST", "/api/observations/batch", {"error": "fail"}, status=500)
    assert client.get_observations([3])["ok"] is False


def test_save_memory_opt_in_redaction_and_refusals(mock_worker: _MockWorkerServer) -> None:
    mock_worker.set_json("POST", "/api/memory/save", {"success": True, "id": 50})
    client = ClaudeMemClient(ClaudeMemConfig(project="proj-a", worker_url=mock_worker.url))

    # Disabled by default -> zero network calls
    disabled = client.save_memory("Remember this decision")
    assert disabled["ok"] is False
    assert disabled["saved"] is False
    assert disabled["reason"] == "save_disabled"
    assert mock_worker.requests == []

    # Empty after redaction -> zero network calls
    empty_redacted = client.save_memory(
        "<private>all secret</private>   ",
        allow_save=True,
    )
    assert empty_redacted["ok"] is True
    assert empty_redacted["saved"] is False
    assert empty_redacted["reason"] == "empty_after_redaction"
    assert mock_worker.requests == []

    # Enabled + redaction applied before POST
    saved = client.save_memory(
        "Use _sk-secretkey999_? No, <private>pin</private> keep note.",
        title="Decision Bearer tok123",
        metadata={"ghp_token123": "val"},
        allow_save=True,
    )
    assert saved["ok"] is True
    assert saved["saved"] is True
    posted = json.loads(mock_worker.requests[-1].body.decode("utf-8"))
    assert "sk-secretkey999" not in posted["text"]
    assert "pin" not in posted["text"]
    assert "keep note." in posted["text"]
    assert "tok123" not in posted["title"]
    assert "ghp_token123" not in json.dumps(posted["metadata"])

    # Minimal save (no title, no metadata)
    assert client.save_memory("Plain note", allow_save=True)["saved"] is True

    # Worker refusal inside 2xx JSON body
    mock_worker.set_json(
        "POST",
        "/api/memory/save",
        {"success": False, "saved": False, "error": "read-only mode"},
    )
    refused = client.save_memory("Note", allow_save=True)
    assert refused["ok"] is False
    assert refused["saved"] is False
    assert "read-only mode" in refused["error"]

    # Non-2xx failure
    mock_worker.set_json("POST", "/api/memory/save", {"error": "err"}, status=500)
    assert client.save_memory("Note", allow_save=True)["ok"] is False


# ── transport safety & offline degradation ───────────────────────────────


def test_transport_no_redirects_no_proxies_size_cap_and_offline(
    mock_worker: _MockWorkerServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Env proxies must be ignored (ProxyHandler({}))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")

    client = ClaudeMemClient(
        ClaudeMemConfig(
            project="proj-a",
            worker_url=mock_worker.url,
            max_response_bytes=64,
        )
    )

    # 302 redirect must fail closed without following Location
    mock_worker.set_raw(
        "GET",
        "/api/health",
        b"",
        status=302,
        headers={"Location": "http://127.0.0.1:9/evil"},
    )
    redir_res = client.health()
    assert redir_res["ok"] is False
    assert redir_res["status"] == 302

    # Oversized response fails closed
    mock_worker.set_raw("GET", "/api/health", b'{"data":"' + b"x" * 128 + b'"}', status=200)
    big_res = client.health()
    assert big_res["ok"] is False
    assert "max_response_bytes" in big_res["error"]

    # Truncated Content-Length response (200 with Content-Length: 50 closing after "{}") fails
    mock_worker.set_raw(
        "GET",
        "/api/health",
        b"{}",
        status=200,
        headers={"Content-Length": "50"},
    )
    trunc_res = client.health()
    assert trunc_res["ok"] is False
    assert trunc_res["offline"] is False
    assert trunc_res["status"] == 200
    assert "expected 50 bytes, got 2" in trunc_res["error"]

    # Complete response with matching Content-Length or non-numeric Content-Length succeeds
    mock_worker.set_raw(
        "GET",
        "/api/health",
        b'{"status":"ok"}',
        status=200,
        headers={"Content-Length": "15"},
    )
    assert client.health()["ok"] is True
    mock_worker.set_raw(
        "GET",
        "/api/health",
        b'{"status":"ok"}',
        status=200,
        headers={"Content-Length": "invalid"},
    )
    assert client.health()["ok"] is True

    # Invalid JSON / UTF-8 fails cleanly
    mock_worker.set_raw("GET", "/api/health", b"{not-json", status=200)
    bad_json = client.health()
    assert bad_json["ok"] is False
    assert "Invalid JSON" in bad_json["error"]

    # IncompleteRead fails cleanly
    class _FakeResp:
        status = 200

        def read(self, _n: int) -> bytes:
            raise http.client.IncompleteRead(b"{")

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(client._opener, "open", lambda *a, **kw: _FakeResp())
    inc_res = client.health()
    assert inc_res["ok"] is False
    assert "Incomplete HTTP" in inc_res["error"]

    # Unreachable loopback port -> graceful offline degradation
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    offline_client = ClaudeMemClient(
        ClaudeMemConfig(
            project="proj-a",
            worker_url=f"http://127.0.0.1:{closed_port}",
            timeout=0.5,
        )
    )
    off_health = offline_client.health()
    assert off_health["ok"] is False
    assert off_health["offline"] is True
    assert offline_client.search("x")["offline"] is True
    assert offline_client.timeline(anchor=1)["offline"] is True
    assert offline_client.get_observations([1])["offline"] is True


# ── pydantic-ai FunctionToolset & agent integration ──────────────────────


async def test_claude_mem_toolset_and_agent_integration(
    mock_worker: _MockWorkerServer,
) -> None:
    mock_worker.set_json("GET", "/api/health", {"status": "ok"})
    mock_worker.set_json("GET", "/api/search", {"observations": [{"id": 1, "project": "proj-a"}]})
    mock_worker.set_json(
        "POST", "/api/context/semantic", {"observations": [{"id": 2, "project": "proj-a"}]}
    )
    mock_worker.set_json("GET", "/api/timeline", {"observations": [{"id": 1, "project": "proj-a"}]})
    mock_worker.set_json("POST", "/api/observations/batch", [{"id": 1, "project": "proj-a"}])
    mock_worker.set_json("POST", "/api/memory/save", {"success": True, "id": 3})

    # Read-only by default: save tool not exposed
    ro_toolset = create_claude_mem_toolset(
        ClaudeMemConfig(project="proj-a", worker_url=mock_worker.url)
    )
    assert "claude_mem_save_memory" not in ro_toolset.tools

    # Opt-in allow_save=True exposes save tool
    rw_toolset = create_claude_mem_toolset(
        ClaudeMemConfig(project="proj-a", worker_url=mock_worker.url, allow_save=True)
    )
    assert set(rw_toolset.tools) == {
        "claude_mem_health",
        "claude_mem_search",
        "claude_mem_semantic_search",
        "claude_mem_timeline",
        "claude_mem_get_observations",
        "claude_mem_save_memory",
    }

    ctx = run_context(DeepAgentDeps(), as_workspace(Document()))
    assert json.loads(await rw_toolset.tools["claude_mem_health"].function(ctx))["ok"] is True
    assert json.loads(await rw_toolset.tools["claude_mem_search"].function(ctx, "q"))["ok"] is True
    assert (
        json.loads(await rw_toolset.tools["claude_mem_semantic_search"].function(ctx, "query"))[
            "ok"
        ]
        is True
    )
    assert (
        json.loads(await rw_toolset.tools["claude_mem_timeline"].function(ctx, anchor=1))["ok"]
        is True
    )
    assert (
        json.loads(
            await rw_toolset.tools["claude_mem_timeline"].function(ctx, anchor=1, query="both")
        )["ok"]
        is False
    )
    assert (
        json.loads(await rw_toolset.tools["claude_mem_get_observations"].function(ctx, [1]))["ok"]
        is True
    )
    assert (
        json.loads(await rw_toolset.tools["claude_mem_save_memory"].function(ctx, "hello"))["saved"]
        is True
    )

    # Attaches cleanly to create_deep_agent without altering defaults
    agent = create_deep_agent(
        model=TestModel(call_tools=[]),
        toolsets=[ro_toolset],
        include_skills=False,
        include_plan=False,
        include_memory=False,
        include_subagents=False,
        include_teams=False,
        include_todo=False,
        include_filesystem=False,
        include_execute=False,
        web_search=False,
        web_fetch=False,
        cost_tracking=False,
        context_manager=False,
        stuck_loop_detection=False,
        context_discovery=False,
    )
    result = await agent.run("hello", deps=DeepAgentDeps())
    assert isinstance(result.output, str)
