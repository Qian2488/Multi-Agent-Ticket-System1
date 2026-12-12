"""发布产物门禁：拒绝把密钥、数据库 dump 与 PII 打进发布目录/zip。

用法（仓库根目录）
    python scripts/check_release_artifacts.py dist/
    python scripts/check_release_artifacts.py dist/app-src.zip
    python scripts/check_release_artifacts.py dist/app.zip dist/source/

退出码
    0  未命中任何规则
    1  发现禁止文件或敏感内容（不会打印命中的原文，避免二次泄露）
    2  参数/路径错误

设计取舍
    - 只依赖标准库，可在最小 CI 镜像里直接跑；
    - zip 不解压到磁盘，直接按成员名与文本内容扫描；
    - 单文件超过 MAX_SCAN_BYTES 时只校验文件名，不读内容（避免内存/耗时失控）；
    - 测试夹具可能故意构造 PII/DSN 样本，门禁按目录跳过；发布包本身不应包含测试资产。
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_SCAN_BYTES = 5 * 1024 * 1024
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
             "node_modules", "tests"}
ALLOWED_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
# 文档/演示数据里的保留示例域名，不算 PII 泄露。
SAMPLE_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "test.com", "localhost"}
# 内容级 allowlist：第三方 vendor 资源与 demo seed 的示例数据不参与对应规则。
CONTENT_SKIP_PREFIXES: dict[str, frozenset[str]] = {
    "api/static/swagger-ui": frozenset({"*"}),
    "docker/mysql-init": frozenset({"phone", "email"}),
}


@dataclass(frozen=True)
class Finding:
    location: str          # 文件路径；zip 内为 "<zip>!<member>"
    rule: str              # 规则名（env-file / logs-sql / phone / ...）
    line: int | None = None

    def describe(self) -> str:
        suffix = f":{self.line}" if self.line is not None else ""
        return f"[FAIL] {self.rule:<14} {self.location}{suffix}"


# 内容规则只做“存在性”判断；命中后仅报告位置，不回显原文。
CONTENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 前后不能是十六进制字符：排除 trace_id（如 17968703629f）这类 11 位数字串。
    ("phone", re.compile(r"(?<![0-9A-Fa-f])1[3-9]\d{9}(?![0-9A-Fa-f])")),
    ("email", re.compile(r"(?i)\b[\w.+-]+@[\w-]+\.[A-Za-z]{2,}\b")),
    # 只命中“带真实口令”的 DSN；{user}:{password} / root:<password> 这类占位符不算。
    ("mysql-dsn", re.compile(
        r"mysql" + r"\+pymysql://[^\s:@/]+:(?!\{|<)[^\s@/]+@", re.I)),
    ("bearer-token", re.compile(r"\b" + "Bea" + r"rer\s+(?!<)[A-Za-z0-9._~+/=-]{8,}")),
    ("api-key", re.compile(r"\b" + "sk" + r"-[A-Za-z0-9]{8,}")),
)


def _rel_posix(value: str) -> str:
    return str(value or "").replace("\\", "/").lstrip("./")


def _rule_skipped(rel_path: str, rule: str) -> bool:
    rel = _rel_posix(rel_path)
    for prefix, rules in CONTENT_SKIP_PREFIXES.items():
        # zip 成员通常带 "<tag>/" 根前缀，按路径段匹配而不是只看开头。
        if (rel == prefix or rel.startswith(prefix + "/")
                or f"/{prefix}/" in f"/{rel}/"):
            return "*" in rules or rule in rules
    return False


def _is_sample_email(value: str) -> bool:
    domain = str(value or "").rsplit("@", 1)[-1].strip().lower()
    return domain in SAMPLE_EMAIL_DOMAINS


def _relative_parts(name: str) -> list[str]:
    return [part for part in name.replace("\\", "/").split("/") if part]


def forbidden_name_rule(name: str) -> str | None:
    """按文件名/路径判定：返回规则名，未命中返回 None。"""
    parts = _relative_parts(name)
    if not parts:
        return None
    base = parts[-1].lower()

    if base == ".env" or (base.startswith(".env.") and base not in ALLOWED_ENV_TEMPLATES):
        return "env-file"
    if base.endswith(".dump"):
        return "dump-file"
    if base.endswith(".bak"):
        return "backup-file"
    if base.endswith(".sql") and any(part.lower() == "logs" for part in parts[:-1]):
        return "logs-sql"
    return None


def _scan_text(location: str, text: str, rel_path: str = "") -> list[Finding]:
    findings: list[Finding] = []
    for rule, pattern in CONTENT_RULES:
        if _rule_skipped(rel_path, rule):
            continue
        match = pattern.search(text)
        if match is None:
            continue
        if rule == "email" and _is_sample_email(match.group(0)):
            continue
        line = text.count("\n", 0, match.start()) + 1
        findings.append(Finding(location=location, rule=rule, line=line))
    return findings


def _looks_binary(raw: bytes) -> bool:
    return b"\x00" in raw[:4096]


def _scan_file_bytes(location: str, raw: bytes, rel_path: str = "") -> list[Finding]:
    if len(raw) > MAX_SCAN_BYTES or _looks_binary(raw):
        return []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    return _scan_text(location, text, rel_path)


def _scan_directory(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts[:-1]):
            continue
        rel_posix = rel.as_posix()
        location = str(path)
        # 把扫描根目录名一起带上：直接扫描 logs/ 时，其中的 *.sql 仍按 logs-sql 处理。
        rule = forbidden_name_rule(f"{root.name}/{rel.as_posix()}")
        if rule:
            findings.append(Finding(location=location, rule=rule))
            continue
        try:
            if path.stat().st_size > MAX_SCAN_BYTES:
                continue
            raw = path.read_bytes()
        except OSError as exc:
            findings.append(Finding(location=location, rule=f"unreadable:{type(exc).__name__}"))
            continue
        findings.extend(_scan_file_bytes(location, raw, rel_posix))
    return findings


def _scan_zip(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        return [Finding(location=str(path), rule=f"bad-zip:{type(exc).__name__}")]

    with archive:
        for info in sorted(archive.infolist(), key=lambda item: item.filename):
            if info.is_dir():
                continue
            parts = _relative_parts(info.filename)
            if any(part in SKIP_DIRS for part in parts[:-1]):
                continue
            location = f"{path}!{info.filename}"
            rule = forbidden_name_rule(info.filename)
            if rule:
                findings.append(Finding(location=location, rule=rule))
                continue
            if info.file_size > MAX_SCAN_BYTES:
                continue
            try:
                raw = archive.read(info)
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                findings.append(Finding(location=location, rule=f"unreadable:{type(exc).__name__}"))
                continue
            findings.extend(_scan_file_bytes(location, raw, info.filename))
    return findings


def scan_path(path: str | Path) -> list[Finding]:
    """扫描一个目录、普通文件或 zip，返回命中列表（空列表 = 通过）。"""
    target = Path(path)
    if not target.exists():
        return [Finding(location=str(target), rule="path-not-found")]
    if target.is_dir():
        return _scan_directory(target)
    if target.suffix.lower() == ".zip" or zipfile.is_zipfile(target):
        return _scan_zip(target)
    rule = forbidden_name_rule(str(target))
    if rule:
        return [Finding(location=str(target), rule=rule)]
    try:
        if target.stat().st_size > MAX_SCAN_BYTES:
            return []
        raw = target.read_bytes()
    except OSError as exc:
        return [Finding(location=str(target), rule=f"unreadable:{type(exc).__name__}")]
    return _scan_file_bytes(str(target), raw, target.name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="发布产物门禁：拒绝 .env、日志 SQL dump、PII 与明文密钥")
    parser.add_argument("paths", nargs="+", help="要扫描的发布目录、文件或 zip")
    args = parser.parse_args(argv)

    findings: list[Finding] = []
    for item in args.paths:
        findings.extend(scan_path(item))

    if not findings:
        print(f"[ OK ] 发布产物门禁通过（扫描 {len(args.paths)} 个路径）")
        return 0

    for finding in findings:
        print(finding.describe())
    print(f"[FAIL] 共命中 {len(findings)} 项；处理后再打包/发布。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
