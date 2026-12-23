import { badgeClassForStatus } from "/static/render.js"

const USER_INPUT_MARKER = "[USER INPUT]"
const USAGE_LOG_MARKER = "[maestro] usage "

export function isUserInputLogLine(lineText) {
  return String(lineText || "").includes(USER_INPUT_MARKER)
}

export function isUsageLogLine(lineText) {
  return String(lineText || "").startsWith(USAGE_LOG_MARKER)
}

export function canInterruptRun(repoDetail, inspectedRun) {
  if (!repoDetail || !repoDetail.active_run || !inspectedRun) {
    return false
  }
  const activeRun = repoDetail.active_run
  if (activeRun.run_id !== inspectedRun.run_id) {
    return false
  }
  return inspectedRun.status === "running" || inspectedRun.status === "waiting_input"
}

export function renderInterruptRunForm(elements, isVisible, isSubmitting = false) {
  const { formEl, inputEl, submitBtn } = elements
  if (!formEl) {
    return
  }
  formEl.classList.toggle("hidden", !isVisible)
  inputEl.disabled = !isVisible || isSubmitting
  submitBtn.disabled = !isVisible || isSubmitting
  submitBtn.textContent = isSubmitting ? "Interrupting..." : "Interrupt & Send"
}

export function resolveInteractiveRunContext(repoDetail, inspectedRun = null) {
  if (!repoDetail && !inspectedRun) {
    return null
  }
  const activeRun = repoDetail ? repoDetail.active_run : null
  if (activeRun && activeRun.status === "waiting_input") {
    return {
      mode: "WAITING_INPUT",
      run: activeRun,
      pendingPrompt: activeRun.pending_prompt || "Agent is waiting for interactive input.",
      actionSummary: activeRun.action_summary || null,
      remediationHint: activeRun.remediation_hint || null,
      suggestedActions: Array.isArray(activeRun.suggested_actions) ? activeRun.suggested_actions : [],
      isLivePty: true,
      replyTransport: "input",
    }
  }
  const targetRun = inspectedRun || (repoDetail ? repoDetail.last_run : null)
  if (!targetRun) {
    return null
  }
  if (
    targetRun.status === "needs_input"
    || (repoDetail && repoDetail.status === "NEEDS_INPUT" && repoDetail.last_run && repoDetail.last_run.status === "needs_input")
  ) {
    const needsRun = targetRun.status === "needs_input" ? targetRun : repoDetail.last_run
    return {
      mode: "NEEDS_INPUT",
      run: needsRun,
      pendingPrompt: needsRun.pending_prompt || needsRun.failure_reason || "Agent asked a follow-up question.",
      actionSummary: needsRun.action_summary || null,
      remediationHint: needsRun.remediation_hint || "Send a reply below to continue the session.",
      suggestedActions: Array.isArray(needsRun.suggested_actions) ? needsRun.suggested_actions : [],
      isLivePty: false,
      replyTransport: "input",
    }
  }
  if (targetRun.status === "failed") {
    return {
      mode: "FAILED",
      run: targetRun,
      pendingPrompt: targetRun.failure_reason || `Agent exited with code ${targetRun.exit_code ?? "?"}.`,
      actionSummary: targetRun.action_summary || null,
      remediationHint: targetRun.remediation_hint || "Send clarification below to retry or adjust runner settings.",
      suggestedActions: [],
      isLivePty: false,
      replyTransport: "input",
    }
  }
  if (targetRun.status === "completed" && targetRun.failure_reason) {
    return {
      mode: "NO_ACTION",
      run: targetRun,
      pendingPrompt: targetRun.failure_reason,
      actionSummary: targetRun.action_summary || null,
      remediationHint: targetRun.remediation_hint || "Send a follow-up instruction below if changes were expected.",
      suggestedActions: [],
      isLivePty: false,
      replyTransport: "feedback",
    }
  }
  return null
}

