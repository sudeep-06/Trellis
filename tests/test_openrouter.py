"""OpenRouter client and provider resolution, tested against an in-memory HTTP transport."""

from __future__ import annotations

import json
import sys

import httpx
import pytest

from entsearch.answer import (
    ExtractiveAnswerGenerator,
    OpenRouterAnswerGenerator,
    get_answer_generator,
)
from entsearch.config import Settings
from entsearch.embeddings import (
    HashingEmbedder,
    OpenRouterEmbedder,
    SentenceTransformersEmbedder,
    get_embedder,
)
from entsearch.models import RetrievedChunk
from entsearch.openrouter import (
    OpenRouterClient,
    OpenRouterError,
    client_from_settings,
)
from entsearch.rerank import (
    CrossEncoderReranker,
    LexicalReranker,
    OpenRouterReranker,
    get_reranker,
)
from entsearch.retrieve import Retriever


def make_client(handler, **kwargs) -> OpenRouterClient:
    return OpenRouterClient(
        api_key="or-test-key",
        base_url="https://openrouter.test/api/v1",
        transport=httpx.MockTransport(handler),
        max_retries=kwargs.pop("max_retries", 2),
        **kwargs,
    )


def test_chat_sends_headers_payload_and_parses_content() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-5-mini",
                "choices": [{"message": {"content": "  The limit is 10 MiB [1].  "}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            },
        )

    client = make_client(
        handler,
        site_url="https://search.example.com",
        app_name="Enterprise Search",
    )
    result = client.chat(
        model="openai/gpt-5-mini",
        messages=[{"role": "user", "content": "What is the limit?"}],
        max_tokens=256,
    )

    assert result.text == "The limit is 10 MiB [1]."
    assert result.model == "openai/gpt-5-mini"
    assert result.usage["total_tokens"] == 20
    request = seen[0]
    assert str(request.url) == "https://openrouter.test/api/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer or-test-key"
    assert request.headers["x-title"] == "Enterprise Search"
    assert request.headers["http-referer"] == "https://search.example.com"
    payload = json.loads(request.content)
    assert payload["model"] == "openai/gpt-5-mini"
    assert payload["max_tokens"] == 256
    assert payload["messages"][0]["content"] == "What is the limit?"


def test_chat_passes_response_format_for_json_judge() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "{}"}}], "usage": {}}
        )

    client = make_client(handler)
    client.chat(
        model="openai/gpt-5-mini",
        messages=[{"role": "user", "content": "grade"}],
        response_format={"type": "json_object"},
    )
    payload = json.loads(seen[0].content)
    assert payload["response_format"] == {"type": "json_object"}


def test_embed_orders_by_index_and_sends_batch() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.3, 0.4]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ]
            },
        )

    client = make_client(handler)
    vectors = client.embed(
        model="openai/text-embedding-3-large",
        inputs=["first", "second"],
        dimensions=2,
    )
    assert vectors == [[0.1, 0.2], [0.3, 4e-1]]
    payload = json.loads(seen[0].content)
    assert str(seen[0].url).endswith("/embeddings")
    assert payload["model"] == "openai/text-embedding-3-large"
    assert payload["input"] == ["first", "second"]
    assert payload["dimensions"] == 2
    assert payload["encoding_format"] == "float"


def test_embed_empty_input_makes_no_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected")

    assert make_client(handler).embed(model="m", inputs=[]) == []


def test_embed_returns_error_when_count_mismatches() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})

    with pytest.raises(OpenRouterError, match="1 embeddings for 2 inputs"):
        make_client(handler).embed(model="m", inputs=["a", "b"])


def test_rerank_sends_documents_and_sorts_results() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.2, "document": {"text": "alpha"}},
                    {"index": 2, "relevance_score": 0.9, "document": {"text": "gamma"}},
                ]
            },
        )

    client = make_client(handler)
    hits = client.rerank(
        model="cohere/rerank-4-pro",
        query="gamma",
        documents=["alpha", "beta", "gamma"],
        top_n=2,
    )
    assert [(hit.index, hit.relevance_score) for hit in hits] == [(2, 0.9), (0, 0.2)]
    payload = json.loads(seen[0].content)
    assert str(seen[0].url).endswith("/rerank")
    assert payload == {
        "model": "cohere/rerank-4-pro",
        "query": "gamma",
        "documents": ["alpha", "beta", "gamma"],
        "top_n": 2,
    }


