import {
  advanceArrowApi,
  clearQueueApi,
  dismissRunApi,
  fetchRepos,
  fetchRepoState,
  fetchRunDetail,
  fetchRunners,
  fetchRuns,
  openRunStream,
  queueJobApi,
  reloadConfigApi,
  removeQueuedJobApi,
  resumeQueueApi,
  sendRunInputApi,
  setArrowApi,
  stopRunApi,
  toggleMarkdownApi,
} from "/static/api.js"
import {
  renderInteractivePromptCard,
  renderLogViewer,
  renderRepoAlertBanner,
  resolveInteractiveRunContext,
} from "/static/interactive.js"
import {
  badgeClassForStatus,
  renderMarkdownViewer,
  renderProjectSelect,
  renderPromptInspector,
  renderQueuePanel,
  renderRunDetailMeta,
  renderRunHistory,
} from "/static/render.js"

const NOTIFY_STORAGE_KEY = "maestro_notifications_enabled"
const PROJECT_STORAGE_KEY = "maestro_selected_project"
const VIEW_STORAGE_KEY = "maestro_active_view"
const VALID_VIEWS = new Set(["prompts", "markdown", "run", "jobs"])

function loadSavedView() {
  const saved = localStorage.getItem(VIEW_STORAGE_KEY)
  return saved && VALID_VIEWS.has(saved) ? saved : "prompts"
}

const state = {
  runners: [],
  repos: [],
  selectedRepoId: localStorage.getItem(PROJECT_STORAGE_KEY) || null,
  repoDetail: null,
  selectedPromptFile: null,
  selectedMarkdownFile: null,
  tappedLineNumber: null,
  runs: [],
  selectedRunId: null,
  inspectedRunMeta: null,
  activeView: loadSavedView(),
  eventSource: null,
  rawLogBuffer: "",
  isSendingInput: false,
  notificationsEnabled: localStorage.getItem(NOTIFY_STORAGE_KEY) !== "false",
}

const dom = {
  notifyToggleBtn: document.getElementById("notify-toggle-btn"),
  reloadConfigBtn: document.getElementById("reload-config-btn"),
  refreshAllBtn: document.getElementById("refresh-all-btn"),
  selectedRepoStatus: document.getElementById("selected-repo-status"),
  projectSelect: document.getElementById("project-select"),
  viewSelect: document.getElementById("view-select"),
  markdownFilePickerWrap: document.getElementById("markdown-file-picker-wrap"),
  markdownFileSelect: document.getElementById("markdown-file-select"),
  promptFilePath: document.getElementById("prompt-file-path"),
  toast: document.getElementById("toast"),
  emptyProjectState: document.getElementById("empty-project-state"),
  workspace: document.getElementById("workspace"),
  selectedRepoName: document.getElementById("selected-repo-name"),
  selectedRepoPath: document.getElementById("selected-repo-path"),
  repoAlertBanner: document.getElementById("repo-alert-banner"),
  repoAlertTitle: document.getElementById("repo-alert-title"),
  repoAlertPrompt: document.getElementById("repo-alert-prompt"),
  repoAlertJumpBtn: document.getElementById("repo-alert-jump-btn"),
  repoAlertDismissBtn: document.getElementById("repo-alert-dismiss-btn"),
  runnerSelect: document.getElementById("runner-select"),
  modelSelect: document.getElementById("model-select"),
  moveForwardBtn: document.getElementById("move-forward-btn"),
  runCurrentBtn: document.getElementById("run-current-btn"),
  advanceRunBtn: document.getElementById("advance-run-btn"),
  viewJobsBtn: document.getElementById("view-jobs-btn"),
  stopRunBtn: document.getElementById("stop-run-btn"),
  feedbackForm: document.getElementById("feedback-form"),
  feedbackInput: document.getElementById("feedback-input"),
  continueSessionCheckbox: document.getElementById("continue-session-checkbox"),
  runFeedbackBtn: document.getElementById("run-feedback-btn"),
  queuePanel: document.getElementById("queue-panel"),
  queueTitle: document.getElementById("queue-title"),
  queuePauseBanner: document.getElementById("queue-pause-banner"),
  resumeQueueBtn: document.getElementById("resume-queue-btn"),
  clearQueueBtn: document.getElementById("clear-queue-btn"),
  queueList: document.getElementById("queue-list"),
  viewPanels: {
    prompts: document.getElementById("view-prompts"),
    markdown: document.getElementById("view-markdown"),
    run: document.getElementById("view-run"),
    jobs: document.getElementById("view-jobs"),
  },
  promptFileBadge: document.getElementById("prompt-file-badge"),
  promptBanner: document.getElementById("prompt-banner"),
  promptLines: document.getElementById("prompt-lines"),
  markdownProgressBadge: document.getElementById("markdown-progress-badge"),
  markdownChecklist: document.getElementById("markdown-checklist"),
  markdownContent: document.getElementById("markdown-content"),
  killRunBtn: document.getElementById("kill-run-btn"),
  dismissRunBtn: document.getElementById("dismiss-run-btn"),
  backToJobsBtn: document.getElementById("back-to-jobs-btn"),
  refreshRunsBtn: document.getElementById("refresh-runs-btn"),
  refreshJobsBtn: document.getElementById("refresh-jobs-btn"),
  runEmptyState: document.getElementById("run-empty-state"),
  runHistoryList: document.getElementById("run-history-list"),
  runDetailPanel: document.getElementById("run-detail-panel"),
  runDetailTitle: document.getElementById("run-detail-title"),
  runDetailMeta: document.getElementById("run-detail-meta"),
  runStreamIndicator: document.getElementById("run-stream-indicator"),
  runDetailUsage: document.getElementById("run-detail-usage"),
  runDetailPrompt: document.getElementById("run-detail-prompt"),
  runDetailGit: document.getElementById("run-detail-git"),
  agentPromptCard: document.getElementById("agent-prompt-card"),
  agentPromptBadge: document.getElementById("agent-prompt-badge"),
  agentPromptHeading: document.getElementById("agent-prompt-heading"),
  agentPromptMode: document.getElementById("agent-prompt-mode"),
  agentPromptText: document.getElementById("agent-prompt-text"),
  agentPromptSummary: document.getElementById("agent-prompt-summary"),
  agentPromptHint: document.getElementById("agent-prompt-hint"),
  agentPromptQuickActions: document.getElementById("agent-prompt-quick-actions"),
  promptAcceptBtn: document.getElementById("prompt-accept-btn"),
  promptRejectBtn: document.getElementById("prompt-reject-btn"),
  promptEnterBtn: document.getElementById("prompt-enter-btn"),
  agentReplyForm: document.getElementById("agent-reply-form"),
  agentReplyInput: document.getElementById("agent-reply-input"),
  agentReplySendBtn: document.getElementById("agent-reply-send-btn"),
  runLogViewer: document.getElementById("run-log-viewer"),
}