export function renderRepoAlertBanner(elements, promptContext) {
  const { bannerEl, titleEl, promptEl } = elements
  if (!promptContext) {
    bannerEl.classList.add("hidden")
    bannerEl.classList.remove("needs-input", "failed-alert")
    titleEl.textContent = ""
    promptEl.textContent = ""
    return
  }
  bannerEl.classList.remove("hidden")
  bannerEl.classList.toggle("needs-input", promptContext.mode === "NEEDS_INPUT" || promptContext.mode === "NO_ACTION")
  bannerEl.classList.toggle("failed-alert", promptContext.mode === "FAILED")
  if (promptContext.isLivePty) {
    titleEl.textContent = "Action required: Agent waiting for live terminal input"
  } else if (promptContext.mode === "NEEDS_INPUT") {
    titleEl.textContent = "Follow-up needed: Agent asked a question"
  } else if (promptContext.mode === "FAILED") {
    titleEl.textContent = "Agent could not complete job"
  } else {
    titleEl.textContent = "Agent finished without file changes"
  }
  promptEl.textContent = promptContext.pendingPrompt
}

export function renderInteractivePromptCard(elements, promptContext, isSubmitting = false) {
  const {
    cardEl,
    badgeEl,
    headingEl,
    modeEl,
    promptTextEl,
    summaryEl,
    hintEl,
    quickActionsEl,
    acceptBtn,
    rejectBtn,
    enterBtn,
    replyInput,
    replySendBtn,
  } = elements

  if (!promptContext) {
    cardEl.classList.add("hidden")
    cardEl.classList.remove("needs-input", "failed-card")
    return
  }

  cardEl.classList.remove("hidden")
  cardEl.classList.toggle("needs-input", promptContext.mode === "NEEDS_INPUT" || promptContext.mode === "NO_ACTION")
  cardEl.classList.toggle("failed-card", promptContext.mode === "FAILED")

  badgeEl.className = badgeClassForStatus(promptContext.mode === "NO_ACTION" ? "needs_input" : promptContext.mode)
  badgeEl.textContent = promptContext.mode === "NO_ACTION" ? "NO CHANGES" : promptContext.mode

  if (promptContext.isLivePty) {
    headingEl.textContent = "Agent Waiting for Input"
  } else if (promptContext.mode === "NEEDS_INPUT") {
    headingEl.textContent = "Agent Needs Your Reply"
  } else if (promptContext.mode === "FAILED") {
    headingEl.textContent = "Why the Agent Failed"
  } else {
    headingEl.textContent = "No Actions Taken"
  }

  const runnerName = promptContext.run && promptContext.run.runner ? promptContext.run.runner : "agent"
  if (promptContext.isLivePty) {
    modeEl.textContent = `${runnerName} | live PTY stdin`
  } else if (promptContext.replyTransport === "feedback") {
    modeEl.textContent = `${runnerName} | follow-up session`
  } else {
    modeEl.textContent = `${runnerName} | resume session`
  }

  promptTextEl.textContent = promptContext.pendingPrompt

  if (summaryEl) {
    if (promptContext.actionSummary && promptContext.actionSummary !== promptContext.pendingPrompt) {
      summaryEl.classList.remove("hidden")
      summaryEl.textContent = `Agent output: ${promptContext.actionSummary}`
    } else {
      summaryEl.classList.add("hidden")
      summaryEl.textContent = ""
    }
  }

  if (hintEl) {
    if (promptContext.remediationHint) {
      hintEl.classList.remove("hidden")
      hintEl.textContent = promptContext.remediationHint
    } else {
      hintEl.classList.add("hidden")
      hintEl.textContent = ""
    }
  }

  quickActionsEl.classList.toggle("hidden", !promptContext.isLivePty)
  acceptBtn.disabled = isSubmitting
  rejectBtn.disabled = isSubmitting
  enterBtn.disabled = isSubmitting
  replyInput.disabled = isSubmitting
  replySendBtn.disabled = isSubmitting
  if (promptContext.isLivePty) {
    replyInput.placeholder = "Type text to send to live PTY stdin..."
  } else if (promptContext.mode === "FAILED") {
    replyInput.placeholder = "Reply with guidance to retry this session..."
  } else {
    replyInput.placeholder = "Type your reply to continue this session..."
  }
}

function formatFullText(text) {
  return String(text || "").replace(/\r\n/g, "\n").trim()
}

function formatToolOutput(outputText, durationPart = "") {
  const normalized = formatFullText(outputText)
  if (!normalized.includes("\n")) {
    return `  -> ${normalized}${durationPart}`
  }
  const indented = normalized
    .split("\n")
    .map((lineText, lineIndex) => (lineIndex === 0 ? `  -> ${lineText}` : `     ${lineText}`))
    .join("\n")
  return `${indented}${durationPart}`
}

