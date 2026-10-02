# Safely Clone — Agent 开发规范

面向在本 codebase 中工作的 AI Agent / 开发者。使用者文档在 `README.md`，开发规范一律放在本文件，不要写入 README。

## 项目结构

- `backup.ps1` — Windows（PowerShell 5 / 7）实现
- `backup.sh` — Linux（bash ≥ 4.4，GNU coreutils / GNU date）实现
- `config.json` — 实际配置，两平台共用；含真实仓库与账号信息，被 `.gitignore` 排除，不入库
- `config.example.json` — 配置模板（入库），字段语义与 README 描述一致
- `README.md` — 面向使用者的说明（依赖、配置、运行、恢复），保持精简
- `CHANGELOG.md` — 面向使用者的版本变更记录

## 硬性规则：双平台行为一致

`backup.ps1` 与 `backup.sh` 是同一工具的双平台实现，用户要求两平台行为始终保持一致：

- 任何行为改动必须同时落到两个脚本；只改一边视同未完成。
- 行为语义、配置字段说明有变化时，同步更新 `README.md` 的对应描述。
- 两个脚本头部注释也写明了这条规则。

## 已统一的跨平台语义（改动时不得破坏）

- 所有字符串配置（`backup_root`、`git_proxy`、`name`、`url`、`offsite_mirror_url`）先去除首尾空白再使用；strip 后为空的 `git_proxy` 视为未配置代理，为空的 `offsite_mirror_url` 视为不启用异地复制。
- `snapshot_keep_days`：缺省或 `null` 视为 `0`（不清理）；其余必须可解析为整数（接受整数字符串），非法值在配置加载阶段报错并以退出码 `1` 结束，不开始备份任何仓库。
- `ref_drop_alert_ratio`：refs 骤减告警阈值（百分比）。缺省或 `null` 视为 `0`（关闭）；必须是 0-100 的整数（接受整数字符串），非法值启动时报错并以退出码 `1` 结束。
- 运行锁：`<backup_root>/safelyclone-lock` 目录（mkdir 原子创建）+ owner 文件记录 PID。持有者进程存活 → 新实例记 `ERROR` 并以退出码 `1` 退出（日志仍写 `Backup Finished With Errors`）；持有者已退出视为残留锁，记 `WARNING` 后清除接管；owner 内容非法视为未知 PID，同样接管。
- 空源仓库：本地 mirror 无 heads/tags 时记 `WARNING` 并跳过该仓库的 snapshot、fsck、异地推送，不影响整轮退出码。
- 异地推送护栏：推送前 `git ls-remote` 异地端。读取失败 → 记 `ERROR` 拒绝推送；异地端存在本地 mirror 缺少的 `refs/backup/<run-id>` 轮次（说明本地是重建的）→ 记 `ERROR` 拒绝推送并提示从异地恢复。
- `git_proxy`：不拼接 URL。clone 与 fetch 时经 `GIT_CONFIG_COUNT/GIT_CONFIG_KEY_0/GIT_CONFIG_VALUE_0` 环境变量注入 `url.<代理><源URL>.insteadOf=<源URL>`，mirror 的 origin 始终保存原始源 URL。bash 用命令行内联前缀（无泄漏），PS 用 Set/Clear-GitProxyEnv 助手并在 fetch/探测后与 finally 中各清除一次；代理重写只作用于源仓库访问，异地端 ls-remote/push 不经代理。
- 源仓库状态文件：每个 mirror 内 `safelyclone-upstream-refs.txt`（UTF-8 无 BOM + LF）保存上一轮 `git ls-remote` 输出，每轮更新；ls-remote 失败时保留旧文件并跳过骤减检查。用于 refs 骤减/清空检测（本地 refs 只增不减，不能反映上游删除）。
- refs 骤减：本轮源仓库 refs 数 < 上一轮 × `ref_drop_alert_ratio`%（向上取整）→ 记 `ERROR`（含消失的 ref 列表）并计入退出码，但继续 snapshot/fsck/异地推送；上一轮非零而本轮为 0 → 记 `ERROR` 并跳过该仓库后续步骤。
- 旧 snapshot 清理失败（扫描目录或删除文件）只记 `WARNING`，不影响本轮退出码。
- snapshot 到期判定：mtime 早于 `now - snapshot_keep_days` 天即删除（bash 用 `find -mmin` 分钟精度实现，PS 用 `AddDays`）。
- 备份产物（快照、日志）统一 UTF-8 无 BOM + LF，两平台逐字节一致。PS 写文件用 .NET `WriteAllText`/`AppendAllText` + `UTF8Encoding($false)`（PS 5 没有 `utf8NoBOM`），因此 `backup_root` 必须在启动时解析为绝对物理路径；控制台解码固定为 UTF-8。
- 任一仓库失败 → 记 `ERROR`、继续处理其余仓库、整轮退出码 `1`。注意 bash 中经命令替换调用的函数内部修改 `HAD_ERRORS` 无效（子壳），必须在调用处依据退出码补记失败。
- 日志固定文案 `========== Backup Start/Finished ==========` 是成功判定依据，勿改动。

## bash 陷阱：变量后紧跟全角标点必须用 `${var}`

bash 会把变量名后紧跟的全角标点（如 `）`）并入变量名，`set -u` 下触发 unbound variable 并直接退出（退出码 1，且往往发生在写日志语句处，破坏错误处理路径）。v1.0 的 fsck 错误日志就潜伏过此缺陷。规则：日志/字符串中所有 `$var` 一律写成 `${var}`，尤其在中文标点相邻时。PowerShell 不受影响（全角标点终止变量名），但统一加花括号无害。

