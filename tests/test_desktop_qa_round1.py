# -*- coding: utf-8 -*-
"""桌面端 QA 回归：端口占用/误认、卸载快捷方式保护、坏包升级回滚。

跑法：runtime\\python\\...\\python.exe -m unittest tests.test_desktop_qa_round1 -v
"""
import base64
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop import server as srv   # noqa: E402

PY = sys.executable
PYW = str(Path(PY).with_name("pythonw.exe")) if (Path(PY).with_name("pythonw.exe").exists()) else PY
CODE = Path(__file__).resolve().parents[1]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# 每个测试进程用独立注册表根：audit_loop 与手动同时跑测试时，不会互删对方的卸载登记项。
_REG_ROOT = "HKCU:\\Software\\MemoryBaseTest\\%d" % os.getpid()


def health(port, timeout=0.5):
    try:
        with OPENER.open("http://127.0.0.1:%d/api/health" % port, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def wait_health(ports, sig=srv.APP_SIGNATURE, deadline=25.0):
    end = time.time() + deadline
    while time.time() < end:
        for p in ports:
            h = health(p)
            if h and h.get("signature") == sig:
                return p, h
        time.sleep(0.2)
    return None, None


def is_free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


class FakeService:
    """返回 200 的他方服务（模拟被别的程序占着端口）。"""

    def __init__(self, port):
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"ok": true, "service": "someone-else"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        class S(http.server.ThreadingHTTPServer):
            allow_reuse_address = True

            def server_bind(self):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                super().server_bind()

        self.httpd = S(("127.0.0.1", port), H)
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TmpData:
    """临时数据目录 + 最小可跑代码副本。"""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="mb-test-"))

    def data(self):
        d = self.dir / "data"
        for sub in ("index", "notes", "imports", "models"):
            (d / sub).mkdir(parents=True, exist_ok=True)
        (d / "desktop").mkdir(parents=True, exist_ok=True)
        (d / "desktop" / "version.json").write_text(
            json.dumps({"app_version": "0.1.0"}), encoding="utf-8")
        return d

    def install(self, version="0.1.0"):
        """代码副本：app/ + desktop/ + models/（不含 91MB 模型，health 不需要）。"""
        inst = self.dir / "install"
        if inst.exists():
            shutil.rmtree(inst)
        shutil.copytree(CODE / "app", inst / "app",
                        ignore=_ignore_pycache)
        shutil.copytree(CODE / "desktop", inst / "desktop",
                        ignore=_ignore_pycache)
        (inst / "models").mkdir(exist_ok=True)
        # 只带 filelock（app.knowledge 导入需要），避免复制 147MB 的 runtime/packages
        fl = CODE / "runtime" / "packages" / "filelock"
        if fl.is_dir():
            shutil.copytree(fl, inst / "runtime" / "packages" / "filelock")
        for sub in ("index", "notes", "imports"):
            (inst / sub).mkdir(exist_ok=True)
        (inst / "desktop" / "version.json").write_text(
            json.dumps({"app_version": version}), encoding="utf-8")
        return inst

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def start_server(data_root, port):
    env = dict(os.environ, MB_ROOT=str(data_root), PYTHONIOENCODING="utf-8",
               MB_VERSION_FILE=str(data_root / "desktop" / "version.json"),
               MB_DOWNLOADS=str(data_root / "dl"),
               NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    env.pop("HTTP_PROXY", None)
    env.pop("HTTPS_PROXY", None)
    for k in list(env):
        if k.lower().endswith("_proxy"):
            env.pop(k, None)
    logp = Path(env["MB_ROOT"]).parent / ("server-%d.log" % port)
    logf = open(logp, "wb")
    proc = subprocess.Popen([PY, str(Path(srv.__file__)), "--port", str(port)],
                            env=env, stdout=logf, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.log_path = logp
    return proc


def _ignore_pycache(d, names):
    return [n for n in names if n == "__pycache__"]


def kill(proc):
    if proc and proc.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True)
        try:
            proc.wait(5)
        except Exception:
            pass


class PortTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TmpData()
        self.data = self.tmp.data()
        self.fakes = []
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            kill(p)
        for f in self.fakes:
            f.close()
        self.tmp.cleanup()

    def test_foreign_service_gets_skipped(self):
        """19302 被返回 200 的他方服务占用 → 必须换口，且 health 是本应用签名。"""
        base = 19302
        self.assertTrue(is_free(base), "19302 被占用，测试环境不干净")
        fake = FakeService(base)
        self.fakes.append(fake)
        self.assertEqual(health(base).get("service"), "someone-else")

        proc = start_server(self.data, base)
        self.procs.append(proc)
        port, h = wait_health([base + i for i in range(0, 12)])
        if port is None:
            kill(proc)
            self.fail("服务没有起来，日志：\n%s" % Path(proc.log_path).read_text("utf-8", "replace")[-3000:])
        self.assertNotEqual(port, base, "复用了他方服务的端口！")
        self.assertIn(h.get("app"), ("syna", "通感"))
        self.assertEqual(h.get("signature"), srv.APP_SIGNATURE)

    def test_port_range_exhausted_falls_through(self):
        """19302-19305 全被占 → 起在 19306。"""
        base = 19302
        for p in range(base, base + 4):
            self.fakes.append(FakeService(p))
        proc = start_server(self.data, base)
        self.procs.append(proc)
        port, h = wait_health([base + i for i in range(0, 12)])
        self.assertIsNotNone(port, "服务没起来")
        self.assertEqual(port, base + 4, "应落到 19306，实际 %s" % port)


class UninstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TmpData()

    def tearDown(self):
        self.tmp.cleanup()

    def _mklnk(self, path, target):
        ps = ("$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('%s'); "
              "$s.TargetPath = '%s'; $s.Save()" % (path, target))
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)

    def _target(self, lnk):
        ps = ("$ws = New-Object -ComObject WScript.Shell; "
              "$s = $ws.CreateShortcut('%s'); Write-Output $s.TargetPath" % lnk)
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, encoding="mbcs", errors="replace")
        return r.stdout.strip()

    def test_foreign_shortcut_survives(self):
        """桌面同名但指向别处的 lnk 必须保留；本安装内的 lnk 被删。"""
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        for n in ("a.txt", "b.dll"):
            (inst / n).write_text("x", encoding="utf-8")
        other = self.tmp.dir / "other.exe"
        other.write_text("mz", encoding="utf-8")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)

        foreign = desktop / "通感.lnk"
        (programs / "通感").mkdir()
        mine2 = programs / "通感" / "通感.lnk"
        self._mklnk(str(foreign), str(other))
        self._mklnk(str(mine2), str(inst / "通感.exe"))

        ps1 = self.tmp.dir / "uninst.ps1"
        from desktop import build_dist
        ps1.write_text(build_dist.UNINSTALL_PS1, encoding="utf-8-sig")
        reg = _REG_ROOT
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1),
                        "-Quiet", "-InstallRoot", str(inst), "-DesktopDir", str(desktop),
                        "-StartupDir", str(startup), "-ProgramsDir", str(programs),
                        "-LocalAppData", str(self.tmp.dir / "LocalAppData"),
                        "-RegRoot", reg],
                       capture_output=True, text=True, encoding="mbcs", errors="replace")
        self.assertTrue(foreign.exists(), "指向别处的同名快捷方式被误删！")
        self.assertEqual(Path(self._target(str(foreign))).name, "other.exe")
        self.assertFalse(mine2.exists(), "开始菜单本安装快捷方式应被删除")
        self.assertFalse((inst / "a.txt").exists(), "安装文件应被清理")

    def test_localappdata_switch_controls_webview_cleanup(self):
        """-LocalAppData 决定清理哪份 WebView2 缓存：指定的被清，默认(env)的保留。"""
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        (inst / "a.txt").write_text("x", encoding="utf-8")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)

        alt_la = self.tmp.dir / "AltLocalAppData"
        env_la = self.tmp.dir / "EnvLocalAppData"
        (alt_la / "MemoryBase" / "webview").mkdir(parents=True)
        (alt_la / "MemoryBase" / "webview" / "cache.bin").write_text("c", encoding="utf-8")
        (env_la / "MemoryBase" / "webview").mkdir(parents=True)
        (env_la / "MemoryBase" / "webview" / "keep.bin").write_text("k", encoding="utf-8")

        ps1 = self.tmp.dir / "uninst_la.ps1"
        from desktop import build_dist
        ps1.write_text(build_dist.UNINSTALL_PS1, encoding="utf-8-sig")
        env = dict(os.environ, LOCALAPPDATA=str(env_la))
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1),
                        "-Quiet", "-InstallRoot", str(inst), "-DesktopDir", str(desktop),
                        "-StartupDir", str(startup), "-ProgramsDir", str(programs),
                        "-LocalAppData", str(alt_la),
                        "-RegRoot", _REG_ROOT],
                       capture_output=True, text=True, encoding="mbcs", errors="replace", env=env)
        self.assertFalse((alt_la / "MemoryBase" / "webview").exists(),
                         "-LocalAppData 指定的 WebView2 缓存未被清理")
        self.assertTrue((env_la / "MemoryBase" / "webview" / "keep.bin").exists(),
                        "默认(env)LOCALAPPDATA 的数据不应被动到")