let toastTimer = null
let repoStateRequestSeq = 0
let streamAttachSeq = 0

function showToast(message, isError = false) {
  dom.toast.textContent = message
  dom.toast.className = isError ? "toast error" : "toast"
  if (toastTimer) {
    clearTimeout(toastTimer)
  }
  toastTimer = setTimeout(() => {
    dom.toast.classList.add("hidden")
  }, 4500)
}

function closeStream() {
  streamAttachSeq += 1
  if (state.eventSource) {
    state.eventSource.close()
    state.eventSource = null
  }
}

function browserNotificationsSupported() {
  return typeof window !== "undefined" && "Notification" in window
}

function updateNotifyButton() {
  if (!browserNotificationsSupported()) {
    dom.notifyToggleBtn.textContent = "Notify: N/A"
    dom.notifyToggleBtn.disabled = true
    return
  }
  const permission = Notification.permission
  if (permission === "denied") {
    dom.notifyToggleBtn.textContent = "Notify: Blocked"
    dom.notifyToggleBtn.disabled = false
  } else if (permission === "granted" && state.notificationsEnabled) {
    dom.notifyToggleBtn.textContent = "Notify: On"
    dom.notifyToggleBtn.disabled = false
  } else {
    dom.notifyToggleBtn.textContent = "Notify: Off"
    dom.notifyToggleBtn.disabled = false
  }
}

async function handleToggleNotifications() {
  if (!browserNotificationsSupported()) {
    showToast("Browser notifications are not supported here.", true)
    return
  }
  if (Notification.permission === "denied") {
    showToast("Notifications are blocked in browser settings.", true)
    updateNotifyButton()
    return
  }
  if (Notification.permission === "default") {
    const result = await Notification.requestPermission()
    state.notificationsEnabled = result === "granted"
    localStorage.setItem(NOTIFY_STORAGE_KEY, String(state.notificationsEnabled))
    updateNotifyButton()
    showToast(result === "granted" ? "Browser notifications enabled." : "Browser notifications declined.")
    return
  }
  state.notificationsEnabled = !state.notificationsEnabled
  localStorage.setItem(NOTIFY_STORAGE_KEY, String(state.notificationsEnabled))
  updateNotifyButton()
  showToast(state.notificationsEnabled ? "Browser notifications enabled." : "Browser notifications muted.")
}

function sendBrowserNotification(finalMeta) {
  if (!browserNotificationsSupported()) {
    return
  }
  if (Notification.permission !== "granted" || !state.notificationsEnabled) {
    return
  }
  const repoEntry = state.repos.find((item) => item.slug === finalMeta.repo_id)
  const repoLabel = repoEntry ? (repoEntry.title || repoEntry.name) : finalMeta.repo_id
  const title = `Maestro: ${repoLabel} (${finalMeta.status})`
  const modelPart = finalMeta.model ? `/${finalMeta.model}` : ""
  const exitPart = finalMeta.exit_code !== null && finalMeta.exit_code !== undefined ? finalMeta.exit_code : "n/a"
  const durationPart = finalMeta.duration_seconds !== null && finalMeta.duration_seconds !== undefined
    ? `${Number(finalMeta.duration_seconds).toFixed(1)}s`
    : "n/a"
  const reasonText = finalMeta.pending_prompt || finalMeta.failure_reason
  const body = reasonText
    ? `${finalMeta.runner}${modelPart}: ${reasonText}`
    : `${finalMeta.runner}${modelPart} | exit ${exitPart} | ${durationPart}`
  const notice = new Notification(title, {
    body,
    tag: `${finalMeta.run_id}-${finalMeta.status}`,
  })
  notice.onclick = () => {
    window.focus()
    notice.close()
  }
}

