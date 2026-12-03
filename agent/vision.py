#!/usr/bin/env python3
"""Visión (app de escritorio).

Vive en la bandeja del sistema y escucha la palabra "Visión" aunque no haya ninguna ventana abierta.
Al oírla aparece un panel flotante, escucha tu orden y la envía al Cloud Brain.
En segundo plano mantiene el puente con la nube para controlar este PC y tu red local (BRIDGE=0 lo apaga).
El reconocimiento de voz es local (Vosk): a la nube solo viaja el texto de la orden."""
import asyncio
import json
import os
import queue
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # texto nítido en pantallas con escala
    except Exception:  # noqa: BLE001
        pass

import agent  # noqa: E402  (carga .env, herramientas locales y puente)
from agent import APP_DIR, log  # noqa: E402

try:
    import tkinter as tk
except ImportError:
    log("Falta tkinter (Linux: sudo apt install python3-tk).")
    sys.exit(1)

try:
    import pyttsx3
    import sounddevice as sd
    import vosk
    VOICE_ERR = None
except ImportError as e:
    VOICE_ERR = f"falta el paquete {e.name}. Ejecuta: pip install -r requirements-voice.txt"

CLOUD_URL, API_KEY = agent.CLOUD_URL, agent.API_KEY
MODEL_PATH = os.environ.get("VOSK_MODEL", os.path.join(APP_DIR, "model-es"))
WAKE_WORDS = [w.strip().lower() for w in os.environ.get("WAKE_WORDS", "visión,vision").split(",") if w.strip()]
SPEAK = os.environ.get("SPEAK", "1") == "1"
BRIDGE = os.environ.get("BRIDGE", "1") == "1"
FOLLOWUP = os.environ.get("FOLLOWUP", "1") == "1"  # si Visión te hace una pregunta, sigue escuchando
RATE = 16000
SURFACE, LINE, INK, MUTED, GOLD, DIM = "#101e18", "#2b4436", "#edf4ed", "#9aada1", "#d6ae42", "#6b5a24"

CTL = {"paused": False}
TRIGGER = threading.Event()  # "Hablar ahora" desde la bandeja


# ---------------------------------------------------------------- panel flotante
class Overlay:
    """Ventana sin bordes y siempre visible que solo aparece cuando Visión está activa."""
    W = 440

    def __init__(self):
        r = self.root = tk.Tk()
        r.withdraw()
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        try:
            r.attributes("-alpha", 0.97)
        except tk.TclError:
            pass
        r.configure(bg=LINE)
        box = tk.Frame(r, bg=SURFACE)
        box.pack(padx=1, pady=1)
        top = tk.Frame(box, bg=SURFACE)
        top.pack(fill="x", padx=18, pady=(14, 2))
        self.dot = tk.Label(top, text="●", fg=GOLD, bg=SURFACE, font=("Segoe UI", 12))
        self.dot.pack(side="left")
        self.state = tk.Label(top, text="", fg=GOLD, bg=SURFACE, font=("Segoe UI", 11, "bold"))
        self.state.pack(side="left", padx=(8, 0))
        close = tk.Label(top, text="✕", fg=MUTED, bg=SURFACE, cursor="hand2", font=("Segoe UI", 11))
        close.pack(side="right")
        close.bind("<Button-1>", lambda _e: self.render("hide", "", "", None))
        wrap = self.W - 36
        self.said = tk.Label(box, text="", fg=MUTED, bg=SURFACE, font=("Segoe UI", 11), wraplength=wrap, justify="left", anchor="w")
        self.body = tk.Label(box, text="", fg=INK, bg=SURFACE, font=("Segoe UI", 13), wraplength=wrap, justify="left", anchor="w")
        self.said.pack(fill="x", padx=18)
        self.body.pack(fill="x", padx=18, pady=(2, 16))
        self.q = queue.Queue()
        self.hide_job = None
        self.blink = False
        r.after(100, self.poll)
        r.after(450, self.pulse)

    def post(self, state, said="", body="", hide_after=None):
        self.q.put((state, said, body, hide_after))

    def poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                if item[0] == "__quit__":
                    self.root.quit()
                    return
                self.render(*item)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def pulse(self):
        if self.state.cget("text") == "Te escucho":
            self.blink = not self.blink
            self.dot.config(fg=DIM if self.blink else GOLD)
        else:
            self.dot.config(fg=GOLD)
        self.root.after(450, self.pulse)

    def render(self, state, said, body, hide_after):
        if self.hide_job:
            self.root.after_cancel(self.hide_job)
            self.hide_job = None
        if state == "hide":
            self.root.withdraw()
            return
        self.state.config(text=state)
        self.said.config(text=said)
        self.body.config(text=body)
        self.root.update_idletasks()
        w, h = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        x = (self.root.winfo_screenwidth() - w) // 2
        y = self.root.winfo_screenheight() - h - 90
        self.root.geometry(f"+{x}+{y}")
        self.root.deiconify()
        self.root.lift()
        if hide_after:
            self.hide_job = self.root.after(int(hide_after * 1000), self.root.withdraw)


