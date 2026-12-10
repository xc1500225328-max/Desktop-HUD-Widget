/*
 * 桌面仪表 · 便携版单文件启动器
 * ============================================================
 * 把「整个运行目录」以 ZIP 载荷附加在本 EXE 尾部，首次运行时自动解压到
 * %LOCALAPPDATA%\DesktopHUD\app\，随后拉起 widget-host.exe。
 *
 * 为什么不用单文件虚拟文件系统：
 *   widget-host.exe 要按 BaseDirectory 找 WebView2Loader.dll / server.exe /
 *   *.html / icons / sounds，Python 冻结包也必须是真实目录。真实解压是唯一
 *   既稳又快的做法，且解压后再次启动直接命中缓存，无额外开销。
 *
 * 载荷布局（文件末尾 16 字节为尾部标记）：
 *   [ 启动器 EXE ][ ZIP 载荷 ][ "DDSFX001" 8B ][ 载荷长度 Int64 8B ]
 *
 * 编译：
 *   csc /nologo /optimize+ /target:winexe /platform:x64 ^
 *       /win32icon:icons\app.ico ^
 *       /out:portable-stub.exe ^
 *       /r:System.dll /r:System.Windows.Forms.dll /r:System.IO.Compression.dll ^
 *       /r:System.IO.Compression.FileSystem.dll portable-launcher.cs
 */

using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Windows.Forms;

internal static class PortableLauncher
{
    /// <summary>载荷尾标，顺序不可改。</summary>
    private static readonly byte[] Magic = Encoding.ASCII.GetBytes("DDSFX001");

    private const int TrailerSize = 16;   // magic(8) + length(8)
    private const string AppFolder = "DesktopHUD";
    private const string MarkerName = ".payload-version";
    private const string HostExe = "widget-host.exe";

    [STAThread]
    private static int Main(string[] args)
    {
        bool interactive = !HasFlag(args, "--extract-only");
        try
        {
            return Run(args);
        }
        catch (Exception ex)
        {
            Fail("启动失败：\r\n\r\n" + ex.Message, ex, interactive);
            return 1;
        }
    }

    private static int Run(string[] args)
    {
        bool quiet = HasFlag(args, "--extract-only");
        string self = SelfPath();

        // 安装目录按「可写」择优：部分机器上安全软件会拒绝子进程写入
        // %LOCALAPPDATA% 下的新目录，这里逐个试，绝不把用户堵在报错框上。
        string appDir = ResolveInstallDir(self);
        if (appDir == null)
        {
            Fail("找不到可写的安装目录。\r\n\r\n已尝试 %LOCALAPPDATA%、EXE 所在目录与系统临时目录。",
                 null, !quiet);
            return 5;
        }
        string hostExe = Path.Combine(appDir, HostExe);

        // --where：只打印安装位置，便于排查与「打开程序目录」对齐
        if (HasFlag(args, "--where"))
        {
            Log("安装位置：" + appDir);
            if (!quiet)
                MessageBox.Show(appDir, "桌面仪表 · 安装位置", MessageBoxButtons.OK, MessageBoxIcon.Information);
            return 0;
        }

        long payloadLength;
        long payloadStart;
        if (!LocatePayload(self, out payloadStart, out payloadLength))
        {
            Fail("本程序不是完整分发包（缺少内置载荷）。\r\n\r\n" +
                 "请从 GitHub Releases 重新下载 DesktopHUD-Portable.exe。", null, !quiet);
            return 2;
        }

        string version = PayloadVersion(self, payloadStart, payloadLength);
        Log("启动器：安装目录=" + appDir + " 载荷版本=" + version);
        bool needExtract = !IsUpToDate(appDir, version);

        // --extract-only：解压完即退出，用于预置安装或在无 GUI 环境验证
        if (quiet)
        {
            if (needExtract) Extract(self, payloadStart, payloadLength, appDir, version);
            Log("解压完成：" + appDir);
            return 0;
        }

        if (needExtract)
        {
            try
            {
                Extract(self, payloadStart, payloadLength, appDir, version);
            }
            catch (Exception ex)
            {
                // 目标目录被占用（多半是上一份还在跑）。已有可运行副本时降级放行，
                // 否则才报错——避免"升级时打不开"这种最尴尬的体验。
                if (!File.Exists(hostExe))
                {
                    Fail("无法写入安装目录：\r\n" + appDir + "\r\n\r\n" + ex.Message, ex, true);
                    return 6;
                }
                Log("升级解压失败，继续使用既有版本：" + ex.Message);
            }
        }

        if (!File.Exists(hostExe))
        {
            Fail("解压后未找到主程序：\r\n" + hostExe, null, true);
            return 3;
        }

        return Launch(hostExe, appDir, FilterArgs(args));
    }

