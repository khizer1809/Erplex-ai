"""Hybrid search + re-ranking over the metadata chunks.
1. Meaning search (embeddings) and keyword search (BM25) each propose candidates.
2. Reciprocal rank fusion merges the two lists.
3. A cross-encoder re-orders the candidates by reading the question and each description together.
Business rules and the overview are left out: rag.retrieve() adds all of them to every prompt anyway."""
import math
import re
from collections import Counter

import config

STOP = set("a an and are as at be been by did do does each for from give has have how i in is it its list many me of on or our "
           "show tell that the their them there these they this to was we were what when where which who why will with you".split())
SKIP = {"kind": {"$nin": ["glossary", "overview"]}}


def words(text):
    """Lower-case words without filler words; snake_case names split into parts; plain plural "s" removed."""
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w
            for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP]


def keyword_rank(question, docs, k1=1.5, b=0.75):
    """BM25: positions of the docs that share words with the question, best first (rare words count for more)."""
    tokens = [Counter(words(d)) for d in docs]
    if not tokens:
        return []
    average = sum(sum(t.values()) for t in tokens) / len(tokens) or 1
    found = Counter(w for t in tokens for w in t)   # in how many docs each word appears
    scores = {}
    for w in set(words(question)):
        rarity = math.log(1 + (len(docs) - found[w] + 0.5) / (found[w] + 0.5))
        for i, t in enumerate(tokens):
            if t[w]:
                length = sum(t.values()) / average
                scores[i] = scores.get(i, 0) + rarity * t[w] * (k1 + 1) / (t[w] + k1 * (1 - b + b * length))
    return sorted(scores, key=scores.get, reverse=True)


def fuse(*rankings, k=60):
    """Reciprocal rank fusion: an item scores higher the nearer the top it is, in as many lists as possible."""
    scores = Counter()
    for ranking in rankings:
        for position, item in enumerate(ranking, 1):
            scores[item] += 1 / (k + position)
    return [item for item, _ in scores.most_common()]


_reranker = None


def rerank(question, texts):
    """Positions of `texts`, most relevant first. The model is loaded on first use."""
    global _reranker
    if _reranker is None:
        from sentence_transformers import CrossEncoder   # slow import, only needed here
        _reranker = CrossEncoder(config.RERANK_MODEL, max_length=512)
    scores = _reranker.predict([(question, t) for t in texts], show_progress_bar=False)
    return sorted(range(len(texts)), key=lambda i: -float(scores[i]))


def warm_up():
    """Loads the re-ranking model when the server starts, so the first question does not wait for it."""
    if config.RERANK_MODEL:
        try:
            rerank("warm up", ["warm up"])
        except Exception as e:
            print("re-ranking model not loaded:", e)


def search(collection, question, vector, top_k):
    """The top_k chunk texts for a question. `vector` is the question's embedding."""
    data = collection.get(where=SKIP)
    text = dict(zip(data["ids"], data["documents"]))
    meaning = collection.query(query_embeddings=[vector], n_results=config.CANDIDATES, where=SKIP)["ids"][0]
    keyword = [data["ids"][i] for i in keyword_rank(question, data["documents"])[:config.CANDIDATES]]
    ranked = fuse(meaning, keyword)[:config.CANDIDATES]
    if config.RERANK_MODEL:
        try:
            ranked = [ranked[i] for i in rerank(question, [text[i] for i in ranked])]
        except Exception as e:
            print("re-ranking skipped:", e)
    return [text[i] for i in ranked[:top_k]]
