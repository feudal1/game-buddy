// 右上角常驻「AI陪玩下次刷新倒计时」小窗（2026-11-06）。
// 独立 exe，不依赖 taskbar-host / ts-assistant：由 game-buddy main.ensure_overlay() 在启动时拉起，
// exe 内部单实例互斥（重复拉起自动退出）。轮询 game-buddy 8797 /api/idle-cam，
// AI陪玩开着且有安排（游戏在线，或闲时看一眼排了下次到点/正忙）→ 主屏右上角置顶显示倒计时；
// 没游戏也没排程（闲时看一眼关着 / AI陪玩关）→ 自动隐藏。
// 置顶 + 点击穿透 + 不抢焦点、不进任务栏与 Alt-Tab（独占全屏会被游戏盖住，属系统限制）。
// game-buddy 不可达持续 30 分钟 → 自动退出（下次 game-buddy 启动会再拉起）。
// 构建用系统自带 csc（C#5 语法，别用新语法）：overlay/build.bat。
using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Net.Http;
using System.Windows.Forms;
using Threading = System.Threading;

namespace GameBuddyOverlay
{
    static class Program
    {
        [STAThread]
        static void Main()
        {
            try { DpiAware.SetProcessDPIAware(); } catch { }
            bool createdNew;
            using (var mutex = new Threading.Mutex(true, "game-buddy-overlay", out createdNew))
            {
                if (!createdNew) return;
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.Run(new OverlayForm());
            }
        }

        static class DpiAware
        {
            [System.Runtime.InteropServices.DllImport("user32.dll")]
            internal static extern bool SetProcessDPIAware();
        }
    }

    /// <summary>8797 /api/idle-cam 回包里用得到的字段（正本 game-buddy main.py _buddy_status）。</summary>
    internal class Status
    {
        public bool Reachable;      // 8797 通不通（game-buddy 在不在跑）
        public bool Online;
        public bool AiBuddy = true; // AI陪玩总开关
        public bool GameOnline;
        public bool Busy;           // 上一轮唤醒正在处理 / AI 正在生成回复
        public bool Speaking;       // AI 字幕正在显示（说话中）
        public string Model;        // 当前/最近回复的模型标签（8797 model 字段）
        public double? NextAt;      // 下次到点 epoch 秒；null = 当前不会主动看
        public int? Kills;          // 同伴击杀数（aiped ped.kills 透传）；null = 不显示第二行
    }

    public class OverlayForm : Form
    {
        const string StatusUrl = "http://127.0.0.1:8797/api/idle-cam";
        const int PollMs = 15000;      // 拉状态的节奏（同任务栏徽章）
        const int KeepMs = 5000;       // 巡检：该显示但被藏了（Win+D）/位置不对 → 拉回
        const int GiveUpMinutes = 30;  // game-buddy 持续不可达这么久 → 退出（会被再次拉起）

        readonly Timer _poll = new Timer();
        readonly Timer _tick = new Timer();
        readonly Timer _keep = new Timer();
        readonly HttpClient _http = new HttpClient();
        Status _status;
        DateTime _lastReachable = DateTime.UtcNow;
        string _text = "";
        Color _color = Color.FromArgb(122, 122, 122);
        string _kills = null;
        Color _killsColor = Color.FromArgb(240, 120, 120);

        public OverlayForm()
        {
            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.Manual;
            ShowInTaskbar = false;
            TopMost = true;
            BackColor = Color.FromArgb(26, 26, 26);
            Opacity = 0.82; // WinForms 自动加 WS_EX_LAYERED，整窗半透明，盖在游戏画面上不突兀
            Font = new Font("Microsoft YaHei UI", 9f, FontStyle.Bold);
            Text = "GameBuddyOverlay";
            _http.Timeout = TimeSpan.FromSeconds(4);
            _status = new Status();
            Bounds = PreferredBounds();
            UpdateRegion();

            _poll.Interval = PollMs;
            _poll.Tick += delegate { Poll(); };
            _tick.Interval = 1000;
            _tick.Tick += delegate { Render(); };
            _keep.Interval = KeepMs;
            _keep.Tick += delegate { KeepAlive(); };

            _poll.Start(); _tick.Start(); _keep.Start();
            Poll();
        }

        protected override CreateParams CreateParams
        {
            get
            {
                CreateParams cp = base.CreateParams;
                // TOOLWINDOW=不进 Alt-Tab/任务栏；NOACTIVATE=永不抢焦点；TRANSPARENT=鼠标点击穿透到下层
                cp.ExStyle |= Native.WS_EX_TOOLWINDOW | 0x08000000 /*WS_EX_NOACTIVATE*/ | 0x00000020 /*WS_EX_TRANSPARENT*/;
                return cp;
            }
        }

        protected override bool ShowWithoutActivation { get { return true; } }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            _poll.Stop(); _tick.Stop(); _keep.Stop();
            _http.Dispose();
            base.OnFormClosed(e);
        }

