// Pure helpers shared by the plugin and tests/plugin/lib.test.mjs.
// Kept as .mjs so Node's built-in test runner can import them without a TS loader.

export const TOPIC_RE = /^[A-Za-z0-9_-]+$/
export const WRITE_TOOLS = ["edit", "write", "apply_patch", "patch"]
export const DISTILL_PROMPT =
  "From the dialogue fragment extract 0-3 facts for the long-term memory of the " +
  "project: decisions, agreements, parameters, constraints. Answer with JSON only, " +
  'no explanation: {"facts":[{"text":"...","topic":"..."}]}. ' +
  'topic — a short file name ([A-Za-z0-9_-]+). If there are no facts — {"facts":[]}.\n\n'

export function norm(text) {
  return String(text ?? "").toLowerCase().replace(/\s+/g, " ").trim()
}

/** "topic :: bullet" from recalled → only the bullet text. */
export function bulletText(text) {
  const i = String(text ?? "").indexOf(" :: ")
  return i >= 0 ? String(text).slice(i + 4) : String(text ?? "")
}

/** Echo of the current request: recall returns the bullet written from this same text. */
export function isEcho(query, fact) {
  const q = norm(query)
  const f = norm(bulletText(fact))
  return !!q && (f === q || f.includes(q))
}

export function formatMemory(facts) {
  const lines = (facts || [])
    .map((f) => {
      const date = f.added ? ` · ${f.added}` : ""
      return `- [${f.topic}${date}] ${bulletText(f.text)}`
    })
    .join("\n")
  return (
    "<memory>\n" +
    "Relevant facts from the project memory (memory/*.md). Rely on them; write new " +
    "decisions with the facts_add MCP tool or leave them to the plugin.\n" +
    lines +
    "\n</memory>"
  )
}

/** V2 messages: {type:"user", text} and {type:"assistant", content:[{type:"text"}]}. */
export function messageText(msg) {
  if (typeof msg?.text === "string") return msg.text
  const items = Array.isArray(msg?.content) ? msg.content : Array.isArray(msg?.parts) ? msg.parts : []
  return items
    .filter((item) => item?.type === "text")
    .map((item) => String(item.text || ""))
    .join("\n")
}

/** Tail of the user/assistant dialogue used for fact extraction. */
export function transcript(messages) {
  const lines = []
  for (const msg of (messages || []).slice(-6)) {
    const role = msg?.type ?? msg?.role
    if (role !== "user" && role !== "assistant") continue
    const text = messageText(msg)
    if (text.trim()) lines.push(`${role}: ${text.slice(0, 1200)}`)
  }
  return lines.join("\n")
}

/** Model answer {"facts":[{text,topic}]} → validated facts. */
export function parseFacts(raw, fallbackTopic) {
  const match = String(raw ?? "").match(/\{[\s\S]*\}/)
  if (!match) return []
  let obj
  try {
    obj = JSON.parse(match[0])
  } catch {
    return []
  }
  if (!Array.isArray(obj.facts)) return []
  return obj.facts
    .filter((fact) => typeof fact?.text === "string" && fact.text.trim())
    .slice(0, 3)
    .map((fact) => ({
      text: String(fact.text).trim().slice(0, 400),
      topic: typeof fact.topic === "string" && TOPIC_RE.test(fact.topic) ? fact.topic : fallbackTopic,
    }))
}

// High-confidence secrets only: a false positive costs a masked word, a false
// negative leaks a credential into a prompt or memory/*.md.
const SECRETS = [
  [/(api[_-]?key|access[_-]?token|secret|password|passwd)\s*[:=]\s*\S+/gi, "$1=***"],
  [/\bsk-[A-Za-z0-9_-]{8,}/g, "sk-***"],
  [/\bghp_[A-Za-z0-9]{20,}/g, "ghp_***"],
  [/\bAKIA[0-9A-Z]{16}\b/g, "AKIA***"],
  [/\bBearer\s+[A-Za-z0-9._-]{10,}/gi, "Bearer ***"],
  [/\b[A-Fa-f0-9]{40,}\b/g, "***"],
]

/** Mask secrets in text before it is sent to a model or written to memory. */
export function redact(text) {
  let out = String(text ?? "")
  let count = 0
  for (const [rx, repl] of SECRETS) {
    rx.lastIndex = 0
    const matches = out.match(rx)
    if (!matches) continue
    count += matches.length
    out = out.replace(rx, repl)
  }
  return { text: out, count }
}

// ---- P5: drift alerts on edit ------------------------------------------------

const ABS_PATH_RE = /^(\/|[A-Za-z]:[\\/])/