def test_rerank_empty_documents_makes_no_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected")

    assert make_client(handler).rerank(model="m", query="q", documents=[], top_n=3) == []


def test_retries_on_rate_limit_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}}
        )

    client = make_client(handler, max_retries=3)
    result = client.chat(model="m", messages=[{"role": "user", "content": "hi"}])
    assert result.text == "ok"
    assert calls["n"] == 2


def test_client_error_is_not_retried_and_explains_key() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"error": {"message": "No auth credentials found"}})

    client = make_client(handler, max_retries=4)
    with pytest.raises(OpenRouterError) as info:
        client.chat(model="m", messages=[{"role": "user", "content": "hi"}])
    assert calls["n"] == 1
    assert info.value.status == 401
    assert "OPENROUTER_API_KEY" in str(info.value)
    assert "No auth credentials found" in str(info.value)


def test_network_error_is_retried_and_wrapped() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("connection refused", request=request)

    client = make_client(handler, max_retries=2)
    with pytest.raises(OpenRouterError, match="Could not reach OpenRouter"):
        client.chat(model="m", messages=[{"role": "user", "content": "hi"}])
    assert calls["n"] == 2


def test_client_requires_an_api_key() -> None:
    with pytest.raises(OpenRouterError, match="API key"):
        OpenRouterClient(api_key="")


def test_client_from_settings_uses_openrouter_configuration() -> None:
    settings = Settings(
        _env_file=None,
        openrouter_api_key="k",
        openrouter_base_url="https://example.test/api/v1/",
        openrouter_site_url="https://app.example.com",
        openrouter_app_name="Docs",
        openrouter_timeout_s=12,
        openrouter_max_retries=7,
    )
    client = client_from_settings(settings)
    assert client.base_url == "https://example.test/api/v1"
    assert client.max_retries == 7
    client.close()


# --- provider resolution ----------------------------------------------------
def test_auto_providers_use_openrouter_when_key_is_present() -> None:
    with_key = Settings(
        _env_file=None,
        llm_provider="auto",
        openrouter_api_key="k",
        openai_api_key="",
        google_api_key="",
        anthropic_api_key="",
        custom_api_key="",
        embedding_provider="auto",
        rerank_provider="auto",
        generation_provider="auto",
    )
    assert with_key.resolve_provider("embedding") == "openrouter"
    assert with_key.resolve_provider("rerank") == "openrouter"
    assert with_key.resolve_provider("generation") == "openrouter"


def test_auto_providers_fall_back_to_offline_without_key() -> None:
    no_key = Settings(
        _env_file=None,
        llm_provider="auto",
        openrouter_api_key="",
        openai_api_key="",
        google_api_key="",
        anthropic_api_key="",
        custom_api_key="",
        embedding_provider="auto",
        rerank_provider="auto",
        generation_provider="auto",
    )
    assert no_key.resolve_provider("embedding") == "hashing"
    assert no_key.resolve_provider("rerank") == "lexical"
    assert no_key.resolve_provider("generation") == "extractive"

    assert isinstance(get_embedder(no_key), HashingEmbedder)
    assert isinstance(get_reranker(no_key), LexicalReranker)
    assert isinstance(get_answer_generator(no_key), ExtractiveAnswerGenerator)


def test_explicit_offline_provider_wins_over_key() -> None:
    settings = Settings(
        _env_file=None,
        openrouter_api_key="k",
        embedding_provider="hashing",
        rerank_provider="lexical",
        generation_provider="extractive",
    )
    assert isinstance(get_embedder(settings), HashingEmbedder)
    assert isinstance(get_reranker(settings), LexicalReranker)
    assert isinstance(get_answer_generator(settings), ExtractiveAnswerGenerator)


def test_unknown_provider_is_rejected() -> None:
    with pytest.raises(ValueError, match="embedding_provider must be one of"):
        Settings(_env_file=None, embedding_provider="openai").resolve_provider("embedding")


