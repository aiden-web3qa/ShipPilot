// Native Windows entry for the WH1 offline trial. No elevation or online bootstrap.
using System;
using System.Diagnostics;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;
using System.Web.Script.Serialization;
using System.Drawing;

static class Package {
    static string root;
    static string code = "START";
    static Label headline = null;
    static ProgressBar meter = null;
    static void Note(string id,string message,int percent) {
        code = id;
        if(headline!=null) headline.Invoke((Action)delegate{
            headline.Text=message;
            meter.Value=percent;
        });
    }
    static void Check(bool ok,string why) {
        if(!ok) throw new InvalidDataException(why);
    }
    static string Clean(string path) {
        Check(Path.IsPathRooted(path) && Regex.IsMatch(path,@"^[a-zA-Z]:\\") && Path.GetFullPath(path)==path &&
            path.Length>3 && path.Length<259 && !path.Substring(3).Contains(":") &&
            !path.Split('\\').Any(x=>x.EndsWith(" ")||x.EndsWith(".")), "路径无效，请使用较短的本地绝对路径。");
        for(string p=path; p!=null; p=Path.GetDirectoryName(p)) {
            if(File.Exists(p)||Directory.Exists(p))
                Check((File.GetAttributes(p)&FileAttributes.ReparsePoint)==0,"不支持目录链接。");
        }
        return path;
    }
    static string VersionName(string s) {
        Check(Regex.IsMatch(s,@"\A(0|[1-9][0-9]{0,3})(\.(0|[1-9][0-9]{0,3})){2}\z"),"版本编号无效。");
        return s;
    }
    static string Slot(string version) {
        return Clean(Path.Combine(root,"releases",VersionName(version)));
    }
    static Stream Resource(string name) {
        return Assembly.GetExecutingAssembly().GetManifestResourceStream(name);
    }
    static byte[] Bytes(string name) {
        using(var s=Resource(name)) using(var m=new MemoryStream()) {s.CopyTo(m);return m.ToArray();}
    }
    static string Hash(Stream f) {
        using(var alg=SHA256.Create()) return BitConverter.ToString(alg.ComputeHash(f)).Replace("-","").ToLowerInvariant();
    }
    static void Authenticate(byte[] listing,byte[] signature) {
        using(var rsa=new RSACryptoServiceProvider()) {
            rsa.PersistKeyInCsp=false;
            rsa.ImportCspBlob(Bytes("trust"));
            Check(rsa.VerifyData(listing,"SHA256",signature),"清单签名未通过。");
        }
    }
    static Dictionary<string,string> Manifest(string version,byte[] listing,byte[] signature) {
        Authenticate(listing,signature);
        var rows=new UTF8Encoding(false,true).GetString(listing).TrimEnd('\n').Split('\n');
        Check(rows[0]==version+" WH1-queue-1","版本或队列格式不匹配。");
        var items=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        foreach(string row in rows.Skip(1)) {
            string name=row.Substring(65);
            Check(row[64]==' ' && !name.Contains("\\") && !name.Contains(":") &&
                 name.Split('/').All(x=>x.Length>0 && !x.EndsWith(".") && !x.EndsWith(" ")),"清单路径无效。");
            items.Add(name.Replace('/','\\'),row.Substring(0,64));
        }
        Check(items.ContainsKey("runtime\\python.exe") && items.ContainsKey("pilot\\delivery_install.py"),"缺少必需文件。");
        return items;
    }
    static void Inspect(string dir,string prefix,Dictionary<string,string> items) {
        foreach(var file in Directory.EnumerateFileSystemEntries(dir)) {
            var attr=File.GetAttributes(file);
            Check((attr&FileAttributes.ReparsePoint)==0,"程序目录包含链接。");
            string relative=prefix+Path.GetFileName(file);
            if((attr&FileAttributes.Directory)!=0) {
                Inspect(file,relative+"\\",items);
            } else if(relative!="release.lst" && relative!="release.sig") {
                string hash;
                Check(items.TryGetValue(relative,out hash),"存在清单外文件。");
                using(var f=File.OpenRead(file)) Check(Hash(f)==hash,"文件校验失败。");
                items.Remove(relative);
            }
        }
    }
    static void Verify(string version) {
        string folder=Slot(version);
        byte[] list=File.ReadAllBytes(Clean(Path.Combine(folder,"release.lst")));
        byte[] sig=File.ReadAllBytes(Clean(Path.Combine(folder,"release.sig")));
        var items=Manifest(version,list,sig);
        Inspect(folder,"",items);
        Check(items.Count==0,"程序文件不完整。");
    }
    static int Run(string folder,string command,bool wizard) {
        var psi=new ProcessStartInfo(Path.Combine(folder,wizard?@"runtime\pythonw.exe":@"runtime\python.exe"),
            "-E -s -B -X utf8 -m "+command);
        psi.UseShellExecute=false;
        psi.WorkingDirectory=folder;
        psi.CreateNoWindow=true;
        foreach(var name in psi.EnvironmentVariables.Keys.Cast<string>().ToList()) {
            if(Regex.IsMatch(name,@"^(P1_|P2_|SHIP_|CELERY_|PYTHON|TCL_|TK_|PG|NODE_)",RegexOptions.IgnoreCase))
                psi.EnvironmentVariables.Remove(name);
        }
        psi.EnvironmentVariables["PATH"]=Path.Combine(folder,"runtime")+";"+Environment.SystemDirectory+";"+Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        psi.RedirectStandardError=!wizard;
        psi.StandardErrorEncoding=wizard?null:Encoding.UTF8;
        using(var p=Process.Start(psi)) {
            if(wizard) return 0;
            var err=p.StandardError.ReadToEndAsync();
            if(!p.WaitForExit(900000)) { p.Kill(); throw new InvalidDataException("自检超时。"); }
            if(p.ExitCode!=0 && err.Result.Trim().EndsWith("。") && err.Result.Length<150)
                throw new InvalidDataException(err.Result.Trim());
            return p.ExitCode;
        }
    }
#if SETUP
    static int Install() {
        Note("PLATFORM","正在检查 Windows 和安装位置",6);
        Check(Environment.Is64BitOperatingSystem && Environment.OSVersion.Platform==PlatformID.Win32NT && Environment.OSVersion.Version.Build>=17763,"需要 Windows x64 版本 1809 或更新版本。");
        string app=Path.Combine(root,"ShipPilot.exe");
        if(Directory.Exists(root)) {
            Check(!Directory.EnumerateFileSystemEntries(root).Any() || (File.Exists(Clean(app)) && Directory.Exists(Clean(Path.Combine(root,"releases")))),"目录已有其他文件，请勿覆盖。");
        }
        string user=Environment.GetEnvironmentVariable("LOCALAPPDATA");
        foreach(string folder in new[]{"ShipPilot","ShipPilotDeploy"}) {
            string dest=Path.Combine(user,folder)+"\\";
            Check(!(root+"\\").StartsWith(dest,StringComparison.OrdinalIgnoreCase) && !dest.StartsWith(root+"\\",StringComparison.OrdinalIgnoreCase),"请把程序和数据分开。");
        }
        Note("SIGNATURE","正在核验离线发行清单与签名",12);
        var list=Bytes("listing");
        var sig=Bytes("signature");
        string version=VersionName(Encoding.UTF8.GetString(list).Split(' ')[0]);
        var items=Manifest(version,list,sig);
        string destSlot=Slot(version);
        string directory=Path.GetDirectoryName(destSlot);
        string temp=Path.Combine(directory,"w"+Guid.NewGuid().ToString("N").Substring(0,8));
        using(var zip=new ZipArchive(Resource("payload"),ZipArchiveMode.Read,false,Encoding.UTF8)) {
            long needed=Directory.Exists(destSlot)?0:zip.Entries.Sum(x=>x.Length);
            Check(new DriveInfo(Path.GetPathRoot(root)).AvailableFreeSpace>needed+2147483648L,"空间不足，请为运行和数据预留 2 GiB。");
            Check(items.Count==zip.Entries.Count && items.Keys.All(n=>temp.Length+n.Length+1<259),"文件数量异常或安装路径过长。");
            Directory.CreateDirectory(directory);
            using(var gate=File.Open(Clean(Path.Combine(root,"setup.lock")),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None)) {
                if(!File.Exists(app)) {
                    string exe=app+"."+Guid.NewGuid().ToString("N")+".tmp";
                    File.WriteAllBytes(exe,Bytes("runner"));
                    File.WriteAllBytes(app+".sig",Bytes("runnerSig"));
                    File.Move(exe,app);
                }
                Authenticate(File.ReadAllBytes(Clean(app)),File.ReadAllBytes(Clean(app+".sig")));
                if(!Directory.Exists(destSlot)) {
                    Note("UNPACK","正在展开离线运行时、数据库和工作台",18);
                    Directory.CreateDirectory(temp);
                    int n=0;
                    foreach(var entry in zip.Entries) {
                        string key=entry.FullName.Replace('/','\\');
                        Check(items.Remove(key),"离线包文件不匹配。");
                        string path=Path.Combine(temp,key);
                        Directory.CreateDirectory(Path.GetDirectoryName(path));
                        using(var input=entry.Open()) using(var output=File.Open(path,FileMode.CreateNew))
                            input.CopyTo(output);
                        if(++n%300==0) Note("UNPACK","正在展开离线组件   "+n+" / "+zip.Entries.Count,18+50*n/zip.Entries.Count);
                    }
                    File.WriteAllBytes(Path.Combine(temp,"release.lst"),list);
                    File.WriteAllBytes(Path.Combine(temp,"release.sig"),sig);
                    var hashes=Manifest(version,list,sig);
                    Note("READBACK","正在逐项核对已写入的文件",72);
                    Inspect(temp,"",hashes);
                    Check(hashes.Count==0,"缺少程序文件。");
                    Directory.Move(temp,destSlot);
                } else {
                    Verify(version);
                    Check(File.ReadAllBytes(Path.Combine(destSlot,"release.lst")).SequenceEqual(list),"同一版本的内容发生变更。");
                }
                Note("ACTIVATE","正在检查队列、创建快照并试启动工作台",84);
                Check(Run(destSlot,"pilot.delivery_install install",false)==0,"版本未激活，请检查数据和运行环境。");
            }
        }
        Note("OK","安装已完成",100);
        return 0;
    }
#endif
    static int Execute(string[] args) {
#if SETUP
        return Install();
#else
        if(args.Length==2 && args[0]=="--verify") { Verify(args[1]);return 0; }
        var row=new JavaScriptSerializer().Deserialize<Dictionary<string,string>>(File.ReadAllText(Clean(Path.Combine(root,"channel.json"))));
        var version=VersionName(row["current"]);
        Verify(version);
        string slot=Slot(version);
        if(args.Length==0) return Run(slot,"pilot.delivery_wizard",true);
        Check(args.Length==1,"参数错误。");
        switch(args[0]) {
          case "--verify": return 0;
          case "--self-test": return Run(slot,"pilot.delivery_wizard --self-test",false);
          case "--smoke": return Run(slot,"pilot --smoke",false);
          case "--rollback": return Run(slot,"pilot.delivery_install rollback",false);
          default: throw new InvalidDataException("不支持该命令。");
        }
#endif
    }
    static string Error(Exception e) {
        return code+" · "+(e is InvalidDataException?e.Message:"请检查目录权限、磁盘余量和文件完整性，确认没有其他安装任务。");
    }
    [STAThread]
    static int Main(string[] args) {
        bool quiet=args.Length>0;
        try {
#if SETUP
            Check(args.Length==0 || (args[0]=="--silent" && (args.Length==1 || (args.Length==3 && args[1]=="--root"))),"参数无效。");
            root=Clean(args.Length==3?args[2]:Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"),"ShipPilotApp"));
            if(!quiet) return Interactive();
#else
            root=Clean(AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\'));
#endif
            return Execute(args);
        } catch(Exception e) {
            if(!quiet) MessageBox.Show(Error(e),"发货留证 · 未完成",MessageBoxButtons.OK,MessageBoxIcon.Error);
            else Console.Error.WriteLine(Error(e));
            return 2;
        }
    }
#if SETUP
    static int Interactive() {
        Application.EnableVisualStyles();
        int rc=1;
        using(var window=new Form()) {
            window.Text="发货留证   /   安装与升级";
            window.Font=new Font("Microsoft YaHei UI",10);
            window.AutoScaleMode=AutoScaleMode.Dpi;
            window.ClientSize=new Size(580,316);
            window.FormBorderStyle=FormBorderStyle.FixedDialog;
            window.BackColor=Color.White;
            window.MaximizeBox=false;
            window.StartPosition=FormStartPosition.CenterScreen;
            var title=new Label{Left=30,Top=27,Width=500,Height=42,Text="发货留证与退货风控",Font=new Font(window.Font.FontFamily,18,FontStyle.Bold),ForeColor=Color.FromArgb(16,57,75)};
            var info=new Label{Left=34,Top=82,Width=512,Height=90,Text="WH1    /    云端入口与本机工作台    ·    仅当前用户\r\n请先正常关闭工作台、工位与中央服务。版本切换保留业务数据。\r\n"+root};
            headline=new Label{Left=34,Top=175,Width=510,Height=50,Text="内含运行环境，无需另装 Python 或 Node.js。"};
            meter=new ProgressBar{Left=34,Top=225,Width=512,Height=7};
            var openFolder=new Button{Left=34,Top=252,Width=153,Height=40,Text="打开程序目录",Visible=false,FlatStyle=FlatStyle.Flat,ForeColor=Color.FromArgb(16,57,75)};
            openFolder.Click+=(sender,e)=>Process.Start(new ProcessStartInfo(root){UseShellExecute=true});
            var go=new Button{Left=369,Top=252,Width=176,Height=40,Text=File.Exists(Path.Combine(root,"channel.json"))?"核验并更新":"开始安装",FlatStyle=FlatStyle.Flat,BackColor=Color.FromArgb(0,112,104),ForeColor=Color.White};
            window.Controls.AddRange(new Control[]{title,info,headline,meter,go,openFolder});
            bool busy=false;
            window.FormClosing+=(sender,e)=>{e.Cancel=busy;};
            var task=new BackgroundWorker();
            task.DoWork+=(sender,e)=>{e.Result=Install();};
            task.RunWorkerCompleted+=(sender,e)=>{
                busy=false;go.Enabled=true;
                if(e.Error!=null) {rc=2;headline.Text=Error(e.Error);go.Text="关闭";return;}
                rc=0;openFolder.Visible=true;go.Text="打开部署向导"; headline.Text="安装成功。下次请从程序目录打开 ShipPilot.exe，可将它固定到开始菜单。";
            };
            go.Click+=(sender,e)=>{
                if(rc==0) { Process.Start(Path.Combine(root,"ShipPilot.exe"));window.Close(); }
                else if(rc==2) window.Close();
                else {busy=true;go.Enabled=false;go.Text="处理中…";task.RunWorkerAsync();}
            };
            Application.Run(window);
        }
        return rc;
    }
#endif
}
