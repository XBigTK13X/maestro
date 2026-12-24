export function badgeClassForStatus(status) {
  const normalized = String(status || "").toLowerCase()
  if (normalized === "waiting_input") {
    return "badge badge-waiting-input"
  }
  if (normalized === "needs_input") {
    return "badge badge-needs-input"
  }
  if (normalized === "running" || normalized === "active") {
    return "badge badge-running"
  }
  if (normalized === "complete" || normalized === "completed") {
    return "badge badge-complete"
  }
  if (normalized === "failed" || normalized === "stopped") {
    return "badge badge-failed"
  }
  return "badge badge-idle"
}

export function formatTimestamp(isoString) {
  if (!isoString) {
    return "-"
  }
  const parsed = new Date(isoString)
  if (Number.isNaN(parsed.getTime())) {
    return isoString
  }
  return parsed.toLocaleString(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  })
}

function formatCurrencyDelta(amount, currency) {
  let formatted = Number(amount).toFixed(4).replace(/0+$/, "")
  if (formatted.endsWith(".")) {
    formatted += "00"
  } else {
    const decimalPart = formatted.split(".")[1] || ""
    if (decimalPart.length === 1) {
      formatted += "0"
    }
  }
  if (currency && String(currency).toUpperCase() === "USD") {
    return `$${formatted}`
  }
  if (currency) {
    return `${formatted} ${currency}`
  }
  return formatted
}

export function formatJobUsageSummary(usage) {
  if (!usage) {
    return ""
  }
  const serviceChunks = []
  const deltaList = Array.isArray(usage.delta) ? usage.delta : []
  for (const serviceItem of deltaList) {
    if (!serviceItem || !Array.isArray(serviceItem.periods)) {
      continue
    }
    const periodParts = []
    for (const periodItem of serviceItem.periods) {
      if (periodItem.before_used !== null && periodItem.before_used !== undefined
        && periodItem.after_used !== null && periodItem.after_used !== undefined) {
        if (periodItem.spent !== null && periodItem.spent !== undefined) {
          periodParts.push(`${periodItem.period} ${periodItem.before_used}% -> ${periodItem.after_used}% (+${periodItem.spent}%)`)
        } else {
          periodParts.push(`${periodItem.period} ${periodItem.before_used}% -> ${periodItem.after_used}% (reset)`)
        }
      } else if (periodItem.before_used !== null && periodItem.before_used !== undefined) {
        periodParts.push(`${periodItem.period} ${periodItem.before_used}% (start)`)
      } else if (periodItem.after_used !== null && periodItem.after_used !== undefined) {
        periodParts.push(`${periodItem.period} ${periodItem.after_used}% (end)`)
      }
    }
    if (periodParts.length > 0) {
      serviceChunks.push(`${serviceItem.service}: ${periodParts.join(" | ")}`)
    }
  }
  const balanceList = Array.isArray(usage.balance_delta) ? usage.balance_delta : []
  for (const balanceItem of balanceList) {
    if (!balanceItem || !balanceItem.service) {
      continue
    }
    if (balanceItem.before_summary && balanceItem.after_summary) {
      if (balanceItem.spent !== null && balanceItem.spent !== undefined) {
        const spentText = formatCurrencyDelta(balanceItem.spent, balanceItem.currency)
        serviceChunks.push(`${balanceItem.service}: ${balanceItem.before_summary} -> ${balanceItem.after_summary} (-${spentText})`)
      } else {
        serviceChunks.push(`${balanceItem.service}: ${balanceItem.before_summary} -> ${balanceItem.after_summary} (topped up)`)
      }
    } else if (balanceItem.before_summary) {
      serviceChunks.push(`${balanceItem.service}: ${balanceItem.before_summary} (start)`)
    } else if (balanceItem.after_summary) {
      serviceChunks.push(`${balanceItem.service}: ${balanceItem.after_summary} (end)`)
    }
  }
  return serviceChunks.join("\n")
}

export function formatCompactUsageSpent(usage) {
  if (!usage) {
    return ""
  }
  const parts = []
  const deltaList = Array.isArray(usage.delta) ? usage.delta : []
  for (const serviceItem of deltaList) {
    if (!serviceItem || !Array.isArray(serviceItem.periods)) {
      continue
    }
    for (const periodItem of serviceItem.periods) {
      if (periodItem.spent !== null && periodItem.spent !== undefined) {
        parts.push(`${periodItem.period} +${periodItem.spent}%`)
      }
    }
  }
  const balanceList = Array.isArray(usage.balance_delta) ? usage.balance_delta : []
  for (const balanceItem of balanceList) {
    if (!balanceItem || !balanceItem.service) {
      continue
    }
    if (balanceItem.spent !== null && balanceItem.spent !== undefined) {
      const spentText = formatCurrencyDelta(balanceItem.spent, balanceItem.currency)
      parts.push(`${balanceItem.service} -${spentText}`)
    }
  }
  return parts.join(" | ")
}

