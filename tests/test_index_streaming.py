r"""P9 streaming index writes: chunked embedding, per-chunk commits, resume.

The stub replaces embed.embed entirely: it counts calls, can fail after N
calls (simulated interrupt) and can return a short batch (vector drop).
config.EMBED_CHUNK is patched small so the tests stay instant.
"""

import os
import shutil
import tempfile
import unittest

from semantic_memory import codeindex, config, db, embed


def _src(name, n):
    parts = []
    for i in range(n):
        parts.append(
            "def fn_%s_%d(a, b):\n"
            "    \"\"\"Doc %d.\"\"\"\n"
            "    return a + b\n" % (name, i, i))
    return "\n\n".join(parts) + "\n"


class _StubEmbed:
    """Counts embed calls; optionally fails after N or returns a short batch."""

    def __init__(self, fail_after=None, short_at=None):
        self.calls = []
        self.fail_after = fail_after
        self.short_at = short_at

    def __call__(self, texts):
        self.calls.append(list(texts))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise RuntimeError("stub: simulated interrupt")
        if self.short_at is not None and len(self.calls) == self.short_at:
            return [[0.0] * 4 for _ in texts[:-1]]
        return [[0.1] * 4 for _ in texts]


class StreamingIndexTest(unittest.TestCase):
    FILES = 12
    SYMS = 5

    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="sm-stream-")
        os.chdir(self.tmp)
        for i in range(self.FILES):
            with open(os.path.join(self.tmp, "f%02d.py" % i), "w",
                      encoding="utf-8") as f:
                f.write(_src("f%02d" % i, self.SYMS))
        self.con = db.connect(os.path.join(self.tmp, "index.db"))
        self._chunk = config.EMBED_CHUNK
        self._real_embed = embed.embed

    def tearDown(self):
        config.EMBED_CHUNK = self._chunk
        embed.embed = self._real_embed
        self.con.close()
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, stub, progress=None):
        embed.embed = stub
        return codeindex.index_paths(
            self.con, self.tmp, codeindex.iter_code(self.tmp),
            progress=progress)

    def _counts(self):
        files = self.con.execute("SELECT COUNT(*) FROM file").fetchone()[0]
        symbols = self.con.execute("SELECT COUNT(*) FROM sym").fetchone()[0]
        return files, symbols

    def test_chunked_embed_calls(self):
        # 60 texts, chunk 8 -> 7 full chunks + 1 of 4; every chunk commits.
        config.EMBED_CHUNK = 8
        stub = _StubEmbed()
        files, symbols, _ = self._run(stub)
        self.assertEqual((files, symbols), (12, 60))
        self.assertEqual(len(stub.calls), 8)
        self.assertTrue(all(len(c) <= 8 for c in stub.calls))
        self.assertEqual(sum(len(c) for c in stub.calls), 60)
        self.assertEqual(self._counts(), (12, 60))
        vecs = self.con.execute("SELECT COUNT(*) FROM sym_vec").fetchone()[0]
        self.assertEqual(vecs, 60)

    def test_partial_commit_then_resume(self):
        # Chunk ends at 10 and 20 complete files f00-f03; the third embed
        # call fails. The committed chunks are durable and the parser stamp
        # is set (fresh db, rows are this generation) so the resume run
        # skips them by hash instead of re-embedding everything.
        config.EMBED_CHUNK = 10
        stub = _StubEmbed(fail_after=2)
        with self.assertRaises(RuntimeError):
            self._run(stub)
        self.assertEqual(self._counts(), (4, 20))
        self.assertEqual(db.meta_get(self.con, codeindex.PARSER_GEN_KEY),
                         codeindex.PARSER_GEN)
        stub2 = _StubEmbed()
        files, symbols, _ = self._run(stub2)
        self.assertEqual(self._counts(), (12, 60))
        self.assertEqual(sum(len(c) for c in stub2.calls), 40)

    def test_stale_rows_not_stamped_on_interrupt(self):
        # Old-generation rows must not be claimed by the current generation
        # on an interrupted run: no stamp, the next run reparses by force.
        config.EMBED_CHUNK = 10
        self._run(_StubEmbed())
        db.meta_set(self.con, codeindex.PARSER_GEN_KEY, "0-old")
        self.con.commit()
        with self.assertRaises(RuntimeError):
            self._run(_StubEmbed(fail_after=0))
        self.assertEqual(db.meta_get(self.con, codeindex.PARSER_GEN_KEY),
                         "0-old")

    def test_short_chunk_drops_only_its_vectors(self):
        # Chunk 2 (texts 10-19 = files f02, f03) comes back short: only
        # those symbols lose their vectors; the rest keep them.
        config.EMBED_CHUNK = 10
        self._run(_StubEmbed(short_at=2))
        self.assertEqual(self._counts(), (12, 60))
        stale = codeindex.symbols_without_vectors(self.con)
        self.assertEqual(sorted(stale), ["f02.py", "f03.py"])

    def test_progress_callback(self):
        config.EMBED_CHUNK = 10
        seen = []
        self._run(_StubEmbed(), progress=lambda d, t: seen.append((d, t)))
        self.assertTrue(seen)
        self.assertEqual(seen[-1], (12, 12))
        self.assertTrue(all(t == 12 for _, t in seen))
        done = [d for d, _ in seen]
        self.assertEqual(done, sorted(done))

    def test_zero_symbol_file_indexed(self):
        # A file without symbols never enters a chunk; the flush after the
        # loop must still write it. Generation 4 adds its whole text as one
        # preamble (module) symbol: a constants-only file is searchable too.
        with open(os.path.join(self.tmp, "empty.py"), "w",
                  encoding="utf-8") as f:
            f.write("x = 1\n")
        config.EMBED_CHUNK = 10
        files, symbols, _ = self._run(_StubEmbed())
        self.assertEqual(files, 13)
        self.assertEqual(symbols, 61)  # 12×5 defs + empty.py's preamble symbol
        row = self.con.execute(
            "SELECT COUNT(*) FROM file WHERE path = 'empty.py'").fetchone()
        self.assertEqual(row[0], 1)

    def test_index_root_forwards_progress(self):
        config.EMBED_CHUNK = 10
        embed.embed = _StubEmbed()
        seen = []
        codeindex.index_root(self.con, self.tmp,
                             progress=lambda d, t: seen.append((d, t)))
        self.assertEqual(seen[-1], (12, 12))
        self.assertEqual(self._counts(), (12, 60))


if __name__ == "__main__":
    unittest.main()