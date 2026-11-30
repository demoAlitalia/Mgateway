# 发布流程（Release）

本项目按 **semver** 版本号 + **git tag** + **GitHub Release** 发布。

## 一次发布的完整步骤

```bash
cd /Users/michael_lu/WorkSpace/Code/MGateway

# 1) 改版本号 + 更新 CHANGELOG.md（在顶部加 `## [x.y.z] - 日期` 小节）
#    - pyproject.toml 的 `version`
#    - gateway/server.py 里的三处 `4.x.y`（FastAPI version + /healthz + /health）

# 2) 提交代码
git add -A && git commit -m "release: bump to x.y.z"

# 3) 跑一次 release 脚本（测试 + 打包 + 打 tag + 推 tag + 建 GitHub Release）
GITHUB_TOKEN=<你的PAT> ./scripts/release.sh
```

脚本做的事：
1. 校验工作区干净、tag 不存在
2. `pytest tests` + `pytest laya/tests`
3. `python -m build` 产出 **wheel + sdist** 到 `dist/`，并生成 `SHA256SUMS`
4. 打 `git tag -a v<x.y.z>`
5. `git push origin v<x.y.z>`
6. 用 `GITHUB_TOKEN` 建 GitHub Release，并上传 `dist/` 里的 wheel、sdist、SHA256SUMS

## 可选参数

| 参数 | 作用 |
|---|---|
| `--skip-tests` | 跳过 pytest（CI 已跑过时用） |
| `--local-only` | 只 build + 打 tag，不推送/不建 Release |

## 约定

- **tag 名固定为 `v<版本号>`**（如 `v4.2.0`），与 `pyproject.toml` 保持一致。
- Release 说明正文自动取 `CHANGELOG.md` 里对应版本的整段。
- 发布物只含代码与文档，**绝不打包** `.venv`、`data/`、`logs/`、`deploy/env.sh`、`deploy/CREDENTIALS.md` 等。
- 需要 `GITHUB_TOKEN`（有 `contents` + `workflow` 权限）才能自动建 Release；不设则只 push tag。

## 手动兜底（无脚本时）

```bash
git tag -a v4.2.0 -m "release v4.2.0"
git push origin v4.2.0
```
