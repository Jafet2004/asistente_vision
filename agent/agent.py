#!/usr/bin/env python3
"""Local Bridge: se conecta (saliente) al Cloud Brain por WebSocket y ejecuta herramientas en la red local."""
import unicodedata
import asyncio
import atexit
import ipaddress
import json
import os
import platform
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import psutil
import websockets


def load_dotenv():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(p):
        return
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()
CLOUD_URL = os.environ.get("CLOUD_URL", "").rstrip("/")
API_KEY = os.environ.get("API_KEY", "")
NODE_NAME = os.environ.get("NODE_NAME", socket.gethostname())
ALLOW_POWER = os.environ.get("ALLOW_POWER", "0") == "1"
CONFIG_PATH = os.environ.get("CONFIG_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"))
OS = platform.system()  # Windows | Darwin | Linux
STATE = {"since": None, "welcomed": False}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log("config.json inválido:", e)
        return {}


def run(cmd, timeout=15):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or f"código {p.returncode}").strip()[:300])
    return p.stdout.strip()


def first_ok(cmds):
    last = None
    for c in cmds:
        try:
            return run(c)
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError(f"Ningún comando funcionó: {last}")



def http(method, url, data=None, headers=None, timeout=5):
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=headers or {}
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "ignore")

    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:250]
        raise RuntimeError(
            f"El dispositivo rechazó la solicitud. "
            f"HTTP {e.code}: {body or e.reason}"
        ) from None

    except urllib.error.URLError as e:
        raise RuntimeError(
            f"No se pudo conectar con el dispositivo: {e.reason}"
        ) from None

    except socket.timeout:
        raise RuntimeError(
            "El dispositivo no respondió dentro del tiempo esperado."
        ) from None



# ------------------------------------------------------------------ red local
def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # UDP: no envía paquetes, solo elige la interfaz
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def local_network():
    ip = local_ip()
    for addrs in psutil.net_if_addrs().values():
        for a in addrs:
            if a.family == socket.AF_INET and a.address == ip and a.netmask:
                net = ipaddress.ip_network(f"{ip}/{a.netmask}", strict=False)
                if net.num_addresses > 1024:
                    net = ipaddress.ip_network(f"{ip}/24", strict=False)
                return ip, net
    return ip, ipaddress.ip_network(f"{ip}/24", strict=False)


def ping(ip):
    if OS == "Windows":
        cmd = ["ping", "-n", "1", "-w", "700", ip]
    elif OS == "Darwin":
        cmd = ["ping", "-c", "1", "-t", "1", ip]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", ip]
    try:
        return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4).returncode == 0
    except Exception:  # noqa: BLE001
        return False


ARP_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})[^\n]{0,60}?([0-9a-fA-F]{1,2}(?:[:-][0-9a-fA-F]{1,2}){5})")


def arp_table():
    out = ""
    for cmd in (["arp", "-a"], ["ip", "neigh"]):
        try:
            out += run(cmd) + "\n"
        except Exception:  # noqa: BLE001
            pass
    table = {}
    for ip, mac in ARP_RE.findall(out):
        mac = ":".join(x.zfill(2) for x in re.split(r"[:-]", mac)).lower()
        if mac not in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"):
            table[ip] = mac
    return table


def ssdp_discover(st="ssdp:all", timeout=3.0):
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           f"MX: 2\r\nST: {st}\r\n\r\n").encode()
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.settimeout(0.5)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    try:
        for _ in range(2):
            s.sendto(msg, ("239.255.255.250", 1900))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, (addr, _) = s.recvfrom(65507)
            except socket.timeout:
                continue
            h = {}
            for line in data.decode("utf-8", "ignore").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    h[k.strip().lower()] = v.strip()
            found.setdefault(addr, {}).update(server=h.get("server", ""), st=h.get("st", ""), location=h.get("location", ""))
    except OSError:
        pass
    finally:
        s.close()
    return found


