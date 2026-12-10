# SafelyClone

SafelyClone 是一个 Git 仓库备份工具：按一份配置把多个远程仓库保存为本地 bare mirror，并在每次从源仓库更新**之前**，把所有分支和 tag 的当前 ref 固定到 mirror 内的 `refs/backup/<run-id>/…`。因此即使源仓库误删了分支、被强制推送改写了历史、甚至被清空重建，旧提交在备份中仍然可达，可以随时恢复。

同一套工具有三种实现，读取同一份 `config.json`：

- `safelyclone` — Python 3.10+ 的跨平台 CLI（Linux / macOS / Windows），当前实现，提供配置生成（`init` / `add`）、备份、暂停与恢复（`pause` / `resume`）、保护轮次查询与恢复
- `backup.ps1` — Windows（PowerShell 5 / 7），旧实现，只提供备份
- `backup.sh` — Linux（bash ≥ 4.4），旧实现，只提供备份

三者的备份产物（`repos/`、`snapshots/`、`logs/`、mirror 内的 `refs/backup/*` 与状态文件）完全通用：一端备份出的 mirror 可以直接拿到另一端继续更新或用于恢复。

> 备份并不等于已经异地容灾。必须配置 `offsite_mirror_url` 并确认日志中出现“异地 mirror 推送完成”，才有第二份独立副本。

## Python CLI（safelyclone）

`safelyclone` 只依赖 Python 3.10+ 标准库和已安装的 `git`，零第三方依赖，同一份代码在三个平台上运行。

安装（可编辑模式）：

```bash
pip install -e .
```

不安装也能直接运行：

```bash
PYTHONPATH=src python -m safelyclone --help
```

配置文件查找顺序：`-c/--config PATH` → `./config.json` → 可执行入口同目录的 `config.json`。

### 生成与追加配置（init / add）

```bash
safelyclone init                                   # 在 ./config.json 交互式生成新配置
safelyclone -c ~/my-config.json init --force       # 覆盖已有配置文件（跳过询问）
safelyclone add                                    # 交互式向已有 config.json 追加一个仓库
safelyclone add --url https://github.com/you/repo  # 非交互追加；仓库名从 URL 末段自动推导
```

- `init` 默认交互式逐项询问 `backup_root`、`git_proxy`（可选）、`snapshot_keep_days`（默认 `30`）、`ref_drop_alert_ratio`（默认 `50`）、`git_timeout`（默认 `600`）、`anomaly_policy`（`pause` / `local-only` / `off`，默认 `pause`），随后循环录入仓库（仓库名缺省从 URL 末段推导）；输入非法时打印具体错误并重新提示当前项。全部输入后打印 JSON 预览并询问确认，确认后原子写入（同目录临时文件 + 替换，UTF-8、`indent=2`、末尾 LF）。目标文件已存在时默认不覆盖（回车/`N` 取消，退出码 `0`）；`--force` 跳过询问直接覆盖。
- 脚本/测试可用非交互参数：`init --non-interactive --backup-root PATH [--git-proxy URL] [--snapshot-keep-days N] [--ref-drop-alert-ratio N] [--git-timeout N] [--anomaly-policy {pause,local-only,off}] --repo NAME=URL[|OFFSITE_URL]`（`--no-auto-pause` 作为兼容别名等价于 `--anomaly-policy off`）（`--repo` 可重复，至少一个）；非交互且文件已存在、未加 `--force` 时直接报错（退出码 `1`）。
- `add` 默认交互式提示 `url`、`name`（自动从 URL 推导，校验不重名）、`offsite_mirror_url`（可选），确认后原子写回；同时提供 `--url` 时进入非交互模式（`--name`、`--offsite` 可选）。配置文件不存在时报错并提示先执行 `safelyclone init`。
- 交互过程中按 Ctrl-C 或输入结束（EOF）时不写入任何文件，退出码为 `1`。

### 备份

```bash
safelyclone backup                        # 备份配置中的全部仓库
safelyclone backup --repo my-project      # 只备份指定仓库（可重复）
safelyclone backup -q                     # 不在终端输出普通进度日志，只写 backup.log
```

