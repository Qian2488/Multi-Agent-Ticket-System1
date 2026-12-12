# 发布产物说明（Release Artifact）

本文件描述**发布产物**，与仓库源码不是同一件事：

- **仓库源码**：用于阅读、二次开发和审计；可以随意修改。
- **发布产物**：用于部署与分发的一次性构建快照；发布后应保持冻结。

把仓库打成 zip **不等于**发布产物。发布产物还需要完成依赖安装、镜像构建、索引构建与校验清单生成。

## 1. 产物清单

| 产物 | 文件名示例 | 内容 |
| --- | --- | --- |
| 镜像包 | `cs-agent-v1.0.0-images.tar` | `docker save` 导出的 4 个镜像（api / user-ui / service-ui / backstage-ui） |
| 源码归档 | `v1.0.0-src.zip` | `git archive` 导出的当前 tag，不含 `.git` |
| 校验清单 | `SHA256SUMS.txt` | 上面两个文件的 SHA-256 |
| 元数据 | `v1.0.0-manifest.json` | tag、commit、镜像 ID/引用、产物字节数与 sha256 |

`chroma_db/` 属于运行期数据资产，不在源码仓库中。构建镜像前请先按 `README.md` 第 3.4 / 4.2 节生成索引，或在部署后进入容器重建；如果希望跨环境复用，可单独打成 `chroma_seed_<ver>.tar.gz` 并附 sha256。

## 2. 生成发布产物

前置条件：

1. 工作树干净，tag 已创建并推送；
2. 已构建并打好 tag 的 4 个镜像；
3. 已生成 `chroma_db/`（可选，但建议在构建镜像前完成）。

```powershell
git tag v1.0.0
git push origin v1.0.0

# 构建并打 tag（示例：compose 项目名为 cs-agent）
docker compose -p cs-agent build
docker tag cs-agent-api:latest cs-agent-api:v1.0.0
docker tag cs-agent-user-ui:latest cs-agent-user-ui:v1.0.0
docker tag cs-agent-service-ui:latest cs-agent-service-ui:v1.0.0
docker tag cs-agent-backstage-ui:latest cs-agent-backstage-ui:v1.0.0

# 打包源码 + 镜像 + SHA256SUMS + manifest
.\scripts\package_release.ps1 -Tag v1.0.0
```

脚本只读仓库、只写 `dist/`：

- `git archive` 导出源码；
- `docker save` 导出镜像；
- 逐个计算 SHA-256；
- 写 `dist/SHA256SUMS.txt` 与 `dist/<tag>-manifest.json`。

只打包源码、不导出镜像时：

```powershell
.\scripts\package_release.ps1 -Tag v1.0.0 -SkipImages
```

## 3. 校验

```powershell
# Windows
Get-FileHash .\v1.0.0-images.tar -Algorithm SHA256
# Linux / macOS
sha256sum -c SHA256SUMS.txt
```

部署镜像时建议固定 digest，而不是长期使用 `:latest`：

```powershell
docker image inspect cs-agent-api:v1.0.0 --format '{{index .RepoDigests 0}}'
```

可选的强化手段：

| 手段 | 作用 | 接入方式 |
| --- | --- | --- |
| Sigstore / cosign | 无密钥签名，可离线验证产物来源 | `cosign sign-blob --bundle x.sigstore.json dist\*.tar` |
| GitHub artifact attestations | 证明产物由哪条 workflow 的哪个 commit 构建 | `uses: actions/attest-build-provenance@v2` |
| GitHub Immutable Releases | 发布后 tag 与附件不可改、不可删 | 仓库设置中开启 |

## 4. 发布前检查

```powershell
python scripts/verify_repo_content.py
python scripts/check_release_artifacts.py dist/
```

`check_release_artifacts.py` 会拒绝：

- `.env`、`*.dump`、`*.bak`、`logs/*.sql`；
- 手机号、邮箱、`mysql+pymysql://` 明文 DSN；
- `Bearer <token>`、`sk-...` 等明文密钥。

命中时退出码为 1，不会回显原文，避免二次泄露。

## 5. 不进入发布产物的内容

`.git/`、`.github/`、`.vscode/`、`.idea/`、`__pycache__/`、`.pytest_cache/`、`.venv/`、`node_modules/`、`logs/`、`*.log`、`.env`、`*.local.yml`、`dist/` 自身，以及内部测试与评测资产。

发布产物由「源码仓库 + 构建期生成的索引」组成，不引入仓库外文件。

## 6. 版本与发布说明

建议使用语义化版本（`vMAJOR.MINOR.PATCH`），发布说明按 Keep a Changelog 分类：

```markdown
## [v1.0.0] - 2026-12-12

### Added
- 分层意图路由（规则 → 向量 → 决策模型 → LLM 兜底）

### Changed
- 检索链路加入重排，外部重排失败时降级 BM25

### Fixed
- 确认令牌在 Redis 不可用时回退 MySQL

### Security
- 所有口令改为环境变量注入，配置文件中不再保留默认值
```
