# Liorium 常驻 PowerShell 会话代理（由 ShellSessionRunner 启动）。
#
# 命令从回环 TCP 读取（不是 stdin），因此进程 stdin 可以恒为 NUL：
# 用户命令里的 `python -c "input()"` 会立即 EOF，而不会吃掉后续命令。
# 命令在同一个 runspace 里用 Invoke-Expression 执行，变量 / 函数 / cwd 保留。

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding

$port = [int]$env:LIORIUM_SHELL_PORT
$token = [string]$env:LIORIUM_SHELL_TOKEN
$client = [System.Net.Sockets.TcpClient]::new("127.0.0.1", $port)
$stream = $client.GetStream()
$reader = [System.IO.StreamReader]::new($stream, [System.Text.Encoding]::UTF8)
$writer = [System.IO.StreamWriter]::new($stream, [System.Text.UTF8Encoding]::new($false))
$writer.AutoFlush = $true

$writer.WriteLine((ConvertTo-Json @{ type = "hello"; token = $token } -Compress))
$writer.WriteLine((ConvertTo-Json @{ type = "ready" } -Compress))

while ($true) {
    $line = $reader.ReadLine()
    if ($null -eq $line) { break }
    try {
        $frame = $line | ConvertFrom-Json
    } catch {
        continue
    }
    if ($frame.type -eq "exit") { break }
    if ($frame.type -ne "cell") { continue }

    $cellToken = [string]$frame.token
    $cwd = [string]$frame.cwd
    if ($cwd) { Set-Location -LiteralPath $cwd }
    $global:LASTEXITCODE = 0
    $ok = $true
    try {
        Invoke-Expression ([string]$frame.code)
        $ok = $?
    } catch {
        Write-Error $_
        $ok = $false
    }
    if ($LASTEXITCODE -ne 0) {
        $rc = $LASTEXITCODE
    } elseif ($ok) {
        $rc = 0
    } else {
        $rc = 1
    }
    [Console]::Out.WriteLine("$cellToken $rc")
    [Console]::Error.WriteLine("$cellToken $rc")
}

$writer.WriteLine((ConvertTo-Json @{ type = "bye" } -Compress))
$client.Close()
