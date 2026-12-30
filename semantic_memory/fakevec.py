r"""Deterministic fake embeddings for tests (P12).

Bag-of-words hashing into DIM dimensions: every content token
contributed to K dimensions derived from sha256(token), L2-normalised.
The vectors carry no semantics — they carry lexical overlap — which is
exactly what the unit suite needs to exercise the vector branches
(dedupe thresholds, fill test, rank merge) deterministically and for
free: no model load, no model drift, identical vectors across runs and
processes.

hashlib, never hash(): Python string hashing is salted per process
(PYTHONHASHSEED), so hash() would break cross-process determinism —
the CLI subprocess tests run the same vectors as the main suite.

Quality questions ("does a paraphrase find the symbol?") are not this
module's job: they live in bench/test_quality.py with the real model.
"""

import hashlib
import re

DIM = 64
K = 3  # dimensions per token

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def tokens(text):
    """Content tokens: camelCase and snake/kebab split, lowercase, unicode-aware."""
    spaced = _CAMEL.sub(" ", text or "")
    spaced = re.sub(r"[_.\-]+", " ", spaced)
    return re.findall(r"\w+", spaced.lower())


def vector(text):
    """The fake vector for one text: L2-normalised bag-of-words hashing."""
    vec = [0.0] * DIM
    for tok in tokens(text):
        for k in range(K):
            digest = hashlib.sha256(("%s#%d" % (tok, k)).encode("utf-8")).digest()
            vec[int.from_bytes(digest[:8], "big") % DIM] += 1.0
    norm = sum(v * v for v in vec) ** 0.5
    if norm:
        vec = [v / norm for v in vec]
    return vec


def embed(texts):
    """Vectors for a list of texts (same contract as embed.embed)."""
    return [vector(t) for t in texts]