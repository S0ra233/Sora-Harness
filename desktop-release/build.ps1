param(
    [string]$Python = "",
    [string]$ISCC = "",
    [ValidatePattern('^\d+\.\d+\.\d+(\.\d+)?$')][string]$Version = "0.1.0",
    [switch]$ExeOnly,
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$projectDirectory = Split-Path -Parent $PSScriptRoot
$batchName = (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + [Guid]::NewGuid().ToString("N").Substring(0, 8)
$batchDirectory = Join-Path $PSScriptRoot ("artifacts\" + $batchName)
$null = New-Item -ItemType Directory -Path $batchDirectory
$logFile = Join-Path $batchDirectory "build.log"
$oldPythonUtf8 = $env:PYTHONUTF8
$oldInstallerCache = $env:PYINSTALLER_CONFIG_DIR
$env:PYTHONUTF8 = "1"
$env:PYINSTALLER_CONFIG_DIR = Join-Path $PSScriptRoot "cache"

function Invoke-Native([string]$Executable, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    try {
        # Windows PowerShell把正常stderr包装为错误记录；按真实退出码判断构建。
        $ErrorActionPreference = "Continue"
        & $Executable @Arguments 2>&1 | ForEach-Object {
            $line = $_.ToString()
            Add-Content -LiteralPath $logFile -Value $line -Encoding UTF8
            Write-Host $line
        }
        $code = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $previous }
    if ($code -ne 0) { throw "构建命令失败，退出码 $code；记录保留在 $logFile" }
}

function Test-PythonExecutable([string]$Executable) {
    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        return @{ Ok = $false; ExitCode = -1; Version = ""; Base = ""; Reason = "未找到 Python 可执行文件：$Executable" }
    }
    $probe = 'import os,sys;v=sys.version_info;b=getattr(sys,''_base_executable'',sys.executable) or sys.executable;print(v[0],v[1],v[2],os.path.realpath(b),sep=''\t'')'
    $previous = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $lines = @(& $Executable -c $probe 2>&1 | ForEach-Object { $_.ToString() })
        $code = $LASTEXITCODE
    }
    catch {
        return @{ Ok = $false; ExitCode = -1; Version = ""; Base = ""; Reason = "Python 无法启动：$($_.Exception.Message)" }
    }
    finally { $ErrorActionPreference = $previous }
    $detail = (($lines | Where-Object { $_.Trim() }) -join " | ").Trim()
    if ($code -ne 0) {
        if ($detail) { Add-Content -LiteralPath $logFile -Value "[probe] $Executable -> exit $code : $detail" -Encoding UTF8 }
        $reason = "Python 无法启动，退出码 $code"
        if ($detail) { $reason = "$reason：$detail" }
        return @{ Ok = $false; ExitCode = $code; Version = ""; Base = ""; Reason = $reason }
    }
    $lastLine = ($lines | Where-Object { $_.Trim() } | Select-Object -Last 1)
    $parts = if ($lastLine) { $lastLine -split "`t", 4 } else { @() }
    if ($parts.Count -lt 4) {
        return @{ Ok = $false; ExitCode = 0; Version = ""; Base = ""; Reason = "无法识别 Python 版本输出：$detail" }
    }
    $major = 0; $minor = 0; $micro = 0
    if (-not [int]::TryParse($parts[0], [ref]$major) -or -not [int]::TryParse($parts[1], [ref]$minor) -or -not [int]::TryParse($parts[2], [ref]$micro)) {
        return @{ Ok = $false; ExitCode = 0; Version = ""; Base = ""; Reason = "无法解析 Python 版本号：$detail" }
    }
    $versionText = "$major.$minor.$micro"
    if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 11)) {
        return @{ Ok = $false; ExitCode = 0; Version = $versionText; Base = $parts[3]; Reason = "Python 版本过低（$versionText），构建要求 Python 3.11+。" }
    }
    return @{ Ok = $true; ExitCode = 0; Version = $versionText; Base = $parts[3]; Reason = "" }
}

