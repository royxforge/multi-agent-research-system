"""Regression tests for the audit fixes in the multi-agent research system."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading

import pytest
from fastapi.testclient import TestClient

from src.agents import nodes as nodes_module
from src.agents.state import AgentState
from src.tools import pdf as pdf_module
from src.tools.chat import build_chat_prompt
from src.tools.graph import build_citation_graph
from src.tools.pdf import _resolve_redirect, _strip_reference_sections
from src.tools.sources import deduplicate_documents, deduplicate_sources
from src.tools.validation import check_factual_consistency, validate_citations
from src.utils.crypto import decrypt_trace_data


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _encrypt_api_key(api_key: str, passphrase: str, salt_b64: str) -> tuple[str, str, str]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from src.utils.crypto import _derive_key

    salt = base64.b64decode(salt_b64)
    iv = os.urandom(12)
    key = _derive_key(passphrase, salt)
    ciphertext = AESGCM(key).encrypt(iv, api_key.encode("utf-8"), None)
    return (
        base64.b64encode(ciphertext).decode("ascii"),
        base64.b64encode(iv).decode("ascii"),
        salt_b64,
    )


class _FakeLLM:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def ainvoke(self, messages):
        self.calls.append(messages)

        class _Msg:
            content = self.response

        return _Msg()


# ---------------------------------------------------------------------------
# Source / citation alignment
# ---------------------------------------------------------------------------

def test_sources_deduplicate_chunks_by_base_url():
    docs = [
        {"source": "https://a.example/paper.pdf (part 1)", "content": "one"},
        {"source": "https://b.example/paper.pdf (part 1)", "content": "two"},
        {"source": "https://a.example/paper.pdf (part 2)", "content": "three"},
    ]
    assert deduplicate_sources(docs) == [
        "https://a.example/paper.pdf",
        "https://b.example/paper.pdf",
    ]
    merged = deduplicate_documents(docs)
    assert [d["source"] for d in merged] == [
        "https://a.example/paper.pdf",
        "https://b.example/paper.pdf",
    ]
    assert "three" in merged[0]["content"]


def test_format_sources_and_validation_group_by_unique_source():
    docs = [
        {"source": "https://a.example/paper.pdf (part 1)", "content": "alpha"},
        {"source": "https://b.example/paper.pdf (part 1)", "content": "beta"},
        {"source": "https://a.example/paper.pdf (part 2)", "content": "gamma"},
    ]
    formatted = nodes_module._format_sources(docs)
    assert "[S1] Source: https://a.example/paper.pdf" in formatted
    assert "[S2] Source: https://b.example/paper.pdf" in formatted
    assert "[S3]" not in formatted
    assert "alpha" in formatted and "gamma" in formatted

    assert validate_citations("claim [S1] and [S2]", docs) == []
    assert validate_citations("bad [S3]", docs) == ["[S3]"]


def test_citation_graph_uses_links_key_and_unique_nodes():
    docs = [
        {"source": "https://a.example/paper.pdf (part 1)", "content": "neural networks learn representations"},
        {"source": "https://a.example/paper.pdf (part 2)", "content": "neural networks generalize"},
        {"source": "https://b.example/paper.pdf (part 1)", "content": "neural networks learn features"},
    ]
    graph = build_citation_graph(docs)
    assert "links" in graph
    assert "edges" not in graph
    assert [n["id"] for n in graph["nodes"]] == ["S1", "S2"]
    assert [n["url"] for n in graph["nodes"]] == [
        "https://a.example/paper.pdf",
        "https://b.example/paper.pdf",
    ]


def test_chat_prompt_numbers_sources():
    prompt = build_chat_prompt("q?", "report", ["https://a.example", "https://b.example"])
    assert "- [S1] https://a.example" in prompt
    assert "- [S2] https://b.example" in prompt


# ---------------------------------------------------------------------------
# Factual consistency / validation
# ---------------------------------------------------------------------------

def test_factual_consistency_rejects_substring_number_matches():
    docs = [{"source": "s1", "content": "Revenue grew 100% year over year."}]
    result = check_factual_consistency("Revenue grew 10% year over year.", docs)
    assert len(result) == 1 and result[0].startswith("10%")


def test_factual_consistency_rejects_stopword_only_context():
    docs = [{"source": "s1", "content": "In 2024 this lab published a paper."}]
    result = check_factual_consistency("It was 2024 in this study.", docs)
    assert len(result) == 1 and result[0].startswith("2024")


def test_factual_consistency_still_accepts_supported_claim():
    docs = [{"source": "s1", "content": "The revenue was 50% higher."}]
    assert check_factual_consistency("Revenue increased by 50%.", docs) == []


# ---------------------------------------------------------------------------
# PDF reference stripping and SSRF redirects
# ---------------------------------------------------------------------------

def test_strip_reference_sections_ignores_preferences_substring():
    text = "A" * 600 + " The user preferences were recorded in the appendix. " + "B" * 200
    assert "preferences" in _strip_reference_sections(text)


def test_strip_reference_sections_cuts_references_heading():
    body = "Research body text. " * 60
    text = body + " References Adams, J. (2020). A paper."
    cleaned = _strip_reference_sections(text)
    assert "Adams" not in cleaned
    assert "Research body text" in cleaned


def test_strip_reference_sections_handles_bibliography_and_acknowledgements():
    body = "Research body text. " * 60
    assert "Smith" not in _strip_reference_sections(body + " Bibliography Smith, J.")
    assert "Thanks" not in _strip_reference_sections(body + " Acknowledgements Thanks to everyone.")


def test_resolve_redirect_blocks_private_targets():
    with pytest.raises(ValueError):
        _resolve_redirect("https://example.com/a.pdf", "http://127.0.0.1/secret.pdf")
    with pytest.raises(ValueError):
        _resolve_redirect("https://example.com/a.pdf", "file:///etc/passwd")
    with pytest.raises(ValueError):
        _resolve_redirect("https://example.com/a.pdf", None)


def test_download_pdf_async_revalidates_redirects(monkeypatch):
    class FakeResponse:
        status = 302
        headers = {"Location": "http://127.0.0.1/secret.pdf"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeSession:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return FakeResponse()

    session = FakeSession()
    validated = []

    def fake_validate(url):
        validated.append(url)
        if "127.0.0.1" in url:
            raise ValueError("blocked private target")
        return url

    async def fake_get_session():
        return session

    monkeypatch.setattr(pdf_module, "_validate_url", fake_validate)
    monkeypatch.setattr(pdf_module, "_get_session", fake_get_session)

    processor = pdf_module.PDFProcessor(max_concurrency=1)
    with pytest.raises(ValueError):
        asyncio.run(processor._download_pdf_async("https://example.com/a.pdf"))

    assert session.calls[0][1].get("allow_redirects") is False
    assert validated == ["https://example.com/a.pdf", "http://127.0.0.1/secret.pdf"]


# ---------------------------------------------------------------------------
# Node behaviour: api_key, encryption/tracing, critique parsing, async search
# ---------------------------------------------------------------------------

def _base_state(**overrides) -> AgentState:
    state: AgentState = {
        "query": "test topic",
        "max_depth": 3,
        "max_search_results": 5,
        "provider": "openai",
        "model": "gpt-4o",
        "critic_strictness": 5,
        "documents": [{"source": "https://arxiv.org/abs/2301.12345", "content": "Evidence 42%."}],
        "job_id": "unknown",
        "seed": 42,
        "temperature": 0.2,
        "top_p": 0.9,
        "metadata": {},
    }
    state.update(overrides)
    return state


def test_draft_node_uses_api_key_field(monkeypatch):
    captured = {}

    def fake_get_llm(**kwargs):
        captured.update(kwargs)
        return _FakeLLM("# Draft")

    monkeypatch.setattr(nodes_module, "_get_llm", fake_get_llm)
    state = _base_state(api_key="sk-user-provided", openrouter_api_key=None)
    result = asyncio.run(nodes_module.draft_node(state))
    assert captured["api_key"] == "sk-user-provided"
    assert result["draft"] == "# Draft"


def test_draft_node_preserves_encryption_fields_and_writes_encrypted_traces(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    passphrase = "correct horse battery staple"
    salt_b64 = base64.b64encode(b"0123456789abcdef").decode("ascii")
    enc_key, iv_b64, salt_b64 = _encrypt_api_key("sk-secret-key", passphrase, salt_b64)

    captured = []

    def fake_get_llm(**kwargs):
        captured.append(kwargs)
        return _FakeLLM("# Confidential Draft")

    monkeypatch.setattr(nodes_module, "_get_llm", fake_get_llm)
    state = _base_state(
        api_key=None,
        openrouter_api_key=None,
        job_id="job-enc-trace",
        encrypted_api_key=enc_key,
        encryption_iv=iv_b64,
        encryption_salt=salt_b64,
        encryption_passphrase=passphrase,
    )
    result = asyncio.run(nodes_module.draft_node(state))
    assert captured[-1]["api_key"] == "sk-secret-key"
    # Input state must not be mutated / stripped.
    assert state["encryption_passphrase"] == passphrase
    assert result["encryption_passphrase"] == passphrase
    assert result["encryption_salt"] == salt_b64

    trace_dir = tmp_path / "storage" / "traces" / "job-enc-trace"
    metadata_raw = json.loads((trace_dir / "metadata.json").read_text())
    assert "encrypted" in metadata_raw
    assert "draft_length" not in metadata_raw
    decrypted_meta = json.loads(decrypt_trace_data(metadata_raw["encrypted"], metadata_raw["salt"], passphrase))
    assert decrypted_meta["draft_length"] == len("# Confidential Draft")

    step_files = [p for p in trace_dir.glob("*draft_revision_0.json")]
    assert step_files
    step_raw = json.loads(step_files[0].read_text())
    assert "encrypted" in step_raw and "# Confidential Draft" not in step_files[0].read_text()
    step_plain = json.loads(decrypt_trace_data(step_raw["encrypted"], step_raw["salt"], passphrase))
    assert step_plain["response"] == "# Confidential Draft"

    # A second revision must still be able to decrypt using the returned state.
    result2 = asyncio.run(nodes_module.draft_node({**result, "revision_count": 1}))
    assert captured[-1]["api_key"] == "sk-secret-key"
    assert result2["draft"] == "# Confidential Draft"


def test_critique_node_keeps_metadata_encrypted_and_uses_api_key(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    passphrase = "critique passphrase"
    salt_b64 = base64.b64encode(b"fedcba9876543210").decode("ascii")
    enc_key, iv_b64, salt_b64 = _encrypt_api_key("sk-critic-key", passphrase, salt_b64)

    captured = {}

    def fake_get_llm(**kwargs):
        captured.update(kwargs)
        return _FakeLLM('{"score": 9, "hallucination": 0.05, "vague": false, "feedback": "Looks good."}')

    monkeypatch.setattr(nodes_module, "_get_llm", fake_get_llm)
    state = _base_state(
        api_key=None,
        openrouter_api_key=None,
        job_id="job-crit-trace",
        draft="# Draft\n\nEvidence 42% [S1].",
        encrypted_api_key=enc_key,
        encryption_iv=iv_b64,
        encryption_salt=salt_b64,
        encryption_passphrase=passphrase,
    )
    result = asyncio.run(nodes_module.critique_node(state))
    assert captured["api_key"] == "sk-critic-key"
    assert result["critique"]["score"] == 9.0
    assert result["critique"]["needs_revision"] is False

    trace_dir = tmp_path / "storage" / "traces" / "job-crit-trace"
    metadata_raw = json.loads((trace_dir / "metadata.json").read_text())
    assert "encrypted" in metadata_raw
    decrypted_meta = json.loads(decrypt_trace_data(metadata_raw["encrypted"], metadata_raw["salt"], passphrase))
    assert decrypted_meta["critique_cycles"] == 0


@pytest.mark.parametrize(
    "raw",
    [
        "not json at all",
        "[1, 2, 3]",
        '{"score": "not-a-number", "hallucination": "bad", "vague": "maybe", "feedback": null}',
        '{"score": 99, "hallucination": -5, "vague": "false", "feedback": {"nested": true}}',
        '{"score": null, "hallucination": null, "feedback": ["list"]}',
    ],
)
def test_parse_critique_is_robust(raw):
    parsed = nodes_module._parse_critique(raw)
    assert set(parsed) == {"score", "hallucination_score", "is_vague", "feedback"}
    assert isinstance(parsed["score"], float)
    assert isinstance(parsed["hallucination_score"], float)
    assert isinstance(parsed["is_vague"], bool)
    assert isinstance(parsed["feedback"], str)
    assert 0.0 <= parsed["score"] <= 10.0
    assert 0.0 <= parsed["hallucination_score"] <= 1.0
    assert parsed["feedback"]


def test_parse_critique_string_false_is_false_and_non_object_ignored():
    parsed = nodes_module._parse_critique('{"score": "8.5", "hallucination": "0.2", "vague": "false", "feedback": "ok"}')
    assert parsed["score"] == 8.5
    assert parsed["hallucination_score"] == 0.2
    assert parsed["is_vague"] is False
    assert parsed["feedback"] == "ok"

    parsed_list = nodes_module._parse_critique("[1, 2, 3]")
    assert parsed_list["score"] == 0.0
    assert parsed_list["feedback"] == "[1, 2, 3]"


def test_research_node_runs_search_off_event_loop(monkeypatch):
    main_thread = threading.get_ident()
    seen_threads = []

    def fake_search(query, limit=None):
        seen_threads.append(threading.get_ident())
        return []

    monkeypatch.setattr(nodes_module, "search_papers", fake_search)
    state = _base_state(job_id="unknown")

    async def run():
        return await nodes_module.research_node(state)

    result = asyncio.run(run())
    assert seen_threads and seen_threads[0] != main_thread
    assert result["documents"] == []
    assert result["metadata"]["pdf_stats"]["attempted"] == 0


# ---------------------------------------------------------------------------
# API: health probe, single-run stream, api_key propagation, error hygiene
# ---------------------------------------------------------------------------

@pytest.fixture()
def client():
    from src.api import app as real_app

    return TestClient(real_app)


def _parse_sse(text: str) -> list[dict]:
    payloads = []
    for line in text.splitlines():
        if line.startswith("data: "):
            payloads.append(json.loads(line[len("data: "):]))
    return payloads


def test_health_probe_reports_unreachable_backend_as_degraded(client, monkeypatch):
    import src.api as api_module

    monkeypatch.setattr(api_module, "_PROVIDER_KEY_FIELDS", {"ollama": None})

    async def unreachable(timeout: float = 2.0) -> bool:
        return False

    monkeypatch.setattr(api_module, "_ollama_reachable", unreachable)
    response = client.get("/health", params={"probe": "true"})
    assert response.status_code == 200
    data = response.json()
    assert data["llm"]["ollama_reachable"] is False
    assert data["healthy"] is False
    assert data["status"] == "degraded"

    async def reachable(timeout: float = 2.0) -> bool:
        return True

    monkeypatch.setattr(api_module, "_ollama_reachable", reachable)
    response = client.get("/health", params={"probe": "true"})
    assert response.status_code == 200
    data = response.json()
    assert data["healthy"] is True
    assert data["status"] == "ok"


def test_research_stream_runs_graph_once_and_returns_streamed_result(client, monkeypatch, tmp_path):
    import src.api as api_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(api_module, "search_related_images", lambda *a, **k: [])
    monkeypatch.setattr(api_module, "search_related_graphs", lambda *a, **k: [])

    documents = [
        {"source": "https://a.example/paper.pdf (part 1)", "content": "chunk one"},
        {"source": "https://a.example/paper.pdf (part 2)", "content": "chunk two"},
        {"source": "https://b.example/paper.pdf (part 1)", "content": "chunk three"},
    ]

    class FakeGraph:
        def __init__(self):
            self.events_calls = 0

        async def astream_events(self, state, version="v1"):
            self.events_calls += 1
            assert state["api_key"] == "sk-stream-key"
            yield {"event": "on_chain_start", "name": "research", "data": {}}
            yield {
                "event": "on_chain_end",
                "name": "research",
                "data": {"output": {**state, "documents": documents}},
            }
            yield {"event": "on_chain_start", "name": "draft", "data": {}}
            yield {
                "event": "on_chat_model_stream",
                "name": "ChatOpenAI",
                "data": {"chunk": type("Chunk", (), {"content": "streamed "})()},
            }
            yield {
                "event": "on_chain_end",
                "name": "draft",
                "data": {"output": {**state, "documents": documents, "draft": "# Streamed Draft [S1]"}},
            }
            yield {"event": "on_chain_start", "name": "critique", "data": {}}
            yield {
                "event": "on_chain_end",
                "name": "critique",
                "data": {
                    "output": {
                        **state,
                        "documents": documents,
                        "draft": "# Streamed Draft [S1]",
                        "critique": {"score": 9.0, "needs_revision": False},
                    }
                },
            }

        async def ainvoke(self, state):
            raise AssertionError("stream endpoint must not invoke the graph twice")

    graph = FakeGraph()
    monkeypatch.setattr(api_module.app.state, "graph", graph, raising=False)
    response = client.post(
        "/research/stream",
        json={"topic": "Stream test", "provider": "openai", "api_key": "sk-stream-key"},
    )
    assert response.status_code == 200
    payloads = _parse_sse(response.text)
    assert graph.events_calls == 1

    result_events = [p for p in payloads if p.get("type") == "result"]
    assert len(result_events) == 1
    data = result_events[0]["data"]
    assert data["final_report"] == "# Streamed Draft [S1]"
    assert data["sources"] == ["https://a.example/paper.pdf", "https://b.example/paper.pdf"]
    assert "links" in data["graph_data"]
    assert [n["id"] for n in data["graph_data"]["nodes"]] == ["S1", "S2"]
    token_events = [p for p in payloads if p.get("type") == "token"]
    assert token_events and token_events[0]["content"] == "streamed "


def test_research_stream_error_is_sanitized(client, monkeypatch, tmp_path):
    import src.api as api_module

    monkeypatch.chdir(tmp_path)

    class ExplodingGraph:
        async def astream_events(self, state, version="v1"):
            raise RuntimeError("top-secret internal stack detail")
            yield {}  # pragma: no cover

        async def ainvoke(self, state):  # pragma: no cover
            raise AssertionError("must not be called")

    monkeypatch.setattr(api_module.app.state, "graph", ExplodingGraph(), raising=False)
    response = client.post("/research/stream", json={"topic": "Broken", "provider": "ollama"})
    assert response.status_code == 200
    assert "top-secret" not in response.text
    payloads = _parse_sse(response.text)
    errors = [p for p in payloads if p.get("type") == "error"]
    assert errors and errors[0]["message"] == "Research workflow failed"


def test_research_endpoint_passes_api_key_and_encryption_fields(client, monkeypatch, tmp_path):
    import src.api as api_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(api_module, "search_related_images", lambda *a, **k: [])
    monkeypatch.setattr(api_module, "search_related_graphs", lambda *a, **k: [])

    seen = {}
    documents = [
        {"source": "https://a.example/paper.pdf (part 1)", "content": "alpha"},
        {"source": "https://a.example/paper.pdf (part 2)", "content": "alpha beta"},
        {"source": "https://b.example/paper.pdf (part 1)", "content": "beta"},
    ]

    class FakeGraph:
        async def ainvoke(self, state):
            seen.update(
                api_key=state.get("api_key"),
                encrypted_api_key=state.get("encrypted_api_key"),
                encryption_iv=state.get("encryption_iv"),
                encryption_salt=state.get("encryption_salt"),
                encryption_passphrase=state.get("encryption_passphrase"),
            )
            return {**state, "documents": documents, "draft": "# Draft [S1] [S2]"}

    monkeypatch.setattr(api_module.app.state, "graph", FakeGraph(), raising=False)
    response = client.post(
        "/research",
        json={
            "topic": "API key test",
            "provider": "openai",
            "api_key": "sk-plain",
            "encrypted_api_key": "enc",
            "encryption_iv": "iv",
            "encryption_salt": "salt",
            "encryption_passphrase": "pass",
        },
    )
    assert response.status_code == 200
    assert seen == {
        "api_key": "sk-plain",
        "encrypted_api_key": "enc",
        "encryption_iv": "iv",
        "encryption_salt": "salt",
        "encryption_passphrase": "pass",
    }
    data = response.json()
    assert data["sources"] == ["https://a.example/paper.pdf", "https://b.example/paper.pdf"]
    assert [n["id"] for n in data["graph_data"]["nodes"]] == ["S1", "S2"]
    assert "links" in data["graph_data"]


def test_upload_pdf_and_chat_errors_are_sanitized(client, monkeypatch):
    import src.api as api_module

    class FailingProcessor:
        def __init__(self, *args, **kwargs):
            pass

        def _extract_and_validate(self, raw_bytes):
            raise RuntimeError("secret filesystem path /etc/shadow")

    monkeypatch.setattr(api_module, "PDFProcessor", FailingProcessor)
    upload = client.post(
        "/upload-pdf",
        files={"file": ("paper.pdf", b"%PDF-1.4 not really a pdf", "application/pdf")},
    )
    assert upload.status_code == 500
    assert upload.json()["detail"] == "Failed to process PDF"
    assert "secret" not in upload.text

    def failing_get_llm(**kwargs):
        raise RuntimeError("secret upstream credential detail")

    monkeypatch.setattr(nodes_module, "_get_llm", failing_get_llm)
    chat = client.post(
        "/chat",
        json={"question": "What?", "report": "# Report", "sources": ["https://a.example"]},
    )
    assert chat.status_code == 500
    assert chat.json()["detail"] == "Chat failed"
    assert "secret" not in chat.text
