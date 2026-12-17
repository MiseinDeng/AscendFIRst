# AscendFIRst 协作开发指南

欢迎共同维护 **AscendFIRst**！为保证多人协作顺畅、CI 稳定以及 GitHub / GitCode 双平台一致，请遵守以下规范。

## 1. 双平台同步约定（GitHub 主仓 + GitCode 自动镜像）

- **唯一主开发仓**：GitHub（`MiseinDeng/AscendFIRst`）。所有 Issue、Pull Request、Code Review 与 CI 均在 GitHub 上进行。
- **GitCode 自动同步**：每当 PR 合并到 GitHub `main` 分支或推送 `v*` 版本标签时，GitHub Actions（`.github/workflows/sync-gitcode.yml`）会自动将 `main` 分支和所有标签单向同步到 GitCode 镜像仓（`misein/AscendFIRst`）。
- **重要红线**：协作者**不要直接向 GitCode 推送新提交或合并 PR**，否则会导致自动镜像出现非快进（non-fast-forward）分叉。所有改动请统一提交到 GitHub。

请确认自己有权按 MIT 提交新增的自研代码。引入第三方代码、示例、图标或文档时，请在来源清单中记录来源、固定版本、适用许可和修改范围，并保留所需的版权声明和许可全文。再分发权限尚待确认时，请提供上游链接。[MIT 许可](LICENSE) · [来源清单](UPSTREAM.md)

## 2. 分支与 PR 流程

1. 始终从最新的 `origin/main` 拉出特性分支，不要直接在 `main` 上提交代码：
   - 新功能：`feat/<简短主题>`（例如 `feat/memory-rerank`）
   - 缺陷修复：`fix/<简短主题>`（例如 `fix/deepseek-sse-timeout`）
   - 文档更新：`docs/<简短主题>`
   - 重构 / 工程杂项：`refactor/<简短主题>`、`chore/<简短主题>`
2. 提交信息遵循 **Conventional Commits**：
   - 格式：`<type>(<scope>): <简明描述>`
   - 常见 `type`：`feat`、`fix`、`docs`、`test`、`refactor`、`perf`、`chore`
3. 推送个人分支后，在 GitHub 发起面向 `main` 的 Pull Request，按 PR 模板填写改动说明与验证结果。
4. 等待至少 1 位维护者 Review 通过且 GitHub Actions `CI`（Python 3.11 / 3.12、Node 20 前端构建）全部通过后再合并（推荐使用 **Squash and merge** 或干净的 **Rebase and merge**）。

## 3. 本地开发与合并前自检

```bash
python -m unittest discover -s tests -v
npm ci --prefix frontend
npm run --prefix frontend typecheck
npm run --prefix frontend build
node --check web/app.js
node --check web/eve/app.js
node --check web/eve/project-intake.js
```

后端改动请说明本机验证环境。涉及模型接口、远端评测或硬件的改动请说明实际覆盖范围。

## 4. 安全、隐私与大文件红线

- **严禁提交运行态与敏感信息**：`.state/`、`.env*`、`*.local`、API Key、SSH 私钥、个人本机绝对路径、远端集群内部容器 ID 均不得进入 Git 历史。
- **严禁新增超大二进制文件**：单文件请控制在 50 MB 以内。如需大幅更新离线知识库或引入大型权重/安装包，请先在 Issue 中讨论，改用 Git LFS 或 Release 资产分发。

## 5. 版本发布与打标签

当 `main` 具备发布条件且 CI 全绿时，由仓库维护者创建附注标签并推送：

```bash
git checkout main
git pull --ff-only origin main
git tag -a v1.0.1 -m "AscendFIRst v1.0.1: <版本亮点>"
git push origin v1.0.1
```

配置 GitCode 同步密钥和仓库地址后，推送 `v*` 标签会触发 GitHub Actions 同步 `main` 和标签。发布后请核对两端的提交及标签对象。