        /// <summary>15 秒拉一次状态；网络动作放线程池，回包切回 UI 线程。</summary>
        void Poll()
        {
            Threading.ThreadPool.QueueUserWorkItem(delegate
            {
                Status st;
                try
                {
                    string json = _http.GetStringAsync(StatusUrl).GetAwaiter().GetResult();
                    st = Parse(json);
                }
                catch
                {
                    st = new Status(); // game-buddy 没在跑 / 还没起来
                }
                try { BeginInvoke((Action)delegate { Apply(st); }); }
                catch (InvalidOperationException) { } // 窗体正在销毁
            });
        }

        static Status Parse(string json)
        {
            Status st = new Status();
            try
            {
                System.Web.Script.Serialization.JavaScriptSerializer ser =
                    new System.Web.Script.Serialization.JavaScriptSerializer();
                System.Collections.Generic.Dictionary<string, object> map =
                    ser.Deserialize<System.Collections.Generic.Dictionary<string, object>>(json);
                if (map == null) return st;
                st.Reachable = true;
                // 注意：8797 是 game-buddy 直出的 _buddy_status，没有 chat-proxy 8787 包装时补的
                // 「online」字段——能通 = game-buddy 在跑，认几个熟脸字段在就当在线。
                if (map.ContainsKey("ai_buddy") || map.ContainsKey("game_online")) st.Online = true;
                if (map.ContainsKey("ai_buddy")) st.AiBuddy = !(map["ai_buddy"] is bool && !(bool)map["ai_buddy"]);
                if (map.ContainsKey("game_online")) st.GameOnline = map["game_online"] is bool && (bool)map["game_online"];
                if (map.ContainsKey("busy")) st.Busy = map["busy"] is bool && (bool)map["busy"];
                if (map.ContainsKey("speaking")) st.Speaking = map["speaking"] is bool && (bool)map["speaking"];
                if (map.ContainsKey("model") && map["model"] != null)
                    st.Model = Convert.ToString(map["model"]);
                if (map.ContainsKey("next_at") && map["next_at"] != null)
                {
                    try { st.NextAt = Convert.ToDouble(map["next_at"]); }
                    catch { st.NextAt = null; }
                }
                if (map.ContainsKey("kills") && map["kills"] != null)
                {
                    try { st.Kills = Convert.ToInt32(map["kills"]); }
                    catch { st.Kills = null; }
                }
                return st;
            }
            catch { return st; }
        }

        /// <summary>该不该显示：game-buddy 在跑 + AI陪玩开着 + 有事可显示。
        /// 游戏在线照旧常显；没游戏时闲时看一眼排了下次到点（NextAt）或正忙着看/说话也显示，
        /// 闲时关着没排程（NextAt null）就不挂个 --:-- 占角落。</summary>
        bool WantVisible()
        {
            Status s = _status;
            return s != null && s.Reachable && s.Online && s.AiBuddy
                && (s.GameOnline || s.NextAt != null || s.Busy || s.Speaking);
        }

        void Apply(Status st)
        {
            if (IsDisposed) return;
            _status = st;
            if (st.Reachable) _lastReachable = DateTime.UtcNow;
            else if ((DateTime.UtcNow - _lastReachable).TotalMinutes >= GiveUpMinutes)
            {
                // game-buddy 半小时没起来过：小窗自己退，下次 game-buddy 启动再拉
                Close();
                return;
            }
            bool want = WantVisible();
            if (want && !Visible) Show();
            if (!want && Visible) Hide();
            Render();
        }

        /// <summary>巡检：该显示却不在（Win+D 藏了）或主屏换了分辨率 → 摆回右上角。</summary>
        void KeepAlive()
        {
            if (IsDisposed || !WantVisible()) return;
            if (!Visible) { Show(); return; }
            Rectangle want = PreferredBounds();
            if (Bounds != want) Bounds = want;
        }

        /// <summary>按最新状态算文案；变了才重摆窗口大小 + 重画。口径同任务栏 GameBuddyBadges。</summary>
        void Render()
        {
            if (IsDisposed || !Visible) return;
            Status s = _status;
            if (s == null) return;
            string text;
            Color color;
            if (s.Busy || s.Speaking)
            {
                // 说话/思考中：能拿到模型名就显示（如 zcode/glm-5.3-flash、SWE、glm-5.3-flash）
                string model = s.Model ?? "";
                text = model.Length > 0 ? "AI陪玩 " + model : "AI陪玩 …";
                color = Color.FromArgb(240, 200, 120);
            }
            else if (s.NextAt == null)
            {
                text = "AI陪玩 --:--";
                color = Color.FromArgb(150, 150, 150);
            }
            else
            {
                double remain = s.NextAt.Value - NowEpoch();
                if (remain < 0) remain = 0;
                long r = (long)remain;
                text = "AI陪玩 " + (r / 60) + ":" + (r % 60).ToString("00");
                color = remain <= 30 ? Color.FromArgb(240, 200, 120) : Color.FromArgb(126, 231, 135);
            }
            string killsText = s.Kills.HasValue ? "击杀 " + s.Kills.Value : null;
            if (text == _text && color == _color && killsText == _kills) return;
            _text = text;
            _color = color;
            _kills = killsText;
            Bounds = PreferredBounds();
            Invalidate();
        }

