/*
 * 桌面仪表 · WebView2 透明桌面层宿主（方案 4 + 方案 3）
 *
 * 特点：
 * - 单套前端：用 Windows 11 系统自带的 Edge WebView2 直接渲染透明 widget.html，
 *   实现逐像素抗锯齿圆角、柔和阴影、现代细圆环 + 实时迷你折线、完整卡片/迷你胶囊双形态与 4 套主题。
 * - 零外部 SDK 依赖：通过同目录 WebView2Loader.dll + 轻量 COM Interop 调用，
 *   Windows 自带 .NET Framework 4.x csc.exe 一秒编译。
 * - 桌面层挂载（Win11 26300 实测方案）：保持顶层窗口 + Z 序贴在 Progman 之上，
 *   避免 SetParent 黑屏，也不发 0x052C 破坏 Rainmeter/壁纸层。
 * - 完整交互：自由拖动、5 档固定比例缩放（Ctrl+滚轮或菜单）、卡片/胶囊切换、点击穿透锁定、
 *   多屏 DPI 自适应、单实例保护、自动拉起 server.py、右键/托盘直达 Agent MCP 管理页。
 */
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Text;
using System.Globalization;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

namespace DesktopWidget
{
    /* ================= Win32 + DWM ================= */
    internal static class Native
    {
        public const int GWL_EXSTYLE = -20;
        public const long WS_EX_LAYERED = 0x00080000L;
        public const long WS_EX_TRANSPARENT = 0x00000020L;
        public const long WS_EX_TOOLWINDOW = 0x00000080L;
        public const long WS_EX_NOACTIVATE = 0x08000000L;
        public const int LWA_ALPHA = 0x02;

        public const int SWP_NOSIZE = 0x0001;
        public const int SWP_NOMOVE = 0x0002;
        public const int SWP_NOZORDER = 0x0004;
        public const int SWP_NOACTIVATE = 0x0010;
        public const int SWP_FRAMECHANGED = 0x0020;
        public const int SWP_SHOWWINDOW = 0x0040;

        public const int WM_MOUSEACTIVATE = 0x0021;
        public const int MA_NOACTIVATE = 3;
        public const int WM_NCLBUTTONDOWN = 0x00A1;
        public const int HTCAPTION = 2;
        public const uint GA_ROOT = 2;

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT { public int X; public int Y; }

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }

        [StructLayout(LayoutKind.Sequential)]
        public struct MARGINS { public int Left; public int Right; public int Top; public int Bottom; }

        public delegate bool EnumWindowsProc(IntPtr hwnd, IntPtr lparam);