function formatFallbackValue(value) {
  if (value === null || value === undefined) {
    return ""
  }
  if (typeof value === "string") {
    return formatFullText(value)
  }
  if (Array.isArray(value) || typeof value === "object") {
    try {
      return JSON.stringify(value)
    } catch (_err) {
      return String(value)
    }
  }
  return String(value)
}

function summarizeToolInput(toolName, inputObj) {
  if (!inputObj || typeof inputObj !== "object") {
    return ""
  }
  if (Array.isArray(inputObj.steps) && inputObj.steps.length > 0) {
    const formattedSteps = inputObj.steps
      .filter((stepItem) => stepItem && typeof stepItem === "object")
      .map((stepItem) => `[${stepItem.status || "pending"}] ${stepItem.title || ""}`.trim())
    if (formattedSteps.length > 0) {
      return formattedSteps.join(" | ")
    }
  }
  const preferredKeys = [
    "toolSummary",
    "command",
    "CommandLine",
    "file_path",
    "Path",
    "path",
    "TargetFile",
    "AbsolutePath",
    "DirectoryPath",
    "SearchPath",
    "query",
    "Query",
    "description",
    "Description",
    "url",
    "Url",
    "prompt",
    "Prompt",
  ]
  for (const key of preferredKeys) {
    if (typeof inputObj[key] === "string" && inputObj[key].trim()) {
      return formatFullText(inputObj[key])
    }
  }
  if (typeof inputObj.pattern === "string") {
    return inputObj.path ? `${inputObj.pattern} (${inputObj.path})` : inputObj.pattern
  }
  if (typeof inputObj.Pattern === "string") {
    return inputObj.SearchPath ? `${inputObj.Pattern} (${inputObj.SearchPath})` : inputObj.Pattern
  }
  const keys = Object.keys(inputObj)
  if (keys.length === 0) {
    return ""
  }
  const firstKey = keys[0]
  return `${firstKey}=${formatFallbackValue(inputObj[firstKey])}`
}

function extractToolResultText(content) {
  if (typeof content === "string") {
    return content
  }
  if (Array.isArray(content)) {
    const parts = []
    for (const block of content) {
      if (block && typeof block === "object" && typeof block.text === "string") {
        parts.push(block.text)
      }
    }
    return parts.join("\n")
  }
  return ""
}

