from __future__ import annotations

from typing import Any

from maestro.history import BalanceUsageDelta, JobUsage, PeriodUsageDelta, ServiceUsageDelta
from maestro.usage import PERIODS, UsageReport
from maestro.usage_balances import format_currency


def balance_provider_for_run(runner_name: str, model: str | None) -> str | None:
    if runner_name.strip().lower() not in ("opencode", "pi") or not model:
        return None
    lowered_model = model.strip().lower()
    if lowered_model.startswith("deepseek/"):
        return "deepseek"
    if lowered_model.startswith("aimlapi/"):
        return "aimlapi"
    return None


def is_opencode_deepseek_model(runner_name: str, model: str | None) -> bool:
    return runner_name.strip().lower() == "opencode" and bool(
        model and model.strip().lower().startswith("deepseek/")
    )


def _format_currency_amount(amount: float, currency: str | None) -> str:
    formatted = f"{amount:.4f}".rstrip("0")
    if formatted.endswith("."):
        formatted += "00"
    elif len(formatted.split(".")[1]) == 1:
        formatted += "0"
    if currency and currency.upper() == "USD":
        return f"${formatted}"
    if currency:
        return f"{formatted} {currency}"
    return formatted


def _extract_balance_entries(payload: dict[str, Any] | None) -> dict[tuple[str, str], tuple[float | None, str]]:
    extracted: dict[tuple[str, str], tuple[float | None, str]] = {}
    if not payload:
        return extracted
    for balance in payload.get("balances") or []:
        if not isinstance(balance, dict):
            continue
        if balance.get("error"):
            continue
        service_name = str(balance.get("name", "")).strip()
        if not service_name:
            continue
        infos = balance.get("infos") or []
        if isinstance(infos, list) and infos:
            for info in infos:
                if not isinstance(info, dict):
                    continue
                currency = str(info.get("currency", "")).strip()
                raw_total = str(info.get("total", "")).strip()
                if not raw_total:
                    continue
                try:
                    numeric_total: float | None = float(raw_total)
                except ValueError:
                    numeric_total = None
                display = format_currency(raw_total, currency) if currency else raw_total
                extracted[(service_name, currency)] = (numeric_total, display)
        else:
            summary = str(balance.get("summary", "")).strip()
            if summary and summary != "N/A":
                extracted[(service_name, "")] = (None, summary)
    return extracted


def _filter_services_for_model(
    services: list[dict[str, Any]],
    runner_name: str,
    model: str | None,
) -> list[dict[str, Any]]:
    if runner_name.strip().lower() != "agy" or not model:
        return services
    lowered_model = model.lower()
    if "gemini" in lowered_model:
        matched = [item for item in services if "gemini" in str(item.get("name", "")).lower()]
        return matched or services
    if "claude" in lowered_model or "gpt" in lowered_model:
        matched = [
            item
            for item in services
            if "claude" in str(item.get("name", "")).lower() or "gpt" in str(item.get("name", "")).lower()
        ]
        return matched or services
    return services


def serialize_usage_report(report: UsageReport | None) -> dict[str, Any] | None:
    if report is None:
        return None
    return report.model_dump()