class InstallTests(unittest.TestCase):
    """安装：桌面快捷方式 TargetPath=本安装 exe、Arguments=--open；-AutoStart 建 Startup lnk；
    卸载登记项含 Bypass 与 DisplayName。"""

    def setUp(self):
        self.tmp = TmpData()

    def tearDown(self):
        self.tmp.cleanup()

    def _mklnk(self, path, target):
        ps = ("$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('%s'); "
              "$s.TargetPath = '%s'; $s.Save()" % (path, target))
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)

    def _prop(self, lnk, name):
        out = self.tmp.dir / ("prop_%s.txt" % name)
        ps = ("$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('%s'); "
              "[IO.File]::WriteAllText('%s', [string]$s.%s, [Text.Encoding]::UTF8)"
              % (lnk, out, name))
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)
        return out.read_text(encoding="utf-8-sig").strip() if out.exists() else ""

    def test_shortcut_arguments_and_autostart(self):
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        (inst / "通感.exe").write_bytes(b"mz")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)
        ps1 = inst / "inst.ps1"
        from desktop import build_dist
        ps1.write_text(build_dist.INSTALL_PS1.replace("__VER__", "0.1.0"), encoding="utf-8-sig")
        reg = _REG_ROOT
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1),
                            "-AutoStart", "-DesktopDir", str(desktop), "-ProgramsDir", str(programs),
                            "-StartupDir", str(startup), "-RegRoot", reg],
                           capture_output=True, text=True, encoding="mbcs", errors="replace")
        self.assertEqual(r.returncode, 0, "安装脚本失败：%s%s" % (r.stdout[-800:], r.stderr[-800:]))
        self.assertTrue((desktop / "通感.lnk").exists(), "安装未建桌面快捷方式：%s" % r.stdout[-800:])
        self.assertEqual(self._prop(str(desktop / "通感.lnk"), "TargetPath"), str(inst / "通感.exe"))
        self.assertEqual(self._prop(str(desktop / "通感.lnk"), "Arguments"), "--open")
        self.assertTrue((startup / "通感（后台常驻）.lnk").exists(), "-AutoStart 未建 Startup lnk")
        self.assertTrue((programs / "通感" / "通感.lnk").exists(), "未建开始菜单快捷方式")
        try:
            outf = self.tmp.dir / "reg_out.txt"
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            "$p = Get-ItemProperty '%s\\Uninstall\\MemoryBase'; "
                            "[IO.File]::WriteAllText('%s', $p.DisplayName + \"`n\" + $p.UninstallString, "
                            "[Text.UTF8Encoding]::new($false))" % (reg, outf)], capture_output=True)
            out = outf.read_text(encoding="utf-8")
            self.assertIn("通感", out)
            self.assertIn("Bypass", out)
        finally:
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            "Remove-Item -Path '%s' -Recurse -Force -ErrorAction SilentlyContinue" % reg],
                           capture_output=True)

    def _install(self, inst, desktop, startup, programs, autostart=True):
        ps1 = inst / "inst.ps1"
        from desktop import build_dist
        ps1.write_text(build_dist.INSTALL_PS1.replace("__VER__", "0.2.0"), encoding="utf-8-sig")
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1),
               "-DesktopDir", str(desktop), "-ProgramsDir", str(programs),
               "-StartupDir", str(startup), "-RegRoot", _REG_ROOT]
        if autostart:
            cmd.insert(6, "-AutoStart")
        return subprocess.run(cmd, capture_output=True, text=True, encoding="mbcs", errors="replace")

    def test_upgrade_removes_old_brand_startup_link(self):
        """0.1.0→0.2.0 覆盖升级：启动目录的「记忆基（后台常驻）.lnk」必须清掉，
        否则开机双自启/双托盘；桌面与开始菜单旧名同样清理，指向别处的同名 lnk 保留。"""
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        (inst / "通感.exe").write_bytes(b"mz")
        (inst / "记忆基.exe").write_bytes(b"mz")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)
        (programs / "记忆基").mkdir()
        self._mklnk(str(desktop / "记忆基.lnk"), str(inst / "记忆基.exe"))
        self._mklnk(str(startup / "记忆基（后台常驻）.lnk"), str(inst / "记忆基.exe"))
        self._mklnk(str(programs / "记忆基" / "记忆基.lnk"), str(inst / "记忆基.exe"))
        other = self.tmp.dir / "other.exe"
        other.write_bytes(b"mz")
        self._mklnk(str(programs / "记忆基" / "用户自建.lnk"), str(other))

        r = self._install(inst, desktop, startup, programs, autostart=True)
        self.assertEqual(r.returncode, 0, "安装脚本失败：%s%s" % (r.stdout[-800:], r.stderr[-800:]))
        self.assertFalse((startup / "记忆基（后台常驻）.lnk").exists(),
                         "启动目录旧名 lnk 未清理（会双自启）：%s" % r.stdout[-800:])
        self.assertFalse((desktop / "记忆基.lnk").exists(), "桌面旧名 lnk 未清理")
        self.assertFalse((programs / "记忆基" / "记忆基.lnk").exists(), "开始菜单旧名 lnk 未清理")
        self.assertTrue((programs / "记忆基" / "用户自建.lnk").exists(),
                        "指向别处的同名 lnk 被误删")
        self.assertEqual(sorted(p.name for p in startup.iterdir()),
                         ["通感（后台常驻）.lnk"], "启动目录应只剩新版一个 lnk")
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Remove-Item -Path '%s' -Recurse -Force "
                        "-ErrorAction SilentlyContinue" % _REG_ROOT], capture_output=True)

    def test_upgrade_without_autostart_still_removes_old_startup_link(self):
        """升级时不带 -AutoStart（用户取消了自启）也要清掉 0.1.0 的启动项残留。"""
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        (inst / "通感.exe").write_bytes(b"mz")
        (inst / "记忆基.exe").write_bytes(b"mz")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)
        self._mklnk(str(startup / "记忆基（后台常驻）.lnk"), str(inst / "记忆基.exe"))

        r = self._install(inst, desktop, startup, programs, autostart=False)
        self.assertEqual(r.returncode, 0, "安装脚本失败：%s%s" % (r.stdout[-800:], r.stderr[-800:]))
        self.assertFalse((startup / "记忆基（后台常驻）.lnk").exists(),
                         "不带 -AutoStart 时旧启动项仍残留")
        self.assertEqual(list(startup.iterdir()), [], "不应新建 通感（后台常驻）.lnk")
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Remove-Item -Path '%s' -Recurse -Force "
                        "-ErrorAction SilentlyContinue" % _REG_ROOT], capture_output=True)


    def _ps(self, script):
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return subprocess.run(["powershell", "-NoProfile", "-EncodedCommand", enc],
                              capture_output=True)

    def _set_run(self, name, value):
        self._ps("New-Item -Path '%s\\Run' -Force | Out-Null; "
                 "Set-ItemProperty -Path '%s\\Run' -Name '%s' -Value '%s'"
                 % (_REG_ROOT, _REG_ROOT, name, value))

    def _get_run(self, name):
        out = self.tmp.dir / ("run_%s.txt" % name)
        if out.exists():
            out.unlink()
        self._ps("$p = Get-ItemProperty -Path '%s\\Run' -Name '%s' -ErrorAction SilentlyContinue; "
                 "[IO.File]::WriteAllText('%s', [string]$p.%s, [Text.UTF8Encoding]::new($false))"
                 % (_REG_ROOT, name, out, name))
        return out.read_text(encoding="utf-8") if out.exists() else ""

    def _clean_run(self):
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Remove-Item -Path '%s' -Recurse -Force "
                        "-ErrorAction SilentlyContinue" % _REG_ROOT], capture_output=True)

    def test_install_clears_old_run_memorybase(self):
        """升级安装：指向本安装/旧名的 Run\\MemoryBase 删除；其他 Run 值保留。"""
        self._clean_run()
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        (inst / "通感.exe").write_bytes(b"mz")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)
        self._set_run("MemoryBase", "C:\\旧\\记忆基.exe")
        self._set_run("OtherApp", "C:\\旧\\OtherApp.exe")

        r = self._install(inst, desktop, startup, programs, autostart=True)
        self.assertEqual(r.returncode, 0, "安装脚本失败：%s%s" % (r.stdout[-800:], r.stderr[-800:]))
        self.assertEqual(self._get_run("MemoryBase"), "", "旧 Run\\MemoryBase 未被删除")
        self.assertEqual(self._get_run("OtherApp"), "C:\\旧\\OtherApp.exe", "异名 Run 值被误删")
        self.assertTrue((startup / "通感（后台常驻）.lnk").exists(), "开启自启未建 Startup lnk")
        self._clean_run()

    def test_install_keeps_foreign_run_memorybase(self):
        """同名 Run\\MemoryBase 指向别处（非本安装/非旧名）必须保留。"""
        self._clean_run()
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        (inst / "通感.exe").write_bytes(b"mz")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)
        self._set_run("MemoryBase", "D:\\OtherApp\\MemoryBase.exe")

        r = self._install(inst, desktop, startup, programs, autostart=False)
        self.assertEqual(r.returncode, 0, "安装脚本失败：%s" % r.stderr[-800:])
        self.assertEqual(self._get_run("MemoryBase"), "D:\\OtherApp\\MemoryBase.exe",
                         "指向别处的同名 Run 值被误删")
        self._clean_run()

    def test_reinstall_keeps_run_cleanup_idempotent(self):
        """再次安装：Run\\MemoryBase 已空仍幂等通过且保留其他 Run 值。"""
        self._clean_run()
        inst = self.tmp.dir / "install"
        (inst / "desktop").mkdir(parents=True)
        (inst / "通感.exe").write_bytes(b"mz")
        desktop = self.tmp.dir / "Desktop"
        startup = self.tmp.dir / "Startup"
        programs = self.tmp.dir / "Programs"
        for d in (desktop, startup, programs):
            d.mkdir(parents=True)
        self._set_run("MemoryBase", "C:\\旧\\记忆基.exe")
        self._set_run("OtherApp", "C:\\旧\\OtherApp.exe")

        r1 = self._install(inst, desktop, startup, programs, autostart=True)
        r2 = self._install(inst, desktop, startup, programs, autostart=True)
        self.assertEqual(r1.returncode, 0, "首次安装失败：%s" % r1.stderr[-800:])
        self.assertEqual(r2.returncode, 0, "再次安装失败：%s" % r2.stderr[-800:])
        self.assertEqual(self._get_run("MemoryBase"), "", "再次安装后 Run\\MemoryBase 非空")
        self.assertEqual(self._get_run("OtherApp"), "C:\\旧\\OtherApp.exe", "异名 Run 值被误删")
        self._clean_run()


