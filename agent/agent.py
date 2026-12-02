#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local Bridge de Visión.

Conecta de forma saliente con Cloud Brain mediante WebSocket y ejecuta
herramientas autorizadas en el PC y en la red local.

Variables de entorno:
  CLOUD_URL       URL base del servidor, por ejemplo https://tu-app.onrender.com
  API_KEY         Secreto compartido con Cloud Brain
  NODE_NAME       Nombre de este ordenador (opcional)
  ALLOW_POWER     1 permite suspender/apagar el PC; por defecto 0
  CONFIG_PATH     Ruta alternativa de config.json (opcional)
  LOCAL_IP        IP de la interfaz LAN que se desea utilizar (opcional)
  VOICE           1 inicia voice.py automáticamente (opcional)
"""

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
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import psutil
import websockets


# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

def load_dotenv():
    """Carga .env sin sobrescribir variables que ya existan en el entorno."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return

    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                os.environ.setdefault(
                    key.strip(),
                    value.strip().strip('"').strip("'")
                )
    except OSError as exc:
        print(f"No se pudo leer .env: {exc}", flush=True)


load_dotenv()

CLOUD_URL = os.environ.get("CLOUD_URL", "").rstrip("/")
API_KEY = os.environ.get("API_KEY", "")
NODE_NAME = os.environ.get("NODE_NAME", socket.gethostname())
ALLOW_POWER = os.environ.get("ALLOW_POWER", "0") == "1"
CONFIG_PATH = os.environ.get(
    "CONFIG_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
)
PREFERRED_LOCAL_IP = os.environ.get("LOCAL_IP", "").strip()
OS = platform.system()

