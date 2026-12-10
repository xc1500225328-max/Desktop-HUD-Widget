# 第三方组件与许可声明

本项目（Desktop-HUD-Widget）以 **MIT** 许可发布，见 [LICENSE](LICENSE)。

仓库中随源码/可执行文件一并分发的第三方组件如下，它们各自保留原许可，不受本项目 MIT 许可覆盖。

---

## 一、Python 运行时依赖

| 组件 | 许可 | 用途 | 来源 |
|---|---|---|---|
| [psutil](https://github.com/giampaolo/psutil) | BSD-3-Clause | CPU / 内存 / 进程 / 网络采集 | PyPI |

便携版（`DesktopHUD-Portable.exe`）内嵌 Python 解释器，其许可为 [Python Software Foundation License](https://docs.python.org/3/license.html)。

---

## 二、硬件传感器（`sensors/`）

`sensors/` 下的托管 DLL 来自 [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) 及其配套库，用于读取温度 / 风扇 / 功耗 / 磁盘 / 内存 SPD 等硬件数据。**除 HidSharp 外均为 MPL-2.0。**

| 文件 | 组件 | 许可 | 版权 |
|---|---|---|---|
| `LibreHardwareMonitorLib.dll` | [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) | MPL-2.0 | LibreHardwareMonitor |
| `BlackSharp.Core.dll` | [BlackSharp](https://github.com/Blacktempel/BlackSharp) | MPL-2.0 | Florian K. |
| `DiskInfoToolkit.dll` | [DiskInfoToolkit](https://github.com/Blacktempel/DiskInfoToolkit) | MPL-2.0 | Florian K. |
| `RAMSPDToolkit-NDD.dll` | [RAMSPDToolkit](https://github.com/Blacktempel/RAMSPDToolkit) | MPL-2.0 | Florian K. |
| `HidSharp.dll` | [HIDSharp](https://github.com/SeekHisKingdom/HIDSharp) | **Apache-2.0** | James F. Bellinger |

> **MPL-2.0 合规说明**：以上 MPL-2.0 组件以**未修改的二进制形式**随本项目分发，其完整对应源码可从上方各项目的官方仓库获取。MPL-2.0 属文件级弱著佐权，仅约束这些组件自身文件的修改与分发，不影响本项目自有代码的 MIT 授权。

### Microsoft .NET 程序集

以下为 Microsoft 提供的 .NET / 扩展程序集，随 `sensors/` 一同分发，遵循其各自的 MIT 或 .NET 库许可：

- `Microsoft.Bcl.HashCode.dll`
- `System.Buffers.dll`
- `System.CodeDom.dll`
- `System.Collections.Immutable.dll`
- `System.Memory.dll`
- `System.Numerics.Vectors.dll`
- `System.Runtime.CompilerServices.Unsafe.dll`
- `System.Security.AccessControl.dll`
- `System.Security.Principal.Windows.dll`
- `System.Threading.AccessControl.dll`
- `System.Threading.Tasks.Extensions.dll`
- `WebView2Loader.dll` — [Microsoft Edge WebView2](https://learn.microsoft.com/microsoft-edge/webview2/) 加载器

### 传感器内核驱动

`sensors/` 的硬件读取依赖 [PawnIO](https://pawnio.eu/) 内核驱动（由 LibreHardwareMonitor 调用）。PawnIO 不随本仓库分发，由用户按 `sensors/install-sensor-task.ps1` 自行安装，须遵守其自身许可。**该功能需要管理员权限。**

---

## 三、图标与素材

| 资源 | 许可 | 来源 |
|---|---|---|
| `icons/` 下 AI 客户端图标 | MIT | [LobeHub Lobe Icons](https://github.com/lobehub/lobe-icons)，副本见 [`icons/LobeIcons-LICENSE.txt`](icons/LobeIcons-LICENSE.txt) |
| `avatars/` 下客户端头像 | 各自商标归原厂所有 | 仅作客户端识别用途 |
| `sounds/` 下提示语音频 | 随本项目 MIT | — |

> 各 AI 客户端（Claude、Codex、DeepSeek、豆包、Kimi、Qwen 等）的图标与名称是其各自所有者的商标，本项目仅将其用于标识对应客户端，不表示任何隶属或背书关系。

---

## 四、运行时依赖（不随仓库分发）

| 组件 | 用途 | 说明 |
|---|---|---|
| [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/) | 桌面小组件渲染 | Windows 11 已内置；Windows 10 需单独安装 |
| [.NET Framework 4.x](https://dotnet.microsoft.com/download/dotnet-framework) | 编译 `widget-host.exe` / `sensor-probe.exe` | Windows 10/11 已内置 |

---

## 五、再分发提示

若你要再分发本项目的便携版或二进制文件，请保留本文件与 `LICENSE`，并确保 MPL-2.0 组件未被修改；如修改了上述 MPL-2.0 组件，须按 MPL-2.0 第 3 条公开其源码。