## 命名

- 项目名 **SafelyClone**。代码与文档中的项目引用统一用这个名称。
- 临时文件、外部日志等程序生成的路径用 `safelyclone-` 前缀（无空格），避免引用时加引号。

## Git 工作流

- `main` 始终处于可直接检出运行的状态。行为改动在短生命周期分支上进行，尽快合回 `main`，合并后删除分支；分支命名 `feature/<描述>`、`fix/<描述>`、`refactor/<描述>`、`chore/<描述>`。
- 原子提交：一个提交只做一件事。行为改动、文档更新、重构分别提交；不把格式整理与行为改动混在一个提交里。
- 提交信息格式 `<type>: <简述>`，type 取 `feat` / `fix` / `refactor` / `test` / `docs` / `chore`；正文（可选）解释为什么这么改，而不是复述 diff。
- 提交前检查 `git diff --staged`：确认没有密钥、真实仓库地址或个人账号信息混入；改过 `backup.sh` 先 `bash -n`；改过 `backup.ps1` 静态核对。
- 双平台行为的改动必须两端同时落地后才提交；本机只能验证 bash 端时，在提交信息中注明 PowerShell 端待 Windows 冒烟测试。

## 版本与发布

- 版本号遵循语义化版本 `MAJOR.MINOR.PATCH`：破坏行为或配置字段语义 → MAJOR；新增能力 → MINOR；修复 → PATCH。拿不准是否破坏兼容时按破坏处理。
- 发布用附注 tag 固定（`git tag -a vX.Y.Z -m "…"`），tag 是版本的唯一事实来源，不另在文件里手写版本号。
- `CHANGELOG.md` 只记录使用者可感知的变化，按 `Added / Changed / Fixed / Deprecated / Removed / Security` 分组，新版本在最上面；条目随对应改动同一提交写入，不留到发布时补写。

## 文档写作

- README 面向使用者：讲清楚它做什么、需要什么、怎么配置、怎么运行、坏了怎么恢复；开发规范只写在 AGENTS.md，不写入 README。
- 用主动语态和具体的说法，删掉不承载信息的修饰词；不使用“强大”“灵活”“可靠”一类的空泛形容。
- 示例一律用通用占位（`my-project`、`yourname`、`<user>`、`your-proxy.example`），不得出现真实仓库名、个人账号或第三方真实服务地址。
- 行为或配置字段语义变化时，在同一提交内更新 README 对应描述与 CHANGELOG 条目。

## 验证

- `backup.sh` 需要 bash ≥ 4.4 才能运行（macOS 自带 3.2 不支持 `mapfile -d ''`，用 `/opt/homebrew/bin/bash`）；改完先 `bash -n` 再端到端测试。
- 端到端测试方法：在 /tmp 建本地 bare 仓库，`config.json` 用 `file://` URL 指向它，断言退出码、`refs/backup/*` 保护 ref、强制改写源历史后旧提交仍可达、快照清理失败只记 WARNING、单仓库失败不阻断其他仓库等。
- 本机（macOS）没有 PowerShell：`backup.ps1` 的改动只能静态核对，交付时需提醒用户在 Windows 上冒烟测试。

## 开发计划（用户已排期，尚未实现）

按用户决定暂缓的改进项；实现前先与用户确认方案：

1. **remote set-url 对齐**：mirror 的 origin 在 clone 时固化，仓库迁移/改名后 config 中的 `url` 变化不会生效（GitHub 改名有重定向，暂可容忍）。计划：每轮 fetch 前按 config 校准 `git remote set-url origin <url>`，与骤减检查的状态文件配合防误判。
2. **offsite 目标类型校验**：托管 Git 服务（GitHub/Gitee 等）可能拒收 `refs/backup/*` 自定义 ref 或 `refs/pull/*`，push --mirror 报错只记日志。计划：识别托管地址并给出配置建议，或改用 refspec 白名单推送。
3. **PowerShell 5.1 的 stderr 问题**：`git fsck --full 2>&1` 在 `$ErrorActionPreference = "Stop"` 下，git 写 stderr（notice、dangling 提示）会包装成 ErrorRecord 触发 terminating error，导致正常仓库被误记 ERROR。待 Windows 冒烟测试确认后修复（方案：`2>&1` 改为经 cmd 重定向或临时 `$ErrorActionPreference = "Continue"`）。
4. **失败通知与监控机制（工具层）**：外部 webhook 包装方案已写入 README「失败通知（webhook 包装）」。工具层计划：内置 `notify_url` 配置，整轮结束时 POST 摘要（成功/失败、ERROR 数），需处理通知服务不可达的重试与静默，不能影响备份退出码。
5. **子模块备份能力**：检测已内置（列出 gitlink 路径并记 WARNING）。计划：解析 `.gitmodules`，把子模块仓库按其记录的 commit 自动纳入备份（每子模块独立 mirror + 固定 ref），恢复文档同步补充按 commit 对齐的步骤。
6. **Git LFS 备份能力**：检测已内置（识别 `filter=lfs` 属性行并记 WARNING）。计划：安装 git-lfs 后执行 `git lfs fetch --all` 把 LFS 对象纳入备份，需新增依赖说明与恢复路径（LFS 对象还原）。

refs/notes 与 refs/replace 经评估维持忽略（日常极少使用；删除型破坏下本地残留可手工恢复；主提交历史已有保护 ref 覆盖）。
