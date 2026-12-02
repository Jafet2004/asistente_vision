#!/usr/bin/env python3
"""Voz del PC: espera la palabra de activación ("Visión"), muestra un overlay, escucha la orden
y la envía al Cloud Brain. Todo el reconocimiento es local (Vosk); a la nube solo viaja el texto."""
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def load_dotenv():
    p = os.path.join(HERE, ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()
CLOUD_URL = os.environ.get("CLOUD_URL", "").rstrip("/")
API_KEY = os.environ.get("API_KEY", "")
MODEL_PATH = os.environ.get("VOSK_MODEL", os.path.join(HERE, "model-es"))
WAKE_WORDS = [w.strip().lower() for w in os.environ.get("WAKE_WORDS", "visión,vision").split(",") if w.strip()]
SPEAK = os.environ.get("SPEAK", "1") == "1"
RATE = 16000
INK, AMBER, MIST = "#12303b", "#e8912d", "#e6ecee"

try:
    import sounddevice as sd
    import vosk
    import pyttsx3
    import tkinter as tk
except ImportError as e:
    sys.exit(f"Falta una dependencia de voz ({e}). Ejecuta: pip install -r requirements-voice.txt")  # código 1
if not CLOUD_URL or not API_KEY:
    print("Define CLOUD_URL y API_KEY en .env", file=sys.stderr)
    os._exit(2)
if not os.path.isdir(MODEL_PATH):
    print(f"No encuentro el modelo de Vosk en {MODEL_PATH}. Descárgalo (ver README) o define VOSK_MODEL.", file=sys.stderr)
    os._exit(2)
vosk.SetLogLevel(-1)


class Overlay:
    """Ventana flotante sin bordes, siempre visible, que solo aparece cuando el asistente está activo."""

    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.95)
        except tk.TclError:
            pass
        self.root.configure(bg=INK)
        self.state = tk.Label(self.root, text="", bg=INK, fg=AMBER, font=("Segoe UI", 11, "bold"), anchor="w")
        self.body = tk.Label(self.root, text="", bg=INK, fg="white", font=("Segoe UI", 13), wraplength=420,
                             justify="left", anchor="w")
        self.state.pack(fill="x", padx=18, pady=(14, 2))
        self.body.pack(fill="x", padx=18, pady=(0, 16))
        self.q = queue.Queue()
        self.hide_job = None
        self.root.after(100, self.poll)

    def post(self, state, text="", hide_after=None):
        self.q.put((state, text, hide_after))

    def poll(self):
        try:
            while True:
                self.render(*self.q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def render(self, state, text, hide_after):
        if self.hide_job:
            self.root.after_cancel(self.hide_job)
            self.hide_job = None
        if state == "hide":
            self.root.withdraw()
            return
        self.state.config(text=state)
        self.body.config(text=text)
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        self.root.geometry(f"+{self.root.winfo_screenwidth() - w - 24}+24")
        self.root.deiconify()
        self.root.lift()
        if hide_after:
            self.hide_job = self.root.after(int(hide_after * 1000), self.root.withdraw)


def speak(text):
    if not SPEAK or not text:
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
        print("TTS:", e, file=sys.stderr)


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
        return {"reply": f"Error: {msg or 'HTTP ' + str(e.code)}", "tools": []}
    except Exception:  # noqa: BLE001
        return {"reply": "No puedo conectar con la nube.", "tools": []}


def listen_command(model, audio, ui):
    ui.post("Te escucho", "Dime qué necesitas…")
    rec = vosk.KaldiRecognizer(model, RATE)
    start, spoke = time.time(), False
    while time.time() - start < 15:
        if not spoke and time.time() - start > 7:
            return ""  # nadie habló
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
                ui.post("Te escucho", part)
    return json.loads(rec.FinalResult()).get("text", "").strip()


def worker(ui):
    model = vosk.Model(MODEL_PATH)
    grammar = json.dumps(WAKE_WORDS + ["[unk]"], ensure_ascii=False)
    audio = queue.Queue()

    def cb(indata, frames, t, status):
        audio.put(bytes(indata))

    while True:
        try:
            wake = vosk.KaldiRecognizer(model, RATE, grammar)
            with sd.RawInputStream(samplerate=RATE, blocksize=4000, dtype="int16", channels=1, callback=cb):
                print(f"Escuchando la palabra de activación: {WAKE_WORDS}", flush=True)
                while True:
                    data = audio.get()
                    if wake.AcceptWaveform(data):
                        text = json.loads(wake.Result()).get("text", "")
                    else:
                        text = json.loads(wake.PartialResult()).get("partial", "")
                    if not any(w in text.split() for w in WAKE_WORDS):
                        continue
                    command = listen_command(model, audio, ui)
                    if not command:
                        ui.post("Visión", "No te he oído.", 2)
                    else:
                        ui.post("Procesando", command)
                        res = ask_cloud(command)
                        ui.post("Visión", res.get("reply", ""), 8)
                        speak(res.get("reply", ""))
                    while not audio.empty():  # descarta lo que oyó mientras hablaba
                        audio.get_nowait()
                    wake.Reset()
        except Exception as e:  # noqa: BLE001
            print("Error de audio:", e, file=sys.stderr, flush=True)
            ui.post("Visión", "Problema con el micrófono. Reintentando…", 4)
            time.sleep(5)


if __name__ == "__main__":
    overlay = Overlay()
    threading.Thread(target=worker, args=(overlay,), daemon=True).start()
    overlay.root.mainloop()
