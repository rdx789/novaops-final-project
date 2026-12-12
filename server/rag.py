"""Search NovaOps Markdown collections in one local FAISS index."""

import functools
import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError, ConnectionError as BotoConnectionError, ReadTimeoutError
import faiss
import numpy as np
import yaml
from dotenv import find_dotenv, load_dotenv
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

load_dotenv(find_dotenv())

DOCUMENTS_DIR = Path(__file__).resolve().parent.parent / "data" / "documents"
INDEX_PATH = DOCUMENTS_DIR.parent / ".rag-cache" / "index.npz"
REGION = os.environ.get("AWS_REGION", "us-east-1")
EMBED_MODEL_ID = os.environ.get("BEDROCK_EMBEDDING_MODEL_ID", "amazon.titan-embed-text-v2:0")
EMBED_DIM = 1024
TOP_K = 4
CHUNK_WORDS = 250
OVERLAP_WORDS = 50

COLLECTIONS = (
    "contracts", "employment", "handbook", "internal_memos", "it_kb",
    "manager_playbook", "policies",
)
CHUNKED_COLLECTIONS = {"handbook", "manager_playbook"}
SEARCH_GROUPS = {
    **{collection: (collection,) for collection in COLLECTIONS},
    "hr_docs": ("employment", "internal_memos"),
    "policy_guidance": ("policies", "internal_memos"),
    "all": COLLECTIONS,
}

# total_max_attempts=1: exactly one botocore call per attempt, with explicit timeouts; tenacity owns
# every retry (same policy as
# agent/models.py: throttling, server errors and timeouts only, 6 attempts, 4-45 s backoff).
_bedrock = boto3.client("bedrock-runtime", region_name=REGION, config=Config(
    connect_timeout=10, read_timeout=30, retries={"mode": "standard", "total_max_attempts": 1}))
_TRANSIENT_CODES = {"ThrottlingException", "ServiceUnavailableException", "InternalServerException", "ModelTimeoutException"}


def _should_retry(exc: BaseException) -> bool:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", "") in _TRANSIENT_CODES
    return isinstance(exc, (BotoConnectionError, ReadTimeoutError, ConnectionClosedError))


@retry(retry=retry_if_exception(_should_retry), stop=stop_after_attempt(6),
       wait=wait_exponential(multiplier=4, min=4, max=45), reraise=True)
def embed_text(text: str) -> list[float]:
    """One Titan embedding call. normalize=True so inner product == cosine
    similarity. The index and the query must use the SAME model, or the vector
    geometry is meaningless."""
    resp = _bedrock.invoke_model(
        modelId=EMBED_MODEL_ID,
        body=json.dumps({"inputText": text, "dimensions": EMBED_DIM, "normalize": True}),
    )
    return json.loads(resp["body"].read())["embedding"]


