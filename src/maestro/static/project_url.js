export const PROJECT_QUERY_PARAM = "project"

export function getProjectFromSearch(search) {
  const params = new URLSearchParams(search || "")
  const rawValue = params.get(PROJECT_QUERY_PARAM)
  if (!rawValue) {
    return null
  }
  const trimmed = rawValue.trim()
  return trimmed || null
}

export function buildProjectUrl(currentHref, repoId) {
  const parsedUrl = new URL(currentHref, "http://localhost")
  if (repoId) {
    parsedUrl.searchParams.set(PROJECT_QUERY_PARAM, repoId)
  } else {
    parsedUrl.searchParams.delete(PROJECT_QUERY_PARAM)
  }
  return `${parsedUrl.pathname}${parsedUrl.search}${parsedUrl.hash}`
}

export function buildUsageUrl(repoId) {
  if (!repoId) {
    return "/usage"
  }
  return `/usage?${PROJECT_QUERY_PARAM}=${encodeURIComponent(repoId)}`
}

export function buildHomeUrl(repoId) {
  if (!repoId) {
    return "/"
  }
  return `/?${PROJECT_QUERY_PARAM}=${encodeURIComponent(repoId)}`
}

export function resolveSelectedProject(repos, candidates = {}) {
  if (!Array.isArray(repos) || repos.length === 0) {
    return null
  }
  const validSlugs = new Set(repos.map((item) => item.slug))
  const orderedCandidates = [
    candidates.urlProject,
    candidates.currentProject,
    candidates.savedProject,
  ]
  for (const candidate of orderedCandidates) {
    if (candidate && validSlugs.has(candidate)) {
      return candidate
    }
  }
  return repos[0].slug
}

export function resolveProjectRunnerDefaults(repo, runners) {
  if (!Array.isArray(runners) || runners.length === 0) {
    return { runnerName: null, modelName: null }
  }
  const preferredRunner = repo
    && repo.default_runner
    && runners.some((item) => item.name === repo.default_runner)
    ? repo.default_runner
    : runners[0].name
  const runnerEntry = runners.find((item) => item.name === preferredRunner)
  const availableModels = runnerEntry && Array.isArray(runnerEntry.models)
    ? runnerEntry.models
    : []
  if (availableModels.length === 0) {
    return { runnerName: preferredRunner, modelName: "" }
  }
  if (repo && repo.default_model && availableModels.includes(repo.default_model)) {
    return { runnerName: preferredRunner, modelName: repo.default_model }
  }
  if (runnerEntry && runnerEntry.default_model && availableModels.includes(runnerEntry.default_model)) {
    return { runnerName: preferredRunner, modelName: runnerEntry.default_model }
  }
  return { runnerName: preferredRunner, modelName: availableModels[0] }
}