`--repo` 指定的名称不在配置中时立即报错退出。退出码：全部成功 `0`；配置错误、运行锁冲突或任一仓库出现 `ERROR` 为 `1`。

### 查询保护轮次

```bash
safelyclone list                          # 全部仓库摘要：NAME / LOCAL_EXISTS / ROUNDS / LATEST_RUN_ID / OFFSITE / STATUS
safelyclone list my-project               # 该仓库的保护轮次，按 run_id 倒序
safelyclone list my-project -n 0          # 不限制条数（默认 20）
safelyclone list my-project --from-offsite  # 改为查询异地镜像的轮次
```

轮次列表的列为 `RUN_ID`、`BRANCHES`、`TAGS`、`DEFAULT_HEAD`（`<短哈希> (<日期>) <提交标题>`）、`NOTE`；`--from-offsite` 模式下 `DEFAULT_HEAD` 只显示短哈希，不拉取提交信息。`list` 不写 `backup.log`。无参摘要的 `STATUS` 列显示 `active`、`paused (<reason>)`（全暂停）或 `local-only (<reason>)`（仅停异地推送，见下文）。

本地模式下 `list <REPO>` 还会读取 `state/<name>.events.jsonl`，把异常事件以分界线行穿插进轮次表（位于 `clean_run_id` 行之上、比 `run_id` 更新的轮次之下），并在被事件引用为异常前最后干净轮次的 `run_id` 行标注 `NOTE`：

```text
RUN_ID                   BRANCHES  TAGS  DEFAULT_HEAD                     NOTE
20261210-030001-111      4         12    f9e8d7c (2026-12-09) cleanup
    >> [2026-12-09 03:00:05] ANOMALY: ref_drop (上游 refs 16 -> 4，消失: refs/heads/dev ...)
20261209-030001-222      4         12    a1b2c3d (2026-12-08) fix: leak       <- 异常前最后干净轮次
```

损坏的事件行会被跳过并向 `stderr` 打印警告；使用 `-n/--limit N` 截断时只渲染时间上不早于窗口最旧 `run_id` 的事件。

### 暂停与恢复备份（pause / resume）

`anomaly_policy`（默认 `pause`）决定源仓库清空或 refs 骤减时的处理方式：

- `pause`：当轮记 `ERROR` 并把仓库标记为全暂停（`scope=all`），后续 `backup` 直接跳过它（记 `WARNING`，不置退出码错误，避免定时任务持续误报）。
- `local-only`：当轮同样记 `ERROR`，但只暂停异地推送（`scope=offsite`），本地继续保护 ref、`fetch`、snapshot 与 `git fsck`，并把基线更新为本轮结果（避免每轮重复触发同一历史异常）。后续各轮正常本地备份、只跳过异地推送且返回 `0`。
- `off`：只记 `ERROR`，不写暂停状态（与原行为一致）。

```bash
safelyclone pause my-project                      # 手动全暂停（--detail TEXT 自定义原因）
safelyclone pause my-project --scope offsite      # local-only：仅暂停异地推送
safelyclone resume my-project                     # 恢复（对 all / offsite 都适用）；默认删除旧基线
safelyclone resume my-project --keep-baseline     # 源仓库已自行恢复原状时保留旧基线校验
```

暂停状态不写 `config.json`，而是存放在 `<backup_root>/state/<name>.pause.json`（含 `scope`、暂停时间、原因枚举 `upstream_empty` / `ref_drop` / `manual`、详情与触发轮次 `run_id`；旧文件缺少 `scope` 时按 `all` 处理）。它与裸仓库目录分离，因此首次 clone 之前也能手动暂停。`pause`/`resume` 都不写 `backup.log`；对未暂停的仓库执行 `resume` 时打印提示并以 `0` 返回。触发异常的那一轮退出码仍为 `1`（`upstream_empty` 跳过 snapshot/fsck 与异地推送；`ref_drop` 仍执行本地 snapshot 与 `git fsck`、仅跳过当轮异地推送；`pause` 策略下保留旧基线，`local-only` / `off` 更新基线）。

### 恢复