STATE = {"since": None, "welcomed": False}


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def load_config():
    """Lee config.json. Devuelve una estructura vacía si no existe."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("La raíz de config.json debe ser un objeto JSON.")
        return data
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log("config.json inválido:", exc)
        return {}


def run(cmd, timeout=15):
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        errors="replace"
    )
    if result.returncode != 0:
        message = (result.stderr or result.stdout or f"código {result.returncode}")
        raise RuntimeError(message.strip()[:300])
    return result.stdout.strip()


def first_ok(commands):
    last_error = None
    for command in commands:
        try:
            return run(command)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    raise RuntimeError(f"Ningún comando funcionó: {last_error}")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def http(method, url, data=None, headers=None, timeout=5):
    """Realiza HTTP y convierte los errores de red en mensajes legibles."""
    request = urllib.request.Request(
        url,
        data=data,
        method=method.upper(),
        headers=headers or {}
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "ignore")

    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore").strip()[:250]
        detail = body or str(exc.reason)
        raise RuntimeError(
            f"El dispositivo rechazó la solicitud. HTTP {exc.code}: {detail}"
        ) from None

    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(
            f"No se pudo conectar con el dispositivo: {reason}"
        ) from None

    except socket.timeout:
        raise RuntimeError(
            "El dispositivo no respondió dentro del tiempo esperado."
        ) from None


# ---------------------------------------------------------------------------
# Red local
# ---------------------------------------------------------------------------

def _valid_ipv4(value):
    try:
        return str(ipaddress.IPv4Address(value))
    except (ipaddress.AddressValueError, ValueError):
        return None


def local_ip():
    """Obtiene la IP de salida LAN o utiliza LOCAL_IP si fue configurada."""
    if PREFERRED_LOCAL_IP:
        preferred = _valid_ipv4(PREFERRED_LOCAL_IP)
        if not preferred:
            raise ValueError(f"LOCAL_IP no es una IPv4 válida: {PREFERRED_LOCAL_IP}")
        return preferred

    # UDP connect no envía datos; permite al sistema elegir la ruta local.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        selected = sock.getsockname()[0]
        if selected and not selected.startswith("127."):
            return selected
    except OSError:
        pass
    finally:
        sock.close()

    # Respaldo: primera IPv4 privada activa encontrada.
    candidates = []
    for interface, addresses in psutil.net_if_addrs().items():
        stats = psutil.net_if_stats().get(interface)
        if stats and not stats.isup:
            continue
        for address in addresses:
            if address.family != socket.AF_INET:
                continue
            ip = _valid_ipv4(address.address)
            if not ip or ip.startswith("127.") or ip.startswith("169.254."):
                continue
            try:
                if ipaddress.ip_address(ip).is_private:
                    candidates.append(ip)
            except ValueError:
                continue

    if candidates:
        return candidates[0]
    return "127.0.0.1"


def local_network():
    """Devuelve IP local y subred IPv4 asociada a esa IP."""
    ip = local_ip()

    for addresses in psutil.net_if_addrs().values():
        for address in addresses:
            if address.family == socket.AF_INET and address.address == ip:
                if address.netmask:
                    network = ipaddress.ip_network(
                        f"{ip}/{address.netmask}",
                        strict=False
                    )
                    # Evita barridos enormes por error en redes corporativas.
                    if network.num_addresses > 1024:
                        network = ipaddress.ip_network(f"{ip}/24", strict=False)
                    return ip, network

    return ip, ipaddress.ip_network(f"{ip}/24", strict=False)


def ping(ip):
    if OS == "Windows":
        command = ["ping", "-n", "1", "-w", "700", ip]
    elif OS == "Darwin":
        command = ["ping", "-c", "1", "-W", "1", ip]
    else:
        command = ["ping", "-c", "1", "-W", "1", ip]

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4
        )
        return result.returncode == 0
    except Exception:  # noqa: BLE001
        return False


ARP_RE = re.compile(
    r"(\d{1,3}(?:\.\d{1,3}){3})[^\n]{0,100}?"
    r"([0-9a-fA-F]{1,2}(?:[:-][0-9a-fA-F]{1,2}){5})"
)


def arp_table():
    """Lee la caché ARP del sistema; solo contiene equipos vistos recientemente."""
    output = ""

    commands = (
        ["arp", "-a"],
        ["ip", "neigh"]
    )

    for command in commands:
        try:
            output += run(command) + "\n"
        except Exception:  # noqa: BLE001
            continue

    table = {}
    for ip, mac in ARP_RE.findall(output):
        normalized_mac = ":".join(
            part.zfill(2) for part in re.split(r"[:-]", mac)
        ).lower()

        if normalized_mac not in (
            "ff:ff:ff:ff:ff:ff",
            "00:00:00:00:00:00"
        ):
            table[ip] = normalized_mac

    return table


def ssdp_discover(st="ssdp:all", timeout=3.0):
    """Busca dispositivos UPnP/SSDP en la LAN."""
    message = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        f"ST: {st}\r\n"
        "\r\n"
    ).encode("utf-8")

    found = {}
    sock = socket.socket(
        socket.AF_INET,
        socket.SOCK_DGRAM,
        socket.IPPROTO_UDP
    )
    sock.settimeout(0.4)

    try:
        # Selecciona explícitamente la interfaz LAN para multicast.
        try:
            interface_ip = local_ip()
            sock.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_MULTICAST_IF,
                socket.inet_aton(interface_ip)
            )
        except OSError:
            pass

        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.bind(("", 0))

        for _ in range(2):
            sock.sendto(message, ("239.255.255.250", 1900))

        end_time = time.time() + timeout
        while time.time() < end_time:
            try:
                data, (address, _) = sock.recvfrom(65507)
            except socket.timeout:
                continue
            except OSError:
                break

            headers = {}
            for line in data.decode("utf-8", "ignore").split("\r\n")[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()

            found.setdefault(address, {}).update({
                "server": headers.get("server", ""),
                "st": headers.get("st", ""),
                "location": headers.get("location", "")
            })

    except OSError as exc:
        log("SSDP no disponible:", exc)
    finally:
        sock.close()

    return found


def reverse_dns(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Roku
# ---------------------------------------------------------------------------

def roku_url(ip, endpoint):
    return f"http://{ip}:8060{endpoint}"


def roku_name(ip):
    """Consulta información del Roku. Devuelve None si no responde."""
    try:
        _, body = http(
            "GET",
            roku_url(ip, "/query/device-info"),
            timeout=3
        )
        root = ET.fromstring(body)

        def get_tag(tag):
            return (root.findtext(tag) or "").strip()

        return (
            get_tag("user-device-name")
            or get_tag("friendly-device-name")
            or get_tag("model-name")
            or None
        )
    except Exception:  # noqa: BLE001
        return None


def find_rokus():
    """Descubre Roku por SSDP y valida cada candidato por device-info."""
    found = {}

    # Búsqueda específica Roku.
    found.update(ssdp_discover("roku:ecp", 3.5))

    # Respaldo: búsqueda UPnP general.
    for ip, info in ssdp_discover("ssdp:all", 2.5).items():
        found.setdefault(ip, info)

    devices = []

    for ip, info in found.items():
        server = info.get("server", "")
        search_type = info.get("st", "")
        name = roku_name(ip)

        # No clasificamos cualquier respuesta SSDP como un Roku.
        looks_like_roku = (
            "roku" in server.lower()
            or "roku" in search_type.lower()
            or name is not None
        )

        if looks_like_roku:
            devices.append({
                "ip": ip,
                "name": name or f"Roku {ip}",
                "server": server,
                "st": search_type
            })

    return devices


ROKU_KEYS = {
    "encender": "PowerOn",
    "apagar": "PowerOff",
    "volumen_subir": "VolumeUp",
    "volumen_bajar": "VolumeDown",
    "silenciar": "VolumeMute",
    "pausar": "Play",
    "reproducir": "Play",
    "inicio": "Home",
    "atras": "Back"
}


def normalize_text(value):
    value = unicodedata.normalize("NFD", str(value).lower())
    value = "".join(
        char for char in value
        if unicodedata.category(char) != "Mn"
    )
    return " ".join(re.findall(r"[a-z0-9.]+", value))


def _configured_devices():
    devices = load_config().get("devices", {})
    return devices if isinstance(devices, dict) else {}


def resolve_device(query):
    """Resuelve por alias/IP configurado o por descubrimiento Roku."""
    original_query = str(query or "").strip()
    normalized_query = normalize_text(original_query)

    if not normalized_query:
        raise ValueError("Indica el nombre o la IP del dispositivo.")

    query_words = set(normalized_query.split())

    # 1. Primero los dispositivos configurados.
    for alias, device in _configured_devices().items():
        if not isinstance(device, dict):
            continue

        aliases = device.get("aliases", [])
        if not isinstance(aliases, list):
            aliases = []

        candidates = [
            alias,
            device.get("name", ""),
            device.get("ip", ""),
            *aliases
        ]

        for candidate in candidates:
            normalized_candidate = normalize_text(candidate)
            candidate_words = set(normalized_candidate.split())

            if not candidate_words:
                continue

            exact = normalized_candidate == normalized_query
            contained = (
                len(normalized_candidate) >= 4
                and normalized_candidate in normalized_query
            )
            words_match = (
                len(candidate_words) >= 2
                and candidate_words.issubset(query_words)
            )

            if exact or contained or words_match:
                result = dict(device)
                result.setdefault("type", "roku")
                result["alias"] = alias

                if result["type"] == "roku" and not result.get("ip"):
                    raise ValueError(
                        f"El dispositivo '{alias}' no tiene una IP configurada."
                    )
                return result

    # 2. IP indicada directamente.
    possible_ip = _valid_ipv4(original_query)
    if possible_ip:
        return {
            "type": "roku",
            "ip": possible_ip,
            "alias": possible_ip
        }

    # 3. Descubrimiento automático de Roku.
    rokus = find_rokus()

    matches = []
    for roku in rokus:
        name = normalize_text(roku.get("name", ""))
        ip = roku.get("ip", "")
        if (
            name == normalized_query
            or (name and name in normalized_query)
            or (name and set(name.split()).issubset(query_words))
            or ip == original_query
        ):
            matches.append(roku)

    if len(matches) == 1:
        roku = matches[0]
        return {
            "type": "roku",
            "ip": roku["ip"],
            "alias": roku["name"]
        }

    if len(matches) > 1:
        names = [f"{item['name']} ({item['ip']})" for item in matches]
        raise ValueError(
            "Encontré varios dispositivos coincidentes: "
            + ", ".join(names)
            + ". Indica uno de sus nombres o IP."
        )

    # Solo usamos el único Roku detectado si el usuario pidió genéricamente
    # un televisor/Roku. No seleccionamos un equipo al azar para otros nombres.
    generic_tv_terms = {
        "tv", "tele", "televisor", "television",
        "roku", "pantalla"
    }
    if len(rokus) == 1 and query_words.intersection(generic_tv_terms):
        roku = rokus[0]
        return {
            "type": "roku",
            "ip": roku["ip"],
            "alias": roku["name"]
        }

    if len(rokus) > 1 and query_words.intersection(generic_tv_terms):
        names = [f"{item['name']} ({item['ip']})" for item in rokus]
        raise ValueError(
            "Encontré varios Roku: "
            + ", ".join(names)
            + ". Configura alias distintos en config.json."
        )

    raise ValueError(
        f"No encuentro el dispositivo '{original_query}'. "
        "Ejecuta escanear_red_wifi o configura su IP y alias en config.json."
    )


def http_device(device, action):
    actions = device.get("acciones", {})
    action_config = actions.get(action) if isinstance(actions, dict) else None

    if not action_config:
        defined = list(actions) if isinstance(actions, dict) else []
        raise ValueError(
            f"'{device['alias']}' no define la acción '{action}'. "
            f"Acciones definidas: {defined}"
        )

    body = action_config.get("body")
    if isinstance(body, str):
        data = body.encode("utf-8")
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
    else:
        data = None

    status, _ = http(
        action_config.get("method", "GET").upper(),
        action_config["url"],
        data=data,
        headers=action_config.get("headers"),
        timeout=float(action_config.get("timeout", 5))
    )

    return {
        "dispositivo": device["alias"],
        "accion": action,
        "http_status": status
    }


def tv_control(args):
    device_query = args.get("dispositivo", "")
    device = resolve_device(device_query)
    action = str(args.get("accion", "")).lower().strip()
    value = str(args.get("valor") or "").strip()

    if device.get("type", "roku").lower() == "http":
        return http_device(device, action)

    if device.get("type", "roku").lower() != "roku":
        raise ValueError(
            f"Tipo de dispositivo no soportado: {device.get('type')}"
        )

    ip = device.get("ip")
    if not ip:
        raise ValueError(f"El dispositivo '{device['alias']}' no tiene IP.")

    if action in ROKU_KEYS:
        woke = False

        if action == "encender" and device.get("mac"):
            wake_on_lan(device["mac"])
            woke = True
            time.sleep(2)

        repetitions = 1
        if action.startswith("volumen") and value.isdigit():
            repetitions = min(max(int(value), 1), 20)

        key = ROKU_KEYS[action]

        try:
            # Si se acaba de enviar WOL, permitimos algunos intentos para
            # que el televisor termine de despertar y acepte ECP.
            attempts = 3 if woke else 1
            last_error = None

            for attempt in range(attempts):
                try:
                    for _ in range(repetitions):
                        http(
                            "POST",
                            roku_url(ip, f"/keypress/{key}"),
                            data=b"",
                            headers={"Content-Length": "0"},
                            timeout=5
                        )
                        time.sleep(0.15)
                    last_error = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    if attempt < attempts - 1:
                        time.sleep(2)

            if last_error:
                raise last_error

        except Exception as exc:
            if woke:
                raise RuntimeError(
                    f"Se envió Wake-on-LAN a {device['alias']}, "
                    f"pero no pude confirmar la orden {action}: {exc}"
                ) from None
            raise

        return {
            "dispositivo": device["alias"],
            "ip": ip,
            "accion": action,
            "repeticiones": repetitions,
            "wol": woke,
            "confirmacion": "El dispositivo aceptó la solicitud HTTP."
        }

    if action == "abrir_app":
        _, xml_body = http(
            "GET",
            roku_url(ip, "/query/apps"),
            timeout=5
        )

        try:
            root = ET.fromstring(xml_body)
        except ET.ParseError:
            raise RuntimeError("El Roku devolvió una lista de aplicaciones inválida.") from None

        apps = [
            (element.get("id"), (element.text or "").strip())
            for element in root.findall("app")
        ]

        normalized_value = normalize_text(value)
        app_id = None

        for identifier, app_name in apps:
            if normalize_text(app_name) == normalized_value:
                app_id = identifier
                break

        if not app_id and normalized_value:
            for identifier, app_name in apps:
                if normalized_value in normalize_text(app_name):
                    app_id = identifier
                    break

        if not app_id and value.isdigit():
            app_id = value

        if not app_id:
            available = [name for _, name in apps][:25]
            raise ValueError(
                f"App '{value}' no instalada o no encontrada. "
                f"Disponibles: {available}"
            )

        http(
            "POST",
            roku_url(ip, f"/launch/{app_id}"),
            data=b"",
            headers={"Content-Length": "0"},
            timeout=8
        )

        return {
            "dispositivo": device["alias"],
            "ip": ip,
            "accion": "abrir_app",
            "app": value,
            "app_id": app_id
        }

    raise ValueError(f"Acción no soportada para Roku: {action}")


# ---------------------------------------------------------------------------
# Descubrimiento general de la red
# ---------------------------------------------------------------------------

def scan_network(_args=None):
    """Escaneo básico LAN: ping, ARP, SSDP y detección específica Roku.

    No equivale a la lista del router: equipos dormidos, aislados por Wi-Fi
    o que bloquean ICMP/SSDP pueden no aparecer.
    """
    my_ip, network = local_network()
    log(f"Interfaz detectada: {my_ip}")
    log(f"Red que se va a escanear: {network}")

    hosts = [str(host) for host in network.hosts()]

    # Ping concurrente para no tardar demasiado en redes domésticas.
    with ThreadPoolExecutor(max_workers=64) as executor:
        ping_results = list(executor.map(ping, hosts))

    arp = arp_table()
    ssdp = ssdp_discover("ssdp:all", 3.0)

    # Roku se busca también con ST específico y se incorpora al resultado.
    roku_devices = {
        device["ip"]: device
        for device in find_rokus()
    }

    ips = {
        host for host, alive in zip(hosts, ping_results)
        if alive
    }

    for ip in arp:
        try:
            if ipaddress.ip_address(ip) in network:
                ips.add(ip)
        except ValueError:
            continue

    for ip in ssdp:
        try:
            if ipaddress.ip_address(ip) in network:
                ips.add(ip)
        except ValueError:
            continue

    for ip in roku_devices:
        try:
            if ipaddress.ip_address(ip) in network:
                ips.add(ip)
        except ValueError:
            continue

    ips.add(my_ip)
    ordered_ips = sorted(ips, key=lambda item: ipaddress.ip_address(item))

    with ThreadPoolExecutor(max_workers=32) as executor:
        reverse_names = dict(
            zip(ordered_ips, executor.map(reverse_dns, ordered_ips))
        )

    devices = []

    for ip in ordered_ips:
        ssdp_info = ssdp.get(ip, {})
        roku = roku_devices.get(ip)

        is_roku = roku is not None or (
            "roku" in (
                ssdp_info.get("server", "")
                + ssdp_info.get("st", "")
            ).lower()
        )

        if roku:
            name = roku["name"]
        elif is_roku:
            name = roku_name(ip) or reverse_names.get(ip)
        else:
            name = reverse_names.get(ip)

        if ip == my_ip:
            device_type = "este_equipo"
        elif is_roku:
            device_type = "roku"
        else:
            device_type = "desconocido"

        devices.append({
            "ip": ip,
            "mac": arp.get(ip),
            "nombre": name,
            "tipo": device_type,
            "ssdp": ssdp_info.get("server") or None
        })

    return {
        "ip_local": my_ip,
        "red": str(network),
        "total": len(devices),
        "dispositivos": devices,
        "nota": (
            "El escaneo detecta equipos visibles mediante ping, ARP o SSDP. "
            "No garantiza mostrar todos los dispositivos conectados al router."
        )
    }


def wake_on_lan(mac):
    """Envía un paquete Wake-on-LAN a la MAC configurada."""
    normalized = re.sub(r"[^0-9a-fA-F]", "", str(mac))
    if len(normalized) != 12:
        raise ValueError("Dirección MAC inválida para Wake-on-LAN.")

    packet = bytes.fromhex("ff" * 6 + normalized * 16)
    _, network = local_network()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        targets = {
            "255.255.255.255",
            str(network.broadcast_address)
        }
        for target in targets:
            for port in (9, 7):
                sock.sendto(packet, (target, port))


# ---------------------------------------------------------------------------
# Control del PC
# ---------------------------------------------------------------------------

def win_key(virtual_key, times=1):
    import ctypes

    for _ in range(times):
        ctypes.windll.user32.keybd_event(virtual_key, 0, 0, 0)
        ctypes.windll.user32.keybd_event(virtual_key, 0, 2, 0)
        time.sleep(0.01)


def vol_set(number):
    number = max(0, min(100, number))

    if OS == "Windows":
        win_key(0xAE, 50)
        win_key(0xAF, round(number / 2))
    elif OS == "Darwin":
        run([
            "osascript",
            "-e",
            f"set volume output volume {number}"
        ])
    else:
        first_ok([
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{number}%"],
            ["amixer", "-D", "pulse", "sset", "Master", f"{number}%"],
            ["amixer", "sset", "Master", f"{number}%"]
        ])


def vol_step(sign):
    if OS == "Windows":
        win_key(0xAF if sign > 0 else 0xAE, 5)
    elif OS == "Darwin":
        current = int(run([
            "osascript",
            "-e",
            "output volume of (get volume settings)"
        ]))
        vol_set(current + 10 * sign)
    else:
        symbol = "+" if sign > 0 else "-"
        first_ok([
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{symbol}10%"],
            ["amixer", "sset", "Master", f"10%{symbol}"]
        ])


def vol_mute():
    if OS == "Windows":
        win_key(0xAD)
    elif OS == "Darwin":
        muted = run([
            "osascript",
            "-e",
            "output muted of (get volume settings)"
        ]) == "true"
        run([
            "osascript",
            "-e",
            f"set volume output muted {'false' if muted else 'true'}"
        ])
    else:
        first_ok([
            ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"],
            ["amixer", "sset", "Master", "toggle"]
        ])


def set_brightness(number):
    number = max(0, min(100, number))

    if OS == "Windows":
        run([
            "powershell",
            "-NoProfile",
            "-Command",
            "(Get-CimInstance -Namespace root/WMI "
            "-ClassName WmiMonitorBrightnessMethods)"
            f".WmiSetBrightness(1,{number})"
        ])
    elif OS == "Darwin":
        run(["brightness", f"{number / 100:.2f}"])
    else:
        first_ok([
            ["brightnessctl", "set", f"{number}%"],
            ["xbacklight", "-set", str(number)]
        ])


DEFAULT_APPS = {
    "Windows": {
        "calculadora": "calc.exe",
        "bloc de notas": "notepad.exe",
        "explorador": "explorer.exe"
    },
    "Darwin": {
        "calculadora": "open -a Calculator",
        "notas": "open -a Notes",
        "musica": "open -a Music"
    },
    "Linux": {
        "calculadora": "gnome-calculator",
        "terminal": "x-terminal-emulator",
        "archivos": "xdg-open ."
    }
}


def number_value(value, low=0, high=100):
    try:
        return max(low, min(high, int(float(value))))
    except (TypeError, ValueError):
        raise ValueError(
            f"Se esperaba un número entre {low} y {high}; recibí '{value}'."
        ) from None


def pc_control(args):
    action = str(args.get("accion", "")).lower().strip()
    value = str(args.get("valor") or "").strip()

    if action in ("suspender", "apagar") and not ALLOW_POWER:
        raise PermissionError(
            "Las acciones de energía están deshabilitadas. "
            "Configura ALLOW_POWER=1 para permitirlas."
        )

    if action == "bloquear_pantalla":
        if OS == "Windows":
            run(["rundll32.exe", "user32.dll,LockWorkStation"])
        elif OS == "Darwin":
            run(["pmset", "displaysleepnow"])
        else:
            first_ok([
                ["loginctl", "lock-session"],
                ["xdg-screensaver", "lock"]
            ])

    elif action == "suspender":
        if OS == "Windows":
            run([
                "rundll32.exe",
                "powrprof.dll,SetSuspendState",
                "0,1,0"
            ])
        elif OS == "Darwin":
            run(["pmset", "sleepnow"])
        else:
            run(["systemctl", "suspend"])

    elif action == "apagar":
        if OS == "Windows":
            run(["shutdown", "/s", "/t", "10"])
        elif OS == "Darwin":
            run([
                "osascript",
                "-e",
                'tell app "System Events" to shut down'
            ])
        else:
            run(["systemctl", "poweroff"])

    elif action == "abrir_url":
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("Solo se permiten URLs http(s) completas.")
        webbrowser.open(value)

    elif action == "abrir_app":
        configured_apps = load_config().get("apps", {})
        if not isinstance(configured_apps, dict):
            configured_apps = {}

        apps = {
            **DEFAULT_APPS.get(OS, {}),
            **configured_apps
        }

        normalized_apps = {
            normalize_text(name): command
            for name, command in apps.items()
        }
        command = normalized_apps.get(normalize_text(value))

        if not command:
            raise ValueError(
                f"App no permitida. Apps configuradas: {sorted(apps)}. "
                "Puedes agregar más en config.json."
            )

        subprocess.Popen(
            shlex.split(command, posix=(OS != "Windows")),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

    elif action == "volumen_subir":
        vol_step(+1)

    elif action == "volumen_bajar":
        vol_step(-1)

    elif action == "silenciar":
        vol_mute()

    elif action == "fijar_volumen":
        vol_set(number_value(value))

    elif action == "fijar_brillo":
        set_brightness(number_value(value))

    else:
        raise ValueError(f"Acción no soportada para el PC: {action}")

    return {
        "accion": action,
        "valor": value or None,
        "ok": True
    }


# ---------------------------------------------------------------------------
# Estado del sistema
# ---------------------------------------------------------------------------

def system_status(_args=None):
    memory = psutil.virtual_memory()
    battery = (
        psutil.sensors_battery()
        if hasattr(psutil, "sensors_battery")
        else None
    )

    return {
        "nodo": NODE_NAME,
        "so": f"{platform.system()} {platform.release()}",
        "ip_local": local_ip(),
        "cpu_porcentaje": psutil.cpu_percent(interval=0.5),
        "ram_porcentaje": memory.percent,
        "ram_usada_gb": round(memory.used / 1e9, 1),
        "ram_total_gb": round(memory.total / 1e9, 1),
        "bateria_porcentaje": round(battery.percent) if battery else None,
        "cargando": battery.power_plugged if battery else None,
        "encendido_hace_min": round(
            (time.time() - psutil.boot_time()) / 60
        ),
        "conectado_a_la_nube": True,
        "conectado_hace_s": (
            round(time.time() - STATE["since"])
            if STATE["since"] else None
        ),
        "acciones_energia_permitidas": ALLOW_POWER
    }


TOOLS = {
    "escanear_red_wifi": scan_network,
    "controlar_tv_red": tv_control,
    "ejecutar_comando_pc": pc_control,
    "estado_sistema": system_status
}


# ---------------------------------------------------------------------------
# WebSocket hacia Cloud Brain
# ---------------------------------------------------------------------------

async def handle_call(websocket, message):
    output = {
        "type": "result",
        "id": message.get("id")
    }

    function = TOOLS.get(message.get("name"))
    args = message.get("args") if isinstance(message.get("args"), dict) else {}

    if not function:
        output.update(ok=False, error="herramienta_desconocida")
    else:
        log("→", message.get("name"), args)
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(function, args),
                timeout=60
            )
            output.update(ok=True, data=result)
        except Exception as exc:  # noqa: BLE001
            output.update(
                ok=False,
                error=f"{type(exc).__name__}: {exc}"
            )

        log("←", "ok" if output["ok"] else output["error"])

    try:
        await websocket.send(json.dumps(output, default=str))
    except Exception:  # noqa: BLE001
        pass


async def push_stats(websocket):
    psutil.cpu_percent(None)

    while True:
        await asyncio.sleep(10)
        await websocket.send(json.dumps({
            "type": "stats",
            "stats": {
                "cpu": psutil.cpu_percent(None),
                "ram": psutil.virtual_memory().percent
            }
        }))


async def session():
    url = (
        CLOUD_URL.replace("https://", "wss://", 1)
        .replace("http://", "ws://", 1)
        + "/agent"
    )

    log("Conectando a", url)

    async with websockets.connect(
        url,
        ping_interval=20,
        ping_timeout=20,
        max_size=2 ** 20
    ) as websocket:
        await websocket.send(json.dumps({
            "type": "hello",
            "key": API_KEY,
            "name": NODE_NAME,
            "os": f"{platform.system()} {platform.release()}"
        }))

        stats_task = asyncio.create_task(push_stats(websocket))

        try:
            async for raw in websocket:
                try:
                    message = json.loads(raw)
                except (ValueError, TypeError):
                    continue

                if message.get("type") == "welcome":
                    STATE.update(
                        since=time.time(),
                        welcomed=True
                    )
                    log("Conectado y autenticado.")

                elif message.get("type") == "call":
                    asyncio.create_task(handle_call(websocket, message))

        finally:
            stats_task.cancel()
            STATE["since"] = None
            STATE["welcomed"] = False


# ---------------------------------------------------------------------------
# Reconocimiento de voz opcional
# ---------------------------------------------------------------------------

def start_voice():
    """Con VOICE=1 inicia voice.py y lo reinicia si termina inesperadamente."""
    if os.environ.get("VOICE", "0") != "1":
        return

    script = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "voice.py"
    )

    processes = []

    def stop_processes():
        for process in processes:
            if process.poll() is None:
                process.terminate()

    atexit.register(stop_processes)

    def loop():
        while True:
            process = subprocess.Popen([sys.executable, script])
            processes[:] = [process]
            exit_code = process.wait()

            if exit_code == 2:
                log(
                    "voice.py: configuración incompleta. "
                    "Revisa .env y el modelo de Vosk. No se reintentará."
                )
                return

            log(
                f"voice.py terminó (código {exit_code}); "
                "reiniciando en 10 segundos."
            )
            time.sleep(10)

    threading.Thread(
        target=loop,
        daemon=True,
        name="voice-supervisor"
    ).start()


# ---------------------------------------------------------------------------
# Inicio
# ---------------------------------------------------------------------------

async def main():
    if not CLOUD_URL or not API_KEY:
        raise SystemExit(
            "Define CLOUD_URL y API_KEY en las variables de entorno "
            "o en el archivo .env junto a agent.py."
        )

    start_voice()

    delay = 1

    while True:
        STATE["welcomed"] = False

        try:
            await session()
            log("Conexión cerrada por el servidor.")

        except (OSError, websockets.WebSocketException) as exc:
            log("Sin conexión:", exc)

        except Exception as exc:  # noqa: BLE001
            log("Error inesperado:", repr(exc))

        if STATE["welcomed"]:
            delay = 1
        else:
            delay = min(delay * 2, 30)

        log(f"Reintentando en {delay} segundos.")
        await asyncio.sleep(delay)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("Agente detenido por el usuario.")
