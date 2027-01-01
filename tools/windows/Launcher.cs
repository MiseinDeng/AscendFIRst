using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("AscendFIRst")]
[assembly: AssemblyProduct("AscendFIRst")]
[assembly: AssemblyDescription("AscendFIRst 本机 Web 工作台")]
[assembly: AssemblyVersion("1.2.0.0")]

internal static class Launcher
{
    internal const string Product = "AscendFIRst 工作台";
    private const string Usage = "可用参数：--no-open、--no-browser、--no-terminal、--port 端口、--state-dir 目录。";

    [STAThread]
    private static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        var application = new System.Windows.Application { ShutdownMode = System.Windows.ShutdownMode.OnExplicitShutdown };
        application.Startup += async delegate {
            int exitCode = 0;
            try { await Run(args); }
            catch (LaunchError error) { exitCode = 1; Info(error.Message); }
            catch (Exception) { exitCode = 1; Info("工作台未能启动。请检查安装目录和 Python 配置。"); }
            finally { application.Shutdown(exitCode); }
        };
        return application.Run();
    }

    private static async Task Run(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        bool installed = Environment.GetEnvironmentVariable("ASCENDFIRST_INSTALLED") == "1";
        var options = ParseOptions(args, root);
        string script = null;
        if (!installed)
        {
            script = Path.Combine(root, "resources", "workspace.py");
            if (File.Exists(script))
            {
                if (!options.Exists(o => o.StartsWith("--state-dir=", StringComparison.Ordinal))
                    && String.IsNullOrEmpty(Environment.GetEnvironmentVariable("ASCENDFIRST_STATE_DIR")))
                    options.Add("--state-dir=" + Path.Combine(root, ".state"));
            }
            else
            {
                script = Path.Combine(root, "workspace.py");
            }
            if (!File.Exists(script))
                throw new LaunchError("缺少工作台运行文件。请先将安装包完整解压，再打开 AscendFIRst。");
        }
        string python = await Task.Run(() => FindPython(root, installed));
        if (python == null)
            throw new LaunchError(installed
                ? "请将 ASCENDFIRST_PYTHON 设置为已安装 AscendFIRst 的 Python 3.10 或更高版本的绝对路径。"
                : "未找到可用的 Python。请安装 Python 3.10 或更高版本，或将 ASCENDFIRST_PYTHON 设为解释器的完整路径。");
        var command = new List<string> { "-B", "-X", "utf8" };
        command.AddRange(installed ? new[] { "-m", "ascendfirst.cli", "web" } : new[] { script });
        command.AddRange(options);
        bool open = !options.Contains("--no-open") && !options.Contains("--no-browser");
        if (open) command.Add("--no-browser");
        using (var child = HiddenProcess(python, command, installed ? Path.GetDirectoryName(python) : root))
        {
            // The server observes this exact process, even behind a venv redirector.
            using (var owner = Process.GetCurrentProcess())
                child.StartInfo.EnvironmentVariables["ASCENDFIRST_TRAY_PID"] = owner.Id.ToString();
            var firstLine = new TaskCompletionSource<string>();
            string problem = null;
            child.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e) { firstLine.TrySetResult(e.Data); };
            child.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e) {
                // Classify common launch failures without saving or displaying raw service logs.
                string line = e.Data ?? "";
                if (line.Contains("10048") || line.Contains("10013")) problem = "本机端口已被占用或不可用。请检查其他工作台，或使用 --port 0 自动选择空闲端口。";
                else if (line.Contains("PermissionError") || line.Contains("WinError 5")) problem = "工作区无法写入。请将工作台放在当前账户可以写入的目录。";
                else if (line.Contains("FTS5") || line.Contains("trigram")) problem = "当前 Python 的 SQLite 不支持工作台需要的全文检索，请更换解释器。";
            };
            child.Start();
            child.BeginOutputReadLine();
            child.BeginErrorReadLine();
            Uri address = ReadAddress(await firstLine.Task);
            if (address == null)
            {
                if (child.HasExited) child.WaitForExit();
                throw new LaunchError(problem ?? "未能启动本机服务。请检查 Python 安装、工作区位置和端口。");
            }
            var session = await Task.Run(() => WaitForSession(address, child));
            if (session == null)
                throw new LaunchError("暂时无法连接工作台。服务未被强行终止。");
            // Reopening an existing workspace never acquires its tray or shutdown rights.
            // A venv launcher may have spawned the process that actually owns the port.
            if (child.HasExited || (session.Pid != child.Id && session.ParentPid != child.Id))
            {
                if (open) OpenBrowser(address);
                return;
            }
            Process listener;
            try { listener = Process.GetProcessById(session.Pid); }
            catch (ArgumentException) { return; } // The service exited after the handshake.
            using (listener)
            using (var tray = new WorkspaceTray())
            {
                if (!child.HasExited && !listener.HasExited)
                    await tray.Serve(listener, address, session, open);
            }
        }
    }

    internal static void OpenBrowser(Uri address)
    {
        try
        {
            using (Process.Start(new ProcessStartInfo(address.AbsoluteUri) { UseShellExecute = true })) { }
        }
        catch (Exception) { Info("无法打开浏览器。可以从托盘复制工作台地址。"); }
    }

    private static List<string> ParseOptions(string[] args, string root)
    {
        var options = new List<string>();
        for (int index = 0; index < args.Length; index++)
        {
            string raw = args[index];
            if (raw == "--no-open" || raw == "--no-browser" || raw == "--no-terminal")
            {
                options.Add(raw);
                continue;
            }
            int equals = raw.IndexOf('=');
            string key = equals < 0 ? raw : raw.Substring(0, equals);
            if (key != "--port" && key != "--state-dir")
                throw new LaunchError("无法识别启动参数。\n" + Usage);
            string value = equals < 0 ? (++index < args.Length ? args[index] : null) : raw.Substring(equals + 1);
            if (String.IsNullOrWhiteSpace(value) || (equals < 0 && value.StartsWith("--", StringComparison.Ordinal)))
                throw new LaunchError("端口或工作区目录参数缺少值。\n" + Usage);
            if (key == "--port")
            {
                int port;
                if (!Regex.IsMatch(value, @"\A[0-9]{1,5}\z") || !Int32.TryParse(value, out port) || port > 65535)
                    throw new LaunchError("端口必须在 0 到 65535 之间。");
            }
            else if (!value.StartsWith("~", StringComparison.Ordinal))
            {
                if (Path.IsPathRooted(value) && !IsAbsolutePath(value))
                    throw new LaunchError("请为工作区使用完整盘符路径或相对于启动器的目录。");
                value = Path.GetFullPath(Path.Combine(root, value));
            }
            options.Add(key + "=" + value);
        }
        return options;
    }

    private static bool IsAbsolutePath(string path)
    {
        if (String.IsNullOrEmpty(path) || !Path.IsPathRooted(path))
            return false;
        string root = Path.GetPathRoot(path);
        return root.Length > 2;
    }

    private static string CleanPath(string path)
    {
        return (path ?? "").Trim().Trim('"');
    }

    private static string FindPython(string root, bool installed)
    {
        string configured = ProbePython(CleanPath(Environment.GetEnvironmentVariable("ASCENDFIRST_PYTHON")), null, root);
        if (configured != null || installed)
            return configured;
        string bundled = ProbePython(Path.Combine(root, "runtime", "python", "python.exe"), null, root);
        if (bundled != null)
            return bundled;

        var launchers = new List<string> { Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "py.exe"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Python", "Launcher", "py.exe") };
        launchers.AddRange(PathExecutables("py.exe"));
        foreach (string launcher in launchers)
        {
            foreach (string selector in new[] { "-3.14", "-3", "-3.12", "-3.13", "-3.11", "-3.10" })
            {
                string python = ProbePython(launcher, selector, root);
                if (python != null)
                    return python;
            }
        }
        foreach (string candidate in PathExecutables("python.exe"))
        {
            // The bare Windows Store alias can launch an installer instead of Python.
            if (String.Equals(Path.GetDirectoryName(candidate), Path.Combine(Environment.GetFolderPath(
                Environment.SpecialFolder.LocalApplicationData), "Microsoft", "WindowsApps"), StringComparison.OrdinalIgnoreCase))
                continue;
            string python = ProbePython(candidate, null, root);
            if (python != null)
                return python;
        }
        return null;
    }

    private static IEnumerable<string> PathExecutables(string name)
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (string entry in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator))
        {
            string directory = CleanPath(entry);
            string candidate;
            try
            {
                if (!IsAbsolutePath(directory))
                    continue;
                candidate = Path.GetFullPath(Path.Combine(directory, name));
            }
            catch (ArgumentException) { continue; }
            catch (NotSupportedException) { continue; }
            catch (PathTooLongException) { continue; }
            if (seen.Add(candidate) && File.Exists(candidate))
                yield return candidate;
        }
    }

    private static string ProbePython(string executable, string selector, string root)
    {
        try
        {
            if (!IsAbsolutePath(executable) || !File.Exists(executable)
                || !String.Equals(Path.GetExtension(executable), ".exe", StringComparison.OrdinalIgnoreCase))
                return null;
            var arguments = new List<string>();
            if (selector != null)
                arguments.Add(selector);
            arguments.AddRange(new[] { "-I", "-B", "-X", "utf8", "-c",
                "import sys; sys.exit(1) if sys.version_info < (3, 10) else print(sys.executable)" });
            using (var process = HiddenProcess(executable, arguments, root))
            {
                process.ErrorDataReceived += delegate { };
                process.Start();
                process.BeginErrorReadLine();
                var line = process.StandardOutput.ReadLineAsync();
                if (!process.WaitForExit(5000) || process.ExitCode != 0 || !line.Wait(1000))
                    return null;
                string python = line.Result;
                return IsAbsolutePath(python) && File.Exists(python) ? python : null;
            }
        }
        catch (Exception) { return null; }
    }

    private static Process HiddenProcess(string file, IEnumerable<string> arguments, string directory)
    {
        var encoded = new List<string>();
        foreach (string argument in arguments)
            encoded.Add(Quote(argument));
        return new Process { StartInfo = new ProcessStartInfo {
            FileName = file, Arguments = String.Join(" ", encoded), WorkingDirectory = directory, UseShellExecute = false,
            CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        } };
    }

    // Preserve the original argument across the Windows CRT's backslash/quote parsing.
    internal static string Quote(string argument)
    {
        var quoted = new StringBuilder("\"");
        int slashes = 0;
        foreach (char value in argument)
        {
            if (value == '\\')
            {
                slashes++;
                continue;
            }
            quoted.Append('\\', value == '"' ? slashes * 2 + 1 : slashes).Append(value);
            slashes = 0;
        }
        return quoted.Append('\\', slashes * 2).Append('"').ToString();
    }

    internal static Uri ReadAddress(string banner)
    {
        var match = Regex.Match(banner ?? "", @"\AAscendFIRst  http://127\.0\.0\.1:([0-9]{1,5})/\z");
        int port;
        return match.Success && Int32.TryParse(match.Groups[1].Value, out port) && port > 0 && port <= 65535
            ? new Uri("http://127.0.0.1:" + port + "/") : null;
    }

    private static LocalSession WaitForSession(Uri address, Process child)
    {
        var watch = Stopwatch.StartNew();
        do
        {
            try { return LocalSession.Get(address); }
            catch (Exception) { }
            if (child.HasExited)
                break;
            Thread.Sleep(120);
        } while (watch.Elapsed < TimeSpan.FromSeconds(6));
        return null;
    }

    internal static void Info(string message)
    {
        MessageBox.Show(message, Product, MessageBoxButtons.OK, MessageBoxIcon.Information);
    }

    private sealed class LaunchError : Exception
    {
        internal LaunchError(string message) : base(message) { }
    }
}