function updateViewDropdownCounts() {
  const mdCount = state.repoDetail && state.repoDetail.files
    ? state.repoDetail.files.markdown_files.length
    : 0
  const runCount = state.runs.length
  const options = dom.viewSelect.options
  for (let ii = 0; ii < options.length; ii += 1) {
    const opt = options[ii]
    if (opt.value === "prompts") {
      opt.textContent = "Prompts"
    } else if (opt.value === "markdown") {
      opt.textContent = `Markdown (${mdCount})`
    } else if (opt.value === "run") {
      opt.textContent = "Current Run"
    }
  }
  dom.viewJobsBtn.textContent = runCount > 0 ? `View Jobs (${runCount})` : "View Jobs"
}

function setActiveView(viewName) {
  const normalizedView = VALID_VIEWS.has(viewName) ? viewName : "prompts"
  state.activeView = normalizedView
  localStorage.setItem(VIEW_STORAGE_KEY, normalizedView)
  if (normalizedView !== "jobs") {
    dom.viewSelect.value = normalizedView
  }
  for (const [name, panel] of Object.entries(dom.viewPanels)) {
    panel.classList.toggle("hidden", name !== normalizedView)
  }
  dom.markdownFilePickerWrap.classList.toggle("hidden", normalizedView !== "markdown")
  dom.backToJobsBtn.classList.toggle("hidden", state.runs.length === 0)
  if (normalizedView === "run" && state.rawLogBuffer) {
    dom.runLogViewer.scrollTop = dom.runLogViewer.scrollHeight
  }
}

function populateModelsForRunner(runnerName) {
  const runner = state.runners.find((item) => item.name === runnerName)
  dom.modelSelect.innerHTML = ""
  if (!runner || !runner.models || runner.models.length === 0) {
    const emptyOption = document.createElement("option")
    emptyOption.value = ""
    emptyOption.textContent = "(default)"
    dom.modelSelect.appendChild(emptyOption)
    return
  }
  for (const modelName of runner.models) {
    const option = document.createElement("option")
    option.value = modelName
    option.textContent = modelName
    if (modelName === runner.default_model) {
      option.selected = true
    }
    dom.modelSelect.appendChild(option)
  }
}

async function loadRunners() {
  state.runners = await fetchRunners()
  dom.runnerSelect.innerHTML = ""
  for (const runner of state.runners) {
    const option = document.createElement("option")
    option.value = runner.name
    option.textContent = runner.name
    dom.runnerSelect.appendChild(option)
  }
  if (state.runners.length > 0) {
    populateModelsForRunner(state.runners[0].name)
  }
}

function getPromptCardElements() {
  return {
    cardEl: dom.agentPromptCard,
    badgeEl: dom.agentPromptBadge,
    headingEl: dom.agentPromptHeading,
    modeEl: dom.agentPromptMode,
    promptTextEl: dom.agentPromptText,
    summaryEl: dom.agentPromptSummary,
    hintEl: dom.agentPromptHint,
    quickActionsEl: dom.agentPromptQuickActions,
    acceptBtn: dom.promptAcceptBtn,
    rejectBtn: dom.promptRejectBtn,
    enterBtn: dom.promptEnterBtn,
    replyInput: dom.agentReplyInput,
    replySendBtn: dom.agentReplySendBtn,
  }
}

function getAlertBannerElements() {
  return {
    bannerEl: dom.repoAlertBanner,
    titleEl: dom.repoAlertTitle,
    promptEl: dom.repoAlertPrompt,
  }
}

function getQueuePanelElements() {
  return {
    panelEl: dom.queuePanel,
    titleEl: dom.queueTitle,
    pauseBannerEl: dom.queuePauseBanner,
    resumeBtn: dom.resumeQueueBtn,
    listEl: dom.queueList,
  }
}

function syncInteractivePromptUI() {
  const bannerContext = resolveInteractiveRunContext(state.repoDetail, null)
  renderRepoAlertBanner(getAlertBannerElements(), bannerContext)
  const cardContext = resolveInteractiveRunContext(state.repoDetail, state.inspectedRunMeta)
  renderInteractivePromptCard(getPromptCardElements(), cardContext, state.isSendingInput)
}

function syncRepoSummaryStatus(repoId, repoBadgeStatus, runMeta) {
  const repoEntry = state.repos.find((item) => item.slug === repoId)
  if (!repoEntry) {
    return
  }
  repoEntry.status = repoBadgeStatus
  if (repoBadgeStatus === "RUNNING" || repoBadgeStatus === "WAITING_INPUT") {
    repoEntry.active_run = runMeta
  } else {
    repoEntry.active_run = null
    repoEntry.last_run = runMeta
  }
  renderProjectSelect(dom.projectSelect, state.repos, state.selectedRepoId)
}