```bash
safelyclone restore my-project -o ~/Recovery/my-project                    # 最新一轮，输出可编辑工作区
safelyclone restore my-project --run-id 20260808-120000-123 -o ~/Recovery/my-project
safelyclone restore my-project --mode bare -o ~/Recovery/my-project.git    # 输出干净裸仓库
safelyclone restore my-project --from-offsite --mode bare -o ~/Recovery/my-project.git
safelyclone restore my-project --before-last-anomaly -o ~/Recovery/my-project   # 自动定位最近一次异常前的干净轮次
```

- `-o/--out` 必填。目标必须不存在或为空目录；已存在且非空时直接报错，不会覆盖。
- 不传 `--run-id` 时自动选择最新的 `refs/backup/<run_id>`；镜像里没有任何保护轮次时，回退为直接提取 `refs/heads/*` 与 `refs/tags/*`。
- `--mode bare` 输出不含 `refs/backup/*` 的干净裸仓库，并打印 `git -C <DEST> push --mirror <new_url>` 推送提示；`--mode worktree`（默认）输出可直接编辑的工作区，并清理指向临时目录的 `origin`。
- `--from-offsite` 从配置中的 `offsite_mirror_url` 恢复，用于本地盘丢失的场景。
- `--before-last-anomaly`：读取 `state/<name>.events.jsonl`，逆序查找最近一条记录到 `clean_run_id` 的异常事件，打印命中的时间、原因、详情与选定轮次后恢复该轮次；没有事件文件或没有可用的 `clean_run_id` 时报错退出（退出码 `1`）。与 `--run-id`、`--from-offsite` 互斥。
- 恢复与查询对本地镜像严格只读，不修改镜像内的任何 ref 或对象。
- 恢复后会再次检测子模块与 Git LFS，并在终端打印警告。

## 平台差异一览（旧脚本）

| 项目 | backup.ps1（Windows） | backup.sh（Linux） |
| --- | --- | --- |
| 运行环境 | PowerShell 5 / 7 | bash ≥ 4.4（GNU coreutils / GNU date） |
| 配置文件解析 | 内置 ConvertFrom-Json | python3（无需 jq） |
| 定时任务 | 任务计划程序（schtasks） | cron |

两个旧脚本行为保持一致，备份产物（`repos/`、`snapshots/`、`logs/` 以及 mirror 内的 `refs/backup/*`）在两个平台之间完全通用且逐字节一致：一端备份出的 mirror 可以直接拿到另一端继续更新或用于恢复。`safelyclone` 沿用同一套布局与命名，并额外提供查询与恢复命令。

## 依赖

**Python CLI（推荐）**：Python 3.10+ 与 `git`，无第三方依赖。

**Windows（旧脚本）**：安装 Git for Windows 即可，JSON 解析由 PowerShell 内置完成，无额外依赖。

**Linux（旧脚本）** 需要 `bash`（≥ 4.4，主流发行版默认满足）、`git` 和 `python3`（仅用于解析 `config.json`）。

Debian / Ubuntu：

```bash
sudo apt install git python3
```

RHEL / CentOS / Fedora：

```bash
sudo yum install git python3
```

## 目录与产物

设 `backup_root` 为 `~/SafelyClone`（Windows 下如 `C:\Users\<user>\SafelyClone`），单个仓库名为 `my-project`：

```text
<backup_root>/
├── repos/my-project.git/               # bare mirror，实际 Git 对象与 refs
├── snapshots/my-project-<run-id>.txt   # 每轮 fetch 后的 refs 清单
├── logs/backup.log                     # 运行日志
├── state/my-project.pause.json         # 暂停状态（仅暂停中的仓库存在）
├── state/my-project.events.jsonl       # 异常事件记录（发生过异常后存在）
└── safelyclone-lock/                   # 运行锁目录，仅在脚本运行期间存在
```

每次运行都会在 mirror 内写入类似下面的保护 ref：

```text
refs/backup/20260808-120000-123/heads/main
refs/backup/20260808-120000-123/heads/release
refs/backup/20260808-120000-123/tags/v1.4.0
refs/backup/20260808-120000-123/default-head
```

