/*
 * 桌面仪表 · 内置硬件传感器采集器（基于 LibreHardwareMonitorLib + PawnIO，不依赖外部监控软件）
 *
 * 模式：
 *   sensor-probe.exe --once            采集一次输出 JSON 后退出
 *   sensor-probe.exe --interval 2000   每隔 N 毫秒向 stdout 输出一行 JSON
 *   sensor-probe.exe --serve 8766      作为静默本机服务运行，在 http://127.0.0.1:8766/sensors.json 提供实时传感器 JSON
 *
 * 编译：
 *   csc /nologo /target:winexe /optimize+ /platform:x64 /out:sensor-probe.exe
 *     /r:LibreHardwareMonitorLib.dll /r:System.dll /r:System.Web.Extensions.dll sensor-probe.cs
 */
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using LibreHardwareMonitor.Hardware;

internal class UpdateVisitor : IVisitor
{
    public void VisitComputer(IComputer computer) { computer.Traverse(this); }
    public void VisitHardware(IHardware hardware)
    {
        try { hardware.Update(); } catch { }
        foreach (IHardware sub in hardware.SubHardware) sub.Accept(this);
    }
    public void VisitSensor(ISensor sensor) { }
    public void VisitParameter(IParameter parameter) { }
}

internal static class Program
{
    private static readonly object SnapLock = new object();
    private static readonly object LogLock = new object();
    private static string LogPath;
    private static byte[] LatestJson = Encoding.UTF8.GetBytes("{\"source\":null,\"temps\":[],\"fans\":[],\"power\":[],\"clocks\":[],\"reason\":\"initializing\"}");

    private static void Log(string msg)
    {
        try
        {
            if (string.IsNullOrEmpty(LogPath)) return;
            lock (LogLock)
            {
                File.AppendAllText(LogPath,
                    DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss ") + msg + Environment.NewLine,
                    Encoding.UTF8);
            }
        }
        catch { }
    }

    private static bool IsAdministrator()
    {
        try
        {
            using (var id = WindowsIdentity.GetCurrent())
            {
                var p = new WindowsPrincipal(id);
                return p.IsInRole(WindowsBuiltInRole.Administrator);
            }
        }
        catch { return false; }
    }

    private static void SafeWriteLine(string s)
    {
        try
        {
            Console.WriteLine(s);
            Console.Out.Flush();
        }
        catch { }
    }

    private static int TempRank(string name, string group)
    {
        string n = (name ?? "").ToLowerInvariant();
        string g = (group ?? "").ToLowerInvariant();
        if (n.Contains("tctl") || n.Contains("tdie") || n.Contains("package") || n.Contains("core average")) return 0;
        if (g.Contains("cpu") || g.Contains("ryzen") || g.Contains("intel") || n.Contains("ccd") || n.Contains("core")) return 1;
        if (g.Contains("nvme") || g.Contains("ssd") || g.Contains("storage")) return 2;
        return 3;
    }