        /// <summary>本机 epoch 秒（8797 回的 next_at 也是 epoch 秒，同机无时钟差）。</summary>
        static double NowEpoch()
        {
            return (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
        }

        /// <summary>应在的位置：主屏右上角贴边（留 8 逻辑 px），宽随文案自适应。</summary>
        Rectangle PreferredBounds()
        {
            float scale = DpiScale();
            Size pad = new Size((int)Math.Round(10 * scale), (int)Math.Round(4 * scale));
            // 宽度跟实际文案走：模型名会让「AI陪玩 xxx」比倒计时长
            string probe = string.IsNullOrEmpty(_text) ? "AI陪玩 --:--" : _text;
            Size ts = TextRenderer.MeasureText(probe, Font);
            int w = ts.Width + pad.Width * 2;
            int h = ts.Height + pad.Height * 2;
            if (_kills != null)
            {
                Size ks = TextRenderer.MeasureText(_kills, Font);
                if (ks.Width + pad.Width * 2 > w) w = ks.Width + pad.Width * 2;
                h += (int)Math.Round(2 * scale) + ks.Height;
            }
            Rectangle b = PrimaryBounds();
            int margin = (int)Math.Round(8 * scale);
            return new Rectangle(b.Right - w - margin, b.Top + margin, w, h);
        }

        /// <summary>主屏物理像素（Screen.PrimaryScreen 有缓存，枚举实时取）。</summary>
        static Rectangle PrimaryBounds()
        {
            try
            {
                foreach (Screen s in Screen.AllScreens)
                    if (s.Primary) return s.Bounds;
            }
            catch { }
            return SystemInformation.VirtualScreen;
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            base.OnPaint(e);
            Rectangle r = ClientRectangle;
            using (GraphicsPath path = Rounded(r, 6))
            using (SolidBrush brush = new SolidBrush(BackColor))
            {
                e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
                e.Graphics.FillPath(brush, path);
                Size l1 = TextRenderer.MeasureText(_text, Font);
                Size l2 = _kills != null ? TextRenderer.MeasureText(_kills, Font) : Size.Empty;
                int gap = (int)Math.Round(2 * DpiScale());
                int total = l1.Height + (l2.Height > 0 ? gap + l2.Height : 0);
                int y = r.Top + Math.Max(0, (r.Height - total) / 2);
                TextRenderer.DrawText(e.Graphics, _text, Font,
                    new Rectangle(r.Left, y, r.Width, l1.Height), _color, Color.Transparent,
                    TextFormatFlags.HorizontalCenter | TextFormatFlags.Top | TextFormatFlags.SingleLine);
                if (_kills != null)
                {
                    TextRenderer.DrawText(e.Graphics, _kills, Font,
                        new Rectangle(r.Left, y + l1.Height + gap, r.Width, l2.Height), _killsColor, Color.Transparent,
                        TextFormatFlags.HorizontalCenter | TextFormatFlags.Top | TextFormatFlags.SingleLine);
                }
            }
        }

        protected override void OnSizeChanged(EventArgs e)
        {
            base.OnSizeChanged(e);
            UpdateRegion();
        }

        /// <summary>圆角裁剪：窗口本体切成圆角片，盖在游戏/桌面上不像一块生硬的方牌。</summary>
        void UpdateRegion()
        {
            try
            {
                Region old = Region;
                Region = new Region(Rounded(ClientRectangle, 6));
                if (old != null) old.Dispose();
            }
            catch { }
        }

        static GraphicsPath Rounded(Rectangle r, int radius)
        {
            GraphicsPath p = new GraphicsPath();
            if (r.Width <= 0 || r.Height <= 0)
            {
                p.AddRectangle(new Rectangle(0, 0, 1, 1));
                return p;
            }
            int d = Math.Min(radius * 2, Math.Min(r.Width, r.Height));
            p.AddArc(r.Left, r.Top, d, d, 180, 90);
            p.AddArc(r.Right - d, r.Top, d, d, 270, 90);
            p.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
            p.AddArc(r.Left, r.Bottom - d, d, d, 90, 90);
            p.CloseFigure();
            return p;
        }

        static float DpiScale()
        {
            using (Graphics g = Graphics.FromHwnd(IntPtr.Zero)) return g.DpiX / 96f;
        }

        static class Native
        {
            public const int WS_EX_TOOLWINDOW = 0x00000080;
        }
    }
}