/** Absolute → project-relative under projectDir; anything else passes through. */
function relativize(p, projectDir) {
  if (!ABS_PATH_RE.test(p)) return p
  if (!projectDir) return p
  const dir = String(projectDir).replace(/\\/g, "/").replace(/\/+$/, "")
  const file = p.replace(/\\/g, "/")
  if (dir && file.toLowerCase().startsWith(dir.toLowerCase() + "/")) {
    return file.slice(dir.length + 1)
  }
  return p
}

/**
 * Project-relative paths a write-tool call touched ([] for any other tool or an
 * unparseable patch). edit/write carry `filePath` in the shipped schema (described
 * absolute; a newer core variant uses `path`, hence the defensive fallbacks) — an
 * absolute path is relativized against the session's project directory, because
 * the index and decisions_for work project-relative. patch/apply_patch headers
 * are already project-relative; `*** Move to:` renames alert on the post-rename
 * path. Downstream caps still apply: the bridge checks at most 10 paths, the
 * alert at most 3 files.
 */
export function editedPaths(toolName, input, projectDir) {
  const inp = input && typeof input === "object" ? input : {}
  if (toolName === "edit" || toolName === "write") {
    const raw = inp.filePath ?? inp.path ?? inp.file_path
    if (typeof raw !== "string" || !raw.trim()) return []
    return [relativize(raw.trim(), projectDir)]
  }
  // "patch" is the tool name since OpenCode v2.4.4 renamed apply_patch; the
  // schema (patchText) and the header grammar are unchanged, both names parse.
  if (toolName === "apply_patch" || toolName === "patch") {
    const text = typeof inp.patchText === "string" ? inp.patchText : ""
    const out = []
    const seen = new Set()
    let pending = null
    const flush = () => {
      if (pending && !seen.has(pending)) {
        seen.add(pending)
        out.push(pending)
      }
      pending = null
    }
    for (const line of text.split("\n")) {
      let m = line.match(/^\*\*\* (?:Update|Add|Delete) File: (.+)$/)
      if (m) {
        flush()
        pending = m[1].trim()
        continue
      }
      m = line.match(/^\*\*\* Move to: (.+)$/)
      if (m && pending) {
        pending = m[1].trim() // a rename alerts on the post-rename path
        continue
      }
      if (line.startsWith("*** ") || line.startsWith("@@")) flush()
    }
    flush()
    return out
  }
  return []
}

/**
 * The `<drift-alert>` block: bounded (≤ 3 files × ≤ 3 decisions, ~200-char
 * bullets), nudge-only, carrying its own boundary. `results` is the bridge
 * `decisions_for` response's results list; empty string when nothing is governed.
 */
export function formatDriftAlert(results, opts) {
  const maxFiles = opts?.maxFiles ?? 3
  const maxDecisions = opts?.maxDecisions ?? 3
  const list = (results || [])
    .filter((r) => r && r.path && ((r.total || 0) > 0 || (r.hits || []).length))
    .slice(0, maxFiles)
  if (!list.length) return ""
  const lines = []
  for (const r of list) {
    for (const h of (r.hits || []).slice(0, maxDecisions)) {
      const text = String(h?.text ?? "").replace(/\s+/g, " ").trim()
      const cut = text.length > 200 ? `${text.slice(0, 197)}...` : text
      lines.push(`- ${r.path} — #${h?.topic}:${h?.num} (${h?.via || "?"}): ${cut}`)
    }
  }
  const quoted = list.map((r) => JSON.stringify(r.path)).join(", ")
  const tail =
    list.length === 1
      ? `Full picture: decisions_for(path=${JSON.stringify(list[0].path)}) or review_brief(paths=[${JSON.stringify(list[0].path)}]).`
      : `Full picture: review_brief(paths=[${quoted}]) or decisions_for per file.`
  return (
    "<drift-alert>\n" +
    "Your edit touched governed code. Recorded decisions for the file(s) you changed — check your edit honors them:\n" +
    lines.join("\n") +
    "\nThis is a nudge, not a block. Superseded/archived decisions never govern.\n" +
    tail +
    "\n</drift-alert>"
  )
}

/**
 * The dedup key for one file+decision. Folding the window scope into the key is
 * what makes each `driftDedup` value behave differently (P5.3): the sessionID
 * for `session`, the per-turn scope for `turn`, the callID for `edit` (which
 * skips dedup entirely).
 */
export function driftKey(window, scope, filePath, topic, num) {
  return [window, scope, filePath, `${topic}:${num}`].join("\u0000")
}
