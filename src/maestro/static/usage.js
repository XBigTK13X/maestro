import { fetchUsage } from "/static/api.js"
import { buildHomeUrl, getProjectFromSearch } from "/static/project_url.js"

const BASE_PERIODS = ["Window", "Weekly"]
const ALL_PERIODS = ["Window", "Weekly", "Monthly"]

export function formatPercent(limit) {
  if (!limit || limit.used === null || limit.used === undefined) {
    return "N/A"
  }
  const rounded = Number(Number(limit.used).toFixed(2))
  return `${rounded}%`
}

export function resolvePeriods(services) {
  const hasMonthly = (services || []).some(
    (service) => service && service.limits && service.limits.Monthly !== undefined && service.limits.Monthly !== null
  )
  return hasMonthly ? ALL_PERIODS : BASE_PERIODS
}

export function formatCheckedAt(isoString) {
  if (!isoString) {
    return ""
  }
  const parsedDate = new Date(isoString)
  if (Number.isNaN(parsedDate.getTime())) {
    return isoString
  }
  return `Checked ${parsedDate.toLocaleString()}`
}

export function renderUsageTable(headEl, bodyEl, report) {
  const services = (report && report.services) || []
  const periods = resolvePeriods(services)

  headEl.innerHTML = ""
  bodyEl.innerHTML = ""

  const headerRow = document.createElement("tr")
  const serviceHeading = document.createElement("th")
  serviceHeading.textContent = "Service"
  headerRow.appendChild(serviceHeading)

  for (const period of periods) {
    const usedHeading = document.createElement("th")
    usedHeading.className = "usage-num"
    usedHeading.textContent = period
    headerRow.appendChild(usedHeading)

    const resetHeading = document.createElement("th")
    resetHeading.textContent = "Reset"
    headerRow.appendChild(resetHeading)
  }
  headEl.appendChild(headerRow)

  for (let rowIndex = 0; rowIndex < services.length; rowIndex += 1) {
    const service = services[rowIndex]
    const tableRow = document.createElement("tr")
    tableRow.className = `usage-row-${rowIndex % 4}`

    const nameCell = document.createElement("td")
    const nameText = document.createElement("div")
    nameText.textContent = service.name || service.tool || "unknown"
    nameCell.appendChild(nameText)

    if (service.error) {
      const errorLine = document.createElement("div")
      errorLine.className = "usage-service-error"
      errorLine.textContent = service.error
      nameCell.appendChild(errorLine)
    }
    tableRow.appendChild(nameCell)

    const limits = service.limits || {}
    for (const period of periods) {
      const limit = limits[period] || null

      const usedCell = document.createElement("td")
      usedCell.className = "usage-num"
      usedCell.textContent = formatPercent(limit)
      if (!limit) {
        usedCell.classList.add("usage-na")
      } else if (limit.warning) {
        usedCell.classList.add("usage-warning")
      }
      tableRow.appendChild(usedCell)

      const resetCell = document.createElement("td")
      resetCell.textContent = limit && limit.reset ? limit.reset : "-"
      if (!limit) {
        resetCell.classList.add("usage-na")
      }
      tableRow.appendChild(resetCell)
    }

    bodyEl.appendChild(tableRow)
  }
}

export function formatCurrency(amount, currency) {
  if (String(currency || "").toUpperCase() === "USD") {
    return `$${amount}`
  }
  return `${amount} ${currency}`
}

export function formatBalance(balance) {
  if (!balance) {
    return "N/A"
  }
  if (typeof balance.summary === "string" && balance.summary.length > 0) {
    return balance.summary
  }
  const infos = balance.infos || []
  if (infos.length === 0) {
    return balance.available ? "$0.00" : "Unavailable"
  }
  const parts = []
  for (const info of infos) {
    let text = formatCurrency(info.total, info.currency)
    const granted = Number.parseFloat(info.granted)
    const toppedUp = Number.parseFloat(info.topped_up)
    const hasGranted = !Number.isNaN(granted) && granted > 0
    const hasToppedUp = !Number.isNaN(toppedUp) && toppedUp > 0
    if (hasGranted && hasToppedUp) {
      text += ` (${formatCurrency(info.topped_up, info.currency)} topped up, ${formatCurrency(info.granted, info.currency)} granted)`
    } else if (hasGranted) {
      text += " (granted)"
    }
    parts.push(text)
  }
  let summary = parts.join(", ")
  if (!balance.available) {
    summary += " (unavailable)"
  }
  return summary
}

