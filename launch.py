"""Opens CompScout with no console window. The desktop icon runs this file.

    pythonw launch.py             open the app, starting it first if it isn't running
    python launch.py --shortcut   put the CompScout icon on the desktop
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from html import escape
from pathlib import Path
from typing import Any, Callable, Iterable

HERE = Path(__file__).resolve().parent
URL = "http://localhost:8765"
HIDDEN = os.environ.get("COMPSCOUT_HIDDEN") == "1"  # set for an app that was started without a console window
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WAIT = 90  # seconds to wait for the app to answer
_shown: set[int] = set()


def running() -> bool:
    try:
        with urllib.request.urlopen(URL.replace("localhost", "127.0.0.1") + "/_stcore/health", timeout=1.5) as r:
            return r.status == 200
    except OSError:
        return False


def usual_browser() -> str | None:
    """The program that opens web links on this computer, if it can show a page in a window of its own."""
    if os.name != "nt":
        return None
    import ctypes

    size = ctypes.c_ulong(1024)
    out = ctypes.create_unicode_buffer(size.value)
    if ctypes.windll.shlwapi.AssocQueryStringW(0, 2, "http", "open", out, ctypes.byref(size)) != 0:
        return None
    return out.value if Path(out.value).name.lower() in ("chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe") and Path(out.value).exists() else None


def open_window(own_window: bool) -> None:
    exe = usual_browser() if own_window else None
    if exe:
        subprocess.Popen([exe, f"--app={URL}", "--window-size=1440,960"], creationflags=NO_WINDOW)
    else:
        webbrowser.open(URL)


def message(text: str) -> None:
    if os.name == "nt":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, "CompScout", 0x30 | 0x10000)
    else:
        print(text)


def powershell(script: str, **values: str) -> subprocess.CompletedProcess[str]:
    """Run a fixed script. Anything that varies is handed over as an environment variable, never pasted into the script."""
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], capture_output=True, text=True,
                          errors="replace", timeout=60, creationflags=NO_WINDOW, env={**os.environ, **values})


def make_shortcut() -> str | None:
    """Put the CompScout icon on the desktop. Returns what went wrong, or None."""
    if os.name != "nt":
        return "Desktop icons are only made on Windows."
    script = """$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut((Join-Path $shell.SpecialFolders('Desktop') 'CompScout.lnk'))
