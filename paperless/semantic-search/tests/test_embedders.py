"""Unit tests for embedders.py — provider selection and request shapes."""

import pytest

import embedders
from embedders import (
    GeminiEmbedder,
    OpenAIEmbedder,
    VoyageEmbedder,
    make_embedder,
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in (
        "EMBEDDING_PROVIDER",
        "EMBEDDING_MODEL",
        "EMBEDDING_DIM",
        "EMBEDDING_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


class TestMakeEmbedder:
    def test_defaults_to_gemini(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        assert isinstance(make_embedder(), GeminiEmbedder)

    def test_default_dim_is_1536(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        assert make_embedder().dim == 1536

    def test_gemini_explicit(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "gemini")
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        assert isinstance(make_embedder(), GeminiEmbedder)

    def test_openai(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        assert isinstance(make_embedder(), OpenAIEmbedder)

    def test_voyage(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "voyage")
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        assert isinstance(make_embedder(), VoyageEmbedder)

    def test_provider_is_case_insensitive(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "  OpenAI  ")
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        assert isinstance(make_embedder(), OpenAIEmbedder)

    def test_unsupported_provider_raises(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "cohere")
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        with pytest.raises(ValueError, match="unsupported EMBEDDING_PROVIDER"):
            make_embedder()

    def test_missing_key_raises_for_gemini(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "gemini")
        with pytest.raises(ValueError, match="EMBEDDING_API_KEY"):
            make_embedder()

    def test_missing_key_raises_for_openai(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
        with pytest.raises(ValueError, match="EMBEDDING_API_KEY"):
            make_embedder()

    def test_missing_key_raises_for_voyage(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "voyage")
        with pytest.raises(ValueError, match="EMBEDDING_API_KEY"):
            make_embedder()

    def test_key_not_required_at_construction_for_unknown_provider(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "bogus")
        with pytest.raises(ValueError, match="unsupported"):
            make_embedder()

    def test_custom_model_and_dim(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_API_KEY", "k")
        monkeypatch.setenv("EMBEDDING_MODEL", "custom-model")
        monkeypatch.setenv("EMBEDDING_DIM", "768")
        emb = make_embedder()
        assert emb.model == "custom-model"
        assert emb.dim == 768


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class TestGeminiEmbedder:
    def test_returns_values(self, monkeypatch):
        captured = {}

        def fake_post(url, params=None, json=None, timeout=None):
            captured["url"] = url
            captured["params"] = params
            captured["json"] = json
            return FakeResponse({"embedding": {"values": [0.1, 0.2]}})

        monkeypatch.setattr(embedders.requests, "post", fake_post)

        emb = GeminiEmbedder("gem-model", "key1", 2)
        assert emb.embed(["hi"]) == [[0.1, 0.2]]

        assert "gem-model" in captured["url"]
        assert captured["params"] == {"key": "key1"}
        assert captured["json"]["output_dimensionality"] == 2

    def test_sends_output_dimensionality(self, monkeypatch):
        captured = {}

        def fake_post(url, params=None, json=None, timeout=None):
            captured.update(json)
            return FakeResponse({"embedding": {"values": [0.0] * 1536}})

        monkeypatch.setattr(embedders.requests, "post", fake_post)
        GeminiEmbedder("m", "k", 1536).embed(["x"])

        assert captured["output_dimensionality"] == 1536

    def test_dim_mismatch_raises(self, monkeypatch):
        monkeypatch.setattr(
            embedders.requests,
            "post",
            lambda *a, **k: FakeResponse({"embedding": {"values": [0.1]}}),
        )

        emb = GeminiEmbedder("m", "k", 3072)
        with pytest.raises(RuntimeError, match="embedding dim mismatch"):
            emb.embed(["x"])

    def test_batches_one_call_per_text(self, monkeypatch):
        calls = []

        def fake_post(*a, **k):
            calls.append(1)
            return FakeResponse({"embedding": {"values": [0.0]}})

        monkeypatch.setattr(embedders.requests, "post", fake_post)
        GeminiEmbedder("m", "k", 1).embed(["a", "b", "c"])

        assert len(calls) == 3

    def test_empty_input_makes_no_calls(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            embedders.requests,
            "post",
            lambda *a, **k: calls.append(1),
        )
        assert GeminiEmbedder("m", "k", 2).embed([]) == []
        assert calls == []


class TestOpenAIEmbedder:
    def test_sends_bearer_and_sorts_by_index(self, monkeypatch):
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured["headers"] = headers
            captured["json"] = json
            return FakeResponse(
                {
                    "data": [
                        {"index": 1, "embedding": [0.2]},
                        {"index": 0, "embedding": [0.1]},
                    ],
                },
            )

        monkeypatch.setattr(embedders.requests, "post", fake_post)

        result = OpenAIEmbedder("oai", "key2", 1).embed(["a", "b"])

        assert captured["headers"] == {"Authorization": "Bearer key2"}
        assert result == [[0.1], [0.2]]

    def test_batches_by_batch_size(self, monkeypatch):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append(json["input"])
            return FakeResponse(
                {"data": [{"index": i, "embedding": [0.0]} for i in range(len(json["input"]))]},
            )

        monkeypatch.setattr(embedders.requests, "post", fake_post)
        texts = [f"t{i}" for i in range(embedders.BATCH_SIZE + 5)]

        result = OpenAIEmbedder("m", "k", 1).embed(texts)

        assert len(result) == len(texts)
        assert len(calls) == 2
        assert len(calls[0]) == embedders.BATCH_SIZE

    def test_http_error_propagates(self, monkeypatch):
        monkeypatch.setattr(
            embedders.requests,
            "post",
            lambda *a, **k: FakeResponse({}, status=429),
        )
        with pytest.raises(RuntimeError, match="HTTP 429"):
            OpenAIEmbedder("m", "k", 1).embed(["x"])


class TestVoyageEmbedder:
    def test_sends_bearer_and_returns_in_order(self, monkeypatch):
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured["url"] = url
            captured["headers"] = headers
            return FakeResponse({"data": [{"embedding": [0.5]}]})

        monkeypatch.setattr(embedders.requests, "post", fake_post)

        result = VoyageEmbedder("v", "key3", 1).embed(["a"])

        assert result == [[0.5]]
        assert captured["headers"] == {"Authorization": "Bearer key3"}
        assert "voyageai" in captured["url"]

    def test_batches(self, monkeypatch):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append(json["input"])
            return FakeResponse(
                {"data": [{"embedding": [0.0]} for _ in json["input"]]},
            )

        monkeypatch.setattr(embedders.requests, "post", fake_post)
        texts = [f"t{i}" for i in range(embedders.BATCH_SIZE + 1)]

        VoyageEmbedder("m", "k", 1).embed(texts)
        assert len(calls) == 2


class TestBaseEmbedder:
    def test_embed_is_abstract(self):
        with pytest.raises(NotImplementedError):
            embedders.Embedder().embed(["x"])
