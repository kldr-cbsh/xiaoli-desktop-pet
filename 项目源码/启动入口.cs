using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;
using System.Reflection;
[assembly: AssemblyTitle("小栗 · 桌面搭子")]
[assembly: AssemblyProduct("小栗智能桌宠")]
[assembly: AssemblyVersion("5.0.0.0")]
internal static class StartPet {
    [STAThread]
    // Main 是 Windows 应用的固定入口，启动过程在独立的方法中实现。
    static int Main() { return Launch_jh(); }
    private static int Launch_jh() {
        try {
            string dir = AppDomain.CurrentDomain.BaseDirectory;
            string script = Path.Combine(dir, "项目源码", "小栗.py");
            string runtime = Path.Combine(dir, "runtime");
            string python = Path.Combine(runtime, "pythonw.exe");
            if (!File.Exists(script) || !File.Exists(python) || !File.Exists(Path.Combine(runtime, "python312._pth")))
                throw new FileNotFoundException("请先完整解压压缩包，保留项目源码和 runtime 两个目录。");
            var info = new ProcessStartInfo(python, "-I -B -X utf8 \"" + script + "\"") {
                WorkingDirectory = runtime, CreateNoWindow = true, UseShellExecute = false
            };
            // 按随包提供的解释器和 Qt 插件运行，避免读取全局 Python 配置。
            foreach (string k in new[] { "PYTHONPATH","PYTHONHOME","PYTHONSTARTUP","QT_PLUGIN_PATH",
                                         "QT_QPA_PLATFORM_PLUGIN_PATH","QML2_IMPORT_PATH","QT_QPA_PLATFORM" })
                info.EnvironmentVariables.Remove(k);
            string win = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
            info.EnvironmentVariables["PATH"] = runtime + ";" + Path.Combine(win,"System32") + ";" + win;
            using (var process = Process.Start(info)) {
                if (process == null) throw new InvalidOperationException("未能启动小栗。");
                if (process.WaitForExit(1800) && process.ExitCode != 0)
                    throw new InvalidOperationException("小栗启动失败，请检查是否已完整解压，或移至较短的本地路径重试。");
            }
            return 0;
        } catch(Exception ex) {
            MessageBox.Show(ex.Message,"小栗",MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
    }
}
