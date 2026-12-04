# Windows PowerShell 启动慢：诊断、5.1 逻辑退役与 pwsh 7 profile 提速

> 2026-12-04 在 Windows 11 26H2（build 26300）实机全链路验证。

## 概述

新开 powershell 窗口卡几十秒。最终方案：**IFEO Debugger 把 `powershell.exe` 全部重定向到 pwsh 7**（5.1 逻辑退役，可一键回退），再把 pwsh 7 profile 从 1032ms 压到 ~300ms。核心方法论：用 **CPU:墙钟比** 区分「计算慢」与「等待型阻塞」，用 **最小 N 次 + 症状消息计数** 对抗高噪声计时。

## 环境前提

- OS：Windows 11（26H2 实测；`powershell.exe` 5.1 + `pwsh.exe` 7 并存）
- 工具：Git Bash 或任意 shell；`sudo`（Windows 内置提权，每次触发 UAC）
- 可选：VS Enterprise 的 `cl.exe`（原生 shim 需要）、.NET Framework `csc.exe`

## 操作步骤

### 1. 先量，别猜

```bash
# 无 profile / 带 profile 各跑几次
for i in 1 2 3; do s=$(date +%s%N); powershell.exe -NoProfile -NoLogo -Command "exit" >/dev/null 2>&1; e=$(date +%s%N); echo "$(( (e-s)/1000000 )) ms"; done
# 对照：pwsh 7 / cmd / 裸 .NET 程序
```

判据：
- `powershell.exe -NoProfile` 也慢 → 与 profile 无关，找 CLR/系统层。
- 慢的时候进程内读 `[math]::Round((Get-Process -Id $pid).CPU,2)` 与墙钟对比：**CPU 远小于墙钟 = 等待型阻塞**（网络/校验/锁），不是 JIT。
- `pwsh 7` 快而 `powershell 5.1` 慢 → 病灶在 .NET Framework/5.1 一侧，直接换 7 即可根治体感。

### 2. 决定：逻辑退役而不是物理删除

微软 2026-11-17 KB5137172：5.1 已弃用，26H2 是最后一个默认内置版，当前 build **没有官方卸载通道**。物理删系统文件会被 Windows Resource Protection/Windows Update 修回或损坏系统。

逻辑退役 = IFEO 重定向，任何入口（Win+X、cmd 手敲、计划任务、安装包）调 `powershell.exe` 都跑 pwsh 7；删一个注册表值即可回退。

### 3. IFEO 重定向（需要管理员，UAC 一次）

`C:\Program Files\pwshshim\pwshshim.exe` 是转发器（原生 C，见下），`.reg` 文件必须是 **UTF-16LE + BOM + CRLF**，否则 `reg import` 静默失败：

```bash
# 先生成 UTF-16LE 的 .reg（python）
python - <<'PY'
content = '''Windows Registry Editor Version 5.00

[HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Image File Execution Options\\powershell.exe]
"Debugger"="C:\\\\Program Files\\\\pwshshim\\\\pwshshim.exe"

[HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Image File Execution Options\\powershell_ise.exe]
"Debugger"="C:\\\\Program Files\\\\pwshshim\\\\pwshshim.exe"
'''
open(r'C:\Users\<u>\AppData\Local\Temp\ifeo.reg', 'wb').write(b'\xff\xfe' + content.replace('\n','\r\n').encode('utf-16-le'))
PY
sudo reg import "C:\Users\<u>\AppData\Local\Temp\ifeo.reg"
reg query "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\powershell.exe" /v Debugger
```

预期输出：`Debugger  REG_SZ  C:\Program Files\pwshshim\pwshshim.exe`

回退：

```bash
sudo reg delete "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\powershell.exe" /v Debugger /f
sudo reg delete "HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\powershell_ise.exe" /v Debugger /f
```

### 4. 转发器 shim：原生 C 而不是 .NET

IFEO Debugger 收到 `shim.exe <原powershell路径> <原参数...>`。用 .NET Framework 写 shim 有隐患：一旦 .NET FX 冷启动阻塞复发，修复从内部失效。用 80 行 C：

```c
// 核心：剥前两个 token，剥 "-Version N[.N]" 对，CreateProcessW 转发，等待并透传退出码
const wchar_t *raw = GetCommandLineW();
const wchar_t *afterShim = SkipToken(raw);        // 去掉 shim 自身
const wchar_t *finalArgs = SkipToken(afterShim); // 去掉原 powershell token
StripVersion(finalArgs, stripped, N);
swprintf(cmd, need, L"\"%s\" %s", L"C:\\Program Files\\PowerShell\\7\\pwsh.exe", stripped);
CreateProcessW(NULL, cmd, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi);
WaitForSingleObject(pi.hProcess, INFINITE);
GetExitCodeProcess(pi.hProcess, &code);
return (int)code;
```

