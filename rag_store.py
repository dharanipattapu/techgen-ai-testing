"""
rag_store.py  -  RAG layer for long SRS / requirements documents.

Problem it solves
-----------------
The LLM has a limited context window and every call costs tokens, so a long SRS
cannot be sent whole. Plain truncation (text[:8000]) silently drops everything
after the first ~8000 characters.

Pipeline
--------
SRS text -> chunk (with overlap) -> embed -> store in vector DB (Chroma)
         -> retrieve the most relevant chunks for several test-design queries
         -> build a compact context -> LLM generates test cases (in ai_model.py)

Embeddings: Chroma's default embedding model (all-MiniLM-L6-v2, runs locally on
ONNX, no API key). It is downloaded once on first use, so run the app once with
internet before the interview.
"""
import re
import uuid

import chromadb

CHUNK_SIZE = 1000        # characters per chunk
CHUNK_OVERLAP = 150      # characters shared between neighbouring chunks
TOP_K = 3                # chunks retrieved per query
CONTEXT_BUDGET = 7500    # max characters sent to the LLM

# What a QA engineer wants to find in an SRS. Each query pulls the chunks that
# are semantically closest to that testing concern.
RETRIEVAL_QUERIES = [
    "functional requirements: what the system shall do",
    "input validation rules, constraints and boundary values",
    "error handling and exception scenarios",
    "security, authentication and authorization requirements",
    "performance, reliability and non-functional requirements",
    "user roles, workflows and business rules",
]


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list:
    """Split text into overlapping chunks, preferring to cut at sentence/word ends."""
    text = re.sub(r"\s+", " ", text).strip()
    chunks, start, n = [], 0, len(text)

    while start < n:
        end = min(start + chunk_size, n)
        if end < n:
            cut = max(text.rfind(". ", start, end), text.rfind(" ", start, end))
            if cut > start + chunk_size // 2:      # only snap back if it keeps most of the chunk
                end = cut + 1
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)      # step back by `overlap`, always move forward

    return chunks


def build_context(text: str, embedding_function=None):
    """
    Index `text` in a temporary Chroma collection and return
    (context_string, stats_dict) made of the most relevant chunks.
    """
    chunks = chunk_text(text)
    if not chunks:
        return "", {"total_chunks": 0, "retrieved_chunks": 0}

    client = chromadb.Client()                      # in-memory vector DB
    name = f"srs_{uuid.uuid4().hex[:10]}"           # unique per request
    kwargs = {"name": name, "metadata": {"hnsw:space": "cosine"}}
    if embedding_function is not None:
        kwargs["embedding_function"] = embedding_function
    collection = client.create_collection(**kwargs)

    try:
        collection.add(
            documents=chunks,
            ids=[f"c{i}" for i in range(len(chunks))],
            metadatas=[{"chunk_index": i} for i in range(len(chunks))],
        )

        k = min(TOP_K, len(chunks))
        per_query = []
        for q in RETRIEVAL_QUERIES:
            res = collection.query(query_texts=[q], n_results=k)
            per_query.append(list(zip(res["ids"][0], res["documents"][0])))

        # Round-robin by rank so every concern gets its best chunk before any gets its 2nd/3rd.
        selected, size = {}, 0
        for rank in range(k):
            for hits in per_query:
                if rank >= len(hits):
                    continue
                cid, doc = hits[rank]
                if cid in selected:
                    continue
                if size + len(doc) > CONTEXT_BUDGET:
                    continue
                selected[cid] = doc
                size += len(doc)

        # Put chunks back in document order so the LLM reads them coherently.
        ordered = sorted(selected.items(), key=lambda kv: int(kv[0][1:]))
        context = "\n\n".join(doc for _, doc in ordered)
        stats = {"total_chunks": len(chunks), "retrieved_chunks": len(ordered)}
        return context, stats
    finally:
        client.delete_collection(name)