function createElement(tagName, className, textContent) {
  const element = document.createElement(tagName)
  if (className) {
    element.className = className
  }
  if (textContent !== undefined && textContent !== null) {
    element.textContent = String(textContent)
  }
  return element
}

export function renderProjectSelect(selectEl, repos, selectedRepoId) {
  selectEl.innerHTML = ""
  if (!repos || repos.length === 0) {
    const emptyOption = document.createElement("option")
    emptyOption.value = ""
    emptyOption.textContent = "(no projects)"
    selectEl.appendChild(emptyOption)
    return
  }
  for (const repo of repos) {
    const option = document.createElement("option")
    option.value = repo.slug
    const queuePart = repo.queued_count > 0 ? ` +${repo.queued_count}q` : ""
    const statusPart = repo.status && repo.status !== "IDLE" ? ` [${repo.status}]` : ""
    const displayName = repo.title || repo.name
    option.textContent = `${displayName}${statusPart}${queuePart}`
    option.selected = repo.slug === selectedRepoId
    selectEl.appendChild(option)
  }
}

export function renderQueuePanel(elements, queueState, callbacks) {
  const { panelEl, titleEl, pauseBannerEl, resumeBtn, listEl } = elements
  const items = queueState && Array.isArray(queueState.items) ? queueState.items : []
  const isPaused = Boolean(queueState && queueState.paused)

  if (items.length === 0 && !isPaused) {
    panelEl.classList.add("hidden")
    listEl.innerHTML = ""
    return
  }

  panelEl.classList.remove("hidden")
  titleEl.textContent = `Queued Jobs (${items.length})`
  resumeBtn.classList.toggle("hidden", !isPaused || items.length === 0)

  if (isPaused && queueState.pause_reason) {
    pauseBannerEl.classList.remove("hidden")
    pauseBannerEl.textContent = `Queue paused: ${queueState.pause_reason}`
  } else {
    pauseBannerEl.classList.add("hidden")
    pauseBannerEl.textContent = ""
  }

  listEl.innerHTML = ""
  for (let ii = 0; ii < items.length; ii += 1) {
    const job = items[ii]
    const row = createElement("div", "queue-item")
    const info = createElement("div", "queue-item-info")
    const agentLabel = `${job.runner}${job.model ? ` / ${job.model}` : ""}`
    info.appendChild(createElement("span", "mono queue-item-agent", `#${ii + 1} ${agentLabel}`))
    info.appendChild(createElement("span", "queue-item-label", job.label || job.mode))
    row.appendChild(info)

    const removeBtn = createElement("button", "btn btn-ghost btn-sm", "Remove")
    removeBtn.type = "button"
    removeBtn.addEventListener("click", () => callbacks.onRemove(job.job_id))
    row.appendChild(removeBtn)
    listEl.appendChild(row)
  }
}

export function computePromptProgress(promptFile) {
  if (!promptFile) {
    return { completed: 0, total: 0, percent: 0 }
  }
  const total = Number.isFinite(promptFile.total_prompts)
    ? Math.max(0, promptFile.total_prompts)
    : (promptFile.lines || []).filter((lineItem) => !lineItem.is_blank).length
  if (total === 0) {
    return { completed: 0, total: 0, percent: 0 }
  }
  if (promptFile.status === "COMPLETE") {
    return { completed: total, total, percent: 100 }
  }
  const remaining = Number.isFinite(promptFile.remaining_prompts)
    ? Math.max(0, Math.min(total, promptFile.remaining_prompts))
    : total
  const completed = Math.max(0, Math.min(total, total - remaining))
  const percent = Math.round((completed / total) * 100)
  return { completed, total, percent }
}