internal sealed class LocalSession
{
    internal readonly int Pid;
    internal readonly int ParentPid;
    internal readonly string WorkspaceId;
    private readonly string token;

    private LocalSession(int pid, int parentPid, string workspaceId, string token)
    {
        Pid = pid;
        ParentPid = parentPid;
        WorkspaceId = workspaceId;
        this.token = token;
    }

    internal static LocalSession Get(Uri address)
    {
        using (var response = Request(address, "/api/session").GetResponse())
        {
            var data = ReadObject(response);
            object service, pid, parent, workspace, token;
            if (!data.TryGetValue("service", out service) || !Object.Equals(service, "AscendFIRst")
                || !data.TryGetValue("pid", out pid) || !(pid is int) || (int)pid <= 0
                || !data.TryGetValue("workspace_id", out workspace) || String.IsNullOrEmpty(workspace as string)
                || !data.TryGetValue("token", out token) || !(token is string)
                || !Regex.IsMatch((string)token, @"\A[0-9a-f]{64}\z"))
                throw new InvalidDataException();
            int parentPid = data.TryGetValue("parent_pid", out parent) && parent is int ? (int)parent : 0;
            return new LocalSession((int)pid, parentPid, (string)workspace, (string)token);
        }
    }

    private static HttpWebRequest Request(Uri address, string path)
    {
        var request = (HttpWebRequest)WebRequest.Create(new Uri(address, path));
        request.Proxy = null;
        request.AllowAutoRedirect = false;
        request.KeepAlive = false;
        request.Timeout = 2000;
        request.ReadWriteTimeout = 2000;
        return request;
    }

