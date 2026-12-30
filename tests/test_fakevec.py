r"""P12: deterministic fake vectors and the SEMANTIC_MEMORY_EMBED_FAKE hook."""

import ast
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from semantic_memory import config, embed, fakevec  # noqa: E402


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


class FakeVecTest(unittest.TestCase):
    def test_deterministic_across_processes(self):
        # hash() is salted per process; hashlib is not. Two interpreters
        # with different PYTHONHASHSEED must produce identical vectors.
        script = ("import sys; sys.path.insert(0, %r); "
                  "from semantic_memory import fakevec; "
                  "print(fakevec.vector('store load handler'))" % ROOT)
        outs = []
        for seed in ("1", "99999"):
            env = dict(os.environ, PYTHONHASHSEED=seed)
            r = subprocess.run([sys.executable, "-c", script], env=env,
                               capture_output=True, text=True, check=True)
            outs.append(r.stdout)
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(ast.literal_eval(outs[0].strip()),
                         fakevec.vector("store load handler"))

    def test_identical_text_cos_one(self):
        a = fakevec.vector("def handler(items): return list(items)")
        b = fakevec.vector("def handler(items): return list(items)")
        self.assertAlmostEqual(1.0, _cos(a, b), places=9)

    def test_shared_token_positive_and_overlap_ordered(self):
        base = "store load handler"
        # equal-length texts: more shared tokens -> higher cosine
        two = "store load other"     # shares store, load
        one = "store other thing"    # shares store only
        c_two = _cos(fakevec.vector(base), fakevec.vector(two))
        c_one = _cos(fakevec.vector(base), fakevec.vector(one))
        self.assertGreater(c_two, 0.0)
        self.assertGreater(c_one, 0.0)
        self.assertGreater(c_two, c_one)
        self.assertGreater(c_one, _cos(fakevec.vector(base),
                                       fakevec.vector("completely unrelated words")))
        # any overlap beats disjoint texts
        self.assertGreater(c_two, _cos(fakevec.vector(base),
                                       fakevec.vector("zzz yyy www")))

    def test_disjoint_texts_near_zero(self):
        a = fakevec.vector("alpha beta gamma")
        b = fakevec.vector("delta epsilon zeta")
        self.assertLess(abs(_cos(a, b)), 0.25)
        self.assertLess(_cos(a, b), config.MIN_VECTOR_SIM)

    def test_camel_and_snake_split(self):
        # StoreLoad and store_load and "store load" share tokens.
        q = fakevec.vector("store load")
        for form in ("StoreLoad", "store_load", "store-load", "Store.load"):
            self.assertGreater(_cos(q, fakevec.vector(form)), 0.0,
                               "token split failed for %r" % form)

    def test_embed_contract(self):
        vecs = fakevec.embed(["one", "two", "three"])
        self.assertEqual(3, len(vecs))
        self.assertTrue(all(len(v) == fakevec.DIM for v in vecs))
        self.assertEqual([], fakevec.embed([]))


class EmbedFakeHookTest(unittest.TestCase):
    def test_hook_returns_fake_vectors_without_model(self):
        def boom():
            raise AssertionError("model() must not be called under the hook")

        real_model = embed.model
        embed.model = boom
        old = os.environ.get("SEMANTIC_MEMORY_EMBED_FAKE")
        os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = "1"
        try:
            got = embed.embed(["store load handler", "other text"])
            self.assertEqual(got, fakevec.embed(["store load handler",
                                                 "other text"]))
        finally:
            embed.model = real_model
            if old is None:
                os.environ.pop("SEMANTIC_MEMORY_EMBED_FAKE", None)
            else:
                os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = old

    def test_fake_enabled_follows_env(self):
        old = os.environ.get("SEMANTIC_MEMORY_EMBED_FAKE")
        try:
            os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = "1"
            self.assertTrue(embed.fake_enabled())
            os.environ.pop("SEMANTIC_MEMORY_EMBED_FAKE", None)
            self.assertFalse(embed.fake_enabled())
        finally:
            if old is not None:
                os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = old


if __name__ == "__main__":
    unittest.main()