function updateControlsState() {
  const detail = state.repoDetail
  if (!detail) {
    return
  }
  const isRunning = detail.status === "RUNNING" || detail.status === "WAITING_INPUT"
  const isDismissable = detail.status === "FAILED" || detail.status === "NEEDS_INPUT"
  const canKill = isRunning || isDismissable
  dom.selectedRepoName.textContent = detail.repo.title || detail.repo.name
  dom.selectedRepoPath.textContent = detail.repo.path
  dom.selectedRepoStatus.className = badgeClassForStatus(detail.status)
  dom.selectedRepoStatus.textContent = detail.status

  dom.moveForwardBtn.disabled = isRunning
  dom.runCurrentBtn.textContent = isRunning ? "Queue Current" : "Run Current"
  dom.advanceRunBtn.textContent = isRunning ? "Queue Next" : "Advance & Run"
  dom.runFeedbackBtn.textContent = isRunning ? "Queue Prompt" : "Run Prompt"
  dom.stopRunBtn.classList.toggle("hidden", !canKill)
  dom.killRunBtn.classList.toggle("hidden", !canKill)
  dom.dismissRunBtn.classList.toggle("hidden", !isDismissable)
  dom.repoAlertDismissBtn.classList.toggle("hidden", !isDismissable)

  renderQueuePanel(getQueuePanelElements(), detail.queue, {
    onRemove: handleRemoveQueuedJob,
  })
  syncInteractivePromptUI()
}

function renderWorkspaceFiles() {
  const detail = state.repoDetail
  if (!detail) {
    return
  }
  const files = detail.files
  updateViewDropdownCounts()

  if (!state.selectedPromptFile || !files.prompt_files.some((item) => item.rel_path === state.selectedPromptFile)) {
    state.selectedPromptFile = files.active_prompt_file || (files.prompt_files[0] ? files.prompt_files[0].rel_path : null)
  }
  if (!state.selectedMarkdownFile || !files.markdown_files.some((item) => item.rel_path === state.selectedMarkdownFile)) {
    state.selectedMarkdownFile = files.markdown_files[0] ? files.markdown_files[0].rel_path : null
  }

  const activePrompt = renderPromptInspector(
    {
      pathEl: dom.promptFilePath,
      badgeEl: dom.promptFileBadge,
      bannerEl: dom.promptBanner,
      linesEl: dom.promptLines,
    },
    files.prompt_files,
    state.selectedPromptFile,
    {
      onRunLine: async (relPath, lineNumber) => {
        await handleSelectLineAndRun(relPath, lineNumber)
      },
    },
  )
  if (activePrompt) {
    state.selectedPromptFile = activePrompt.rel_path
  }

  const activeMd = renderMarkdownViewer(
    {
      selectEl: dom.markdownFileSelect,
      progressEl: dom.markdownProgressBadge,
      checklistEl: dom.markdownChecklist,
      contentEl: dom.markdownContent,
    },
    files.markdown_files,
    state.selectedMarkdownFile,
    {
      onToggleCheckbox: async (relPath, lineNumber) => {
        await handleToggleMarkdown(relPath, lineNumber)
      },
    },
  )
  if (activeMd) {
    state.selectedMarkdownFile = activeMd.rel_path
  }
}

async function loadRepos() {
  state.repos = await fetchRepos()
  if (state.repos.length === 0) {
    state.selectedRepoId = null
    dom.emptyProjectState.classList.remove("hidden")
    dom.workspace.classList.add("hidden")
    renderProjectSelect(dom.projectSelect, [], null)
    return
  }
  dom.emptyProjectState.classList.add("hidden")
  if (!state.selectedRepoId || !state.repos.some((item) => item.slug === state.selectedRepoId)) {
    state.selectedRepoId = state.repos[0].slug
  }
  localStorage.setItem(PROJECT_STORAGE_KEY, state.selectedRepoId)
  renderProjectSelect(dom.projectSelect, state.repos, state.selectedRepoId)
}

function applyProjectRunnerDefaults(repo) {
  if (!repo || state.runners.length === 0) {
    return
  }
  const preferredRunner = repo.default_runner
    && state.runners.some((item) => item.name === repo.default_runner)
    ? repo.default_runner
    : state.runners[0].name
  dom.runnerSelect.value = preferredRunner
  populateModelsForRunner(preferredRunner)
  if (repo.default_model) {
    const modelOptions = Array.from(dom.modelSelect.options)
    if (modelOptions.some((opt) => opt.value === repo.default_model)) {
      dom.modelSelect.value = repo.default_model
    }
  }
}

async function loadSelectedRepoState(autoAttachStream = false, applyDefaults = false) {
  if (!state.selectedRepoId) {
    dom.workspace.classList.add("hidden")
    return
  }
  const repoId = state.selectedRepoId
  repoStateRequestSeq += 1
  const requestSeq = repoStateRequestSeq
  dom.workspace.classList.remove("hidden")
  const [detail, runs] = await Promise.all([
    fetchRepoState(repoId),
    fetchRuns(repoId),
  ])
  if (state.selectedRepoId !== repoId || requestSeq !== repoStateRequestSeq) {
    return
  }
  state.repoDetail = detail
  state.runs = runs

  if (applyDefaults) {
    applyProjectRunnerDefaults(detail.repo)
  }

  updateControlsState()
  renderWorkspaceFiles()
  renderRunHistory(dom.runHistoryList, state.runs, state.selectedRunId, handleSelectRun)

  if (autoAttachStream && detail.active_run) {
    const alreadyStreamingActive = Boolean(
      state.eventSource
      && state.eventSource.readyState !== EventSource.CLOSED
      && state.selectedRunId === detail.active_run.run_id
    )
    if (!alreadyStreamingActive) {
      attachRunStream(detail.repo.slug, detail.active_run)
    }
  } else if (autoAttachStream && (detail.status === "NEEDS_INPUT" || detail.status === "FAILED") && detail.last_run) {
    await handleSelectRun(detail.last_run)
  } else if (autoAttachStream && detail.last_run) {
    await handleSelectRun(detail.last_run, false)
  } else if (state.selectedRunId) {
    const matchingRun = runs.find((item) => item.run_id === state.selectedRunId)
    if (matchingRun) {
      state.inspectedRunMeta = matchingRun
      syncInteractivePromptUI()
    }
  }
}

