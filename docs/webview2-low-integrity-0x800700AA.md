# 沙箱打包后桌面仪表无法启动（WebView2 `0x800700AA` / 低完整性标签问题复盘）

**记录日期**：2026-12-15  
**适用范围**：`E:\AI\桌面仪表` 在 DSH / Codex 等低完整性沙箱环境中编译、打包后，本地 `widget-host.exe` 或便携版 `DesktopHUD-Portable.exe` 无法启动的故障排查与修复。

---

## 一、问题现象

经过低完整性沙箱环境编译或打包后，启动桌面仪表会出现以下症状：

1. **工作区 `widget-host.exe` 启动无界面**：`widget-host.log` 中连续记录如下错误：
   - `WebView2 Controller 创建失败 hr=0x800700AA`
   - 若通过环境变量 `WEBVIEW2_USER_DATA_FOLDER` 指向 `%TEMP%` 等中完整性路径，则直接报错：
     `InitWebView2 异常：对路径“...”的访问被拒绝。`
2. **便携版 `dist\DesktopHUD-Portable.exe` 行为异常**：
   - 无法写入默认安装目录 `%LOCALAPPDATA%\DesktopHUD\app`，被迫降级解压到当前目录旁的 `dist\DesktopHUD-app`。
   - 降级目录中解压出的 `widget-host.exe` 同样在 `widget-host.log` 报 `WebView2 Controller 创建失败 hr=0x800700AA`。
3. **极易误判的假象**：
   - 仅看 `hr=0x800700AA`（`ERROR_BUSY`），很容易误以为是「`msedgewebview2.exe` 残留进程锁死了 WebView2 用户数据目录」或「数据目录损坏」。
   - 更具迷惑性的是：此前解压在 `%LOCALAPPDATA%\DesktopHUD\app\widget-host.exe` 下的旧副本（或独立路径副本）**却能正常启动**，因为 `%LOCALAPPDATA%\DesktopHUD\app` 目录本身不带低完整性标签。

---

## 二、根本原因

1. **工作区目录带有低完整性继承标签**  
   为允许低完整性沙箱工具读写工作区，`E:\AI\桌面仪表` 目录本身被挂上了 NTFS 强制完整性标签：
   ```text
   Mandatory Label\Low Mandatory Level:(OI)(CI)(NW)
   ```
   其中 `(OI)(CI)` 表示该目录下新创建或覆盖生成的子目录与文件都会自动继承 `Low Mandatory Level`。

2. **打包 / 编译产物继承了 `Low Mandatory Level`**  
   在沙箱打包或覆盖编译后，新生成的下列可执行文件会继承该标签：
   - `widget-host.exe`
   - `dist\DesktopHUD-Portable.exe`
   - `.build\dist\server\server.exe`
   - `sensors\sensor-probe.exe`
   - `.build\venv\Scripts\*.exe`（如 `python.exe`、`pythonw.exe`、`pip.exe`、`pyinstaller.exe`）

3. **Windows 强制完整性控制（MIC）降权阻断写入**  
   Windows 会根据可执行文件自身的完整性标签，把带有 `Low Mandatory Level` 的 `.exe` 放到**低完整性（Low Integrity）**级别运行。受 MIC 策略限制，低完整性进程**不能写入**处于中完整性（Medium）的 `%LOCALAPPDATA%` 和 `%TEMP%`：
   - `widget-host.exe` 无法正常读写并锁定 `%LOCALAPPDATA%\DesktopDashboard\WebView2`，导致 WebView2 报错 `hr=0x800700AA`；
   - `DesktopHUD-Portable.exe` 探测 `%LOCALAPPDATA%\DesktopHUD\app` 可写性失败，转而降级写入 `dist\DesktopHUD-app`；
   - 而工作区本地的 `.wv2-test` 等同级目录之所以能建出，正是因为工作区本身被标成了 `Low Mandatory Level`。

---

## 三、快速诊断

在 PowerShell 或 CMD 中检查工作区可执行文件的完整性标签：

```powershell
icacls "E:\AI\桌面仪表\widget-host.exe"
icacls "E:\AI\桌面仪表\dist\DesktopHUD-Portable.exe"
icacls "E:\AI\桌面仪表\sensors\sensor-probe.exe"
```

如果输出中出现：

```text
Mandatory Label\Low Mandatory Level:(I)(NW)
```

即可确认命中本问题（正常运行的程序应为 `Mandatory Label\Medium Mandatory Level:(NW)`）。

---

## 四、修复方法

> **注意**：提权修改 NTFS 完整性标签（从 `Low` 恢复为 `Medium`）**必须在普通的 Medium 完整性终端中执行**；在低完整性沙箱内执行 `icacls /setintegritylevel Medium` 不会生效或会被拒绝。

在普通 PowerShell 终端中执行：

```powershell
icacls "E:\AI\桌面仪表\widget-host.exe" /setintegritylevel Medium
icacls "E:\AI\桌面仪表\dist\DesktopHUD-Portable.exe" /setintegritylevel Medium
icacls "E:\AI\桌面仪表\sensors\sensor-probe.exe" /setintegritylevel Medium
icacls "E:\AI\桌面仪表\.build\dist\server\server.exe" /setintegritylevel Medium

Get-ChildItem "E:\AI\桌面仪表\.build\venv\Scripts" -Filter *.exe -File | ForEach-Object {
    icacls $_.FullName /setintegritylevel Medium
}
```

若之前便携版已经降级生成过 `dist\DesktopHUD-app`，建议删除该残留目录后再运行 `dist\DesktopHUD-Portable.exe`。

### 为什么不直接删除 `E:\AI\桌面仪表` 目录的 `Low Mandatory Level`？

- `E:\AI\桌面仪表` 目录上的 `Low Mandatory Level:(OI)(CI)(NW)` 是沙箱环境正常工作的前置标签（父目录 `E:\AI` 并无此标签）。
- 如果强行移除目录本身的标签，后续在沙箱模式中运行 DSH / Codex 等工具时可能会失去工作区写入权限，或在下一次沙箱启动时被自动重新刷回。
- **保留目录标签不变、仅对生成的可执行文件显式重置为 `Medium`**，可以兼顾沙箱可写性与宿主正常权限。

---

## 五、已落地的长期防护

已在构建脚本中加入自动重置完整性标签的逻辑：

1. **`tools/build-portable.ps1`**：
   - 新增辅助函数 `Ensure-MediumIntegrity`，调用 `icacls <file> /setintegritylevel Medium`，并在仍检测到 `Low Mandatory Level` 时打印明确告警与修复命令。
   - 自动保护以下文件：
     - `.build\venv\Scripts\python.exe` 与 `pythonw.exe`
     - `.build\dist\server\server.exe`
     - `sensors\sensor-probe.exe`
     - `widget-host.exe`
     - `dist\DesktopHUD-Portable.exe`
2. **`compile.bat`**：
   - 编译 `widget-host.exe` 成功后自动执行 `icacls widget-host.exe /setintegritylevel Medium >nul 2>nul`。

---

## 六、下次复发速查清单（3 步）

1. **查标签**：`icacls "E:\AI\桌面仪表\widget-host.exe"`，确认是否出现 `Low Mandatory Level`。
2. **重置为 Medium**：在普通终端运行第四节的 `icacls ... /setintegritylevel Medium` 命令（如果是在沙箱中刚打包完，重点重置 `widget-host.exe` 和 `dist\DesktopHUD-Portable.exe`）。
3. **验证日志**：启动 `widget-host.exe`，确认 `widget-host.log` 最新行出现 `WebView2 导航：http://127.0.0.1:8765/...` 且不再出现 `hr=0x800700AA`。
