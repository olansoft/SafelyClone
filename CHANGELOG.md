# Changelog

SafelyClone 面向使用者的变更记录。新版本在最上面，条目按 `Added / Changed / Fixed / Deprecated / Removed / Security` 分组。版本号遵循语义化版本，发布以 Git 附注 tag 为准。

## [Unreleased]

## [1.3.1] - 2026-12-11

### Fixed

- Windows 上备份在「固定保护 refs」阶段失败（`固定保护 refs 失败（Git 退出码: 128；fatal: update refs/…: expected SP but got: ?）`）：此前用 `subprocess` 文本模式向 `git update-ref --stdin` 写 payload，Windows 的 TextIOWrapper（`newline=None`）会把每个 `\n` 改写成 `\r\n`，而该行式协议只接受 LF，行尾 CR 被 Git 显示为 `?`。现改为把 payload 编码为 bytes 后送入 stdin，不再开启文本模式；stdout/stderr 也改为按 bytes 读取后自行解码并统一为 LF，避免同类平台换行差异。

## [1.3.0] - 2026-12-11

### Added

- 跨平台 Python CLI `safelyclone`（Python 3.10+ 标准库，零第三方依赖），同时替代 `backup.sh` 与 `backup.ps1`：子命令 `backup`（备份）、`list`（查询保护轮次）、`restore`（恢复到工作区或裸仓库）。`config.json` 格式、目录结构（`repos/`、`snapshots/`、`logs/`）、保护 ref 命名空间 `refs/backup/<run-id>/` 与状态文件 `safelyclone-upstream-refs.txt` 与旧脚本 100% 兼容。
- `safelyclone list`：不传仓库名时输出全部仓库摘要（`NAME` / `LOCAL_EXISTS` / `ROUNDS` / `LATEST_RUN_ID` / `OFFSITE`）；传入仓库名时按 run-id 倒序列出保护轮次（`RUN_ID` / `BRANCHES` / `TAGS` / `DEFAULT_HEAD`），`-n/--limit` 控制条数（默认 `20`，`0` 不限制），`--from-offsite` 改为通过 `git ls-remote` 查询异地镜像的轮次。查询不写 `backup.log`。
- `safelyclone restore`：按 `--run-id`（缺省取最新一轮；镜像内没有保护轮次时回退提取 `refs/heads/*` 与 `refs/tags/*`）恢复到 `--out`，`--mode worktree`（默认）输出可编辑工作区并清理指向临时目录的 `origin`，`--mode bare` 输出不含 `refs/backup/*` 的干净裸仓库并打印 `git -C <DEST> push --mirror <new_url>` 推送提示；`--from-offsite` 支持本地盘丢失后从异地镜像恢复。恢复与查询对本地镜像严格只读。
- 新增可选配置 `git_timeout`（缺省 `600` 秒）：网络类 git 命令（clone、fetch、ls-remote、push）的超时上限，超时按该步骤失败处理，避免网络异常时无限期挂起。
- `safelyclone init`：默认交互式生成 `config.json`（逐项提示、非法输入打印具体错误并重新提示当前项、末尾打印 JSON 预览并确认），原子写入（同目录临时文件 + 替换，UTF-8 无 BOM、`indent=2`、末尾 LF）。目标文件已存在时默认不覆盖（回车/`N` 取消、退出码 `0`），`--force` 直接覆盖；`--non-interactive` 配合 `--backup-root` / `--repo NAME=URL[|OFFSITE_URL]` 等参数供脚本调用，文件已存在且无 `--force` 时报错退出（退出码 `1`）。交互中 `Ctrl-C` 或 `EOF` 不写入任何文件并以 `1` 退出。交互提示默认值与 `config.py` 使用同一套校验规则。
- `safelyclone add`：向已有 `config.json` 追加单个仓库，默认交互式提示 `url`（`name` 自动从 URL 末段推导、去除末尾 `/` 与 `.git`）、`offsite_mirror_url`，确认后原子写回；提供 `--url` 时走非交互模式（`--name`、`--offsite` 可选）。重名仓库与缺失配置文件（提示先执行 `init`）均报错退出。
- 源仓库异常自动暂停：新增可选配置 `auto_pause_on_anomaly`（缺省或 `null` 视为 `true`，其余必须是严格 JSON 布尔）。开启时，源仓库被清空（`upstream_empty`）或 refs 骤减（`ref_drop`）除照旧记 `ERROR` 外，还会写入 `<backup_root>/state/<name>.pause.json` 并在后续轮次跳过该仓库。暂停状态与 `config.json`、裸仓库目录分离，因此首次 clone 之前也能暂停。
- `safelyclone pause <REPO>`（`--detail TEXT` 自定义原因）与 `safelyclone resume <REPO>`（默认删除 mirror 内的旧基线、使下一轮按当前源仓库状态重建，`--keep-baseline` 保留旧基线校验）。两者都不写 `backup.log`；对未暂停的仓库执行 `resume` 打印提示并以 `0` 返回。
- `safelyclone list` 无参摘要新增 `STATUS` 列：`active` 或 `paused (<reason>)`。
- 端到端测试新增交互式 `init`/`add`（含非法输入重试、覆盖保护与 `--force`、重名拦截）、`upstream_empty`/`ref_drop` 自动暂停与后续跳过、`resume` 重建基线、关闭自动暂停、首次 clone 前手动暂停等用例。
- 异常处理策略 `anomaly_policy`（`pause` / `local-only` / `off`，默认 `pause`）取代布尔字段 `auto_pause_on_anomaly`（旧字段仍可读，`true`/缺省映射 `pause`、`false` 映射 `off`，仅在 `anomaly_policy` 缺省或为 `null` 时生效）。`local-only` 表示异常后本地继续保护 ref、`fetch`、snapshot 与 `git fsck`，只暂停异地推送，并把基线更新为本轮结果以免后续每轮重复触发同一历史异常；暂停状态文件新增 `scope`（`all` / `offsite`，旧文件缺省按 `all`）。
- 异常事件日志 `state/<name>.events.jsonl`（UTF-8/LF 追加，每行 `timestamp` / `run_id` / `clean_run_id` / `reason` / `detail`）：`upstream_empty` 与 `ref_drop` 触发时记录，另从 `git fetch --all`（强制注入 `LC_ALL=C`）的 stderr 解析 `(forced update)` 记录 `forced_update` 事件；`forced_update` 只记事件与 `WARNING`，不触发策略、不置 `had_errors`。`save_protected_refs` 改为返回 `(saved_count, effective_clean_run_id)`，去重跳过时以匹配到的已有轮次作为锚点，无本地分支/tag 时为 `None`。
- `safelyclone list <REPO>` 新增 `NOTE` 列与异常分界线（穿插在 `clean_run_id` 行之上、`run_id` 更新的轮次之下；`-n/--limit` 截断时只渲染窗口内事件；损坏事件行跳过并警告）。摘要表 `STATUS` 列区分 `paused (<reason>)` 与 `local-only (<reason>)`。
- `safelyclone restore --before-last-anomaly`：自动定位最近一次异常前的干净轮次恢复，与 `--run-id`、`--from-offsite` 互斥。
- `safelyclone pause --scope {all,offsite}`；`init` 交互第 6 步改为询问 `anomaly_policy`，非交互新增 `--anomaly-policy {pause,local-only,off}`（`--no-auto-pause` 保留为 `off` 的兼容别名），生成的配置不再写旧字段。
- 端到端测试补充 `anomaly_policy` 兼容解析与非法值拦截、`local-only` 完整闭环、强制改写事件与 `clean_run_id` 锚定、`--before-last-anomaly` 恢复与互斥校验、旧 `pause.json` 无 `scope` 兼容、`pause --scope offsite` 等用例。
- 端到端测试 `tests/test_e2e.py`：用本地 `file://` 裸仓库模拟上游与异地，离线覆盖配置校验、保护轮次去重、强制推送后的恢复、源端清空与 refs 骤减告警、异地防呆护栏与异地恢复、子模块/Git LFS 检测、运行锁与快照过期清理。

