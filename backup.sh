#!/usr/bin/env bash
# ==========================================================
# Safely Clone — Git 镜像备份（Linux / bash 版）
#
# 原脚本: backup.ps1 (PowerShell / Windows)
# 本版本: backup.sh — 面向 Linux，依赖 bash(>=4.4)、git、python3
# 与 backup.ps1 保持行为一致；修改任一版本时同步另一版本，开发规范见 AGENTS.md
#
# Features:
#   - mirror backup
#   - proxy support
#   - multi repository
#   - protected refs for every branch and tag before each fetch
#   - refs snapshots
#   - snapshot auto cleanup
#   - optional offsite mirror replication
#   - log file
#   - fsck check
#   - single-instance run lock
#   - non-zero exit code on any failure
#
# 运行: bash backup.sh   (或先 chmod +x backup.sh 再 ./backup.sh)
# 配置: 同目录下的 config.json
# ==========================================================

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="$SCRIPT_DIR/config.json"

# ---------- 基础依赖检查 ----------
if ! command -v git >/dev/null 2>&1; then
    echo "错误: 未找到 git，请先安装 (Debian/Ubuntu: apt install git | RHEL: yum install git)" >&2
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "错误: 未找到 python3，需要它解析 config.json，请先安装" >&2
    exit 1
fi

# ---------- 读取并校验配置 ----------
if [ ! -f "$CONFIG_FILE" ]; then
    echo "错误: 未找到配置文件: $CONFIG_FILE" >&2
    exit 1
fi

# 用 python3 一次性解析 config.json，字段以 NUL 分隔写入临时文件：
#   [0] backup_root
#   [1] git_proxy
#   [2] snapshot_keep_days
#   [3] repositories 数量
#   [4..] 每个仓库依次为 name / url / offsite_mirror_url
# 注意：不能用 $( ) 命令替换传递 NUL 字节（bash 会丢弃 NUL），必须走文件。
CONFIG_TMP="$(mktemp "${TMPDIR:-/tmp}/safelyclone-config.XXXXXX")"
trap 'rm -f "$CONFIG_TMP"' EXIT

python3 - "$CONFIG_FILE" > "$CONFIG_TMP" <<'PY' || exit 1
import json
import sys

path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
except Exception as exc:
    print(f"错误: 解析 config.json 失败: {exc}", file=sys.stderr)
    sys.exit(1)

backup_root = str(cfg.get("backup_root") or "").strip()
if not backup_root:
    print("错误: config.json 缺少 backup_root", file=sys.stderr)
    sys.exit(1)

repos = cfg.get("repositories")
if not isinstance(repos, list) or len(repos) == 0:
    print("错误: config.json 中 repositories 不能为空", file=sys.stderr)
    sys.exit(1)

# 字符串配置统一去除首尾空白：去除后为空的 git_proxy 视为未配置代理
git_proxy = str(cfg.get("git_proxy") or "").strip()

# snapshot_keep_days：缺省或 null 为 0；其余必须能解析为整数，非法值直接报错
raw_keep_days = cfg.get("snapshot_keep_days")
keep_days = None
if raw_keep_days is None:
    keep_days = 0
elif isinstance(raw_keep_days, int) and not isinstance(raw_keep_days, bool):
    keep_days = raw_keep_days
elif isinstance(raw_keep_days, str):
    try:
        keep_days = int(raw_keep_days)
    except ValueError:
        keep_days = None
if keep_days is None or not -2**63 <= keep_days < 2**63:
    print("错误: config.json 中 snapshot_keep_days 不是有效整数", file=sys.stderr)
    sys.exit(1)

# ref_drop_alert_ratio：refs 数量骤减告警阈值（百分比）。缺省或 null 为 0（关闭）；
# 必须是 0-100 的整数，非法值直接报错
raw_ratio = cfg.get("ref_drop_alert_ratio")
ratio = None
if raw_ratio is None:
    ratio = 0
elif isinstance(raw_ratio, int) and not isinstance(raw_ratio, bool):
    ratio = raw_ratio
