// Screen Bridge Windows installer (C# 5 / .NET Framework 4.x, compiled with csc.exe).
// GUI by default; /silent, /rotate, /uninstall, /delete-data for scripting.
// Portable v2: the standalone agent exe is embedded as resource "ScreenBridgeAgent.exe".
// No Python/Pillow needed on the target PC. Tailscale is downloaded/guided if missing.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Management;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

namespace ScreenBridge
{
    internal class Tokens
    {
        public string Ziggy;
        public string Owner;
        public bool Generated;
    }

    internal class Installer
    {
        public const string Version = "2.0.0";
        public const string TaskName = "ScreenBridgeAgent";
        public const string ResourceName = "ScreenBridgeAgent.exe";
        public const string Port = "8765";
        public const string ServePort = "8443";

        public static string RuntimeDir
        {
            get { return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ScreenBridge"); }
        }
        public static string AppDir { get { return Path.Combine(RuntimeDir, "app"); } }
        public static string AgentPath { get { return Path.Combine(AppDir, "ScreenBridgeAgent.exe"); } }
        public static string LastAddress;
        public static string LastTailscaleStatus = "";
        public static string SetupCopyPath { get { return Path.Combine(AppDir, "ScreenBridgeSetup.exe"); } }
        public static string ConfigPath { get { return Path.Combine(RuntimeDir, "config.json"); } }
        public static string LogsDir { get { return Path.Combine(RuntimeDir, "logs"); } }
        public static string StartMenuDir
        {
            get
            {
                return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "Screen Bridge");
            }
        }
        public static string UninstallKeyPath
        {
            get { return @"Software\Microsoft\Windows\CurrentVersion\Uninstall\ScreenBridge"; }
        }

        // ------------------------------------------------------------------
        // small helpers
        // ------------------------------------------------------------------
        public static void AppendInstallerLog(string line)
        {
            try
            {
                Directory.CreateDirectory(LogsDir);
                File.AppendAllText(Path.Combine(LogsDir, "installer.log"),
                    DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.fffZ") + " " + line + Environment.NewLine,
                    new UTF8Encoding(false));
            }
            catch { }
        }

        public static string EscapeXml(string s)
        {
            return s.Replace("&", "&amp;").Replace("<", "&lt;").Replace(">", "&gt;")
                    .Replace("\"", "&quot;").Replace("'", "&apos;");
        }

        public static string NewToken()
        {
            byte[] bytes = new byte[32];
            using (RandomNumberGenerator rng = RandomNumberGenerator.Create())
            {
                rng.GetBytes(bytes);
            }
            StringBuilder sb = new StringBuilder(64);
            for (int i = 0; i < bytes.Length; i++) sb.Append(bytes[i].ToString("x2"));
            return sb.ToString();
        }

        private class ProcResult
        {
            public int ExitCode;
            public string StdOut = "";
            public string StdErr = "";
        }

