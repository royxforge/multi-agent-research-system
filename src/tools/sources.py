from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Tuple

_PART_SUFFIX_RE = re.compile(r"\s*\(part \d+\)$")


def base_source_url(source: Any) -> str:
    """Strip the internal `` (part N)`` chunk suffix from a document source."""
    return _PART_SUFFIX_RE.sub("", str(source or "").strip())


def deduplicate_sources(documents: Iterable[Mapping[str, Any]]) -> List[str]:
    """Return unique base source URLs in first-seen order.

    ``[S#]`` citations are 1-based indices into this list, so every place that
    numbers or displays sources (prompts, validation, API responses, graph
    nodes and the frontend) stays aligned even when a paper was split into
    multiple ranked chunks.
    """
    seen: set[str] = set()
    ordered: List[str] = []
    for doc in documents:
        url = base_source_url(doc.get("source", ""))
        if url and url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


def grouped_sources(documents: Iterable[Mapping[str, Any]]) -> List[Tuple[str, List[str]]]:
    """Group chunk contents by base URL, preserving first-seen source order."""
    grouped: Dict[str, List[str]] = {}
    order: List[str] = []
    for doc in documents:
        url = base_source_url(doc.get("source", ""))
        if url not in grouped:
            grouped[url] = []
            order.append(url)
        content = doc.get("content", "")
        grouped[url].append(content if isinstance(content, str) else str(content))
    return [(url, grouped[url]) for url in order]


def deduplicate_documents(documents: Iterable[Mapping[str, Any]]) -> List[Dict[str, str]]:
    """Merge chunks that share the same base URL into one document."""
    merged: Dict[str, Dict[str, str]] = {}
    order: List[str] = []
    for doc in documents:
        url = base_source_url(doc.get("source", ""))
        content = doc.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        if url in merged:
            merged[url]["content"] += "\n\n" + content
        else:
            merged[url] = {"source": url, "content": content}
            order.append(url)
    return [merged[url] for url in order]
