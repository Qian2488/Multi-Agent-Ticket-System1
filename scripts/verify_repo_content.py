"""公开仓库内容自检：只读扫描，不写任何文件。

用法（仓库根目录执行）：
    python scripts/verify_repo_content.py

检查项：
    1. 规模统计（文件数 / 总体积）
    2. 禁入项扫描（缓存、虚拟环境、日志、密钥文件、内部评测产物）
    3. 密钥扫描（云厂商 Key、GitHub Token、私钥头、赋值型口令）
    4. Python 语法检查（ast，不生成 .pyc）
    5. 关键文件存在性
    6. Markdown 本地链接有效性
    7. 内部路径 / 已排除文件引用
    8. 许可证与发布边界
"""

import ast
import pathlib
import re
import sys
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
SELF = pathlib.Path(__file__).resolve()

BANNED_DIRS = {
    ".git", ".qoder-credits", ".mimosa", ".workbuddy", ".vscode", ".idea",
    ".pytest_cache", "__pycache__", ".venv", "venv", "node_modules",
    "logs", "tests", "chroma_db", "dist", "release", ".mypy_cache", ".ruff_cache",
}
BANNED_SUFFIX = {".pyc", ".pyo", ".log"}
BANNED_NAMES = {
    ".env", "md5.text", "pytest.ini", "requirements-dev.txt",
    "langgraph.json", "run_studio.ps1",
}

SECRET_PATTERNS = [
    ("openai/dashscope sk-", re.compile(r"sk-[A-Za-z0-9]{16,}")),
    ("github token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("aliyun AKID", re.compile(r"AKID[A-Za-z0-9]{13,}")),
    ("aliyun LTAI", re.compile(r"LTAI[A-Za-z0-9]{12,}")),
    ("private key header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("assigned secret", re.compile(
        r"(?i)\b(password|passwd|pwd|secret|api_key|apikey|access_token|auth_token)"
        r"\s*[:=]\s*[\"']([^\"'\s]{8,})[\"']")),
]

BINARY_SUFFIX = {".png", ".jpg", ".jpeg", ".pdf", ".woff", ".woff2", ".ico", ".xlsx", ".zip"}

# 第三方压缩资源：不参与密钥正则扫描（压缩后的 JS 里 "secret":"..." 之类是框架内部变量名，
# 逐行正则无法区分），改为靠 .gitattributes 声明来源 + 上游 LICENSE 追溯。
VENDOR_DIRS = {"api/static/swagger-ui"}

MUST_EXIST = [
    "README.md", "LICENSE", "RELEASE.md", ".gitignore", ".dockerignore",
    ".gitattributes", ".env.example", "requirements.txt", "Dockerfile",
    "docker-compose.yml", "app.py", "service_app.py", "back_stage_app.py",
    "run.py", "run_api.py", "run_service.py", "run_back_stage.py",
    "agent/agent.py", "api/main.py", "RAG/RagService.py", "config/api.yml",
    "config/mysql.yml", "prompts/recognition_and_routing.txt",
    "mysql/schema_agent_tables.sql", "docker/requirements.runtime.txt",
    "docker/mysql-init/00_schema_shop.sql", "scripts/docker_entrypoint.py",
    "api/static/swagger-ui/swagger-ui-bundle.js", ".streamlit/config.toml",
]

# 公开仓库中不应再出现的内部路径 / 已排除文件引用。
BANNED_REFERENCES = [
    "tests/eval",
    "tests/security",
    "tests/api",
    "tests/intent_routing",
    "pytest tests",
    "D:/Model",
    "C:\\Users",
    "/Users/",
]

MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
FENCE = re.compile(r"```.*?```", re.S)


