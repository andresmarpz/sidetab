# Moving workload on the Sidetab virtual monitor, for real-capture perf measurements.
#
# Waits for a non-primary monitor (the VDD display) to appear, then animates on it at ~60 Hz:
#   -Mode scroll : a window covering the whole virtual monitor scrolls text + a moving box
#                  (every tile changes every frame, like a fast browser scroll).
#   -Mode drag   : an 900x650 window is dragged around the virtual monitor (move rects + dirty,
#                  like dragging a window with the mouse).
#
#   powershell -ExecutionPolicy Bypass -File tools\bench\workload.ps1 -Mode scroll -Seconds 20
param(
    [ValidateSet("scroll", "drag")] [string]$Mode = "scroll",
    [double]$Seconds = 20,
    [double]$WaitSeconds = 30
)

$src = @"
using System;
using System.Diagnostics;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

public class SidetabWorkload : Form {
    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr v);
    [DllImport("winmm.dll")] static extern uint timeBeginPeriod(uint p);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);

    Rectangle screen; string mode; int frame; Font font = new Font("Consolas", 22);
    public SidetabWorkload(Rectangle s, string m) {
        screen = s; mode = m;
        FormBorderStyle = mode == "scroll" ? FormBorderStyle.None : FormBorderStyle.Sizable;
        StartPosition = FormStartPosition.Manual;
        Text = "Sidetab workload";
        DoubleBuffered = true;
        TopMost = true;
        ShowInTaskbar = false;
        if (mode == "scroll") Bounds = s; else Bounds = new Rectangle(s.X + 50, s.Y + 50, 900, 650);
    }
    Bitmap page;
    void BuildPage() {
        // Pre-render a tall page once; each frame only blits it at a new offset (cheap enough
        // for 60 Hz at 2400x1600, unlike re-drawing the text every frame).
        int w = Math.Max(ClientSize.Width, 1), h = ClientSize.Height * 2;
        page = new Bitmap(w, h, System.Drawing.Imaging.PixelFormat.Format32bppPArgb);
        using (var g = Graphics.FromImage(page)) {
            g.Clear(Color.White);
            for (int i = 0; i * 34 < h; i++)
                g.DrawString("line " + i + "  The quick brown fox jumps over the lazy dog 0123456789",
                    font, (i % 3 == 0) ? Brushes.DarkRed : Brushes.Black, 10, i * 34);
        }
    }
    protected override void OnPaint(PaintEventArgs e) {
        if (page == null || page.Width < ClientSize.Width) BuildPage();
        var g = e.Graphics;
        g.CompositingMode = System.Drawing.Drawing2D.CompositingMode.SourceCopy;
        int off = (frame * 9) % (page.Height / 2);
        g.DrawImageUnscaled(page, 0, -off);
        g.CompositingMode = System.Drawing.Drawing2D.CompositingMode.SourceOver;
        int bx = (int)((Math.Sin(frame / 30.0) * 0.45 + 0.5) * (ClientSize.Width - 160));
        g.FillRectangle(Brushes.RoyalBlue, bx, ClientSize.Height / 2 - 80, 160, 160);
    }
    public void Tick() {
        frame++;
        if (mode == "drag") {
            double t = frame / 90.0;
            int x = screen.X + (int)((Math.Sin(t) * 0.5 + 0.5) * (screen.Width - Width));
            int y = screen.Y + (int)((Math.Cos(t * 0.7) * 0.5 + 0.5) * (screen.Height - Height));
            SetWindowPos(Handle, IntPtr.Zero, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010);
        }
        Invalidate();
    }
    public static int Run(string mode, double seconds, double waitSeconds) {
        SetProcessDpiAwarenessContext(new IntPtr(-4));
        timeBeginPeriod(1);
        var wait = Stopwatch.StartNew();
        Screen target = null;
        while (target == null && wait.Elapsed.TotalSeconds < waitSeconds) {
            foreach (var s in Screen.AllScreens) if (!s.Primary) target = s;
            if (target == null) Thread.Sleep(100);
        }
        if (target == null) { Console.Error.WriteLine("no virtual monitor appeared"); return 2; }
        // The engine switches the new monitor to the tablet mode right after attaching it.
        Thread.Sleep(2500);
        foreach (var s in Screen.AllScreens) if (!s.Primary) target = s;
        Console.WriteLine("workload " + mode + " on " + target.DeviceName + " " + target.Bounds);
        var f = new SidetabWorkload(target.Bounds, mode);
        f.Show();
        var sw = Stopwatch.StartNew();
        long next = 0;
        while (sw.Elapsed.TotalSeconds < seconds && f.Visible) {
            long now = sw.ElapsedTicks * 1000000 / Stopwatch.Frequency;
            if (now >= next) { f.Tick(); next += 16667; if (next < now) next = now + 16667; }
            Application.DoEvents();
            Thread.Sleep(1);
        }
        f.Close();
        Console.WriteLine("workload done, frames=" + f.frame);
        return 0;
    }
}
"@

Add-Type -TypeDefinition $src -ReferencedAssemblies System.Windows.Forms, System.Drawing
exit [SidetabWorkload]::Run($Mode, $Seconds, $WaitSeconds)