这些 ref 指向 **fetch 前** 的提交，因此在源端分支被强制改写或删除时，旧提交仍保持可达；`git gc` 不会把仍被这些 ref 引用的对象清除。保护 ref 默认不自动删除。`snapshots/*.txt` 仅用于审计，会按 `snapshot_keep_days` 清理，不能替代保护 ref。

`safelyclone` 对保护 ref 做了去重：当前分支/tag 与最新一轮 `refs/backup/<run-id>/` 完全一致时跳过写入新轮次（记 INFO）。若本轮因此跳过、而 fetch 后 refs 发生变化（上游新增了提交或 tag），会用本轮 run-id 补写一轮，使新状态在当轮就得到保护；补写不会覆盖 fetch 前已固定的任何 ref。

## 配置

首次使用时，先把模板复制为实际配置（三种实现读取同一份）：

```bash
cp config.example.json config.json        # Linux / macOS
copy config.example.json config.json      # Windows
```

`config.json` 记录你的真实仓库列表，已被 `.gitignore` 排除，不会进入版本库。编辑它：

```json
{
  "backup_root": "~/SafelyClone",
  "git_proxy": "https://your-proxy.example/",
  "snapshot_keep_days": 30,
  "ref_drop_alert_ratio": 80,
  "git_timeout": 600,
  "anomaly_policy": "pause",
  "repositories": [
    {
      "name": "my-project",
      "url": "https://github.com/yourname/my-project",
      "offsite_mirror_url": "ssh://git@backup-host.example/srv/git/my-project.git"
    }
  ]
}
```

字段说明：

- `backup_root`：本地备份根目录；应位于可靠磁盘，而非唯一的数据副本。支持以 `~/` 开头（自动展开为用户主目录），也接受绝对路径或相对路径（相对路径按启动时的工作目录解析）。
- `git_proxy`：可选。非空时，clone 和 fetch 会通过 `url.<git_proxy><url>.insteadOf=<url>` 临时重写访问地址（示例中的 `https://your-proxy.example/` 仅为占位，换成你实际使用的代理），mirror 的 origin 始终保存原始源 URL，修改代理不会改动 origin。首尾空白会被去除，去除后为空（含仅空白字符）则视为未配置代理。不需要代理则设为 `""`。代理只作用于源仓库访问，异地端操作不经代理。
- `snapshot_keep_days`：refs 文本快照保留天数。缺省或 `null` 视为 `0`；必须是整数（接受整数字符串如 `"30"`），其他值会在启动时直接报错并以退出码 `1` 结束。设为 `0` 或负数表示不自动清理。
- `ref_drop_alert_ratio`：refs 数量骤减告警阈值（百分比，`0`–`100`）。缺省或 `null` 视为 `0`（关闭）。非 0 时，每轮用 `git ls-remote` 探测源仓库的 refs 总数，与上一轮记录（保存在 mirror 内的 `safelyclone-upstream-refs.txt`）比较：低于上一轮数量的该百分比（向上取整）就记 `ERROR` 并使整轮退出码为 `1`（备份本身继续执行），日志会列出消失的 ref；上一轮非零而本轮归零按“源仓库可能已被清空”处理，记 `ERROR` 并跳过该仓库的后续步骤。建议 `80`。
- `git_timeout`：`safelyclone` 专用，可选。网络类 git 命令（clone、fetch、ls-remote、push）的超时秒数，缺省或 `null` 视为 `600`；必须是正整数，否则启动时报错并以退出码 `1` 结束。超时会被记为该步骤失败，不会让进程无限期挂起。
- `anomaly_policy`：可选，异常处理策略，缺省或 `null` 视为 `pause`；取值必须是 `pause` / `local-only` / `off`（去除首尾空白后精确匹配），非法值在启动时报错并以退出码 `1` 结束。语义见上文「暂停与恢复备份」。
- `auto_pause_on_anomaly`：**已由 `anomaly_policy` 取代，仅为向后兼容保留**。只有 `anomaly_policy` 缺省或为 `null` 时才读取它：`true`/缺省映射为 `pause`，`false` 映射为 `off`；必须是严格 JSON 布尔，字符串或数字报错退出。`safelyclone init` 生成的配置只写 `anomaly_policy`。
- `offsite_mirror_url`：当前仓库的异地 bare Git 仓库地址。空字符串表示不启用异地复制。每个仓库都必须使用独立的目标地址。
- `repositories`：需备份的仓库列表。`name` 用于本地目录名（全局不可重复），`url` 是源仓库地址。