function formatAgyStreamEvent(parsed) {
  const eventName = parsed.event
  if (eventName === "init") {
    const initObj = parsed.init && typeof parsed.init === "object" ? parsed.init : {}
    const modelPart = initObj.model ? ` model=${initObj.model}` : ""
    const convId = parsed.conversation_id || initObj.conversation_id || ""
    const convPart = convId ? ` conversation=${convId}` : ""
    return [{ text: `[agy init]${modelPart}${convPart}`, kind: "meta" }]
  }

  if (eventName === "step_update" && parsed.step_update && typeof parsed.step_update === "object") {
    const step = parsed.step_update
    const stepType = step.step_type
    const stepState = String(step.state || "").toUpperCase()
    if (stepType === "user_input") {
      return []
    }
    if (stepType === "tool") {
      const toolInfo = step.tool_info && typeof step.tool_info === "object" ? step.tool_info : {}
      const toolName = step.tool_name || toolInfo.name || "tool"
      if (stepState === "ACTIVE" || stepState === "RUNNING") {
        const detail = summarizeToolInput(toolName, toolInfo.parameters)
        return [{
          text: detail ? `[tool] ${toolName}: ${detail}` : `[tool] ${toolName}`,
          kind: "tool",
        }]
      }
      if (stepState === "DONE") {
        const durationPart = typeof step.duration_seconds === "number"
          ? ` (${step.duration_seconds.toFixed(1)}s)`
          : ""
        const errVal = step.error || toolInfo.error
        if (errVal) {
          return [{
            text: `[tool error] ${toolName}: ${formatFullText(errVal)}`,
            kind: "error",
          }]
        }
        if (typeof toolInfo.output === "string" && toolInfo.output.trim()) {
          return [{
            text: formatToolOutput(toolInfo.output, durationPart),
            kind: "meta",
          }]
        }
        if (durationPart) {
          return [{ text: `  -> ${toolName} done${durationPart}`, kind: "meta" }]
        }
        return []
      }
      if (stepState === "ERROR" || stepState === "FAILED" || stepState === "CANCELLED") {
        const errVal = step.error || toolInfo.error || stepState
        return [{
          text: `[tool ${stepState.toLowerCase()}] ${toolName}: ${formatFullText(errVal)}`,
          kind: "error",
        }]
      }
      return []
    }
    if (stepType === "agent_response" || stepType === "thinking") {
      if (typeof step.text_delta === "string" && step.text_delta.length > 0) {
        return [{ text: step.text_delta, kind: "delta" }]
      }
      if (stepState === "DONE" && typeof step.duration_seconds === "number") {
        const usage = step.usage && typeof step.usage === "object" ? step.usage : null
        const thinkingPart = usage && typeof usage.thinking_tokens === "number" && usage.thinking_tokens > 0
          ? `, ${usage.thinking_tokens} thinking tokens`
          : ""
        return [{ text: `[step] ${step.duration_seconds.toFixed(1)}s${thinkingPart}`, kind: "meta" }]
      }
      return []
    }
    return []
  }

  if (eventName === "result") {
    const resultObj = parsed.result && typeof parsed.result === "object" ? parsed.result : {}
    const entries = []
    const statusVal = String(resultObj.status || "").trim()
    const statusUpper = statusVal.toUpperCase()
    if (statusUpper && statusUpper !== "SUCCESS" && statusUpper !== "OK" && statusUpper !== "COMPLETED") {
      const errMsg = resultObj.error || resultObj.message || resultObj.response || statusVal
      entries.push({ text: `[error] ${String(errMsg).trim()}`, kind: "error" })
    }
    const metaParts = []
    if (statusVal) {
      metaParts.push(statusVal.toLowerCase())
    }
    if (typeof resultObj.duration_seconds === "number") {
      metaParts.push(`${resultObj.duration_seconds.toFixed(1)}s`)
    }
    if (typeof resultObj.num_turns === "number") {
      metaParts.push(`${resultObj.num_turns} ${resultObj.num_turns === 1 ? "turn" : "turns"}`)
    }
    if (resultObj.usage && typeof resultObj.usage === "object" && typeof resultObj.usage.total_tokens === "number") {
      metaParts.push(`${resultObj.usage.total_tokens.toLocaleString()} tokens`)
    }
    if (metaParts.length > 0) {
      entries.push({ text: `[done] ${metaParts.join(" | ")}`, kind: "meta" })
    }
    return entries
  }

  if (eventName === "error") {
    const errVal = parsed.error && typeof parsed.error === "object" ? parsed.error.message : (parsed.error || parsed.message)
    return [{ text: `[error] ${errVal || "unknown error"}`, kind: "error" }]
  }

  return []
}

