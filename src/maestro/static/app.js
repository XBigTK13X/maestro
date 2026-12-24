import {
  clearQueueApi,
  dismissRunApi,
  fetchRepos,
  fetchRepoState,
  fetchRunDetail,
  fetchRunners,
  fetchRuns,
  interruptRunApi,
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
  canInterruptRun,
  extractFinalOutputBlock,
  renderInteractivePromptCard,
  renderInterruptRunForm,
  renderLogViewer,
  renderRepoAlertBanner,
  resolveInteractiveRunContext,
} from "/static/interactive.js"
import {
  buildProjectUrl,
  buildUsageUrl,
  getProjectFromSearch,
  resolveProjectRunnerDefaults,
  resolveSelectedProject,
} from "/static/project_url.js"
import {
  badgeClassForStatus,
  renderMarkdownViewer,
  renderProjectSelect,
  renderPromptInspector,
  renderQueuePanel,
  renderRunDetailMeta,
  renderRunHistory,
  renderRunPromptProgress,
} from "/static/render.js"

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
  selectedRepoId: getProjectFromSearch(window.location.search) || localStorage.getItem(PROJECT_STORAGE_KEY) || null,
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
  showFullLog: false,
  showAllPrompts: false,
  isSendingInput: false,
  isInterruptingRun: false,
}

const dom = {
  reloadConfigBtn: document.getElementById("reload-config-btn"),
  usageNavBtn: document.getElementById("usage-nav-btn"),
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
  controlsPanel: document.getElementById("controls-panel"),
  runLaunchControls: document.getElementById("run-launch-controls"),
  repoAlertBanner: document.getElementById("repo-alert-banner"),
  repoAlertTitle: document.getElementById("repo-alert-title"),
  repoAlertPrompt: document.getElementById("repo-alert-prompt"),
  repoAlertJumpBtn: document.getElementById("repo-alert-jump-btn"),
  repoAlertDismissBtn: document.getElementById("repo-alert-dismiss-btn"),
  runnerSelect: document.getElementById("runner-select"),
  modelSelect: document.getElementById("model-select"),
  advanceRunBtn: document.getElementById("advance-run-btn"),
  viewJobsBtn: document.getElementById("view-jobs-btn"),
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
  promptProgress: document.getElementById("prompt-progress"),
  promptProgressTrack: document.getElementById("prompt-progress-track"),
  promptProgressFill: document.getElementById("prompt-progress-fill"),
  promptProgressLabel: document.getElementById("prompt-progress-label"),
  promptBanner: document.getElementById("prompt-banner"),
  promptCollapseBar: document.getElementById("prompt-collapse-bar"),
  toggleAllPromptsBtn: document.getElementById("toggle-all-prompts-btn"),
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
  runPromptProgress: document.getElementById("run-prompt-progress"),
  runPromptProgressTrack: document.getElementById("run-prompt-progress-track"),
  runPromptProgressFill: document.getElementById("run-prompt-progress-fill"),
  runPromptProgressLabel: document.getElementById("run-prompt-progress-label"),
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
  runOutputToolbar: document.getElementById("run-output-toolbar"),
  runOutputLabel: document.getElementById("run-output-label"),
  toggleFullLogBtn: document.getElementById("toggle-full-log-btn"),
  runFinalOutput: document.getElementById("run-final-output"),
  runLogViewer: document.getElementById("run-log-viewer"),
  runInterruptForm: document.getElementById("run-interrupt-form"),
  runInterruptInput: document.getElementById("run-interrupt-input"),
  runInterruptBtn: document.getElementById("run-interrupt-btn"),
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
  if (normalizedView === "run" && state.rawLogBuffer && !dom.runLogViewer.classList.contains("hidden")) {
    dom.runLogViewer.scrollTop = dom.runLogViewer.scrollHeight
  }
}