async function refreshRepoFilesFromDisk() {
  if (!state.selectedRepoId) {
    return
  }
  const repoId = state.selectedRepoId
  repoStateRequestSeq += 1
  const requestSeq = repoStateRequestSeq
  try {
    const detail = await fetchRepoState(repoId)
    if (state.selectedRepoId !== repoId || requestSeq !== repoStateRequestSeq) {
      return
    }
    state.repoDetail = detail
    updateControlsState()
    renderWorkspaceFiles()
  } catch (error) {
    showToast(error.message, true)
  }
}

async function selectRepo(repoId) {
  if (!repoId) {
    return
  }
  if (state.selectedRepoId !== repoId) {
    closeStream()
    state.selectedRepoId = repoId
    localStorage.setItem(PROJECT_STORAGE_KEY, repoId)
    state.selectedPromptFile = null
    state.selectedMarkdownFile = null
    state.tappedLineNumber = null
    state.selectedRunId = null
    state.inspectedRunMeta = null
    state.rawLogBuffer = ""
    dom.runDetailPanel.classList.add("hidden")
    dom.runEmptyState.classList.remove("hidden")
    dom.runLogViewer.innerHTML = ""
  }
  renderProjectSelect(dom.projectSelect, state.repos, state.selectedRepoId)
  await loadSelectedRepoState(true, true)
}

function getRunDetailElements() {
  return {
    panelEl: dom.runDetailPanel,
    titleEl: dom.runDetailTitle,
    metaEl: dom.runDetailMeta,
    indicatorEl: dom.runStreamIndicator,
    usageEl: dom.runDetailUsage,
    promptEl: dom.runDetailPrompt,
    gitEl: dom.runDetailGit,
  }
}

function applyLiveRunStateChange(repoId, meta) {
  const isLive = meta.status === "running" || meta.status === "waiting_input"
  state.inspectedRunMeta = meta
  renderRunDetailMeta(getRunDetailElements(), meta, isLive)

  const badgeStatusMap = {
    running: "RUNNING",
    waiting_input: "WAITING_INPUT",
    needs_input: "NEEDS_INPUT",
    failed: "FAILED",
    completed: "IDLE",
    stopped: "IDLE",
  }
  const nextRepoStatus = badgeStatusMap[meta.status] || "IDLE"

  if (state.repoDetail && state.repoDetail.repo && state.repoDetail.repo.slug === repoId) {
    state.repoDetail.status = nextRepoStatus
    if (isLive) {
      state.repoDetail.active_run = meta
    } else {
      state.repoDetail.active_run = null
      state.repoDetail.last_run = meta
    }
    updateControlsState()
  }
  syncRepoSummaryStatus(repoId, nextRepoStatus, meta)

  if (meta.status === "waiting_input" || meta.status === "needs_input" || meta.status === "failed") {
    setActiveView("run")
    sendBrowserNotification(meta)
    const snippet = meta.pending_prompt || meta.failure_reason || ""
    const suffix = snippet ? `: ${snippet}` : ""
    showToast(`${nextRepoStatus}${suffix}`, meta.status === "failed")
  }
}

