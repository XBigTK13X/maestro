async function requestJson(url, options = {}) {
  const fetchOptions = {
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  }
  const response = await fetch(url, fetchOptions)
  const rawText = await response.text()
  let parsed = null
  if (rawText) {
    try {
      parsed = JSON.parse(rawText)
    } catch (_parseError) {
      parsed = { detail: rawText }
    }
  }
  if (!response.ok) {
    const message = parsed && parsed.detail ? String(parsed.detail) : `Request failed (${response.status})`
    const apiError = new Error(message)
    apiError.status = response.status
    apiError.payload = parsed
    throw apiError
  }
  return parsed
}

export function fetchRunners() {
  return requestJson("/api/runners")
}

export function fetchUsage() {
  return requestJson("/api/usage")
}

export function reloadConfigApi() {
  return requestJson("/api/config/reload", {
    method: "POST",
  })
}

export function fetchRepos() {
  return requestJson("/api/repos")
}

export function fetchRepoState(repoId) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/state`)
}

export function fetchRuns(repoId) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/runs`)
}

export function fetchRunDetail(repoId, runId) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/runs/${encodeURIComponent(runId)}`)
}

export function advanceArrowApi(repoId, targetFile = null, advanceToNextFile = false) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/arrow/advance`, {
    method: "POST",
    body: JSON.stringify({
      target_file: targetFile,
      advance_to_next_file: advanceToNextFile,
    }),
  })
}

export function setArrowApi(repoId, relPath, lineNumber) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/arrow/set`, {
    method: "POST",
    body: JSON.stringify({
      rel_path: relPath,
      line_number: lineNumber,
    }),
  })
}

export function toggleMarkdownApi(repoId, relPath, lineNumber) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/markdown/toggle`, {
    method: "POST",
    body: JSON.stringify({
      rel_path: relPath,
      line_number: lineNumber,
    }),
  })
}

export function queueJobApi(repoId, payload) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/queue`, {
    method: "POST",
    body: JSON.stringify(payload),
  })
}

export function removeQueuedJobApi(repoId, jobId) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/queue/${encodeURIComponent(jobId)}`, {
    method: "DELETE",
  })
}

export function clearQueueApi(repoId) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/queue`, {
    method: "DELETE",
  })
}

export function resumeQueueApi(repoId) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/queue/resume`, {
    method: "POST",
  })
}

export function stopRunApi(repoId, force = true) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/stop`, {
    method: "POST",
    body: JSON.stringify({ force: Boolean(force) }),
  })
}

export function dismissRunApi(repoId) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/dismiss`, {
    method: "POST",
  })
}

export function sendRunInputApi(repoId, runId, payload) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/runs/${encodeURIComponent(runId)}/input`, {
    method: "POST",
    body: JSON.stringify(payload),
  })
}

export function interruptRunApi(repoId, runId, prompt) {
  return requestJson(`/api/repos/${encodeURIComponent(repoId)}/runs/${encodeURIComponent(runId)}/interrupt`, {
    method: "POST",
    body: JSON.stringify({ prompt }),
  })
}

export function openRunStream(repoId, runId, handlers, startOffset = 0) {
  const baseUrl = `/api/repos/${encodeURIComponent(repoId)}/runs/${encodeURIComponent(runId)}/stream`
  const streamUrl = startOffset > 0 ? `${baseUrl}?offset=${encodeURIComponent(String(startOffset))}` : baseUrl
  const source = new EventSource(streamUrl)

  source.addEventListener("meta", (event) => {
    if (handlers.onMeta) {
      handlers.onMeta(JSON.parse(event.data))
    }
  })

  source.addEventListener("log", (event) => {
    if (handlers.onLog) {
      const payload = JSON.parse(event.data)
      handlers.onLog(payload.chunk || "", payload.offset)
    }
  })

  source.addEventListener("state_change", (event) => {
    if (handlers.onStateChange) {
      handlers.onStateChange(JSON.parse(event.data))
    }
  })

  source.addEventListener("done", (event) => {
    source.close()
    if (handlers.onDone) {
      handlers.onDone(JSON.parse(event.data))
    }
  })

  source.onerror = () => {
    if (source.readyState === EventSource.CLOSED) {
      return
    }
    if (handlers.onError) {
      handlers.onError()
    }
  }

  return source
}