$link.TargetPath = $env:CS_PROGRAM
$link.Arguments = '"' + $env:CS_FILE + '"'
$link.WorkingDirectory = $env:CS_FOLDER
$link.IconLocation = $env:CS_ICON
$link.Description = 'Find UK prize draws with the best odds'
$link.Save()"""
    try:
        done = powershell(script, CS_PROGRAM=str(Path(sys.executable).with_name("pythonw.exe")), CS_FILE=str(HERE / "launch.py"), CS_FOLDER=str(HERE),
                          CS_ICON=str(HERE / "compscout.ico"))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"The icon could not be made: {exc}"
    return None if done.returncode == 0 else f"The icon could not be made: {done.stderr.strip()[:200]}"


def pop_up(alerts: Iterable[dict[str, Any]]) -> None:
    """Show new alerts as Windows notifications. They stay unread, so they also appear when the app is next opened."""
    fresh = [a for a in alerts if a["id"] not in _shown][:3]
    for a in fresh:
        _shown.add(a["id"])
        xml = (f'<toast activationType="protocol" launch="{URL}"><visual><binding template="ToastGeneric"><text>CompScout</text>'
               f'<text>{escape(a["message"][:220])}</text></binding></visual></toast>')
        try:
            powershell("""[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($env:CS_TOAST)
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show((New-Object Windows.UI.Notifications.ToastNotification $xml))""", CS_TOAST=xml)
        except (OSError, subprocess.TimeoutExpired):
            return


def needs_setup(home: Path) -> bool:
    """True when packages are missing or out of date, or the data folder has been changed in Settings."""
    venv = home / "venv"
    if not (venv / "Scripts" / "python.exe").exists() or not (home / "browsers").is_dir():
        return True
    if Path(sys.prefix).resolve() != venv.resolve():
        return True
    try:
        return (venv / "installed.txt").read_bytes() != (HERE / "requirements.txt").read_bytes()
    except OSError:
        return True


def start(home: Path) -> subprocess.Popen[bytes]:
    with open(home / "app.log", "wb") as log:
        return subprocess.Popen([str(Path(sys.executable).with_name("python.exe")), "-m", "streamlit", "run", "app.py", "--server.headless", "true"], cwd=HERE,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
                                env={**os.environ, "COMPSCOUT_HIDDEN": "1", "PYTHONUTF8": "1"})


def only_one(home: Path) -> Any:
    """Hold a lock while starting, so a double-double-click doesn't start the app twice. None if another start is under way."""
    import msvcrt

    handle = open(home / "launch.lock", "a+b")
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        handle.close()
        return None


def with_splash(finished: Callable[[], bool]) -> None:
    """Show a small "starting" window until finished() is true."""
    try:
        import tkinter as tk

        root = tk.Tk()
    except Exception:  # the app opens just as well without it
        while not finished():
            time.sleep(0.25)
        return
    root.overrideredirect(True)
    root.configure(bg="#4cc95c")
    wide, high = 340, 104
    root.geometry(f"{wide}x{high}+{(root.winfo_screenwidth() - wide) // 2}+{(root.winfo_screenheight() - high) // 2}")
    box = tk.Frame(root, bg="#191919")
    box.pack(fill="both", expand=True, padx=1, pady=1)
    try:
        picture = tk.PhotoImage(file=str(HERE / "compscout.png")).subsample(4, 4)
        tk.Label(box, image=picture, bg="#191919").pack(side="left", padx=(20, 14))
        box.picture = picture  # type: ignore[attr-defined]  # kept, or the picture disappears
    except tk.TclError:
        pass
    words = tk.Frame(box, bg="#191919")
    words.pack(side="left")
    tk.Label(words, text="CompScout", fg="#efefef", bg="#191919", font=("Segoe UI Semibold", 15)).pack(anchor="w")
    status = tk.Label(words, text="Starting", fg="#a3a3a3", bg="#191919", font=("Segoe UI", 10))
    status.pack(anchor="w")

    def tick(n: int = 0) -> None:
        if finished():
            root.destroy()
            return
        status.configure(text="Starting" + "." * (n // 2 % 4))
        root.after(200, tick, n + 1)

    root.after(50, tick)
    root.mainloop()


def main() -> int:
    ready = "--ready" in sys.argv  # start_app.bat has just checked the setup
    if not ready and os.environ.get("COMPSCOUT_HOME"):
        os.environ["COMPSCOUT_FIXED"] = "1"
    sys.path.insert(0, str(HERE))
    try:
        import database as db
    except ImportError:
        os.startfile(HERE / "start_app.bat")  # type: ignore[attr-defined]
        return 0
    if "--shortcut" in sys.argv:
        problem = make_shortcut()
        print(problem or "The CompScout icon is on your desktop.")
        return int(bool(problem))
    home = db.DATA_DIR
    if not Path(home.anchor).exists():
        message(f"CompScout keeps its data in {home}, and that drive isn't connected. Connect it, then try again.")
        return 1
    if running():
        open_window(db.get_settings()["app_window"])
        return 0
    if not ready and needs_setup(home):
        os.startfile(HERE / "start_app.bat")  # type: ignore[attr-defined]
        return 0
    db.init_db()
    lock = only_one(home)
    server = start(home) if lock else None
    until = time.time() + WAIT
    answered = False

    def finished() -> bool:
        nonlocal answered
        answered = running()
        return answered or time.time() > until or bool(server and server.poll() is not None)

    with_splash(finished)
    if lock:
        lock.close()
    if not answered:
        if server and server.poll() is None:
            server.terminate()
        try:
            last = (home / "app.log").read_text(encoding="utf-8", errors="replace").strip().splitlines()[-6:]
        except OSError:
            last = []
        message("CompScout could not start.\n\n" + "\n".join(last)[-600:] + f"\n\nDouble-click start_app.bat in {HERE} to repair it.")
        return 1
    open_window(db.get_settings()["app_window"])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # with no console, an error would otherwise vanish
        message(f"CompScout could not start.\n\n{type(error).__name__}: {error}")
        raise SystemExit(1)