### 异地 mirror 的要求

脚本在本地 `git fsck --full` 成功后执行：

```text
git push --mirror <offsite_mirror_url>
```

因此目标必须是**专用于该一个源仓库的可写 bare Git 仓库**，例如另一台主机、NAS、独立的 Git 服务或单独的私有镜像仓库。`--mirror` 会让异地端 refs 与本地 mirror 对齐，可能删除异地端额外创建的 refs；不要让多人在这个目标仓库上开发，也不要多个源仓库共用同一个目标。

推送前脚本会检查异地端：本轮新 clone 出来的 mirror（例如本地备份被误删后重建）不会执行异地推送，因为那会把异地端已积累的 `refs/backup/*` 等灾难前数据对齐删除。此时日志记 `ERROR`，正确做法是先按“恢复步骤”从异地 mirror 恢复本地；确要重新开始，先清空异地仓库。异地端不可达时同样记 `ERROR` 并跳过推送。

推荐用 SSH 地址和 SSH key/凭据管理器认证。不要把访问令牌写进 `config.json`。

## 运行与成功判定

Python CLI（三个平台通用）：

```bash
safelyclone backup            # 或 PYTHONPATH=src python -m safelyclone backup
```

旧脚本，Windows PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File .\backup.ps1
# 或 PowerShell 7
pwsh -File .\backup.ps1
```

旧脚本，Linux：

```bash
bash backup.sh
# 或先赋予执行权限再直接运行
chmod +x backup.sh
./backup.sh
```

成功时退出码为 `0`，且日志末尾为：

```text
========== Backup Finished ==========
```

任意仓库的 clone、固定 ref、fetch、snapshot、`git fsck` 或异地推送失败时，会记录 `ERROR` 并在处理完其余仓库后以退出码 `1` 结束。计划任务、CI 或监控应把非零退出码视为备份失败。

源仓库为空（没有任何分支和 tag）时，该仓库记 `WARNING` 并跳过 snapshot、`git fsck` 与异地推送，不影响整轮退出码。这类仓库没有可备份的内容；若它是“首次备份前已被清空”造成的，脚本无法凭空恢复旧历史。若上一轮源仓库仍有 refs 而本轮被清空，则按 refs 骤减记 `ERROR`（见 `ref_drop_alert_ratio`），并按 `anomaly_policy` 处理（`pause` 全暂停、`local-only` 只停异地推送、`off` 仅告警）：全暂停后各轮跳过它并返回 `0`，直到执行 `safelyclone resume <name>`。

### 子模块与 Git LFS

备份的内容是 Git 对象与 refs。以下两类数据在仓库中只以“指针”形式存在，**不在备份范围内**，脚本会在检测到时于日志中列出清单并记 `WARNING`：

- **子模块**（gitlink）：仓库中记录的是子模块仓库的 URL 与 commit 号，子模块仓库本身的提交不在备份里。日志会列出所有出现 gitlink 的路径；恢复这些路径需要按 commit 号另行获取对应子模块仓库。
- **Git LFS**（`.gitattributes` 中含 `filter=lfs`）：仓库中只有指针文件，大文件实际存放在 LFS 存储服务上。日志会列出触发 LFS 的属性行；LFS 服务端的数据不在备份里。

若仓库使用了这两类内容，请把它们的上游仓库也加入 `repositories` 一并备份（子模块）或等待 LFS 备份能力（见 CHANGELOG 中的计划说明）。

### 并发保护

脚本启动时会在 `<backup_root>/safelyclone-lock` 创建运行锁；已有实例在运行时，本轮立即记 `ERROR` 并以退出码 `1` 退出，不会并发操作同一批 mirror。上次运行中断留下的残留锁会在下一轮按锁内记录的 PID 自动识别并清除；极端情况下可手动删除该目录。

首次运行只会保存“首次克隆时已经存在”的状态；如果仓库在第一次成功备份前就被清空，脚本无法凭空恢复旧历史。

### 定时运行

cron（Linux）：

```cron
# 每天 02:00 运行；日志由脚本自己写入 <backup_root>/logs/backup.log
0 2 * * * "/path/to/SafelyClone/backup.sh"
```

若担心 cron 环境缺少 PATH，可写成：

```cron
0 2 * * * /usr/bin/env bash "/path/to/SafelyClone/backup.sh" >> /tmp/safelyclone-cron.log 2>&1
```

Windows 任务计划程序：

```powershell
schtasks /Create /TN "SafelyClone" /SC DAILY /ST 02:00 /TR "powershell -ExecutionPolicy Bypass -File C:\path\to\SafelyClone\backup.ps1"
```

### 失败通知（webhook 包装）

工具本身只产生退出码和日志，不发通知。推荐在计划任务里包一层“备份后推送结果”的包装脚本，备份失败时向你的 webhook 地址 POST 一条 JSON 消息。绝大多数通知服务（Slack 兼容Incoming Webhook、企业微信、钉钉、Telegram 等）都接受这种标准形态的 HTTP POST，具体字段格式按你所用服务的文档调整。

Linux：新建包装脚本（如 `safelyclone-notify.sh`，与 `backup.sh` 同目录）：

```bash
#!/usr/bin/env bash
# SafelyClone 失败通知包装：备份退出码非零时向 webhook 推送一条消息
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_FILE="$HOME/SafelyClone/logs/backup.log"
WEBHOOK_URL="https://webhook.example/your-path"