export function renderPromptProgress(elements, promptFile) {
  const { progressEl, progressTrackEl, progressFillEl, progressLabelEl } = elements
  if (!progressEl || !progressFillEl || !progressLabelEl) {
    return
  }
  if (!promptFile) {
    progressEl.classList.add("hidden")
    progressEl.classList.remove("complete")
    progressFillEl.style.width = "0%"
    if (progressTrackEl) {
      progressTrackEl.setAttribute("aria-valuenow", "0")
    }
    progressLabelEl.textContent = ""
    return
  }
  const progress = computePromptProgress(promptFile)
  const taskWord = progress.total === 1 ? "task" : "tasks"
  progressEl.classList.remove("hidden")
  progressEl.classList.toggle("complete", promptFile.status === "COMPLETE")
  progressFillEl.style.width = `${progress.percent}%`
  if (progressTrackEl) {
    progressTrackEl.setAttribute("aria-valuenow", String(progress.percent))
  }
  progressLabelEl.textContent = `${progress.completed}/${progress.total} ${taskWord}`
}

export function resolveRunPromptFile(promptFiles, runMeta) {
  if (!runMeta || !runMeta.prompt_rel_path || !Array.isArray(promptFiles)) {
    return null
  }
  return promptFiles.find((item) => item.rel_path === runMeta.prompt_rel_path) || null
}

export function renderRunPromptProgress(elements, promptFiles, runMeta) {
  const matchedFile = resolveRunPromptFile(promptFiles, runMeta)
  renderPromptProgress(elements, matchedFile)
  return matchedFile
}

export function computeVisiblePromptLines(promptFile, showAll = false, collapseThreshold = 5) {
  const lines = promptFile && Array.isArray(promptFile.lines) ? promptFile.lines : []
  if (lines.length === 0) {
    return {
      lines: [],
      hiddenCount: 0,
      hiddenPromptCount: 0,
      canCollapse: false,
      isCollapsed: false,
    }
  }
  const arrowIndex = lines.findIndex((lineItem) => lineItem.has_arrow)
  if (arrowIndex < collapseThreshold) {
    return {
      lines,
      hiddenCount: 0,
      hiddenPromptCount: 0,
      canCollapse: false,
      isCollapsed: false,
    }
  }
  let startIndex = -1
  for (let ii = arrowIndex - 1; ii >= 0; ii -= 1) {
    if (!lines[ii].is_blank) {
      startIndex = ii
      break
    }
  }
  if (startIndex <= 0) {
    return {
      lines,
      hiddenCount: 0,
      hiddenPromptCount: 0,
      canCollapse: false,
      isCollapsed: false,
    }
  }
  const hiddenLines = lines.slice(0, startIndex)
  const hiddenPromptCount = hiddenLines.filter((lineItem) => !lineItem.is_blank).length
  if (hiddenPromptCount === 0) {
    return {
      lines,
      hiddenCount: 0,
      hiddenPromptCount: 0,
      canCollapse: false,
      isCollapsed: false,
    }
  }
  if (showAll) {
    return {
      lines,
      hiddenCount: 0,
      hiddenPromptCount,
      canCollapse: true,
      isCollapsed: false,
    }
  }
  return {
    lines: lines.slice(startIndex),
    hiddenCount: startIndex,
    hiddenPromptCount,
    canCollapse: true,
    isCollapsed: true,
  }
}