        [DllImport("user32.dll")]
        public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lparam);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetClassName(IntPtr h, StringBuilder sb, int max);
        [DllImport("user32.dll", EntryPoint = "GetWindowLongPtr")]
        private static extern IntPtr GetWindowLongPtr64(IntPtr h, int idx);
        [DllImport("user32.dll", EntryPoint = "GetWindowLong")]
        private static extern int GetWindowLong32(IntPtr h, int idx);
        [DllImport("user32.dll", EntryPoint = "SetWindowLongPtr")]
        private static extern IntPtr SetWindowLongPtr64(IntPtr h, int idx, IntPtr val);
        [DllImport("user32.dll", EntryPoint = "SetWindowLong")]
        private static extern int SetWindowLong32(IntPtr h, int idx, int val);
        [DllImport("user32.dll")]
        public static extern bool SetLayeredWindowAttributes(IntPtr h, uint key, byte alpha, uint flags);
        [DllImport("user32.dll")]
        public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
        [DllImport("user32.dll")]
        public static extern bool IsWindow(IntPtr h);
        [DllImport("user32.dll")]
        public static extern bool GetWindowRect(IntPtr h, out RECT r);
        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr h);
        [DllImport("user32.dll")]
        public static extern bool IsWindowVisible(IntPtr h);
        [DllImport("user32.dll")]
        public static extern IntPtr WindowFromPoint(POINT pt);
        [DllImport("user32.dll")]
        public static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
        [DllImport("user32.dll")]
        public static extern short GetAsyncKeyState(int vKey);
        [DllImport("user32.dll")]
        public static extern bool ReleaseCapture();
        [DllImport("user32.dll")]
        public static extern IntPtr SendMessage(IntPtr h, int msg, IntPtr wp, IntPtr lp);
        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();
        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr ctx);
        [DllImport("user32.dll")]
        public static extern int GetSystemMetrics(int index);
        [DllImport("user32.dll")]
        public static extern IntPtr MonitorFromPoint(POINT pt, int flags);
        [DllImport("shcore.dll")]
        public static extern int GetDpiForMonitor(IntPtr hmon, int dpiType, out uint dpiX, out uint dpiY);
        [DllImport("dwmapi.dll")]
        public static extern int DwmExtendFrameIntoClientArea(IntPtr hwnd, ref MARGINS margins);
        [DllImport("dwmapi.dll")]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        public static void EnableDpiAwareness()
        {
            try { if (SetProcessDpiAwarenessContext(new IntPtr(-4))) return; } catch { }
            try { SetProcessDPIAware(); } catch { }
        }

        public static void ApplyMenuWindowStyle(IntPtr hwnd, bool dark)
        {
            if (hwnd == IntPtr.Zero) return;
            try
            {
                int corner = 2; // DWMWCP_ROUND (Windows 11 原生圆角)
                DwmSetWindowAttribute(hwnd, 33, ref corner, sizeof(int));
            }
            catch { }
            try
            {
                int useDark = dark ? 1 : 0; // DWMWA_USE_IMMERSIVE_DARK_MODE
                DwmSetWindowAttribute(hwnd, 20, ref useDark, sizeof(int));
            }
            catch { }
        }

        public static double ScaleOf(Rectangle scr)
        {
            try
            {
                var pt = new POINT { X = scr.Left + scr.Width / 2, Y = scr.Top + scr.Height / 2 };
                IntPtr mon = MonitorFromPoint(pt, 2);
                uint dx, dy;
                if (mon != IntPtr.Zero && GetDpiForMonitor(mon, 0, out dx, out dy) == 0 && dx > 0)
                    return dx / 96.0;
            }
            catch { }
            return 1.0;
        }

        public static IntPtr GetLong(IntPtr h, int idx)
        {
            return IntPtr.Size == 8 ? GetWindowLongPtr64(h, idx) : (IntPtr)GetWindowLong32(h, idx);
        }

        public static IntPtr SetLong(IntPtr h, int idx, IntPtr val)
        {
            return IntPtr.Size == 8 ? SetWindowLongPtr64(h, idx, val) : (IntPtr)SetWindowLong32(h, idx, (int)val);
        }

        public static string ClassOf(IntPtr h)
        {
            var sb = new StringBuilder(64);
            GetClassName(h, sb, sb.Capacity);
            return sb.ToString();
        }

        public static IntPtr FindProgman()
        {
            IntPtr res = IntPtr.Zero;
            EnumWindows(delegate(IntPtr h, IntPtr l)
            {
                if (ClassOf(h) == "Progman") { res = h; return false; }
                return true;
            }, IntPtr.Zero);
            return res;
        }

        public static IntPtr WindowAbove(IntPtr target)
        {
            IntPtr prev = IntPtr.Zero, found = IntPtr.Zero;
            EnumWindows(delegate(IntPtr h, IntPtr l)
            {
                if (h == target) { found = prev; return false; }
                prev = h;
                return true;
            }, IntPtr.Zero);
            return found;
        }
    }

    /* ================= WebView2 轻量 COM Interop ================= */
    internal static class Wv2Native
    {
        [DllImport("WebView2Loader.dll", CharSet = CharSet.Unicode)]
        public static extern int CreateCoreWebView2EnvironmentWithOptions(
            string browserExecutableFolder,
            string userDataFolder,
            IntPtr environmentOptions,
            ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler environmentCreatedHandler);
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct COREWEBVIEW2_COLOR
    {
        public byte A, R, G, B;
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("4e8a3389-c9d8-4bd2-b6b5-124fee6cc14d")]
    internal interface ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler
    {
        void Invoke(int errorCode, ICoreWebView2Environment createdEnvironment);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("b96d755e-0319-4e92-a296-23436f46a1fc")]
    internal interface ICoreWebView2Environment
    {
        void CreateCoreWebView2Controller(
            IntPtr parentWindow,
            ICoreWebView2CreateCoreWebView2ControllerCompletedHandler handler);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("6c4819f3-c9b7-4260-8127-c9f5bde7f68c")]
    internal interface ICoreWebView2CreateCoreWebView2ControllerCompletedHandler
    {
        void Invoke(int errorCode, ICoreWebView2Controller createdController);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("4d00c0d1-9434-4eb6-8078-8697a560334f")]
    internal interface ICoreWebView2Controller
    {
        int get_IsVisible();
        void put_IsVisible(int isVisible);
        Native.RECT get_Bounds();
        void put_Bounds(Native.RECT bounds);
        double get_ZoomFactor();
        void put_ZoomFactor(double zoomFactor);
        void add_ZoomFactorChanged(IntPtr eventHandler, out long token);
        void remove_ZoomFactorChanged(long token);
        void SetBoundsAndZoomFactor(Native.RECT bounds, double zoomFactor);
        void MoveFocus(int reason);
        void add_MoveFocusRequested(IntPtr eventHandler, out long token);
        void remove_MoveFocusRequested(long token);
        void add_GotFocus(IntPtr eventHandler, out long token);
        void remove_GotFocus(long token);
        void add_LostFocus(IntPtr eventHandler, out long token);
        void remove_LostFocus(long token);
        void add_AcceleratorKeyPressed(IntPtr eventHandler, out long token);
        void remove_AcceleratorKeyPressed(long token);
        IntPtr get_ParentWindow();
        void put_ParentWindow(IntPtr parentWindow);
        void NotifyParentWindowPositionChanged();
        void Close();
        ICoreWebView2 get_CoreWebView2();
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("c979903e-d4ca-4228-92eb-47ee3fa96eab")]
    internal interface ICoreWebView2Controller2
    {
        // 继承自 ICoreWebView2Controller 的 23 个槽位
        int get_IsVisible();
        void put_IsVisible(int isVisible);
        Native.RECT get_Bounds();
        void put_Bounds(Native.RECT bounds);
        double get_ZoomFactor();
        void put_ZoomFactor(double zoomFactor);
        void add_ZoomFactorChanged(IntPtr eventHandler, out long token);
        void remove_ZoomFactorChanged(long token);
        void SetBoundsAndZoomFactor(Native.RECT bounds, double zoomFactor);
        void MoveFocus(int reason);
        void add_MoveFocusRequested(IntPtr eventHandler, out long token);
        void remove_MoveFocusRequested(long token);
        void add_GotFocus(IntPtr eventHandler, out long token);
        void remove_GotFocus(long token);
        void add_LostFocus(IntPtr eventHandler, out long token);
        void remove_LostFocus(long token);
        void add_AcceleratorKeyPressed(IntPtr eventHandler, out long token);
        void remove_AcceleratorKeyPressed(long token);
        IntPtr get_ParentWindow();
        void put_ParentWindow(IntPtr parentWindow);
        void NotifyParentWindowPositionChanged();
        void Close();
        ICoreWebView2 get_CoreWebView2();
        // Controller2 新增槽位
        COREWEBVIEW2_COLOR get_DefaultBackgroundColor();
        void put_DefaultBackgroundColor(COREWEBVIEW2_COLOR backgroundColor);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("e562e4f0-d7fa-43ac-8d71-c05150499f00")]
    internal interface ICoreWebView2Settings
    {
        int get_IsScriptEnabled();
        void put_IsScriptEnabled(int val);
        int get_IsWebMessageEnabled();
        void put_IsWebMessageEnabled(int val);
        int get_AreDefaultScriptDialogsEnabled();
        void put_AreDefaultScriptDialogsEnabled(int val);
        int get_IsStatusBarEnabled();
        void put_IsStatusBarEnabled(int val);
        int get_AreDevToolsEnabled();
        void put_AreDevToolsEnabled(int val);
        int get_AreDefaultContextMenusEnabled();
        void put_AreDefaultContextMenusEnabled(int val);
        int get_AreHostObjectsAllowed();
        void put_AreHostObjectsAllowed(int val);
        int get_IsZoomControlEnabled();
        void put_IsZoomControlEnabled(int val);
        int get_IsBuiltInErrorPageEnabled();
        void put_IsBuiltInErrorPageEnabled(int val);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("0f99a40c-e962-4207-9e92-e3d542eff849")]
    internal interface ICoreWebView2WebMessageReceivedEventArgs
    {
        [return: MarshalAs(UnmanagedType.LPWStr)]
        string get_Source();
        [return: MarshalAs(UnmanagedType.LPWStr)]
        string get_WebMessageAsJson();
        [return: MarshalAs(UnmanagedType.LPWStr)]
        string TryGetWebMessageAsString();
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("57213f19-00e6-49fa-8e07-898ea01ecbd2")]
    internal interface ICoreWebView2WebMessageReceivedEventHandler
    {
        void Invoke(ICoreWebView2 sender, ICoreWebView2WebMessageReceivedEventArgs args);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     Guid("76eceacb-0462-4d94-ac83-423a6793775e")]
    internal interface ICoreWebView2
    {
        ICoreWebView2Settings get_Settings();
        [return: MarshalAs(UnmanagedType.LPWStr)] string get_Source();
        void Navigate([MarshalAs(UnmanagedType.LPWStr)] string uri);
        void NavigateToString([MarshalAs(UnmanagedType.LPWStr)] string htmlContent);
        void add_NavigationStarting(IntPtr h, out long t);
        void remove_NavigationStarting(long t);
        void add_ContentLoading(IntPtr h, out long t);
        void remove_ContentLoading(long t);
        void add_SourceChanged(IntPtr h, out long t);
        void remove_SourceChanged(long t);
        void add_HistoryChanged(IntPtr h, out long t);
        void remove_HistoryChanged(long t);
        void add_NavigationCompleted(IntPtr h, out long t);
        void remove_NavigationCompleted(long t);
        void add_FrameNavigationStarting(IntPtr h, out long t);
        void remove_FrameNavigationStarting(long t);
        void add_FrameNavigationCompleted(IntPtr h, out long t);
        void remove_FrameNavigationCompleted(long t);
        void add_ScriptDialogOpening(IntPtr h, out long t);
        void remove_ScriptDialogOpening(long t);
        void add_PermissionRequested(IntPtr h, out long t);
        void remove_PermissionRequested(long t);
        void add_ProcessFailed(IntPtr h, out long t);
        void remove_ProcessFailed(long t);
        void AddScriptToExecuteOnDocumentCreated([MarshalAs(UnmanagedType.LPWStr)] string js, IntPtr h);
        void RemoveScriptToExecuteOnDocumentCreated([MarshalAs(UnmanagedType.LPWStr)] string id);
        void ExecuteScript([MarshalAs(UnmanagedType.LPWStr)] string js, IntPtr h);
        void CapturePreview(int fmt, IntPtr stream, IntPtr h);
        void Reload();
        void PostWebMessageAsJson([MarshalAs(UnmanagedType.LPWStr)] string json);
        void PostWebMessageAsString([MarshalAs(UnmanagedType.LPWStr)] string msg);
        void add_WebMessageReceived(ICoreWebView2WebMessageReceivedEventHandler h, out long t);
        void remove_WebMessageReceived(long t);
    }

    /* ================= 运行日志 ================= */
    internal static class Dbg
    {
        private static readonly string Path =
            System.IO.Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "widget-host.log");
        private static readonly object Sync = new object();

        public static void Log(string s)
        {
            lock (Sync)
            {
                try
                {
                    var fi = new FileInfo(Path);
                    if (fi.Exists && fi.Length > 65536) fi.Delete();
                    File.AppendAllText(Path, DateTime.Now.ToString("HH:mm:ss") + " " + s + "\r\n", Encoding.UTF8);
                }
                catch { }
            }
        }
    }

    /* ================= JSON 小工具 ================= */
    internal static class JsonUtil
    {
        public static Dictionary<string, object> Parse(string json)
        {
            var js = new JavaScriptSerializer();
            js.MaxJsonLength = int.MaxValue;
            return js.Deserialize<Dictionary<string, object>>(json);
        }

        public static double Num(Dictionary<string, object> d, string k, double def)
        {
            object v;
            if (d == null || !d.TryGetValue(k, out v) || v == null) return def;
            if (v is double) return (double)v;
            if (v is int) return (int)v;
            if (v is long) return (long)v;
            if (v is decimal) return (double)(decimal)v;
            if (v is bool) return ((bool)v) ? 1 : 0;
            double res;
            if (double.TryParse(Convert.ToString(v, CultureInfo.InvariantCulture),
                                NumberStyles.Any, CultureInfo.InvariantCulture, out res)) return res;
            return def;
        }

        public static string Str(Dictionary<string, object> d, string k, string def)
        {
            object v;
            if (d == null || !d.TryGetValue(k, out v) || v == null) return def;
            return Convert.ToString(v, CultureInfo.InvariantCulture);
        }
    }

    /* ================= 配置 ================= */
    internal class HostConfig
    {
        public static readonly double[] ScalePresets = new double[] { 0.75, 0.85, 1.0, 1.2, 1.45 };
        public static readonly string[] ScaleLabels = new string[]
        {
            "极小 (75%)", "小号 (85%)", "标准 (100%)", "大号 (120%)", "超大 (145%)"
        };
        public static readonly string[] ThemeIds = new string[] { "dark", "frost", "cyber", "minimal" };
        public static readonly string[] ThemeLabels = new string[]
        {
            "深空暗色", "磨砂浅灰（浅壁纸）", "赛博靛蓝", "极简悬浮"
        };
        public static readonly double[] OpacityPresets = new double[] { 1.0, 0.90, 0.85, 0.75, 0.60, 0.45, 0.25 };
        public static readonly string[] OpacityLabels = new string[]
        {
            "100%（不透明）", "90%", "85%（默认）", "75%", "60%", "45%", "25%（极透）"
        };

        public int Monitor = -1;
        public string Corner = "tr";
        public bool HasCustomPos = false;
        public int CustomX = 0;
        public int CustomY = 0;
        public double Scale = 1.0;
        public double Opacity = 0.85;    // 背景不透明度 0.15 ~ 1.0
        public string Mode = "card";     // card | pill | portrait
        public string Theme = "dark";    // dark | frost | cyber | minimal
        public bool Locked = false;
        public string Api = "http://127.0.0.1:8780";
        public bool AutoStartService = true;
        public bool ForceDemo = false;

        public static double NormalizeOpacity(double raw)
        {
            double a = raw;
            if (a > 100.0) a = a / 255.0;      // 兼容旧版 40~255 配置
            else if (a > 1.01) a = a / 100.0;  // 兼容百分比 15~100
            if (a < 0.15) a = 0.15;
            if (a > 1.0) a = 1.0;
            return Math.Round(a, 2);
        }

        /// <summary>
        /// 连续缩放归一化：夹到 0.6 ~ 2.0，按 0.05 步进取整。
        /// 旧版 SnapScale 会把任意输入吸附到 ScalePresets 的 5 档，
        /// 导致前端传 1.05 / 拖拽后的比例全被抹平，重启后又跳回去。
        /// 现在 ScalePresets 只作托盘「快捷档」，不再参与归一化。
        /// </summary>
        public static double ClampScale(double raw)
        {
            if (double.IsNaN(raw) || double.IsInfinity(raw)) raw = 1.0;
            if (raw < 0.6) raw = 0.6;
            if (raw > 2.0) raw = 2.0;
            double snapped = Math.Round(raw / 0.05) * 0.05;
            snapped = Math.Round(snapped, 2);
            // 浮点四舍五入可能正好越过边界（如 2.0000001），再夹一次
            if (snapped < 0.6) snapped = 0.6;
            if (snapped > 2.0) snapped = 2.0;
            return snapped;
        }

        private static string JsonPath()
        {
            return Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "widget-host.json");
        }

        public static HostConfig Load(string[] args)
        {
            var c = new HostConfig();
            string jsonPath = JsonPath();
            if (File.Exists(jsonPath))
            {
                try
                {
                    var d = JsonUtil.Parse(File.ReadAllText(jsonPath, Encoding.UTF8));
                    if (d != null)
                    {
                        c.Monitor = (int)JsonUtil.Num(d, "monitor", c.Monitor);
                        string corner = JsonUtil.Str(d, "corner", c.Corner);
                        if (corner == "tl" || corner == "tr" || corner == "bl" || corner == "br") c.Corner = corner;
                        if (d.ContainsKey("x") && d.ContainsKey("y") && d["x"] != null && d["y"] != null)
                        {
                            c.HasCustomPos = true;
                            c.CustomX = (int)JsonUtil.Num(d, "x", 0);
                            c.CustomY = (int)JsonUtil.Num(d, "y", 0);
                        }
                        if (d.ContainsKey("scale") && d["scale"] != null)
                            c.Scale = ClampScale(JsonUtil.Num(d, "scale", 1.0));
                        if (d.ContainsKey("opacity") && d["opacity"] != null)
                            c.Opacity = NormalizeOpacity(JsonUtil.Num(d, "opacity", 0.85));
                        string mode = JsonUtil.Str(d, "mode", c.Mode);
                        if (mode == "card" || mode == "pill" || mode == "portrait" || mode == "landscape") c.Mode = mode;
                        string theme = JsonUtil.Str(d, "theme", c.Theme);
                        if (Array.IndexOf(ThemeIds, theme) >= 0) c.Theme = theme;
                        if (d.ContainsKey("locked") && d["locked"] != null)
                            c.Locked = JsonUtil.Num(d, "locked", 0) != 0;
                        c.Api = JsonUtil.Str(d, "api", c.Api).TrimEnd('/');
                        c.AutoStartService = JsonUtil.Num(d, "auto_start_service", 1) != 0;
                    }
                }
                catch { }
            }
            if (args != null)
            {
                for (int i = 0; i < args.Length; i++)
                {
                    string a = args[i];
                    string v = (i + 1 < args.Length) ? args[i + 1] : null;
                    if (a == "--monitor" && v != null) { int n; if (int.TryParse(v, out n)) { c.Monitor = n; c.HasCustomPos = false; } i++; }
                    else if (a == "--corner" && v != null) { if (v == "tl" || v == "tr" || v == "bl" || v == "br") { c.Corner = v; c.HasCustomPos = false; } i++; }
                    else if (a == "--scale" && v != null) { double sc; if (double.TryParse(v, NumberStyles.Any, CultureInfo.InvariantCulture, out sc)) c.Scale = ClampScale(sc); i++; }
                    else if (a == "--opacity" && v != null) { double op; if (double.TryParse(v, NumberStyles.Any, CultureInfo.InvariantCulture, out op)) c.Opacity = NormalizeOpacity(op); i++; }
                    else if (a == "--mode" && v != null) { if (v == "card" || v == "pill" || v == "portrait" || v == "landscape") c.Mode = v; i++; }
                    else if (a == "--theme" && v != null) { if (Array.IndexOf(ThemeIds, v) >= 0) c.Theme = v; i++; }
                    else if (a == "--locked") c.Locked = true;
                    else if (a == "--unlocked") c.Locked = false;
                    else if (a == "--api" && v != null) { c.Api = v.TrimEnd('/'); i++; }
                    else if (a == "--nostart") c.AutoStartService = false;
                    else if (a == "--demo") c.ForceDemo = true;
                }
            }
            return c;
        }

        public void SaveState()
        {
            try
            {
                var sb = new StringBuilder();
                sb.AppendLine("{");
                sb.AppendLine("  \"monitor\": " + Monitor.ToString(CultureInfo.InvariantCulture) + ",");
                sb.AppendLine("  \"corner\": \"" + Corner + "\",");
                if (HasCustomPos)
                {
                    sb.AppendLine("  \"x\": " + CustomX.ToString(CultureInfo.InvariantCulture) + ",");
                    sb.AppendLine("  \"y\": " + CustomY.ToString(CultureInfo.InvariantCulture) + ",");
                }
                sb.AppendLine("  \"mode\": \"" + Mode + "\",");
                sb.AppendLine("  \"theme\": \"" + Theme + "\",");
                sb.AppendLine("  \"scale\": " + Scale.ToString("0.##", CultureInfo.InvariantCulture) + ",");
                sb.AppendLine("  \"opacity\": " + Opacity.ToString("0.##", CultureInfo.InvariantCulture) + ",");
                sb.AppendLine("  \"locked\": " + (Locked ? "true" : "false") + ",");
                sb.AppendLine("  \"api\": \"" + Api.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\",");
                sb.AppendLine("  \"auto_start_service\": " + (AutoStartService ? "1" : "0"));
                sb.AppendLine("}");
                File.WriteAllText(JsonPath(), sb.ToString(), new UTF8Encoding(false));
            }
            catch (Exception ex)
            {
                Dbg.Log("保存 widget-host.json 失败：" + ex.Message);
            }
        }
    }

    /* ================= 服务探测与拉起 ================= */
    internal static class Service
    {
        private static readonly object Sync = new object();
        private static DateTime lastSpawn = DateTime.MinValue;
        private static int spawnCount;
        private static int failStreak;

        /// <summary>最近一次成功探测到的服务基地址；端口回退时会变成 http://127.0.0.1:8766 之类。</summary>
        public static string LiveApi = null;

        public static bool Ping(string api, int timeoutMs)
        {
            try
            {
                var req = (HttpWebRequest)WebRequest.Create(api + "/api/summary");
                req.Method = "GET";
                req.Timeout = timeoutMs;
                req.ReadWriteTimeout = timeoutMs;
                req.Proxy = null;
                req.KeepAlive = false;
                using (var resp = (HttpWebResponse)req.GetResponse())
                    return (int)resp.StatusCode == 200;
            }
            catch { return false; }
        }

        /// <summary>读取 server.py 写下的实际监听端口；没有则返回 fallback。</summary>
        public static int ReadServerPort(int fallback)
        {
            try
            {
                string p = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "server.port");
                if (!File.Exists(p)) return fallback;
                int port;
                if (int.TryParse(File.ReadAllText(p).Trim(), out port) && port > 0 && port < 65536)
                    return port;
            }
            catch { }
            return fallback;
        }

        private static string ApiForPort(HostConfig cfg, int port)
        {
            try
            {
                var u = new Uri(cfg.Api);
                var b = new UriBuilder(u) { Port = port };
                return b.Uri.GetLeftPart(UriPartial.Authority);
            }
            catch { return cfg.Api; }
        }

        private static int ConfiguredPort(HostConfig cfg, int def)
        {
            try { var u = new Uri(cfg.Api); if (u.Port > 0) return u.Port; } catch { }
            return def;
        }

        /// <summary>
        /// 探测服务是否在线。顺序：缓存地址 → 配置端口 → server.port 里记录的实际端口。
        /// 成功时把命中地址写进 LiveApi，供导航与菜单使用（端口回退后也能正确连接）。
        /// </summary>
        public static bool Probe(HostConfig cfg, int timeoutMs)
        {
            if (cfg.ForceDemo) return false;
            int fallback = ConfiguredPort(cfg, 8780);
            string[] candidates = new string[] { LiveApi, cfg.Api, ApiForPort(cfg, ReadServerPort(fallback)) };
            for (int i = 0; i < candidates.Length; i++)
            {
                string api = candidates[i];
                if (string.IsNullOrEmpty(api)) continue;
                if (Ping(api, timeoutMs))
                {
                    LiveApi = api;
                    return true;
                }
            }
            LiveApi = null;
            return false;
        }

        public static string CurrentApi(HostConfig cfg)
        {
            return string.IsNullOrEmpty(LiveApi) ? cfg.Api : LiveApi;
        }

        public static bool Ensure(HostConfig cfg)
        {
            if (cfg.ForceDemo) return false;
            if (Probe(cfg, 600)) return true;
            if (!cfg.AutoStartService) return false;
            lock (Sync)
            {
                // 两次拉起间隔不小于 5 秒，避免服务持续失败时把机器拖死
                if ((DateTime.Now - lastSpawn).TotalSeconds < 5.0) return false;
                lastSpawn = DateTime.Now;
                spawnCount++;
                Dbg.Log("拉起采集服务（第 " + spawnCount + " 次）");

                string dir = AppDomain.CurrentDomain.BaseDirectory;

                // 优先用同目录的 server.exe（便携版内置，无需装 Python）；
                // 没有才回退到本机 Python + server.py（源码运行）。
                string serverExe = Path.Combine(dir, "server.exe");
                string serverPy = Path.Combine(dir, "server.py");
                bool haveExe = File.Exists(serverExe);
                bool havePy = File.Exists(serverPy);
                if (!haveExe && !havePy) return false;

                string[] exes;
                string[] argv;
                if (haveExe)
                {
                    exes = new string[] { serverExe };
                    argv = new string[] { "--no-browser" };
                }
                else
                {
                    // 优先用 pythonw.exe 运行采集服务（无窗口解释器）。
                    // 原因：部分第三方软件（如 BoreManager / B1CG 资源库管理器）在启动
                    // 清理自己的搜图服务时，会枚举全部进程、按 ProcessName 精确匹配
                    // "python" 并 Kill，把本机所有 python.exe 一起误杀；pythonw.exe 的
                    // 进程名是 "pythonw"，不在匹配范围内，因而不会被波及。
                    // server.py 的日志全部走 log() 落盘，不依赖 stdout/stderr；
                    // 所有子进程都显式传了管道，pythonw 下同样正常。
                    exes = new string[] { "pyw", "pyw", "pythonw", "py", "python" };
                    argv = new string[]
                    {
                        "-3.12 \"" + serverPy + "\" --no-browser",
                        "-3 \"" + serverPy + "\" --no-browser",
                        "\"" + serverPy + "\" --no-browser",
                        "-3.12 \"" + serverPy + "\" --no-browser",
                        "\"" + serverPy + "\" --no-browser"
                    };
                }
                bool launched = false;
                for (int i = 0; i < exes.Length; i++)
                {
                    try
                    {
                        var psi = new ProcessStartInfo(exes[i], argv[i])
                        {
                            WorkingDirectory = dir,
                            UseShellExecute = false,
                            CreateNoWindow = true,
                            WindowStyle = ProcessWindowStyle.Hidden
                        };
                        Process proc = Process.Start(psi);
                        if (proc == null) continue;
                        // 关键：判据是「短时间内是否自己退出」+「之后能否 ping 通」，
                        // 而不是退出码。server.py 需要约 3 秒才 bind，350ms 内看不出问题。
                        if (proc.WaitForExit(350) && proc.ExitCode != 0)
                        {
                            Dbg.Log("启动器 " + exes[i] + " 立即退出，退出码 " + proc.ExitCode);
                            continue;
                        }
                        launched = true;
                        break;
                    }
                    catch { }
                }
                if (!launched)
                {
                    Dbg.Log("所有启动方式均失败，详见 server.log");
                    return false;
                }
            }

            // 服务首次 bind 实测约需 3 秒，这里给足 10 秒
            for (int i = 0; i < 25; i++)
            {
                Thread.Sleep(400);
                if (Probe(cfg, 600))
                {
                    failStreak = 0;
                    Dbg.Log("采集服务就绪：" + LiveApi);
                    return true;
                }
            }
            Dbg.Log("采集服务 10 秒内未就绪，详见 server.log");
            return false;
        }

        /// <summary>
        /// 清理残留的服务进程／脏 pid 文件。
        /// server.pid 存在但对应进程已死，说明上次是被硬杀（taskkill /F、安全软件结束进程）
        /// 而非正常退出 —— Python 的 atexit 没跑，pid 文件才會留下来。
        /// </summary>
        public static void KillStale()
        {
            try
            {
                string pidFile = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "server.pid");
                if (!File.Exists(pidFile)) return;
                int pid;
                if (!int.TryParse(File.ReadAllText(pidFile).Trim(), out pid) || pid <= 0)
                {
                    try { File.Delete(pidFile); } catch { }
                    return;
                }
                try
                {
                    var p = Process.GetProcessById(pid);
                    if (p != null && !p.HasExited)
                    {
                        // 关键防护：pid 会被系统复用，绝不按 pid 盲杀。
                        // 只有命令行里确实是本目录的 server.py 才动手。
                        if (IsOurServer(pid))
                        {
                            Dbg.Log("结束残留的采集服务进程 pid=" + pid);
                            p.Kill();
                            p.WaitForExit(3000);
                        }
                        else
                        {
                            Dbg.Log("pid=" + pid + " 已被其它程序复用（非本目录 server.py），跳过");
                        }
                    }
                }
                catch (ArgumentException) { /* 进程早已退出 */ }
                catch { }
                try
                {
                    // 只有确认端口上没活着的服务时才删 pid 文件
                    if (!IsOurServer(pid)) File.Delete(pidFile);
                }
                catch { }
            }
            catch (Exception ex) { Dbg.Log("KillStale 出错：" + ex.Message); }
        }

        /// <summary>该 pid 是不是「本目录下的采集服务」进程（server.exe 或 server.py）。</summary>
        private static bool IsOurServer(int pid)
        {
            try
            {
                using (var searcher = new System.Management.ManagementObjectSearcher(
                    "SELECT ProcessId,CommandLine FROM Win32_Process WHERE ProcessId=" + pid))
                {
                    foreach (System.Management.ManagementObject mo in searcher.Get())
                    {
                        string cmd = Convert.ToString(mo["CommandLine"]);
                        if (string.IsNullOrEmpty(cmd)) continue;
                        bool isServer = cmd.IndexOf("server.py", StringComparison.OrdinalIgnoreCase) >= 0
                                     || cmd.IndexOf("server.exe", StringComparison.OrdinalIgnoreCase) >= 0;
                        if (!isServer) continue;
                        string dir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
                        if (cmd.IndexOf(dir, StringComparison.OrdinalIgnoreCase) >= 0)
                            return true;
                    }
                }
            }
            catch { }
            return false;
        }

        public static void ResetSpawnThrottle()
        {
            lock (Sync) { lastSpawn = DateTime.MinValue; failStreak = 0; }
        }

        /// <summary>
        /// 看门狗用：连续失败计数达到阈值后才重试，成功则清零。
        /// 返回 true 表示本次调用「从离线恢复成在线」，调用方据此重载界面。
        /// </summary>
        public static bool WatchTick(HostConfig cfg, bool wasOnline)
        {
            bool ok = Probe(cfg, 900);
            if (ok) { failStreak = 0; return !wasOnline; }
            failStreak++;
            if (failStreak >= 2) Ensure(cfg);   // 约 6 秒仍未恢复即尝试拉起
            return false;
        }
    }

    /* ================= 应用图标与开机自启动 ================= */
    internal static class AppIcon
    {
        public static Icon Load()
        {
            try
            {
                string icoPath = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "icons", "app.ico");
                if (File.Exists(icoPath))
                    return new Icon(icoPath);
            }
            catch { }
            try
            {
                Icon assoc = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                if (assoc != null) return assoc;
            }
            catch { }
            return SystemIcons.Application;
        }
    }

    internal static class AutoStart
    {
        private const string RunKeyPath = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string ValueName = "DesktopDashboardWidget";

        public static bool IsEnabled()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunKeyPath, false))
                {
                    if (key == null) return false;
                    string val = key.GetValue(ValueName) as string;
                    return !string.IsNullOrEmpty(val);
                }
            }
            catch { return false; }
        }

        public static bool SetEnabled(bool enable)
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(RunKeyPath))
                {
                    if (key == null) return false;
                    if (enable)
                    {
                        string exe = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "widget-host.exe");
                        if (!File.Exists(exe)) exe = Application.ExecutablePath;
                        key.SetValue(ValueName, "\"" + exe + "\"", RegistryValueKind.String);
                    }
                    else
                    {
                        if (key.GetValue(ValueName) != null)
                            key.DeleteValue(ValueName, false);
                    }
                }
                Dbg.Log("开机自启动已" + (enable ? "开启" : "关闭"));
                return true;
            }
            catch (Exception ex)
            {
                Dbg.Log("设置开机自启动失败：" + ex.Message);
                return false;
            }
        }
    }

    /* ================= 现代自定义右键菜单渲染器 ================= */
    internal sealed class DashboardMenuColorTable : ProfessionalColorTable
    {
        private readonly bool dark;
        public DashboardMenuColorTable(bool isDark) { dark = isDark; UseSystemColors = false; }
        public override Color ToolStripDropDownBackground { get { return dark ? Color.FromArgb(18, 24, 37) : Color.FromArgb(247, 249, 253); } }
        public override Color MenuBorder { get { return dark ? Color.FromArgb(46, 61, 86) : Color.FromArgb(204, 214, 228); } }
        public override Color ImageMarginGradientBegin { get { return ToolStripDropDownBackground; } }
        public override Color ImageMarginGradientMiddle { get { return ToolStripDropDownBackground; } }
        public override Color ImageMarginGradientEnd { get { return ToolStripDropDownBackground; } }
        public override Color SeparatorDark { get { return dark ? Color.FromArgb(36, 48, 68) : Color.FromArgb(222, 229, 238); } }
        public override Color SeparatorLight { get { return Color.Transparent; } }
    }

    internal sealed class DashboardMenuRenderer : ToolStripProfessionalRenderer
    {
        private readonly bool dark;
        private readonly bool cyber;

        public DashboardMenuRenderer(string themeName)
            : base(new DashboardMenuColorTable(themeName != "frost"))
        {
            dark = (themeName != "frost");
            cyber = (themeName == "cyber");
            RoundedEdges = false;
        }

        private static GraphicsPath RoundRect(Rectangle r, int radius)
        {
            int d = radius * 2;
            var path = new GraphicsPath();
            if (d <= 0 || r.Width <= d || r.Height <= d)
            {
                path.AddRectangle(r);
                return path;
            }
            path.AddArc(r.X, r.Y, d, d, 180, 90);
            path.AddArc(r.Right - d, r.Y, d, d, 270, 90);
            path.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
            path.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }

        protected override void OnRenderToolStripBackground(ToolStripRenderEventArgs e)
        {
            Color bg = dark
                ? (cyber ? Color.FromArgb(13, 21, 41) : Color.FromArgb(18, 24, 37))
                : Color.FromArgb(247, 249, 253);
            using (var br = new SolidBrush(bg))
                e.Graphics.FillRectangle(br, e.AffectedBounds);
        }

        protected override void OnRenderImageMargin(ToolStripRenderEventArgs e)
        {
            // 取消 Win98 左侧灰条，保持整张菜单统一纯净背景
        }

        protected override void OnRenderToolStripBorder(ToolStripRenderEventArgs e)
        {
            Color bd = dark
                ? (cyber ? Color.FromArgb(56, 108, 168) : Color.FromArgb(46, 61, 86))
                : Color.FromArgb(204, 214, 228);
            var r = new Rectangle(0, 0, e.ToolStrip.Width - 1, e.ToolStrip.Height - 1);
            using (var pen = new Pen(bd, 1f))
                e.Graphics.DrawRectangle(pen, r);
        }

        protected override void OnRenderMenuItemBackground(ToolStripItemRenderEventArgs e)
        {
            if (!e.Item.Selected || !e.Item.Enabled) return;
            var g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            bool isDanger = (e.Item.Tag is string && (string)e.Item.Tag == "danger");
            var r = new Rectangle(5, 2, e.Item.Width - 10, e.Item.Height - 4);
            Color fill, stroke;
            if (isDanger)
            {
                fill = dark ? Color.FromArgb(62, 28, 36) : Color.FromArgb(253, 234, 236);
                stroke = dark ? Color.FromArgb(130, 52, 66) : Color.FromArgb(236, 168, 174);
            }
            else
            {
                fill = dark
                    ? (cyber ? Color.FromArgb(26, 52, 92) : Color.FromArgb(31, 47, 71))
                    : Color.FromArgb(224, 237, 253);
                stroke = dark
                    ? (cyber ? Color.FromArgb(84, 158, 232) : Color.FromArgb(66, 108, 160))
                    : Color.FromArgb(164, 200, 245);
            }
            using (var path = RoundRect(r, 6))
            using (var br = new SolidBrush(fill))
            using (var pen = new Pen(stroke, 1f))
            {
                g.FillPath(br, path);
                g.DrawPath(pen, path);
            }
        }

        protected override void OnRenderItemText(ToolStripItemTextRenderEventArgs e)
        {
            e.Graphics.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;
            bool isDanger = (e.Item.Tag is string && (string)e.Item.Tag == "danger");
            if (!e.Item.Enabled)
                e.TextColor = dark ? Color.FromArgb(95, 108, 128) : Color.FromArgb(150, 162, 178);
            else if (isDanger && e.Item.Selected)
                e.TextColor = dark ? Color.FromArgb(255, 142, 152) : Color.FromArgb(196, 44, 52);
            else if (e.Item.Selected)
                e.TextColor = dark ? Color.FromArgb(242, 247, 255) : Color.FromArgb(15, 29, 52);
            else
                e.TextColor = dark ? Color.FromArgb(220, 230, 244) : Color.FromArgb(30, 41, 59);
            base.OnRenderItemText(e);
        }

        protected override void OnRenderItemCheck(ToolStripItemImageRenderEventArgs e)
        {
            var g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            var r = e.ImageRectangle;
            int cx = r.X + r.Width / 2;
            int cy = r.Y + r.Height / 2;
            Color accent = dark ? Color.FromArgb(76, 211, 173) : Color.FromArgb(22, 156, 120);
            Color bg = dark ? Color.FromArgb(24, 58, 54) : Color.FromArgb(216, 244, 235);
            var pill = new Rectangle(cx - 8, cy - 8, 16, 16);
            using (var path = RoundRect(pill, 5))
            using (var br = new SolidBrush(bg))
            using (var pen = new Pen(accent, 1.1f))
            {
                g.FillPath(br, path);
                g.DrawPath(pen, path);
            }
            using (var pen = new Pen(accent, 1.9f))
            {
                pen.StartCap = LineCap.Round;
                pen.EndCap = LineCap.Round;
                pen.LineJoin = LineJoin.Round;
                g.DrawLines(pen, new[]
                {
                    new PointF(cx - 4f, cy + 0.2f),
                    new PointF(cx - 1.2f, cy + 3.2f),
                    new PointF(cx + 4.2f, cy - 2.8f)
                });
            }
        }

        protected override void OnRenderArrow(ToolStripArrowRenderEventArgs e)
        {
            var g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            var r = e.ArrowRectangle;
            float cx = r.X + r.Width / 2f;
            float cy = r.Y + r.Height / 2f;
            Color col = e.Item.Selected
                ? (dark ? Color.FromArgb(148, 206, 255) : Color.FromArgb(28, 126, 214))
                : (dark ? Color.FromArgb(128, 146, 172) : Color.FromArgb(115, 130, 150));
            using (var pen = new Pen(col, 1.6f))
            {
                pen.StartCap = LineCap.Round;
                pen.EndCap = LineCap.Round;
                pen.LineJoin = LineJoin.Round;
                g.DrawLines(pen, new[]
                {
                    new PointF(cx - 2f, cy - 4f),
                    new PointF(cx + 2.5f, cy),
                    new PointF(cx - 2f, cy + 4f)
                });
            }
        }

        protected override void OnRenderSeparator(ToolStripSeparatorRenderEventArgs e)
        {
            Color col = dark ? Color.FromArgb(36, 48, 68) : Color.FromArgb(222, 229, 238);
            int y = e.Item.Height / 2;
            using (var pen = new Pen(col, 1f))
                e.Graphics.DrawLine(pen, 12, y, e.Item.Width - 12, y);
        }
    }

    /* ================= WebView2 透明桌面窗口 ================= */
    internal class WidgetForm : Form,
        ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler,
        ICoreWebView2CreateCoreWebView2ControllerCompletedHandler,
        ICoreWebView2WebMessageReceivedEventHandler
    {
        private readonly HostConfig cfg;
        private readonly Action onExit;

        private ICoreWebView2Environment sharedEnv;
        private ICoreWebView2Controller controller;
        private ICoreWebView2 webview;
        private McpWindow mcpWin;
        private SettingsWindow settingsWin;
        private long msgToken;

        private System.Windows.Forms.Timer watchTimer;
        private System.Windows.Forms.Timer menuDismissTimer;
        private bool prevLBtn, prevRBtn, prevMBtn, prevEsc;
        private Font menuFont;
        private NotifyIcon tray;
        private ContextMenuStrip trayMenu;
        private ToolStripMenuItem lockMenuItem, autoStartMenuItem, modeCardItem, modePillItem, modePortraitItem, modeLandscapeItem;
        private Icon appIcon;
        private readonly List<ToolStripMenuItem> scaleMenuItems = new List<ToolStripMenuItem>();
        private readonly List<ToolStripMenuItem> themeMenuItems = new List<ToolStripMenuItem>();
        private readonly List<ToolStripMenuItem> opacityMenuItems = new List<ToolStripMenuItem>();

        private int monitorIndex;
        private string corner;
        private bool hasCustomPos;
        private int customX, customY;
        private double zoom;
        private double bgOpacity;
        private string mode;
        private string theme;
        private bool locked;
        private bool isDragging;
        private bool inputFocusActive;
        private double currentScale = 1.0;
        private int cardW = 400, cardH = 520;
        private bool wallMonitorPinned;
        private bool serverOnline;
        private volatile bool serviceChecking;
        private bool suspendedWeb;
        private DateTime occludedSince = DateTime.MinValue;

        private static bool IsWallMode(string m) { return m == "portrait" || m == "landscape"; }
        private bool IsWallMode() { return IsWallMode(mode); }

        public WidgetForm(HostConfig c, Action exitCallback)
        {
            cfg = c;
            onExit = exitCallback;
            monitorIndex = c.Monitor;
            corner = c.Corner;
            hasCustomPos = c.HasCustomPos;
            customX = c.CustomX;
            customY = c.CustomY;
            zoom = c.Scale;
            bgOpacity = c.Opacity;
            mode = c.Mode;
            theme = c.Theme;
            locked = c.Locked;

            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.Manual;
            BackColor = Color.Black; // DWM 透明玻璃合成下黑色 alpha=0 为全透明
            appIcon = AppIcon.Load();
            Icon = appIcon;

            Rectangle scr = TargetScreen();
            currentScale = Native.ScaleOf(scr);
            ComputeFallbackSize();
            Size = new Size(cardW, cardH);
        }

        private Rectangle TargetScreen()
        {
            var screens = Screen.AllScreens;
            if (IsWallMode())
                return screens[ResolveWallMonitor()].Bounds;
            return screens[ResolveMonitor()].Bounds;
        }

        private int ResolveMonitor()
        {
            var screens = Screen.AllScreens;
            if (monitorIndex >= 0 && monitorIndex < screens.Length) return monitorIndex;
            for (int i = 0; i < screens.Length; i++)
                if (screens[i].Primary) return i;
            return 0;
        }

        private int ResolveWallMonitor()
        {
            var screens = Screen.AllScreens;
            if (wallMonitorPinned && monitorIndex >= 0 && monitorIndex < screens.Length)
                return monitorIndex;
            if (mode == "portrait")
            {
                // 优先自动匹配竖屏（高 > 宽），如 24 寸 1440x2560 副屏
                for (int i = 0; i < screens.Length; i++)
                    if (screens[i].Bounds.Height > screens[i].Bounds.Width) return i;
            }
            else if (mode == "landscape")
            {
                // 优先自动匹配横屏（宽 >= 高），如主流 16:9 / 16:10 / 21:9 宽屏
                for (int i = 0; i < screens.Length; i++)
                    if (screens[i].Bounds.Width >= screens[i].Bounds.Height) return i;
            }
            return ResolveMonitor();
        }

        private void ComputeWallRect(out int x, out int y, out int w, out int h)
        {
            var scrObj = Screen.AllScreens[ResolveWallMonitor()];
            currentScale = Native.ScaleOf(scrObj.Bounds);
            Rectangle area = scrObj.WorkingArea;
            if (area.Width < 200 || area.Height < 200) area = scrObj.Bounds;
            bool compactArea = (mode == "landscape") && (area.Width <= 1480 || area.Height <= 860);
            int margin = compactArea
                ? Math.Max(8, (int)Math.Round(12 * currentScale))
                : Math.Max(14, (int)Math.Round(20 * currentScale));
            x = area.Left + margin;
            y = area.Top + margin;
            int minW = (mode == "landscape") ? 800 : 360;
            int minH = (mode == "landscape") ? 480 : 560;
            w = Math.Max(minW, area.Width - margin * 2);
            h = Math.Max(minH, area.Height - margin * 2);
        }

        private void ComputeFallbackSize()
        {
            if (IsWallMode())
            {
                int wx, wy, ww, wh;
                ComputeWallRect(out wx, out wy, out ww, out wh);
                cardW = ww;
                cardH = wh;
                return;
            }
            double cssW = (mode == "pill" ? 450 : 392) * zoom;
            double cssH = (mode == "pill" ? 68 : 535) * zoom;
            cardW = Math.Max(180, (int)Math.Ceiling(cssW * currentScale));
            cardH = Math.Max(56, (int)Math.Ceiling(cssH * currentScale));
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == Native.WM_MOUSEACTIVATE && !inputFocusActive)
            {
                m.Result = (IntPtr)Native.MA_NOACTIVATE;
                return;
            }
            base.WndProc(ref m);
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            AttachWindow();
            BuildTray();
            SystemEvents.DisplaySettingsChanged += OnDisplayChanged;
            StartWatchTimer();

            // 后台确保采集服务就绪，同时初始化 WebView2
            ThreadPool.QueueUserWorkItem(delegate
            {
                bool ok = Service.Ensure(cfg);
                try
                {
                    BeginInvoke((MethodInvoker)delegate
                    {
                        if (IsDisposed) return;
                        serverOnline = ok;
                        InitWebView2();
                    });
                }
                catch { }
            });
        }

        private void OnDisplayChanged(object sender, EventArgs e)
        {
            try
            {
                BeginInvoke((MethodInvoker)delegate
                {
                    if (IsDisposed) return;
                    currentScale = Native.ScaleOf(TargetScreen());
                    if (mode == "portrait" || mode == "landscape") ComputeFallbackSize();
                    PlaceWindow();
                    UpdateWebViewBounds();
                });
            }
            catch { }
        }

        private void AttachWindow()
        {
            IntPtr h = Handle;
            if (h == IntPtr.Zero) return;
            try
            {
                // 把 DWM 玻璃帧铺满整个客户区，使 WebView2 的透明像素直接透出桌面壁纸
                var m = new Native.MARGINS { Left = -1, Right = -1, Top = -1, Bottom = -1 };
                Native.DwmExtendFrameIntoClientArea(h, ref m);
                ApplyLockStyle();
                PlaceWindow();
                Dbg.Log("WebView2 宿主窗口 Attach 完成 mode=" + mode + " scale=" + zoom + " locked=" + locked);
            }
            catch (Exception ex)
            {
                Dbg.Log("AttachWindow 出错：" + ex.Message);
            }
        }

        private void ApplyLockStyle()
        {
            IntPtr h = Handle;
            if (h == IntPtr.Zero) return;
            IntPtr ex = Native.GetLong(h, Native.GWL_EXSTYLE);
            long exl = (long)ex | Native.WS_EX_TOOLWINDOW;
            if (inputFocusActive && !locked)
                exl &= ~Native.WS_EX_NOACTIVATE;
            else
                exl |= Native.WS_EX_NOACTIVATE;
            if (locked)
            {
                exl |= Native.WS_EX_LAYERED | Native.WS_EX_TRANSPARENT;
            }
            else
            {
                exl &= ~(Native.WS_EX_LAYERED | Native.WS_EX_TRANSPARENT);
            }
            Native.SetLong(h, Native.GWL_EXSTYLE, (IntPtr)exl);
            if (locked)
                Native.SetLayeredWindowAttributes(h, 0, 255, Native.LWA_ALPHA);
            Native.SetWindowPos(h, IntPtr.Zero, 0, 0, 0, 0,
                Native.SWP_NOMOVE | Native.SWP_NOSIZE | Native.SWP_NOZORDER |
                Native.SWP_NOACTIVATE | Native.SWP_FRAMECHANGED);
        }

        private void SetInputFocus(bool active)
        {
            if (locked) active = false;
            if (active) ResumeWeb();   // 用户要输入，先把挂起的渲染恢复回来
            if (inputFocusActive == active) return;
            inputFocusActive = active;
            ApplyLockStyle();
            if (active)
            {
                Native.SetForegroundWindow(Handle);
                if (controller != null)
                {
                    try { controller.MoveFocus(0); } catch { }
                }
            }
            else
            {
                PlaceWindow();
            }
        }

        /* ---------- WebView2 初始化 ---------- */
        private void InitWebView2()
        {
            try
            {
                // 默认落在 %LOCALAPPDATA%\DesktopDashboard\WebView2。
                // WEBVIEW2_USER_DATA_FOLDER 仅供隔离测试使用：多个实例并发时
                // 共用同一个数据目录会争抢单例锁，实测报 0x800700AA。
                string overrideDir = Environment.GetEnvironmentVariable("WEBVIEW2_USER_DATA_FOLDER");
                string userData = string.IsNullOrEmpty(overrideDir)
                    ? Path.Combine(
                        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                        "DesktopDashboard", "WebView2")
                    : overrideDir;
                Directory.CreateDirectory(userData);
                // 必须在 CreateCoreWebView2EnvironmentWithOptions 之前注入：
                // 仪表常处于未点击/锁定穿透状态，默认的 autoplay 策略会让语音播报被静默拦截。
                EnsureAutoplayArgs();
                int hr = Wv2Native.CreateCoreWebView2EnvironmentWithOptions(null, userData, IntPtr.Zero, this);
                if (hr < 0)
                {
                    Dbg.Log("CreateCoreWebView2Environment 失败 hr=0x" + hr.ToString("X"));
                }
            }
            catch (Exception ex)
            {
                Dbg.Log("InitWebView2 异常：" + ex.Message);
            }
        }

        /* 向 WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS 安全追加 --autoplay-policy。
         * WebView2 只在创建环境时读取该环境变量；已有值（可能是用户/别的工具写的）
         * 一律保留，只在缺少 autoplay 参数时追加，且保证不重复追加。 */
        private static void EnsureAutoplayArgs()
        {
            const string KEY = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS";
            const string FLAG = "--autoplay-policy=no-user-gesture-required";
            try
            {
                string cur = Environment.GetEnvironmentVariable(KEY);
                if (cur == null) cur = "";
                if (cur.IndexOf("--autoplay-policy", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    Dbg.Log("autoplay 参数已存在，保持原值：" + cur);
                    return;
                }
                string next = cur.Trim().Length == 0 ? FLAG : cur.TrimEnd() + " " + FLAG;
                Environment.SetEnvironmentVariable(KEY, next);
                Dbg.Log("已注入 autoplay 参数：" + next);
            }
            catch (Exception ex)
            {
                Dbg.Log("注入 autoplay 参数失败：" + ex.Message);
            }
        }

        void ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler.Invoke(
            int errorCode, ICoreWebView2Environment createdEnvironment)
        {
            if (errorCode < 0 || createdEnvironment == null)
            {
                Dbg.Log("WebView2 Environment 创建失败 hr=0x" + errorCode.ToString("X"));
                return;
            }
            try
            {
                sharedEnv = createdEnvironment;
                createdEnvironment.CreateCoreWebView2Controller(Handle, this);
            }
            catch (Exception ex)
            {
                Dbg.Log("CreateCoreWebView2Controller 异常：" + ex.Message);
            }
        }

        void ICoreWebView2CreateCoreWebView2ControllerCompletedHandler.Invoke(
            int errorCode, ICoreWebView2Controller createdController)
        {
            if (errorCode < 0 || createdController == null)
            {
                Dbg.Log("WebView2 Controller 创建失败 hr=0x" + errorCode.ToString("X"));
                return;
            }
            try
            {
                controller = createdController;
                webview = controller.get_CoreWebView2();

                // 关键：把 WebView2 背景设为完全透明 (A=0, R=0, G=0, B=0)
                var ctrl2 = controller as ICoreWebView2Controller2;
                if (ctrl2 != null)
                {
                    ctrl2.put_DefaultBackgroundColor(new COREWEBVIEW2_COLOR { A = 0, R = 0, G = 0, B = 0 });
                }

                var settings = webview.get_Settings();
                settings.put_IsScriptEnabled(1);
                settings.put_IsWebMessageEnabled(1);
                settings.put_AreDefaultContextMenusEnabled(0);
                settings.put_IsStatusBarEnabled(0);
                settings.put_IsZoomControlEnabled(0);
                settings.put_AreDefaultScriptDialogsEnabled(0);

                webview.add_WebMessageReceived(this, out msgToken);
                controller.put_IsVisible(1);
                UpdateWebViewBounds();

                string targetUrl = BuildWidgetUrl();
                Dbg.Log("WebView2 导航：" + targetUrl);
                webview.Navigate(targetUrl);
            }
            catch (Exception ex)
            {
                Dbg.Log("WebView2 初始化回调异常：" + ex.Message);
            }
        }

        private string BuildWidgetUrl()
        {
            // portrait 和 landscape 模式都使用 portrait.html，card/pill 使用 widget.html
            string pageName = (mode == "portrait" || mode == "landscape") ? "portrait.html" : "widget.html";
            string api = Service.CurrentApi(cfg);
            string qs = "?host=1&mode=" + mode +
                        "&theme=" + theme +
                        "&scale=" + zoom.ToString("0.##", CultureInfo.InvariantCulture) +
                        "&opacity=" + bgOpacity.ToString("0.##", CultureInfo.InvariantCulture) +
                        "&locked=" + (locked ? "1" : "0") +
                        "&autostart=" + (AutoStart.IsEnabled() ? "1" : "0") +
                        "&api=" + Uri.EscapeDataString(api) +
                        (cfg.ForceDemo ? "&demo=1" : "");
            bool live = !cfg.ForceDemo && QuickLive();
            serverOnline = live;
            if (live)
                return Service.CurrentApi(cfg) + "/" + pageName + qs;
            string localHtml = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, pageName);
            return new Uri(localHtml).AbsoluteUri + qs;
        }

        private void UpdateWebViewBounds()
        {
            if (controller == null) return;
            try
            {
                controller.put_Bounds(new Native.RECT { Left = 0, Top = 0, Right = cardW, Bottom = cardH });
                controller.NotifyParentWindowPositionChanged();
            }
            catch { }
        }

        private static string EscapeJsonStr(string s)
        {
            if (string.IsNullOrEmpty(s)) return "";
            return s.Replace("\\", "\\\\")
                    .Replace("\"", "\\\"")
                    .Replace("\r", "\\r")
                    .Replace("\n", "\\n")
                    .Replace("\t", "\\t");
        }

        private string BuildHostStateJson()
        {
            var screens = Screen.AllScreens;
            int activeMon = IsWallMode() ? ResolveWallMonitor() : ResolveMonitor();
            var sb = new StringBuilder();
            sb.Append("{\"type\":\"state\",\"mode\":\"").Append(EscapeJsonStr(mode)).Append("\"");
            sb.Append(",\"theme\":\"").Append(EscapeJsonStr(theme)).Append("\"");
            sb.Append(",\"scale\":").Append(zoom.ToString("0.##", CultureInfo.InvariantCulture));
            sb.Append(",\"opacity\":").Append(bgOpacity.ToString("0.##", CultureInfo.InvariantCulture));
            sb.Append(",\"locked\":").Append(locked ? "true" : "false");
            sb.Append(",\"autostart\":").Append(AutoStart.IsEnabled() ? "true" : "false");
            sb.Append(",\"auto_start_service\":").Append(cfg.AutoStartService ? "true" : "false");
            sb.Append(",\"monitor\":").Append(activeMon);
            sb.Append(",\"corner\":\"").Append(EscapeJsonStr(corner)).Append("\"");
            sb.Append(",\"monitors\":[");
            for (int i = 0; i < screens.Length; i++)
            {
                if (i > 0) sb.Append(",");
                Rectangle b = screens[i].Bounds;
                bool isPrimary = screens[i].Primary;
                string label = "显示器 " + (i + 1) + " (" + b.Width + "×" + b.Height + (isPrimary ? " · 主屏" : "") + ")";
                sb.Append("{\"index\":").Append(i)
                  .Append(",\"label\":\"").Append(EscapeJsonStr(label)).Append("\"")
                  .Append(",\"primary\":").Append(isPrimary ? "true" : "false")
                  .Append(",\"w\":").Append(b.Width)
                  .Append(",\"h\":").Append(b.Height).Append("}");
            }
            sb.Append("]}");
            return sb.ToString();
        }

        internal void PushStateToSettings()
        {
            if (settingsWin == null || settingsWin.IsDisposed) return;
            try { settingsWin.PostJson(BuildHostStateJson()); }
            catch { }
        }

        private void PushStateToWeb()
        {
            try
            {
                string json = BuildHostStateJson();
                if (webview != null) webview.PostWebMessageAsJson(json);
                if (settingsWin != null && !settingsWin.IsDisposed) settingsWin.PostJson(json);
            }
            catch { }
        }

        /* ---------- 接收来自 widget.html 的交互消息 ---------- */
        void ICoreWebView2WebMessageReceivedEventHandler.Invoke(
            ICoreWebView2 sender, ICoreWebView2WebMessageReceivedEventArgs args)
        {
            try
            {
                string raw = args.get_WebMessageAsJson();
                var d = JsonUtil.Parse(raw);
                if (d == null) return;
                HandleWebMessage(d, false);
            }
            catch (Exception ex)
            {
                Dbg.Log("处理 WebMessage 出错：" + ex.Message);
            }
        }

        /// <summary>
        /// 统一处理来自 WebView 的配置类消息。
        /// pushToWeb=true 时把新状态回推给 widget.html —— 设置中心 SettingsWindow 里
        /// 改完配置需要让小组件同步刷新，而 widget.html 自己发起的改动无需回推。
        /// </summary>
        internal void HandleWebMessage(Dictionary<string, object> d, bool pushToWeb)
        {
            if (d == null) return;
            try
            {
                string type = JsonUtil.Str(d, "type", "");

                if (type == "drag_start" && !locked && !IsWallMode())
                {
                    BeginInvoke((MethodInvoker)DoNativeDrag);
                }
                else if (type == "resize" && !IsWallMode())
                {
                    // widget.html 传的是 CSS 像素，乘以当前屏幕 DPI 得到物理像素窗口大小
                    double cssW = JsonUtil.Num(d, "w", 0);
                    double cssH = JsonUtil.Num(d, "h", 0);
                    if (cssW > 40 && cssH > 20)
                    {
                        int nw = (int)Math.Ceiling(cssW * currentScale);
                        int nh = (int)Math.Ceiling(cssH * currentScale);
                        if (Math.Abs(nw - cardW) > 1 || Math.Abs(nh - cardH) > 1)
                        {
                            cardW = nw;
                            cardH = nh;
                            PlaceWindow();
                            UpdateWebViewBounds();
                        }
                        // 拖拽 resize 也要把尺寸换算回连续 scale 一起落盘，
                        // 否则重启后 ComputeFallbackSize() 会按旧 zoom 把窗口弹回去。
                        //
                        // 换算注意：widget.html 的 notifySize() 发的是
                        // getBoundingClientRect() + 固定 24px 补白，而 .stage 上有
                        // transform:scale(--zoom) —— 也就是尺寸已乘过 zoom、补白没乘。
                        // 且 .card 只有宽固定(368px)、高随内容变；.pill 只有高固定(42px)、
                        // 宽随内容变。所以两个轴里只有一个可信，宽高平均会被噪声轴带偏。
                        // 这里分别按两个轴反算，取「更接近当前 zoom」的那个作为结果，
                        // 天然选中长度固定的那一轴，避免单边误差。
                        double baseW = (mode == "pill") ? 450.0 : 392.0;
                        double baseH = (mode == "pill") ? 68.0 : 535.0;
                        double byW = cssW / baseW;
                        double byH = cssH / baseH;
                        double pick = (Math.Abs(byW - zoom) <= Math.Abs(byH - zoom)) ? byW : byH;
                        double newZoom = HostConfig.ClampScale(pick);
                        if (Math.Abs(newZoom - zoom) >= 0.05)
                        {
                            zoom = newZoom;
                            PersistConfig();
                            SyncMenuChecks();
                        }
                    }
                }
                else if (type == "focus_input")
                {
                    bool active = JsonUtil.Num(d, "active", 0) != 0;
                    BeginInvoke((MethodInvoker)delegate { SetInputFocus(active); });
                }
                else if (type == "set_mode")
                {
                    SetMode(JsonUtil.Str(d, "mode", "card"), pushToWeb);
                }
                else if (type == "set_scale")
                {
                    SetScale(JsonUtil.Num(d, "scale", 1.0), pushToWeb);
                }
                else if (type == "set_opacity")
                {
                    SetOpacity(JsonUtil.Num(d, "opacity", 0.85), pushToWeb);
                }
                else if (type == "set_theme")
                {
                    SetTheme(JsonUtil.Str(d, "theme", "dark"), pushToWeb);
                }
                else if (type == "toggle_lock")
                {
                    ToggleLock();
                }
                else if (type == "toggle_autostart")
                {
                    BeginInvoke((MethodInvoker)ToggleAutoStart);
                }
                else if (type == "set_autostart")
                {
                    // JsonUtil.Num 已兼容 bool（true → 1），settings.html 直接发 true/false 也能识别
                    bool en = JsonUtil.Num(d, "enabled", 0) != 0;
                    BeginInvoke((MethodInvoker)delegate { SetAutoStart(en); });
                }
                else if (type == "request_state")
                {
                    BeginInvoke((MethodInvoker)delegate
                    {
                        if (pushToWeb) PushStateToSettings();
                        else PushStateToWeb();
                    });
                }
                else if (type == "set_monitor")
                {
                    int idx = (int)JsonUtil.Num(d, "monitor", -1);
                    BeginInvoke((MethodInvoker)delegate { SetMonitor(idx); });
                }
                else if (type == "set_corner")
                {
                    string c = JsonUtil.Str(d, "corner", "");
                    BeginInvoke((MethodInvoker)delegate { SetCorner(c); });
                }
                else if (type == "set_auto_start_service")
                {
                    bool en = JsonUtil.Num(d, "enabled", 1) != 0;
                    BeginInvoke((MethodInvoker)delegate
                    {
                        cfg.AutoStartService = en;
                        PersistConfig();
                        PushStateToWeb();
                    });
                }
                else if (type == "context_menu" && trayMenu != null)
                {
                    Point pt = Cursor.Position;
                    BeginInvoke((MethodInvoker)delegate { ShowContextMenuAt(pt); });
                }
                else if (type == "open_mcp")
                {
                    BeginInvoke((MethodInvoker)delegate { OpenSettingsWindow("messaging"); });
                }
                else if (type == "open_settings")
                {
                    string sec = SanitizeSectionId(JsonUtil.Str(d, "sec", ""));
                    BeginInvoke((MethodInvoker)delegate { OpenSettingsWindow(sec); });
                }
                else if (type == "open_url")
                {
                    string url = JsonUtil.Str(d, "url", "");
                    if (url.StartsWith("http://") || url.StartsWith("https://")) OpenUrl(url);
                }
            }
            catch (Exception ex)
            {
                Dbg.Log("处理 WebMessage 出错：" + ex.Message);
            }
        }

        private void DoNativeDrag()
        {
            if (locked || isDragging || IsDisposed) return;
            isDragging = true;
            try
            {
                Native.ReleaseCapture();
                Native.SendMessage(Handle, Native.WM_NCLBUTTONDOWN, (IntPtr)Native.HTCAPTION, IntPtr.Zero);
            }
            finally
            {
                isDragging = false;
            }

            Native.RECT r;
            if (Native.GetWindowRect(Handle, out r))
            {
                int cx = r.Left + cardW / 2;
                int cy = r.Top + cardH / 2;
                var screens = Screen.AllScreens;
                int landed = ResolveMonitor();
                for (int i = 0; i < screens.Length; i++)
                {
                    if (screens[i].Bounds.Contains(cx, cy)) { landed = i; break; }
                }
                monitorIndex = landed;
                currentScale = Native.ScaleOf(screens[landed].Bounds);
                hasCustomPos = true;
                customX = r.Left;
                customY = r.Top;
                ClampCustomPos();
                PersistConfig();
                PlaceWindow();
                UpdateWebViewBounds();
            }
        }

        /* ---------- 位置与桌面层 Z 序 ---------- */
        private void ClampCustomPos()
        {
            Rectangle vs = SystemInformation.VirtualScreen;
            int minX = vs.Left, minY = vs.Top;
            int maxX = Math.Max(minX, vs.Right - cardW);
            int maxY = Math.Max(minY, vs.Bottom - cardH);
            if (customX < minX) customX = minX;
            if (customX > maxX) customX = maxX;
            if (customY < minY) customY = minY;
            if (customY > maxY) customY = maxY;
        }

        private void TargetPos(out int x, out int y)
        {
            if (IsWallMode())
            {
                int ww, wh;
                ComputeWallRect(out x, out y, out ww, out wh);
                cardW = ww;
                cardH = wh;
                return;
            }
            if (hasCustomPos)
            {
                ClampCustomPos();
                x = customX; y = customY;
                return;
            }
            Rectangle scr = TargetScreen();
            int margin = Math.Max(8, (int)(12 * currentScale));
            switch (corner)
            {
                case "tl": x = scr.Left + margin; y = scr.Top + margin; break;
                case "bl": x = scr.Left + margin; y = scr.Bottom - cardH - margin; break;
                case "br": x = scr.Right - cardW - margin; y = scr.Bottom - cardH - margin; break;
                default: x = scr.Right - cardW - margin; y = scr.Top + margin; break;
            }
        }

        private void PlaceWindow()
        {
            IntPtr h = Handle;
            if (h == IntPtr.Zero) return;
            int x, y;
            TargetPos(out x, out y);
            uint flags = Native.SWP_NOACTIVATE | Native.SWP_SHOWWINDOW;

            bool ok = false;
            for (int attempt = 0; attempt < 3 && !ok; attempt++)
            {
                ok = PlaceAboveDesktop(h, x, y, flags);
                if (!ok) Thread.Sleep(120);
            }
            if (!ok)
                Native.SetWindowPos(h, IntPtr.Zero, x, y, cardW, cardH, flags);
            UpdateWebViewBounds();
        }

        private bool PlaceAboveDesktop(IntPtr h, int x, int y, uint flags)
        {
            IntPtr pg = Native.FindProgman();
            if (pg == IntPtr.Zero) return false;
            var order = new List<IntPtr>();
            Native.EnumWindows(delegate(IntPtr w, IntPtr l) { order.Add(w); return true; }, IntPtr.Zero);
            int desk = order.IndexOf(pg);
            if (desk <= 0) return false;
            int floor = Math.Max(0, desk - 15);
            for (int i = desk - 1; i >= floor; i--)
            {
                IntPtr cand = order[i];
                if (cand == h) continue;
                if (!Native.SetWindowPos(h, cand, x, y, cardW, cardH, flags)) continue;
                if (AboveDesktop()) return true;
            }
            return false;
        }

        private bool InPlace()
        {
            if (inputFocusActive) return true;
            IntPtr h = Handle;
            if (h == IntPtr.Zero) return true;
            int x, y;
            TargetPos(out x, out y);
            Native.RECT r;
            if (!Native.GetWindowRect(h, out r)) return true;
            if (Math.Abs(r.Left - x) > 2 || Math.Abs(r.Top - y) > 2) return false;
            if (IsWallMode() && (Math.Abs((r.Right - r.Left) - cardW) > 4 || Math.Abs((r.Bottom - r.Top) - cardH) > 4))
                return false;
            return AboveDesktop();
        }

        private bool AboveDesktop()
        {
            IntPtr h = Handle;
            IntPtr pg = Native.FindProgman();
            if (h == IntPtr.Zero || pg == IntPtr.Zero) return true;
            int idx = 0, mine = -1, desk = -1;
            Native.EnumWindows(delegate(IntPtr w, IntPtr l)
            {
                if (w == h) mine = idx;
                if (w == pg) desk = idx;
                idx++;
                return true;
            }, IntPtr.Zero);
            if (mine < 0 || desk < 0) return true;
            return mine < desk;
        }

        private void StartWatchTimer()
        {
            watchTimer = new System.Windows.Forms.Timer { Interval = 3000 };
            watchTimer.Tick += delegate
            {
                if (isDragging) return;
                IntPtr h = Handle;
                if (h == IntPtr.Zero || !Native.IsWindow(h)) return;
                if (!InPlace()) PlaceWindow();
                OcclusionTick();
                ServiceWatchTick();
            };
            watchTimer.Start();
        }

        /* ---------- 遮挡挂起（省电 / 省内存） ----------
         * 目标：锁定状态且窗口被遮挡超过 30 秒后，让 WebView2 停止渲染以省 CPU/内存；
         * 鼠标移回或解锁时立即恢复。
         *
         * 为什么不用 webview.TrySuspendAsync()：它定义在 ICoreWebView2_3 上，
         * 而本项目手写的 COM 声明只有 ICoreWebView2（v1）与 ICoreWebView2Controller2，
         * ComImport 不支持接口继承，要用就得把 v1 的 33 个槽 + _2 的 3 个 + _3 的 3 个
         * 全部按顺序重抄一遍 —— 抄错一个槽位就是调用错位（崩溃或乱调方法），
         * 风险远大于收益。改用 v1 里稳定的 controller.put_IsVisible(0/1)：
         * 这正是 TrySuspend 的前置条件（文档要求 IsVisible 为 false），
         * 渲染进程会随之停止绘制该 WebView，达到同样的省资源目的，且有回退保证。
         */
        private void OcclusionTick()
        {
            try
            {
                if (IsWallMode()) return;
                if (controller == null) return;
                if (suspendedWeb) { if (ShouldStaySuspended()) return; ResumeWeb(); return; }
                if (!ShouldStaySuspended())
                {
                    occludedSince = DateTime.MinValue;
                    return;
                }
                if (occludedSince == DateTime.MinValue) { occludedSince = DateTime.Now; return; }
                if ((DateTime.Now - occludedSince).TotalSeconds >= 30.0) TrySuspendWeb();
            }
            catch { }
        }

        private bool ShouldStaySuspended()
        {
            IntPtr h = Handle;
            if (h == IntPtr.Zero || !Native.IsWindow(h)) return false;
            if (!locked) return false;           // 解锁即可交互，绝不挂起
            if (inputFocusActive) return false;  // 正在输入，绝不挂起
            if (isDragging) return false;
            // 鼠标停在窗口上，说明用户正要操作
            if (WindowContainsCursor(h)) return false;
            return !Native.IsWindowVisible(h);
        }

        private bool WindowContainsCursor(IntPtr h)
        {
            Point p = Cursor.Position;
            Native.RECT r;
            if (!Native.GetWindowRect(h, out r)) return false;
            return p.X >= r.Left && p.X <= r.Right && p.Y >= r.Top && p.Y <= r.Bottom;
        }

        /// <summary>失败安全：任何异常都静默，最多退回「不挂起」的原行为。</summary>
        private void TrySuspendWeb()
        {
            if (suspendedWeb || controller == null) return;
            try
            {
                controller.put_IsVisible(0);
                suspendedWeb = true;
                Dbg.Log("窗口遮挡超过 30 秒，已暂停 WebView2 渲染以省资源");
            }
            catch (Exception ex)
            {
                suspendedWeb = false;
                Dbg.Log("挂起 WebView2 失败（已忽略）：" + ex.Message);
            }
            finally
            {
                occludedSince = DateTime.MinValue;
            }
        }

        /// <summary>恢复渲染。put_IsVisible(1) 幂等，可放心重复调用。</summary>
        private void ResumeWeb()
        {
            if (!suspendedWeb) return;
            suspendedWeb = false;
            occludedSince = DateTime.MinValue;
            try
            {
                if (controller != null) controller.put_IsVisible(1);
                Dbg.Log("已恢复 WebView2 渲染");
            }
            catch { }
        }

        /// <summary>
        /// 服务看门狗：每 3 秒探测一次采集服务。
        /// 此前 server.py 死后没有任何机制把它拉回来，宿主会带着一个死掉的
        /// http 地址一直跑到重启，用户看到的永远是 Chromium 的"无法访问此页面"。
        /// </summary>
        private void ServiceWatchTick()
        {
            if (cfg.ForceDemo) return;
            if (serviceChecking) return;
            serviceChecking = true;
            bool wasOnline = serverOnline;
            ThreadPool.QueueUserWorkItem(delegate
            {
                bool recovered = false;
                bool online = false;
                try
                {
                    recovered = Service.WatchTick(cfg, wasOnline);
                    online = recovered || Service.Probe(cfg, 900);
                }
                catch { }
                try
                {
                    BeginInvoke((MethodInvoker)delegate
                    {
                        serviceChecking = false;
                        bool changed = (online != serverOnline);
                        serverOnline = online;
                        if (recovered && changed)
                        {
                            Dbg.Log("采集服务已恢复，重新载入界面：" + Service.CurrentApi(cfg));
                            ReloadWeb();
                        }
                        else if (changed)
                        {
                            Dbg.Log(online ? "采集服务已上线" : "采集服务离线，界面切换到本地兜底页");
                            ReloadWeb();
                        }
                    });
                }
                catch { serviceChecking = false; }
            });
        }

        /* ---------- 托盘与右键菜单 ---------- */
        private static bool IsKeyDown(int vk)
        {
            return (Native.GetAsyncKeyState(vk) & 0x8000) != 0;
        }

        private static bool PointInMenuTree(ToolStripDropDown menu, Point pt)
        {
            if (menu == null || !menu.Visible) return false;
            if (menu.Bounds.Contains(pt)) return true;
            for (int i = 0; i < menu.Items.Count; i++)
            {
                var mi = menu.Items[i] as ToolStripMenuItem;
                if (mi != null && mi.HasDropDownItems && mi.DropDown != null && mi.DropDown.Visible)
                {
                    if (PointInMenuTree(mi.DropDown, pt)) return true;
                }
            }
            return false;
        }

        private void StartMenuDismissWatch()
        {
            prevLBtn = IsKeyDown(0x01);
            prevRBtn = IsKeyDown(0x02);
            prevMBtn = IsKeyDown(0x04);
            prevEsc = IsKeyDown(0x1B);
            if (menuDismissTimer == null)
            {
                menuDismissTimer = new System.Windows.Forms.Timer { Interval = 25 };
                menuDismissTimer.Tick += delegate
                {
                    if (trayMenu == null || !trayMenu.Visible)
                    {
                        menuDismissTimer.Stop();
                        return;
                    }
                    bool l = IsKeyDown(0x01);
                    bool r = IsKeyDown(0x02);
                    bool m = IsKeyDown(0x04);
                    bool esc = IsKeyDown(0x1B);

                    bool escPressed = esc && !prevEsc;
                    bool clickPressed = (l && !prevLBtn) || (r && !prevRBtn) || (m && !prevMBtn);

                    prevLBtn = l; prevRBtn = r; prevMBtn = m; prevEsc = esc;

                    if (escPressed)
                    {
                        trayMenu.Close(ToolStripDropDownCloseReason.Keyboard);
                        return;
                    }
                    if (clickPressed && !PointInMenuTree(trayMenu, Cursor.Position))
                    {
                        trayMenu.Close(ToolStripDropDownCloseReason.AppClicked);
                    }
                };
            }
            menuDismissTimer.Start();
        }

        private void StopMenuDismissWatch()
        {
            if (menuDismissTimer != null) menuDismissTimer.Stop();
        }

        private void ShowContextMenuAt(Point pt)
        {
            if (trayMenu == null || IsDisposed) return;
            if (trayMenu.Visible)
                trayMenu.Close(ToolStripDropDownCloseReason.AppClicked);
            ApplyMenuTheme();
            SyncMenuChecks();
            trayMenu.Show(pt);
            Native.ApplyMenuWindowStyle(trayMenu.Handle, theme != "frost");
            Native.SetForegroundWindow(trayMenu.Handle);
            StartMenuDismissWatch();
        }

        private void StyleDropDown(ToolStripDropDown dd)
        {
            if (dd == null) return;
            var ddm = dd as ToolStripDropDownMenu;
            if (ddm != null) ddm.ShowImageMargin = true;
            dd.Padding = new Padding(4, 6, 4, 6);
            dd.DropShadowEnabled = true;
            if (menuFont != null) dd.Font = menuFont;
            dd.Opened += delegate
            {
                Native.ApplyMenuWindowStyle(dd.Handle, theme != "frost");
            };
            for (int i = 0; i < dd.Items.Count; i++)
            {
                var item = dd.Items[i];
                if (item is ToolStripSeparator)
                {
                    item.Margin = new Padding(0, 3, 0, 3);
                }
                else
                {
                    item.AutoSize = true;
                    item.Padding = new Padding(6, 5, 14, 5);
                    if (menuFont != null) item.Font = menuFont;
                    var mi = item as ToolStripMenuItem;
                    if (mi != null && mi.HasDropDownItems)
                        StyleDropDown(mi.DropDown);
                }
            }
        }

        private void ApplyMenuTheme()
        {
            if (trayMenu == null) return;
            trayMenu.Renderer = new DashboardMenuRenderer(theme);
            if (trayMenu.IsHandleCreated)
                Native.ApplyMenuWindowStyle(trayMenu.Handle, theme != "frost");
        }

        private void BuildTray()
        {
            try
            {
                tray = new NotifyIcon
                {
                    Icon = appIcon ?? AppIcon.Load(),
                    Text = "桌面仪表 · WebView2 桌面小组件"
                };
                menuFont = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Regular);
                trayMenu = new ContextMenuStrip();
                trayMenu.Opened += delegate { StartMenuDismissWatch(); };
                trayMenu.Closed += delegate { StopMenuDismissWatch(); };

                trayMenu.Items.Add("✦  一键管理 Agent MCP…", null, delegate { OpenSettingsWindow("messaging"); });
                trayMenu.Items.Add("⚙  设置…", null, delegate { OpenSettingsWindow(""); });
                trayMenu.Items.Add("↗  打开全屏仪表盘", null, delegate { OpenUrl(Service.CurrentApi(cfg) + "/"); });
                trayMenu.Items.Add("▤  打开程序目录", null, delegate { OpenUrl(AppDomain.CurrentDomain.BaseDirectory); });
                trayMenu.Items.Add(new ToolStripSeparator());

                var modeMenu = new ToolStripMenuItem("◫  显示形态");
                modePortraitItem = new ToolStripMenuItem("竖屏中控墙（24寸副屏）");
                modePortraitItem.Click += delegate { SetMode("portrait", true); };
                modeCardItem = new ToolStripMenuItem("完整卡片（紧凑）");
                modeCardItem.Click += delegate { SetMode("card", true); };
                modePillItem = new ToolStripMenuItem("迷你胶囊（紧凑贴边）");
                modePillItem.Click += delegate { SetMode("pill", true); };
                modeLandscapeItem = new ToolStripMenuItem("横屏中控墙（宽屏自适应）");
                modeLandscapeItem.Click += delegate { SetMode("landscape", true); };
                modeMenu.DropDownItems.Add(modePortraitItem);
                modeMenu.DropDownItems.Add(modeCardItem);
                modeMenu.DropDownItems.Add(modePillItem);
                modeMenu.DropDownItems.Add(modeLandscapeItem);
                trayMenu.Items.Add(modeMenu);

                var sizeMenu = new ToolStripMenuItem("⊞  显示尺寸 / 缩放（快捷档）");
                scaleMenuItems.Clear();
                for (int i = 0; i < HostConfig.ScalePresets.Length; i++)
                {
                    double preset = HostConfig.ScalePresets[i];
                    var item = new ToolStripMenuItem(HostConfig.ScaleLabels[i]) { Tag = preset };
                    item.Click += delegate { SetScale(preset, true); };
                    sizeMenu.DropDownItems.Add(item);
                    scaleMenuItems.Add(item);
                }
                sizeMenu.DropDownItems.Add(new ToolStripSeparator());
                sizeMenu.DropDownItems.Add("缩放 +5%", null, delegate { StepScale(1); });
                sizeMenu.DropDownItems.Add("缩放 -5%", null, delegate { StepScale(-1); });
                sizeMenu.DropDownItems.Add(new ToolStripSeparator());
                sizeMenu.DropDownItems.Add("放大一档", null, delegate { StepScale(1); });
                sizeMenu.DropDownItems.Add("缩小一档", null, delegate { StepScale(-1); });
                trayMenu.Items.Add(sizeMenu);

                var themeMenu = new ToolStripMenuItem("◈  外观主题");
                themeMenuItems.Clear();
                for (int i = 0; i < HostConfig.ThemeIds.Length; i++)
                {
                    string tid = HostConfig.ThemeIds[i];
                    var item = new ToolStripMenuItem(HostConfig.ThemeLabels[i]) { Tag = tid };
                    item.Click += delegate { SetTheme(tid, true); };
                    themeMenu.DropDownItems.Add(item);
                    themeMenuItems.Add(item);
                }
                trayMenu.Items.Add(themeMenu);

                var opMenu = new ToolStripMenuItem("◐  背景透明度");
                opacityMenuItems.Clear();
                for (int i = 0; i < HostConfig.OpacityPresets.Length; i++)
                {
                    double op = HostConfig.OpacityPresets[i];
                    var item = new ToolStripMenuItem(HostConfig.OpacityLabels[i]) { Tag = op };
                    item.Click += delegate { SetOpacity(op, true); };
                    opMenu.DropDownItems.Add(item);
                    opacityMenuItems.Add(item);
                }
                trayMenu.Items.Add(opMenu);

                lockMenuItem = new ToolStripMenuItem("◎  锁定位置（点击穿透）");
                lockMenuItem.Click += delegate { ToggleLock(); };
                trayMenu.Items.Add(lockMenuItem);

                autoStartMenuItem = new ToolStripMenuItem("▷  开机自启动");
                autoStartMenuItem.Click += delegate { ToggleAutoStart(); };
                trayMenu.Items.Add(autoStartMenuItem);

                trayMenu.Items.Add(new ToolStripSeparator());
                trayMenu.Items.Add("⇄  换到下一块屏", null, delegate { NextMonitor(); });
                trayMenu.Items.Add("◰  吸附到下一角落", null, delegate { NextCorner(); });
                trayMenu.Items.Add("↻  重新加载界面", null, delegate { ReloadWeb(); });
                trayMenu.Items.Add("⟳  重启采集服务", null, delegate { RestartService(true); });
                trayMenu.Items.Add(new ToolStripSeparator());
                var exitItem = new ToolStripMenuItem("✕  退出") { Tag = "danger" };
                exitItem.Click += delegate
                {
                    if (onExit != null) onExit();
                    else Application.Exit();
                };
                trayMenu.Items.Add(exitItem);

                StyleDropDown(trayMenu);
                ApplyMenuTheme();
                SyncMenuChecks();
                tray.ContextMenuStrip = trayMenu;
                tray.DoubleClick += delegate { OpenUrl(Service.CurrentApi(cfg) + "/"); };
                tray.Visible = true;
            }
            catch { }
        }

        private void SyncMenuChecks()
        {
            if (lockMenuItem != null) lockMenuItem.Checked = locked;
            if (autoStartMenuItem != null) autoStartMenuItem.Checked = AutoStart.IsEnabled();
            if (modePortraitItem != null) modePortraitItem.Checked = (mode == "portrait");
            if (modeCardItem != null) modeCardItem.Checked = (mode == "card");
            if (modePillItem != null) modePillItem.Checked = (mode == "pill");
            if (modeLandscapeItem != null) modeLandscapeItem.Checked = (mode == "landscape");
            for (int i = 0; i < scaleMenuItems.Count; i++)
                scaleMenuItems[i].Checked = Math.Abs((double)scaleMenuItems[i].Tag - zoom) < 0.03;
            for (int i = 0; i < themeMenuItems.Count; i++)
                themeMenuItems[i].Checked = ((string)themeMenuItems[i].Tag == theme);
            for (int i = 0; i < opacityMenuItems.Count; i++)
                opacityMenuItems[i].Checked = Math.Abs((double)opacityMenuItems[i].Tag - bgOpacity) < 0.03;
        }

        private void PersistConfig()
        {
            cfg.Monitor = monitorIndex;
            cfg.Corner = corner;
            cfg.HasCustomPos = hasCustomPos;
            cfg.CustomX = customX;
            cfg.CustomY = customY;
            cfg.Scale = zoom;
            cfg.Opacity = bgOpacity;
            cfg.Mode = mode;
            cfg.Theme = theme;
            cfg.Locked = locked;
            cfg.SaveState();
        }

        private void SetMode(string newMode, bool pushToWeb)
        {
            // 规范化 mode：portrait/landscape（壁挂模式）或 card/pill（紧凑模式）
            string m;
            if (newMode == "landscape" || newMode == "portrait")
                m = newMode;  // 壁挂模式
            else if (newMode == "pill")
                m = "pill";   // 紧凑胶囊
            else
                m = "card";   // 默认紧凑卡片

            if (m == mode) return;

            // 判断是否跨越 壁挂模式（portrait/landscape）与 紧凑模式（card/pill）的边界
            bool wasWallMode = IsWallMode(mode);
            bool isWallMode = IsWallMode(m);
            bool modeChanged = (wasWallMode != isWallMode);

            if (inputFocusActive) SetInputFocus(false);
            if (isWallMode) wallMonitorPinned = false;
            mode = m;
            PersistConfig();
            SyncMenuChecks();

            if (modeChanged)
            {
                // 壁挂 ↔ 紧凑 切换：需要完整重载前端
                currentScale = Native.ScaleOf(TargetScreen());
                ComputeFallbackSize();
                PlaceWindow();
                UpdateWebViewBounds();
                ReloadWeb();
            }
            else if (isWallMode)
            {
                // portrait ↔ landscape 切换：立即按新方向切屏/重算尺寸并同步前端状态
                currentScale = Native.ScaleOf(TargetScreen());
                ComputeFallbackSize();
                PlaceWindow();
                UpdateWebViewBounds();
                PushStateToWeb();
            }
            else if (pushToWeb)
            {
                // card ↔ pill：仅推送状态
                PushStateToWeb();
            }
        }

        private void SetScale(double newScale, bool pushToWeb)
        {
            double clamped = HostConfig.ClampScale(newScale);
            if (Math.Abs(clamped - zoom) < 0.001) return;
            zoom = clamped;
            PersistConfig();
            SyncMenuChecks();
            if (pushToWeb) PushStateToWeb();
        }

        /// <summary>
        /// 按 0.05 步进增减缩放（托盘「缩放 +5% / -5%」）。
        /// 旧实现是按「跳到相邻预设」写的，连续缩放下已经没有意义，
        /// 改成在当前 zoom 上直接叠 0.05 的整数倍。
        /// </summary>
        private void StepScale(int delta)
        {
            SetScale(HostConfig.ClampScale(zoom + delta * 0.05), true);
        }

        private void SetTheme(string newTheme, bool pushToWeb)
        {
            if (Array.IndexOf(HostConfig.ThemeIds, newTheme) < 0 || newTheme == theme) return;
            theme = newTheme;
            PersistConfig();
            ApplyMenuTheme();
            SyncMenuChecks();
            if (pushToWeb) PushStateToWeb();
        }

        private void SetOpacity(double raw, bool pushToWeb)
        {
            double op = HostConfig.NormalizeOpacity(raw);
            if (Math.Abs(op - bgOpacity) < 0.005) return;
            bgOpacity = op;
            PersistConfig();
            SyncMenuChecks();
            if (pushToWeb) PushStateToWeb();
        }

        private void ToggleLock()
        {
            locked = !locked;
            ResumeWeb();   // 解锁后要能立刻交互，挂起状态必须解除
            ApplyLockStyle();
            PersistConfig();
            SyncMenuChecks();
            PushStateToWeb();
        }

        private void ToggleAutoStart()
        {
            SetAutoStart(!AutoStart.IsEnabled());
        }

        private void SetAutoStart(bool enable)
        {
            AutoStart.SetEnabled(enable);
            SyncMenuChecks();
            PushStateToWeb();
        }

        private static string SanitizeSectionId(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return "";
            var sb = new StringBuilder();
            for (int i = 0; i < raw.Length && sb.Length < 24; i++)
            {
                char ch = raw[i];
                if ((ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') || ch == '_' || ch == '-')
                    sb.Append(ch);
            }
            return sb.ToString();
        }

        private void SetMonitor(int idx)
        {
            var screens = Screen.AllScreens;
            if (idx < 0 || idx >= screens.Length) return;
            monitorIndex = idx;
            if (IsWallMode()) wallMonitorPinned = true;
            currentScale = Native.ScaleOf(TargetScreen());
            if (IsWallMode()) ComputeFallbackSize();
            hasCustomPos = false;
            PersistConfig();
            PlaceWindow();
            UpdateWebViewBounds();
            PushStateToWeb();
        }

        private void SetCorner(string newCorner)
        {
            string c = (newCorner ?? "").Trim().ToLowerInvariant();
            if (c != "tl" && c != "tr" && c != "bl" && c != "br") return;
            corner = c;
            hasCustomPos = false;
            PersistConfig();
            PlaceWindow();
            PushStateToWeb();
        }

        private void NextMonitor()
        {
            int count = Math.Max(1, Screen.AllScreens.Length);
            int cur = IsWallMode() ? ResolveWallMonitor() : ResolveMonitor();
            monitorIndex = (cur + 1) % count;
            if (IsWallMode()) wallMonitorPinned = true;
            currentScale = Native.ScaleOf(TargetScreen());
            if (IsWallMode()) ComputeFallbackSize();
            hasCustomPos = false;
            PersistConfig();
            PlaceWindow();
            UpdateWebViewBounds();
            PushStateToWeb();
        }

        private void NextCorner()
        {
            string[] order = new string[] { "tr", "tl", "bl", "br" };
            int i = Array.IndexOf(order, corner);
            corner = order[(i + 1) % order.Length];
            hasCustomPos = false;
            PersistConfig();
            PlaceWindow();
            PushStateToWeb();
        }

        /// <summary>
        /// 廉价在线确认：只认「已经在后台探测成立的地址」+ 一次 400ms 超时的快速 TCP 探测。
        /// 若后端已在后台判定在线，直接采用，不再同步阻塞 UI 线程。
        /// </summary>
        private bool QuickLive()
        {
            if (!string.IsNullOrEmpty(Service.LiveApi)) return true;
            return Service.Ping(Service.CurrentApi(cfg), 400);
        }

        private void ReloadWeb()
        {
            ResumeWeb();
            if (webview != null)
            {
                try
                {
                    string url = BuildWidgetUrl();
                    Dbg.Log("重载界面：" + url);
                    webview.Navigate(url);
                }
                catch (Exception ex) { Dbg.Log("重载界面出错：" + ex.Message); }
            }
        }

        /// <summary>手动重启采集服务：杀掉残留 pid（含被硬杀后留下的脏 pid 文件）再拉起。</summary>
        private void RestartService(bool reloadAfter)
        {
            Dbg.Log("用户请求重启采集服务");
            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    Service.KillStale();
                    Service.ResetSpawnThrottle();
                }
                catch { }
                bool ok = Service.Ensure(cfg);
                try
                {
                    BeginInvoke((MethodInvoker)delegate
                    {
                        serverOnline = ok;
                        if (ok) Dbg.Log("采集服务重启成功：" + Service.CurrentApi(cfg));
                        else Dbg.Log("采集服务重启失败，详见 server.log");
                        if (reloadAfter) ReloadWeb();
                    });
                }
                catch { }
            });
        }

        private void OpenMcpWindow()
        {
            if (mcpWin != null && !mcpWin.IsDisposed)
            {
                if (mcpWin.WindowState == FormWindowState.Minimized) mcpWin.WindowState = FormWindowState.Normal;
                mcpWin.Activate();
                Native.SetForegroundWindow(mcpWin.Handle);
                return;
            }
            if (sharedEnv == null)
            {
                // WebView2 尚未就绪时极简兜底
                OpenUrl(Service.CurrentApi(cfg) + "/#mcp");
                return;
            }
            Rectangle scr = TargetScreen();
            Service.Probe(cfg, 600);
            serverOnline = !cfg.ForceDemo && !string.IsNullOrEmpty(Service.LiveApi);
            string url = (serverOnline && !cfg.ForceDemo)
                ? (Service.CurrentApi(cfg) + "/mcp.html")
                : (new Uri(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "mcp.html")).AbsoluteUri +
                   "?api=" + Uri.EscapeDataString(cfg.Api));
            mcpWin = new McpWindow(sharedEnv, url, scr, currentScale);
            mcpWin.FormClosed += delegate { mcpWin = null; };
            mcpWin.Show();
            mcpWin.Activate();
            Native.SetForegroundWindow(mcpWin.Handle);
        }

        private void OpenSettingsWindow() { OpenSettingsWindow(""); }

        private void OpenSettingsWindow(string sec)
        {
            sec = SanitizeSectionId(sec);
            if (settingsWin != null && !settingsWin.IsDisposed)
            {
                if (settingsWin.WindowState == FormWindowState.Minimized) settingsWin.WindowState = FormWindowState.Normal;
                if (!string.IsNullOrEmpty(sec)) settingsWin.NavigateSection(sec);
                PushStateToSettings();
                settingsWin.Activate();
                Native.SetForegroundWindow(settingsWin.Handle);
                return;
            }
            if (sharedEnv == null)
            {
                // WebView2 尚未就绪时极简兜底
                string fb = Service.CurrentApi(cfg) + "/settings.html";
                if (!string.IsNullOrEmpty(sec)) fb += "?sec=" + Uri.EscapeDataString(sec);
                OpenUrl(fb);
                return;
            }
            Rectangle scr = TargetScreen();
            Service.Probe(cfg, 600);
            serverOnline = !cfg.ForceDemo && !string.IsNullOrEmpty(Service.LiveApi);
            string url = (serverOnline && !cfg.ForceDemo)
                ? (Service.CurrentApi(cfg) + "/settings.html")
                : (new Uri(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "settings.html")).AbsoluteUri +
                   "?api=" + Uri.EscapeDataString(cfg.Api));
            if (!string.IsNullOrEmpty(sec))
                url += (url.IndexOf('?') >= 0 ? "&" : "?") + "sec=" + Uri.EscapeDataString(sec);
            settingsWin = new SettingsWindow(this, sharedEnv, url, scr, currentScale);
            settingsWin.FormClosed += delegate { settingsWin = null; };
            settingsWin.Show();
            settingsWin.Activate();
            Native.SetForegroundWindow(settingsWin.Handle);
        }

        private static void OpenUrl(string target)
        {
            try { Process.Start(new ProcessStartInfo(target) { UseShellExecute = true }); }
            catch { }
        }

        public void WriteInfo(string path)
        {
            var sb = new StringBuilder();
            sb.AppendLine("渲染引擎：WebView2 透明桌面层（DWM + DefaultBackgroundColor=Transparent）");
            sb.AppendLine("形态=" + mode + "  主题=" + theme + "  缩放=" + zoom + "  锁定=" + locked);
            sb.AppendLine("WebView2Loader.dll 存在=" + File.Exists(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "WebView2Loader.dll")));
            var screens = Screen.AllScreens;
            for (int i = 0; i < screens.Length; i++)
                sb.AppendLine("  [" + i + "] primary=" + screens[i].Primary + " bounds=" + screens[i].Bounds + " scale=" + Native.ScaleOf(screens[i].Bounds));
            IntPtr pg = Native.FindProgman();
            sb.AppendLine("Progman=" + pg + " WindowAbove=" + Native.WindowAbove(pg));
            File.WriteAllText(path, sb.ToString(), Encoding.UTF8);
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            SystemEvents.DisplaySettingsChanged -= OnDisplayChanged;
            if (mcpWin != null && !mcpWin.IsDisposed) { try { mcpWin.Close(); } catch { } mcpWin = null; }
            if (settingsWin != null && !settingsWin.IsDisposed) { try { settingsWin.Close(); } catch { } settingsWin = null; }
            if (watchTimer != null) { watchTimer.Stop(); watchTimer.Dispose(); watchTimer = null; }
            if (menuDismissTimer != null) { menuDismissTimer.Stop(); menuDismissTimer.Dispose(); menuDismissTimer = null; }
            if (tray != null) { tray.Visible = false; tray.Dispose(); tray = null; }
            if (trayMenu != null) { trayMenu.Dispose(); trayMenu = null; }
            if (menuFont != null) { menuFont.Dispose(); menuFont = null; }
            if (controller != null) { try { controller.Close(); } catch { } controller = null; }
            webview = null;
            sharedEnv = null;
            base.OnFormClosed(e);
        }
    }

    /* ================= 原生 WebView2 MCP 管理独立窗口（不弹浏览器） ================= */
    internal class McpWindow : Form,
        ICoreWebView2CreateCoreWebView2ControllerCompletedHandler,
        ICoreWebView2WebMessageReceivedEventHandler
    {
        private readonly ICoreWebView2Environment env;
        private readonly string url;
        private ICoreWebView2Controller controller;
        private ICoreWebView2 webview;
        private long msgToken;
        private string pendingSec;

        public void PostJson(string json)
        {
            if (webview == null || string.IsNullOrEmpty(json)) return;
            try { webview.PostWebMessageAsJson(json); }
            catch { }
        }

        public void NavigateSection(string sec)
        {
            if (string.IsNullOrEmpty(sec)) return;
            if (webview == null) { pendingSec = sec; return; }
            PostJson("{\"type\":\"navigate\",\"sec\":\"" + sec + "\"}");
        }

        public McpWindow(ICoreWebView2Environment sharedEnv, string targetUrl, Rectangle scr, double scale)
        {
            env = sharedEnv;
            url = targetUrl;

            Text = "Agent MCP 一键接入管理";
            Icon = AppIcon.Load();
            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.Manual;
            ShowInTaskbar = true;
            BackColor = Color.FromArgb(15, 19, 26);

            int w = Math.Min((int)(scr.Width * 0.85), (int)Math.Round(640 * scale));
            int h = Math.Min((int)(scr.Height * 0.85), (int)Math.Round(680 * scale));
            Size = new Size(w, h);
            Location = new Point(scr.Left + (scr.Width - w) / 2, scr.Top + (scr.Height - h) / 2);
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            try
            {
                // Win11 原生圆角与阴影（DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2）
                int pref = 2;
                Native.DwmSetWindowAttribute(Handle, 33, ref pref, sizeof(int));
            }
            catch { }
            try
            {
                env.CreateCoreWebView2Controller(Handle, this);
            }
            catch (Exception ex)
            {
                Dbg.Log("McpWindow 创建 Controller 失败：" + ex.Message);
            }
        }

        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            SyncWebBounds();
        }

        private void SyncWebBounds()
        {
            if (controller == null) return;
            try
            {
                controller.put_Bounds(new Native.RECT { Left = 0, Top = 0, Right = ClientSize.Width, Bottom = ClientSize.Height });
                controller.NotifyParentWindowPositionChanged();
            }
            catch { }
        }

        void ICoreWebView2CreateCoreWebView2ControllerCompletedHandler.Invoke(
            int errorCode, ICoreWebView2Controller createdController)
        {
            if (errorCode < 0 || createdController == null) return;
            try
            {
                controller = createdController;
                webview = controller.get_CoreWebView2();
                var ctrl2 = controller as ICoreWebView2Controller2;
                if (ctrl2 != null)
                    ctrl2.put_DefaultBackgroundColor(new COREWEBVIEW2_COLOR { A = 255, R = 15, G = 19, B = 26 });

                var settings = webview.get_Settings();
                settings.put_IsScriptEnabled(1);
                settings.put_IsWebMessageEnabled(1);
                settings.put_AreDefaultContextMenusEnabled(0);
                settings.put_IsStatusBarEnabled(0);
                settings.put_IsZoomControlEnabled(0);

                webview.add_WebMessageReceived(this, out msgToken);
                controller.put_IsVisible(1);
                SyncWebBounds();
                webview.Navigate(url);
            }
            catch (Exception ex)
            {
                Dbg.Log("McpWindow 初始化失败：" + ex.Message);
            }
        }

        void ICoreWebView2WebMessageReceivedEventHandler.Invoke(
            ICoreWebView2 sender, ICoreWebView2WebMessageReceivedEventArgs args)
        {
            try
            {
                var d = JsonUtil.Parse(args.get_WebMessageAsJson());
                if (d == null) return;
                string type = JsonUtil.Str(d, "type", "");
                if (type == "drag_start")
                {
                    BeginInvoke((MethodInvoker)delegate
                    {
                        Native.ReleaseCapture();
                        Native.SendMessage(Handle, Native.WM_NCLBUTTONDOWN, (IntPtr)Native.HTCAPTION, IntPtr.Zero);
                    });
                }
                else if (type == "close")
                {
                    BeginInvoke((MethodInvoker)Close);
                }
            }
            catch { }
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            if (controller != null) { try { controller.Close(); } catch { } controller = null; }
            webview = null;
            base.OnFormClosed(e);
        }
    }

    /* ================= 原生 WebView2 设置中心独立窗口（不弹浏览器） ================= */
    /* 结构与 McpWindow 保持一致（圆角 / 背景色 / SyncWebBounds / 错误日志），
     * 差异只在标题、尺寸（设置项多，比 MCP 窗口宽一些）和加载的页面。 */
    internal class SettingsWindow : Form,
        ICoreWebView2CreateCoreWebView2ControllerCompletedHandler,
        ICoreWebView2WebMessageReceivedEventHandler
    {
        private readonly ICoreWebView2Environment env;
        private readonly string url;
        private readonly WidgetForm host;
        private ICoreWebView2Controller controller;
        private ICoreWebView2 webview;
        private long msgToken;
        private string pendingSec;

        public void PostJson(string json)
        {
            if (webview == null || string.IsNullOrEmpty(json)) return;
            try { webview.PostWebMessageAsJson(json); }
            catch { }
        }

        public void NavigateSection(string sec)
        {
            if (string.IsNullOrEmpty(sec)) return;
            if (webview == null) { pendingSec = sec; return; }
            PostJson("{\"type\":\"navigate\",\"sec\":\"" + sec + "\"}");
        }

        public SettingsWindow(WidgetForm owner, ICoreWebView2Environment sharedEnv, string targetUrl, Rectangle scr, double scale)
        {
            env = sharedEnv;
            url = targetUrl;
            host = owner;

            Text = "桌面仪表 · 设置";
            Icon = AppIcon.Load();
            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.Manual;
            ShowInTaskbar = true;
            BackColor = Color.FromArgb(15, 19, 26);

            int w = Math.Min((int)(scr.Width * 0.9), (int)Math.Round(920 * scale));
            int h = Math.Min((int)(scr.Height * 0.9), (int)Math.Round(760 * scale));
            Size = new Size(w, h);
            Location = new Point(scr.Left + (scr.Width - w) / 2, scr.Top + (scr.Height - h) / 2);
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            try
            {
                // Win11 原生圆角与阴影（DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2）
                int pref = 2;
                Native.DwmSetWindowAttribute(Handle, 33, ref pref, sizeof(int));
            }
            catch { }
            try
            {
                env.CreateCoreWebView2Controller(Handle, this);
            }
            catch (Exception ex)
            {
                Dbg.Log("SettingsWindow 创建 Controller 失败：" + ex.Message);
            }
        }

        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            SyncWebBounds();
        }

        private void SyncWebBounds()
        {
            if (controller == null) return;
            try
            {
                controller.put_Bounds(new Native.RECT { Left = 0, Top = 0, Right = ClientSize.Width, Bottom = ClientSize.Height });
                controller.NotifyParentWindowPositionChanged();
            }
            catch { }
        }

        void ICoreWebView2CreateCoreWebView2ControllerCompletedHandler.Invoke(
            int errorCode, ICoreWebView2Controller createdController)
        {
            if (errorCode < 0 || createdController == null) return;
            try
            {
                controller = createdController;
                webview = controller.get_CoreWebView2();
                var ctrl2 = controller as ICoreWebView2Controller2;
                if (ctrl2 != null)
                    ctrl2.put_DefaultBackgroundColor(new COREWEBVIEW2_COLOR { A = 255, R = 15, G = 19, B = 26 });

                var settings = webview.get_Settings();
                settings.put_IsScriptEnabled(1);
                settings.put_IsWebMessageEnabled(1);
                settings.put_AreDefaultContextMenusEnabled(0);
                settings.put_IsStatusBarEnabled(0);
                settings.put_IsZoomControlEnabled(0);

                webview.add_WebMessageReceived(this, out msgToken);
                controller.put_IsVisible(1);
                SyncWebBounds();
                webview.Navigate(url);
            }
            catch (Exception ex)
            {
                Dbg.Log("SettingsWindow 初始化失败：" + ex.Message);
            }
        }

        void ICoreWebView2WebMessageReceivedEventHandler.Invoke(
            ICoreWebView2 sender, ICoreWebView2WebMessageReceivedEventArgs args)
        {
            try
            {
                var d = JsonUtil.Parse(args.get_WebMessageAsJson());
                if (d == null) return;
                string type = JsonUtil.Str(d, "type", "");
                if (type == "drag_start")
                {
                    BeginInvoke((MethodInvoker)delegate
                    {
                        Native.ReleaseCapture();
                        Native.SendMessage(Handle, Native.WM_NCLBUTTONDOWN, (IntPtr)Native.HTCAPTION, IntPtr.Zero);
                    });
                }
                else if (type == "close")
                {
                    BeginInvoke((MethodInvoker)Close);
                }
                else if (type == "request_state")
                {
                    if (host != null && !host.IsDisposed)
                    {
                        host.BeginInvoke((MethodInvoker)delegate
                        {
                            host.PushStateToSettings();
                            if (!string.IsNullOrEmpty(pendingSec))
                            {
                                string s = pendingSec;
                                pendingSec = null;
                                NavigateSection(s);
                            }
                        });
                    }
                }
                else
                {
                    // 设置项改动全部交给宿主执行并回推给 widget.html，
                    // 否则 settings.html 里改主题 / 缩放 / 透明度不会生效。
                    if (host != null && !host.IsDisposed)
                    {
                        host.BeginInvoke((MethodInvoker)delegate { host.HandleWebMessage(d, true); });
                    }
                }
            }
            catch { }
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            if (controller != null) { try { controller.Close(); } catch { } controller = null; }
            webview = null;
            base.OnFormClosed(e);
        }
    }

    /* ================= 优雅关闭信号 =================
     * 供构建脚本等外部进程请求宿主「干净退出」。
     *
     * 背景：Host.OnClosed 会在窗口关闭后 1.2 秒重建窗口，所以外部发 WM_CLOSE
     * （CloseMainWindow）无法让宿主退出，只会让它连同 WebView2 控制器重启一遍；
     * 而 Stop-Process -Force 强杀会让 WebView2 控制器来不及释放单例锁，
     * 2026-12-15 实测导致用户数据目录被锁死、仪表再也起不来。
     * 因此这里用具名事件把信号送到宿主自己的 UI 线程，走
     * Shutdown() → form.Close() → controller.Close() 的正常释放路径。
     */
    internal static class ShutdownSignal
    {
        private const string EventName = "Local\\DesktopDashboardWidgetHostShutdown";

        public static EventWaitHandle OpenOrCreate()
        {
            return new EventWaitHandle(false, EventResetMode.ManualReset, EventName);
        }

        /// <summary>发出关闭信号。幂等：没有实例在跑时也返回 0。</summary>
        public static int Send()
        {
            try
            {
                using (var evt = OpenOrCreate()) { evt.Set(); }
                Dbg.Log("--shutdown 信号已发出");
                return 0;
            }
            catch (Exception ex)
            {
                Dbg.Log("--shutdown 失败：" + ex.Message);
                return 1;
            }
        }
    }

    /* ================= 进程入口 ================= */
    internal class Host : ApplicationContext
    {
        private readonly HostConfig cfg;
        private WidgetForm form;
        private bool shuttingDown;
        private System.Windows.Forms.Timer revive;

        public Host(HostConfig c)
        {
            cfg = c;
            NewForm();
            StartShutdownWatcher();
        }

        /// <summary>后台等关闭信号，收到后切回 UI 线程走正常退出路径。</summary>
        private void StartShutdownWatcher()
        {
            try
            {
                var evt = ShutdownSignal.OpenOrCreate();
                var t = new Thread(delegate()
                {
                    try
                    {
                        while (evt.WaitOne())
                        {
                            evt.Reset();
                            if (shuttingDown) continue;
                            // Shutdown() 与 ExitThread() 都只能在 UI 线程调用，
                            // 所以无论窗口是否还在，一律经 BeginInvoke 切回 UI 线程；
                            // 窗口已销毁时 BeginInvoke 抛异常，此时 Application.Run
                            // 本身就该结束了，直接结束看门狗即可。
                            var f = form;
                            try
                            {
                                if (f != null && !f.IsDisposed)
                                    f.BeginInvoke((MethodInvoker)delegate { Shutdown(); });
                                else return;
                            }
                            catch { return; }
                        }
                    }
                    catch { }
                });
                t.IsBackground = true;
                t.Name = "shutdown-watcher";
                t.Start();
            }
            catch (Exception ex) { Dbg.Log("关闭信号监听启动失败：" + ex.Message); }
        }

        private void NewForm()
        {
            form = new WidgetForm(cfg, Shutdown);
            form.FormClosed += OnClosed;
            form.Show();
        }

        private void OnClosed(object sender, FormClosedEventArgs e)
        {
            if (shuttingDown) { ExitThread(); return; }
            if (revive == null)
            {
                revive = new System.Windows.Forms.Timer { Interval = 1200 };
                revive.Tick += delegate
                {
                    revive.Stop();
                    if (shuttingDown) { ExitThread(); return; }
                    try { NewForm(); } catch { ExitThread(); }
                };
            }
            revive.Start();
        }

        public void Shutdown()
        {
            shuttingDown = true;
            if (revive != null) { revive.Stop(); revive.Dispose(); revive = null; }
            if (form != null && !form.IsDisposed) form.Close();
            else ExitThread();
        }
    }

    internal static class Program
    {
        [STAThread]
        private static void Main(string[] args)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Native.EnableDpiAwareness();

            Dbg.Log("启动 WebView2 宿主 args=[" + (args == null ? "" : string.Join(" ", args)) + "]");
            var cfg = HostConfig.Load(args);

            string info = null;
            if (args != null)
            {
                for (int i = 0; i < args.Length; i++)
                    if (args[i] == "--info" && i + 1 < args.Length) info = args[++i];
            }
            if (info != null)
            {
                try { using (var f = new WidgetForm(cfg, null)) f.WriteInfo(info); }
                catch (Exception ex) { Dbg.Log("--info 出错：" + ex.Message); }
                return;
            }

            // --shutdown：只发信号就退出。必须放在 mutex 之前，
            // 否则已有实例在跑时会被单实例保护挡掉，信号永远发不出去。
            if (args != null && Array.IndexOf(args, "--shutdown") >= 0)
            {
                ShutdownSignal.Send();
                return;
            }

            bool createdNew;
            using (var mutex = new Mutex(true, "Local\\DesktopDashboardWidgetHost", out createdNew))
            {
                if (!createdNew)
                {
                    Dbg.Log("已有实例在运行，本次启动退出");
                    return;
                }
                var host = new Host(cfg);
                Application.ThreadException += delegate(object s, ThreadExceptionEventArgs ev)
                {
                    Dbg.Log("UI 线程异常：" + ev.Exception);
                };
                Application.Run(host);
            }
        }
    }
}