elif isinstance(raw_ratio, str):
    try:
        ratio = int(raw_ratio)
    except ValueError:
        ratio = None
if ratio is None or not 0 <= ratio <= 100:
    print("错误: config.json 中 ref_drop_alert_ratio 必须是 0-100 的整数", file=sys.stderr)
    sys.exit(1)

out = [
    backup_root,
    git_proxy,
    str(keep_days),
    str(len(repos)),
]
for repo in repos:
    out.append(str(repo.get("name") or "").strip())
    out.append(str(repo.get("url") or "").strip())
    out.append(str(repo.get("offsite_mirror_url") or "").strip())
# 阈值放在最后一个字段（紧跟 repos 之后），避免改变既有字段的下标
out.append(str(ratio))
# 末尾补一个 NUL：保证最后一个字段（即使为空字符串）也有终止符，
# 否则 mapfile 会丢弃它。
sys.stdout.write("\0".join(out) + "\0")
PY

mapfile -d '' -t CFG < "$CONFIG_TMP"
rm -f "$CONFIG_TMP"
trap - EXIT

BACKUP_ROOT="${CFG[0]}"
# 支持以 ~ 开头的路径，展开为用户主目录
BACKUP_ROOT="${BACKUP_ROOT/#\~/$HOME}"

GIT_PROXY="${CFG[1]}"
# KEEP_DAYS 已由 python 校验为规范整数字符串（缺省为 0）
KEEP_DAYS="${CFG[2]}"

REPO_COUNT="${CFG[3]}"
case "$REPO_COUNT" in
    ''|*[!0-9]*) REPO_COUNT=0 ;;
esac
if [ "$REPO_COUNT" -eq 0 ]; then
    echo "错误: config.json 中 repositories 不能为空" >&2
    exit 1
fi

# 阈值字段位于 repos 之后（末位）
REF_DROP_RATIO="${CFG[4 + REPO_COUNT * 3]}"
case "$REF_DROP_RATIO" in
    ''|*[!0-9]*) REF_DROP_RATIO=0 ;;
esac

REPO_ROOT="$BACKUP_ROOT/repos"
SNAPSHOT_ROOT="$BACKUP_ROOT/snapshots"
LOG_ROOT="$BACKUP_ROOT/logs"
LOG_FILE="$LOG_ROOT/backup.log"

if ! mkdir -p "$REPO_ROOT" "$SNAPSHOT_ROOT" "$LOG_ROOT"; then
    echo "错误: 无法创建备份目录 $BACKUP_ROOT" >&2
    exit 1
fi

HAD_ERRORS=0
CURRENT_REPO=""

# ---------- 工具函数 ----------

log() {
    local msg="$1"
    echo "$(date +"%Y-%m-%d %H:%M:%S")  $msg" >> "$LOG_FILE"
}

# 固定本次 fetch 前的所有分支和 tag 到 refs/backup/<run_id>/，
# 使旧提交在源端被强制改写或删除后仍保持可达。
save_protected_refs() {
    local repo_path="$1"
    local run_id="$2"
    local saved=0
    local ref_output
    local line obj ref tail_ref protected_ref head_object

    ref_output="$(git -C "$repo_path" for-each-ref --format="%(objectname) %(refname)" refs/heads refs/tags)" || {
        log "ERROR $CURRENT_REPO : 读取当前 refs 失败（Git 退出码: $?）"
        HAD_ERRORS=1
        return 1
    }

    while IFS= read -r line; do
        [ -z "$line" ] && continue
        read -r obj ref <<< "$line"
        if [ -z "$obj" ] || [ -z "$ref" ]; then
            log "ERROR $CURRENT_REPO : 无法解析 ref: $line"
            HAD_ERRORS=1
            return 1
        fi
        tail_ref="${ref#refs/}"
        protected_ref="refs/backup/$run_id/$tail_ref"
        git -C "$repo_path" update-ref "$protected_ref" "$obj" || {
            log "ERROR $CURRENT_REPO : 固定 ref $ref 失败（Git 退出码: $?）"
            HAD_ERRORS=1
            return 1
        }
        saved=$((saved + 1))
    done <<< "$ref_output"

    if head_object="$(git -C "$repo_path" rev-parse --verify HEAD 2>/dev/null)"; then
        git -C "$repo_path" update-ref "refs/backup/$run_id/default-head" "$head_object" || {
            log "ERROR $CURRENT_REPO : 固定默认 HEAD 失败（Git 退出码: $?）"
            HAD_ERRORS=1
            return 1
        }
    else
        log "WARNING 当前 mirror 没有可解析的 HEAD"
    fi

    echo "$saved"
}