class UpdateTests(unittest.TestCase):
    """坏包 → 旧版仍在；好包 → version.json 变化 + health 200。"""

    def setUp(self):
        self.tmp = TmpData()
        self.inst = self.tmp.install("0.1.0")
        self.port = 19380 + (os.getpid() % 20)
        self.job = {"root": str(self.inst), "port": self.port, "token": "t" * 8,
                    "pid": 0, "probe": True, "version": "0.1.9"}

    def tearDown(self):
        self.tmp.cleanup()

    def _ver(self):
        return json.loads((self.inst / "desktop" / "version.json").read_text(encoding="utf-8"))["app_version"]

    def test_broken_zip_keeps_old_version(self):
        bad = self.tmp.dir / "bad.zip"
        bad.write_bytes(b"PK\x03\x04 this is not a real zip")
        job = dict(self.job, zip=str(bad))
        res = srv.apply_update(job)
        self.assertFalse(res["ok"], "坏包竟然成功了：%s" % res)
        self.assertEqual(self._ver(), "0.1.0", "坏包升级改动了 version.json")
        self.assertFalse(bad.exists(), "损坏的包应被清理")
        self.assertEqual(list(self.tmp.dir.glob("*.part")), [], "留下半截包")

    def test_good_zip_upgrades_and_health(self):
        good = self.tmp.dir / "good.zip"
        with zipfile.ZipFile(good, "w") as zf:
            zf.write(self.inst / "desktop" / "server.py", "desktop/server.py")
            zf.writestr("desktop/version.json", json.dumps({"app_version": "0.1.9"}))
            zf.writestr("desktop/web/index.html", "<html>v0.1.9</html>")
        job = dict(self.job, zip=str(good))
        res = srv.apply_update(job)
        self.assertTrue(res["ok"], "好包升级失败：%s" % res)
        self.assertEqual(self._ver(), "0.1.9")
        self.assertFalse(good.exists(), "升级成功后应清理安装包")