def test_openrouter_components_are_built_with_key() -> None:
    settings = Settings(
        _env_file=None,
        llm_provider="auto",
        openrouter_api_key="k",
        openai_api_key="",
        google_api_key="",
        anthropic_api_key="",
        custom_api_key="",
        embedding_provider="auto",
        rerank_provider="auto",
        generation_provider="auto",
        embedding_dim=8,
        openrouter_max_retries=1,
    )
    embedder = get_embedder(settings)
    reranker = get_reranker(settings)
    generator = get_answer_generator(settings)
    assert isinstance(embedder, OpenRouterEmbedder)
    assert isinstance(reranker, OpenRouterReranker)
    assert isinstance(generator, OpenRouterAnswerGenerator)
    assert embedder.name == f"openrouter:{settings.embedding_model}:8"
    assert reranker.name.startswith("openrouter:")
    assert generator.name.startswith("openrouter:")


def test_embedder_rejects_dimension_mismatch() -> None:
    class WrongDimClient(OpenRouterClient):
        def __init__(self) -> None:  # skip real HTTP client
            pass

        def embed(self, *, model: str, inputs: list[str], dimensions: int | None = None):
            return [[0.1, 0.2]]

    embedder = OpenRouterEmbedder(WrongDimClient(), model="test/model", dim=3)
    with pytest.raises(OpenRouterError, match="returned 2 dimensions, expected 3"):
        embedder.embed_documents(["hello"])


