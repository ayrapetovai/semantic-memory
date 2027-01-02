import { Plugin } from "@opencode/plugin"
import { spawn } from "node:child_process"
import { appendFileSync, existsSync } from "node:fs"
import path from "node:path"
import { createRegistry } from "./bridges.mjs"
import {
  DISTILL_PROMPT,
  TOPIC_RE,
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
} from "./lib.mjs"

/**
 * Automatic memory: the dialogue is written into memory/*.md through the Python
 * bridge (python -m semantic_memory.bridge), relevant facts are added to the
 * system prompt of every model turn. The semantic-memory MCP tools stay for
 * explicit requests (facts_search, facts_add, index_*).
 *
 * The plugin instance is shared by the server, so the project directory is resolved
 * per event from the session's location. Each directory gets its own bridge: a
 * session must never read or write another project's memory.
 */

interface MemoryFact {
  topic: string
  text: string
  score?: number
  added?: string
}

interface Options {
  /** Python with semantic-memory installed (defaults to .venv/bin/python). */
  python?: string
  /** Model for distillation: {"providerID": "...", "id": "..."}; without it the session model is used. */
  model?: { providerID: string; id: string }
  /** Write facts from a model turn (LLM extraction). */
  distill?: boolean
  /** Feed recalled facts into system before each model turn. */
  inject?: boolean
  /** Write the user's turns into the chat topic. */
  captureChat?: boolean
  /** Nudge when an edit touches governed code (default: true; false disables). */
  driftAlerts?: boolean
  /** Dedup window for drift alerts: "session" | "turn" | "edit" (default: "turn"). */
  driftDedup?: "session" | "turn" | "edit"
  /** Log recall/inject/distill to server stderr (SEMANTIC_MEMORY_DEBUG=1). */
  debug?: boolean
  /** Write debug lines to this file too (the plugin's stderr is not visible to a shared server). */
  logFile?: string
  recallK?: number
  /** Topics never injected (default: chat, state). */
  excludeTopics?: string[]
  /** Minimum vector similarity for vector-only recall hits. */
  minSim?: number
  chatTopic?: string
  stateTopic?: string
  reindexTools?: string[]
}

/** Python with semantic-memory installed: option → SEMANTIC_MEMORY_PYTHON → .venv. */
function pickPython(dir: string, opt?: string): string {
  if (opt) return opt
  if (process.env.SEMANTIC_MEMORY_PYTHON) return process.env.SEMANTIC_MEMORY_PYTHON
  const unix = path.join(dir, ".venv", "bin", "python")
  if (existsSync(unix)) return unix
  const win = path.join(dir, ".venv", "Scripts", "python.exe")
  if (existsSync(win)) return win
  return "python3"
}

/** Where the semantic_memory package lives for a venv python: <root>/.venv/bin/python → <root>. */
function packageRoot(python: string): string | undefined {
  if (!path.isAbsolute(python)) return undefined
  const guess = path.resolve(python, "..", "..", "..")
  return existsSync(path.join(guess, "semantic_memory")) ? guess : undefined
}

/**
 * A session's project directory, or undefined when the server does not report one.
 * Never fall back to the plugin's own location or process.cwd(): in a shared server
 * that would read and write another project's memory. `hint` is a directory carried by
 * the event itself; it wins and replaces the cached one, so a moved session is tracked.
 */
async function directoryOf(
  ctx: any,
  sessionID: string,
  known: Map<string, string>,
  hint?: unknown,
): Promise<string | undefined> {
  if (typeof hint === "string" && hint) {
    if (sessionID) known.set(sessionID, hint)
    return hint
  }
  const cached = sessionID ? known.get(sessionID) : undefined
  if (cached) return cached
  if (!sessionID) return undefined
  try {
    const session = await ctx.session.get({ sessionID })
    const dir = session?.location?.directory
    if (typeof dir !== "string" || !dir) return undefined
    known.set(sessionID, dir)
    if (known.size > 512) {
      const oldest = known.keys().next().value
      if (oldest !== undefined) known.delete(oldest)
    }
    return dir
  } catch {
    return undefined
  }
}