def compute_job_usage(
    before_report: UsageReport | None,
    after_report: UsageReport | None,
    *,
    runner_name: str,
    model: str | None = None,
) -> JobUsage | None:
    before_payload = serialize_usage_report(before_report)
    after_payload = serialize_usage_report(after_report)
    if before_payload is None and after_payload is None:
        return None

    before_services = (before_payload or {}).get("services", [])
    after_services = (after_payload or {}).get("services", [])

    filtered_before = _filter_services_for_model(before_services, runner_name, model)
    filtered_after = _filter_services_for_model(after_services, runner_name, model)

    before_by_name = {
        str(entry.get("name", "")): entry
        for entry in filtered_before
        if isinstance(entry, dict)
    }
    after_by_name = {
        str(entry.get("name", "")): entry
        for entry in filtered_after
        if isinstance(entry, dict)
    }

    ordered_names: list[str] = []
    for name in list(before_by_name.keys()) + list(after_by_name.keys()):
        if name and name not in ordered_names:
            ordered_names.append(name)

    deltas: list[ServiceUsageDelta] = []
    for service_name in ordered_names:
        before_limits = (before_by_name.get(service_name) or {}).get("limits") or {}
        after_limits = (after_by_name.get(service_name) or {}).get("limits") or {}
        period_deltas: list[PeriodUsageDelta] = []
        for period in PERIODS:
            before_info = before_limits.get(period)
            after_info = after_limits.get(period)
            if before_info is None and after_info is None:
                continue
            before_used = float(before_info["used"]) if isinstance(before_info, dict) and "used" in before_info else None
            after_used = float(after_info["used"]) if isinstance(after_info, dict) and "used" in after_info else None
            reset_label = None
            if isinstance(after_info, dict) and after_info.get("reset"):
                reset_label = str(after_info["reset"])
            elif isinstance(before_info, dict) and before_info.get("reset"):
                reset_label = str(before_info["reset"])
            spent: float | None = None
            if before_used is not None and after_used is not None:
                raw_diff = round(after_used - before_used, 2)
                spent = raw_diff if raw_diff >= 0 else None
            period_deltas.append(
                PeriodUsageDelta(
                    period=period,
                    before_used=round(before_used, 2) if before_used is not None else None,
                    after_used=round(after_used, 2) if after_used is not None else None,
                    spent=spent,
                    reset=reset_label,
                )
            )
        if period_deltas:
            deltas.append(ServiceUsageDelta(service=service_name, periods=period_deltas))

    balance_deltas: list[BalanceUsageDelta] = []
    before_balances = _extract_balance_entries(before_payload)
    after_balances = _extract_balance_entries(after_payload)
    ordered_balance_keys: list[tuple[str, str]] = []
    for key in list(before_balances.keys()) + list(after_balances.keys()):
        if key not in ordered_balance_keys:
            ordered_balance_keys.append(key)

    for service_name, currency in ordered_balance_keys:
        before_entry = before_balances.get((service_name, currency))
        after_entry = after_balances.get((service_name, currency))
        before_total = before_entry[0] if before_entry is not None else None
        before_summary = before_entry[1] if before_entry is not None else None
        after_total = after_entry[0] if after_entry is not None else None
        after_summary = after_entry[1] if after_entry is not None else None
        spent_balance: float | None = None
        if before_total is not None and after_total is not None:
            raw_balance_diff = round(before_total - after_total, 4)
            spent_balance = raw_balance_diff if raw_balance_diff >= 0 else None
        balance_deltas.append(
            BalanceUsageDelta(
                service=service_name,
                currency=currency or None,
                before_total=round(before_total, 4) if before_total is not None else None,
                after_total=round(after_total, 4) if after_total is not None else None,
                spent=spent_balance,
                before_summary=before_summary,
                after_summary=after_summary,
            )
        )

    return JobUsage(
        before=before_payload,
        after=after_payload,
        delta=deltas,
        balance_delta=balance_deltas,
    )


def format_usage_log_line(
    label: str,
    report: UsageReport | None,
    *,
    runner_name: str,
    model: str | None = None,
) -> str | None:
    if report is None:
        return None
    serialized = report.model_dump()
    services = _filter_services_for_model(serialized.get("services", []), runner_name, model)
    parts: list[str] = []
    for service in services:
        name = service.get("name", runner_name)
        limits = service.get("limits") or {}
        if not limits:
            continue
        period_chunks = []
        for period in PERIODS:
            info = limits.get(period)
            if not isinstance(info, dict):
                continue
            used = info.get("used")
            if used is not None:
                period_chunks.append(f"{period} {used:g}%")
        if period_chunks:
            parts.append(f"{name}: {', '.join(period_chunks)}")
    for balance in serialized.get("balances") or []:
        if not isinstance(balance, dict):
            continue
        if balance.get("error"):
            continue
        name = str(balance.get("name", "")).strip()
        summary = str(balance.get("summary", "")).strip()
        if name and summary and summary != "N/A":
            parts.append(f"{name}: {summary}")
    if not parts:
        return None
    return f"[maestro] usage {label}: {' | '.join(parts)}\n"


def format_usage_delta_log_line(job_usage: JobUsage | None) -> str | None:
    if job_usage is None or (not job_usage.delta and not job_usage.balance_delta):
        return None
    parts: list[str] = []
    for service_delta in job_usage.delta:
        period_chunks: list[str] = []
        for entry in service_delta.periods:
            if entry.before_used is not None and entry.after_used is not None:
                if entry.spent is not None:
                    period_chunks.append(
                        f"{entry.period} {entry.before_used:g}% -> {entry.after_used:g}% (+{entry.spent:g}%)"
                    )
                else:
                    period_chunks.append(
                        f"{entry.period} {entry.before_used:g}% -> {entry.after_used:g}% (reset)"
                    )
        if period_chunks:
            parts.append(f"{service_delta.service}: {', '.join(period_chunks)}")
    for balance_item in job_usage.balance_delta:
        if balance_item.before_summary and balance_item.after_summary:
            if balance_item.spent is not None:
                spent_label = _format_currency_amount(balance_item.spent, balance_item.currency)
                parts.append(
                    f"{balance_item.service}: {balance_item.before_summary} -> "
                    f"{balance_item.after_summary} (-{spent_label})"
                )
            else:
                parts.append(
                    f"{balance_item.service}: {balance_item.before_summary} -> "
                    f"{balance_item.after_summary} (topped up)"
                )
    if not parts:
        return None
    return f"[maestro] usage spent: {' | '.join(parts)}\n"
