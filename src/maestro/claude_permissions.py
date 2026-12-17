from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatch
import json
import os
import re
from typing import Any
from urllib.parse import urlparse


EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
COMPOUND_SPLIT_PATTERN = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")


@dataclass
class ClaudePermissions:
    allow_rules: list[str] = field(default_factory=list)
    deny_rules: list[str] = field(default_factory=list)
    default_mode: str | None = None


def _read_settings_file(file_path: str) -> dict[str, Any]:
    if not os.path.isfile(file_path):
        return {}
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            parsed = json.load(handle)
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def load_claude_permissions(
    repo_path: str,
    *,
    user_settings_path: str | None = None,
) -> ClaudePermissions:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    user_file = (
        os.path.abspath(os.path.expanduser(user_settings_path))
        if user_settings_path is not None
        else os.path.expanduser("~/.claude/settings.json")
    )
    candidate_files = [
        user_file,
        os.path.join(abs_repo, ".claude", "settings.json"),
        os.path.join(abs_repo, ".claude", "settings.local.json"),
    ]

    allow_rules: list[str] = []
    deny_rules: list[str] = []
    default_mode: str | None = None

    for settings_path in candidate_files:
        payload = _read_settings_file(settings_path)
        perms = payload.get("permissions")
        if not isinstance(perms, dict):
            continue
        raw_allow = perms.get("allow")
        if isinstance(raw_allow, list):
            for entry in raw_allow:
                if isinstance(entry, str) and entry.strip():
                    allow_rules.append(entry.strip())
        raw_deny = perms.get("deny")
        if isinstance(raw_deny, list):
            for entry in raw_deny:
                if isinstance(entry, str) and entry.strip():
                    deny_rules.append(entry.strip())
        raw_mode = perms.get("defaultMode")
        if isinstance(raw_mode, str) and raw_mode.strip():
            default_mode = raw_mode.strip()

    return ClaudePermissions(
        allow_rules=allow_rules,
        deny_rules=deny_rules,
        default_mode=default_mode,
    )


def _parse_rule(rule: str) -> tuple[str, str | None]:
    stripped = rule.strip()
    if "(" in stripped and stripped.endswith(")"):
        open_idx = stripped.index("(")
        tool_name = stripped[:open_idx].strip()
        specifier = stripped[open_idx + 1 : -1].strip()
        return tool_name, specifier
    return stripped, None


def _match_bash_specifier(command: str, specifier: str) -> bool:
    cmd = command.strip()
    if not cmd:
        return False
    if specifier in ("*", ":*"):
        return True
    if specifier.endswith(":*"):
        prefix = specifier[:-2].strip()
        if not prefix:
            return True
        return cmd == prefix or cmd.startswith(f"{prefix} ") or cmd.startswith(f"{prefix}\t")
    if "*" in specifier or "?" in specifier:
        return fnmatch(cmd, specifier)
    return cmd == specifier


def _normalize_candidate_paths(raw_path: str, repo_path: str) -> list[str]:
    cleaned = raw_path.strip()
    if not cleaned:
        return []
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    expanded = os.path.expanduser(cleaned)
    abs_target = os.path.abspath(expanded if os.path.isabs(expanded) else os.path.join(abs_repo, expanded))
    candidates = [abs_target.replace("\\", "/")]
    try:
        if os.path.commonpath([abs_repo, abs_target]) == abs_repo:
            rel_target = os.path.relpath(abs_target, abs_repo).replace("\\", "/")
            candidates.append(rel_target)
            candidates.append(f"./{rel_target}")
    except ValueError:
        pass
    return candidates


def _match_path_specifier(raw_path: str, specifier: str, repo_path: str) -> bool:
    if not raw_path:
        return False
    norm_spec = specifier.strip().replace("\\", "/")
    if norm_spec.startswith("//"):
        norm_spec = norm_spec[1:]
    candidates = _normalize_candidate_paths(raw_path, repo_path)
    for candidate in candidates:
        if fnmatch(candidate, norm_spec):
            return True
        if norm_spec.endswith("/**"):
            prefix = norm_spec[:-3].rstrip("/")
            if candidate == prefix or candidate.startswith(f"{prefix}/"):
                return True
    return False


def _match_single_rule(
    rule: str,
    tool_name: str,
    tool_input: dict[str, Any],
    repo_path: str,
) -> bool:
    rule_tool, specifier = _parse_rule(rule)
    if rule_tool != tool_name:
        return False
    if specifier is None:
        return True

    if tool_name == "Bash":
        raw_cmd = str(tool_input.get("command") or "").strip()
        if not raw_cmd:
            return False
        return _match_bash_specifier(raw_cmd, specifier)

    if tool_name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep"):
        raw_path = str(tool_input.get("file_path") or tool_input.get("path") or "")
        return _match_path_specifier(raw_path, specifier, repo_path)

    if tool_name == "WebFetch":
        raw_url = str(tool_input.get("url") or "")
        if specifier.startswith("domain:"):
            expected_domain = specifier[len("domain:") :].strip().lower()
            host = (urlparse(raw_url).hostname or "").lower()
            return host == expected_domain or host.endswith(f".{expected_domain}")
        return fnmatch(raw_url, specifier)

    return fnmatch(json.dumps(tool_input, sort_keys=True), specifier)


def _match_rule_list(
    rules: list[str],
    tool_name: str,
    tool_input: dict[str, Any],
    repo_path: str,
    *,
    require_all_segments: bool = True,
) -> str | None:
    if tool_name == "Bash":
        raw_cmd = str(tool_input.get("command") or "").strip()
        segments = [seg.strip() for seg in COMPOUND_SPLIT_PATTERN.split(raw_cmd) if seg.strip()]
        if len(segments) > 1:
            matched_rules: list[str] = []
            for segment in segments:
                seg_match = None
                for rule in rules:
                    if _match_single_rule(rule, "Bash", {"command": segment}, repo_path):
                        seg_match = rule
                        break
                if seg_match is not None:
                    if not require_all_segments:
                        return seg_match
                    matched_rules.append(seg_match)
                elif require_all_segments:
                    return None
            if require_all_segments and matched_rules:
                return ", ".join(dict.fromkeys(matched_rules))
            return None

    for rule in rules:
        if _match_single_rule(rule, tool_name, tool_input, repo_path):
            return rule

    return None


def _is_path_inside_repo(raw_path: str, repo_path: str) -> bool:
    if not raw_path or not raw_path.strip():
        return False
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    expanded = os.path.expanduser(raw_path.strip())
    abs_target = os.path.abspath(expanded if os.path.isabs(expanded) else os.path.join(abs_repo, expanded))
    try:
        return os.path.commonpath([abs_repo, abs_target]) == abs_repo
    except ValueError:
        return False


def match_claude_auto_approve(
    tool_name: str,
    tool_input: dict[str, Any],
    repo_path: str,
    permissions: ClaudePermissions | None = None,
) -> str | None:
    perms = permissions if permissions is not None else load_claude_permissions(repo_path)

    if (
        _match_rule_list(
            perms.deny_rules,
            tool_name,
            tool_input,
            repo_path,
            require_all_segments=False,
        )
        is not None
    ):
        return None

    matched_allow = _match_rule_list(
        perms.allow_rules,
        tool_name,
        tool_input,
        repo_path,
        require_all_segments=True,
    )
    if matched_allow is not None:
        return matched_allow

    if perms.default_mode == "acceptEdits" and tool_name in EDIT_TOOLS:
        raw_path = str(tool_input.get("file_path") or tool_input.get("path") or "")
        if _is_path_inside_repo(raw_path, repo_path):
            return "defaultMode=acceptEdits"

    return None