    private static void CollectHardware(
        IHardware hw,
        List<Dictionary<string, object>> temps,
        List<Dictionary<string, object>> fans,
        List<Dictionary<string, object>> power,
        List<Dictionary<string, object>> clocks)
    {
        string group = hw.HardwareType.ToString();
        string hwName = hw.Name ?? "";

        foreach (ISensor s in hw.Sensors)
        {
            if (!s.Value.HasValue) continue;
            float val = s.Value.Value;
            if (float.IsNaN(val) || float.IsInfinity(val)) continue;

            if (s.SensorType == SensorType.Temperature)
            {
                if (val <= 0f || val > 140f) continue;
                string label = s.Name ?? "Temp";
                if (hw.HardwareType == HardwareType.Storage && !string.IsNullOrEmpty(hwName))
                    label = hwName + " " + label;
                else if (hw.HardwareType == HardwareType.Cpu && !label.StartsWith("CPU", StringComparison.OrdinalIgnoreCase))
                    label = "CPU " + label;
                temps.Add(new Dictionary<string, object>
                {
                    { "name", label },
                    { "value", Math.Round(val, 1) },
                    { "group", group }
                });
            }
            else if (s.SensorType == SensorType.Fan)
            {
                if (val <= 0f || val > 15000f) continue;
                fans.Add(new Dictionary<string, object>
                {
                    { "name", s.Name ?? "Fan" },
                    { "value", Math.Round(val, 0) },
                    { "group", group }
                });
            }
            else if (s.SensorType == SensorType.Power && hw.HardwareType == HardwareType.Cpu)
            {
                if (val <= 0f || val > 1000f) continue;
                string n = s.Name ?? "";
                if (n.IndexOf("Package", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    n.IndexOf("Cores", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    power.Add(new Dictionary<string, object>
                    {
                        { "name", "CPU " + n },
                        { "value", Math.Round(val, 1) },
                        { "group", group }
                    });
                }
            }
            else if (s.SensorType == SensorType.Clock && hw.HardwareType == HardwareType.Cpu)
            {
                if (val <= 0f || val > 10000f) continue;
                clocks.Add(new Dictionary<string, object>
                {
                    { "name", s.Name ?? "Clock" },
                    { "value", Math.Round(val, 0) },
                    { "group", group }
                });
            }
        }

        foreach (IHardware sub in hw.SubHardware)
            CollectHardware(sub, temps, fans, power, clocks);
    }

    private static string SampleJson(Computer computer, UpdateVisitor visitor, JavaScriptSerializer js, bool isAdmin)
    {
        computer.Accept(visitor);
        var temps = new List<Dictionary<string, object>>();
        var fans = new List<Dictionary<string, object>>();
        var power = new List<Dictionary<string, object>>();
        var clocks = new List<Dictionary<string, object>>();

        foreach (IHardware hw in computer.Hardware)
            CollectHardware(hw, temps, fans, power, clocks);

        temps.Sort((a, b) =>
            TempRank((string)a["name"], (string)a["group"]).CompareTo(
            TempRank((string)b["name"], (string)b["group"])));

        bool ok = (temps.Count > 0 || fans.Count > 0);
        var payload = new Dictionary<string, object>
        {
            { "source", ok ? "内置传感器" : null },
            { "is_admin", isAdmin },
            { "temps", temps },
            { "fans", fans },
            { "power", power },
            { "clocks", clocks },
            { "reason", ok ? "" : (isAdmin ? "已以管理员运行，但未检测到可用温度或风扇传感器" : "未读取到传感器（请运行「开启内置传感器.bat」授予管理员采集权限）") }
        };
        return js.Serialize(payload);
    }

    private static void ServeLoop(int port)
    {
        TcpListener listener = null;
        try
        {
            listener = new TcpListener(IPAddress.Loopback, port);
            listener.Start();
            Log("HTTP listening on 127.0.0.1:" + port);
        }
        catch (Exception ex)
        {
            Log("TcpListener.Start failed: " + ex);
            return;
        }

        while (true)
        {
            TcpClient client = null;
            try
            {
                client = listener.AcceptTcpClient();
                client.ReceiveTimeout = 1500;
                client.SendTimeout = 1500;
                using (client)
                using (NetworkStream ns = client.GetStream())
                {
                    byte[] reqBuf = new byte[512];
                    int n = ns.Read(reqBuf, 0, reqBuf.Length);
                    if (n <= 0) continue;
                    byte[] body;
                    lock (SnapLock) body = LatestJson;
                    string hdr = "HTTP/1.1 200 OK\r\n" +
                                 "Content-Type: application/json; charset=utf-8\r\n" +
                                 "Cache-Control: no-store\r\n" +
                                 "Connection: close\r\n" +
                                 "Content-Length: " + body.Length + "\r\n\r\n";
                    byte[] hdrBytes = Encoding.ASCII.GetBytes(hdr);
                    ns.Write(hdrBytes, 0, hdrBytes.Length);
                    ns.Write(body, 0, body.Length);
                }
            }
            catch { }
        }
    }

    private static int Main(string[] args)
    {
        // /target:winexe 无控制台句柄，必须安全设置编码避免 IOException: 句柄无效
        try { Console.OutputEncoding = new UTF8Encoding(false); } catch { }

        string baseDir = AppDomain.CurrentDomain.BaseDirectory;
        LogPath = Path.Combine(baseDir, "sensor-probe.log");
        AppDomain.CurrentDomain.UnhandledException += delegate(object sender, UnhandledExceptionEventArgs e)
        {
            Log("UnhandledException: " + e.ExceptionObject);
        };

        bool once = false;
        int intervalMs = 2000;
        int servePort = 0;

        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--once") once = true;
            else if (args[i] == "--interval" && i + 1 < args.Length)
            {
                int v;
                if (int.TryParse(args[++i], NumberStyles.Integer, CultureInfo.InvariantCulture, out v))
                    intervalMs = Math.Max(500, v);
            }
            else if (args[i] == "--serve" && i + 1 < args.Length)
            {
                int p;
                if (int.TryParse(args[++i], NumberStyles.Integer, CultureInfo.InvariantCulture, out p))
                    servePort = p;
            }
        }

        if (servePort > 0)
        {
            try { File.WriteAllText(LogPath, "", Encoding.UTF8); } catch { }
        }

        bool isAdmin = IsAdministrator();
        Log("Starting sensor-probe isAdmin=" + isAdmin + " servePort=" + servePort + " once=" + once);

        // 服务模式下做单实例保护
        Mutex mutex = null;
        if (servePort > 0)
        {
            bool createdNew;
            mutex = new Mutex(true, "Global\\DesktopDashboardSensorProbe_" + servePort, out createdNew);
            if (!createdNew)
            {
                Log("Another instance is already running, exiting.");
                return 0;
            }
        }

        var computer = new Computer
        {
            IsCpuEnabled = true,
            IsMotherboardEnabled = true,
            IsStorageEnabled = true,
            IsControllerEnabled = true,
            IsMemoryEnabled = false,
            IsGpuEnabled = false,
            IsNetworkEnabled = false
        };

        var js = new JavaScriptSerializer();
        try
        {
            computer.Open();
            Log("computer.Open() succeeded, hardware count=" + computer.Hardware.Count);
        }
        catch (Exception ex)
        {
            Log("computer.Open() failed: " + ex);
            SafeWriteLine(js.Serialize(new Dictionary<string, object>
            {
                { "source", null }, { "is_admin", isAdmin }, { "error", ex.Message },
                { "temps", new object[0] }, { "fans", new object[0] },
                { "power", new object[0] }, { "clocks", new object[0] }
            }));
            if (mutex != null) mutex.Dispose();
            return 1;
        }

        var visitor = new UpdateVisitor();
        try
        {
            string first = SampleJson(computer, visitor, js, isAdmin);
            lock (SnapLock) LatestJson = Encoding.UTF8.GetBytes(first);
            Log("First sample length=" + first.Length);

            if (servePort > 0)
            {
                var httpThread = new Thread(delegate() { ServeLoop(servePort); }) { IsBackground = true };
                httpThread.Start();
                while (true)
                {
                    Thread.Sleep(intervalMs);
                    try
                    {
                        string line = SampleJson(computer, visitor, js, isAdmin);
                        lock (SnapLock) LatestJson = Encoding.UTF8.GetBytes(line);
                    }
                    catch (Exception ex)
                    {
                        Log("Sample error: " + ex.Message);
                    }
                }
            }
            else
            {
                SafeWriteLine(first);
                if (once) return 0;
                while (true)
                {
                    Thread.Sleep(intervalMs);
                    SafeWriteLine(SampleJson(computer, visitor, js, isAdmin));
                }
            }
        }
        catch (Exception ex)
        {
            Log("Main loop exception: " + ex);
        }
        finally
        {
            try { computer.Close(); } catch { }
            if (mutex != null) mutex.Dispose();
        }
        return 0;
    }
}
