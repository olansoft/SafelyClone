# Changelog

SafelyClone 面向使用者的变更记录。新版本在最上面，条目按 `Added / Changed / Fixed / Deprecated / Removed / Security` 分组。版本号遵循语义化版本，发布以 Git 附注 tag 为准。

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
