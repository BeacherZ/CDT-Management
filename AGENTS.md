# cdt-management · Agent 协作规则

仓库：`BeacherZ/CDT-Management`（当前工作目录）。后端 Python（`app/`），前端 React + Vite（`web/`）。

## 分支与渠道

- `dev` 是唯一测试渠道；`main` 是对外稳定分支。
- 改动先落 `dev`，等用户明确说「推 main」才碰 `main`、tag、Release。
- 推 `dev` 不建 Release、不打 tag、不改版本号。

## 推送三条硬规则（最高优先级）

1. **推送必须用户明确同意**。未同意绝不 `git push`、不打 tag、不触发构建。「推 dev」只对当批有效，下一批重新问。不强推、不删远端分支/标签。
2. **等构建完成再报完成**：① 该 commit 的 Actions run 为 `completed/success`；② GHCR `:dev` 指向本次 digest；③ 旧构建按第 3 条处理。未完成前只说「已推送，构建中」。
3. **旧构建清理**：dev 推新成功后，workflow 自动删上一组（`sha-<提交>` index + untagged 子平台）；含 `latest`/`vX.Y.Z` 的正式版组无指令不删。commit 带 `[keep-dev]` 时 workflow 跳过清理。

## 推送前自检

- 本地先跑前端构建：`cd web && npm run build`。
- **备份兼容性核对**：凡新增/修改数据库表、字段、配置键或 `SENSITIVE_SETTINGS` 密钥，必须同步检查并更新 `app/backup.py`（导出、预览统计、原子恢复、旧版备份向下兼容及恢复后进程内缓存清理），避免跨宿主机恢复漏数据。
- 提交前自查脱敏：手机号、真实用户名、真实邮箱、token/JWT、`cookie=`、私钥一律用假值。
- workflow `paths-ignore` 含 `**.md`、`docs/**`、`.github/workflows/**`：只改 md 的推送不触发构建。

## 提交信息

- 只改 README 的提交用一句话（如 `update README.md`），不要罗列改了哪几处。
- 代码提交按实际改动写。

## 发版（需用户逐次确认）

- 新版本号：先单独提交改两处版本号——`app/settings.py` 的 `VERSION`、`web/package.json`；CI 会校验 tag 与版本号一致，不一致直接 fail。
- 流程：提交 dev → `git push origin dev dev:main` → `git tag -a` → 推 tag；推 main 只验证能否编译，不推镜像；只有 tag 构建推 GHCR 并建 Release。
- 重发同版本：推 main → 先删 Release 再删 tag → 删远端+本地 tag、新提交重打 → 推 tag 自动建新 Release（body 为旧 body 追加一条）；除非用户明确要求保留，重发成功后同步清理被替换的旧 `sha-<旧提交>` index 及其独占子 manifest。

## GitHub 访问

- 凭据已由仓库本地 credential helper 脚本提供，直接 `git push origin <branch>` 即可；**不要**改回 `credential.helper=store`，不要把令牌写进仓库文件或回复里。
- 若 push 报连接错误，临时加代理重试：`git -c http.proxy=http://127.0.0.1:10809 -c https.proxy=http://127.0.0.1:10809 push origin <branch>`（不写入全局配置）。
- 输出日志里的令牌必须打码。

## 演示与本地验证

- 启动：`CDT_DRY_RUN=1 CDT_DATA_DIR=./test-data CDT_LISTEN_PORT=8099 python -m app.main`，账号 `admin` / `test-password-12345`；`test-data/` 不要删。
- 后端回归：`python scripts/test_messages.py`、`python scripts/test_eip.py` 等；按改动范围选择。