def _read_text(path: pathlib.Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def check_markdown_links(files: list[pathlib.Path]) -> list[str]:
    bad: list[str] = []
    for path in files:
        if path.suffix.lower() != ".md":
            continue
        text = _read_text(path)
        if text is None:
            continue
        text = FENCE.sub("", text)
        for match in MARKDOWN_LINK.finditer(text):
            link = match.group(1).strip()
            if not link or link.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target = link.split("#", 1)[0].split("?", 1)[0]
            if not target:
                continue
            target = urllib.parse.unquote(target)
            resolved = (path.parent / target).resolve()
            if not resolved.exists():
                line = text[:match.start()].count("\n") + 1
                bad.append(f"{path.relative_to(ROOT)}:{line} -> {link}")
    return bad


def check_banned_references(files: list[pathlib.Path]) -> list[str]:
    hits: list[str] = []
    for path in files:
        if path == SELF or path.suffix.lower() not in {".md", ".yml", ".yaml", ".py", ".txt"}:
            continue
        rel_posix = path.relative_to(ROOT).as_posix()
        if any(rel_posix.startswith(v + "/") for v in VENDOR_DIRS):
            continue
        text = _read_text(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for needle in BANNED_REFERENCES:
                if needle in line:
                    hits.append(f"{path.relative_to(ROOT)}:{lineno} [{needle}] {line.strip()[:100]}")
    return hits


def main() -> int:
    # .git 是版本控制元数据，不属于仓库内容；其余禁入目录仍参与扫描并报错。
    files = []
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if rel.parts and rel.parts[0] == ".git":
            continue
        files.append(p)
    total = sum(p.stat().st_size for p in files)

    print("=== 1. 规模统计 ===")
    print(f"文件总数: {len(files)}")
    print(f"总体积  : {total} bytes ({total / 1024 / 1024:.2f} MB)")

    print("\n=== 2. 顶层条目 ===")
    for p in sorted(ROOT.iterdir()):
        if p.is_dir():
            n = sum(1 for f in p.rglob("*") if f.is_file())
            print(f"  [dir ] {p.name:<22} {n:>4} files")
        else:
            print(f"  [file] {p.name:<22} {p.stat().st_size:>8} bytes")

    print("\n=== 3. 禁入项扫描 ===")
    hits = []
    for p in files:
        rel = p.relative_to(ROOT)
        if set(rel.parts[:-1]) & BANNED_DIRS:
            hits.append(f"DIR  {rel}")
        if p.name in BANNED_NAMES:
            hits.append(f"NAME {rel}")
        if p.suffix in BANNED_SUFFIX:
            hits.append(f"SUFF {rel}")
    print(f"命中数: {len(hits)}")
    for h in hits[:50]:
        print("  ", h)

    print("\n=== 4. 密钥扫描 ===")
    secrets = []
    for p in files:
        if p == SELF or p.suffix in BINARY_SUFFIX:
            continue
        rel_posix = p.relative_to(ROOT).as_posix()
        if any(rel_posix.startswith(v + "/") for v in VENDOR_DIRS):
            continue
        text = _read_text(p)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pat in SECRET_PATTERNS:
                if pat.search(line):
                    snippet = line.strip()
                    if len(snippet) > 110:
                        snippet = snippet[:110] + "..."
                    secrets.append((str(p.relative_to(ROOT)), lineno, label, snippet))
    print(f"命中数: {len(secrets)}")
    for rel, lineno, label, snippet in secrets:
        print(f"  {rel}:{lineno} [{label}] {snippet}")

    print("\n=== 5. Python 语法检查 ===")
    bad = 0
    py_files = [p for p in files if p.suffix == ".py"]
    for p in py_files:
        text = _read_text(p)
        if text is None:
            bad += 1
            print(f"  ENCODING ERROR {p.relative_to(ROOT)}")
            continue
        try:
            ast.parse(text)
        except SyntaxError as exc:
            bad += 1
            print(f"  SYNTAX ERROR {p.relative_to(ROOT)}: {exc}")
    print(f"检查 {len(py_files)} 个 .py 文件，语法错误 {bad} 个")

    print("\n=== 6. 关键文件存在性 ===")
    missing = [m for m in MUST_EXIST if not (ROOT / m).exists()]
    print(f"必需文件 {len(MUST_EXIST)} 项，缺失 {len(missing)} 项")
    for m in missing:
        print("  MISSING:", m)

    print("\n=== 7. Markdown 本地链接 ===")
    broken_links = check_markdown_links(files)
    print(f"失效链接: {len(broken_links)}")
    for item in broken_links:
        print("  ", item)

    print("\n=== 8. 内部路径 / 已排除引用 ===")
    banned_hits = check_banned_references(files)
    print(f"命中数: {len(banned_hits)}")
    for item in banned_hits:
        print("  ", item)

    print("\n=== 9. 许可证 ===")
    license_text = _read_text(ROOT / "LICENSE") or ""
    license_ok = "MIT License" in license_text and "占位" not in license_text
    print("MIT License: " + ("OK" if license_ok else "MISSING / PLACEHOLDER"))

    print("\n=== 10. 体积 Top10 ===")
    for p in sorted(files, key=lambda x: x.stat().st_size, reverse=True)[:10]:
        print(f"  {p.stat().st_size:>9} {p.relative_to(ROOT)}")

    print("\n=== 11. requirements 是否含评测依赖 ===")
    dep_names = set()
    for raw in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name = re.split(r"[<>=!\[;\s]", line, maxsplit=1)[0].lower()
        dep_names.add(name)
    for pkg in ("ragas", "pytest", "pytest-cov"):
        print(f"  {pkg:<12} {'FOUND(违规)' if pkg in dep_names else 'absent'}")

    ok = (not hits and not secrets and bad == 0 and not missing
          and not broken_links and not banned_hits and license_ok)
    print("\n=== 结论 ===")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