export function formatStreamJsonLine(lineText) {
  const trimmed = String(lineText || "").trim()
  if (!trimmed.startsWith("{") || !trimmed.endsWith("}")) {
    return null
  }
  let parsed = null
  try {
    parsed = JSON.parse(trimmed)
  } catch (_err) {
    return null
  }
  if (!parsed || typeof parsed !== "object") {
    return null
  }
  if (typeof parsed.event === "string") {
    return formatAgyStreamEvent(parsed)
  }
  if (typeof parsed.type !== "string") {
    return null
  }

  const eventType = parsed.type
  if (eventType === "system") {
    if (parsed.subtype === "init") {
      const modelPart = parsed.model ? ` model=${parsed.model}` : ""
      const sessionPart = parsed.session_id ? ` session=${parsed.session_id}` : ""
      return [{ text: `[claude init]${modelPart}${sessionPart}`, kind: "meta" }]
    }
    if (parsed.subtype === "permission_denied") {
      const toolLabel = parsed.tool_name || "tool"
      return [{ text: `[permission denied] ${toolLabel}`, kind: "error" }]
    }
    return []
  }

  if (eventType === "assistant" && parsed.message && typeof parsed.message === "object") {
    const content = parsed.message.content
    if (typeof content === "string" && content.trim()) {
      return [{ text: content.trim(), kind: "normal" }]
    }
    if (Array.isArray(content)) {
      const entries = []
      for (const block of content) {
        if (!block || typeof block !== "object") {
          continue
        }
        if (block.type === "text" && typeof block.text === "string" && block.text.trim()) {
          entries.push({ text: block.text.trim(), kind: "normal" })
        } else if (block.type === "tool_use") {
          const toolName = block.name || "tool"
          const detail = summarizeToolInput(toolName, block.input)
          entries.push({
            text: detail ? `[tool] ${toolName}: ${detail}` : `[tool] ${toolName}`,
            kind: "tool",
          })
        }
      }
      return entries
    }
    return []
  }

  if (eventType === "user" && parsed.message && typeof parsed.message === "object") {
    const content = parsed.message.content
    if (!Array.isArray(content)) {
      return []
    }
    const entries = []
    for (const block of content) {
      if (!block || typeof block !== "object" || block.type !== "tool_result") {
        continue
      }
      const rawText = extractToolResultText(block.content)
      if (block.is_error) {
        entries.push({
          text: `[tool error] ${formatFullText(rawText || "command failed")}`,
          kind: "error",
        })
      } else if (rawText.trim()) {
        entries.push({
          text: formatToolOutput(rawText),
          kind: "meta",
        })
      }
    }
    return entries
  }

  if (eventType === "result") {
    const entries = []
    const metaParts = []
    if (parsed.subtype) {
      metaParts.push(String(parsed.subtype))
    }
    if (typeof parsed.duration_ms === "number") {
      metaParts.push(`${(parsed.duration_ms / 1000).toFixed(1)}s`)
    }
    if (typeof parsed.total_cost_usd === "number") {
      metaParts.push(`$${parsed.total_cost_usd.toFixed(4)}`)
    }
    if (parsed.is_error && typeof parsed.result === "string" && parsed.result.trim()) {
      entries.push({ text: `[error] ${parsed.result.trim()}`, kind: "error" })
    }
    if (metaParts.length > 0) {
      entries.push({ text: `[done] ${metaParts.join(" | ")}`, kind: "meta" })
    }
    return entries
  }

  if (eventType === "control_request" && parsed.request && typeof parsed.request === "object") {
    if (parsed.request.subtype === "can_use_tool") {
      const toolName = parsed.request.tool_name || "tool"
      const detail = summarizeToolInput(toolName, parsed.request.input)
      return [{
        text: detail ? `[approval requested] Allow ${toolName}: ${detail}` : `[approval requested] Allow ${toolName}?`,
        kind: "tool",
      }]
    }
    return []
  }

  if (eventType === "step_start") {
    const sessionPart = parsed.sessionID ? ` session=${parsed.sessionID}` : ""
    return [{ text: `[opencode step]${sessionPart}`, kind: "meta" }]
  }

  if (eventType === "text") {
    const part = parsed.part && typeof parsed.part === "object" ? parsed.part : null
    const textVal = (part && typeof part.text === "string" ? part.text : parsed.text) || ""
    if (textVal.trim()) {
      return [{ text: textVal.trim(), kind: "normal" }]
    }
    return []
  }

  if (eventType === "tool_use") {
    const part = parsed.part && typeof parsed.part === "object" ? parsed.part : {}
    const state = part.state && typeof part.state === "object" ? part.state : {}
    const toolName = part.tool || parsed.tool || "tool"
    const detail = summarizeToolInput(toolName, state.input)
    const entries = [{
      text: detail ? `[tool] ${toolName}: ${detail}` : `[tool] ${toolName}`,
      kind: "tool",
    }]
    if (state.status === "error" || state.error) {
      entries.push({
        text: `[tool error] ${toolName}: ${formatFullText(state.error || "command failed")}`,
        kind: "error",
      })
    } else if (typeof state.output === "string" && state.output.trim()) {
      entries.push({
        text: formatToolOutput(state.output),
        kind: "meta",
      })
    }
    return entries
  }

  if (eventType === "step_finish") {
    const part = parsed.part && typeof parsed.part === "object" ? parsed.part : {}
    const metaParts = []
    if (part.reason) {
      metaParts.push(String(part.reason))
    }
    if (typeof part.cost === "number" && part.cost > 0) {
      metaParts.push(`$${part.cost.toFixed(4)}`)
    }
    if (part.tokens && typeof part.tokens === "object") {
      const totalTokens = (Number(part.tokens.input) || 0) + (Number(part.tokens.output) || 0)
      if (totalTokens > 0) {
        metaParts.push(`${totalTokens.toLocaleString()} tokens`)
      }
    }
    if (metaParts.length > 0) {
      return [{ text: `[done] ${metaParts.join(" | ")}`, kind: "meta" }]
    }
    return []
  }

  if (eventType === "session") {
    const sessionPart = parsed.id ? ` session=${parsed.id}` : ""
    return [{ text: `[pi session]${sessionPart}`, kind: "meta" }]
  }

  if (eventType === "message_update") {
    const msgEvent = parsed.assistantMessageEvent && typeof parsed.assistantMessageEvent === "object"
      ? parsed.assistantMessageEvent
      : null
    if (msgEvent && msgEvent.type === "text_delta" && typeof msgEvent.delta === "string" && msgEvent.delta.length > 0) {
      return [{ text: msgEvent.delta, kind: "delta" }]
    }
    return []
  }

  if (eventType === "tool_execution_start") {
    const toolName = parsed.toolName || "tool"
    const detail = summarizeToolInput(toolName, parsed.args)
    return [{
      text: detail ? `[tool] ${toolName}: ${detail}` : `[tool] ${toolName}`,
      kind: "tool",
    }]
  }

  if (eventType === "tool_execution_end") {
    const toolName = parsed.toolName || "tool"
    const resultObj = parsed.result && typeof parsed.result === "object" ? parsed.result : null
    const rawText = resultObj
      ? extractToolResultText(resultObj.content)
      : (typeof parsed.result === "string" ? parsed.result : "")
    if (parsed.isError) {
      return [{
        text: `[tool error] ${toolName}: ${formatFullText(rawText || "command failed")}`,
        kind: "error",
      }]
    }
    if (rawText.trim()) {
      return [{
        text: formatToolOutput(rawText),
        kind: "meta",
      }]
    }
    return []
  }

  if (eventType === "message_end" && parsed.message && typeof parsed.message === "object") {
    const msg = parsed.message
    if (msg.role !== "assistant") {
      return []
    }
    const entries = []
    if (msg.stopReason === "error" && typeof msg.errorMessage === "string" && msg.errorMessage.trim()) {
      entries.push({ text: `[error] ${msg.errorMessage.trim()}`, kind: "error" })
    }
    const metaParts = []
    if (msg.stopReason && msg.stopReason !== "toolUse") {
      metaParts.push(String(msg.stopReason))
    }
    if (msg.usage && typeof msg.usage === "object") {
      const costObj = msg.usage.cost && typeof msg.usage.cost === "object" ? msg.usage.cost : null
      if (costObj && typeof costObj.total === "number" && costObj.total > 0) {
        metaParts.push(`$${costObj.total.toFixed(4)}`)
      }
      const totalTokens = Number(msg.usage.totalTokens)
        || ((Number(msg.usage.input) || 0) + (Number(msg.usage.output) || 0))
      if (totalTokens > 0 && msg.stopReason !== "toolUse") {
        metaParts.push(`${totalTokens.toLocaleString()} tokens`)
      }
    }
    if (metaParts.length > 0) {
      entries.push({ text: `[done] ${metaParts.join(" | ")}`, kind: "meta" })
    }
    return entries
  }

  if (eventType === "error") {
    const errVal = parsed.error && typeof parsed.error === "object" ? parsed.error.message : (parsed.error || parsed.message)
    return [{ text: `[error] ${errVal || "unknown error"}`, kind: "error" }]
  }

  return []
}

