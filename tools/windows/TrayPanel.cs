using System;
using System.Reflection;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;
using Forms = System.Windows.Forms;

// The notify icon remains a native shell icon. Only the small flyout is rendered by WPF.
internal sealed class TrayPanel : IDisposable
{
    internal readonly FrameworkElement Content;
    private readonly Window window;
    private readonly Button open, copy, quit;
    private readonly TextBlock activity, note;
    private readonly DispatcherTimer copied;
    private readonly Geometry copyPath;
    private bool closing;

    internal TrayPanel(Uri address, Action show, Func<bool> copyAddress, Action exit)
    {
        using (var source = Assembly.GetExecutingAssembly().GetManifestResourceStream("AscendFIRst.TrayPanel"))
            Content = (FrameworkElement)XamlReader.Load(source);
        open = Find<Button>("Open");
        copy = Find<Button>("Copy");
        quit = Find<Button>("Quit");
        activity = Find<TextBlock>("Activity");
        note = Find<TextBlock>("QuitNote");
        Find<TextBlock>("Address").Text = address.Authority;
        copyPath = Find<System.Windows.Shapes.Path>("CopyIcon").Data;
        window = new Window {
            Content = Content, Title = Launcher.Product, ResizeMode = ResizeMode.NoResize,
            WindowStyle = WindowStyle.None, ShowInTaskbar = false, Topmost = true,
            AllowsTransparency = true, Background = Brushes.Transparent, SizeToContent = SizeToContent.WidthAndHeight
        };
        window.Deactivated += delegate { if (!closing) window.Hide(); };
        window.PreviewKeyDown += Navigate;
        window.PreviewMouseDown += delegate(object sender, MouseButtonEventArgs e) {
            if (e.OriginalSource == window) window.Hide();
        };
        window.Closing += delegate(object sender, System.ComponentModel.CancelEventArgs e) {
            if (!closing) { e.Cancel = true; window.Hide(); }
        };
        copied = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(1250) };
        copied.Tick += delegate { RestoreCopy(); };
        open.Click += delegate { window.Hide(); show(); };
        copy.Click += delegate {
            bool ok = copyAddress();
            Find<TextBlock>("CopyLabel").Text = ok ? "已复制" : "复制失败";
            if (ok) Find<System.Windows.Shapes.Path>("CopyIcon").Data = Geometry.Parse("M3,9 L7,13 L15,5");
            copied.Stop();
            copied.Start();
        };
        quit.Click += delegate { exit(); };
    }

    private T Find<T>(string name) where T : FrameworkElement { return (T)Content.FindName(name); }
    internal bool Visible { get { return window.IsVisible; } }

    private void RestoreCopy()
    {
        copied.Stop();
        Find<TextBlock>("CopyLabel").Text = "复制地址";
        Find<System.Windows.Shapes.Path>("CopyIcon").Data = copyPath;
    }

    private void Navigate(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.Escape) { window.Hide(); e.Handled = true; return; }
        if (e.Key != Key.Up && e.Key != Key.Down && e.Key != Key.Home && e.Key != Key.End) return;
        e.Handled = true;
        var buttons = new[] { open, copy, quit };
        int current = Array.FindIndex(buttons, b => b.IsKeyboardFocused);
        int last = quit.IsEnabled ? 2 : 1;
        int next = e.Key == Key.Home ? 0 : e.Key == Key.End ? last :
            e.Key == Key.Up ? (current <= 0 ? last : current - 1) : (current + 1) % (last + 1);
        buttons[next].Focus();
    }

    private Brush Tone(string value) { return (SolidColorBrush)new BrushConverter().ConvertFromString(value); }
    internal void Appearance(bool light)
    {
        bool contrast = SystemParameters.HighContrast;
        var res = Content.Resources;
        res["Ink"] = contrast ? SystemColors.WindowTextBrush : Tone(light ? "#242527" : "#F1F1F1");
        res["Mark"] = contrast ? SystemColors.WindowTextBrush : Tone(light ? "#111111" : "#FFFFFF");
        res["Red"] = contrast ? SystemColors.WindowTextBrush : Tone("#EB252C");
        res["Quiet"] = contrast ? SystemColors.WindowTextBrush : Tone(light ? "#707376" : "#B0B1B4");
        res["Paper"] = contrast ? SystemColors.WindowBrush : Tone(light ? "#FFFFFF" : "#242424");
        res["Hover"] = contrast ? SystemColors.ControlBrush : Tone(light ? "#F3F3F3" : "#343434");
        res["Line"] = contrast ? SystemColors.WindowTextBrush : Tone(light ? "#E6E6E6" : "#444444");
    }

    internal void Status(string message, string hint, bool stopping, int tasks = 0)
    {
        activity.Text = message;
        note.Text = hint;
        Find<TextBlock>("TaskCount").Text = tasks > 0 ? tasks + " 个工单进行中" : "";
        open.IsEnabled = copy.IsEnabled = quit.IsEnabled = !stopping;
        Find<TextBlock>("QuitLabel").Text = stopping ? "正在退出…" : "退出工作台";
    }

    internal void Show()
    {
        RestoreCopy();
        // WorkArea and Cursor.Position are device pixels, WPF layout uses 96 dpi coordinates.
        var cursor = Forms.Cursor.Position;
        var area = Forms.Screen.FromPoint(cursor).WorkingArea;
        var handle = new WindowInteropHelper(window).EnsureHandle();
        var deviceToDip = HwndSource.FromHwnd(handle).CompositionTarget.TransformFromDevice;
        Point anchor = deviceToDip.Transform(new Point(cursor.X, cursor.Y));
        Point topLeft = deviceToDip.Transform(new Point(area.Left, area.Top));
        Point bottomRight = deviceToDip.Transform(new Point(area.Right, area.Bottom));
        Content.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
        var size = Content.DesiredSize;
        const double edge = 14; // Leave 8 visible pixels between the panel and the taskbar.
        double x = anchor.X - size.Width / 2;
        double y = anchor.Y - size.Height + edge;
        if (y < topLeft.Y - edge) y = anchor.Y - edge;
        window.Left = Math.Max(topLeft.X - edge, Math.Min(x, bottomRight.X - size.Width + edge));
        window.Top = Math.Max(topLeft.Y - edge, Math.Min(y, bottomRight.Y - size.Height + edge));
        window.Show();
        window.Activate();
        window.Focus();
        if (SystemParameters.ClientAreaAnimation && !SystemParameters.HighContrast)
            Content.BeginAnimation(UIElement.OpacityProperty,
                new DoubleAnimation(.25, 1, TimeSpan.FromMilliseconds(105)) { FillBehavior = FillBehavior.Stop });
    }

    public void Dispose()
    {
        closing = true;
        copied.Stop();
        window.Close();
    }
}
