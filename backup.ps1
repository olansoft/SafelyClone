# ==========================================================
# Safely Clone — Git 镜像备份（Windows / PowerShell 版）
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
# 与 backup.sh（Linux / bash）为同一工具的双平台实现，行为需保持一致；
# 修改任一版本时请同步修改另一版本，开发规范见 AGENTS.md
# ==========================================================

$ErrorActionPreference = "Stop"
$script:HadErrors = $false

# git 输出为 UTF-8；统一控制台解码，保证 snapshot / 日志中的
# 非 ASCII 内容与 backup.sh 逐字节一致
try
{
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
}
catch
{
    # 部分宿主不允许设置，退回系统默认解码
}

# 备份产物统一编码：UTF-8 无 BOM
$Utf8NoBom =
    New-Object `
    -TypeName `
    System.Text.UTF8Encoding `
    -ArgumentList `
    $false

$ScriptDir =
    Split-Path `
    -Parent `
    $MyInvocation.MyCommand.Path

$ConfigFile =
    Join-Path `
    $ScriptDir `
    "config.json"

if (!(Test-Path $ConfigFile))
{
    Write-Error "未找到配置文件: $ConfigFile"
    exit 1
}

try
{
    Get-Command git -ErrorAction Stop | Out-Null

    $Config =
        Get-Content `
        $ConfigFile `
        -Raw |
        ConvertFrom-Json

    if ([string]::IsNullOrWhiteSpace([string]$Config.backup_root))
    {
        throw "config.json 缺少 backup_root"
    }

    if ($null -eq $Config.repositories -or @($Config.repositories).Count -eq 0)
    {
        throw "config.json 中 repositories 不能为空"
    }

    # 所有字符串配置统一去除首尾空白：去除后为空的 git_proxy 视为未配置代理
    $BackupRoot =
        ([string]$Config.backup_root).Trim()

    if ($BackupRoot.StartsWith('~'))
    {
        # 展开开头的 ~，与 backup.sh 的 ~ 展开一致
        $BackupRoot =
            (Get-PSProvider FileSystem).Home +
            $BackupRoot.Substring(1)
    }

    # 转为绝对物理路径：后续 .NET 文件 API（Log / snapshot 写入）
    # 不跟随 PowerShell 位置栈，必须使用绝对路径
    $BackupRoot =
        $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
            $BackupRoot
        )

    $GitProxy =
        ([string]$Config.git_proxy).Trim()

    # snapshot_keep_days：缺省或 null 为 0；其余必须能解析为整数，非法值启动时报错
    $KeepDaysValue =
        $Config.snapshot_keep_days

    if ($null -eq $KeepDaysValue)
    {
        $KeepDays = 0
    }
    elseif (
        $KeepDaysValue -is [int] -or
        $KeepDaysValue -is [long] -or
        ($KeepDaysValue -is [string] -and
         $KeepDaysValue -match '^\s*[+-]?[0-9]+\s*$')
    )
    {
        $KeepDays = [long]$KeepDaysValue
    }
    else
    {
        throw "config.json 中 snapshot_keep_days 不是有效整数: $KeepDaysValue"
    }

    $RepoRoot =
        Join-Path `
        $BackupRoot `
        "repos"

    $SnapshotRoot =
        Join-Path `
        $BackupRoot `
        "snapshots"

    $LogRoot =
        Join-Path `
        $BackupRoot `
        "logs"

    $LogFile =
        Join-Path `
        $LogRoot `
        "backup.log"

    New-Item `
        -ItemType Directory `
        -Force `
        -Path `
        $RepoRoot,
        $SnapshotRoot,
        $LogRoot |
        Out-Null
}
catch
{
    Write-Error "初始化失败: $_"
    exit 1
}

function Log
{
    param(
        [string]$Message
    )

    $time =
        Get-Date `
        -Format "yyyy-MM-dd HH:mm:ss"

    # UTF-8 无 BOM + LF 换行，与 backup.sh 写出的日志一致
    [System.IO.File]::AppendAllText(
        $LogFile,
        "$time  $Message`n",
        $Utf8NoBom
    )
}

function Assert-GitSuccess
{
    param(
        [string]$Operation
    )

    if ($LASTEXITCODE -ne 0)
    {
        throw "$Operation 失败（Git 退出码: $LASTEXITCODE）"
    }
}

function Set-GitProxyEnv
{
    param(
        [string]$ConfigKey,
        [string]$ConfigValue
    )

    $script:SavedGitConfigCount = $env:GIT_CONFIG_COUNT
    $script:SavedGitConfigKey0 = $env:GIT_CONFIG_KEY_0
    $script:SavedGitConfigValue0 = $env:GIT_CONFIG_VALUE_0

    $env:GIT_CONFIG_COUNT = "1"
    $env:GIT_CONFIG_KEY_0 = $ConfigKey
    $env:GIT_CONFIG_VALUE_0 = $ConfigValue
}