编译（无 vcvars 时手动给 INCLUDE/LIB）：

```bash
cl.exe /nologo /O2 /W3 /Fe:pwshshim_native.exe pwshshim.c
```

`-Version` 必须剥：系统脚本常带 `-Version 2.0`，pwsh 7 不认，会直接打 usage 退出。

### 5. pwsh 7 profile 提速（1032ms → ~300ms）

先在**真实 profile 上下文**插桩（把计时版装成真 profile 跑一次再恢复），不要在 `-File` 里手动 dot-source 同一内容：后者实测低估 5–10 倍。

实测元凶与改法：

| 元凶（实测） | 改法 |
|---|---|
| `Get-Command -Name ... -CommandType Cmdlet` 每次 200–600ms（任何形态都枚举全 PATH/全模块），11 个账户名最坏 ≈5s | 已知命名空间用 `Test-Path Function:\global:` / `Alias:\`（0–1ms）；cmdlet 冲突用**烘焙静态名单 + HashSet**（cmdlet 集编译期固定：`Get-Command -CommandType Cmdlet` 导出 956 个名字） |
| 注册循环为拿账户名做完整 JSON 解析 + JWT 解码 | 账户名直接从文件名取（`auth_xxx.json` → `auth_xxx`），需要完整记录的场景再按需解析 |
| `$null -ne $false` 在 PowerShell 恒为真 → 新命令被误判「冲突」拒绝注册 | 改用 `-eq $true` |

验证口径（噪声大的机器上不要用单次计时）：

```bash
# 1) 症状消息计数：交互窗��出现「加载个人和系统配置文件耗时」的次数
cnt=0; for i in $(seq 1 10); do out=$(printf 'exit\n' | pwsh.exe -NoLogo 2>&1 | grep -cE "耗时|took"); cnt=$((cnt+out)); done; echo "$cnt / 10"
# 2) N 次取最小/中位
```

期望：`0 / 10`（改前必现 1032ms）。

## 验证方法

```bash
# 重定向身份
powershell.exe -NoProfile -Command '"{0}/{1}" -f $PSVersionTable.PSVersion, $PSVersionTable.PSEdition'   # 7.6.10/Core
powershell_ise.exe -NoProfile -Command '$PSVersionTable.PSVersion'                                        # 7.6.10
# 兼容性：-Version 剥离 / -File 空格路径 / 退出码
powershell.exe -Version 5.1 -NoProfile -Command 'Write-Host ok'
powershell.exe -NoProfile -File "C:\path with space\t.ps1"
powershell.exe -NoProfile -Command "exit 23"; echo $?   # 23
# profile 功能不退化：自定义命令应存在
powershell.exe -NoLogo -Command "[bool](Get-Command cx-2244)"
```

## 已知坑

- **`Get-Command` 是 profile 毒药**：任何形态（含 `-CommandType Cmdlet`）都触发全 PATH/全模块枚举，50–600ms/次；`Test-Path Function:\` 只要 0–1ms。
- **PowerShell 布尔坑**：`Test-Path` 返回布尔，`$null -ne $false` 恒为真；冲突判断写 `-eq $true`。
- **测量上下文差异**：`pwsh -NoProfile -File prof.ps1`（手动 dot-source）与真实 profile 自动加载同一内容可差 5–10 倍；必须在真实上下文插桩。
- **高噪声计时**：同一命令可 500ms–3.6s；用 N 次取最小 + 症状消息出现次数，不要单次计时下结论。
- **`reg import` 要 UTF-16LE+BOM+CRLF**，否则静默失败；`reg add` 经 `cmd /c` 多层引号容易丢参数，用 .reg 文件更稳。
- **`sudo` 输出不进管道**：Windows sudo 在新窗口跑目标进程，stdout 拿不到；把日志写文件再读。
- **Bash heredoc 里写 PowerShell**：`$` 会被 bash 插值吃掉（`$script:x` 变空），把脚本写成文件再跑。
- **shim 必须剥 `-Version`**：pwsh 7 无此参数，收到会打 usage 直接退出。
- **不要物理删 5.1**：WRP/Windows Update 会修回或损坏系统；IFEO 重定向可完整回退。