"$SCRIPT_DIR/backup.sh"
CODE=$?

if [ "$CODE" -ne 0 ]; then
    TODAY="$(date +%F)"
    ERRORS="$(grep -c "^$TODAY .*  ERROR " "$LOG_FILE")"
    curl -fsS -X POST -H "Content-Type: application/json" \
        -d "{\"text\": \"SafelyClone 备份失败：退出码 $CODE，今日 ERROR $ERRORS 条\"}" \
        "$WEBHOOK_URL"
fi
```

计划任务改为指向包装脚本：

```cron
0 2 * * * /path/to/SafelyClone/safelyclone-notify.sh
```

Windows：新建包装脚本（如 `safelyclone-notify.ps1`）：

```powershell
# SafelyClone 失败通知包装：备份退出码非零时向 webhook 推送一条消息
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogFile = Join-Path $HOME "SafelyClone\logs\backup.log"
$WebhookUrl = "https://webhook.example/your-path"

& powershell -ExecutionPolicy Bypass -File (Join-Path $ScriptDir "backup.ps1")
$Code = $LASTEXITCODE

if ($Code -ne 0)
{
    $Today = Get-Date -Format "yyyy-MM-dd"
    $Errors = (Select-String -Path $LogFile -Pattern "^$Today .*  ERROR ").Count
    $Body = @{ text = "SafelyClone 备份失败：退出码 $Code，今日 ERROR $Errors 条" } | ConvertTo-Json
    Invoke-RestMethod -Method Post -ContentType "application/json" -Body $Body -Uri $WebhookUrl
}
```

任务计划程序改为指向包装脚本（`/TR "powershell -ExecutionPolicy Bypass -File C:\path\to\SafelyClone\safelyclone-notify.ps1"`）。

两点建议：webhook 地址写在包装脚本里，不要写进 `config.json`；上面例子只在失败时通知，若还想监控“计划任务根本没跑”，可改为每次运行都推送一条成功/失败摘要，或让通知服务对超时未收到消息（心跳）告警。

## 灾难发生后的恢复步骤

推荐路径是用 `safelyclone` 一步完成查询与恢复（见上文「Python CLI」）：`safelyclone list my-project` 找到灾难前的 run-id，再 `safelyclone restore my-project --run-id <run-id> -o <目标目录>`。下面的手工步骤给出等价的底层命令，适用于旧脚本备份出的 mirror 或需要逐条核对 ref 的场景。

以下以 `my-project` 为例，每个步骤分别给出 PowerShell 与 bash 命令，效果一致。若本地磁盘损坏，则先从异地 mirror 获取同一个 `.git` 目录，再执行相同步骤。

### 1. 立即停止后续覆盖操作

暂停计划任务（cron 或任务计划程序），保留 `repos/my-project.git`、`snapshots` 和 `backup.log`。不要运行会回收对象的命令：

```bash
# 不要执行
# git gc --prune=now
# git prune
```

### 2. 找到一个灾难前的保护 ref

PowerShell：

```powershell
$Mirror = 'C:\Users\<user>\SafelyClone\repos\my-project.git'