export default Plugin.define({
  id: "semantic-memory",
  async setup(ctx) {
    const options = (ctx.options || {}) as Options
    // Opt-in: raw prompt capture and the per-turn distill call are noise/cost by
    // default. Injection stays on, but recall is filtered (minSim/excludeTopics).
    const distill = options.distill === true
    const inject = options.inject !== false
    const captureChat = options.captureChat === true
    const recallK = Math.max(1, Math.min(Number(options.recallK) || 5, 10))
    const minSim = Number.isFinite(Number(options.minSim)) ? Number(options.minSim) : 0.45
    const excludeTopics = (options.excludeTopics?.length ? options.excludeTopics : ["chat", "state"])
      .filter((topic) => TOPIC_RE.test(topic))
    const chatTopic = options.chatTopic && TOPIC_RE.test(options.chatTopic) ? options.chatTopic : "chat"
    const stateTopic = options.stateTopic && TOPIC_RE.test(options.stateTopic) ? options.stateTopic : "state"
    const writeTools = options.reindexTools?.length ? options.reindexTools : WRITE_TOOLS
    // P5: the drift alert defaults ON — it is bounded (3 files × 3 decisions),
    // deduped and one-shot, and fires only when editing a file that actually has
    // recorded decisions. distill/captureChat default off because they add cost
    // and noise of opt-in value; the nudge is the opposite.
    const driftAlerts = options.driftAlerts !== false
    const driftDedup =
      options.driftDedup === "session" || options.driftDedup === "edit"
        ? options.driftDedup
        : "turn"

    const debug = options.debug === true || process.env.SEMANTIC_MEMORY_DEBUG === "1"
    const log = (...args: unknown[]) => {
      if (!debug) return
      const line = `[semantic-memory] ${args.map((arg) => (typeof arg === "string" ? arg : JSON.stringify(arg))).join(" ")}`
      console.error(line)
      // a shared server swallows the plugin's stderr, so a file sink keeps it observable
      if (options.logFile) {
        try {
          appendFileSync(options.logFile, line + "\n")
        } catch {
          /* diagnostics must never break a hook */
        }
      }
    }
    const instanceDir = ctx.location?.directory

    // Bridges keyed by project directory: one server hosts sessions from many
    // locations, and a plugin instance outlives the location that loaded it, so the
    // directory is resolved per event, not here. Each directory gets its own
    // interpreter; idle ones are stopped so a long-lived server does not accumulate
    // Python processes. A dead interpreter disables memory for that directory instead
    // of hanging hooks; after a crash it restarts with backoff (max 3).
    const sessionDirs = new Map<string, string>()
    const registry = createRegistry((dir: string) => {
      // in another project the package is not next to cwd, so PYTHONPATH points at the repository
      const python = pickPython(dir, options.python)
      const root = packageRoot(python)
      // P18: the bridge rides the shared daemon instead of building its own
      // CUDA session (~3.2 GiB of VRAM on the pinned card); the pin rides
      // along in process.env like every other variable, so the daemon state
      // key matches the daemons the MCP servers use.
      const env = {
        ...process.env,
        ...(root ? { PYTHONPATH: root } : {}),
        SEMANTIC_MEMORY_EMBED_DEVICE: "daemon",
      }
      log("bridge python:", python, "for:", dir, "options:", JSON.stringify(options))
      if (instanceDir && instanceDir !== dir) log("plugin instance dir differs:", instanceDir)
      // windowsHide: without it Windows allocates a console window for the
      // spawned bridge (console app, piped stdio) titled with the python path
      return spawn(python, ["-m", "semantic_memory.bridge"],
                    { cwd: dir, env, windowsHide: true })
    }, { log })

    /**
     * Bridge calls scoped to the session's own project, or undefined when the server
     * reports no directory for it — then memory is skipped rather than guessed.
     */
    async function memoryFor(event: any, sessionID: string) {
      const dir = await directoryOf(ctx, sessionID, sessionDirs, event?.location?.directory)
      if (!dir) {
        log("no directory for session:", sessionID || "?", "memory skipped")
        return undefined
      }
      return (cmd: string, args: Record<string, unknown> = {}): Promise<any> => registry.request(dir, cmd, args)
    }

    const pending = new Map<string, MemoryFact[]>()
    const admitted = new Map<string, true>()
    function admit(key: string): boolean {
      if (admitted.has(key)) return false
      admitted.set(key, true)
      if (admitted.size > 512) {
        const oldest = admitted.keys().next().value
        if (oldest !== undefined) admitted.delete(oldest)
      }
      return true
    }
    // P5: pending <drift-alert> blocks per session — a list, because parallel
    // tool calls in one agent step must not overwrite each other — plus the
    // dedup key set and the per-session turn counter the `turn` window scopes
    // keys with (the prompt hook increments it once per user turn).
    const driftQueue = new Map<string, string[]>()
    const driftNotified = new Map<string, true>()
    const driftTurns = new Map<string, number>()
    function driftAdmit(key: string): boolean {
      if (driftNotified.has(key)) return false
      driftNotified.set(key, true)
      if (driftNotified.size > 512) {
        const oldest = driftNotified.keys().next().value
        if (oldest !== undefined) driftNotified.delete(oldest)
      }
      return true
    }
    function driftTurn(sessionID: string): number {
      const n = (driftTurns.get(sessionID) || 0) + 1
      driftTurns.set(sessionID, n)
      if (driftTurns.size > 512) {
        const oldest = driftTurns.keys().next().value
        if (oldest !== undefined) driftTurns.delete(oldest)
      }
      return n
    }
    /**
     * P5: the drift alert. Edited path(s) → one batch decisions_for query → a
     * bounded <drift-alert> block queued for the next context hook, deduped per
     * file+decision within the configured window. Nudge only: a miss or a
     * deduped hit is silence, never an error.
     */
    async function driftAfter(
      event: any,
      sessionID: string,
      call: (cmd: string, args?: Record<string, unknown>) => Promise<any>,
      toolName: string,
    ) {
      if (!sessionID) return
      const dir = await directoryOf(ctx, sessionID, sessionDirs, event?.location?.directory)
      if (!dir) return
      const paths = editedPaths(toolName, event.input ?? event.args, dir)
      if (!paths.length) return
      const view = await call("decisions_for", { paths })
      const results = (view?.results || []).filter(
        (r: any) => r && r.path && ((r.total || 0) > 0 || (r.hits || []).length > 0),
      )
      if (!results.length) {
        log("drift: ungoverned", paths.length, "path(s)")
        return
      }
      const scope =
        driftDedup === "session"
          ? sessionID
          : driftDedup === "turn"
            ? `${sessionID}#${driftTurns.get(sessionID) || 0}`
            : String(event.id ?? "")
      const fresh: any[] = []
      for (const r of results) {
        const hits = (r.hits || []).filter((h: any) => {
          if (driftDedup === "edit") return true // no dedup: every edit nudges
          return driftAdmit(driftKey(driftDedup, scope, r.path, String(h.topic), Number(h.num)))
        })
        if (hits.length) fresh.push({ ...r, hits })
      }
      if (!fresh.length) {
        log("drift: deduped in window", driftDedup)
        return
      }
      const block = formatDriftAlert(fresh)
      if (!block) return
      const queued = driftQueue.get(sessionID) || []
      queued.push(block)
      driftQueue.set(sessionID, queued)
      if (driftQueue.size > 512) {
        const oldest = driftQueue.keys().next().value
        if (oldest !== undefined) driftQueue.delete(oldest)
      }
      log("drift alert queued for:", sessionID, fresh.map((r: any) => r.path))
    }
    const controller = new AbortController()

    /** LLM extraction of facts from a dialogue fragment → memory/*.md of that project. */
    async function distillInto(event: any, sessionID: string, text: string, fallbackTopic: string) {
      if (!distill || !text.trim()) return
      const call = await memoryFor(event, sessionID)
      if (!call) return
      const safe = redact(text)
      if (safe.count) log("redacted:", safe.count)
      const prompt = DISTILL_PROMPT + safe.text.slice(0, 6000)
      const experimental = (ctx as any).experimental?.generate
      const generated = options.model && experimental
        ? await experimental.text({ model: options.model, prompt })
        : await ctx.session.generate({ sessionID, prompt })
      const facts = parseFacts(String((generated as any)?.text || ""), fallbackTopic)
      log("distill →", facts.map((fact) => `${fact.topic}: ${fact.text}`))
      for (const fact of facts) {
        const result = await call("add", { text: fact.text, topic: fact.topic })
        if (result?.added === false) log("distill → skipped duplicate", fact.topic, result.duplicate_of)
      }
    }

    // User turns: recalled facts for the turn + a bullet in the chat topic.
    await ctx.session.hook("prompt", async (event: any) => {
      try {
        const sessionID = String(event.sessionID)
        const text = String(event.prompt?.text || "").trim()
        if (!text) return
        // the `turn` dedup window scopes keys with this counter: one increment
        // per user turn, so a later turn re-nudges (P5).
        if (driftAlerts && driftDedup === "turn") driftTurn(sessionID)
        const call = await memoryFor(event, sessionID)
        if (!call) return
        log("prompt turn:", sessionID)
        if (inject) {
          const recall = await call("recall", {
            query: text.slice(0, 500), k: recallK, excludeTopics, minSim,
          })
          const facts = (recall.facts || []).filter((fact: MemoryFact) => fact.text && !isEcho(text, fact.text))
          log("recall:", facts.length, facts.map((fact) => fact.topic))
          if (facts.length) pending.set(sessionID, facts)
        }
        if (!captureChat) return
        const key = `${sessionID}\u0000${norm(text)}`
        if (!admit(key)) return // the prompt hook is not an exactly-once boundary
        const safeBullet = redact(text.slice(0, 400))
        if (safeBullet.count) log("redacted:", safeBullet.count)
        const bullet = safeBullet.text
        const dup = await call("recall", {
          query: bullet.slice(0, 200), k: 1, topic: chatTopic, minSim,
        })
        if (!(dup.facts || []).some((fact: MemoryFact) => norm(bulletText(fact.text)) === norm(bullet))) {
          log("chat bullet →", chatTopic)
          await call("add", { text: bullet, topic: chatTopic })
        }
      } catch (err) {
        console.error("[semantic-memory] prompt hook:", err)
      }
    })

    // Memory note in system for every turn of the agent loop (including continuation).
    await ctx.session.hook("context", async (event: any) => {
      const sessionID = String(event.sessionID)
      log("context turn:", sessionID, "pending:", pending.size)
      const facts = pending.get(sessionID)
      if (facts?.length) {
        event.system.push({ type: "text", text: formatMemory(facts) })
        log("inject → system:", facts.length)
      }
      const queued = driftQueue.get(sessionID)
      if (queued?.length) {
        for (const block of queued) event.system.push({ type: "text", text: block })
        driftQueue.delete(sessionID) // one-shot: injected once, then cleared
        log("drift alert → system:", queued.length)
      }
    })

    // Compaction: record the state before the transcript gets folded away.
    await ctx.session.hook("compaction", async (event: any) => {
      const sessionID = String(event.sessionID)
      void distillInto(event, sessionID, transcript(event.messages || []), stateTopic).catch((err) =>
        console.error("[semantic-memory] compaction distill:", err),
      )
    })

    // End of a turn: extract facts from the last exchange and drop the memory note.
    void (async () => {
      for await (const event of ctx.event.subscribe({
        types: ["session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"],
        signal: controller.signal,
      }) as AsyncIterable<any>) {
        const sessionID = String(event.data?.sessionID ?? event.location?.sessionID ?? "")
        // started and step events arrive too: drop the note only on a failure.
        if (event.type === "session.execution.failed" || event.type === "session.execution.interrupted") {
          if (sessionID) pending.delete(sessionID)
          continue
        }
        if (event.type !== "session.execution.succeeded") continue
        if (!sessionID) continue
        try {
          const messages = await ctx.session.context({ sessionID })
          await distillInto(event, sessionID, transcript(messages), chatTopic)
        } catch (err) {
          console.error("[semantic-memory] execution distill:", err)
        } finally {
          pending.delete(sessionID)
        }
      }
    })().catch((err) => console.error("[semantic-memory] event loop:", err))

    // Reindex the code of the project the tool just edited, and — when the edit
    // touched governed code — queue a drift-alert nudge for the next context hook.
    await ctx.tool.hook("execute.after", async (event: any) => {
      const name = String(event.tool || event.name || "")
      if (!writeTools.includes(name)) return
      if (event.status !== "completed") return
      const sessionID = String(event.sessionID || "")
      const call = await memoryFor(event, sessionID)
      if (!call) return
      await call("reindex", {}).catch(() => {})
      if (!driftAlerts) return
      await driftAfter(event, sessionID, call, name).catch((err) =>
        console.error("[semantic-memory] drift alert:", err),
      )
    })

    return () => {
      controller.abort()
      registry.stopAll()
    }
  },
})