    private static Dictionary<string, object> ReadObject(WebResponse response)
    {
        const int maximum = 1024 * 1024;
        using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
        {
            var text = new char[maximum + 1];
            int size = reader.ReadBlock(text, 0, text.Length);
            if (size > maximum)
                throw new InvalidDataException();
            return new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(new string(text, 0, size));
        }
    }

    internal string Activity(Uri address, out int tasks)
    {
        var request = Request(address, "/api/tray/activity");
        request.Headers["X-Workspace-Token"] = token;
        using (var response = request.GetResponse())
        {
            var data = ReadObject(response);
            var parts = new List<string>();
            if (Convert.ToInt32(data["chatting"]) > 0) parts.Add("对话中");
            int pending = Convert.ToInt32(data["pending"]);
            tasks = Convert.ToInt32(data["tasks"]);
            if (pending > 0) parts.Add(pending + " 条排队");
            return parts.Count > 0 ? String.Join(" · ", parts) : "运行中";
        }
    }

    internal ShutdownResult Stop(Uri address, Process listener)
    {
        try
        {
            if (listener.HasExited)
                return ShutdownResult.Ended;
            var session = Get(address);
            if (listener.HasExited || listener.Id != Pid || session.Pid != Pid
                || session.WorkspaceId != WorkspaceId || session.token != token)
                return ShutdownResult.Unavailable;
            var request = Request(address, "/api/desktop/shutdown");
            request.Method = "POST";
            request.ContentType = "application/json";
            request.Headers["X-Workspace-Token"] = token;
            byte[] body = Encoding.UTF8.GetBytes("{\"mode\":\"graceful\"}");
            request.ContentLength = body.Length;
            using (var stream = request.GetRequestStream())
                stream.Write(body, 0, body.Length);
            using (var response = request.GetResponse())
            {
                object accepted;
                if (ReadObject(response).TryGetValue("shutting_down", out accepted) && Object.Equals(accepted, true))
                    return listener.WaitForExit(10000) ? ShutdownResult.Ended : ShutdownResult.Pending;
            }
        }
        catch (WebException error)
        {
            using (var response = error.Response as HttpWebResponse)
                if (response != null && response.StatusCode == HttpStatusCode.Conflict)
                    return ShutdownResult.Busy;
        }
        catch (Exception) { }
        return ShutdownResult.Unavailable;
    }
}

