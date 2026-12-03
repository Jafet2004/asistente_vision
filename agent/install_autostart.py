#!/usr/bin/env python3
"""Registra Visión para que arranque solo al iniciar sesión (sin ventana de consola).

  python install_autostart.py                          registra vision.py con el Python actual
  python install_autostart.py --exe dist\\Vision.exe    registra un .exe ya compilado
  python install_autostart.py --remove                 elimina el arranque automático"""
import os
import pathlib
import platform
import plistlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
OS = platform.system()


def python_exe():
    exe = pathlib.Path(sys.executable)
    if OS == "Windows" and exe.with_name("pythonw.exe").exists():
        return str(exe.with_name("pythonw.exe"))  # pythonw = sin ventana de consola
    return str(exe)


def command():
    """Devuelve (argumentos, carpeta de trabajo)."""
    if "--exe" in sys.argv:
        exe = pathlib.Path(sys.argv[sys.argv.index("--exe") + 1]).resolve()
        if not exe.exists():
            sys.exit(f"No existe {exe}")
        return [str(exe)], exe.parent
    return [python_exe(), str(HERE / "vision.py")], HERE


def target():
    if OS == "Windows":
        return pathlib.Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/Vision.vbs"
    if OS == "Darwin":
        return pathlib.Path.home() / "Library/LaunchAgents/com.vision.asistente.plist"
    return pathlib.Path.home() / ".config/autostart/vision.desktop"


def install(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    args, cwd = command()
    if OS == "Windows":
        literal = '"' + " ".join(f'""{a}""' for a in args) + '"'
        path.write_text(
            'Set sh = CreateObject("WScript.Shell")\n'
            f'sh.CurrentDirectory = "{cwd}"\n'
            f"sh.Run {literal}, 0, False\n", encoding="utf-8")
    elif OS == "Darwin":
        with open(path, "wb") as f:
            plistlib.dump({
                "Label": "com.vision.asistente", "ProgramArguments": args, "WorkingDirectory": str(cwd),
                "RunAtLoad": True, "KeepAlive": True,
                "StandardOutPath": "/tmp/vision.log", "StandardErrorPath": "/tmp/vision.log",
            }, f)
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", str(path)], check=False)
    else:
        exec_line = " ".join(f'"{a}"' for a in args)
        path.write_text(
            "[Desktop Entry]\nType=Application\nName=Visión\n"
            f"Exec={exec_line}\nPath={cwd}\nX-GNOME-Autostart-enabled=true\n", encoding="utf-8")
    print("Arranque automático instalado:", path)


def remove(path):
    if OS == "Darwin" and path.exists():
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
    old = path.with_name("AsistenteVision.vbs") if OS == "Windows" else None  # nombre de la versión anterior
    for p in (path, old):
        if p and p.exists():
            p.unlink()
    print("Arranque automático eliminado")


if __name__ == "__main__":
    (remove if "--remove" in sys.argv else install)(target())
