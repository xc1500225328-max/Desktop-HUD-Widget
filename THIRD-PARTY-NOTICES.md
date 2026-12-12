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
| `avatars/` 下角色立绘（`claude.webp`、`codex.webp`、`deepseek.webp`、`doubao.jpg`、`kimi.webp`、`qwen.webp`、`portrait_*.webp` 等） | **非 MIT，版权归原作者** | [蓝色大肥鱼](https://xn--pssy23gqgbz2d718b.com/characters)，详见下方专节 |
| `sounds/` 下提示语音频 | 随本项目 MIT | — |

> 各 AI 客户端（Claude、Codex、DeepSeek、豆包、Kimi、Qwen 等）的图标与名称是其各自所有者的商标，本项目仅将其用于标识对应客户端，不表示任何隶属或背书关系。

### 角色立绘（`avatars/` 下各角色图）

**这一类文件不在本项目 MIT 许可范围内。** 本项目顶层 `LICENSE`（MIT）仅覆盖代码；图片著作权始终归原作者所有，不因收录或再分发而改变。

受影响的文件包括但不限于：`portrait_claude.webp`、`portrait_codex.webp`、`portrait_deepseek.webp`、`portrait_doubao.webp`、`portrait_kimi.webp`、`portrait_qwen.webp`、`portrait_zcode.webp`、`portrait_opencode.webp`、`portrait_workbuddy.webp`，以及更早收录的 `claude.webp`、`codex.webp`、`deepseek.webp`、`doubao.jpg`、`kimi.webp`、`qwen.webp`（部分经裁边与重新编码，与原始文件哈希不同但为同一作品）。

**来源**：[蓝色大肥鱼](https://xn--pssy23gqgbz2d718b.com/characters)（`xn--pssy23gqgbz2d718b.com`）—— 一个**非官方**同人整理项目，与 DeepSeek 及各 AI 产品厂商无任何官方关联。角色原案设计署名 **上善无形**、二次设计 **ZipZipPipe**。

**授权状态**：均属该站标注的「授权状态不明」。该站明确声明：

> 图片版权归原作者所有。可下载不代表可以任意转载、改编或商用，请以每张作品详情页的来源与授权为准；授权不明时，先联系权利人取得许可。

> 投稿或被收录的表情包不会因为进了本站仓库就自动获得 MIT 授权——图片的著作权始终归原作者所有。

**因此**：本仓库收录这些图片**仅为个人自用的桌面主题素材**，不主张任何权利，不授予任何再分发许可，也**不得商用**。

**如你是原作者**，需要补署名、修改来源或要求下架：请用该站的[署名与删除申请](https://github.com/lmy414/ai-girl-stickers/issues/new?template=takedown-request.yml)表单，或直接在本仓库开 Issue，我会立即移除对应文件。

**想自行取得授权**：打开对应角色页，通过原作者公开主页或原始发布页联系，说明作品链接、用途及是否商用。该站无法代未知权利人授权。

**本仓库不含的立绘**：`antigravity`、`codebuddy`、`cursor`、`trae`、`custom` 等无同名角色的条目使用早期原图或首字母徽标，未取自上述站点。

> 附：`tools/fetch-portraits.ps1` 仅是一个便捷下载脚本，运行它即表示你已知悉并同意自行承担上述授权风险。

---

## 四、运行时依赖（不随仓库分发）

| 组件 | 用途 | 说明 |
|---|---|---|
| [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/) | 桌面小组件渲染 | Windows 11 已内置；Windows 10 需单独安装 |
| [.NET Framework 4.x](https://dotnet.microsoft.com/download/dotnet-framework) | 编译 `widget-host.exe` / `sensor-probe.exe` | Windows 10/11 已内置 |

---

## 五、再分发提示

若你要再分发本项目的便携版或二进制文件，请保留本文件与 `LICENSE`，并确保 MPL-2.0 组件未被修改；如修改了上述 MPL-2.0 组件，须按 MPL-2.0 第 3 条公开其源码。