function classNameForLogKind(kind) {
  if (kind === "user") {
    return "log-line log-line-user-input"
  }
  if (kind === "usage") {
    return "log-line log-line-usage"
  }
  if (kind === "tool") {
    return "log-line log-line-tool"
  }
  if (kind === "error") {
    return "log-line log-line-error"
  }
  if (kind === "meta") {
    return "log-line log-line-meta"
  }
  return "log-line"
}

export function renderLogViewer(container, rawLogText) {
  container.innerHTML = ""
  if (!rawLogText) {
    container.textContent = "(empty log)"
    return
  }
  const normalized = String(rawLogText).replace(/\r\n/g, "\n")
  const lines = normalized.split("\n")
  const fragment = document.createDocumentFragment()
  let pendingDeltaText = ""
  let sawStructuredJson = false

  function flushPendingDelta() {
    if (!pendingDeltaText) {
      return
    }
    const lineSpan = document.createElement("span")
    lineSpan.className = classNameForLogKind("normal")
    lineSpan.textContent = pendingDeltaText.endsWith("\n") ? pendingDeltaText : `${pendingDeltaText}\n`
    fragment.appendChild(lineSpan)
    pendingDeltaText = ""
  }

  for (let ii = 0; ii < lines.length; ii += 1) {
    const lineText = lines[ii]
    const isLastLine = ii === lines.length - 1
    if (isLastLine && lineText === "") {
      continue
    }
    if (isLastLine && !normalized.endsWith("\n") && sawStructuredJson && lineText.trim().startsWith("{")) {
      continue
    }
    const formattedEntries = formatStreamJsonLine(lineText)
    if (formattedEntries !== null) {
      sawStructuredJson = true
      for (const entry of formattedEntries) {
        if (entry.kind === "delta") {
          pendingDeltaText += entry.text
          continue
        }
        flushPendingDelta()
        const lineSpan = document.createElement("span")
        lineSpan.className = classNameForLogKind(entry.kind)
        lineSpan.textContent = `${entry.text}\n`
        fragment.appendChild(lineSpan)
      }
      continue
    }
    flushPendingDelta()
    const lineSpan = document.createElement("span")
    if (isUserInputLogLine(lineText)) {
      lineSpan.className = classNameForLogKind("user")
    } else if (isUsageLogLine(lineText)) {
      lineSpan.className = classNameForLogKind("usage")
    } else {
      lineSpan.className = classNameForLogKind("normal")
    }
    lineSpan.textContent = `${lineText}\n`
    fragment.appendChild(lineSpan)
  }
  flushPendingDelta()
  container.appendChild(fragment)
}

