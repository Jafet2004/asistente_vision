#!/usr/bin/env python3
"""Registra (o elimina con --remove) el arranque automático del agente al iniciar sesión.
Uso: python install_autostart.py  |  python install_autostart.py --remove"""
import os
import pathlib
import platform
import plistlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
AGENT = HERE / "agent.py"
OS = platform.system()


def python_exe():
    exe = pathlib.Path(sys.executable)
    if OS == "Windows" and exe.with_name("pythonw.exe").exists():
        return str(exe.with_name("pythonw.exe"))  # sin ventana de consola
    return str(exe)


def target():
    if OS == "Windows":
        return pathlib.Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/AsistenteVision.vbs"
    if OS == "Darwin":
        return pathlib.Path.home() / "Library/LaunchAgents/com.asistente.vision.plist"
    return pathlib.Path.home() / ".config/autostart/asistente-vision.desktop"


def install(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    py = python_exe()
    if OS == "Windows":
        path.write_text(
            'Set sh = CreateObject("WScript.Shell")\n'
            f'sh.CurrentDirectory = "{HERE}"\n'
            f'sh.Run """{py}"" ""{AGENT}""", 0, False\n', encoding="utf-8")
    elif OS == "Darwin":
        with open(path, "wb") as f:
            plistlib.dump({
                "Label": "com.asistente.vision", "ProgramArguments": [py, str(AGENT)],
                "WorkingDirectory": str(HERE), "RunAtLoad": True, "KeepAlive": True,
                "StandardOutPath": "/tmp/asistente-vision.log", "StandardErrorPath": "/tmp/asistente-vision.log",
            }, f)
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", str(path)], check=False)
    else:
        path.write_text(
            "[Desktop Entry]\nType=Application\nName=Asistente Vision\n"
            f'Exec="{py}" "{AGENT}"\nPath={HERE}\nX-GNOME-Autostart-enabled=true\n', encoding="utf-8")
    print("Arranque automático instalado:", path)


def remove(path):
    if OS == "Darwin" and path.exists():
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
    if path.exists():
        path.unlink()
    print("Arranque automático eliminado")


if __name__ == "__main__":
    (remove if "--remove" in sys.argv else install)(target())