# ---------- 运行锁 ----------
# 防止 cron 重叠或手动并行时多个实例同时操作同一 backup_root。
# 锁是 backup_root 下的一个目录（mkdir 原子创建），owner 文件记录持有者 PID；
# 若持有者进程已不存在，视为上次运行中断留下的残留锁，自动清除后接管。
LOCK_DIR="$BACKUP_ROOT/safelyclone-lock"
LOCK_OWNER_PID=""

if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    read -r LOCK_OWNER_PID _ < "$LOCK_DIR/owner" 2>/dev/null
    case "$LOCK_OWNER_PID" in
        ''|*[!0-9]*) LOCK_OWNER_PID="" ;;
    esac
    if [ -n "$LOCK_OWNER_PID" ] && kill -0 "$LOCK_OWNER_PID" 2>/dev/null; then
        log "ERROR 获取运行锁失败：另一实例正在运行（PID ${LOCK_OWNER_PID}），本轮退出"
        log "========== Backup Finished With Errors =========="
        exit 1
    fi
    log "WARNING 发现残留运行锁（PID ${LOCK_OWNER_PID:-未知} 已退出），自动清除后接管"
    if ! rm -rf "$LOCK_DIR" 2>/dev/null || ! mkdir "$LOCK_DIR" 2>/dev/null; then
        log "ERROR 无法重建运行锁目录 $LOCK_DIR"
        log "========== Backup Finished With Errors =========="
        exit 1
    fi
fi

if ! printf '%s\n' "$$" > "$LOCK_DIR/owner"; then
    log "ERROR 无法写入运行锁 owner 文件"
    rm -rf "$LOCK_DIR"
    log "========== Backup Finished With Errors =========="
    exit 1
fi
trap 'rm -rf "$LOCK_DIR" 2>/dev/null' EXIT

# ---------- 开始 ----------
log "========== Backup Start =========="

# 清理旧 snapshots
# 与 backup.ps1 一致：mtime 早于 now - KEEP_DAYS 天即到期；
# 清理失败只记 WARNING，不影响本轮成功与否
if [ "$KEEP_DAYS" -gt 0 ]; then
    EXPIRED_TMP="$(mktemp "${TMPDIR:-/tmp}/safelyclone-expired.XXXXXX")"
    if find "$SNAPSHOT_ROOT" -maxdepth 1 -type f -name "*.txt" \
        -mmin "+$((KEEP_DAYS * 1440))" -print0 > "$EXPIRED_TMP" 2>/dev/null; then
        while IFS= read -r -d '' snap; do
            log "删除旧 snapshot: $(basename "$snap")"
            rm_error="$(rm -f "$snap" 2>&1)" || {
                log "WARNING 清理旧 snapshot 失败: 无法删除 $(basename "$snap"): $rm_error"
            }
        done < "$EXPIRED_TMP"
    else
        log "WARNING 清理旧 snapshot 失败: 无法扫描 $SNAPSHOT_ROOT"
    fi
    rm -f "$EXPIRED_TMP"
fi