const AUDIT_LINE_REGEX = /^\[[^\]]+\]\s+\[USER INPUT\]|^\[maestro\]/
const FOOTER_METADATA_REGEX = /^(?:tokens?\s+used|[\d,]+(?:\s+tokens?)?|(?:session|thread|conversation)[_\s-]?id\s*[:=].*|cost\s*[:=].*|duration\s*[:=].*|-{3,}|={3,})$/i

export function extractFinalOutputBlock(rawLogText) {
  if (!rawLogText) {
    return ""
  }
  const normalized = String(rawLogText).replace(/\r\n/g, "\n")
  const lines = normalized.split("\n")

  let sawStructuredJson = false
  let finalResultText = ""
  let textAfterLastTool = []
  let pendingAgentDelta = ""

  function flushAgentDelta() {
    const trimmedDelta = pendingAgentDelta.trim()
    if (trimmedDelta) {
      textAfterLastTool.push(trimmedDelta)
    }
    pendingAgentDelta = ""
  }

  function resetAfterTool() {
    pendingAgentDelta = ""
    textAfterLastTool = []
  }

  for (let ii = 0; ii < lines.length; ii += 1) {
    const trimmed = lines[ii].trim()
    if (!trimmed.startsWith("{") || !trimmed.endsWith("}")) {
      continue
    }
    let parsed = null
    try {
      parsed = JSON.parse(trimmed)
    } catch (_err) {
      continue
    }
    if (!parsed || typeof parsed !== "object") {
      continue
    }

    if (typeof parsed.event === "string") {
      sawStructuredJson = true
      if (parsed.event === "step_update" && parsed.step_update && typeof parsed.step_update === "object") {
        const step = parsed.step_update
        if (step.step_type === "tool") {
          resetAfterTool()
        } else if (step.step_type === "agent_response") {
          if (typeof step.text_delta === "string" && step.text_delta.length > 0) {
            pendingAgentDelta += step.text_delta
          }
          if (String(step.state || "").toUpperCase() === "DONE") {
            flushAgentDelta()
          }
        }
      } else if (parsed.event === "result" && parsed.result && typeof parsed.result === "object") {
        flushAgentDelta()
        if (typeof parsed.result.response === "string" && parsed.result.response.trim()) {
          finalResultText = parsed.result.response.trim()
        }
      }
      continue
    }

    if (typeof parsed.type !== "string") {
      continue
    }
    sawStructuredJson = true

    if (parsed.type === "assistant" && parsed.message && typeof parsed.message === "object") {
      const content = parsed.message.content
      if (typeof content === "string" && content.trim()) {
        textAfterLastTool.push(content.trim())
      } else if (Array.isArray(content)) {
        for (const block of content) {
          if (!block || typeof block !== "object") {
            continue
          }
          if (block.type === "tool_use") {
            resetAfterTool()
          } else if (block.type === "text" && typeof block.text === "string" && block.text.trim()) {
            textAfterLastTool.push(block.text.trim())
          }
        }
      }
    } else if (parsed.type === "user" && parsed.message && typeof parsed.message === "object") {
      if (Array.isArray(parsed.message.content) && parsed.message.content.some((block) => block && block.type === "tool_result")) {
        resetAfterTool()
      }
    } else if (parsed.type === "control_request") {
      resetAfterTool()
    } else if (parsed.type === "result") {
      if (typeof parsed.result === "string" && parsed.result.trim()) {
        finalResultText = parsed.result.trim()
      }
    } else if (parsed.type === "tool_use") {
      resetAfterTool()
    } else if (parsed.type === "text") {
      const part = parsed.part && typeof parsed.part === "object" ? parsed.part : null
      const textVal = (part && typeof part.text === "string" ? part.text : parsed.text) || ""
      if (textVal.trim()) {
        textAfterLastTool.push(textVal.trim())
      }
    } else if (parsed.type === "tool_execution_start" || parsed.type === "tool_execution_end") {
      resetAfterTool()
    } else if (parsed.type === "message_update") {
      const msgEvent = parsed.assistantMessageEvent && typeof parsed.assistantMessageEvent === "object"
        ? parsed.assistantMessageEvent
        : null
      if (msgEvent && msgEvent.type === "text_delta" && typeof msgEvent.delta === "string" && msgEvent.delta.length > 0) {
        pendingAgentDelta += msgEvent.delta
      }
    } else if (parsed.type === "message_end" && parsed.message && typeof parsed.message === "object") {
      if (parsed.message.role === "assistant") {
        flushAgentDelta()
        if (textAfterLastTool.length === 0) {
          const content = parsed.message.content
          if (typeof content === "string" && content.trim()) {
            textAfterLastTool.push(content.trim())
          } else if (Array.isArray(content)) {
            for (const block of content) {
              if (block && typeof block === "object" && block.type === "text" && typeof block.text === "string" && block.text.trim()) {
                textAfterLastTool.push(block.text.trim())
              }
            }
          }
        }
      }
    } else if (parsed.type === "item.completed" && parsed.item && typeof parsed.item === "object") {
      if (parsed.item.type === "agent_message" || parsed.item.type === "assistant_message") {
        if (typeof parsed.item.text === "string" && parsed.item.text.trim()) {
          textAfterLastTool.push(parsed.item.text.trim())
        }
      } else if (parsed.item.type === "command_execution" || parsed.item.type === "mcp_tool_call" || parsed.item.type === "file_change") {
        resetAfterTool()
      }
    }
  }

  if (sawStructuredJson) {
    flushAgentDelta()
    const combinedText = textAfterLastTool.join("\n\n").trim()
    if (combinedText) {
      return combinedText
    }
    return finalResultText
  }

  const cleanedLines = []
  for (let ii = 0; ii < lines.length; ii += 1) {
    if (AUDIT_LINE_REGEX.test(lines[ii].trim())) {
      continue
    }
    cleanedLines.push(lines[ii])
  }

  while (cleanedLines.length > 0) {
    const tail = cleanedLines[cleanedLines.length - 1].trim()
    if (!tail || FOOTER_METADATA_REGEX.test(tail)) {
      cleanedLines.pop()
      continue
    }
    break
  }

  let splitIndex = -1
  for (let ii = 0; ii < cleanedLines.length; ii += 1) {
    const trimmedLine = cleanedLines[ii].trim()
    if (/^codex$/i.test(trimmedLine) || trimmedLine.startsWith("[tool]")) {
      splitIndex = ii
    }
  }

  const targetLines = splitIndex >= 0 ? cleanedLines.slice(splitIndex + 1) : cleanedLines
  return targetLines.join("\n").trim()
}