# ---------------------------------------------------------------- voz
def beep():
    if sys.platform == "win32":
        try:
            import winsound
            winsound.Beep(880, 90)
        except Exception:  # noqa: BLE001
            pass


def speak(text):
    if not SPEAK or not text or VOICE_ERR:
        return
    try:
        engine = pyttsx3.init()
        for v in engine.getProperty("voices"):
            info = (str(getattr(v, "languages", "")) + " " + str(v.name)).lower()
            if "spanish" in info or "español" in info or "es_" in info or "es-" in info:
                engine.setProperty("voice", v.id)
                break
        engine.setProperty("rate", 175)
        engine.say(text)
        engine.runAndWait()
        engine.stop()
    except Exception as e:  # noqa: BLE001
        log("TTS:", e)


def ask_cloud(text):
    req = urllib.request.Request(
        CLOUD_URL + "/api/voice", data=json.dumps({"message": text}).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-api-key": API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=75) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("error")
        except ValueError:
            msg = None
        return {"reply": f"Error: {msg or 'HTTP ' + str(e.code)}"}
    except Exception as e:  # noqa: BLE001
        log("ask_cloud:", e)
        return {"reply": "No puedo conectar con la nube."}


def drain(q):
    while not q.empty():
        try:
            q.get_nowait()
        except queue.Empty:
            break


def listen_command(model, audio, ui):
    ui.post("Te escucho", "", "Dime qué necesitas…")
    rec = vosk.KaldiRecognizer(model, RATE)
    start, spoke = time.time(), False
    while time.time() - start < 15:
        if not spoke and time.time() - start > 7:
            return ""
        try:
            data = audio.get(timeout=1)
        except queue.Empty:
            continue
        if rec.AcceptWaveform(data):
            text = json.loads(rec.Result()).get("text", "").strip()
            if text:
                return text
        else:
            part = json.loads(rec.PartialResult()).get("partial", "")
            if part:
                spoke = True
                ui.post("Te escucho", part, "")
    return json.loads(rec.FinalResult()).get("text", "").strip()


def converse(model, audio, ui):
    beep()
    for turn in range(3):
        said = listen_command(model, audio, ui)
        if not said:
            ui.post("Visión", "", "No te he oído.", 2) if turn == 0 else ui.post("hide")
            return
        ui.post("Procesando", said, "")
        reply = ask_cloud(said).get("reply", "")
        ui.post("Visión", said, reply, 10)
        speak(reply)
        drain(audio)
        if not (FOLLOWUP and reply.rstrip().endswith("?")):
            return


def voice_worker(ui):
    if sys.platform == "win32":
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:  # noqa: BLE001
            pass
    try:
        model = vosk.Model(MODEL_PATH)
    except Exception as e:  # noqa: BLE001
        log("No pude cargar el modelo de Vosk:", e)
        ui.post("Visión", "", f"No encuentro el modelo de voz en {MODEL_PATH}. Mira el README.", 15)
        return
    grammar = json.dumps(WAKE_WORDS + ["[unk]"], ensure_ascii=False)
    audio = queue.Queue()

    def cb(indata, frames, t, status):
        audio.put(bytes(indata))

    while True:
        try:
            wake = vosk.KaldiRecognizer(model, RATE, grammar)
            with sd.RawInputStream(samplerate=RATE, blocksize=4000, dtype="int16", channels=1, callback=cb):
                log("Escuchando la palabra de activación:", WAKE_WORDS)
                while True:
                    if CTL["paused"]:
                        drain(audio)
                        time.sleep(0.2)
                        continue
                    try:
                        data = audio.get(timeout=0.3)
                    except queue.Empty:
                        data = None
                    heard = TRIGGER.is_set()
                    if data is not None and not heard:
                        if wake.AcceptWaveform(data):
                            text = json.loads(wake.Result()).get("text", "")
                        else:
                            text = json.loads(wake.PartialResult()).get("partial", "")
                        heard = any(w in text.split() for w in WAKE_WORDS)
                    if not heard:
                        continue
                    TRIGGER.clear()
                    converse(model, audio, ui)
                    drain(audio)
                    wake.Reset()
        except Exception as e:  # noqa: BLE001
            log("Error de audio:", e)
            ui.post("Visión", "", "Problema con el micrófono. Reintentando…", 4)
            time.sleep(5)


# ---------------------------------------------------------------- puente, bandeja y arranque
def bridge_thread():
    if not BRIDGE:
        return
    if not CLOUD_URL or not API_KEY:
        log("Puente desactivado: falta CLOUD_URL o API_KEY en .env")
        return
    try:
        asyncio.run(agent.main())
    except Exception as e:  # noqa: BLE001
        log("El puente se detuvo:", e)


def start_tray(ui):
    if sys.platform == "darwin":  # pystray y tkinter no conviven en el hilo principal de macOS
        return None
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        log("Sin icono de bandeja (instala pystray y pillow).")
        return None

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=16, fill=(16, 30, 24, 255), outline=(214, 174, 66, 255), width=3)
    d.ellipse((19, 19, 45, 45), outline=(214, 174, 66, 255), width=5)
    d.ellipse((29, 29, 35, 35), fill=(237, 244, 237, 255))

    def talk(icon=None, item=None):
        if VOICE_ERR:
            ui.post("Visión", "", "La voz no está activa: " + VOICE_ERR, 10)
        else:
            TRIGGER.set()

    def open_web(icon=None, item=None):
        if CLOUD_URL:
            webbrowser.open(CLOUD_URL)

    def toggle(icon=None, item=None):
        CTL["paused"] = not CTL["paused"]

    def quit_app(icon=None, item=None):
        if icon:
            icon.stop()
        ui.post("__quit__")

    menu = pystray.Menu(
        pystray.MenuItem("Hablar ahora", talk, default=True),
        pystray.MenuItem("Abrir en el navegador", open_web),
        pystray.MenuItem("Pausar escucha", toggle, checked=lambda item: CTL["paused"]),
        pystray.MenuItem("Salir", quit_app),
    )
    icon = pystray.Icon("vision", img, "Visión", menu)
    icon.run_detached()
    return icon


def single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 47653))
    except OSError:
        log("Visión ya está en ejecución.")
        sys.exit(0)
    return s


def main():
    _lock = single_instance()  # evita dos copias (se desconectarían entre sí de la nube)
    ui = Overlay()

    def on_notify(text):
        ui.post("Aviso", "", text, 15)
        threading.Thread(target=speak, args=(text,), daemon=True).start()

    agent.ON_NOTIFY = on_notify
    if not CLOUD_URL or not API_KEY:
        ui.post("Visión", "", "Falta CLOUD_URL o API_KEY en el archivo .env", 20)
    threading.Thread(target=bridge_thread, daemon=True).start()
    if VOICE_ERR:
        log("Voz desactivada:", VOICE_ERR)
        ui.post("Visión", "", "Voz desactivada: " + VOICE_ERR, 15)
    else:
        threading.Thread(target=voice_worker, args=(ui,), daemon=True).start()
    start_tray(ui)
    log("Visión iniciada")
    ui.root.mainloop()
    os._exit(0)


if __name__ == "__main__":
    main()