    /// <summary>
    /// 选一个真正能写的安装目录。安全软件、只读介质、域策略都可能让
    /// 首选路径不可用，所以逐项实测（建目录 + 写探针文件），而不是假设。
    /// </summary>
    private static string ResolveInstallDir(string self)
    {
        var candidates = new System.Collections.Generic.List<string>();
        try
        {
            candidates.Add(Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), AppFolder, "app"));
        }
        catch { }
        try
        {
            string side = Path.GetDirectoryName(self);
            if (!string.IsNullOrEmpty(side))
                candidates.Add(Path.Combine(side, AppFolder + "-app"));
        }
        catch { }
        try
        {
            candidates.Add(Path.Combine(Path.GetTempPath(), AppFolder, "app"));
        }
        catch { }

        foreach (string dir in candidates)
        {
            if (ProbeWritable(dir)) return dir;
        }
        return null;
    }

    private static bool ProbeWritable(string dir)
    {
        try
        {
            Directory.CreateDirectory(dir);
            string probe = Path.Combine(dir, ".writetest-" + Guid.NewGuid().ToString("N").Substring(0, 8));
            File.WriteAllText(probe, "ok");
            File.Delete(probe);
            Log("可写探测通过：" + dir);
            return true;
        }
        catch (Exception ex)
        {
            Log("可写探测失败：" + dir + " —— " + ex.GetType().Name + ": " + ex.Message);
            return false;
        }
    }

    /* ---------------- 载荷定位与校验 ---------------- */

    private static string SelfPath()
    {
        try { return Process.GetCurrentProcess().MainModule.FileName; }
        catch { return Assembly.GetExecutingAssembly().Location; }
    }

    private static bool LocatePayload(string self, out long start, out long length)
    {
        start = 0;
        length = 0;
        using (var fs = new FileStream(self, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
        {
            if (fs.Length <= TrailerSize + 1024) return false;
            fs.Seek(fs.Length - TrailerSize, SeekOrigin.Begin);
            var hdr = new byte[TrailerSize];
            if (fs.Read(hdr, 0, TrailerSize) != TrailerSize) return false;
            for (int i = 0; i < Magic.Length; i++)
                if (hdr[i] != Magic[i]) return false;
            long len = BitConverter.ToInt64(hdr, 8);
            long s = fs.Length - TrailerSize - len;
            if (len <= 0 || s <= 0) return false;
            start = s;
            length = len;
            return true;
        }
    }

    /// <summary>
    /// 载荷指纹。用长度 + 首尾各 64KB 的 SHA256 计算，既够区分版本，
    /// 又不必把几十 MB 全读一遍（首次启动要快）。
    /// </summary>
    private static string PayloadVersion(string self, long start, long length)
    {
        const int Edge = 64 * 1024;
        using (var fs = new FileStream(self, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
        using (var sha = SHA256.Create())
        {
            var buf = new byte[Edge];
            int n = (int)Math.Min(Edge, length);
            fs.Seek(start, SeekOrigin.Begin);
            ReadFull(fs, buf, n);
            sha.TransformBlock(buf, 0, n, null, 0);

            n = (int)Math.Min(Edge, length);
            fs.Seek(start + length - n, SeekOrigin.Begin);
            ReadFull(fs, buf, n);
            sha.TransformFinalBlock(buf, 0, n);

            return length.ToString("x") + "-" + BitConverter.ToString(sha.Hash, 0, 8).Replace("-", "").ToLowerInvariant();
        }
    }

    private static void ReadFull(Stream s, byte[] buf, int count)
    {
        int off = 0;
        while (off < count)
        {
            int r = s.Read(buf, off, count - off);
            if (r <= 0) break;
            off += r;
        }
    }

    private static bool IsUpToDate(string appDir, string version)
    {
        try
        {
            string marker = Path.Combine(appDir, MarkerName);
            if (!File.Exists(marker)) return false;
            if (!File.Exists(Path.Combine(appDir, HostExe))) return false;
            return string.Equals(File.ReadAllText(marker).Trim(), version, StringComparison.Ordinal);
        }
        catch { return false; }
    }

    /* ---------------- 解压 ---------------- */

    private static void Extract(string self, long start, long length, string appDir, string version)
    {
        Directory.CreateDirectory(appDir);

        // 先解到同级的 .staging，成功后再整体替换，避免中途失败留下半套文件
        string staging = appDir + ".staging-" + Guid.NewGuid().ToString("N").Substring(0, 8);
        Directory.CreateDirectory(staging);
        try
        {
            // 先把载荷扣成独立 zip 再解：.NET 的 ZipArchive 对「前置了 EXE 字节」
            // 的自解压包支持不完整，落成纯 zip 最稳妥
            string zipPath = Path.Combine(staging, "_payload.zip");
            using (var src = new FileStream(self, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            using (var dst = new FileStream(zipPath, FileMode.Create, FileAccess.Write, FileShare.None))
            {
                src.Seek(start, SeekOrigin.Begin);
                var buf = new byte[128 * 1024];
                long left = length;
                while (left > 0)
                {
                    int want = (int)Math.Min(buf.Length, left);
                    int got = src.Read(buf, 0, want);
                    if (got <= 0) throw new IOException("读取内置载荷时意外结束。");
                    dst.Write(buf, 0, got);
                    left -= got;
                }
            }

            string unpacked = Path.Combine(staging, "app");
            Directory.CreateDirectory(unpacked);
            ZipFile.ExtractToDirectory(zipPath, unpacked);

            File.WriteAllText(Path.Combine(unpacked, MarkerName), version, Encoding.UTF8);
            File.Delete(zipPath);

            ReplaceDirectory(unpacked, appDir);
        }
        finally
        {
            TryDelete(staging);
        }
    }

    /// <summary>把新目录替换到目标位置。目标存在时先改名挪开再删，尽量减少锁冲突。</summary>
    private static void ReplaceDirectory(string fresh, string target)
    {
        if (Directory.Exists(target))
        {
            string old = target + ".old-" + Guid.NewGuid().ToString("N").Substring(0, 8);
            try
            {
                Directory.Move(target, old);
            }
            catch (IOException)
            {
                // 挪不动（多半有文件被占用）：改为覆盖式复制，失败时把异常抛给上层决定
                CopyTree(fresh, target);
                return;
            }
            Directory.Move(fresh, target);
            TryDelete(old);
        }
        else
        {
            Directory.Move(fresh, target);
        }
    }

    private static void CopyTree(string src, string dst)
    {
        Directory.CreateDirectory(dst);
        foreach (string dir in Directory.GetDirectories(src, "*", SearchOption.AllDirectories))
            Directory.CreateDirectory(dir.Replace(src, dst));
        foreach (string file in Directory.GetFiles(src, "*", SearchOption.AllDirectories))
        {
            string to = file.Replace(src, dst);
            Directory.CreateDirectory(Path.GetDirectoryName(to));
            File.Copy(file, to, true);
        }
    }

    private static void TryDelete(string dir)
    {
        try { if (Directory.Exists(dir)) Directory.Delete(dir, true); }
        catch { /* 残留目录无害，下次启动会换新名重试 */ }
    }

    /* ---------------- 启动 ---------------- */

    private static int Launch(string hostExe, string workingDir, string[] args)
    {
        var psi = new ProcessStartInfo(hostExe)
        {
            WorkingDirectory = workingDir,
            UseShellExecute = false
        };
        foreach (string a in args) psi.Arguments += (psi.Arguments.Length > 0 ? " " : "") + Quote(a);

        Process p = Process.Start(psi);
        // 不等待：宿主本身就是常驻进程，启动器立即让出，避免留下多余进程
        return p == null ? 4 : 0;
    }

    /// <summary>过滤启动器自用参数，其余原样透传给 widget-host.exe。</summary>
    private static string[] FilterArgs(string[] args)
    {
        if (args == null || args.Length == 0) return new string[0];
        var keep = new System.Collections.Generic.List<string>();
        foreach (string a in args)
        {
            if (a == "--where" || a == "--extract-only") continue;
            keep.Add(a);
        }
        return keep.ToArray();
    }

    private static bool HasFlag(string[] args, string flag)
    {
        if (args == null) return false;
        foreach (string a in args)
            if (string.Equals(a, flag, StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

    private static string Quote(string s)
    {
        if (s.IndexOf(' ') < 0 && s.IndexOf('"') < 0) return s;
        return "\"" + s.Replace("\"", "\\\"") + "\"";
    }

    private static void Fail(string message, Exception ex, bool showDialog)
    {
        Log("失败：" + message + (ex != null ? "\r\n" + ex : ""));
        if (!showDialog) return;
        try
        {
            MessageBox.Show(message, "桌面仪表 · 便携版", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
        catch { }
    }

    /// <summary>
    /// 启动器日志。写在与安装目录同级的 launcher.log；安装目录还没定下来时
    /// 落到 %TEMP%，保证任何一条失败路径都留得下痕迹（之前只在异常分支写，
    /// 目录不可写时连日志都留不下，排查全靠猜）。
    /// </summary>
    private static void Log(string message)
    {
        try
        {
            string dir;
            try
            {
                dir = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), AppFolder);
            }
            catch { dir = null; }
            if (string.IsNullOrEmpty(dir)) dir = Path.Combine(Path.GetTempPath(), AppFolder);

            Directory.CreateDirectory(dir);
            File.AppendAllText(Path.Combine(dir, "launcher.log"),
                DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + message + "\r\n",
                Encoding.UTF8);
        }
        catch
        {
            try
            {
                File.AppendAllText(Path.Combine(Path.GetTempPath(), "DesktopHUD-launcher.log"),
                    DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + message + "\r\n",
                    Encoding.UTF8);
            }
            catch { }
        }
    }
}