def _read_document(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        front, separator, body = text[4:].partition("\n---\n")
        if not separator:
            raise ValueError(f"Unclosed front matter in {path}")
        metadata = yaml.safe_load(front)
        return metadata or {}, body
    return {}, text


def _chunk_words(text: str):
    words = text.split()
    for start in range(0, len(words), CHUNK_WORDS - OVERLAP_WORDS):
        end = start + CHUNK_WORDS
        yield " ".join(words[start:end])
        if end >= len(words):
            break


def _build_entries() -> list[dict]:
    entries = []
    for collection in COLLECTIONS:
        for path in sorted((DOCUMENTS_DIR / collection).glob("*.md")):
            metadata, text = _read_document(path)
            if not text.strip():
                continue

            audience = metadata.get("audience", "all")
            if collection == "manager_playbook":
                audience = "manager"
            elif collection == "employment":
                audience = "hr"  # offer letters and onboarding summaries: HR only, enforced in the index query

            chunks = _chunk_words(text) if collection in CHUNKED_COLLECTIONS else (text,)
            source = path.relative_to(DOCUMENTS_DIR.parent).as_posix()
            for number, chunk in enumerate(chunks):
                entries.append({
                    "document": path.stem,
                    "source": source,
                    "collection": collection,
                    "audience": audience,
                    "last_updated": metadata.get("last_updated"),
                    "chunk_id": f"{source}#{number}",
                    "text": chunk,
                })

    return entries


def _load_saved_index(entries: list[dict]):
    if not INDEX_PATH.is_file():
        return None
    with np.load(INDEX_PATH, allow_pickle=False) as saved:
        manifest = json.loads(saved["manifest"].item())
        cached_entries = manifest["entries"]
        if manifest["model"] != EMBED_MODEL_ID or len(cached_entries) != len(entries):
            return None
        # A renamed, moved, or reclassified document must not retain old access.
        fields = ("source", "chunk_id", "audience")
        if any(
            any(old[field] != new[field] for field in fields)
            for old, new in zip(cached_entries, entries)
        ):
            return None
        index = faiss.deserialize_index(saved["index"])
    if index.d != EMBED_DIM or index.ntotal != len(entries):
        return None
    return index, cached_entries


def _save_index(index, entries: list[dict]) -> None:
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    manifest = json.dumps({"model": EMBED_MODEL_ID, "entries": entries}, default=str)
    # Keep vector positions and their source text together across interrupted writes.
    temporary = tempfile.NamedTemporaryFile(dir=INDEX_PATH.parent, delete=False)
    staging_path = Path(temporary.name)
    try:
        with temporary:
            np.savez(temporary, index=faiss.serialize_index(index), manifest=manifest)
        staging_path.replace(INDEX_PATH)
    finally:
        staging_path.unlink(missing_ok=True)


@functools.lru_cache(maxsize=1)
def _index():
    entries = _build_entries()
    saved = _load_saved_index(entries)
    if saved is not None:
        return saved
    return _rebuild_index(entries)


def _rebuild_index(entries: list[dict]):
    index = faiss.IndexFlatIP(EMBED_DIM)
    if entries:
        vectors = np.array([embed_text(entry["text"]) for entry in entries], dtype="float32")
        index.add(vectors)
    _save_index(index, entries)
    return index, entries


def warm_index(*, force: bool = False) -> dict[str, int]:
    """Load or rebuild the index and report source file counts per collection."""
    if force:
        _rebuild_index(_build_entries())
        _index.cache_clear()
    _, entries = _index()
    counts = Counter(collection for collection, _ in {
        (entry["collection"], entry["source"]) for entry in entries
    })
    return {collection: counts[collection] for collection in COLLECTIONS}


def _rank_handbook(query: str, matches: list[tuple[dict, float]]) -> list[tuple[dict, float]]:
    """Prefer explicit article-title matches and give distinct sources room to surface."""
    query_words = " ".join(re.findall(r"\w+", query.casefold()))

    def rank(match: tuple[dict, float]) -> float:
        entry, similarity = match
        title = " ".join(re.findall(r"\w+", entry["document"].casefold()))
        if title and f" {title} " in f" {query_words} ":
            return similarity + 0.10
        return similarity

    distinct, additional = [], []
    sources = set()
    for match in sorted(matches, key=rank, reverse=True):
        source = match[0]["source"]
        if source in sources:
            additional.append(match)
        else:
            distinct.append(match)
            sources.add(source)
    return distinct + additional


def search(corpus: str, query: str, k: int = TOP_K, *, is_manager: bool = False, is_hr: bool = False) -> list[dict]:
    """Return matching evidence. Only server-side authorization may set is_manager or is_hr."""
    collections = SEARCH_GROUPS[corpus]
    index, entries = _index()
    if k <= 0 or not entries:
        return []

    query_vector = np.array([embed_text(query)], dtype="float32")
    # The corpus is small. Rank once, then filter before applying result limits.
    scores, ids = index.search(query_vector, index.ntotal)
    matches = []
    for score, entry_id in zip(scores[0], ids[0]):
        if entry_id < 0:
            continue
        entry = entries[entry_id]
        collection = entry["collection"]
        if collection not in collections:
            continue
        audience = entry["audience"]
        if audience != "all" and not ((audience == "manager" and is_manager) or (audience == "hr" and is_hr)):
            continue

        matches.append((entry, float(score)))

    if corpus == "handbook":
        matches = _rank_handbook(query, matches)

    results = []
    counts = Counter()
    for entry, score in matches:
        collection = entry["collection"]
        # Reserve room for memos even when policies have higher similarity scores.
        bucket = collection if corpus == "policy_guidance" else corpus
        if counts[bucket] >= k:
            continue
        counts[bucket] += 1
        results.append({**entry, "score": round(score, 3)})
        if len(results) == (k * len(collections) if corpus == "policy_guidance" else k):
            break
    return results
