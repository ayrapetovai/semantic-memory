import test from "node:test"
import assert from "node:assert/strict"
import {
  WRITE_TOOLS,
  bulletText,
  driftKey,
  editedPaths,
  formatDriftAlert,
  formatMemory,
  isEcho,
  norm,
  parseFacts,
  redact,
  transcript,
} from "../../.opencode/plugins/semantic-memory/lib.mjs"

test("norm collapses whitespace and case", () => {
  assert.equal(norm("  Hello   WORLD\n"), "hello world")
})

test("bulletText strips the topic prefix", () => {
  assert.equal(bulletText("decisions :: The limit is 10."), "The limit is 10.")
  assert.equal(bulletText("no prefix"), "no prefix")
})

test("isEcho filters the request's own text", () => {
  assert.equal(isEcho("Hybrid ranking", "decisions :: Hybrid ranking merges FTS and vector results."), true)
  assert.equal(isEcho("Cooling fan", "decisions :: The code root is cwd."), false)
})

test("parseFacts validates topics and caps the count", () => {
  const raw = '{"facts":[{"text":"Use dates","topic":"flow"},' +
    '{"text":"Bad topic","topic":"../etc"},{"text":"  "},{"text":"No topic"}]}'
  assert.deepEqual(parseFacts(raw, "chat"), [
    { text: "Use dates", topic: "flow" },
    { text: "Bad topic", topic: "chat" },
    { text: "No topic", topic: "chat" },
  ])
  assert.deepEqual(parseFacts("not json", "chat"), [])
})

test("formatMemory includes topic, date and clean bullet", () => {
  const text = formatMemory([{ topic: "flow", text: "flow :: Use dates", added: "2026-11-23" }])
  assert.match(text, /<memory>/)
  assert.match(text, /\[flow · 2026-11-23\] Use dates/)
})

test("redact masks high-confidence secrets only", () => {
  const { text, count } = redact("api_key=SUPERSECRET123 and token ghp_abcdefghijklmnopqrstuvwxyz012345")
  assert.equal(count, 2)
  assert.match(text, /api_key=\*\*\*/)
  assert.match(text, /ghp_\*\*\*/)
  assert.doesNotMatch(text, /SUPERSECRET123/)
  assert.equal(redact("ordinary decision").count, 0)
})

test("transcript keeps the last user/assistant texts", () => {
  const text = transcript([
    { type: "user", text: "old" },
    { type: "assistant", content: [{ type: "text", text: "answer" }] },
  ])
  assert.match(text, /user: old/)
  assert.match(text, /assistant: answer/)
})

test("editedPaths reads edit/write paths and relativizes absolutes", () => {
  assert.deepEqual(editedPaths("edit", { filePath: "/proj/src/app.py" }, "/proj"), ["src/app.py"])
  assert.deepEqual(editedPaths("write", { path: "src/rel.py" }, "/proj"), ["src/rel.py"])
  assert.deepEqual(editedPaths("write", { file_path: "/proj/x.py" }, "/proj"), ["x.py"])
  assert.deepEqual(editedPaths("edit", {}), [])
  assert.deepEqual(editedPaths("edit", { filePath: "  " }, "/proj"), [])
  assert.deepEqual(editedPaths("recall", { filePath: "/proj/a.py" }, "/proj"), [])
  // an absolute path outside the project stays as it is — the bridge normalizes
  assert.deepEqual(editedPaths("edit", { filePath: "/elsewhere/a.py" }, "/proj"), ["/elsewhere/a.py"])
})

test("editedPaths parses patch/apply_patch headers: multi-file, rename, dedup", () => {
  const patch = [
    "*** Begin Patch",
    "*** Update File: src/a.py",
    "@@",
    "-old",
    "+new",
    "*** Update File: src/b.py",
    "*** Move to: src/b2.py",
    "@@",
    "-x",
    "*** Add File: src/c.py",
    "+content",
    "*** Delete File: src/d.py",
    "*** Delete File: src/d.py",
    "*** End Patch",
  ].join("\n")
  assert.deepEqual(
    editedPaths("apply_patch", { patchText: patch }),
    ["src/a.py", "src/b2.py", "src/c.py", "src/d.py"],
  )
  assert.deepEqual(editedPaths("apply_patch", { patchText: "nonsense" }), [])
  assert.deepEqual(editedPaths("apply_patch", {}), [])
  // OpenCode v2.4.4 renamed apply_patch to `patch`; same patchText schema and
  // header grammar, so both names must parse identically and both stay listed.
  assert.deepEqual(
    editedPaths("patch", { patchText: patch }),
    ["src/a.py", "src/b2.py", "src/c.py", "src/d.py"],
  )
  assert.deepEqual(editedPaths("patch", { patchText: "nonsense" }), [])
  assert.deepEqual(editedPaths("patch", {}), [])
  assert.ok(WRITE_TOOLS.includes("patch") && WRITE_TOOLS.includes("apply_patch"))
})

test("formatDriftAlert carries the decisions and the boundary", () => {
  const results = [{
    path: "src/retry.py",
    total: 1,
    hits: [{
      topic: "decisions", num: 3, via: "link",
      text: "Retry with exponential backoff (base 1s, cap 30s, jitter); never a fixed sleep.",
    }],
  }]
  const block = formatDriftAlert(results)
  assert.match(block, /^<drift-alert>\n/)
  assert.match(block, /- src\/retry\.py — #decisions:3 \(link\): Retry with exponential backoff/)
  assert.match(block, /nudge, not a block/)
  assert.match(block, /decisions_for\(path="src\/retry\.py"\)/)
  assert.match(block, /\n<\/drift-alert>$/)
  assert.equal(formatDriftAlert([]), "")
  assert.equal(formatDriftAlert([{ path: "a.py", total: 0, hits: [] }]), "")
})

test("formatDriftAlert caps at 3 files and 3 decisions and truncates text", () => {
  const results = []
  for (let i = 0; i < 5; i++) {
    results.push({
      path: `f${i}.py`,
      total: 5,
      hits: Array.from({ length: 5 }, (_, j) => ({ topic: "t", num: j, via: "mention", text: `d${j}` })),
    })
  }
  const block = formatDriftAlert(results)
  assert.equal((block.match(/^- /gm) || []).length, 9) // 3 files × 3 decisions
  assert.ok(!block.includes("f3.py"))
  const long = formatDriftAlert([{
    path: "a.py", total: 1,
    hits: [{ topic: "t", num: 1, via: "link", text: "x".repeat(300) }],
  }])
  assert.ok(long.includes(`${"x".repeat(197)}...`))
  assert.ok(!long.includes("x".repeat(201)))
})

test("driftKey folds window and scope so each dedup window behaves differently", () => {
  const key = driftKey("turn", "s1#2", "src/a.py", "decisions", 3)
  assert.equal(key, driftKey("turn", "s1#2", "src/a.py", "decisions", 3))
  assert.notEqual(key, driftKey("session", "s1#2", "src/a.py", "decisions", 3))
  assert.notEqual(key, driftKey("turn", "s1#3", "src/a.py", "decisions", 3))
  assert.notEqual(key, driftKey("turn", "s1#2", "src/b.py", "decisions", 3))
  assert.notEqual(key, driftKey("turn", "s1#2", "src/a.py", "decisions", 4))
  assert.ok(key.includes("\u0000"))
})