        private static ProcResult Run(string file, string args, int timeoutMs, bool log)
        {
            ProcResult r = new ProcResult();
            ProcessStartInfo psi = new ProcessStartInfo(file, args);
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.WindowStyle = ProcessWindowStyle.Hidden;
            StringBuilder outBuf = new StringBuilder();
            StringBuilder errBuf = new StringBuilder();
            using (Process p = new Process())
            {
                p.StartInfo = psi;
                p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e) { if (e.Data != null) outBuf.AppendLine(e.Data); };
                p.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e) { if (e.Data != null) errBuf.AppendLine(e.Data); };
                try
                {
                    p.Start();
                }
                catch (Exception ex)
                {
                    r.ExitCode = -1;
                    r.StdErr = ex.Message;
                    return r;
                }
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();
                if (!p.WaitForExit(timeoutMs))
                {
                    try { p.Kill(); } catch { }
                    r.ExitCode = -2;
                    r.StdErr = "timeout";
                    return r;
                }
                p.WaitForExit();
                r.ExitCode = p.ExitCode;
                r.StdOut = outBuf.ToString();
                r.StdErr = errBuf.ToString();
            }
            if (log)
            {
                string cmdText = Path.GetFileName(file) + " " + args;
                if (cmdText.Length > 160) cmdText = cmdText.Substring(0, 160) + "...";
                AppendInstallerLog("run [" + cmdText + "] -> " + r.ExitCode +
                    (r.StdErr.Trim().Length > 0 ? " err=" + r.StdErr.Trim() : ""));
            }
            return r;
        }

        private static List<string> PathDirs()
        {
            List<string> dirs = new List<string>();
            string path = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string d in path.Split(';'))
            {
                string t = d.Trim().Trim('"');
                if (t.Length > 0) dirs.Add(t);
            }
            return dirs;
        }

        // ------------------------------------------------------------------
        // ACL
        // ------------------------------------------------------------------
        private static void AddFullControl(FileSystemSecurity sec, SecurityIdentifier sid, bool inherit)
        {
            if (inherit)
            {
                sec.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                    InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
                    PropagationFlags.None, AccessControlType.Allow));
            }
            else
            {
                sec.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                    AccessControlType.Allow));
            }
        }

        public static void LockDirectory(string path)
        {
            DirectoryInfo di = new DirectoryInfo(path);
            DirectorySecurity sec = di.GetAccessControl();
            sec.SetAccessRuleProtection(true, false);
            SecurityIdentifier me = WindowsIdentity.GetCurrent().User;
            AddFullControl(sec, me, true);
            AddFullControl(sec, new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null), true);
            AddFullControl(sec, new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null), true);
            di.SetAccessControl(sec);
        }

        public static void LockFile(string path)
        {
            FileInfo fi = new FileInfo(path);
            FileSecurity sec = fi.GetAccessControl();
            sec.SetAccessRuleProtection(true, false);
            SecurityIdentifier me = WindowsIdentity.GetCurrent().User;
            AddFullControl(sec, me, false);
            AddFullControl(sec, new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null), false);
            AddFullControl(sec, new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null), false);
            fi.SetAccessControl(sec);
        }

        // ------------------------------------------------------------------
        // Config
        // ------------------------------------------------------------------
        private static string DefaultConfig(string ziggy, string owner)
        {
            StringBuilder sb = new StringBuilder();
            sb.Append("{\n");
            sb.Append("  \"ziggy_token\": \"" + ziggy + "\",\n");
            sb.Append("  \"owner_token\": \"" + owner + "\",\n");
            sb.Append("  \"host\": \"127.0.0.1\",\n");
            sb.Append("  \"port\": 8765,\n");
            sb.Append("  \"control_minutes\": 15,\n");
            sb.Append("  \"cooldown_s\": 60,\n");
            sb.Append("  \"prompt_timeout_s\": 30,\n");
            sb.Append("  \"allow_local_test_control\": false\n");
            sb.Append("}\n");
            return sb.ToString();
        }

        private static string ExtractToken(string json, string name)
        {
            Match m = Regex.Match(json, "\"" + name + "\"\\s*:\\s*\"([0-9a-fA-F]{16,})\"");
            return m.Success ? m.Groups[1].Value : null;
        }

        public static Tokens EnsureConfig(bool rotate, Action<string> log)
        {
            Tokens t = new Tokens();
            string json = null;
            if (File.Exists(ConfigPath))
            {
                try { json = File.ReadAllText(ConfigPath, Encoding.UTF8); } catch { json = null; }
            }
            string ziggy = json != null ? ExtractToken(json, "ziggy_token") : null;
            string owner = json != null ? ExtractToken(json, "owner_token") : null;
            if (json == null || ziggy == null || owner == null)
            {
                t.Ziggy = NewToken();
                t.Owner = NewToken();
                t.Generated = true;
                File.WriteAllText(ConfigPath, DefaultConfig(t.Ziggy, t.Owner), new UTF8Encoding(false));
                log("Generated new tokens and wrote config.json.");
            }
            else if (rotate)
            {
                t.Ziggy = NewToken();
                t.Owner = NewToken();
                t.Generated = true;
                json = Regex.Replace(json, "(\"ziggy_token\"\\s*:\\s*\")[^\"]*(\")", "${1}" + t.Ziggy + "${2}");
                json = Regex.Replace(json, "(\"owner_token\"\\s*:\\s*\")[^\"]*(\")", "${1}" + t.Owner + "${2}");
                File.WriteAllText(ConfigPath, json, new UTF8Encoding(false));
                log("Rotated both tokens in config.json.");
            }
            else
            {
                t.Ziggy = ziggy;
                t.Owner = owner;
                t.Generated = false;
                log("Kept existing config.json and tokens.");
            }
            LockFile(ConfigPath);
            return t;
        }

        // ------------------------------------------------------------------
        // Embedded files / copies
        // ------------------------------------------------------------------
        private static void ExtractAgent(Action<string> log)
        {
            Assembly asm = Assembly.GetExecutingAssembly();
            using (Stream src = asm.GetManifestResourceStream(ResourceName))
            {
                if (src == null) throw new Exception("embedded agent exe is missing from this installer");
                using (FileStream dst = new FileStream(AgentPath, FileMode.Create, FileAccess.Write))
                {
                    byte[] buf = new byte[65536];
                    int n;
                    while ((n = src.Read(buf, 0, buf.Length)) > 0) dst.Write(buf, 0, n);
                }
            }
            try { File.Delete(Path.Combine(AppDir, "screen_bridge.py")); } catch { }
            string self = Assembly.GetExecutingAssembly().Location;
            if (!string.Equals(Path.GetFullPath(self), Path.GetFullPath(SetupCopyPath), StringComparison.OrdinalIgnoreCase))
            {
                File.Copy(self, SetupCopyPath, true);
            }
            log("Installed standalone agent (no Python needed) + setup copy into " + AppDir);
        }

        // ------------------------------------------------------------------
        // Process / task / tailscale
        // ------------------------------------------------------------------
        private static bool PortListening()
        {
            try
            {
                using (TcpClient c = new TcpClient())
                {
                    IAsyncResult ar = c.BeginConnect("127.0.0.1", 8765, null, null);
                    bool ok = ar.AsyncWaitHandle.WaitOne(400);
                    if (!ok) return false;
                    try { c.EndConnect(ar); } catch { return false; }
                    return true;
                }
            }
            catch { return false; }
        }

        public static void StopAgent(Action<string> log)
        {
            Run("schtasks.exe", "/End /TN " + TaskName, 15000, false);
            try
            {
                string q = "SELECT ProcessId, CommandLine, Name FROM Win32_Process WHERE Name='pythonw.exe' OR Name='python.exe' OR Name='ScreenBridgeAgent.exe'";
                ManagementObjectSearcher searcher = new ManagementObjectSearcher(q);
                foreach (ManagementObject mo in searcher.Get())
                {
                    string cmd = (mo["CommandLine"] as string) ?? "";
                    string pname = (mo["Name"] as string) ?? "";
                    bool isAgentExe = pname.Equals("ScreenBridgeAgent.exe", StringComparison.OrdinalIgnoreCase);
                    if (!isAgentExe && cmd.IndexOf("screen_bridge.py", StringComparison.OrdinalIgnoreCase) < 0) continue;
                    try
                    {
                        int pid = Convert.ToInt32(mo["ProcessId"]);
                        Process.GetProcessById(pid).Kill();
                        log("Stopped agent process pid " + pid + ".");
                    }
                    catch { }
                }
            }
            catch (Exception ex)
            {
                log("Process scan warning: " + ex.Message);
            }
            for (int i = 0; i < 40; i++)
            {
                if (!PortListening()) return;
                Thread.Sleep(200);
            }
            if (PortListening())
            {
                throw new Exception("port 8765 is still in use by another process; stop it and retry");
            }
        }

        public static string FindTailscale()
        {
            foreach (string d in PathDirs())
            {
                string c = Path.Combine(d, "tailscale.exe");
                if (File.Exists(c)) return c;
            }
            string[] extra = new string[]
            {
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Tailscale", "tailscale.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), "Tailscale", "tailscale.exe")
            };
            foreach (string c in extra) if (File.Exists(c)) return c;
            return null;
        }

        private static string TaskXml(string agentPath, string workDir)
        {
            string user = WindowsIdentity.GetCurrent().Name;
            StringBuilder sb = new StringBuilder();
            sb.Append("<?xml version=\"1.0\" encoding=\"UTF-16\"?>\r\n");
            sb.Append("<Task version=\"1.3\" xmlns=\"http://schemas.microsoft.com/windows/2004/02/mit/task\">\r\n");
            sb.Append("  <RegistrationInfo><Description>Screen Bridge agent (VIEW by default) - https://&lt;magicdns&gt;:8443</Description></RegistrationInfo>\r\n");
            sb.Append("  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>" + EscapeXml(user) + "</UserId></LogonTrigger></Triggers>\r\n");
            sb.Append("  <Principals><Principal id=\"Author\"><UserId>" + EscapeXml(user) + "</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>\r\n");
            sb.Append("  <Settings>\r\n");
            sb.Append("    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\r\n");
            sb.Append("    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\r\n");
            sb.Append("    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\r\n");
            sb.Append("    <AllowHardTerminate>true</AllowHardTerminate>\r\n");
            sb.Append("    <StartWhenAvailable>true</StartWhenAvailable>\r\n");
            sb.Append("    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\r\n");
            sb.Append("    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>\r\n");
            sb.Append("    <AllowStartOnDemand>true</AllowStartOnDemand>\r\n");
            sb.Append("    <Enabled>true</Enabled><Hidden>false</Hidden><RunOnlyIfIdle>false</RunOnlyIfIdle>\r\n");
            sb.Append("    <WakeToRun>false</WakeToRun><ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Priority>7</Priority>\r\n");
            sb.Append("    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>\r\n");
            sb.Append("  </Settings>\r\n");
            sb.Append("  <Actions Context=\"Author\"><Exec>\r\n");
            sb.Append("    <Command>" + EscapeXml(agentPath) + "</Command>\r\n");
            sb.Append("    <WorkingDirectory>" + EscapeXml(workDir) + "</WorkingDirectory>\r\n");
            sb.Append("  </Exec></Actions>\r\n");
            sb.Append("</Task>\r\n");
            return sb.ToString();
        }

        public static void RegisterTask(Action<string> log)
        {
            string xmlPath = Path.Combine(Path.GetTempPath(), "screenbridge-task-" + Guid.NewGuid().ToString("N") + ".xml");
            try
            {
                File.WriteAllText(xmlPath, TaskXml(AgentPath, AppDir), Encoding.Unicode);
                ProcResult r = Run("schtasks.exe",
                    "/Create /TN " + TaskName + " /XML \"" + xmlPath + "\" /F", 30000, true);
                if (r.ExitCode != 0)
                {
                    throw new Exception("could not register logon task (" + r.ExitCode + "): " + r.StdErr.Trim() + " " + r.StdOut.Trim());
                }
            }
            finally
            {
                try { File.Delete(xmlPath); } catch { }
            }
            log("Registered logon task '" + TaskName + "' (" + AgentPath + ").");
        }

        public const string TailscaleDownloadUrl = "https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe";

        public static string TailscaleBackendState(string ts)
        {
            try
            {
                ProcResult r = Run(ts, "status --json", 15000, false);
                Match m = Regex.Match(r.StdOut, "\"BackendState\"\\s*:\\s*\"([^\"]+)\"");
                return m.Success ? m.Groups[1].Value : "";
            }
            catch { return ""; }
        }

        public static string TailscaleMagicDns(string ts)
        {
            try
            {
                ProcResult r = Run(ts, "status --json", 15000, false);
                Match m = Regex.Match(r.StdOut, "\"DNSName\"\\s*:\\s*\"([^\"]+)\"");
                if (!m.Success) return null;
                string name = m.Groups[1].Value.TrimEnd('.');
                return name.Length > 0 ? name : null;
            }
            catch { return null; }
        }

        // Finds Tailscale; in GUI mode offers to download+install it and guides
        // the one manual step (logging into Tailscale). Returns exe path or null.
        public static string EnsureTailscale(Action<string> log, bool interactive)
        {
            string ts = FindTailscale();
            if (ts == null)
            {
                if (!interactive)
                {
                    LastTailscaleStatus = "Tailscale is not installed. Run ScreenBridgeSetup.exe (GUI) once to install it, or install Tailscale yourself, log in, then run setup again.";
                    log("ACTION NEEDED: " + LastTailscaleStatus);
                    return null;
                }
                DialogResult dr = MessageBox.Show(
                    "Tailscale is not installed on this PC.\n\n" +
                    "Screen Bridge is reachable only through your private Tailscale network, so it is required.\n\n" +
                    "Download and install Tailscale now? (official installer from pkgs.tailscale.com)",
                    "Screen Bridge Setup", MessageBoxButtons.YesNo, MessageBoxIcon.Question);
                if (dr != DialogResult.Yes)
                {
                    LastTailscaleStatus = "Tailscale not installed (skipped). Install Tailscale, log in, then click Retry Tailscale.";
                    log("ACTION NEEDED: " + LastTailscaleStatus);
                    return null;
                }
                try
                {
                    log("Downloading Tailscale installer...");
                    ServicePointManager.SecurityProtocol |= (SecurityProtocolType)3072; // TLS 1.2
                    string setupPath = Path.Combine(Path.GetTempPath(), "tailscale-setup-latest.exe");
                    using (WebClient wc = new WebClient())
                    {
                        wc.DownloadFile(TailscaleDownloadUrl, setupPath);
                    }
                    log("Running Tailscale installer (approve the Windows admin prompt)...");
                    ProcessStartInfo psi = new ProcessStartInfo(setupPath);
                    psi.UseShellExecute = true;
                    psi.Verb = "runas";
                    using (Process proc = Process.Start(psi))
                    {
                        proc.WaitForExit();
                    }
                }
                catch (Exception ex)
                {
                    LastTailscaleStatus = "Tailscale download/install failed: " + ex.Message + " Install it manually from tailscale.com/download, log in, then click Retry Tailscale.";
                    log("ACTION NEEDED: " + LastTailscaleStatus);
                    return null;
                }
                ts = FindTailscale();
                if (ts == null)
                {
                    LastTailscaleStatus = "Tailscale installer finished but tailscale.exe was not found. Finish the Tailscale install, log in, then click Retry Tailscale.";
                    log("ACTION NEEDED: " + LastTailscaleStatus);
                    return null;
                }
                log("Tailscale installed: " + ts);
            }
            string state = TailscaleBackendState(ts);
            if (!string.Equals(state, "Running", StringComparison.OrdinalIgnoreCase))
            {
                if (!interactive)
                {
                    LastTailscaleStatus = "Tailscale is installed but not logged in (state: " + (state.Length > 0 ? state : "unknown") + "). Log into Tailscale on this PC, then run setup again.";
                    log("ACTION NEEDED: " + LastTailscaleStatus);
                    return ts;
                }
                MessageBox.Show(
                    "One manual step: log into Tailscale.\n\n" +
                    "Click OK and a browser/sign-in window will open. Sign in with the same account as your other devices.\n\n" +
                    "Setup will wait and continue automatically once Tailscale is connected.",
                    "Screen Bridge Setup", MessageBoxButtons.OK, MessageBoxIcon.Information);
                try
                {
                    ProcessStartInfo psi = new ProcessStartInfo(ts, "up");
                    psi.UseShellExecute = true;
                    Process.Start(psi);
                }
                catch (Exception ex)
                {
                    log("Could not launch 'tailscale up': " + ex.Message + " Open Tailscale from the Start Menu and log in.");
                }
                log("Waiting for Tailscale login (up to 3 minutes)...");
                Stopwatch wait = Stopwatch.StartNew();
                while (wait.Elapsed.TotalSeconds < 180)
                {
                    if (string.Equals(TailscaleBackendState(ts), "Running", StringComparison.OrdinalIgnoreCase)) break;
                    Thread.Sleep(3000);
                }
                state = TailscaleBackendState(ts);
                if (!string.Equals(state, "Running", StringComparison.OrdinalIgnoreCase))
                {
                    LastTailscaleStatus = "Tailscale is still not logged in (state: " + (state.Length > 0 ? state : "unknown") + "). Log into Tailscale, then click Retry Tailscale.";
                    log("ACTION NEEDED: " + LastTailscaleStatus);
                    return ts;
                }
            }
            log("Tailscale connected.");
            return ts;
        }

        // Configures Serve and returns the real https address, or null.
        public static string ConfigureServe(Action<string> log, bool interactive)
        {
            LastAddress = null;
            string ts = EnsureTailscale(log, interactive);
            if (ts == null) return null;
            if (!string.Equals(TailscaleBackendState(ts), "Running", StringComparison.OrdinalIgnoreCase))
                return null; // status already explained by EnsureTailscale
            ProcResult r = Run(ts, "serve --bg --https=" + ServePort + " http://127.0.0.1:" + Port, 30000, true);
            if (r.ExitCode != 0)
            {
                LastTailscaleStatus = "Tailscale Serve failed (" + r.ExitCode + "): " + (r.StdErr.Trim() + " " + r.StdOut.Trim()) + " Fix Tailscale, then click Retry Tailscale.";
                log("ACTION NEEDED: " + LastTailscaleStatus);
                return null;
            }
            string dns = TailscaleMagicDns(ts);
            if (dns == null)
            {
                LastTailscaleStatus = "Serve is configured but the MagicDNS name could not be read. Check 'tailscale status', then click Retry Tailscale.";
                log("ACTION NEEDED: " + LastTailscaleStatus);
                return null;
            }
            LastAddress = "https://" + dns + ":" + ServePort;
            LastTailscaleStatus = "Connected: " + LastAddress;
            log("Tailscale Serve configured: " + LastAddress + " -> http://127.0.0.1:" + Port);
            return LastAddress;
        }

        public static string ReadOwnerToken()
        {
            try
            {
                if (!File.Exists(ConfigPath)) return null;
                string json = File.ReadAllText(ConfigPath, Encoding.UTF8);
                return ExtractToken(json, "owner_token");
            }
            catch { return null; }
        }

        public static bool ReadPillHidden()
        {
            try
            {
                if (!File.Exists(ConfigPath)) return false;
                string json = File.ReadAllText(ConfigPath, Encoding.UTF8);
                Match m = Regex.Match(json, "\"pill_hidden\"\\s*:\\s*(true|false)");
                return m.Success && m.Groups[1].Value == "true";
            }
            catch { return false; }
        }

        public static void SetPillHidden(string token, bool hidden, Action<string> log)
        {
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:8765/v1/pill");
                req.Method = "POST";
                req.ContentType = "application/json";
                req.Timeout = 5000;
                req.ReadWriteTimeout = 5000;
                req.Headers["Authorization"] = "Bearer " + token;
                byte[] data = Encoding.UTF8.GetBytes("{\"hidden\":" + (hidden ? "true" : "false") + "}");
                req.ContentLength = data.Length;
                using (Stream s = req.GetRequestStream()) s.Write(data, 0, data.Length);
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                using (StreamReader sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8))
                {
                    string body = sr.ReadToEnd();
                    if (resp.StatusCode == HttpStatusCode.OK)
                        log(hidden ? "Status pill is now hidden completely (Ctrl+Alt+H shows it again)." : "Status pill is visible.");
                    else
                        log("WARNING: pill visibility returned " + (int)resp.StatusCode + ": " + body);
                }
            }
            catch (Exception ex)
            {
                log("WARNING: could not set pill visibility: " + ex.Message);
            }
        }

        public static double StartAgent(Action<string> log)
        {
            string token = ReadOwnerToken();
            if (token == null) throw new Exception("Screen Bridge is not installed yet (no config.json).");
            ProcResult run = Run("schtasks.exe", "/Run /TN " + TaskName, 15000, true);
            if (run.ExitCode != 0)
                throw new Exception("could not start the scheduled task (" + run.ExitCode + "): " + run.StdErr.Trim());
            log("Starting agent and waiting for /v1/health...");
            Stopwatch sw = Stopwatch.StartNew();
            bool healthy = false;
            while (sw.Elapsed.TotalSeconds < 15)
            {
                if (HealthOk(token)) { healthy = true; break; }
                Thread.Sleep(250);
            }
            if (!healthy) throw new Exception("agent did not answer health within 30 s. Check " + Path.Combine(LogsDir, "agent.log"));
            log("Agent healthy after " + sw.Elapsed.TotalSeconds.ToString("0.00") + " s in VIEW ONLY.");
            return sw.Elapsed.TotalSeconds;
        }

        private static bool HealthOk(string token)
        {
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:8765/v1/health");
                req.Timeout = 2500;
                req.ReadWriteTimeout = 2500;
                req.Headers["Authorization"] = "Bearer " + token;
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                using (StreamReader sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8))
                {
                    string body = sr.ReadToEnd();
                    return resp.StatusCode == HttpStatusCode.OK && body.Contains("\"ok\": true") && body.Contains("\"mode\": \"view\"");
                }
            }
            catch { return false; }
        }

        // ------------------------------------------------------------------
        // Shortcuts + Add/Remove Programs entry
        // ------------------------------------------------------------------
        public static void CreateShortcutsAndRegistry(Action<string> log)
        {
            try
            {
                Directory.CreateDirectory(StartMenuDir);
                Type shellType = Type.GetTypeFromProgID("WScript.Shell");
                object shell = Activator.CreateInstance(shellType);
                try
                {
                    CreateShortcut(shellType, shell, Path.Combine(StartMenuDir, "Screen Bridge Setup.lnk"),
                        SetupCopyPath, "", "Screen Bridge Setup", AppDir);
                    CreateShortcut(shellType, shell, Path.Combine(StartMenuDir, "Uninstall Screen Bridge.lnk"),
                        SetupCopyPath, "/uninstall", "Uninstall Screen Bridge", AppDir);
                }
                finally
                {
                    try { System.Runtime.InteropServices.Marshal.ReleaseComObject(shell); } catch { }
                }
                using (RegistryKey k = Registry.CurrentUser.CreateSubKey(UninstallKeyPath))
                {
                    k.SetValue("DisplayName", "Screen Bridge");
                    k.SetValue("DisplayVersion", Version);
                    k.SetValue("Publisher", "MegahCoder");
                    k.SetValue("InstallLocation", AppDir);
                    k.SetValue("DisplayIcon", SetupCopyPath + ",0");
                    k.SetValue("UninstallString", "\"" + SetupCopyPath + "\" /uninstall");
                    k.SetValue("NoModify", 1, RegistryValueKind.DWord);
                    k.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                    long size = 0;
                    try
                    {
                        foreach (string f in Directory.GetFiles(AppDir)) size += new FileInfo(f).Length;
                    }
                    catch { }
                    k.SetValue("EstimatedSize", (int)Math.Max(1, size / 1024), RegistryValueKind.DWord);
                }
                log("Added Start Menu shortcuts and Apps & Features entry.");
            }
            catch (Exception ex)
            {
                log("WARNING: shortcuts/registry: " + ex.Message);
            }
        }

        private static void CreateShortcut(Type shellType, object shell, string lnkPath, string target, string args, string desc, string workDir)
        {
            object sc = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnkPath });
            Type t = sc.GetType();
            t.InvokeMember("TargetPath", BindingFlags.SetProperty, null, sc, new object[] { target });
            t.InvokeMember("Arguments", BindingFlags.SetProperty, null, sc, new object[] { args });
            t.InvokeMember("Description", BindingFlags.SetProperty, null, sc, new object[] { desc });
            t.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, sc, new object[] { workDir });
            t.InvokeMember("IconLocation", BindingFlags.SetProperty, null, sc, new object[] { target + ",0" });
            t.InvokeMember("Save", BindingFlags.InvokeMethod, null, sc, null);
            System.Runtime.InteropServices.Marshal.ReleaseComObject(sc);
        }

        private static void RemoveShortcutsAndRegistry(Action<string> log)
        {
            try
            {
                if (Directory.Exists(StartMenuDir)) Directory.Delete(StartMenuDir, true);
                using (RegistryKey k = Registry.CurrentUser.OpenSubKey(UninstallKeyPath, true))
                {
                    if (k != null) k.SetValue("UninstallString", "\"" + SetupCopyPath + "\" /uninstall-pending");
                }
                Registry.CurrentUser.DeleteSubKeyTree(UninstallKeyPath, false);
            }
            catch (Exception ex)
            {
                if (log != null) log("Shortcut/registry cleanup warning: " + ex.Message);
            }
        }

        // ------------------------------------------------------------------
        // Install / Uninstall
        // ------------------------------------------------------------------
        public static Tokens Install(bool rotate, bool? hidePill, Action<string> log, bool interactive)
        {
            AppendInstallerLog("install start rotate=" + rotate + " version=" + Version);
            log("Screen Bridge " + Version + " (standalone agent, no Python needed).");
            Directory.CreateDirectory(RuntimeDir);
            Directory.CreateDirectory(AppDir);
            Directory.CreateDirectory(LogsDir);
            LockDirectory(RuntimeDir);

            log("Stopping any running Screen Bridge agent...");
            StopAgent(log);

            ExtractAgent(log);
            Tokens tokens = EnsureConfig(rotate, log);

            RegisterTask(log);
            ConfigureServe(log, interactive);

            ProcResult run = Run("schtasks.exe", "/Run /TN " + TaskName, 15000, true);
            if (run.ExitCode != 0) throw new Exception("could not start the scheduled task (" + run.ExitCode + ")");
            log("Starting agent and waiting for /v1/health...");
            Stopwatch sw = Stopwatch.StartNew();
            bool healthy = false;
            while (sw.Elapsed.TotalSeconds < 30)
            {
                if (HealthOk(tokens.Owner)) { healthy = true; break; }
                Thread.Sleep(250);
            }
            if (!healthy)
            {
                throw new Exception("agent did not answer health within 15 s. Check " + Path.Combine(LogsDir, "agent.log"));
            }
            log("Agent healthy after " + sw.Elapsed.TotalSeconds.ToString("0.00") + " s in VIEW ONLY.");
            if (hidePill.HasValue) SetPillHidden(tokens.Owner, hidePill.Value, log);

            CreateShortcutsAndRegistry(log);
            AppendInstallerLog("install ok");
            log("Install complete.");
            return tokens;
        }

        public static void Uninstall(bool deleteData, Action<string> log)
        {
            AppendInstallerLog("uninstall start deleteData=" + deleteData);
            try { StopAgent(log); } catch (Exception ex) { log("Stop warning: " + ex.Message); }
            ProcResult r = Run("schtasks.exe", "/Delete /TN " + TaskName + " /F", 15000, true);
            log(r.ExitCode == 0 ? "Removed scheduled task '" + TaskName + "'." : "Scheduled task was not present.");
            string ts = FindTailscale();
            if (ts != null)
            {
                Run(ts, "serve clear https:" + ServePort, 20000, true);
                ProcResult st = Run(ts, "serve status", 15000, false);
                if ((st.StdOut + st.StdErr).Contains(":" + ServePort))
                {
                    Run(ts, "serve reset", 15000, true);
                }
                log("Removed Tailscale Serve mapping on :" + ServePort + ".");
            }
            RemoveShortcutsAndRegistry(log);
            string target = deleteData ? RuntimeDir : AppDir;
            // The running exe may live in AppDir/RuntimeDir, so delete after exit.
            string args = "/c timeout /t 2 /nobreak >nul & rmdir /s /q \"" + target + "\"";
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo("cmd.exe", args);
                psi.CreateNoWindow = true;
                psi.UseShellExecute = false;
                psi.WindowStyle = ProcessWindowStyle.Hidden;
                Process.Start(psi);
            }
            catch (Exception ex) { log("Cleanup warning: " + ex.Message); }
            log(deleteData ? "Removing all Screen Bridge files (config, tokens, logs)." : "Removed program files; kept config, tokens and logs.");
            log("Uninstall complete.");
            AppendInstallerLog("uninstall ok");
        }
    }

    // ----------------------------------------------------------------------
    // GUI
    // ----------------------------------------------------------------------
    internal class MainForm : Form
    {
        private static readonly Color Bg = Color.FromArgb(20, 24, 27);
        private static readonly Color PanelBg = Color.FromArgb(15, 19, 22);
        private static readonly Color Border = Color.FromArgb(43, 52, 59);
        private static readonly Color Fg = Color.FromArgb(230, 237, 242);
        private static readonly Color Muted = Color.FromArgb(154, 167, 178);
        private static readonly Color Accent = Color.FromArgb(47, 111, 94);
        private static readonly Color AccentHover = Color.FromArgb(58, 134, 115);
        private static readonly Color Secondary = Color.FromArgb(35, 43, 49);

        private Label statusLabel;
        private TextBox logBox;
        private Button installButton;
        private Button stopButton;
        private Button runButton;
        private Button uninstallButton;
        private CheckBox rotateBox;
        private CheckBox hidePillBox;
        private Panel tokenBorder;
        private Panel tokenPanel;
        private TextBox ziggyBox;
        private TextBox ownerBox;
        private TextBox addressBox;
        private Button retryTsButton;
        private Label tsStatusLabel;
        private Label copyNote;
        private Label installedLabel;
        private bool busy;

        public MainForm()
        {
            Text = "Screen Bridge Setup";
            ClientSize = new Size(600, 452);
            FormBorderStyle = FormBorderStyle.FixedSingle;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Bg;
            ForeColor = Fg;
            Font = new Font("Segoe UI", 9.5f);
            AutoScaleMode = AutoScaleMode.Dpi;

            Label title = new Label();
            title.Text = "Screen Bridge";
            title.Font = new Font("Segoe UI", 18f, FontStyle.Bold);
            title.ForeColor = Fg;
            title.AutoSize = true;
            title.Location = new Point(26, 20);
            Controls.Add(title);

            Label sub = new Label();
            sub.Text = "Eyes and hands for Ziggy on this PC, reachable only over your private tailnet.";
            sub.ForeColor = Muted;
            sub.AutoSize = true;
            sub.Location = new Point(29, 62);
            Controls.Add(sub);

            Panel rule = new Panel();
            rule.BackColor = Border;
            rule.Location = new Point(29, 92);
            rule.Size = new Size(542, 1);
            Controls.Add(rule);

            installedLabel = new Label();
            installedLabel.ForeColor = Muted;
            installedLabel.AutoSize = false;
            installedLabel.Location = new Point(29, 104);
            installedLabel.Size = new Size(542, 34);
            installedLabel.Text = "One-time run on any Windows PC: installs the standalone agent, a logon task and Tailscale Serve on :8443.\nNo Python needed. Starts in VIEW ONLY until you enable control.";
            Controls.Add(installedLabel);

            rotateBox = new CheckBox();
            rotateBox.Text = "Replace both tokens (Ziggy and the phone will need the new ones)";
            rotateBox.ForeColor = Muted;
            rotateBox.AutoSize = true;
            rotateBox.Location = new Point(29, 140);
            rotateBox.Enabled = File.Exists(Installer.ConfigPath);
            Controls.Add(rotateBox);

            hidePillBox = new CheckBox();
            hidePillBox.Text = "Hide the status indicator completely (Ctrl+Alt+H shows it again)";
            hidePillBox.ForeColor = Muted;
            hidePillBox.AutoSize = true;
            hidePillBox.Location = new Point(29, 162);
            hidePillBox.Checked = Installer.ReadPillHidden();
            Controls.Add(hidePillBox);

            installButton = MakeButton("Install", Accent, Color.White, true);
            installButton.Location = new Point(29, 194);
            installButton.Size = new Size(130, 36);
            installButton.Click += delegate { StartInstall(); };
            Controls.Add(installButton);

            stopButton = MakeButton("Stop", Secondary, Fg, false);
            stopButton.Location = new Point(167, 194);
            stopButton.Size = new Size(84, 36);
            stopButton.Click += delegate { StartStop(); };
            Controls.Add(stopButton);

            runButton = MakeButton("Run", Secondary, Fg, false);
            runButton.Location = new Point(259, 194);
            runButton.Size = new Size(84, 36);
            runButton.Click += delegate { StartRun(); };
            Controls.Add(runButton);

            uninstallButton = MakeButton("Uninstall", Secondary, Fg, false);
            uninstallButton.Location = new Point(351, 194);
            uninstallButton.Size = new Size(110, 36);
            uninstallButton.Click += delegate { StartUninstall(); };
            Controls.Add(uninstallButton);

            statusLabel = new Label();
            statusLabel.Text = "Ready.";
            statusLabel.ForeColor = Fg;
            statusLabel.AutoSize = false;
            statusLabel.Location = new Point(29, 236);
            statusLabel.Size = new Size(542, 20);
            statusLabel.TextAlign = ContentAlignment.MiddleLeft;
            Controls.Add(statusLabel);

            logBox = new TextBox();
            logBox.Multiline = true;
            logBox.ReadOnly = true;
            logBox.ScrollBars = ScrollBars.Vertical;
            logBox.BackColor = PanelBg;
            logBox.ForeColor = Muted;
            logBox.BorderStyle = BorderStyle.None;
            logBox.Font = new Font("Consolas", 8.75f);
            logBox.Location = new Point(29, 262);
            logBox.Size = new Size(542, 136);
            Controls.Add(logBox);

            tokenBorder = new Panel();
            tokenBorder.BackColor = Border;
            tokenBorder.Location = new Point(29, 412);
            tokenBorder.Size = new Size(542, 248);
            tokenBorder.Visible = false;
            Controls.Add(tokenBorder);

            tokenPanel = new Panel();
            tokenPanel.BackColor = Bg;
            tokenPanel.Location = new Point(1, 1);
            tokenPanel.Size = new Size(540, 246);
            tokenBorder.Controls.Add(tokenPanel);

            Label tpTitle = new Label();
            tpTitle.Text = "Tokens";
            tpTitle.Font = new Font("Segoe UI", 11f, FontStyle.Bold);
            tpTitle.ForeColor = Fg;
            tpTitle.AutoSize = true;
            tpTitle.Location = new Point(16, 12);
            tokenPanel.Controls.Add(tpTitle);

            Label tpSub = new Label();
            tpSub.Text = "Copy these now into Muse (Ziggy token) and the phone APK (owner token).";
            tpSub.ForeColor = Muted;
            tpSub.AutoSize = true;
            tpSub.Location = new Point(16, 38);
            tokenPanel.Controls.Add(tpSub);

            tokenPanel.Controls.Add(MakeTokenLabel("Ziggy token", 70));
            ziggyBox = MakeTokenBox(90);
            tokenPanel.Controls.Add(ziggyBox);
            Button copyZ = MakeButton("Copy", Secondary, Fg, false);
            copyZ.Location = new Point(448, 86);
            copyZ.Size = new Size(76, 26);
            copyZ.Click += delegate { CopyToken(ziggyBox, "Ziggy token copied."); };
            tokenPanel.Controls.Add(copyZ);

            tokenPanel.Controls.Add(MakeTokenLabel("Owner token (APK only)", 124));
            ownerBox = MakeTokenBox(144);
            tokenPanel.Controls.Add(ownerBox);
            Button copyO = MakeButton("Copy", Secondary, Fg, false);
            copyO.Location = new Point(448, 140);
            copyO.Size = new Size(76, 26);
            copyO.Click += delegate { CopyToken(ownerBox, "Owner token copied."); };
            tokenPanel.Controls.Add(copyO);

            tokenPanel.Controls.Add(MakeTokenLabel("Connection address (give this + Ziggy token to Muse)", 178));
            addressBox = MakeTokenBox(198);
            tokenPanel.Controls.Add(addressBox);
            Button copyA = MakeButton("Copy", Secondary, Fg, false);
            copyA.Location = new Point(448, 194);
            copyA.Size = new Size(76, 26);
            copyA.Click += delegate { CopyToken(addressBox, "Address copied."); };
            tokenPanel.Controls.Add(copyA);

            tsStatusLabel = new Label();
            tsStatusLabel.ForeColor = Muted;
            tsStatusLabel.AutoSize = false;
            tsStatusLabel.Location = new Point(16, 224);
            tsStatusLabel.Size = new Size(340, 16);
            tsStatusLabel.Font = new Font("Segoe UI", 8.25f);
            tokenPanel.Controls.Add(tsStatusLabel);

            retryTsButton = MakeButton("Retry Tailscale", Secondary, Fg, false);
            retryTsButton.Location = new Point(368, 220);
            retryTsButton.Size = new Size(156, 26);
            retryTsButton.Visible = false;
            retryTsButton.Click += delegate { StartRetryTailscale(); };
            tokenPanel.Controls.Add(retryTsButton);

            copyNote = new Label();
            copyNote.ForeColor = Muted;
            copyNote.AutoSize = false;
            copyNote.Location = new Point(16, 228);
            copyNote.Size = new Size(508, 16);
            copyNote.Font = new Font("Segoe UI", 8.25f);
            copyNote.Text = "";
            copyNote.Visible = false;
            tokenPanel.Controls.Add(copyNote);

            tokenPanel.Visible = false;
            if (File.Exists(Installer.ConfigPath))
            {
                installedLabel.Text = "Screen Bridge is already installed on this PC. Install updates the agent and keeps your tokens.";
            }
        }

        private Label MakeTokenLabel(string text, int y)
        {
            Label l = new Label();
            l.Text = text;
            l.ForeColor = Muted;
            l.AutoSize = true;
            l.Location = new Point(16, y);
            return l;
        }

        private TextBox MakeTokenBox(int y)
        {
            TextBox b = new TextBox();
            b.ReadOnly = true;
            b.BackColor = PanelBg;
            b.ForeColor = Fg;
            b.BorderStyle = BorderStyle.FixedSingle;
            b.Font = new Font("Consolas", 8.25f);
            b.Location = new Point(16, y);
            b.Size = new Size(424, 24);
            return b;
        }

        private Button MakeButton(string text, Color back, Color fore, bool bold)
        {
            Button b = new Button();
            b.Text = text;
            b.FlatStyle = FlatStyle.Flat;
            b.FlatAppearance.BorderSize = 0;
            b.FlatAppearance.MouseOverBackColor = back == Accent ? AccentHover : Color.FromArgb(46, 57, 65);
            b.BackColor = back;
            b.ForeColor = fore;
            b.Font = new Font("Segoe UI", 9.5f, bold ? FontStyle.Bold : FontStyle.Regular);
            b.Cursor = Cursors.Hand;
            b.UseVisualStyleBackColor = false;
            b.TabStop = true;
            return b;
        }

        private void CopyToken(TextBox box, string message)
        {
            if (box.TextLength == 0) return;
            try
            {
                Clipboard.SetText(box.Text);
                statusLabel.Text = message;
            }
            catch { statusLabel.Text = "Clipboard busy, select and copy manually."; }
        }

        private void LogLine(string line)
        {
            if (InvokeRequired)
            {
                BeginInvoke(new Action<string>(LogLine), line);
                return;
            }
            logBox.AppendText(line + Environment.NewLine);
        }

        private void SetBusy(bool value, string status)
        {
            busy = value;
            installButton.Enabled = !value;
            stopButton.Enabled = !value;
            runButton.Enabled = !value;
            uninstallButton.Enabled = !value;
            rotateBox.Enabled = !value && File.Exists(Installer.ConfigPath);
            hidePillBox.Enabled = !value;
            statusLabel.Text = status;
        }

        private void StartInstall()
        {
            if (busy) return;
            bool rotate = rotateBox.Checked;
            bool? hidePill = hidePillBox.Checked;
            tokenBorder.Visible = false;
            tokenPanel.Visible = false;
            ClientSize = new Size(600, 452);
            logBox.Clear();
            SetBusy(true, "Installing...");
            Thread t = new Thread(delegate()
            {
                try
                {
                    Tokens tokens = Installer.Install(rotate, hidePill, LogLine, true);
                    BeginInvoke(new Action<Tokens>(delegate(Tokens tk)
                    {
                        ziggyBox.Text = tk.Ziggy;
                        ownerBox.Text = tk.Owner;
                        addressBox.Text = Installer.LastAddress ?? "";
                        tsStatusLabel.Text = Installer.LastAddress != null
                            ? "Tailscale connected. Tokens live only in config.json (never in logs)."
                            : Installer.LastTailscaleStatus;
                        retryTsButton.Visible = Installer.LastAddress == null;
                        tokenBorder.Visible = true;
                        tokenPanel.Visible = true;
                        ClientSize = new Size(600, 688);
                        installedLabel.Text = "Installed. The agent is running in VIEW ONLY and starts at every logon.";
                        SetBusy(false, Installer.LastAddress != null ? "Installed - agent healthy." : "Installed locally - Tailscale step still needed (see below).");
                    }), tokens);
                }
                catch (Exception ex)
                {
                    Installer.AppendInstallerLog("install FAILED: " + ex.Message);
                    LogLine("ERROR: " + ex.Message);
                    BeginInvoke(new Action(delegate()
                    {
                        SetBusy(false, "Install failed.");
                    }));
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        private void StartRetryTailscale()
        {
            if (busy) return;
            SetBusy(true, "Checking Tailscale...");
            Thread t = new Thread(delegate()
            {
                try
                {
                    string addr = Installer.ConfigureServe(LogLine, true);
                    BeginInvoke(new Action(delegate()
                    {
                        addressBox.Text = addr ?? "";
                        tsStatusLabel.Text = addr != null ? "Tailscale connected." : Installer.LastTailscaleStatus;
                        retryTsButton.Visible = addr == null;
                        SetBusy(false, addr != null ? "Connected: " + addr : "Tailscale step still needed.");
                    }));
                }
                catch (Exception ex)
                {
                    LogLine("ERROR: " + ex.Message);
                    BeginInvoke(new Action(delegate() { SetBusy(false, "Tailscale retry failed."); }));
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        private void StartStop()
        {
            if (busy) return;
            logBox.Clear();
            SetBusy(true, "Stopping...");
            Thread t = new Thread(delegate()
            {
                try
                {
                    Installer.StopAgent(LogLine);
                    LogLine("Agent stopped.");
                    BeginInvoke(new Action(delegate()
                    {
                        SetBusy(false, "Stopped.");
                    }));
                }
                catch (Exception ex)
                {
                    Installer.AppendInstallerLog("stop FAILED: " + ex.Message);
                    LogLine("ERROR: " + ex.Message);
                    BeginInvoke(new Action(delegate() { SetBusy(false, "Stop failed."); }));
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        private void StartRun()
        {
            if (busy) return;
            logBox.Clear();
            SetBusy(true, "Starting...");
            Thread t = new Thread(delegate()
            {
                try
                {
                    Installer.StartAgent(LogLine);
                    BeginInvoke(new Action(delegate()
                    {
                        SetBusy(false, "Running - agent healthy.");
                    }));
                }
                catch (Exception ex)
                {
                    Installer.AppendInstallerLog("run FAILED: " + ex.Message);
                    LogLine("ERROR: " + ex.Message);
                    BeginInvoke(new Action(delegate() { SetBusy(false, "Run failed."); }));
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        private void StartUninstall()
        {
            if (busy) return;
            DialogResult dr = MessageBox.Show(this,
                "Remove Screen Bridge from this PC?\n\n" +
                "YES  = remove everything, including tokens, config and logs\n" +
                "NO   = remove the program but keep tokens, config and logs\n" +
                "CANCEL = abort",
                "Uninstall Screen Bridge", MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question);
            if (dr == DialogResult.Cancel) return;
            bool deleteData = dr == DialogResult.Yes;
            tokenBorder.Visible = false;
            tokenPanel.Visible = false;
            ClientSize = new Size(600, 452);
            logBox.Clear();
            SetBusy(true, "Uninstalling...");
            Thread t = new Thread(delegate()
            {
                try
                {
                    Installer.Uninstall(deleteData, LogLine);
                    BeginInvoke(new Action(delegate()
                    {
                        ziggyBox.Text = "";
                        ownerBox.Text = "";
                        hidePillBox.Checked = false;
                        installedLabel.Text = "Screen Bridge has been removed from this PC.";
                        SetBusy(false, "Uninstalled.");
                    }));
                }
                catch (Exception ex)
                {
                    Installer.AppendInstallerLog("uninstall FAILED: " + ex.Message);
                    LogLine("ERROR: " + ex.Message);
                    BeginInvoke(new Action(delegate() { SetBusy(false, "Uninstall failed."); }));
                }
            });
            t.IsBackground = true;
            t.Start();
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (busy)
            {
                e.Cancel = true;
                return;
            }
            base.OnFormClosing(e);
        }
    }

    internal static class Program
    {
        private static bool Has(string[] args, string flag)
        {
            foreach (string a in args)
            {
                if (string.Equals(a, flag, StringComparison.OrdinalIgnoreCase)) return true;
            }
            return false;
        }

        [STAThread]
        private static int Main(string[] args)
        {
            bool silent = Has(args, "/silent");
            bool uninstall = Has(args, "/uninstall");
            bool rotate = Has(args, "/rotate");
            bool deleteData = Has(args, "/delete-data");
            bool? hidePill = Has(args, "/hide-pill") ? (bool?)true : (Has(args, "/show-pill") ? (bool?)false : null);
            if (silent)
            {
                Action<string> log = delegate(string s) { Installer.AppendInstallerLog("cli " + s); };
                try
                {
                    if (uninstall)
                    {
                        Installer.Uninstall(deleteData, log);
                        return 0;
                    }
                    else
                    {
                        Installer.Install(rotate, hidePill, log, false);
                    }
                    return 0;
                }
                catch (Exception ex)
                {
                    Installer.AppendInstallerLog("cli FAILED: " + ex.Message);
                    return 1;
                }
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            if (uninstall)
            {
                // Called from the Start Menu / Apps & Features uninstall entry.
                DialogResult dr = MessageBox.Show(
                    "Remove Screen Bridge from this PC?\n\n" +
                    "YES  = remove everything, including tokens, config and logs\n" +
                    "NO   = remove the program but keep tokens, config and logs\n" +
                    "CANCEL = abort",
                    "Uninstall Screen Bridge", MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question);
                if (dr == DialogResult.Cancel) return 0;
                try
                {
                    Installer.Uninstall(dr == DialogResult.Yes, delegate(string s) { Installer.AppendInstallerLog("uninstall " + s); });
                    return 0;
                }
                catch (Exception ex)
                {
                    MessageBox.Show("Uninstall failed: " + ex.Message, "Screen Bridge", MessageBoxButtons.OK, MessageBoxIcon.Error);
                    return 1;
                }
            }
            Application.Run(new MainForm());
            return 0;
        }
    }
}