async function attachRunStream(repoId, runMeta) {
  closeStream()
  const attachSeq = streamAttachSeq
  state.selectedRunId = runMeta.run_id
  state.inspectedRunMeta = runMeta
  state.rawLogBuffer = ""
  dom.runEmptyState.classList.add("hidden")
  renderRunHistory(dom.runHistoryList, state.runs, state.selectedRunId, handleSelectRun)
  renderRunDetailMeta(getRunDetailElements(), runMeta, true)
  dom.runLogViewer.textContent = "Waiting for agent output..."
  syncInteractivePromptUI()

  let startOffset = 0
  try {
    const detail = await fetchRunDetail(repoId, runMeta.run_id)
    if (attachSeq !== streamAttachSeq || state.selectedRepoId !== repoId) {
      return
    }
    state.inspectedRunMeta = detail.metadata
    state.rawLogBuffer = detail.log_content || ""
    startOffset = typeof detail.log_offset === "number" ? detail.log_offset : 0
    if (state.rawLogBuffer) {
      renderLogViewer(dom.runLogViewer, state.rawLogBuffer)
      dom.runLogViewer.scrollTop = dom.runLogViewer.scrollHeight
    }
    const isStillLive = detail.metadata.status === "running" || detail.metadata.status === "waiting_input"
    renderRunDetailMeta(getRunDetailElements(), detail.metadata, isStillLive)
    syncInteractivePromptUI()
    if (!isStillLive) {
      if (!state.rawLogBuffer) {
        renderLogViewer(dom.runLogViewer, "")
      }
      return
    }
  } catch (_error) {
    if (attachSeq !== streamAttachSeq || state.selectedRepoId !== repoId) {
      return
    }
    startOffset = 0
  }

  state.eventSource = openRunStream(repoId, runMeta.run_id, {
    onMeta: (meta) => {
      if (attachSeq !== streamAttachSeq) {
        return
      }
      state.inspectedRunMeta = meta
      const isLive = meta.status === "running" || meta.status === "waiting_input"
      renderRunDetailMeta(getRunDetailElements(), meta, isLive)
      if (meta.status === "waiting_input" || meta.status === "needs_input" || meta.status === "failed") {
        applyLiveRunStateChange(repoId, meta)
      }
    },
    onLog: (chunk) => {
      if (attachSeq !== streamAttachSeq) {
        return
      }
      state.rawLogBuffer += chunk
      renderLogViewer(dom.runLogViewer, state.rawLogBuffer)
      dom.runLogViewer.scrollTop = dom.runLogViewer.scrollHeight
      if (state.inspectedRunMeta && (state.inspectedRunMeta.status === "running" || state.inspectedRunMeta.status === "waiting_input")) {
        renderRunDetailMeta(getRunDetailElements(), state.inspectedRunMeta, true)
      }
    },
    onStateChange: (meta) => {
      if (attachSeq !== streamAttachSeq) {
        return
      }
      applyLiveRunStateChange(repoId, meta)
    },
    onDone: async (finalMeta) => {
      if (attachSeq !== streamAttachSeq) {
        return
      }
      state.eventSource = null
      state.inspectedRunMeta = finalMeta
      renderRunDetailMeta(getRunDetailElements(), finalMeta, false)
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
      if (state.repoDetail && state.repoDetail.active_run && state.repoDetail.active_run.run_id !== finalMeta.run_id) {
        attachRunStream(repoId, state.repoDetail.active_run)
        showToast(`Started next queued job (${state.repoDetail.active_run.runner})`)
        return
      }
      if (finalMeta.status === "needs_input" || finalMeta.status === "failed") {
        setActiveView("run")
      } else {
        sendBrowserNotification(finalMeta)
        const reasonPart = finalMeta.failure_reason ? ` - ${finalMeta.failure_reason}` : ""
        showToast(`Job ${finalMeta.status} (exit ${finalMeta.exit_code ?? "-"})${reasonPart}`)
      }
    },
    onError: () => {
      if (attachSeq !== streamAttachSeq) {
        return
      }
      dom.runStreamIndicator.textContent = "RECONNECTING"
    },
  }, startOffset)
}

async function handleSelectRun(runMeta, switchView = true) {
  if (!state.selectedRepoId) {
    return
  }
  state.selectedRunId = runMeta.run_id
  state.inspectedRunMeta = runMeta
  if (switchView) {
    setActiveView("run")
  }
  dom.runEmptyState.classList.add("hidden")
  renderRunHistory(dom.runHistoryList, state.runs, state.selectedRunId, handleSelectRun)

  if (runMeta.status === "running" || runMeta.status === "waiting_input") {
    attachRunStream(state.selectedRepoId, runMeta)
    return
  }

  closeStream()
  try {
    const detail = await fetchRunDetail(state.selectedRepoId, runMeta.run_id)
    state.inspectedRunMeta = detail.metadata
    renderRunDetailMeta(getRunDetailElements(), detail.metadata, false)
    state.rawLogBuffer = detail.log_content || ""
    renderLogViewer(dom.runLogViewer, state.rawLogBuffer)
    dom.runLogViewer.scrollTop = dom.runLogViewer.scrollHeight
    syncInteractivePromptUI()
  } catch (error) {
    showToast(error.message, true)
  }
}

async function refreshCurrentRunView() {
  await loadSelectedRepoState(false)
  if (!state.selectedRepoId || !state.repoDetail) {
    return
  }
  if (state.repoDetail.active_run) {
    const activeRun = state.repoDetail.active_run
    const alreadyStreaming = Boolean(
      state.eventSource
      && state.eventSource.readyState === EventSource.OPEN
      && state.selectedRunId === activeRun.run_id
    )
    if (!alreadyStreaming) {
      attachRunStream(state.selectedRepoId, activeRun)
    }
    return
  }
  if (state.repoDetail.last_run) {
    await handleSelectRun(state.repoDetail.last_run, false)
  }
}

async function handleSelectLineAndRun(relPath, lineNumber) {
  if (!state.selectedRepoId) {
    return
  }
  try {
    await setArrowApi(state.selectedRepoId, relPath, lineNumber)
    await handleQueueOrRun("run_current", { target_file: relPath })
  } catch (error) {
    showToast(error.message, true)
  }
}

