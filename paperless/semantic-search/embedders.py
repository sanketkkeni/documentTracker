"""Embedding provider abstraction.

Switching providers is an env-var change (EMBEDDING_PROVIDER / EMBEDDING_MODEL /
EMBEDDING_DIM / EMBEDDING_API_KEY); the rest of the service only sees embed().
"""

import os

import requests

GEMINI_BASE = os.getenv(
    "EMBEDDING_BASE_URL", "https://generativelanguage.googleapis.com"
).rstrip("/")
GEMINI_URL = GEMINI_BASE + "/v1beta/models/{model}:embedContent"
OPENAI_URL = "https://api.openai.com/v1/embeddings"
VOYAGE_URL = "https://api.voyageai.com/v1/embeddings"

BATCH_SIZE = 32


class Embedder:
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError


class GeminiEmbedder(Embedder):
    def __init__(self, model: str, api_key: str, dim: int):
        if not api_key:
            raise ValueError("EMBEDDING_API_KEY is not set for provider 'gemini'")
        self.model = model
        self.api_key = api_key
        self.dim = dim

    def _embed_one(self, text: str) -> list[float]:
        resp = requests.post(
            GEMINI_URL.format(model=self.model),
            params={"key": self.api_key},
            json={
                "content": {"parts": [{"text": text}]},
                # Gemini truncates and re-normalizes to the requested size.
                # Kept <= 2000 so pgvector can build an HNSW index.
                "output_dimensionality": self.dim,
            },
            timeout=60,
        )
        resp.raise_for_status()
        values = resp.json()["embedding"]["values"]
        if len(values) != self.dim:
            raise RuntimeError(
                f"embedding dim mismatch: got {len(values)}, expected {self.dim}. "
                "Check EMBEDDING_DIM / EMBEDDING_MODEL."
            )
        return values

    def embed(self, texts: list[str]) -> list[list[float]]:
        # embedContent is one-text-per-call; batchEmbedContents would be
        # faster but varies more across model generations.
        return [self._embed_one(t) for t in texts]


class OpenAIEmbedder(Embedder):
    def __init__(self, model: str, api_key: str, dim: int):
        if not api_key:
            raise ValueError("EMBEDDING_API_KEY is not set for provider 'openai'")
        self.model = model
        self.api_key = api_key
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH_SIZE):
            batch = texts[i : i + BATCH_SIZE]
            resp = requests.post(
                OPENAI_URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "input": batch},
                timeout=120,
            )
            resp.raise_for_status()
            data = sorted(resp.json()["data"], key=lambda d: d["index"])
            out.extend(d["embedding"] for d in data)
        return out


class VoyageEmbedder(Embedder):
    def __init__(self, model: str, api_key: str, dim: int):
        if not api_key:
            raise ValueError("EMBEDDING_API_KEY is not set for provider 'voyage'")
        self.model = model
        self.api_key = api_key
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH_SIZE):
            batch = texts[i : i + BATCH_SIZE]
            resp = requests.post(
                VOYAGE_URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "input": batch},
                timeout=120,
            )
            resp.raise_for_status()
            out.extend(d["embedding"] for d in resp.json()["data"])
        return out


def make_embedder() -> Embedder:
    provider = os.getenv("EMBEDDING_PROVIDER", "gemini").strip().lower()
    model = os.getenv("EMBEDDING_MODEL", "gemini-embedding-2")
    api_key = os.getenv("EMBEDDING_API_KEY", "")
    dim = int(os.getenv("EMBEDDING_DIM", "1536"))

    if provider == "gemini":
        return GeminiEmbedder(model, api_key, dim)
    if provider == "openai":
        return OpenAIEmbedder(model, api_key, dim)
    if provider == "voyage":
        return VoyageEmbedder(model, api_key, dim)
    raise ValueError(f"unsupported EMBEDDING_PROVIDER: {provider}")