function syncRunOutputView() {
  const isCompleted = Boolean(state.inspectedRunMeta && state.inspectedRunMeta.status === "completed")
  const finalBlock = isCompleted ? extractFinalOutputBlock(state.rawLogBuffer) : ""
  if (isCompleted && finalBlock) {
    dom.runOutputToolbar.classList.remove("hidden")
    dom.runFinalOutput.textContent = finalBlock
    dom.runOutputLabel.textContent = state.showFullLog ? "Full Log" : "Final Output"
    dom.toggleFullLogBtn.textContent = state.showFullLog ? "Show Final Output" : "Show Full Log"
    dom.runFinalOutput.classList.toggle("hidden", state.showFullLog)
    dom.runLogViewer.classList.toggle("hidden", !state.showFullLog)
    if (state.showFullLog) {
      dom.runLogViewer.scrollTop = dom.runLogViewer.scrollHeight
    }
    return
  }
  dom.runOutputToolbar.classList.add("hidden")
  dom.runFinalOutput.classList.add("hidden")
  dom.runFinalOutput.textContent = ""
  dom.runLogViewer.classList.remove("hidden")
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

function syncControlsPanelVisibility() {
  const hasVisibleControls = !dom.runLaunchControls.classList.contains("hidden")
    || !dom.repoAlertBanner.classList.contains("hidden")
    || !dom.queuePanel.classList.contains("hidden")
  dom.controlsPanel.classList.toggle("hidden", !hasVisibleControls)
}

function getInterruptFormElements() {
  return {
    formEl: dom.runInterruptForm,
    inputEl: dom.runInterruptInput,
    submitBtn: dom.runInterruptBtn,
  }
}

function syncInteractivePromptUI() {
  const bannerContext = resolveInteractiveRunContext(state.repoDetail, null)
  renderRepoAlertBanner(getAlertBannerElements(), bannerContext)
  const cardContext = resolveInteractiveRunContext(state.repoDetail, state.inspectedRunMeta)
  renderInteractivePromptCard(getPromptCardElements(), cardContext, state.isSendingInput)
  const interruptible = canInterruptRun(state.repoDetail, state.inspectedRunMeta)
  renderInterruptRunForm(getInterruptFormElements(), interruptible, state.isInterruptingRun)
  syncControlsPanelVisibility()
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
  dom.selectedRepoStatus.className = badgeClassForStatus(detail.status)
  dom.selectedRepoStatus.textContent = detail.status

  dom.runLaunchControls.classList.toggle("hidden", isRunning)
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

  const previousPromptFile = state.selectedPromptFile
  if (!state.selectedPromptFile || !files.prompt_files.some((item) => item.rel_path === state.selectedPromptFile)) {
    state.selectedPromptFile = files.active_prompt_file || (files.prompt_files[0] ? files.prompt_files[0].rel_path : null)
  }
  if (state.selectedPromptFile !== previousPromptFile) {
    state.showAllPrompts = false
  }
  if (!state.selectedMarkdownFile || !files.markdown_files.some((item) => item.rel_path === state.selectedMarkdownFile)) {
    state.selectedMarkdownFile = files.markdown_files[0] ? files.markdown_files[0].rel_path : null
  }

  const activePrompt = renderPromptInspector(
    {
      pathEl: dom.promptFilePath,
      badgeEl: dom.promptFileBadge,
      progressEl: dom.promptProgress,
      progressTrackEl: dom.promptProgressTrack,
      progressFillEl: dom.promptProgressFill,
      progressLabelEl: dom.promptProgressLabel,
      bannerEl: dom.promptBanner,
      collapseBarEl: dom.promptCollapseBar,
      toggleAllBtn: dom.toggleAllPromptsBtn,
      linesEl: dom.promptLines,
    },
    files.prompt_files,
    state.selectedPromptFile,
    {
      onRunLine: async (relPath, lineNumber) => {
        await handleSelectLineAndRun(relPath, lineNumber)
      },
    },
    {
      showAllPrompts: state.showAllPrompts,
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

  syncRunPromptProgress()
}

function syncProjectUrl(repoId, historyMode = "replace") {
  if (historyMode === "none") {
    return
  }
  const nextUrl = buildProjectUrl(window.location.href, repoId)
  const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`
  if (nextUrl === currentUrl) {
    return
  }
  if (historyMode === "push") {
    window.history.pushState({ repoId }, "", nextUrl)
  } else {
    window.history.replaceState({ repoId }, "", nextUrl)
  }
}

function syncUsageNavLink(repoId) {
  if (dom.usageNavBtn) {
    dom.usageNavBtn.href = buildUsageUrl(repoId)
  }
}

async function loadRepos() {
  state.repos = await fetchRepos()
  if (state.repos.length === 0) {
    state.selectedRepoId = null
    syncProjectUrl(null, "replace")
    syncUsageNavLink(null)
    dom.emptyProjectState.classList.remove("hidden")
    dom.workspace.classList.add("hidden")
    dom.viewJobsBtn.classList.add("hidden")
    renderProjectSelect(dom.projectSelect, [], null)
    return
  }
  dom.emptyProjectState.classList.add("hidden")
  dom.viewJobsBtn.classList.remove("hidden")
  state.selectedRepoId = resolveSelectedProject(state.repos, {
    urlProject: getProjectFromSearch(window.location.search),
    currentProject: state.selectedRepoId,
    savedProject: localStorage.getItem(PROJECT_STORAGE_KEY),
  })
  localStorage.setItem(PROJECT_STORAGE_KEY, state.selectedRepoId)
  syncProjectUrl(state.selectedRepoId, "replace")
  syncUsageNavLink(state.selectedRepoId)
  renderProjectSelect(dom.projectSelect, state.repos, state.selectedRepoId)
}

function applyProjectRunnerDefaults(repo) {
  const resolved = resolveProjectRunnerDefaults(repo, state.runners)
  if (!resolved.runnerName) {
    return
  }
  dom.runnerSelect.value = resolved.runnerName
  populateModelsForRunner(resolved.runnerName)
  if (resolved.modelName !== null && resolved.modelName !== undefined) {
    const modelOptions = Array.from(dom.modelSelect.options)
    if (modelOptions.some((opt) => opt.value === resolved.modelName)) {
      dom.modelSelect.value = resolved.modelName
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
      syncRunPromptProgress()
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

async function selectRepo(repoId, historyMode = "push") {
  if (!repoId) {
    return
  }
  if (state.selectedRepoId !== repoId) {
    closeStream()
    state.selectedRepoId = repoId
    localStorage.setItem(PROJECT_STORAGE_KEY, repoId)
    syncProjectUrl(repoId, historyMode)
    syncUsageNavLink(repoId)
    state.selectedPromptFile = null
    state.selectedMarkdownFile = null
    state.tappedLineNumber = null
    state.showAllPrompts = false
    state.selectedRunId = null
    state.inspectedRunMeta = null
    state.rawLogBuffer = ""
    state.showFullLog = false
    state.showAllPrompts = false
    dom.runDetailPanel.classList.add("hidden")
    dom.runEmptyState.classList.remove("hidden")
    dom.runLogViewer.innerHTML = ""
    syncRunPromptProgress()
    syncRunOutputView()
  } else {
    syncProjectUrl(repoId, historyMode === "push" ? "replace" : historyMode)
    syncUsageNavLink(repoId)
  }
  const repoSummary = state.repos.find((item) => item.slug === state.selectedRepoId)
  if (repoSummary) {
    applyProjectRunnerDefaults(repoSummary)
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

function getRunPromptProgressElements() {
  return {
    progressEl: dom.runPromptProgress,
    progressTrackEl: dom.runPromptProgressTrack,
    progressFillEl: dom.runPromptProgressFill,
    progressLabelEl: dom.runPromptProgressLabel,
  }
}

function syncRunPromptProgress() {
  const promptFiles = state.repoDetail && state.repoDetail.files
    ? state.repoDetail.files.prompt_files
    : []
  renderRunPromptProgress(
    getRunPromptProgressElements(),
    promptFiles,
    state.inspectedRunMeta,
  )
}

function applyLiveRunStateChange(repoId, meta) {
  const isLive = meta.status === "running" || meta.status === "waiting_input"
  state.inspectedRunMeta = meta
  renderRunDetailMeta(getRunDetailElements(), meta, isLive)
  syncRunPromptProgress()
  syncRunOutputView()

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
  state.showFullLog = false
  dom.runEmptyState.classList.add("hidden")
  renderRunHistory(dom.runHistoryList, state.runs, state.selectedRunId, handleSelectRun)
  renderRunDetailMeta(getRunDetailElements(), runMeta, true)
  syncRunPromptProgress()
  dom.runLogViewer.textContent = "Waiting for agent output..."
  syncRunOutputView()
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
    syncRunPromptProgress()
    syncRunOutputView()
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
      syncRunPromptProgress()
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
      state.showFullLog = false
      renderRunDetailMeta(getRunDetailElements(), finalMeta, false)
      syncRunPromptProgress()
      syncRunOutputView()
      syncInteractivePromptUI()
      await Promise.all([loadRepos(), loadSelectedRepoState(false)])
      if (state.repoDetail && state.repoDetail.active_run && state.repoDetail.active_run.run_id !== finalMeta.run_id) {
        attachRunStream(repoId, state.repoDetail.active_run)
        showToast(`Started next queued job (${state.repoDetail.active_run.runner})`)
        return
      }
      if (finalMeta.status === "needs_input" || finalMeta.status === "failed") {
        setActiveView("run")
      } else {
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
  state.showFullLog = false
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
    syncRunPromptProgress()
    state.rawLogBuffer = detail.log_content || ""
    renderLogViewer(dom.runLogViewer, state.rawLogBuffer)
    syncRunOutputView()
    if (!dom.runLogViewer.classList.contains("hidden")) {
      dom.runLogViewer.scrollTop = dom.runLogViewer.scrollHeight
    }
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
  dom.killRunBtn.disabled = true
  try {
    await stopRunApi(state.selectedRepoId, true)
    closeStream()
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    showToast("Job killed")
  } catch (error) {
    showToast(error.message, true)
  } finally {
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

async function handleInterruptRunSubmit(event) {
  event.preventDefault()
  if (!state.selectedRepoId || state.isInterruptingRun) {
    return
  }
  if (!canInterruptRun(state.repoDetail, state.inspectedRunMeta)) {
    showToast("Current run is no longer active.", true)
    syncInteractivePromptUI()
    return
  }
  const promptText = dom.runInterruptInput.value.trim()
  if (!promptText) {
    showToast("Enter a prompt first.", true)
    return
  }
  const repoId = state.selectedRepoId
  const activeRunId = state.inspectedRunMeta.run_id
  state.isInterruptingRun = true
  dom.killRunBtn.disabled = true
  syncInteractivePromptUI()
  closeStream()
  try {
    const response = await interruptRunApi(repoId, activeRunId, promptText)
    dom.runInterruptInput.value = ""
    if (state.selectedRepoId !== repoId) {
      return
    }
    await Promise.all([loadRepos(), loadSelectedRepoState(false)])
    if (response && response.run) {
      setActiveView("run")
      attachRunStream(repoId, response.run)
      showToast("Interrupted run and sent prompt in same session")
    }
  } catch (error) {
    showToast(error.message, true)
    if (state.selectedRepoId === repoId) {
      await refreshCurrentRunView()
    }
  } finally {
    state.isInterruptingRun = false
    dom.killRunBtn.disabled = false
    syncInteractivePromptUI()
  }
}

async function handleReloadConfig() {
  dom.reloadConfigBtn.disabled = true
  try {
    const result = await reloadConfigApi()
    state.selectedPromptFile = null
    state.selectedMarkdownFile = null
    state.tappedLineNumber = null
    state.showAllPrompts = false
    await Promise.all([loadRunners(), loadRepos()])
    if (state.selectedRepoId) {
      const selectedRepoSummary = state.repos.find((item) => item.slug === state.selectedRepoId)
      if (selectedRepoSummary) {
        applyProjectRunnerDefaults(selectedRepoSummary)
      }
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
  window.addEventListener("popstate", () => {
    if (state.repos.length === 0) {
      return
    }
    const urlProject = getProjectFromSearch(window.location.search)
    const nextRepoId = resolveSelectedProject(state.repos, {
      urlProject,
      currentProject: state.selectedRepoId,
      savedProject: localStorage.getItem(PROJECT_STORAGE_KEY),
    })
    if (nextRepoId && nextRepoId !== state.selectedRepoId) {
      const mode = urlProject === nextRepoId ? "none" : "replace"
      selectRepo(nextRepoId, mode)
    }
  })
  dom.reloadConfigBtn.addEventListener("click", handleReloadConfig)
  dom.refreshAllBtn.addEventListener("click", async () => {
    await loadRepos()
    await refreshCurrentRunView()
    showToast("Refreshed")
  })
  dom.projectSelect.addEventListener("change", () => {
    selectRepo(dom.projectSelect.value, "push")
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
  dom.runInterruptForm.addEventListener("submit", handleInterruptRunSubmit)
  dom.runnerSelect.addEventListener("change", () => {
    populateModelsForRunner(dom.runnerSelect.value)
  })
  dom.advanceRunBtn.addEventListener("click", () => handleQueueOrRun("advance_and_run"))
  dom.viewJobsBtn.addEventListener("click", () => setActiveView("jobs"))
  dom.backToJobsBtn.addEventListener("click", () => setActiveView("jobs"))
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
  dom.toggleFullLogBtn.addEventListener("click", () => {
    state.showFullLog = !state.showFullLog
    syncRunOutputView()
  })
  dom.toggleAllPromptsBtn.addEventListener("click", () => {
    state.showAllPrompts = !state.showAllPrompts
    renderWorkspaceFiles()
  })
  dom.refreshJobsBtn.addEventListener("click", async () => {
    await loadSelectedRepoState(false)
  })
}

async function init() {
  bindEvents()
  setActiveView(state.activeView)
  try {
    await Promise.all([loadRunners(), loadRepos()])
    if (state.selectedRepoId) {
      const selectedRepoSummary = state.repos.find((item) => item.slug === state.selectedRepoId)
      if (selectedRepoSummary) {
        applyProjectRunnerDefaults(selectedRepoSummary)
      }
      await loadSelectedRepoState(true, true)
    }
  } catch (error) {
    showToast(`Failed to initialize: ${error.message}`, true)
  }
}

init()