def test_sentence_transformers_embedder_encodes_locally(monkeypatch) -> None:
    import entsearch.embeddings as embeddings_mod

    created: dict[str, object] = {}

    class FakeSentenceTransformer:
        def __init__(self, model: str) -> None:
            created["model"] = model
            created["calls"] = []

        def get_sentence_embedding_dimension(self) -> int:
            return 3

        def encode(self, texts, **kwargs):
            created["calls"].append((list(texts), kwargs))  # type: ignore[union-attr]
            return [[1.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(
        embeddings_mod, "_sentence_transformer_class", lambda: FakeSentenceTransformer
    )
    embedder = SentenceTransformersEmbedder(
        model="sentence-transformers/all-MiniLM-L6-v2", batch_size=16
    )

    assert embedder.dim == 3
    assert embedder.name == "sentence-transformers:all-MiniLM-L6-v2:3"
    assert embedder.embed_documents(["one", "two"]) == [[1.0, 0.0, 0.0], [1.0, 0.0, 0.0]]
    assert embedder.embed_query("query") == [1.0, 0.0, 0.0]

    texts, kwargs = created["calls"][-1]  # type: ignore[index]
    assert texts == ["query"]
    assert kwargs["normalize_embeddings"] is True
    assert kwargs["convert_to_numpy"] is True
    assert kwargs["batch_size"] == 16


def test_get_embedder_builds_sentence_transformers_embedder(monkeypatch) -> None:
    import entsearch.embeddings as embeddings_mod

    created: dict[str, object] = {}

    class FakeSentenceTransformer:
        def __init__(self, model: str, device: str | None = None) -> None:
            created["model"] = model
            created["device"] = device

        def get_sentence_embedding_dimension(self) -> int:
            return 384

        def encode(self, texts, **kwargs):
            return [[0.0] * 384 for _ in texts]

    monkeypatch.setattr(
        embeddings_mod, "_sentence_transformer_class", lambda: FakeSentenceTransformer
    )
    settings = Settings(
        _env_file=None,
        embedding_provider="sentence-transformers",
        embedding_model="sentence-transformers/all-MiniLM-L6-v2",
        embedding_batch_size=8,
        embedding_device="cpu",
    )

    embedder = get_embedder(settings)

    assert isinstance(embedder, SentenceTransformersEmbedder)
    assert embedder.name == "sentence-transformers:all-MiniLM-L6-v2:384"
    assert len(embedder.embed_query("hello")) == 384
    assert created == {"model": "sentence-transformers/all-MiniLM-L6-v2", "device": "cpu"}


def test_sentence_transformers_missing_extra_raises_actionable_error(monkeypatch) -> None:
    import entsearch.embeddings as embeddings_mod

    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    with pytest.raises(RuntimeError, match="uv sync --extra local"):
        embeddings_mod._sentence_transformer_class()


def test_cross_encoder_reranker_orders_by_local_score(monkeypatch) -> None:
    import entsearch.rerank as rerank_mod

    created: dict[str, object] = {}

    class FakeCrossEncoder:
        def __init__(self, model: str, device: str | None = None) -> None:
            created["model"] = model
            created["device"] = device

        def predict(self, pairs, **kwargs):
            created["pairs"] = pairs
            created["kwargs"] = kwargs
            return [0.1, 0.9, 0.5]

    monkeypatch.setattr(rerank_mod, "_cross_encoder_class", lambda: FakeCrossEncoder)
    reranker = CrossEncoderReranker(
        "cross-encoder/ms-marco-MiniLM-L-6-v2", device="cpu", batch_size=8
    )
    chunks = [
        RetrievedChunk(chunk_id=f"c{i}", doc_id=f"d{i}", text=f"text {i}", title="", source_type="")
        for i in range(3)
    ]

    ranked = reranker.rerank("query", chunks, top_n=2)

    assert reranker.name == "cross-encoder:ms-marco-MiniLM-L-6-v2"
    assert [chunk.chunk_id for chunk in ranked] == ["c1", "c2"]
    assert ranked[0].score == 0.9
    assert ranked[0].rerank_score == 0.9
    assert created["model"] == "cross-encoder/ms-marco-MiniLM-L-6-v2"
    assert created["device"] == "cpu"
    assert created["pairs"] == [["query", "text 0"], ["query", "text 1"], ["query", "text 2"]]
    assert created["kwargs"] == {
        "batch_size": 8,
        "show_progress_bar": False,
        "convert_to_numpy": True,
    }


def test_get_reranker_builds_cross_encoder_reranker(monkeypatch) -> None:
    import entsearch.rerank as rerank_mod

    created: dict[str, object] = {}

    class FakeCrossEncoder:
        def __init__(self, model: str, device: str | None = None) -> None:
            created["model"] = model
            created["device"] = device

        def predict(self, pairs, **kwargs):
            return [1.0 for _ in pairs]

    monkeypatch.setattr(rerank_mod, "_cross_encoder_class", lambda: FakeCrossEncoder)
    settings = Settings(
        _env_file=None,
        rerank_provider="cross-encoder",
        rerank_model="cross-encoder/ms-marco-MiniLM-L-6-v2",
        rerank_device="mps",
    )

    reranker = get_reranker(settings)

    assert isinstance(reranker, CrossEncoderReranker)
    assert reranker.name == "cross-encoder:ms-marco-MiniLM-L-6-v2"
    assert created == {
        "model": "cross-encoder/ms-marco-MiniLM-L-6-v2",
        "device": "mps",
    }


def test_cross_encoder_missing_extra_raises_actionable_error(monkeypatch) -> None:
    import entsearch.rerank as rerank_mod

    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    with pytest.raises(RuntimeError, match="uv sync --extra local"):
        rerank_mod._cross_encoder_class()


def test_retriever_passes_hybrid_fusion_weights_to_store() -> None:
    calls: list[dict[str, object]] = []

    class FakeStore:
        def search_hybrid(
            self,
            dense,
            sparse,
            limit,
            source_types=None,
            groups=None,
            *,
            semantic_weight=1.0,
            keyword_weight=1.0,
        ):
            calls.append(
                {
                    "limit": limit,
                    "semantic_weight": semantic_weight,
                    "keyword_weight": keyword_weight,
                }
            )
            return []

    settings = Settings(
        _env_file=None,
        hybrid_semantic_weight=2.0,
        hybrid_keyword_weight=0.5,
    )
    retriever = Retriever(FakeStore(), HashingEmbedder(), LexicalReranker(), settings)  # type: ignore[arg-type]

    retriever.search("rollback", mode="hybrid", top_k=8, candidate_k=50)

    assert calls == [{"limit": 50, "semantic_weight": 2.0, "keyword_weight": 0.5}]


def test_hybrid_weights_must_be_positive() -> None:
    from pydantic import ValidationError

    assert Settings.model_fields["hybrid_semantic_weight"].default == 8.0
    assert Settings.model_fields["hybrid_keyword_weight"].default == 1.0
    with pytest.raises(ValidationError):
        Settings(_env_file=None, hybrid_semantic_weight=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, hybrid_keyword_weight=-1)