export function renderPromptInspector(elements, promptFiles, selectedFileRelPath, callbacks, options = {}) {
  const {
    pathEl,
    badgeEl,
    progressEl,
    progressTrackEl,
    progressFillEl,
    progressLabelEl,
    bannerEl,
    collapseBarEl,
    toggleAllBtn,
    linesEl,
  } = elements
  const showAllPrompts = Boolean(options && options.showAllPrompts)
  linesEl.innerHTML = ""

  if (!promptFiles || promptFiles.length === 0) {
    if (pathEl) {
      pathEl.textContent = ""
    }
    if (collapseBarEl) {
      collapseBarEl.classList.add("hidden")
    }
    renderPromptProgress(
      { progressEl, progressTrackEl, progressFillEl, progressLabelEl },
      null,
    )
    badgeEl.className = "badge badge-muted"
    badgeEl.textContent = "NONE"
    bannerEl.className = "banner"
    bannerEl.textContent = "No prompt file configured for this project."
    linesEl.appendChild(createElement("div", "empty-state", "Set prompt_file in maestro.toml to get started."))
    return null
  }

  const selectedFile = promptFiles.find((item) => item.rel_path === selectedFileRelPath) || promptFiles[0]
  if (pathEl) {
    pathEl.textContent = selectedFile.rel_path
  }

  renderPromptProgress(
    { progressEl, progressTrackEl, progressFillEl, progressLabelEl },
    selectedFile,
  )

  badgeEl.className = badgeClassForStatus(selectedFile.status)
  badgeEl.textContent = `${selectedFile.status} (${selectedFile.remaining_prompts} left)`

  if (selectedFile.status === "COMPLETE") {
    bannerEl.className = "banner complete"
    bannerEl.textContent = "This prompt file is COMPLETE. Click any line to move the arrow and run it."
  } else if (selectedFile.current_line === null) {
    bannerEl.className = "banner pending"
    bannerEl.textContent = "No arrow is set yet. Click any line below to move the arrow and run it."
  } else {
    bannerEl.className = "banner hidden"
    bannerEl.textContent = ""
  }

  if (!selectedFile.lines || selectedFile.lines.length === 0) {
    if (collapseBarEl) {
      collapseBarEl.classList.add("hidden")
    }
    linesEl.appendChild(createElement("div", "empty-state", "This prompt file is empty."))
    return selectedFile
  }

  const visibility = computeVisiblePromptLines(selectedFile, showAllPrompts)
  if (collapseBarEl && toggleAllBtn) {
    collapseBarEl.classList.toggle("hidden", !visibility.canCollapse)
    if (visibility.canCollapse) {
      if (visibility.isCollapsed) {
        const promptWord = visibility.hiddenPromptCount === 1 ? "prompt" : "prompts"
        toggleAllBtn.textContent = `Show all prompts (${visibility.hiddenPromptCount} earlier ${promptWord} hidden)`
      } else {
        toggleAllBtn.textContent = "Hide earlier prompts"
      }
    }
  }

  for (const lineItem of visibility.lines) {
    const lineClasses = ["prompt-line"]
    if (lineItem.has_arrow) {
      lineClasses.push("active")
    }
    if (lineItem.is_blank) {
      lineClasses.push("blank")
    }
    const row = createElement("div", lineClasses.join(" "))
    const mainRow = createElement("div", "prompt-line-main")
    mainRow.appendChild(createElement("span", "line-num mono", lineItem.line_number))
    mainRow.appendChild(createElement("span", "line-text mono", lineItem.raw_text || " "))
    row.appendChild(mainRow)

    if (!lineItem.is_blank) {
      row.title = "Click to move arrow here and run"
      row.addEventListener("click", () => callbacks.onRunLine(selectedFile.rel_path, lineItem.line_number))
    }

    linesEl.appendChild(row)
  }

  return selectedFile
}

export function renderMarkdownViewer(elements, markdownFiles, selectedMdRelPath, callbacks) {
  const { selectEl, progressEl, checklistEl, contentEl } = elements
  selectEl.innerHTML = ""
  checklistEl.innerHTML = ""
  contentEl.textContent = ""

  if (!markdownFiles || markdownFiles.length === 0) {
    const emptyOption = document.createElement("option")
    emptyOption.value = ""
    emptyOption.textContent = "(no markdown files)"
    selectEl.appendChild(emptyOption)
    progressEl.className = "badge badge-muted"
    progressEl.textContent = "0 / 0"
    checklistEl.appendChild(createElement("div", "empty-state", "No markdown files found. Set markdown_dir in maestro.toml."))
    return null
  }

  const selectedFile = markdownFiles.find((item) => item.rel_path === selectedMdRelPath) || markdownFiles[0]

  for (const fileItem of markdownFiles) {
    const countLabel = `${fileItem.completed_items}/${fileItem.total_items}`
    const option = document.createElement("option")
    option.value = fileItem.rel_path
    option.textContent = `${fileItem.rel_path} (${countLabel} - ${fileItem.status})`
    option.selected = fileItem.rel_path === selectedFile.rel_path
    selectEl.appendChild(option)
  }

  progressEl.className = badgeClassForStatus(selectedFile.status)
  progressEl.textContent = `${selectedFile.completed_items} / ${selectedFile.total_items} (${selectedFile.status})`

  if (selectedFile.items && selectedFile.items.length > 0) {
    for (const item of selectedFile.items) {
      const label = createElement("label", item.checked ? "md-check-item checked" : "md-check-item")
      label.style.marginLeft = `${Math.min(item.indent * 8, 32)}px`
      const checkbox = document.createElement("input")
      checkbox.type = "checkbox"
      checkbox.checked = Boolean(item.checked)
      checkbox.addEventListener("change", () => {
        callbacks.onToggleCheckbox(selectedFile.rel_path, item.line_number)
      })
      label.appendChild(checkbox)
      label.appendChild(createElement("span", "md-check-text", item.text))
      checklistEl.appendChild(label)
    }
  } else {
    checklistEl.appendChild(createElement("div", "subtext", "No checklist items in this markdown file."))
  }

  contentEl.textContent = selectedFile.content || ""
  return selectedFile
}