class BacklogTests(unittest.TestCase):
    """冷启动 backlog：100 并发瞬时连接必须 0 个 RST(10054)。"""

    def setUp(self):
        self.tmp = TmpData()

    def tearDown(self):
        self.tmp.cleanup()

    def test_100_parallel_connections_no_rst(self):
        from desktop import server as _s
        self.assertEqual(_s._ExclusiveHTTPServer.request_queue_size, 128)
        port = next(p for p in range(19850, 19950) if is_free(p))
        proc = start_server(self.tmp.data(), port)
        try:
            # 只等端口开始 listen（首个 TCP 连接成功即视作已 bind），保持 accept 冷态
            ready = False
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    probe = socket.create_connection(("127.0.0.1", port), timeout=1)
                    probe.close()
                    ready = True
                    break
                except OSError:
                    time.sleep(0.02)
            self.assertTrue(ready, "服务未在 20s 内监听端口 %d" % port)

            errs, statuses = [], []
            lock = threading.Lock()

            def one(_i):
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=10)
                    s.sendall(("GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
                               "Connection: close\r\n\r\n" % port).encode("ascii"))
                    buf = b""
                    while True:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    s.close()
                    with lock:
                        statuses.append(buf.split(b"\r\n", 1)[0])
                except OSError as e:  # 含 ConnectionResetError(WinError 10054)/超时
                    with lock:
                        errs.append(getattr(e, "winerror", None) or e.errno or repr(e))

            with ThreadPoolExecutor(max_workers=100) as pool:
                list(pool.map(one, range(100)))
            self.assertEqual(errs, [], "出现 RST/连接错误: %r" % errs[:5])
            self.assertEqual(len(statuses), 100, "成功响应数不足: %d" % len(statuses))
            self.assertTrue(all(b"200" in x for x in statuses), statuses[:3])
        finally:
            kill(proc)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class AppWindowLaunchTests(unittest.TestCase):
    def test_window_is_launched_onscreen_and_branded(self):
        root = Path(__file__).resolve().parents[1]
        tray = (root / "desktop" / "tray.py").read_text(encoding="utf-8")
        server = (root / "desktop" / "server.py").read_text(encoding="utf-8")
        appwin = (root / "desktop" / "appwindow.py").read_text(encoding="utf-8")
        self.assertIn('"--onscreen"', tray)
        self.assertIn('"--onscreen"', server)
        self.assertIn("WM_SETICON", appwin.upper().replace("0X80", "WM_SETICON"))
        self.assertIn("SetCurrentProcessExplicitAppUserModelID", appwin)