### Changed

- 保护 ref 去重：当前分支/tag 与最新一轮 `refs/backup/<run-id>/` 完全一致时跳过写入新轮次并记 `INFO`；若本轮因此跳过、而 fetch 后 refs 发生变化（上游新增提交或 tag），则用本轮 run-id 补写一轮，使新状态在当轮即受保护，且不覆盖 fetch 前已固定的任何 ref。
- 源仓库被清空（`upstream_empty`）时的落盘行为：`auto_pause_on_anomaly` 开启时不覆写 mirror 内的 `safelyclone-upstream-refs.txt`（保留旧基线待人工确认），并跳过 snapshot、`git fsck` 与异地推送；关闭时仍按原逻辑把状态文件写为空。refs 骤减自动暂停时同样保留旧基线，但当轮仍执行本地 snapshot 与 `git fsck`，仅跳过异地推送。
- 已暂停仓库在 `backup` 中整段跳过（不做 `clone`/`fsck`/`ls-remote`/异地推送），只记 `WARNING`；该跳过属预期状态，不置整轮错误，避免定时任务持续误报（触发自动暂停的那一轮仍返回 `1`）。
- `backup.sh` 与 `backup.ps1` 保留为旧实现，只提供备份，不再随查询与恢复能力演进。

## [1.2.0] - 2026-10-02