export function renderBalanceTable(headEl, bodyEl, report) {
  const balances = (report && report.balances) || []

  headEl.innerHTML = ""
  bodyEl.innerHTML = ""

  const headerRow = document.createElement("tr")
  const serviceHeading = document.createElement("th")
  serviceHeading.textContent = "Service"
  headerRow.appendChild(serviceHeading)

  const balanceHeading = document.createElement("th")
  balanceHeading.textContent = "Balance"
  headerRow.appendChild(balanceHeading)
  headEl.appendChild(headerRow)

  for (let rowIndex = 0; rowIndex < balances.length; rowIndex += 1) {
    const balance = balances[rowIndex]
    const tableRow = document.createElement("tr")
    tableRow.className = `usage-row-${rowIndex % 4}`

    const nameCell = document.createElement("td")
    const nameText = document.createElement("div")
    nameText.textContent = balance.name || "unknown"
    nameCell.appendChild(nameText)

    if (balance.error) {
      const errorLine = document.createElement("div")
      errorLine.className = "usage-service-error"
      errorLine.textContent = balance.error
      nameCell.appendChild(errorLine)
    }
    tableRow.appendChild(nameCell)

    const balanceCell = document.createElement("td")
    balanceCell.textContent = formatBalance(balance)
    if (balance.error) {
      balanceCell.classList.add("usage-na")
    } else if (!balance.available) {
      balanceCell.classList.add("usage-warning")
    }
    tableRow.appendChild(balanceCell)

    bodyEl.appendChild(tableRow)
  }
}

if (typeof document !== "undefined") {
  const activeProject = getProjectFromSearch(window.location.search)
  if (activeProject) {
    const homeHref = buildHomeUrl(activeProject)
    const backBtn = document.getElementById("back-to-maestro-btn")
    if (backBtn) {
      backBtn.href = homeHref
    }
    const brandLink = document.querySelector(".brand-link")
    if (brandLink) {
      brandLink.href = homeHref
    }
  }
  const dom = {
    refreshBtn: document.getElementById("refresh-usage-btn"),
    checkedAt: document.getElementById("usage-checked-at"),
    statusBadge: document.getElementById("usage-status-badge"),
    loading: document.getElementById("usage-loading"),
    errorBanner: document.getElementById("usage-error"),
    tableWrap: document.getElementById("usage-table-wrap"),
    tableHead: document.getElementById("usage-table-head"),
    tableBody: document.getElementById("usage-table-body"),
    balancePanel: document.getElementById("api-balance-panel"),
    balanceHead: document.getElementById("api-balance-table-head"),
    balanceBody: document.getElementById("api-balance-table-body"),
    toast: document.getElementById("usage-toast"),
  }

  let toastTimer = null
  let isLoading = false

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

  async function loadUsage(showSuccessToast = false) {
    if (isLoading) {
      return
    }
    isLoading = true
    dom.refreshBtn.disabled = true
    dom.statusBadge.textContent = "CHECKING"
    dom.statusBadge.className = "badge badge-running"
    dom.errorBanner.classList.add("hidden")
    if (dom.tableWrap.classList.contains("hidden")) {
      dom.loading.classList.remove("hidden")
    }

    try {
      const report = await fetchUsage()
      renderUsageTable(dom.tableHead, dom.tableBody, report)
      dom.checkedAt.textContent = formatCheckedAt(report.checked_at)
      dom.loading.classList.add("hidden")
      dom.tableWrap.classList.remove("hidden")

      const balances = report.balances || []
      if (dom.balancePanel && dom.balanceHead && dom.balanceBody) {
        renderBalanceTable(dom.balanceHead, dom.balanceBody, report)
        if (balances.length > 0) {
          dom.balancePanel.classList.remove("hidden")
        } else {
          dom.balancePanel.classList.add("hidden")
        }
      }

      const unavailableServices = (report.services || []).filter((service) => !service.available).length
      const unavailableBalances = balances.filter((balance) => !balance.available).length
      const unavailableCount = unavailableServices + unavailableBalances
      if (unavailableCount > 0) {
        dom.statusBadge.textContent = `${unavailableCount} UNAVAILABLE`
        dom.statusBadge.className = "badge badge-waiting-input"
      } else {
        dom.statusBadge.textContent = "UPDATED"
        dom.statusBadge.className = "badge badge-complete"
      }

      if (showSuccessToast) {
        showToast("Usage refreshed")
      }
    } catch (error) {
      dom.loading.classList.add("hidden")
      dom.errorBanner.textContent = `Failed to load usage: ${error.message}`
      dom.errorBanner.classList.remove("hidden")
      dom.statusBadge.textContent = "ERROR"
      dom.statusBadge.className = "badge badge-failed"
      showToast(error.message, true)
    } finally {
      isLoading = false
      dom.refreshBtn.disabled = false
    }
  }

  dom.refreshBtn.addEventListener("click", () => loadUsage(true))
  loadUsage(false)
}
