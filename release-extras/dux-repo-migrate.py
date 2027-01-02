#!/usr/bin/env python3
"""Bilingual migration helper for the Dux / Y900 pacman repositories.

中文：把已安装系统从旧源切换到签名 pacman 仓库（只切源，不升级软件包）。
English: Switch an installed system to the signed pacman repositories (source
switch only; it never upgrades installed packages).

Supported subcommands / 支持子命令:
  plan      只读检查并生成迁移计划 / read-only inspection and plan generation
  apply     需要 root，验证计划、备份并切换配置 / root-only apply with backup
  verify    核对配置、信任密钥与同步索引 / verify config, keys and sync DBs
  rollback  需要 root，恢复最近一次切换前的配置 / root-only config rollback
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import glob
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
PLAN_TTL_SECONDS = 3600
STATE_DIR = "/var/lib/dux-repo-migrate"
PLAN_DIR = "/var/tmp/dux-repo-migrate/plans"

KEY_SPECS = {
    "dux-kidult226-pacman": {
        "primary": "9EF89E1A74CF61579F5C2D1A8A1D43BE97D62A27",
        "subkey": "D029A9F414DD1AEB120653E511A610F9D228AC2D",
        "public_key_file": "dux-kidult226-pacman.asc",
    },
    "y900-pacman": {
        "primary": "FA4AD3B58D3840EC887B830A17631ED838728863",
        "subkey": "90BECBA4E924D053C21C0F274C88154EE170427E",
        "public_key_file": "y900-pacman.asc",
    },
}

REPO_SPECS = {
    "dux-aarch64": {
        "key": "dux-kidult226-pacman",
        "mirror_file": "/etc/pacman.d/dux-aarch64.mirrors",
        "server": "https://github.com/KIDult2226/dux-kidult226-pacman/releases/latest/download",
    },
    "dux-x86_64": {
        "key": "dux-kidult226-pacman",
        "mirror_file": "/etc/pacman.d/dux-x86_64.mirrors",
        "server": "https://github.com/KIDult2226/dux-kidult226-pacman/releases/latest/download",
    },
    "y900-device": {
        "key": "y900-pacman",
        "mirror_file": "/etc/pacman.d/y900-device.mirrors",
        "server": "https://github.com/KIDult2226/y900-pacman/releases/latest/download",
    },
}

MANAGED_BEGIN = "# BEGIN dux-repo-migrate"
MANAGED_END = "# END dux-repo-migrate"
MIRROR_MARKER = "# Managed by dux-repo-migrate"
TARGET_REPOS = {"dux-aarch64", "dux-x86_64", "y900-device"}

LANG = "both"


class MigrationError(RuntimeError):
    pass


def set_lang(lang: str) -> None:
    global LANG
    LANG = lang


def bi(zh: str, en: str) -> str:
    if LANG == "zh":
        return zh
    if LANG == "en":
        return en
    return f"{zh} / {en}"


def emit(zh: str, en: str) -> None:
    print(bi(zh, en))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def root_path(root: Path, absolute: str) -> Path:
    if root == Path("/"):
        return Path(absolute)
    return root / absolute.lstrip("/")


def read_text_if_exists(path: Path) -> str | None:
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise MigrationError(bi(f"路径不是普通文件：{path}", f"Path is not a regular file: {path}"))
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MigrationError(bi(f"无法读取 {path}：{exc}", f"Cannot read {path}: {exc}")) from exc


def mirror_content(repo: str) -> str:
    spec = REPO_SPECS[repo]
    return f"{MIRROR_MARKER}\nServer = {spec['server']}\n"


def desired_block(targets: list[str]) -> str:
    lines = [MANAGED_BEGIN]
    for repo in targets:
        spec = REPO_SPECS[repo]
        lines += [
            f"[{repo}]",
            "SigLevel = PackageRequired DatabaseRequired TrustedOnly",
            f"Include = {spec['mirror_file']}",
            "",
        ]
    lines.append(MANAGED_END)
    return "\n".join(lines) + "\n"


def detect_platform(root: Path) -> dict[str, str]:
    arch = platform.machine().lower()
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(arch, arch)
    board_path = root_path(root, "/etc/tb522fu/board")
    board = None
    if board_path.is_file():
        board = board_path.read_text(encoding="utf-8", errors="ignore").strip()
    compatible_path = root_path(root, "/proc/device-tree/compatible")
    compatible = ""
    if compatible_path.is_file():
        compatible = compatible_path.read_bytes().replace(b"\0", b" ").decode("utf-8", "ignore").strip()
    compatible_is_y900 = any(token in compatible for token in ("lenovo,y900", "qcom,sm8750"))
    if board_path.is_file() or compatible_is_y900:
        if arch != "aarch64":
            raise MigrationError(bi("检测到 Y900 板型标记但不是 aarch64；已中止。", "Y900 board marker found on a non-aarch64 system; refusing."))
        if board != "lenovo-tb522fu" or not compatible_is_y900:
            raise MigrationError(bi(
                "检测到 Y900 板型标记但板型/设备树不匹配 lenovo-tb522fu + lenovo,y900/qcom,sm8750；已中止。",
                "Board marker exists but board/device-tree does not match lenovo-tb522fu + lenovo,y900/qcom,sm8750; refusing.",
            ))
        return {"arch": "aarch64", "device": "y900", "board": board or "", "compatible": compatible}
    if arch == "aarch64":
        return {"arch": arch, "device": "generic-aarch64", "board": "", "compatible": compatible}
    if arch == "x86_64":
        return {"arch": arch, "device": "generic-x86_64", "board": "", "compatible": compatible}
    raise MigrationError(bi(f"不支持的架构：{arch}", f"Unsupported architecture: {arch}"))


def target_repos_for(platform_info: dict[str, str]) -> list[str]:
    if platform_info["device"] == "y900":
        return ["dux-aarch64", "y900-device"]
    if platform_info["arch"] == "aarch64":
        return ["dux-aarch64"]
    if platform_info["arch"] == "x86_64":
        return ["dux-x86_64"]
    raise MigrationError(bi("无法确定目标仓库。", "Cannot determine target repositories."))


def parse_sections(text: str) -> list[dict[str, Any]]:
    lines = text.splitlines(keepends=True)
    starts: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        match = re.match(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$", line.rstrip("\r\n"))
        if match:
            starts.append((index, match.group(1).strip()))
    sections = []
    for pos, (start, name) in enumerate(starts):
        end = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
        sections.append({"name": name, "start": start, "end": end})
    return sections


def active_include_paths(text: str) -> list[str]:
    result = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"^Include\s*=\s*(.+)$", stripped)
        if match:
            value = match.group(1).split("#", 1)[0].strip()
            if value:
                result.append(value)
    return result


def scan_includes(root: Path, main_text: str) -> tuple[list[tuple[str, str]], list[str]]:
    seen: set[str] = set()
    records: list[tuple[str, str]] = []
    warnings: list[str] = []

    def walk(text: str) -> None:
        for raw in active_include_paths(text):
            pattern = raw if raw.startswith("/") else f"/etc/{raw}"
            matches = glob.glob(str(root_path(root, pattern)))
            if not matches:
                warnings.append(bi(f"包含文件不存在：{raw}", f"Missing included file: {raw}"))
                continue
            for matched in sorted(matches):
                path = Path(matched)
                absolute = "/" + str(path.relative_to(root)) if root != Path("/") else str(path)
                if absolute in seen:
                    continue
                seen.add(absolute)
                if path.is_symlink() or not path.is_file():
                    warnings.append(bi(f"跳过非普通包含文件：{absolute}", f"Skipping non-regular include: {absolute}"))
                    continue
                try:
                    content = path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    warnings.append(bi(f"无法读取包含文件：{absolute}", f"Unreadable include: {absolute}"))
                    continue
                records.append((absolute, content))
                walk(content)

    walk(main_text)
    return records, warnings


def config_snapshot(root: Path) -> dict[str, Any]:
    main_path = root_path(root, "/etc/pacman.conf")
    main_text = read_text_if_exists(main_path)
    if main_text is None:
        raise MigrationError(bi("找不到 /etc/pacman.conf。", "/etc/pacman.conf was not found."))
    includes, warnings = scan_includes(root, main_text)
    digest = hashlib.sha256()
    digest.update(b"main\0" + main_text.encode("utf-8"))
    for absolute, content in sorted(includes):
        digest.update(b"include\0" + absolute.encode("utf-8") + b"\0" + content.encode("utf-8"))
    return {
        "main_text": main_text,
        "includes": includes,
        "warnings": warnings,
        "sha256": digest.hexdigest(),
    }


def key_status(root: Path, key_id: str) -> dict[str, Any]:
    spec = KEY_SPECS[key_id]
    fingerprint = spec["primary"]
    gnupg = root_path(root, "/etc/pacman.d/gnupg")
    result = {"key": key_id, "primary": fingerprint, "subkey": spec["subkey"], "status": "missing"}
    if not gnupg.is_dir():
        return result
    command = ["gpg", "--batch", "--homedir", str(gnupg), "--with-colons", "--list-keys", fingerprint]
    try:
        completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        result["status"] = "unknown"
        return result
    if completed.returncode != 0:
        return result
    lines = completed.stdout.splitlines()
    primary_seen = False
    signature_seen = False
    validity = None
    current_fpr = None
    for line in lines:
        fields = line.split(":")
        if fields[0] == "pub" and len(fields) > 4:
            primary_seen = True
            validity = fields[1]
        elif fields[0] in {"fpr"} and len(fields) > 9:
            current_fpr = fields[9]
            if current_fpr == spec["subkey"]:
                signature_seen = True
    if not primary_seen or validity not in {"u", "f"}:
        result["status"] = "untrusted"
    elif not signature_seen:
        result["status"] = "missing-subkey"
    else:
        result["status"] = "trusted"
    return result


def split_managed_block(lines: list[str]) -> tuple[int, int] | None:
    begin = [i for i, line in enumerate(lines) if line.strip() == MANAGED_BEGIN]
    end = [i for i, line in enumerate(lines) if line.strip() == MANAGED_END]
    if not begin and not end:
        return None
    if len(begin) != 1 or len(end) != 1 or begin[0] >= end[0]:
        raise MigrationError(bi("pacman.conf 中的 dux-repo-migrate 标记不完整，已中止。", "Incomplete dux-repo-migrate markers in pacman.conf; refusing."))
    return begin[0], end[0] + 1


def compute_new_config(main_text: str, targets: list[str], target_present: set[str], legacy_sections: list[dict[str, Any]]) -> tuple[str, bool, list[str]]:
    lines = main_text.splitlines(keepends=True)
    managed = split_managed_block(lines)
    if any(name in TARGET_REPOS for name in target_present):
        # Sections outside the managed block are never guessed at or removed.
        raise MigrationError(bi(
            "检测到已存在但不受 dux-repo-migrate 管理的目标仓库节；请先人工检查 pacman.conf/包含文件。",
            "A target repository section exists outside dux-repo-migrate management; inspect pacman.conf/includes manually.",
        ))
    if managed and legacy_sections:
        raise MigrationError(bi(
            "同时存在旧 [y900] 节和 dux-repo-migrate 管理块；请人工检查配置。",
            "Both a legacy [y900] section and dux-repo-migrate block exist; inspect the config manually.",
        ))
    block = desired_block(targets)
    if managed:
        begin, end = managed
        new_lines = lines[:begin] + [block] + lines[end:]
    elif legacy_sections:
        legacy = legacy_sections[0]
        new_lines = lines[:legacy["start"]] + [block] + lines[legacy["end"]:]
    else:
        original = main_text
        separator = "" if original.endswith("\n") or not original else "\n"
        new_lines = lines + ([separator] if separator else []) + [block]
    new_text = "".join(new_lines)
    return new_text, new_text != main_text, targets


def snapshot_state(root: Path) -> dict[str, Any]:
    platform_info = detect_platform(root)
    targets = target_repos_for(platform_info)
    config = config_snapshot(root)
    main_text = config["main_text"]
    main_sections = parse_sections(main_text)
    main_by_name: dict[str, list[dict[str, Any]]] = {}
    for section in main_sections:
        main_by_name.setdefault(section["name"], []).append(section)
    all_section_names = list(main_by_name)
    for absolute, content in config["includes"]:
        for section in parse_sections(content):
            name = section["name"]
            if name in TARGET_REPOS:
                raise MigrationError(bi(f"目标仓库 [{name}] 在主配置的包含文件 {absolute} 中定义，无法安全编辑。", f"Target [{name}] is defined in included file {absolute}; refusing to edit."))
            if name == "y900":
                raise MigrationError(bi(f"旧仓库 [y900] 位于包含文件 {absolute} 中，无法安全替换；请人工处理。", f"Legacy [y900] is defined in included file {absolute}; edit it manually."))
    lines = main_text.splitlines(keepends=True)
    managed = split_managed_block(lines)
    managed_sections: set[str] = set()
    if managed:
        block_text = "".join(lines[managed[0]:managed[1]])
        managed_sections = {s["name"] for s in parse_sections(block_text)}
    outside_targets = set(main_by_name) & TARGET_REPOS - managed_sections
    if outside_targets:
        raise MigrationError(bi(f"目标仓库节已存在于管理块外：{sorted(outside_targets)}", f"Target section exists outside managed block: {sorted(outside_targets)}"))
    legacy_sections = main_by_name.get("y900", [])
    if len(legacy_sections) > 1:
        raise MigrationError(bi("检测到重复 [y900] 节。", "Multiple [y900] sections detected."))
    if legacy_sections and managed:
        raise MigrationError(bi("检测到旧 [y900] 与 dux-repo-migrate 块同时存在。", "Legacy [y900] and dux-repo-migrate block both exist."))
    if legacy_sections:
        # Ensure absolute paths in the old section are safe to replace.
        legacy_lines = lines[legacy_sections[0]["start"]:legacy_sections[0]["end"]]
        if any("Include" in line and "/etc/" not in line for line in legacy_lines if not line.lstrip().startswith("#")):
            raise MigrationError(bi("旧 [y900] 节含未知 Include，无法安全替换。", "Legacy [y900] contains an unknown Include; refusing to replace."))
    new_text, config_changed, targets = compute_new_config(main_text, targets, set(main_by_name) - managed_sections, legacy_sections)
    # If a target section exists from the old managed block with a different repo set, reject.
    if managed and managed_sections != set(targets):
        raise MigrationError(bi("现有管理块中的仓库集合与当前平台不一致；请人工检查。", "Existing managed block repositories do not match this platform; inspect manually."))
    mirror_states: dict[str, Any] = {}
    actions: list[dict[str, Any]] = []
    for repo in targets:
        mirror_abs = REPO_SPECS[repo]["mirror_file"]
        mirror_path = root_path(root, mirror_abs)
        existing = read_text_if_exists(mirror_path)
        expected = mirror_content(repo)
        if existing is not None and existing != expected:
            if not existing.startswith(MIRROR_MARKER + "\n"):
                raise MigrationError(bi(f"已有非本工具管理的镜像文件：{mirror_abs}", f"Existing non-managed mirror file: {mirror_abs}"))
        mirror_states[repo] = {
            "path": mirror_abs,
            "before_sha256": sha256_bytes(existing.encode()) if existing is not None else None,
            "after_sha256": sha256_bytes(expected.encode()),
            "changed": existing != expected,
        }
        if existing != expected:
            actions.append({
                "kind": "write_file",
                "path": mirror_abs,
                "before_sha256": mirror_states[repo]["before_sha256"],
                "after_sha256": mirror_states[repo]["after_sha256"],
            })
    main_abs = "/etc/pacman.conf"
    if new_text != main_text:
        actions.insert(0, {
            "kind": "modify_pacman_conf",
            "path": main_abs,
            "before_sha256": sha256_bytes(main_text.encode()),
            "after_sha256": sha256_bytes(new_text.encode()),
            "legacy_y900_removed": bool(legacy_sections),
        })
    keys = {}
    for key_id in sorted({REPO_SPECS[repo]["key"] for repo in targets}):
        keys[key_id] = key_status(root, key_id)
    missing_keys = [item["key"] for item in keys.values() if item["status"] != "trusted"]
    return {
        "platform": platform_info,
        "targets": targets,
        "config": {
            "path": main_abs,
            "before_sha256": sha256_bytes(main_text.encode()),
            "after_sha256": sha256_bytes(new_text.encode()),
            "changed": new_text != main_text,
            "legacy_y900_removed": bool(legacy_sections),
            "snapshot_digest": config["sha256"],
            "warnings": config["warnings"],
            "new_text": new_text,
        },
        "mirrors": mirror_states,
        "keys": keys,
        "missing_keys": missing_keys,
        "actions": actions,
        "ready_for_apply": not missing_keys,
    }


def public_plan(state: dict[str, Any], *, created_at: str, expires_at: str) -> dict[str, Any]:
    # Never include the full pacman.conf (it may contain private repository URLs).
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "dux-repo-migrate-plan",
        "created_at": created_at,
        "expires_at": expires_at,
        "platform": state["platform"],
        "targets": state["targets"],
        "actions": state["actions"],
        "keys": state["keys"],
        "missing_keys": state["missing_keys"],
        "ready_for_apply": state["ready_for_apply"],
        "snapshot": {
            "config_sha256": state["config"]["snapshot_digest"],
            "config_before_sha256": state["config"]["before_sha256"],
            "config_after_sha256": state["config"]["after_sha256"],
            "mirrors": {
                repo: {
                    "path": info["path"],
                    "before_sha256": info["before_sha256"],
                    "after_sha256": info["after_sha256"],
                }
                for repo, info in state["mirrors"].items()
            },
            "keys": state["keys"],
        },
        "summary": {
            "zh": f"平台={state['platform']['device']}，目标仓库={', '.join(state['targets'])}，变更数={len(state['actions'])}",
            "en": f"platform={state['platform']['device']}, targets={', '.join(state['targets'])}, changes={len(state['actions'])}",
        },
    }


def plan_digest(plan: dict[str, Any]) -> str:
    body = {key: value for key, value in plan.items() if key != "plan_digest"}
    return sha256_bytes(canonical_json(body))


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def isoformat(value: dt.datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def parse_isoformat(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def write_atomic(path: Path, content: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None and path.exists():
        mode = path.stat().st_mode & 0o777
    if mode is None:
        mode = 0o644
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if temp.exists():
            temp.unlink()


def save_plan(root: Path, plan: dict[str, Any]) -> Path:
    digest = plan["plan_digest"]
    directory = root_path(root, PLAN_DIR) if root != Path("/") else Path(PLAN_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{digest}.json"
    write_atomic(path, canonical_json(plan), 0o644)
    return path


def load_plan(root: Path, digest: str | None, plan_file: str | None) -> tuple[dict[str, Any], Path]:
    if plan_file:
        path = Path(plan_file)
    elif digest:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise MigrationError(bi("计划摘要格式无效。", "Invalid plan digest format."))
        directory = root_path(root, PLAN_DIR) if root != Path("/") else Path(PLAN_DIR)
        path = directory / f"{digest}.json"
    else:
        raise MigrationError(bi("请提供 --plan <摘要> 或 --plan-file <文件>。", "Provide --plan <digest> or --plan-file <file>."))
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MigrationError(bi(f"无法读取计划：{exc}", f"Cannot read plan: {exc}")) from exc
    if not isinstance(plan, dict):
        raise MigrationError(bi("计划不是 JSON 对象。", "Plan is not a JSON object."))
    embedded = plan.get("plan_digest")
    computed = plan_digest(plan)
    if embedded != computed:
        raise MigrationError(bi("计划摘要不匹配，可能被修改。", "Plan digest mismatch; the plan may have been modified."))
    if digest and embedded != digest:
        raise MigrationError(bi("计划文件与 --plan 摘要不一致。", "Plan file does not match --plan digest."))
    return plan, path


def validate_plan_against_state(plan: dict[str, Any], root: Path) -> dict[str, Any]:
    if plan.get("schema_version") != SCHEMA_VERSION or plan.get("kind") != "dux-repo-migrate-plan":
        raise MigrationError(bi("计划格式或版本不受支持。", "Unsupported plan format or version."))
    expires = parse_isoformat(plan["expires_at"])
    if now_utc() > expires:
        raise MigrationError(bi("计划已过期，请重新运行 plan。", "Plan has expired; run plan again."))
    state = snapshot_state(root)
    snap = plan.get("snapshot")
    if not isinstance(snap, dict):
        raise MigrationError(bi("计划缺少快照。", "Plan is missing a snapshot."))
    current = {
        "config_sha256": state["config"]["snapshot_digest"],
        "config_before_sha256": state["config"]["before_sha256"],
        "config_after_sha256": state["config"]["after_sha256"],
        "mirrors": {
            repo: {
                "path": info["path"],
                "before_sha256": info["before_sha256"],
                "after_sha256": info["after_sha256"],
            }
            for repo, info in state["mirrors"].items()
        },
        "keys": state["keys"],
    }
    if current != snap:
        raise MigrationError(bi("系统配置或密钥状态在 plan 后发生变化，请重新运行 plan。", "System config or key trust changed after plan; rerun plan."))
    if not state["ready_for_apply"]:
        raise MigrationError(bi(
            "所需仓库密钥尚未受信；请先按指南核对指纹并用 pacman-key --lsign-key 建立信任后重新 plan。",
            "Required repository key(s) are not trusted; verify fingerprints and use pacman-key --lsign-key, then rerun plan.",
        ))
    return state


def backup_dir(root: Path, backup_id: str) -> Path:
    return root_path(root, STATE_DIR) / "backups" / backup_id


def perform_restore(root: Path, backup_id: str, *, force: bool = False) -> None:
    directory = backup_dir(root, backup_id)
    manifest_path = directory / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MigrationError(bi(f"无法读取恢复清单 {backup_id}：{exc}", f"Cannot read rollback manifest {backup_id}: {exc}")) from exc
    for entry in manifest.get("files", []):
        absolute = entry["path"]
        target = root_path(root, absolute)
        current_sha = sha256_file(target) if target.is_file() and not target.is_symlink() else None
        if not force and current_sha != entry.get("applied_sha256"):
            raise MigrationError(bi(
                f"{absolute} 在 apply 后被修改；为避免覆盖用户修改已中止（可用 --force）。",
                f"{absolute} changed after apply; refusing to overwrite without --force.",
            ))
        if entry.get("existed"):
            backup_file = directory / entry["backup_file"]
            if not backup_file.is_file() or sha256_file(backup_file) != entry.get("original_sha256"):
                raise MigrationError(bi("备份文件缺失或校验失败。", "Backup file is missing or failed checksum."))
            write_atomic(target, backup_file.read_bytes(), entry.get("mode"))
        else:
            if target.exists():
                target.unlink()
    manifest["rolled_back_at"] = isoformat(now_utc())
    write_atomic(manifest_path, canonical_json(manifest), 0o600)


def cmd_plan(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    state = snapshot_state(root)
    created = now_utc()
    plan = public_plan(state, created_at=isoformat(created), expires_at=isoformat(created + dt.timedelta(seconds=PLAN_TTL_SECONDS)))
    plan["plan_digest"] = plan_digest(plan)
    saved = save_plan(root, plan)
    if args.output:
        write_atomic(Path(args.output), canonical_json(plan), 0o644)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if state["ready_for_apply"] else 2
    emit(f"计划摘要 / Plan digest: {plan['plan_digest']}", f"Plan digest: {plan['plan_digest']}")
    emit(f"计划文件 / Plan file: {saved}", f"Plan file: {saved}")
    emit(f"平台 / Platform: {state['platform']['device']} ({state['platform']['arch']})", f"Platform: {state['platform']['device']} ({state['platform']['arch']})")
    emit(f"目标仓库 / Target repositories: {', '.join(state['targets'])}", f"Target repositories: {', '.join(state['targets'])}")
    if state["actions"]:
        emit(f"将执行的变更 / Planned changes: {len(state['actions'])}", f"Planned changes: {len(state['actions'])}")
        for action in state["actions"]:
            emit(f"  - {action['kind']} {action['path']}", f"  - {action['kind']} {action['path']}")
    else:
        emit("已经是目标配置，无需修改。", "Already in the target configuration; no changes needed.")
    for warning in state["config"]["warnings"]:
        emit(f"提示 / Notice: {warning}", f"Notice: {warning}")
    for item in state["keys"].values():
        emit(f"密钥 / Key {item['key']}: {item['status']} ({item['primary']})", f"Key {item['key']}: {item['status']} ({item['primary']})")
    if state["missing_keys"]:
        emit(
            "所需密钥尚未受信。请按 MIGRATION.md 核对完整指纹并用 pacman-key 建立信任，然后重新运行 plan。",
            "Required keys are not trusted. Verify full fingerprints per MIGRATION.md and trust them with pacman-key, then rerun plan.",
        )
        return 2
    emit(
        "下一步 / Next: sudo python3 dux-repo-migrate.py apply --plan " + plan["plan_digest"],
        "Next: sudo python3 dux-repo-migrate.py apply --plan " + plan["plan_digest"],
    )
    if not state["actions"]:
        emit("当前无需变更；verify 可检查配置与索引。", "Nothing to change; verify can inspect config and indexes.")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if root == Path("/") and os.geteuid() != 0:
        raise MigrationError(bi("apply 需要 root 权限。", "apply requires root privileges."))
    lock_path = root_path(root, "/var/lib/pacman/db.lck")
    if lock_path.exists():
        raise MigrationError(bi("pacman 数据库锁存在，可能正在运行更新；已中止。", "pacman database lock exists (another package operation may be running); refusing."))
    plan, _ = load_plan(root, args.plan, args.plan_file)
    state = validate_plan_against_state(plan, root)
    if not state["actions"]:
        emit("计划没有需要执行的变更。", "The plan has no changes to apply.")
        return 0
    if args.no_sync:
        emit("已指定 --no-sync：只切换配置文件；请随后自行运行 pacman -Sy。", "--no-sync set: configuration files only; run pacman -Sy afterwards.")
    if root == Path("/") and not args.no_sync and shutil.which("pacman") is None:
        raise MigrationError(bi("找不到 pacman 命令。", "pacman command was not found."))
    backup_id = now_utc().strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
    directory = backup_dir(root, backup_id)
    files_dir = directory / "files"
    files_dir.mkdir(parents=True, exist_ok=False)
    os.chmod(directory.parent, 0o700)
    os.chmod(directory, 0o700)
    os.chmod(files_dir, 0o700)
    entries: list[dict[str, Any]] = []
    targets_to_write: list[tuple[str, bytes]] = []
    targets_to_write.append(("/etc/pacman.conf", state["config"]["new_text"].encode("utf-8")))
    for repo, info in state["mirrors"].items():
        if info["changed"]:
            targets_to_write.append((info["path"], mirror_content(repo).encode("utf-8")))
    try:
        for absolute, new_bytes in targets_to_write:
            path = root_path(root, absolute)
            existed = path.exists()
            if existed and (path.is_symlink() or not path.is_file()):
                raise MigrationError(bi(f"目标不是普通文件：{absolute}", f"Target is not a regular file: {absolute}"))
            original = path.read_bytes() if existed else None
            mode = path.stat().st_mode & 0o777 if existed else 0o644
            backup_rel = None
            if existed:
                backup_rel = str(Path("files") / absolute.lstrip("/"))
                backup_path = directory / backup_rel
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(backup_path, original, 0o600)
            entries.append({
                "path": absolute,
                "existed": existed,
                "mode": mode,
                "original_sha256": sha256_bytes(original) if original is not None else None,
                "backup_file": backup_rel,
                "applied_sha256": sha256_bytes(new_bytes),
            })
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "id": backup_id,
            "applied_at": isoformat(now_utc()),
            "plan_digest": plan["plan_digest"],
            "targets": state["targets"],
            "files": entries,
        }
        write_atomic(directory / "manifest.json", canonical_json(manifest), 0o600)
        for absolute, new_bytes in targets_to_write:
            path = root_path(root, absolute)
            existing_mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
            write_atomic(path, new_bytes, existing_mode)
        if not args.no_sync:
            emit("正在刷新仓库索引（pacman -Sy）。", "Refreshing repository indexes (pacman -Sy).")
            completed = subprocess.run(["pacman", "-Sy", "--noconfirm"], check=False)
            if completed.returncode != 0:
                emit("pacman -Sy 失败，正在自动回滚配置。", "pacman -Sy failed; rolling back configuration.")
                perform_restore(root, backup_id, force=True)
                manifest_path = directory / "manifest.json"
                manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest_obj["rollback_reason"] = "pacman -Sy failed"
                write_atomic(manifest_path, canonical_json(manifest_obj), 0o600)
                return 1
    except Exception:
        # If a partial write already happened, attempt restoration of written files.
        if (directory / "manifest.json").is_file():
            try:
                perform_restore(root, backup_id, force=True)
            except Exception:
                pass
        raise
    emit(f"已切换软件源。恢复编号 / Backup ID: {backup_id}", f"Source switch applied. Backup ID: {backup_id}")
    emit("已安装的软件包未变更。请运行 verify，再单独检查并执行 pacman -Syu。", "Installed packages were not changed. Run verify, then review and run pacman -Syu separately.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    state = snapshot_state(root)
    problems: list[dict[str, str]] = []
    if state["actions"]:
        problems.append({"code": "config-not-migrated", "zh": "配置尚未切换或需要重新运行 apply。", "en": "Configuration is not migrated or needs apply."})
    for key_id, info in state["keys"].items():
        if info["status"] != "trusted":
            problems.append({"code": "key-untrusted", "zh": f"密钥 {key_id} 尚未受信：{info['status']}", "en": f"Key {key_id} is not trusted: {info['status']}"})
    sync_dir = root_path(root, "/var/lib/pacman/sync")
    db_status = {}
    for repo in state["targets"]:
        db = sync_dir / f"{repo}.db"
        sig = sync_dir / f"{repo}.db.sig"
        exists = db.is_file() and sig.is_file()
        db_status[repo] = {"db_exists": db.is_file(), "sig_exists": sig.is_file()}
        if not exists:
            problems.append({"code": "sync-db-missing", "zh": f"{repo} 的同步索引或签名缺失。", "en": f"Sync index or signature for {repo} is missing."})
    result = {
        "schema_version": SCHEMA_VERSION,
        "platform": state["platform"],
        "targets": state["targets"],
        "actions_needed": state["actions"],
        "keys": state["keys"],
        "sync_dbs": db_status,
        "problems": problems,
        "ok": not problems,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    emit(f"平台 / Platform: {state['platform']['device']} ({state['platform']['arch']})", f"Platform: {state['platform']['device']} ({state['platform']['arch']})")
    for repo in state["targets"]:
        emit(f"仓库 / Repo {repo}: 配置{'正常' if not state['actions'] else '待切换'}, 索引 {db_status[repo]}", f"Repo {repo}: config {'ok' if not state['actions'] else 'pending'}, sync DB {db_status[repo]}")
    for key_id, info in state["keys"].items():
        emit(f"密钥 / Key {key_id}: {info['status']}", f"Key {key_id}: {info['status']}")
    if result["ok"]:
        emit("验证通过。", "Verification passed.")
        return 0
    for problem in problems:
        emit(f"问题 / Problem [{problem['code']}]: {problem['zh']}", f"问题 / Problem [{problem['code']}]: {problem['en']}")
    return 1


def cmd_rollback(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if root == Path("/") and os.geteuid() != 0:
        raise MigrationError(bi("rollback 需要 root 权限。", "rollback requires root privileges."))
    backup_id = args.id
    if not re.fullmatch(r"[A-Za-z0-9._-]+", backup_id):
        raise MigrationError(bi("恢复编号格式无效。", "Invalid backup ID format."))
    directory = backup_dir(root, backup_id)
    if not (directory / "manifest.json").is_file():
        raise MigrationError(bi(f"找不到恢复编号 {backup_id}。", f"Backup ID {backup_id} was not found."))
    perform_restore(root, backup_id, force=args.force)
    emit(f"已恢复恢复编号 {backup_id} 之前的配置文件。", f"Restored configuration files from backup {backup_id}.")
    emit("此操作不降级已升级的软件包；如已运行 pacman -Syu，请另行按发布说明处理。", "This does not downgrade packages; handle package rollback separately if pacman -Syu was already run.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=bi(
            "在已安装系统上启用签名的 Dux/Y900 pacman 仓库（只切源，不改软件包）。",
            "Enable the signed Dux/Y900 pacman repositories on an installed system (source switch only).",
        ),
        epilog=bi(
            "完整中文/English 操作说明见同目录 MIGRATION.md。",
            "See MIGRATION.md next to this script for the full bilingual guide.",
        ),
    )
    parser.add_argument("--root", default="/", help=bi("目标根目录（默认 /）", "target root (default /)"))
    parser.add_argument("--lang", choices=("both", "zh", "en"), default="both", help=bi("输出语言", "output language"))
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help=bi("只读检查并生成计划", "read-only inspect and generate plan"))
    plan.add_argument("--json", action="store_true")
    plan.add_argument("--output", help=bi("额外保存计划 JSON 的路径（会包含不敏感配置摘要，不含原始 pacman.conf）", "also write plan JSON to this path (contains hashes, never raw pacman.conf)"))
    plan.set_defaults(func=cmd_plan)
    apply_p = sub.add_parser("apply", help=bi("验证计划、备份并切换配置（需要 root）", "verify plan, backup and switch config (root)"))
    apply_p.add_argument("--plan", help=bi("plan 输出的 64 位计划摘要", "64-character plan digest printed by plan"))
    apply_p.add_argument("--plan-file", help=bi("计划 JSON 文件路径", "path to plan JSON file"))
    apply_p.add_argument("--no-sync", action="store_true", help=bi("只写配置，不运行 pacman -Sy", "write config only; do not run pacman -Sy"))
    apply_p.set_defaults(func=cmd_apply)
    verify = sub.add_parser("verify", help=bi("核对配置、密钥与同步索引", "verify configuration, keys and sync DBs"))
    verify.add_argument("--json", action="store_true")
    verify.set_defaults(func=cmd_verify)
    rollback = sub.add_parser("rollback", help=bi("恢复 apply 前配置（需要 root）", "restore pre-apply config (root)"))
    rollback.add_argument("--id", required=True, help=bi("apply 输出的恢复编号", "backup ID printed by apply"))
    rollback.add_argument("--force", action="store_true", help=bi("即使 apply 后文件被修改也恢复", "restore even if files changed after apply"))
    rollback.set_defaults(func=cmd_rollback)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    set_lang(args.lang)
    try:
        return int(args.func(args))
    except MigrationError as exc:
        print(f"错误 / Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(bi("已取消。/ Cancelled.", "已取消。/ Cancelled."), file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())