### Added

- 子模块与 Git LFS 检测：每轮备份时扫描各分支提交树，发现 gitlink（子模块）或 `filter=lfs` 属性即在日志中列出清单并记 `WARNING`。两者的仓库内容/大文件对象本身不在备份范围内（把子模块仓库加入 `repositories` 可一并备份；LFS 对象备份在计划中）。
- README 新增「失败通知（webhook 包装）」：以标准 webhook 为例给出 Linux 与 Windows 的计划任务包装脚本，备份失败时 POST 一条 JSON 消息。

## [1.1.0] - 2026-10-02

### Added

- 运行锁：同一 `backup_root` 上的第二个实例会立即以退出码 `1` 结束并记 `ERROR`，防止计划任务重叠或手动并行时并发操作同一批 mirror；上次运行中断留下的残留锁按 PID 自动识别并清除。
- 异地推送护栏：`git push --mirror` 会把异地端 refs 对齐成本地状态。若本地 mirror 是本轮新 clone 的（例如本地备份被误删后重建），而异地端仍有数据，脚本拒绝推送并记 `ERROR`，防止异地端的 `refs/backup/*` 灾难前数据被删光；异地端不可达时也记 `ERROR` 并跳过推送。
- refs 数量骤减告警：新增配置 `ref_drop_alert_ratio`（0–100 百分比，缺省 `0` 关闭）。脚本每轮用 `git ls-remote` 探测源仓库 refs 总数并与上一轮记录比较，低于该百分比（向上取整）时记 `ERROR` 并使整轮退出码为 `1`，备份继续执行，日志列出消失的 ref；上一轮非零而本轮归零同样告警并跳过该仓库的后续步骤。用于尽早发现上游被清空或批量删除。

### Changed

- 源仓库没有任何分支和 tag 时不再记 `ERROR` 使整轮失败（此前 `git show-ref` 对空仓库返回非零退出码），改为记 `WARNING` 并跳过该仓库的 snapshot、`git fsck` 与异地推送。
- `git_proxy` 不再把代理拼进 URL，改为 clone/fetch 时经 `url.…insteadOf` 临时重写：mirror 的 origin 从此始终保存原始源 URL，修改代理配置不需要改动 origin；旧版本拼接生成的 origin 无需迁移，行为不变。

### Fixed

- `git fsck` 异常时的错误日志会因 bash 变量后紧跟全角括号触发 unbound variable 崩溃，导致失败被记录为脚本中断而非 `ERROR`。

## [1.0.0] - 2026-10-02

首个版本。

### Added

- 双平台备份脚本：`backup.ps1`（PowerShell 5 / 7）与 `backup.sh`（bash ≥ 4.4），读取同一份 `config.json`，备份产物两平台逐字节一致。
- 每轮 fetch 前把全部分支与 tag 固定为 `refs/backup/<run-id>/…` 保护 ref；源端强制改写或删除分支后，旧提交在备份中仍可达。
- refs 文本快照与按 `snapshot_keep_days` 的自动清理（缺省或 `null` 视为不清理）。
- 可选 `offsite_mirror_url` 异地复制：本地 `git fsck --full` 通过后执行 `git push --mirror`。
- 单仓库失败不阻断其余仓库，整轮以退出码 `1` 结束；日志以 `========== Backup Start/Finished ==========` 作为成功判定依据。
