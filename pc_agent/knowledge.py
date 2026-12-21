"""Local Markdown/Text knowledge base indexer + live web search for Track 2 Research."""

from __future__ import annotations

import html
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RetrievedSnippet:
    source: str
    text: str
    score: float


def _tokenize_multilingual(text: str) -> set[str]:
    low = text.lower()
    words = set(re.findall(r"[a-z0-9]{2,}", low))
    # Add 2-character CJK / non-ASCII bigrams so Japanese/Chinese queries match directly too
    non_ascii = re.sub(r"[\x00-\x7f\s]+", "", low)
    for i in range(max(0, len(non_ascii) - 1)):
        words.add(non_ascii[i : i + 2])
    return words


class LocalKnowledgeBase:
    """Fast zero-dependency local paragraph search over pc_agent/knowledge_base/."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.chunks: list[tuple[str, str, set[str]]] = []
        self.reload()

    def reload(self) -> int:
        self.chunks.clear()
        if not self.directory.is_dir():
            return 0
        for path in sorted(self.directory.rglob("*")):
            if path.suffix.lower() not in {".md", ".txt", ".json"} or not path.is_file():
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            paragraphs = [p.strip() for p in re.split(r"\n\s*\n", content) if len(p.strip()) >= 20]
            for para in paragraphs:
                tokens = _tokenize_multilingual(para)
                if tokens:
                    self.chunks.append((path.name, para[:600], tokens))
        return len(self.chunks)

    def search(self, query: str, top_k: int = 3) -> list[RetrievedSnippet]:
        q_tokens = _tokenize_multilingual(query)
        if not q_tokens or not self.chunks:
            return []
        scored: list[RetrievedSnippet] = []
        for source, text, tokens in self.chunks:
            overlap = q_tokens & tokens
            if not overlap:
                continue
            # Weight longer/rarer tokens slightly higher
            score = sum(1.5 if len(tok) >= 4 else 1.0 for tok in overlap) / (len(tokens) ** 0.25)
            scored.append(RetrievedSnippet(source=f"local:{source}", text=text, score=score))
        scored.sort(key=lambda item: item.score, reverse=True)
        return scored[:top_k]


def live_web_search(query: str, max_results: int = 3, timeout_s: float = 1.6) -> list[RetrievedSnippet]:
    """Lightweight stdlib DuckDuckGo HTML snippet search with tight latency budget."""
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = resp.read(160_000).decode("utf-8", errors="ignore")
    except Exception:
        return []

    snippets: list[RetrievedSnippet] = []
    for match in re.finditer(
        r'class="result__snippet"[^>]*>(.*?)</a>|class="result__snippet"[^>]*>(.*?)</td>',
        body,
        flags=re.DOTALL | re.IGNORECASE,
    ):
        raw = match.group(1) or match.group(2) or ""
        cleaned = html.unescape(re.sub(r"<[^>]+>", " ", raw))
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if len(cleaned) >= 25:
            snippets.append(RetrievedSnippet(source="web", text=cleaned[:320], score=1.0))
        if len(snippets) >= max_results:
            break
    return snippets