async function handleMoveArrowForward() {
  if (!state.selectedRepoId) {
    return
  }
  try {
    const result = await advanceArrowApi(state.selectedRepoId, state.selectedPromptFile, false)
    state.tappedLineNumber = null
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    if (result.action === "file_completed") {
      showToast(`Marked COMPLETE: ${result.completed_file}`)
    } else if (result.action === "no_prompt_files") {
      showToast("No prompt files found.", true)
    } else {
      showToast(`Arrow at ${result.active_file}:${result.current_line}`)
    }
  } catch (error) {
    showToast(error.message, true)
  }
}

async function handleQueueOrRun(mode, extraPayload = {}) {
  if (!state.selectedRepoId) {
    return
  }
  const runner = dom.runnerSelect.value
  const model = dom.modelSelect.value || null
  try {
    const response = await queueJobApi(state.selectedRepoId, {
      mode,
      runner,
      model,
      target_file: mode === "feedback" ? null : state.selectedPromptFile,
      advance_to_next_file: false,
      initialize_if_unset: true,
      ...extraPayload,
    })

    if (response.status === "STARTED" && response.run) {
      setActiveView("run")
      attachRunStream(state.selectedRepoId, response.run)
      showToast(`Started ${response.run.runner}${response.run.model ? ` / ${response.run.model}` : ""}`)
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    } else if (response.status === "QUEUED" && response.job) {
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
      showToast(`Queued ${response.job.runner}${response.job.model ? ` / ${response.job.model}` : ""}`)
    } else {
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
      showToast(response.message || response.status)
    }
  } catch (error) {
    showToast(error.message, true)
  }
}

async function handleFeedbackSubmit(event) {
  event.preventDefault()
  if (!state.selectedRepoId) {
    return
  }
  const promptText = dom.feedbackInput.value.trim()
  if (!promptText) {
    showToast("Enter a prompt first.", true)
    return
  }
  await handleQueueOrRun("feedback", {
    prompt: promptText,
    continue_session: dom.continueSessionCheckbox.checked,
  })
  dom.feedbackInput.value = ""
}

async function handleRemoveQueuedJob(jobId) {
  if (!state.selectedRepoId) {
    return
  }
  try {
    await removeQueuedJobApi(state.selectedRepoId, jobId)
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    showToast("Removed queued job")
  } catch (error) {
    showToast(error.message, true)
  }
}

async function handleClearQueue() {
  if (!state.selectedRepoId) {
    return
  }
  try {
    await clearQueueApi(state.selectedRepoId)
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    showToast("Cleared job queue")
  } catch (error) {
    showToast(error.message, true)
  }
}

async function handleResumeQueue() {
  if (!state.selectedRepoId) {
    return
  }
  try {
    const response = await resumeQueueApi(state.selectedRepoId)
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    if (response.status === "STARTED" && response.run) {
      setActiveView("run")
      attachRunStream(state.selectedRepoId, response.run)
      showToast(`Resumed queue with ${response.run.runner}`)
    } else {
      showToast(response.message || "Queue resumed")
    }
  } catch (error) {
    showToast(error.message, true)
  }
}

async function handleStopRun() {
  if (!state.selectedRepoId) {
    return
  }
  dom.stopRunBtn.disabled = true
  dom.killRunBtn.disabled = true
  try {
    await stopRunApi(state.selectedRepoId, true)
    closeStream()
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    showToast("Job killed")
  } catch (error) {
    showToast(error.message, true)
  } finally {
    dom.stopRunBtn.disabled = false
    dom.killRunBtn.disabled = false
  }
}

async function handleDismissRun() {
  if (!state.selectedRepoId) {
    return
  }
  dom.dismissRunBtn.disabled = true
  dom.repoAlertDismissBtn.disabled = true
  try {
    await dismissRunApi(state.selectedRepoId)
    state.inspectedRunMeta = null
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    showToast("Run dismissed")
  } catch (error) {
    showToast(error.message, true)
  } finally {
    dom.dismissRunBtn.disabled = false
    dom.repoAlertDismissBtn.disabled = false
  }
}

async function handleToggleMarkdown(relPath, lineNumber) {
  try {
    await toggleMarkdownApi(state.selectedRepoId, relPath, lineNumber)
    await loadSelectedRepoState(false)
  } catch (error) {
    showToast(error.message, true)
  }
}

async function handleJumpToPromptCard() {
  const promptContext = resolveInteractiveRunContext(state.repoDetail, null)
  if (!promptContext) {
    return
  }
  setActiveView("run")
  if (state.selectedRunId !== promptContext.run.run_id || dom.runDetailPanel.classList.contains("hidden")) {
    await handleSelectRun(promptContext.run)
  }
  dom.agentPromptCard.scrollIntoView({ behavior: "smooth", block: "nearest" })
  dom.agentReplyInput.focus()
}