# ---------- 仓库处理 ----------
for ((i = 0; i < REPO_COUNT; i++)); do
    name="${CFG[4 + i * 3]}"
    url="${CFG[5 + i * 3]}"
    offsite="${CFG[6 + i * 3]}"

    if [ -z "$name" ] || [ -z "$url" ]; then
        log "ERROR 仓库配置必须包含非空 name 和 url"
        HAD_ERRORS=1
        continue
    fi

    # 代理不拼接进 URL，而是在 clone/fetch 时用 url.<代理><源URL>.insteadOf=<源URL>
    # 临时重写：mirror 的 origin 始终保存原始源 URL，修改代理不会碰 origin 信息。
    # 经环境变量传配置（GIT_CONFIG_*），避免 URL 含 "=" 时命令行 -c 解析出错。
    clone_env=()
    if [ -n "$GIT_PROXY" ]; then
        clone_env=(
            GIT_CONFIG_COUNT=1
            "GIT_CONFIG_KEY_0=url.${GIT_PROXY}${url}.insteadOf"
            "GIT_CONFIG_VALUE_0=$url"
        )
    fi

    repo_path="$REPO_ROOT/$name.git"
    run_id="$(date +%Y%m%d-%H%M%S-%3N)"

    log ""
    log "========== $name =========="
    log "Remote: $url"
    if [ -n "$GIT_PROXY" ]; then
        log "Proxy: ${GIT_PROXY}（经 insteadOf 临时重写，origin 保持原始 URL）"
    fi

    # 首次 mirror
    if [ ! -d "$repo_path" ]; then
        log "创建 mirror"
        env "${clone_env[@]}" git clone --mirror "$url" "$repo_path" || {
            log "ERROR $name : clone 失败（Git 退出码: $?）"
            HAD_ERRORS=1
            continue
        }
    fi

    CURRENT_REPO="$name"

    # 固定本次 fetch 前的所有分支和 tag
    # save_protected_refs 经命令替换在子壳中运行，其内部对 HAD_ERRORS 的修改不会
    # 传回本 shell，必须在这里依据退出码补记失败，否则整轮可能以 0 退出
    if ! protected_count="$(save_protected_refs "$repo_path" "$run_id")"; then
        HAD_ERRORS=1
        continue
    fi
    log "已固定 $protected_count 个分支/tag ref: refs/backup/$run_id"

    # 更新
    log "fetch 开始"
    env "${clone_env[@]}" git -C "$repo_path" fetch --all || {
        log "ERROR $name : fetch 失败（Git 退出码: $?）"
        HAD_ERRORS=1
        continue
    }
    log "fetch 完成"

    # ---------- 源仓库状态探测（refs 骤减/清空检测） ----------
    # fetch 不传播上游的删除，本地 mirror 的 refs 只增不减，无法反映上游被
    # 清空或批量删除；因此每轮用 ls-remote 直接探测源仓库，与上一轮状态比较。
    # 状态文件放在 mirror 目录内（不受 snapshot 清理影响），UTF-8 + LF。
    upstream_refs_file="$repo_path/safelyclone-upstream-refs.txt"
    upstream_count=-1
    if upstream_refs="$(env "${clone_env[@]}" git ls-remote "$url" 2>/dev/null)"; then
        upstream_count="$(awk 'NF {c++} END {print c+0}' <<<"$upstream_refs")"
    else
        log "WARNING $name : 无法读取源仓库 refs（ls-remote 失败），本轮跳过骤减检查"
    fi

    upstream_baseline_count=0
    if [ -f "$upstream_refs_file" ]; then
        upstream_baseline_count="$(awk 'NF {c++} END {print c+0}' < "$upstream_refs_file")"
    fi

    # 源仓库被清空：上一轮还有 refs，本轮为 0。跳过该仓库的后续步骤，
    # 避免把"空"同步出去；恢复靠已有的 refs/backup 保护 ref。
    if [ "$upstream_count" -eq 0 ] && [ "$upstream_baseline_count" -gt 0 ]; then
        log "ERROR $name : 源仓库 refs 数量骤减（上一轮 $upstream_baseline_count 个，本轮 0 个），源仓库可能已被清空；跳过 snapshot、fsck 与异地推送"
        HAD_ERRORS=1
        printf '' > "$upstream_refs_file"
        continue
    fi

    # refs 数量骤减检查：本轮源仓库 refs 数量低于上一轮的
    # ref_drop_alert_ratio%（向上取整）时告警。记 ERROR 并计入退出码，
    # 但继续 snapshot/fsck/异地推送，让备份记录现实。
    if [ "$REF_DROP_RATIO" -gt 0 ] && [ "$upstream_baseline_count" -gt 0 ] && [ "$upstream_count" -ge 0 ]; then
        min_ref_count=$(((upstream_baseline_count * REF_DROP_RATIO + 99) / 100))
        if [ "$upstream_count" -lt "$min_ref_count" ]; then
            deleted_refs="$(comm -23 \
                <(awk 'NF>=2 {print $2}' "$upstream_refs_file" | sort -u) \
                <(awk 'NF>=2 {print $2}' <<<"$upstream_refs" | sort -u) \
                | head -5 | tr '\n' ' ')"
            log "ERROR $name : 源仓库 refs 数量骤减（上一轮 $upstream_baseline_count 个，本轮 $upstream_count 个，低于告警下限 ${min_ref_count}）；可能发生了批量删除或强制改写。消失的 ref: $deleted_refs"
            HAD_ERRORS=1
        fi
    fi

    # 记录本轮源仓库状态（ls-remote 失败时保留旧文件不动）
    if [ "$upstream_count" -ge 0 ]; then
        printf '%s\n' "$upstream_refs" > "$upstream_refs_file"
    fi

    # 空源仓库：本地 mirror 没有任何分支和 tag 且源仓库也没有 refs，说明仓库
    # 从未有可备份的内容（仓库本就为空，或首次备份前已被清空）。跳过后续
    # 步骤并记 WARNING，不算失败。
    if ! local_ref_list="$(git -C "$repo_path" for-each-ref --format='%(refname)' refs/heads refs/tags)"; then
        log "ERROR $name : 读取本地 refs 失败（Git 退出码: $?）"
        HAD_ERRORS=1
        continue
    fi
    local_ref_count="$(awk 'NF {c++} END {print c+0}' <<<"$local_ref_list")"
    if [ "$local_ref_count" -eq 0 ]; then
        log "WARNING $name : 源仓库没有任何分支和 tag，跳过 snapshot、fsck 与异地推送"
        continue
    fi

    # ---------- 子模块与 LFS 检测（只读，不影响退出码） ----------
    # mirror 只备份 gitlink 指针与 LFS 指针文件，不含子模块仓库内容和 LFS
    # 对象本身。检测到时列出清单并记 WARNING；把这两类内容纳入备份属于
    # 计划中的新能力（见 AGENTS.md 开发计划）。
    # 检查范围是各分支指向的提交树（tag 通常与分支共享树，不重复检查）。
    tree_shas="$(git -C "$repo_path" for-each-ref --format='%(refname)' refs/heads \
        | while IFS= read -r ref; do git -C "$repo_path" rev-parse "$ref^{tree}"; done \
        | sort -u)"
    gitlink_paths="$(for t in $tree_shas; do
        git -C "$repo_path" ls-tree -r "$t" | awk -F'\t' '$1 ~ /^160000/ {print $2}'
    done | sort -u)"
    if [ -n "$gitlink_paths" ]; then
        gitlink_count="$(awk 'NF {c++} END {print c+0}' <<<"$gitlink_paths")"
        gitlink_preview="$(head -10 <<<"$gitlink_paths" | tr '\n' ' ')"
        log "WARNING $name : 检测到子模块（gitlink）共 $gitlink_count 处：${gitlink_preview}；备份与异地副本不含子模块仓库本身的内容，恢复时需按各路径记录的 commit 号另行获取"
    fi

    attr_shas="$(for t in $tree_shas; do
        git -C "$repo_path" ls-tree -r "$t" | awk -F'\t' '{
            n = split($1, m, " ")
            if (n >= 3 && $2 ~ /(^|\/)\.gitattributes$/) print m[3]
        }'
    done | sort -u)"
    lfs_lines=""
    for s in $attr_shas; do
        lfs_lines="$lfs_lines$(git -C "$repo_path" cat-file blob "$s" 2>/dev/null | grep 'filter=lfs' || true)"
    done
    lfs_lines="$(sort -u <<<"$lfs_lines" | sed '/^$/d')"
    if [ -n "$lfs_lines" ]; then
        lfs_preview="$(head -5 <<<"$lfs_lines" | tr '\n' ' ')"
        log "WARNING $name : 检测到 Git LFS（.gitattributes 含 filter=lfs）：${lfs_preview}；备份只含 LFS 指针文件，不含 LFS 对象本身"
    fi

    # refs snapshot
    snapshot="$SNAPSHOT_ROOT/$name-$run_id.txt"
    git -C "$repo_path" show-ref > "$snapshot" || {
        log "ERROR $name : 生成 refs snapshot 失败（Git 退出码: $?）"
        HAD_ERRORS=1
        continue
    }
    log "保存 snapshot: $snapshot"

    # fsck
    log "运行 git fsck"
    fsck_code=0
    fsck_output="$(git -C "$repo_path" fsck --full 2>&1)" || fsck_code=$?
    while IFS= read -r line; do
        [ -n "$line" ] && log "fsck: $line"
    done <<< "$fsck_output"
    if [ "$fsck_code" -ne 0 ]; then
        log "ERROR $name : git fsck 异常（Git 退出码: ${fsck_code}）"
        HAD_ERRORS=1
        continue
    fi
    log "fsck 正常"

    # 异地 mirror 副本
    if [ -n "$offsite" ]; then
        # 防呆护栏：push --mirror 会把异地端 refs 对齐成本地状态，删除本地没有
        # 的 ref。若异地端存在本地 mirror 缺少的备份轮次（例如本地备份被误删后
        # 从源仓库重建，而异地端仍保有灾难前的 refs/backup/*），推送会把这些
        # 灾难前数据一并删光。此时拒绝推送，要求先人工从异地恢复；确要重新
        # 开始，先清空异地仓库。
        log "检查异地端 refs"
        offsite_refs="$(git ls-remote "$offsite" 2>/dev/null)" || {
            log "ERROR $name : 无法读取异地端 refs（Git 退出码: $?），拒绝执行异地推送"
            HAD_ERRORS=1
            continue
        }
        # 对比两端 refs/backup/<run-id> 的轮次集合：异地端有而本地没有的轮次，
        # 推送后必然丢失
        missing_ids="$(
            comm -13 \
                <(git -C "$repo_path" for-each-ref --format='%(refname)' refs/backup | awk -F/ 'NF>=3 {print $3}' | sort -u) \
                <(awk 'NF>=2 {print $2}' <<<"$offsite_refs" | awk -F/ '$1=="refs" && $2=="backup" && NF>=3 {print $3}' | sort -u)
        )"
        if [ -n "$missing_ids" ]; then
            log "ERROR $name : 异地端存在本地 mirror 缺少的备份轮次（$(echo "$missing_ids" | head -5 | tr '\n' ' ')等），push --mirror 会删除这些 refs/backup/*。已拒绝推送。若本地备份丢失，请先按 README 恢复步骤从异地 mirror 恢复；确要重新开始，请先清空异地仓库"
            HAD_ERRORS=1
            continue
        fi

        log "开始推送异地 mirror"
        git -C "$repo_path" push --mirror "$offsite" || {
            log "ERROR $name : 推送异地 mirror 失败（Git 退出码: $?）"
            HAD_ERRORS=1
            continue
        }
        log "异地 mirror 推送完成"
    else
        log "WARNING 未配置 offsite_mirror_url，已跳过异地副本"
    fi

    log "$name 完成"
done

# ---------- 汇总 ----------
if [ "$HAD_ERRORS" -ne 0 ]; then
    log "========== Backup Finished With Errors =========="
    exit 1
fi

log "========== Backup Finished =========="
exit 0