git --git-dir="$Mirror" for-each-ref `
  --sort=refname `
  --format='%(refname) -> %(objectname:short)' `
  refs/backup
```

bash：

```bash
MIRROR="$HOME/SafelyClone/repos/my-project.git"

git --git-dir="$MIRROR" for-each-ref \
  --sort=refname \
  --format='%(refname) -> %(objectname:short)' \
  refs/backup
```

从输出选择灾难发生前最近的一组 `<run-id>`。例如：

```text
refs/backup/20260808-120000-123/heads/main -> a1b2c3d
refs/backup/20260808-120000-123/heads/release -> e4f5a6b
```

先检查目标分支的提交内容（PowerShell 中把 `RUN_ID='...'` 换成 `$RunId = '...'` 即可）：

```bash
RUN_ID='20260808-120000-123'
git --git-dir="$MIRROR" fsck --full
git --git-dir="$MIRROR" log --oneline --decorate -n 30 "refs/backup/$RUN_ID/heads/main"
```

### 3. 恢复为一个新的工作目录

普通 `git clone` 默认不会取得 `refs/backup/*` 这类自定义 ref，所以要显式 fetch 目标 ref。

PowerShell：

```powershell
$RecoveryDir = 'D:\Recovery\my-project'
$RunId = '20260808-120000-123'

New-Item -ItemType Directory -Force $RecoveryDir | Out-Null
git -C "$RecoveryDir" init
git -C "$RecoveryDir" fetch "$Mirror" `
  "refs/backup/$RunId/heads/main:refs/heads/recovered-main"
git -C "$RecoveryDir" switch recovered-main
```

bash：

```bash
RECOVERY_DIR="$HOME/Recovery/my-project"
RUN_ID='20260808-120000-123'

mkdir -p "$RECOVERY_DIR"
git -C "$RECOVERY_DIR" init
git -C "$RECOVERY_DIR" fetch "$MIRROR" \
  "refs/backup/$RUN_ID/heads/main:refs/heads/recovered-main"
git -C "$RECOVERY_DIR" switch recovered-main
```

此时恢复目录就是灾难前 `main` 分支的可编辑工作区。恢复其他分支时，将命令中的 `heads/main` 与 `recovered-main` 改成对应分支名即可。

### 4. 确认后再发布恢复分支

先人工检查代码、测试和提交历史。确认无误后，再推送到新的仓库或在源仓库上创建恢复分支（以下命令在 PowerShell 和 bash 中写法相同，替换为各自的变量即可）：

```bash
git -C <recovery-dir> remote add recovery-target <new-or-repaired-repository-url>
git -C <recovery-dir> push -u recovery-target recovered-main
```

不要在未确认内容前直接强制推送覆盖源仓库。

### 仅剩异地副本时

先完整镜像克隆异地副本（必须使用 `--mirror`，以带回 `refs/backup/*`）：

```bash
git clone --mirror <offsite_mirror_url> <本地路径>/my-project.git
```

然后把第 2 步中的 mirror 路径改为该目录，从“第 2 步”继续。

## 恢复能力边界

能恢复的前提：

1. 灾难发生前至少有一次成功备份；
2. 本地或异地 mirror 仍可读取；
3. 目标提交仍被 `refs/backup/<run-id>/...` 引用；
4. 未对这些保护 ref 进行删除，并且未在其失联后执行对象回收。

脚本会在每轮 `fetch` 前固定分支/tag，所以可恢复的粒度是每次备份运行前的状态。若需要更短的恢复点目标（RPO），请提高计划任务运行频率，并监控日志和退出码。