async function handleSendInteractiveInput(payload) {
  if (!state.selectedRepoId) {
    return
  }
  const promptContext = resolveInteractiveRunContext(state.repoDetail, state.inspectedRunMeta)
  if (!promptContext) {
    showToast("No run is currently waiting for a reply.", true)
    return
  }
  state.isSendingInput = true
  syncInteractivePromptUI()
  try {
    if (promptContext.replyTransport === "feedback" && payload.text) {
      const response = await queueJobApi(state.selectedRepoId, {
        mode: "feedback",
        runner: promptContext.run.runner || dom.runnerSelect.value,
        model: promptContext.run.model || dom.modelSelect.value || null,
        prompt: payload.text,
        continue_session: true,
      })
      dom.agentReplyInput.value = ""
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
      if (response.status === "STARTED" && response.run) {
        setActiveView("run")
        attachRunStream(state.selectedRepoId, response.run)
        showToast("Started follow-up session")
      } else {
        showToast("Queued follow-up session")
      }
      return
    }

    const response = await sendRunInputApi(state.selectedRepoId, promptContext.run.run_id, payload)
    dom.agentReplyInput.value = ""
    if (response.mode === "continuation" && response.run) {
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
      setActiveView("run")
      attachRunStream(state.selectedRepoId, response.run)
      showToast("Continued session with your reply")
    } else {
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
      showToast(payload.action ? `Sent action: ${payload.action}` : "Sent input to live run")
    }
  } catch (error) {
    showToast(error.message, true)
  } finally {
    state.isSendingInput = false
    syncInteractivePromptUI()
  }
}

async function handleAgentReplySubmit(event) {
  event.preventDefault()
  const replyText = dom.agentReplyInput.value.trim()
  if (!replyText) {
    showToast("Enter a reply first.", true)
    return
  }
  await handleSendInteractiveInput({ text: replyText, append_newline: true })
}

async function handleReloadConfig() {
  dom.reloadConfigBtn.disabled = true
  try {
    const result = await reloadConfigApi()
    state.selectedPromptFile = null
    state.selectedMarkdownFile = null
    state.tappedLineNumber = null
    await Promise.all([loadRunners(), loadRepos()])
    if (state.selectedRepoId) {
      await loadSelectedRepoState(false, true)
    }
    showToast(`Reloaded config (${result.repo_count} projects)`)
  } catch (error) {
    showToast(error.message, true)
  } finally {
    dom.reloadConfigBtn.disabled = false
  }
}

function bindEvents() {
  window.addEventListener("beforeunload", closeStream)
  window.addEventListener("pagehide", closeStream)
  dom.notifyToggleBtn.addEventListener("click", handleToggleNotifications)
  dom.reloadConfigBtn.addEventListener("click", handleReloadConfig)
  dom.refreshAllBtn.addEventListener("click", async () => {
    await loadRepos()
    await refreshCurrentRunView()
    showToast("Refreshed")
  })
  dom.projectSelect.addEventListener("change", () => {
    selectRepo(dom.projectSelect.value)
  })
  dom.viewSelect.addEventListener("change", async () => {
    const nextView = dom.viewSelect.value
    setActiveView(nextView)
    if (nextView === "prompts" || nextView === "markdown") {
      refreshRepoFilesFromDisk()
    } else if (nextView === "run") {
      await refreshCurrentRunView()
    }
  })
  dom.repoAlertJumpBtn.addEventListener("click", handleJumpToPromptCard)
  dom.repoAlertDismissBtn.addEventListener("click", handleDismissRun)
  dom.killRunBtn.addEventListener("click", handleStopRun)
  dom.dismissRunBtn.addEventListener("click", handleDismissRun)
  dom.promptAcceptBtn.addEventListener("click", () => handleSendInteractiveInput({ action: "accept" }))
  dom.promptRejectBtn.addEventListener("click", () => handleSendInteractiveInput({ action: "reject" }))
  dom.promptEnterBtn.addEventListener("click", () => handleSendInteractiveInput({ action: "enter" }))
  dom.agentReplyForm.addEventListener("submit", handleAgentReplySubmit)
  dom.runnerSelect.addEventListener("change", () => {
    populateModelsForRunner(dom.runnerSelect.value)
  })
  dom.moveForwardBtn.addEventListener("click", handleMoveArrowForward)
  dom.runCurrentBtn.addEventListener("click", () => handleQueueOrRun("run_current"))
  dom.advanceRunBtn.addEventListener("click", () => handleQueueOrRun("advance_and_run"))
  dom.viewJobsBtn.addEventListener("click", () => setActiveView("jobs"))
  dom.backToJobsBtn.addEventListener("click", () => setActiveView("jobs"))
  dom.stopRunBtn.addEventListener("click", handleStopRun)
  dom.feedbackForm.addEventListener("submit", handleFeedbackSubmit)
  dom.resumeQueueBtn.addEventListener("click", handleResumeQueue)
  dom.clearQueueBtn.addEventListener("click", handleClearQueue)
  dom.markdownFileSelect.addEventListener("change", () => {
    state.selectedMarkdownFile = dom.markdownFileSelect.value
    renderWorkspaceFiles()
    refreshRepoFilesFromDisk()
  })
  dom.refreshRunsBtn.addEventListener("click", async () => {
    await refreshCurrentRunView()
  })
  dom.refreshJobsBtn.addEventListener("click", async () => {
    await loadSelectedRepoState(false)
  })
}

async function init() {
  bindEvents()
  updateNotifyButton()
  setActiveView(state.activeView)
  try {
    await Promise.all([loadRunners(), loadRepos()])
    if (state.selectedRepoId) {
      await loadSelectedRepoState(true, true)
    }
  } catch (error) {
    showToast(`Failed to initialize: ${error.message}`, true)
  }
}

init()