export function renderRunHistory(container, runs, selectedRunId, onSelectRun) {
  container.innerHTML = ""
  if (!runs || runs.length === 0) {
    container.appendChild(createElement("div", "empty-state", "No jobs recorded for this project yet."))
    return
  }

  for (const run of runs) {
    const isSelected = run.run_id === selectedRunId
    const card = createElement("button", isSelected ? "run-card selected" : "run-card")
    card.type = "button"

    const topRow = createElement("div", "run-card-top")
    const runnerBadge = `${run.runner}${run.model ? ` / ${run.model}` : ""}`
    topRow.appendChild(createElement("span", "mono", runnerBadge))
    const statusLabel = run.exit_code !== null && run.exit_code !== undefined
      ? `${run.status} (${run.exit_code})`
      : run.status
    topRow.appendChild(createElement("span", badgeClassForStatus(run.status), statusLabel))
    card.appendChild(topRow)

    const locationLabel = run.prompt_rel_path
      ? `${run.prompt_rel_path}:${run.prompt_line || "?"}`
      : run.mode
    card.appendChild(createElement("div", "subtext mono", `${formatTimestamp(run.started_at)} | ${locationLabel}`))

    if (run.failure_reason) {
      card.appendChild(createElement("div", "run-card-reason", run.failure_reason))
    } else {
      const snippet = (run.prompt_text || "").slice(0, 110)
      card.appendChild(createElement("div", "repo-card-line", snippet))
    }

    const footerParts = []
    const changedCount = run.git_summary && Array.isArray(run.git_summary.changed_files)
      ? run.git_summary.changed_files.length
      : 0
    if (changedCount > 0) {
      footerParts.push(`Changed: ${changedCount}`)
    }
    const spentText = formatCompactUsageSpent(run.usage)
    if (spentText) {
      footerParts.push(`Usage: ${spentText}`)
    }
    if (footerParts.length > 0) {
      card.appendChild(createElement("div", "subtext mono", footerParts.join(" | ")))
    }

    card.addEventListener("click", () => onSelectRun(run))
    container.appendChild(card)
  }
}

export function renderRunDetailMeta(elements, metadata, isStreaming) {
  const { panelEl, titleEl, metaEl, indicatorEl, usageEl, promptEl, gitEl } = elements
  panelEl.classList.remove("hidden")
  titleEl.textContent = `${metadata.runner}${metadata.model ? ` (${metadata.model})` : ""} - ${metadata.mode}`

  const parts = [
    `id: ${metadata.run_id}`,
    `started: ${formatTimestamp(metadata.started_at)}`,
    metadata.duration_seconds !== null && metadata.duration_seconds !== undefined
      ? `duration: ${metadata.duration_seconds}s`
      : null,
    metadata.exit_code !== null && metadata.exit_code !== undefined
      ? `exit: ${metadata.exit_code}`
      : null,
    metadata.prompt_rel_path
      ? `file: ${metadata.prompt_rel_path}:${metadata.prompt_line || "?"}`
      : null,
  ].filter(Boolean)
  metaEl.textContent = parts.join(" | ")

  if (metadata.status === "waiting_input") {
    indicatorEl.className = badgeClassForStatus("waiting_input")
    indicatorEl.textContent = "WAITING_INPUT"
  } else if (metadata.status === "needs_input") {
    indicatorEl.className = badgeClassForStatus("needs_input")
    indicatorEl.textContent = "NEEDS_INPUT"
  } else {
    indicatorEl.className = badgeClassForStatus(isStreaming ? "running" : metadata.status)
    indicatorEl.textContent = isStreaming ? "LIVE" : metadata.status
  }

  if (usageEl) {
    const usageText = formatJobUsageSummary(metadata.usage)
    if (usageText) {
      usageEl.classList.remove("hidden")
      usageEl.textContent = `Usage:\n${usageText}`
    } else {
      usageEl.classList.add("hidden")
      usageEl.textContent = ""
    }
  }

  if (metadata.prompt_text) {
    promptEl.classList.remove("hidden")
    promptEl.textContent = `Prompt:\n${metadata.prompt_text}`
  } else {
    promptEl.classList.add("hidden")
  }

  const diffStat = metadata.git_summary && metadata.git_summary.diff_stat
  const statusShort = metadata.git_summary && metadata.git_summary.status_short
  const gitText = diffStat || statusShort
  if (gitText) {
    gitEl.classList.remove("hidden")
    gitEl.textContent = `Git summary:\n${gitText}`
  } else {
    gitEl.classList.add("hidden")
  }
}