function Find-Python {
    if ($Python) {
        if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "[1/4] 指定的 Python 不存在：$Python" }
        $resolved = (Resolve-Path -LiteralPath $Python).Path
        $check = Test-PythonExecutable $resolved
        if (-not $check.Ok) { throw "[1/4] 指定的 Python 不可用：$($check.Reason)" }
        return @{ Path = $resolved; Info = $check }
    }
    $candidates = @()
    $conda = Join-Path $env:USERPROFILE "miniconda3\python.exe"
    if (Test-Path -LiteralPath $conda -PathType Leaf) { $candidates += $conda }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command -and $command.Source -notmatch '\\WindowsApps\\') { $candidates += $command.Source }
    $errors = @()
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        $check = Test-PythonExecutable $candidate
        if ($check.Ok) { return @{ Path = $candidate; Info = $check } }
        $errors += "$candidate ($($check.Reason))"
    }
    $hint = if ($errors.Count -gt 0) { "已检查的候选均不可用：" + ($errors -join "；") + "。" } else { "" }
    throw "[1/4] 未找到可用的构建用 Python 3.11+。$hint 请使用 .\build.ps1 -Python 指定有效的 python.exe 路径。"
}

function Get-ActiveBuildEnvDirectory {
    $pointer = Join-Path $PSScriptRoot ".build-env-path.txt"
    $envsRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".build-envs")) + [IO.Path]::DirectorySeparatorChar
    if (Test-Path -LiteralPath $pointer -PathType Leaf) {
        $relative = (Get-Content -LiteralPath $pointer -Raw).Trim()
        if ($relative -and -not [IO.Path]::IsPathRooted($relative)) {
            $resolved = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot $relative))
            if ($resolved.StartsWith($envsRoot, [StringComparison]::OrdinalIgnoreCase) -and
                (Test-Path -LiteralPath $resolved -PathType Container)) {
                return $resolved
            }
        }
    }
    $defaultEnv = Join-Path $PSScriptRoot ".build-env"
    if (Test-Path -LiteralPath $defaultEnv -PathType Container) { return $defaultEnv }
    return $null
}