internal enum ShutdownResult { Pending, Busy, Unavailable, Ended }

internal sealed class WorkspaceTray : IDisposable
{
    private Process child;
    private Uri address;
    private LocalSession session;
    private readonly NotifyIcon tray = new NotifyIcon();
    private Icon icon;
    private bool lightTheme, stopping, checking, disposed;
    private int iconPixels;
    private DateTime refreshAt;
    private TrayPanel panel;

    internal async Task Serve(Process process, Uri url, LocalSession owner, bool open)
    {
        // Only a verified listener owns a visible icon. A simultaneous opener
        // may spend seconds resolving Python or waiting on the workspace lock.
        child = process;
        address = url;
        session = owner;
        UpdateAppearance();
        tray.Text = "AscendFIRst · " + address.Authority;
        tray.MouseDoubleClick += delegate(object sender, MouseEventArgs e) {
            if (e.Button == MouseButtons.Left && !stopping && !disposed && !child.HasExited) Launcher.OpenBrowser(address);
        };
        tray.MouseUp += delegate(object sender, MouseEventArgs e) {
            if (e.Button != MouseButtons.Right || disposed || child.HasExited) return;
            if (panel == null)
                panel = new TrayPanel(address, () => Launcher.OpenBrowser(address), CopyAddress, Quit);
            panel.Appearance(lightTheme);
            panel.Show();
            Refresh();
        };
        var exited = new TaskCompletionSource<bool>();
        EventHandler onExit = delegate { exited.TrySetResult(true); };
        var refresh = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromSeconds(2) };
        refresh.Tick += delegate {
            UpdateAppearance();
            if (panel != null && panel.Visible && DateTime.UtcNow >= refreshAt) Refresh();
        };
        process.Exited += onExit;
        try
        {
            process.EnableRaisingEvents = true;
            if (process.HasExited) return;
            tray.Visible = true;
            refresh.Start();
            if (open) Launcher.OpenBrowser(address);
            // Resume on the WPF dispatcher as soon as the real process exits.
            await exited.Task;
        }
        finally
        {
            refresh.Stop();
            process.Exited -= onExit;
            tray.Visible = false;
        }
    }

    private async void Refresh()
    {
        if (checking || stopping || disposed || panel == null) return;
        checking = true;
        string status;
        int tasks = 0;
        try { status = await Task.Run(() => session.Activity(address, out tasks)); }
        catch (Exception) { status = "连接中…"; }
        checking = false;
        if (disposed || stopping) return;
        panel.Status(status, "", false, tasks);
    }

    private void UpdateAppearance()
    {
        bool light = SystemUsesLightTheme();
        int pixels = TrayIconPixels();
        if (pixels == iconPixels && light == lightTheme)
            return;
        lightTheme = light;
        iconPixels = pixels;
        Icon previous = icon;
        icon = light ? ReadIcon("AscendFIRst.TrayB", pixels) : null;
        icon = icon ?? ReadIcon("AscendFIRst.TrayBReverse", pixels);
        tray.Icon = icon ?? SystemIcons.Application;
        if (panel != null) panel.Appearance(light);
        if (previous != null)
            previous.Dispose();
    }

    private static bool SystemUsesLightTheme()
    {
        try
        {
            object value = Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                                             "SystemUsesLightTheme", 0);
            return value is int && (int)value != 0;
        }
        catch (Exception) { return false; }
    }

    private static Icon ReadIcon(string resource, int pixels)
    {
        try
        {
            using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(resource))
                return stream == null ? null : new Icon(stream, pixels, pixels);
        }
        catch (Exception) { return null; }
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindow(string className, string window);

    [DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(IntPtr window);

    private static int TrayIconPixels()
    {
        try
        {
            uint dpi = GetDpiForWindow(FindWindow("Shell_TrayWnd", null));
            if (dpi > 0)
                return Math.Max(16, (int)Math.Round(16 * dpi / 96.0));
        }
        catch (EntryPointNotFoundException) { }
        return SystemInformation.SmallIconSize.Width;
    }

    private bool CopyAddress()
    {
        try { Clipboard.SetText(address.AbsoluteUri); return true; }
        catch (Exception) { return false; }
    }

    private async void Quit()
    {
        if (stopping || disposed || child.HasExited) return;
        stopping = true;
        panel.Status("正在收尾", "", true);
        var result = await Task.Run(() => session.Stop(address, child));
        if (disposed || result == ShutdownResult.Ended) return;
        if (result == ShutdownResult.Pending)
        {
            // Shutdown was accepted. Keep the icon until the listener actually exits.
            panel.Status("正在收尾", "正在等待后台进程退出", true);
            return;
        }
        stopping = false;
        bool busy = result == ShutdownResult.Busy;
        string note = busy ? "工作完成后可退出" : "暂时无法退出，请重试";
        panel.Status(busy ? "运行中" : "连接中…", note, false);
        refreshAt = DateTime.UtcNow.AddSeconds(4);
        if (!panel.Visible)
            tray.ShowBalloonTip(3500, "AscendFIRst", note, ToolTipIcon.None);
    }

    public void Dispose()
    {
        disposed = true;
        tray.Dispose();
        if (panel != null) panel.Dispose();
        if (icon != null) icon.Dispose();
    }
}