function Clear-GitProxyEnv
{
    # 幂等：恢复 Set-GitProxyEnv 保存的原值；未设置过时移除变量
    if ($null -eq $script:SavedGitConfigCount)
    {
        Remove-Item Env:\GIT_CONFIG_COUNT -ErrorAction SilentlyContinue
    }
    else
    {
        $env:GIT_CONFIG_COUNT = $script:SavedGitConfigCount
    }

    if ($null -eq $script:SavedGitConfigKey0)
    {
        Remove-Item Env:\GIT_CONFIG_KEY_0 -ErrorAction SilentlyContinue
    }
    else
    {
        $env:GIT_CONFIG_KEY_0 = $script:SavedGitConfigKey0
    }

    if ($null -eq $script:SavedGitConfigValue0)
    {
        Remove-Item Env:\GIT_CONFIG_VALUE_0 -ErrorAction SilentlyContinue
    }
    else
    {
        $env:GIT_CONFIG_VALUE_0 = $script:SavedGitConfigValue0
    }

    $script:SavedGitConfigCount = $null
    $script:SavedGitConfigKey0 = $null
    $script:SavedGitConfigValue0 = $null
}

function Save-ProtectedRefs
{
    param(
        [string]$RunId
    )

    # mirror clone stores remote branches in refs/heads/*.
    # Copying heads and tags to refs/backup/<run>/ makes the old commits reachable
    # before a force-push or deletion is fetched from the source repository.
    $RefLines = @(
        & git for-each-ref `
            --format="%(objectname) %(refname)" `
            refs/heads `
            refs/tags
    )
    Assert-GitSuccess "读取当前 refs"

    $SavedCount = 0

    foreach ($RefLine in $RefLines)
    {
        $Parts =
            $RefLine `
            -split " ", 2

        if ($Parts.Count -ne 2)
        {
            throw "无法解析 ref: $RefLine"
        }

        $ObjectId = $Parts[0]
        $SourceRef = $Parts[1]
        $RefTail = $SourceRef.Substring("refs/".Length)
        $ProtectedRef = "refs/backup/$RunId/$RefTail"

        & git update-ref `
            $ProtectedRef `
            $ObjectId
        Assert-GitSuccess "固定 ref $SourceRef"

        $SavedCount++
    }

    $HeadObject = & git rev-parse --verify HEAD
    if ($LASTEXITCODE -eq 0)
    {
        & git update-ref `
            "refs/backup/$RunId/default-head" `
            $HeadObject.Trim()
        Assert-GitSuccess "固定默认 HEAD"
    }
    else
    {
        Log "WARNING 当前 mirror 没有可解析的 HEAD"
    }

    return $SavedCount
}

# ==========================================================
# 运行锁
# ==========================================================

# 防止计划任务重叠或手动并行时多个实例同时操作同一 backup_root。
# 锁是 backup_root 下的一个目录（目录创建是原子的），owner 文件记录持有者
# PID；若持有者进程已不存在，视为上次运行中断留下的残留锁，自动清除后接管。
$LockDir = Join-Path $BackupRoot "safelyclone-lock"
$LockAcquired = $false

try
{
    if (Test-Path $LockDir)
    {
        $OwnerPid = 0
        $OwnerFile = Join-Path $LockDir "owner"

        if (Test-Path $OwnerFile)
        {
            $OwnerText = [System.IO.File]::ReadAllText($OwnerFile)
            $OwnerFirst = ($OwnerText -split "\s+")[0]

            try
            {
                $OwnerPid = [int]$OwnerFirst
            }
            catch
            {
                $OwnerPid = 0
            }
        }

        if ($OwnerPid -gt 0 -and
            (Get-Process -Id $OwnerPid -ErrorAction SilentlyContinue))
        {
            Log "ERROR 获取运行锁失败：另一实例正在运行（PID ${OwnerPid}），本轮退出"
            Log "========== Backup Finished With Errors =========="
            exit 1
        }

        $OwnerPidText = "未知"
        if ($OwnerPid -gt 0)
        {
            $OwnerPidText = "$OwnerPid"
        }

        Log "WARNING 发现残留运行锁（PID $OwnerPidText 已退出），自动清除后接管"

        Remove-Item `
            $LockDir `
            -Recurse `
            -Force `
            -ErrorAction Stop
    }

    New-Item `
        -ItemType Directory `
        -Path $LockDir |
        Out-Null

    [System.IO.File]::WriteAllText(
        (Join-Path $LockDir "owner"),
        "$PID",
        $Utf8NoBom
    )

    $LockAcquired = $true
}
catch
{
    Log "ERROR 创建或更新运行锁失败: $_"
    Log "========== Backup Finished With Errors =========="
    exit 1
}

