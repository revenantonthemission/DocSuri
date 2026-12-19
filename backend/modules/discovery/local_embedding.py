"""Dense local embedding adapter with strict dimensional and finite-value checks.

Its built use (U1's owned runtime: `keep_alive: 0`, at most 8 texts a request) is the
default. The production shape (U8 plan Step 21; P2, P3, BR6.11), on the shared runtime:

- `keep_alive=-1`, so the search model stays loaded;
- the model evidence check before every request: the runtime must report the digest the
  release pins (`runtime.verify`), and a model without a pin is refused. A runtime that
  checks each request itself (`verifies_each_request`) is not asked twice;
- a query embedding bounded by `query_seconds` (2 s), past which `embed_query` raises
  `EmbeddingTimeout` and search answers by words only with `semantic-search-unavailable`;
- imports embedded in batches of at most `batch` chunks (16) and `BATCH_BYTES` of encoded
  text, one request each;
- the model's whole trained context, `SEARCH_OPTIONS` (8,192 tokens), on every request, the
  same options the models producer's re-pin sends, so the runtime never reloads the
  resident model between them.

Why the whole context (dry run 469ae4db, 2026-12-19): at 2,048 tokens Ollama refused a
4,518-byte chunk written almost entirely in LaTeX (HTTP 400, "the input length exceeds the
context length"; `truncate` is false, so nothing is cut silently), and that one refusal
ended the run. A chunk is at most `corpus.limits.BLOCK_BYTES` (8,192) bytes, and each of
the model's tokens covers at least one character, so a chunk fits in 8,192 tokens (short
of a chunk made almost wholly of compatibility characters the tokenizer expands).
"""

from __future__ import annotations

import json
import math
import time

from docsuri_ops.local_models import LocalModelRuntime, ModelUnavailable

MODEL = "bge-m3:latest"
DIMENSIONS = 1024
SEMANTIC_UNAVAILABLE = "semantic-search-unavailable"
# U1's owned runtime admits exactly these options (`docsuri_ops.local_models.validate_request`).
BUILT_OPTIONS = {"num_ctx": 2048, "num_thread": 2}
# The resident search model's options: bge-m3's whole trained context. Every request to it
# carries them, its re-pin included (`producers.OllamaTags.repin`,
# `SharedModelRuntime.pin_resident`): a request whose runner options differ makes Ollama
# load the model again.
SEARCH_OPTIONS = {"num_ctx": 8192, "num_thread": 2}
# One import request's texts, JSON-encoded, stay under this many bytes, unless one chunk
# alone is larger (it is then sent alone); the shared runtime's own bound for an embedding
# request (`model_runtime.EMBEDDING_REQUEST_BYTES`) holds any one chunk.
BATCH_BYTES = 32768


class EmbeddingTimeout(ModelUnavailable):
    """A query embedding passed its bound; search answers by words only."""

    reason = SEMANTIC_UNAVAILABLE


class LocalEmbeddings:
    def __init__(self, runtime: LocalModelRuntime, *, keep_alive: int = 0,
                 query_seconds: float | None = None, batch: int = 8):
        if keep_alive not in (0, -1) or not 1 <= batch <= 16:
            raise ValueError("embedding residency or batch outside policy")
        if keep_alive == -1 and not callable(getattr(runtime, "verify", None)):
            raise ValueError("a resident embedding model needs the runtime's evidence check")
        if query_seconds is not None and not 0 < query_seconds <= 30:
            raise ValueError("query embedding bound outside policy")
        self.runtime, self.keep_alive = runtime, keep_alive
        self.query_seconds, self.batch = query_seconds, batch
        # The resident model (the shared runtime) is asked with its re-pin's options and
        # packed by size; U1's owned runtime keeps its own contract.
        self.options = dict(SEARCH_OPTIONS if keep_alive == -1 else BUILT_OPTIONS)
        self.batch_bytes = BATCH_BYTES if keep_alive == -1 else None

    def embed(self, texts: list[str], *, work_deadline: float | None = None) -> list[list[float]]:
        if not 1 <= len(texts) <= self.batch:
            raise ModelUnavailable("embedding batch outside policy")
        # ModelEvidence, before every request: here, unless the runtime checks each request
        # itself inside the request's own deadline (U8 plan Step 21), so one check is made.
        if self.keep_alive == -1 and not getattr(self.runtime, "verifies_each_request", False):
            self.runtime.verify(MODEL)
        options = {"work_deadline": work_deadline} if work_deadline is not None else {}
        response = self.runtime.infer(
            model=MODEL,
            body={
                "model": MODEL,
                "input": texts,
                "truncate": False,
                "keep_alive": self.keep_alive,
                "options": dict(self.options),
            },
            **options,
        )
        vectors = response.get("embeddings", [])
        if len(vectors) != len(texts):
            raise ModelUnavailable("embedding cardinality mismatch")
        for vector in vectors:
            if len(vector) != DIMENSIONS or any(
                not isinstance(x, (float, int)) or isinstance(x, bool) or not math.isfinite(x)
                for x in vector
            ):
                raise ModelUnavailable("embedding dimensions or values invalid")
            if sum(x * x for x in vector) == 0:
                raise ModelUnavailable("embedding has no direction")
        return vectors

    def embed_query(self, text: str) -> list[float]:
        """One query's vector within the query bound, or `EmbeddingTimeout`."""
        if self.query_seconds is None:
            return self.embed([text])[0]
        try:
            return self.embed([text], work_deadline=time.monotonic() + self.query_seconds)[0]
        except TimeoutError as error:
            raise EmbeddingTimeout("query embedding passed its bound") from error

    def embed_batches(self, texts: list[str]) -> list[list[float]]:
        """An import's chunks, in order, `batch` at a time and, on the shared runtime, at
        most `BATCH_BYTES` of encoded text a request (`batches`)."""
        vectors: list[list[float]] = []
        for group in self.batches(texts):
            vectors.extend(self.embed(group))
        return vectors

    def batches(self, texts: list[str]) -> list[list[str]]:
        """`texts` split, in order, into requests of at most `batch` texts whose encoded
        sizes (as the runtime measures its request, `json.dumps`) add up to at most
        `batch_bytes`; a text larger than that alone is a request of its own."""
        groups: list[list[str]] = []
        group: list[str] = []
        size = 0
        for text in texts:
            # Each text's encoding plus the ", " that joins it to the one before.
            weight = len(json.dumps(text).encode()) + 2
            if group and (len(group) == self.batch or (
                    self.batch_bytes is not None and size + weight > self.batch_bytes)):
                groups.append(group)
                group, size = [], 0
            group.append(text)
            size += weight
        if group:
            groups.append(group)
        return groups


def cosine(left: list[float], right: list[float]) -> float:
    if len(left) != DIMENSIONS or len(right) != DIMENSIONS:
        raise ValueError("embedding dimension mismatch")
    norm = math.sqrt(sum(x * x for x in left) * sum(x * x for x in right))
    if norm == 0 or not math.isfinite(norm):
        raise ValueError("invalid embedding norm")
    return sum(x * y for x, y in zip(left, right, strict=True)) / norm