def reverse_dns(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except Exception:  # noqa: BLE001
        return None


def roku_url(ip, path):
    return f"http://{ip}:8060{path}"


def roku_name(ip):
    try:
        _, body = http("GET", roku_url(ip, "/query/device-info"), timeout=3)
        root = ET.fromstring(body)
        g = lambda t: (root.findtext(t) or "").strip()  # noqa: E731
        return g("user-device-name") or g("friendly-device-name") or g("model-name") or None
    except Exception:  # noqa: BLE001
        return None


def find_rokus():
    return [{"ip": ip, "name": roku_name(ip)} for ip in ssdp_discover("roku:ecp", 3.0)]


def scan_network(_args=None):
    me, net = local_network()
    hosts = [str(h) for h in net.hosts()]
    with ThreadPoolExecutor(64) as ex:
        alive = list(ex.map(ping, hosts))
    arp = arp_table()
    ssdp = ssdp_discover()
    ips = {h for h, a in zip(hosts, alive) if a}
    ips |= {i for i in arp if ipaddress.ip_address(i) in net}
    ips |= {i for i in ssdp if ipaddress.ip_address(i) in net}
    ips.add(me)
    ordered = sorted(ips, key=lambda i: ipaddress.ip_address(i))
    with ThreadPoolExecutor(32) as ex:
        names = dict(zip(ordered, ex.map(reverse_dns, ordered)))
    devices = []
    for ip in ordered:
        info = ssdp.get(ip, {})
        is_roku = "roku" in (info.get("server", "") + info.get("st", "")).lower()
        devices.append({
            "ip": ip,
            "mac": arp.get(ip),
            "nombre": (roku_name(ip) if is_roku else None) or names.get(ip),
            "tipo": "roku" if is_roku else ("este_equipo" if ip == me else None),
            "ssdp": info.get("server") or None,
        })
    return {"red": str(net), "total": len(devices), "dispositivos": devices}


def wake_on_lan(mac):
    hexmac = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(hexmac) != 12:
        raise ValueError("MAC inválida")
    pkt = bytes.fromhex("ff" * 6 + hexmac * 16)
    _, net = local_network()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in {"255.255.255.255", str(net.broadcast_address)}:
            for port in (9, 7):
                s.sendto(pkt, (target, port))


# ------------------------------------------------------------------ TVs y dispositivos
ROKU_KEYS = {"encender": "PowerOn", "apagar": "PowerOff", "volumen_subir": "VolumeUp", "volumen_bajar": "VolumeDown",
             "silenciar": "VolumeMute", "pausar": "Play", "reproducir": "Play", "inicio": "Home", "atras": "Back"}



def normalize_text(value):
    value = unicodedata.normalize("NFD", str(value).lower())
    value = "".join(c for c in value if unicodedata.category(c) != "Mn")
    return " ".join(re.findall(r"[a-z0-9.]+", value))


def resolve_device(query):
    q = normalize_text(query)
    q_words = set(q.split())

    config = load_config()
    devices = config.get("devices", {})

    # Primero buscamos los dispositivos configurados y sus alias.
    for alias, d in devices.items():
        candidates = [
            alias,
            d.get("name", ""),
            d.get("ip", ""),
            *d.get("aliases", [])
        ]

        for candidate in candidates:
            candidate = normalize_text(candidate)
            words = set(candidate.split())

            if not words:
                continue

            if candidate == q or candidate in q or words.issubset(q_words):
                return {
                    **d,
                    "type": d.get("type", "roku"),
                    "alias": alias
                }

    # Permite indicar directamente una IP.
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", q):
        return {"type": "roku", "ip": q, "alias": q}

    # Buscar televisores Roku detectados automáticamente.
    rokus = find_rokus()

    matches = []
    for roku in rokus:
        name = normalize_text(roku.get("name") or "")
        if name and (name in q or set(name.split()).issubset(q_words)):
            matches.append(roku)

    if len(matches) == 1:
        r = matches[0]
        return {
            "type": "roku",
            "ip": r["ip"],
            "alias": r["name"] or r["ip"]
        }

    if len(rokus) == 1:
        r = rokus[0]
        return {
            "type": "roku",
            "ip": r["ip"],
            "alias": r["name"] or r["ip"]
        }

    if len(rokus) > 1:
        raise ValueError(
            f"Encontré varios Roku y no pude identificar cuál necesitas: {rokus}. "
            "Utiliza el nombre configurado o la dirección IP."
        )

    raise ValueError(
        f"No encuentro el dispositivo '{query}'. "
        "Comprueba que esté conectado a la misma red."
    )


def http_device(dev, accion):
    act = dev.get("acciones", {}).get(accion)
    if not act:
        raise ValueError(f"'{dev['alias']}' no define la acción '{accion}'. Definidas: {list(dev.get('acciones', {}))}")
    body = act.get("body")
    data = body.encode() if isinstance(body, str) else (json.dumps(body).encode() if body is not None else None)
    status, _ = http(act.get("method", "GET").upper(), act["url"], data, act.get("headers"))
    return {"dispositivo": dev["alias"], "accion": accion, "http_status": status}


def tv_control(a):
    dev = resolve_device(a.get("dispositivo", ""))
    accion = str(a.get("accion", "")).lower()
    valor = str(a.get("valor") or "").strip()
    if dev["type"] == "http":
        return http_device(dev, accion)
    ip = dev["ip"]
    if accion in ROKU_KEYS:
        woke = False
        if accion == "encender" and dev.get("mac"):
            wake_on_lan(dev["mac"])
            woke = True
        n = min(int(valor), 20) if valor.isdigit() and accion.startswith("volumen") else 1
        
        return {"dispositivo": dev["alias"], "accion": accion, "repeticiones": n, "wol": woke}
    if accion == "abrir_app":
        _, xml = http("GET", roku_url(ip, "/query/apps"))
        apps = [(e.get("id"), (e.text or "").strip()) for e in ET.fromstring(xml).findall("app")]
        v = valor.lower()
        app_id = (next((i for i, n in apps if n.lower() == v), None)
                  or next((i for i, n in apps if v and v in n.lower()), None)
                  or (valor if valor.isdigit() else None))
        if not app_id:
            raise ValueError(f"App '{valor}' no instalada. Disponibles: {[n for _, n in apps][:25]}")
        http("POST", roku_url(ip, f"/launch/{app_id}"), b"")
        return {"dispositivo": dev["alias"], "accion": "abrir_app", "app": valor}
    raise ValueError(f"Acción no soportada: {accion}")


# ------------------------------------------------------------------ control del PC
def win_key(vk, times=1):
    import ctypes
    for _ in range(times):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
        time.sleep(0.01)


def vol_set(n):
    n = max(0, min(100, n))
    if OS == "Windows":
        win_key(0xAE, 50)           # bajar al mínimo (cada pulsación = 2 %)
        win_key(0xAF, round(n / 2))
    elif OS == "Darwin":
        run(["osascript", "-e", f"set volume output volume {n}"])
    else:
        first_ok([["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{n}%"],
                  ["amixer", "-D", "pulse", "sset", "Master", f"{n}%"], ["amixer", "sset", "Master", f"{n}%"]])


def vol_step(sign):
    if OS == "Windows":
        win_key(0xAF if sign > 0 else 0xAE, 5)
    elif OS == "Darwin":
        vol_set(int(run(["osascript", "-e", "output volume of (get volume settings)"])) + 10 * sign)
    else:
        s = "+" if sign > 0 else "-"
        first_ok([["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{s}10%"], ["amixer", "sset", "Master", f"10%{s}"]])


def vol_mute():
    if OS == "Windows":
        win_key(0xAD)
    elif OS == "Darwin":
        muted = run(["osascript", "-e", "output muted of (get volume settings)"]) == "true"
        run(["osascript", "-e", f"set volume output muted {'false' if muted else 'true'}"])
    else:
        first_ok([["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"], ["amixer", "sset", "Master", "toggle"]])


def set_brightness(n):
    if OS == "Windows":
        run(["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods).WmiSetBrightness(1,{n})"])
    elif OS == "Darwin":
        run(["brightness", f"{n / 100:.2f}"])  # requiere: brew install brightness
    else:
        first_ok([["brightnessctl", "set", f"{n}%"], ["xbacklight", "-set", str(n)]])


DEFAULT_APPS = {
    "Windows": {"calculadora": "calc.exe", "bloc de notas": "notepad.exe", "explorador": "explorer.exe"},
    "Darwin": {"calculadora": "open -a Calculator", "notas": "open -a Notes", "musica": "open -a Music"},
    "Linux": {"calculadora": "gnome-calculator", "terminal": "x-terminal-emulator", "archivos": "xdg-open ."},
}


def num(valor, lo=0, hi=100):
    try:
        return max(lo, min(hi, int(float(valor))))
    except ValueError:
        raise ValueError(f"Se esperaba un número entre {lo} y {hi}, recibí '{valor}'") from None


def pc_control(a):
    accion = str(a.get("accion", "")).lower()
    valor = str(a.get("valor") or "").strip()
    if accion in ("suspender", "apagar") and not ALLOW_POWER:
        raise PermissionError("Las acciones de energía están deshabilitadas. Inicia el agente con ALLOW_POWER=1 para permitirlas.")
    if accion == "bloquear_pantalla":
        if OS == "Windows":
            run(["rundll32.exe", "user32.dll,LockWorkStation"])
        elif OS == "Darwin":
            run(["pmset", "displaysleepnow"])
        else:
            first_ok([["loginctl", "lock-session"], ["xdg-screensaver", "lock"]])
    elif accion == "suspender":
        if OS == "Windows":
            run(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        elif OS == "Darwin":
            run(["pmset", "sleepnow"])
        else:
            run(["systemctl", "suspend"])
    elif accion == "apagar":
        if OS == "Windows":
            run(["shutdown", "/s", "/t", "10"])
        elif OS == "Darwin":
            run(["osascript", "-e", 'tell app "System Events" to shut down'])
        else:
            run(["systemctl", "poweroff"])
    elif accion == "abrir_url":
        u = urllib.parse.urlparse(valor)
        if u.scheme not in ("http", "https") or not u.netloc:
            raise ValueError("Solo se permiten URLs http(s) completas")
        webbrowser.open(valor)
    elif accion == "abrir_app":
        apps = {**DEFAULT_APPS.get(OS, {}), **load_config().get("apps", {})}
        cmd = apps.get(valor.lower())
        if not cmd:
            raise ValueError(f"App no permitida. Permitidas: {sorted(apps)} (edita 'apps' en config.json)")
        subprocess.Popen(shlex.split(cmd, posix=(OS != "Windows")), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif accion == "volumen_subir":
        vol_step(+1)
    elif accion == "volumen_bajar":
        vol_step(-1)
    elif accion == "silenciar":
        vol_mute()
    elif accion == "fijar_volumen":
        vol_set(num(valor))
    elif accion == "fijar_brillo":
        set_brightness(num(valor))
    else:
        raise ValueError(f"Acción no soportada: {accion}")
    return {"accion": accion, "valor": valor or None, "ok": True}


def system_status(_args=None):
    vm = psutil.virtual_memory()
    bat = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    return {
        "nodo": NODE_NAME,
        "so": f"{platform.system()} {platform.release()}",
        "ip_local": local_ip(),
        "cpu_porcentaje": psutil.cpu_percent(interval=0.5),
        "ram_porcentaje": vm.percent,
        "ram_usada_gb": round(vm.used / 1e9, 1),
        "ram_total_gb": round(vm.total / 1e9, 1),
        "bateria_porcentaje": round(bat.percent) if bat else None,
        "cargando": bat.power_plugged if bat else None,
        "encendido_hace_min": round((time.time() - psutil.boot_time()) / 60),
        "conectado_a_la_nube": True,
        "conectado_hace_s": round(time.time() - STATE["since"]) if STATE["since"] else None,
        "acciones_energia_permitidas": ALLOW_POWER,
    }


TOOLS = {"escanear_red_wifi": scan_network, "controlar_tv_red": tv_control,
         "ejecutar_comando_pc": pc_control, "estado_sistema": system_status}


# ------------------------------------------------------------------ WebSocket
async def handle_call(ws, msg):
    out = {"type": "result", "id": msg.get("id")}
    fn = TOOLS.get(msg.get("name"))
    args = msg.get("args") if isinstance(msg.get("args"), dict) else {}
    if not fn:
        out.update(ok=False, error="herramienta_desconocida")
    else:
        log("→", msg.get("name"), args)
        try:
            out.update(ok=True, data=await asyncio.wait_for(asyncio.to_thread(fn, args), 60))
        except Exception as e:  # noqa: BLE001
            out.update(ok=False, error=f"{type(e).__name__}: {e}")
        log("←", "ok" if out["ok"] else out["error"])
    try:
        await ws.send(json.dumps(out, default=str))
    except Exception:  # noqa: BLE001
        pass


async def push_stats(ws):
    psutil.cpu_percent(None)
    while True:
        await asyncio.sleep(10)
        await ws.send(json.dumps({"type": "stats", "stats": {
            "cpu": psutil.cpu_percent(None), "ram": psutil.virtual_memory().percent}}))


async def session():
    url = CLOUD_URL.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/agent"
    log("Conectando a", url)
    async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_size=2 ** 20) as ws:
        await ws.send(json.dumps({"type": "hello", "key": API_KEY, "name": NODE_NAME,
                                  "os": f"{platform.system()} {platform.release()}"}))
        stats = asyncio.create_task(push_stats(ws))
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("type") == "welcome":
                    STATE.update(since=time.time(), welcomed=True)
                    log("Conectado y autenticado")
                elif msg.get("type") == "call":
                    asyncio.create_task(handle_call(ws, msg))
        finally:
            stats.cancel()
            STATE["since"] = None


def start_voice():
    """Con VOICE=1 lanza voice.py (palabra de activación + overlay) y lo reinicia si se cae."""
    if os.environ.get("VOICE", "0") != "1":
        return
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice.py")
    procs = []
    atexit.register(lambda: [p.terminate() for p in procs if p.poll() is None])

    def loop():
        while True:
            p = subprocess.Popen([sys.executable, script])
            procs[:] = [p]
            code = p.wait()
            if code == 2:
                log("voice.py: configuración incompleta (revisa .env y el modelo de Vosk). No se reintenta.")
                return
            log(f"voice.py terminó (código {code}); reiniciando en 10 s")
            time.sleep(10)

    threading.Thread(target=loop, daemon=True).start()


async def main():
    if not CLOUD_URL or not API_KEY:
        sys.exit("Define CLOUD_URL y API_KEY (variables de entorno o archivo .env junto a agent.py).")
    start_voice()
    delay = 1
    while True:
        STATE["welcomed"] = False
        try:
            await session()
            log("Conexión cerrada por el servidor")
        except (OSError, websockets.WebSocketException) as e:
            log("Sin conexión:", e)
        except Exception as e:  # noqa: BLE001
            log("Error inesperado:", repr(e))
        delay = 1 if STATE["welcomed"] else min(delay * 2, 30)
        log(f"Reintentando en {delay}s")
        await asyncio.sleep(delay)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