try
{
    Log "========== Backup Start =========="

    # ==========================================================
    # 清理旧 snapshots
    # ==========================================================

    # 与 backup.sh 一致：最后修改时间早于 now - KeepDays 天即到期；
    # 清理失败只记 WARNING，不影响本轮成功与否
    if ($KeepDays -gt 0)
    {
        $ExpiredSnapshots = $null

        try
        {
            $Expire =
                (Get-Date).AddDays(
                    -$KeepDays
                )

            $ExpiredSnapshots = @(
                Get-ChildItem `
                $SnapshotRoot `
                -Filter "*.txt" |
                Where-Object {
                    $_.LastWriteTime -lt $Expire
                }
            )
        }
        catch
        {
            Log "WARNING 清理旧 snapshot 失败: 无法扫描 $SnapshotRoot : $_"
        }

        foreach($ExpiredFile in $ExpiredSnapshots)
        {
            Log "删除旧 snapshot: $($ExpiredFile.Name)"

            try
            {
                Remove-Item `
                    $ExpiredFile.FullName `
                    -Force `
                    -ErrorAction Stop
            }
            catch
            {
                Log "WARNING 清理旧 snapshot 失败: 无法删除 $($ExpiredFile.Name) : $_"
            }
        }
    }

    # ==========================================================
    # 仓库处理
    # ==========================================================

    foreach($Repo in $Config.repositories)
    {
        $LocationPushed = $false

        try
        {
            $Name =
                ([string]$Repo.name).Trim()

            $Url =
                ([string]$Repo.url).Trim()


            $OffsiteMirrorUrl =
                ([string]$Repo.offsite_mirror_url).Trim()

            if ([string]::IsNullOrWhiteSpace($Name) -or
                [string]::IsNullOrWhiteSpace($Url))
            {
                throw "仓库配置必须包含非空 name 和 url"
            }

            # 代理不拼接进 URL，而是在 clone/fetch 时用 url.<代理><源URL>.insteadOf=
            # <源URL> 临时重写：mirror 的 origin 始终保存原始源 URL，修改代理不会
            # 碰 origin 信息。经环境变量传配置（GIT_CONFIG_*），避免 URL 含 "=" 时
            # 命令行 -c 解析出错。
            if ($GitProxy -ne "")
            {
                Set-GitProxyEnv `
                    -ConfigKey "url.$GitProxy$Url.insteadOf" `
                    -ConfigValue $Url
            }

            $RepoPath =
                Join-Path `
                $RepoRoot `
                "$Name.git"

            $RunId =
                Get-Date `
                -Format "yyyyMMdd-HHmmss-fff"

            Log ""
            Log "========== $Name =========="
            Log "Remote: $Url"

            if ($GitProxy -ne "")
            {
                Log "Proxy: ${GitProxy}（经 insteadOf 临时重写，origin 保持原始 URL）"
            }

            # ----------------------
            # 首次 mirror
            # ----------------------

            if(!(Test-Path $RepoPath))
            {
                Log "创建 mirror"

                & git clone `
                    --mirror `
                    $Url `
                    $RepoPath
                Assert-GitSuccess "clone"
            }

            Push-Location `
                $RepoPath
            $LocationPushed = $true

            # ----------------------
            # 固定本次 fetch 前的所有分支和 tag
            # ----------------------

            $ProtectedCount = Save-ProtectedRefs $RunId
            Log "已固定 $ProtectedCount 个分支/tag ref: refs/backup/$RunId"

            # ----------------------
            # 更新
            # ----------------------

            Log "fetch 开始"

            & git fetch --all
            Assert-GitSuccess "fetch"

            Log "fetch 完成"

            # 源仓库的 fetch 已结束，立即清除代理重写环境变量，
            # 避免影响后续对异地端的 ls-remote / push
            Clear-GitProxyEnv

            # ----------------------
            # 空源仓库
            # ----------------------

            # fetch 后本地 mirror 仍没有任何分支和 tag，说明源仓库从未有可备份的
            # 内容（仓库本就为空，或首次备份前已被清空）。跳过后续步骤并记
            # WARNING，不算失败。
            $LocalRefLines = & git for-each-ref `
                --format="%(refname)" `
                refs/heads `
                refs/tags
            Assert-GitSuccess "读取本地 refs"

            $LocalRefCount = 0
            if ($null -ne $LocalRefLines)
            {
                $LocalRefCount = @($LocalRefLines).Count
            }

            if ($LocalRefCount -eq 0)
            {
                Log "WARNING ${Name} : 源仓库没有任何分支和 tag，跳过 snapshot、fsck 与异地推送"
                continue
            }

            # ----------------------
            # refs snapshot
            # ----------------------

            $Snapshot =
                Join-Path `
                $SnapshotRoot `
                "$Name-$RunId.txt"

            $CurrentRefs = @(
                & git show-ref
            )
            Assert-GitSuccess "生成 refs snapshot"

            # UTF-8 无 BOM + LF 换行，与 backup.sh 写出的 snapshot 逐字节一致；
            # 空输出写空文件
            if ($CurrentRefs.Count -gt 0)
            {
                $SnapshotText =
                    ($CurrentRefs -join "`n") + "`n"
            }
            else
            {
                $SnapshotText = ""
            }

            [System.IO.File]::WriteAllText(
                $Snapshot,
                $SnapshotText,
                $Utf8NoBom
            )

            Log "保存 snapshot: $Snapshot"

            # ----------------------
            # fsck
            # ----------------------

            Log "运行 git fsck"

            $Fsck = @(
                & git fsck --full 2>&1
            )
            $FsckExitCode = $LASTEXITCODE

            foreach($line in $Fsck)
            {
                Log "fsck: $line"
            }

            if($FsckExitCode -ne 0)
            {
                throw "git fsck 异常（Git 退出码: $FsckExitCode）"
            }

            Log "fsck 正常"

            # ----------------------
            # 异地 mirror 副本
            # ----------------------

            if (![string]::IsNullOrWhiteSpace($OffsiteMirrorUrl))
            {
                # 防呆护栏：push --mirror 会把异地端 refs 对齐成本地状态，删除本地
                # 没有的 ref。若异地端存在本地 mirror 缺少的备份轮次（例如本地备份
                # 被误删后从源仓库重建，而异地端仍保有灾难前的 refs/backup/*），
                # 推送会把这些灾难前数据一并删光。此时拒绝推送，要求先人工从异地
                # 恢复；确要重新开始，先清空异地仓库。
                Log "检查异地端 refs"

                $RemoteRefs = @(
                    & git ls-remote $OffsiteMirrorUrl 2>$null
                )
                $LsRemoteExit = $LASTEXITCODE

                if ($LsRemoteExit -ne 0)
                {
                    throw "无法读取异地端 refs（Git 退出码: $LsRemoteExit），拒绝执行异地推送"
                }

                # 对比两端 refs/backup/<run-id> 的轮次集合：异地端有而本地没有的
                # 轮次，推送后必然丢失
                $LocalBackupRunIds = @(
                    & git for-each-ref `
                        --format="%(refname)" `
                        refs/backup |
                    ForEach-Object { ($_ -split "/")[2] } |
                    Sort-Object -Unique
                )

                $RemoteBackupRunIds = @(
                    $RemoteRefs |
                    ForEach-Object { ($_ -split "\s+")[1] } |
                    Where-Object { $_ -like "refs/backup/*" } |
                    ForEach-Object { ($_ -split "/")[2] } |
                    Sort-Object -Unique
                )

                $MissingRunIds = @(
                    $RemoteBackupRunIds |
                    Where-Object { $LocalBackupRunIds -notcontains $_ }
                )

                if ($MissingRunIds.Count -gt 0)
                {
                    $MissingPreview = ($MissingRunIds |
                        Select-Object -First 5) -join " "
                    throw "异地端存在本地 mirror 缺少的备份轮次（$MissingPreview 等），push --mirror 会删除这些 refs/backup/*。已拒绝推送。若本地备份丢失，请先按 README 恢复步骤从异地 mirror 恢复；确要重新开始，请先清空异地仓库"
                }

                Log "开始推送异地 mirror"

                & git push --mirror $OffsiteMirrorUrl
                Assert-GitSuccess "推送异地 mirror"

                Log "异地 mirror 推送完成"
            }
            else
            {
                Log "WARNING 未配置 offsite_mirror_url，已跳过异地副本"
            }

            Log "$Name 完成"
        }
        catch
        {
            $script:HadErrors = $true
            Log "ERROR $Name : $_"
        }
        finally
        {
            if ($LocationPushed)
            {
                Pop-Location
            }
        }
    }

    if ($script:HadErrors)
    {
        Log "========== Backup Finished With Errors =========="
        exit 1
    }

    Log "========== Backup Finished =========="
    exit 0
}
finally
{
    if ($LockAcquired)
    {
        Remove-Item `
            $LockDir `
            -Recurse `
            -Force `
            -ErrorAction SilentlyContinue
    }
}