function Prepare-BuildPython {
    $existingEnv = Get-ActiveBuildEnvDirectory
    $existingPython = if ($existingEnv) { Join-Path $existingEnv "Scripts\python.exe" } else { "" }
    $existingCheck = if ($existingEnv) { Test-PythonExecutable $existingPython } else { $null }

    if (-not $Python) {
        if ($existingEnv) {
            if ($existingCheck.Ok) {
                Write-Host "复用已有构建环境（Python $($existingCheck.Version)）：$existingEnv"
                if (-not $SkipInstall) {
                    Invoke-Native $existingPython @("-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off",
                        "-r", (Join-Path $PSScriptRoot "requirements-build.txt"))
                }
                return $existingPython
            }
            throw "[1/4] 已有构建环境不可用（$existingEnv）：$($existingCheck.Reason)。原环境已保留；请运行 .\build.ps1 -Python `"<可用的python.exe>`" 新建独立构建环境。日志：$logFile"
        }
        if ($SkipInstall) {
            throw "[1/4] 尚未准备构建环境，不能使用 -SkipInstall；请先不带 -SkipInstall 运行一次构建。"
        }
        $selected = Find-Python
        $targetEnv = Join-Path $PSScriptRoot ".build-env"
        Write-Host "使用 Python $($selected.Info.Version) 创建构建环境：$targetEnv"
        Invoke-Native $selected.Path @("-m", "venv", $targetEnv)
        $targetPython = Join-Path $targetEnv "Scripts\python.exe"
        $verify = Test-PythonExecutable $targetPython
        if (-not $verify.Ok) { throw "[1/4] 新建构建环境校验失败：$($verify.Reason)" }
        Invoke-Native $targetPython @("-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off",
            "-r", (Join-Path $PSScriptRoot "requirements-build.txt"))
        return $targetPython
    }

    $requested = Find-Python
    if ($existingEnv -and $existingCheck.Ok -and
        ([IO.Path]::GetFullPath($existingCheck.Base) -ieq [IO.Path]::GetFullPath($requested.Info.Base))) {
        Write-Host "复用匹配的构建环境（Python $($existingCheck.Version)）：$existingEnv"
        if (-not $SkipInstall) {
            Invoke-Native $existingPython @("-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off",
                "-r", (Join-Path $PSScriptRoot "requirements-build.txt"))
        }
        return $existingPython
    }
    if ($SkipInstall) {
        throw "[1/4] 指定的 Python 需要新建独立构建环境，不能同时使用 -SkipInstall；原环境已保留，请去掉 -SkipInstall 重试。"
    }
    if ($existingEnv) {
        $relativeEnv = ".build-envs\$batchName"
        $targetEnv = Join-Path $PSScriptRoot $relativeEnv
        Write-Host "保留原构建环境（$existingEnv），使用 Python $($requested.Info.Version) 新建隔离环境：$targetEnv"
    }
    else {
        $relativeEnv = ""
        $targetEnv = Join-Path $PSScriptRoot ".build-env"
        Write-Host "使用 Python $($requested.Info.Version) 创建构建环境：$targetEnv"
    }
    Invoke-Native $requested.Path @("-m", "venv", $targetEnv)
    $targetPython = Join-Path $targetEnv "Scripts\python.exe"
    $verify = Test-PythonExecutable $targetPython
    if (-not $verify.Ok) { throw "[1/4] 新建构建环境校验失败：$($verify.Reason)" }
    Invoke-Native $targetPython @("-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off",
        "-r", (Join-Path $PSScriptRoot "requirements-build.txt"))
    # 依赖安装完成后才切换环境指针；失败时原环境与旧指针保持不变。
    if ($relativeEnv) {
        [IO.File]::WriteAllText((Join-Path $PSScriptRoot ".build-env-path.txt"), $relativeEnv, (New-Object Text.UTF8Encoding($false)))
    }
    return $targetPython
}

function Find-Inno {
    if ($ISCC) {
        if (-not (Test-Path -LiteralPath $ISCC -PathType Leaf)) { throw "指定的ISCC不存在：$ISCC" }
        return (Resolve-Path -LiteralPath $ISCC).Path
    }
    $pointer = Join-Path $PSScriptRoot "toolchain\compiler-path.txt"
    if (Test-Path -LiteralPath $pointer -PathType Leaf) {
        $candidate = (Get-Content -LiteralPath $pointer -Raw).Trim()
        $toolchainRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "toolchain")) + [IO.Path]::DirectorySeparatorChar
        if ([IO.Path]::GetFullPath($candidate).StartsWith($toolchainRoot, [StringComparison]::OrdinalIgnoreCase) -and
            (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    }
    $command = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    foreach ($programDirectory in @(${env:ProgramFiles(x86)}, $env:ProgramFiles)) {
        if (-not $programDirectory) { continue }
        foreach ($edition in @("Inno Setup 7", "Inno Setup 6")) {
            $candidate = Join-Path $programDirectory ($edition + "\ISCC.exe")
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        }
    }
    if ($SkipInstall) { throw "未找到Inno Setup，请指定-ISCC；只生成EXE可用-ExeOnly。" }
    Write-Host "准备官方Inno Setup便携编译器；不登记快捷方式、文件关联或卸载项。"
    $compilerDirectory = Join-Path $PSScriptRoot ("toolchain\inno-6.7.3-" + $batchName)
    $null = New-Item -ItemType Directory -Path $compilerDirectory
    $download = Join-Path $batchDirectory "innosetup-6.7.3.exe"
    Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/jrsoftware/issrc/releases/download/is-6_7_3/innosetup-6.7.3.exe" -OutFile $download
    $signature = Get-AuthenticodeSignature -LiteralPath $download
    if ($signature.Status -ne "Valid" -or $signature.SignerCertificate.Subject -notmatch 'Pyrsys B\.V\.') {
        throw "下载的Inno Setup签名无法确认，未执行；文件保留：$download"
    }
    # 每次准备都使用新目录，避免编译器安装程序清理任何已有文件。
    $installArguments = @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/PORTABLE=1", "/CURRENTUSER", "/NOICONS",
        ('/DIR="{0}"' -f $compilerDirectory), ('/LOG="{0}"' -f (Join-Path $batchDirectory "compiler-setup.log")))
    $process = Start-Process -FilePath $download -ArgumentList $installArguments -WindowStyle Hidden -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "准备Inno编译器失败，退出码 $($process.ExitCode)，目录和日志保留。" }
    $candidate = Join-Path $compilerDirectory "ISCC.exe"
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { throw "Inno编译器没有生成：$candidate" }
    [IO.File]::WriteAllText($pointer, $candidate, (New-Object Text.UTF8Encoding($false)))
    return $candidate
}

try {
    Write-Host "[1/4] 准备独立构建环境"
    $buildPython = Prepare-BuildPython
    Write-Host "[2/4] 打包GUI和后台执行程序"
    Invoke-Native $buildPython @("-m", "PyInstaller", "--noconfirm", "--distpath", (Join-Path $batchDirectory "dist"),
        "--workpath", (Join-Path $batchDirectory "work"), (Join-Path $PSScriptRoot "desktop.spec"))
    $bundleDirectory = Join-Path $batchDirectory "dist\DesktopHarness"
    foreach ($name in @("DesktopHarness.exe", "DesktopHarnessWorker.exe")) {
        if (-not (Test-Path -LiteralPath (Join-Path $bundleDirectory $name) -PathType Leaf)) { throw "构建缺少$name。" }
    }
    # 随包提供独立扩展，不把RAG编进Harness工具登记表或复制个人数据。
    $ragSource = Join-Path $projectDirectory "desktop-extensions\rag"
    $extensionPackages = Join-Path $bundleDirectory "extension-packages"
    $null = New-Item -ItemType Directory -Path $extensionPackages
    Copy-Item -LiteralPath $ragSource -Destination (Join-Path $extensionPackages "rag") -Recurse
    Copy-Item -LiteralPath (Join-Path $projectDirectory "desktop-extensions\install-rag.ps1") -Destination $extensionPackages
    Write-Host "[3/4] 生成原项目启动器"
    $compiler = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
        $compiler = Join-Path $env:WINDIR "Microsoft.NET\Framework\v4.0.30319\csc.exe"
    }
    if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) { throw "Windows缺少启动器编译工具；完整EXE目录已生成。" }
    $launcher = Join-Path $batchDirectory "SourceLauncher.exe"
    Invoke-Native $compiler @("/nologo", "/target:winexe", "/codepage:65001", "/reference:System.Windows.Forms.dll",
        ("/out:" + $launcher), (Join-Path $PSScriptRoot "source_launcher.cs"))
    $rootLauncher = Join-Path $projectDirectory "DesktopHarness.exe"
    if (-not (Test-Path -LiteralPath $rootLauncher)) {
        $source = [IO.File]::OpenRead($launcher)
        try {
            $destination = [IO.File]::Open($rootLauncher, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
            try { $source.CopyTo($destination) } finally { $destination.Dispose() }
        }
        finally { $source.Dispose() }
    }
    else { Write-Host "原项目的DesktopHarness.exe已存在，保留原文件。" }
    $relativeExecutable = "artifacts\$batchName\dist\DesktopHarness\DesktopHarness.exe"
    if (-not $ExeOnly) {
        Write-Host "[4/4] 生成安装包"
        $installerCompiler = Find-Inno
        Invoke-Native $installerCompiler @(("/DAppVersion=" + $Version), ("/DBundleDir=" + $bundleDirectory),
            ("/DInstallerDir=" + (Join-Path $batchDirectory "installer")), (Join-Path $PSScriptRoot "installer.iss"))
        $setup = Join-Path $batchDirectory ("installer\DesktopHarness-Setup-" + $Version + ".exe")
        if (-not (Test-Path -LiteralPath $setup -PathType Leaf)) { throw "安装包未生成。" }
        Write-Host "安装包：$setup"
    }
    else { Write-Host "[4/4] 已按-ExeOnly保留EXE目录。" }
    # 全部目标产物完成后才发布启动指针；失败批次不影响现有可用版本。
    [IO.File]::WriteAllText((Join-Path $PSScriptRoot "current-build.txt"), $relativeExecutable, (New-Object Text.UTF8Encoding($false)))
    Write-Host "原配置启动入口：$rootLauncher"
    Write-Host "独立程序目录：$bundleDirectory"
    Write-Host "完成；没有运行GUI、安装本应用或修改desktop/local。"
}
catch {
    Add-Content -LiteralPath $logFile -Value $_.Exception.Message -Encoding UTF8
    Write-Host $_.Exception.Message -ForegroundColor Red
    Write-Host "已有产物与日志保留：$batchDirectory"
    exit 1
}
finally {
    [Environment]::SetEnvironmentVariable("PYTHONUTF8", $oldPythonUtf8, "Process")
    [Environment]::SetEnvironmentVariable("PYINSTALLER_CONFIG_DIR", $oldInstallerCache, "Process")
}
