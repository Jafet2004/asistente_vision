# Asistente de casa (Nube + Puente local + PWA)

## Flujo de datos

```
Móvil/Laptop (PWA)
  │  HTTPS  POST /api/chat  (Bearer JWT)          WSS /client (estado en vivo)
  ▼
Cloud Brain (Node.js, Render/Railway)
  │  Gemini Function Calling → functionCall(nombre, args)
  │  WSS /agent  ◀── conexión SALIENTE y persistente del Local Bridge (API_KEY)
  ▼
Local Bridge (Python, en tu red Wi-Fi)
  │  SSDP · ping+ARP · Wake-on-LAN · HTTP local (Roku ECP) · comandos del SO
  ▼
Dispositivo (TV Roku, PC anfitrión, enchufe/lámpara HTTP)
```
La respuesta vuelve por el mismo camino: Dispositivo → Bridge (`result`) → Cloud (`functionResponse` a Gemini) → texto final → PWA (+ voz).
No hace falta abrir puertos ni IP pública: el Bridge solo hace conexiones salientes.

## 1. Nube (Render o Railway)

Variables de entorno del Cloud Brain:

| Variable | Descripción |
|---|---|
| `GEMINI_API_KEY` | Clave de Google AI Studio |
| `API_KEY` | Secreto compartido con el Local Bridge (`openssl rand -hex 32`) |
| `JWT_SECRET` | Firma de sesiones (`openssl rand -hex 32`) |
| `ADMIN_PASSWORD` | Contraseña con la que entras desde la PWA |
| `GEMINI_MODEL` | Opcional, por defecto `gemini-2.5-flash` |
| `ASSISTANT_LANG` | Opcional, por defecto `español` |

**Render:** New → Web Service → repositorio con la carpeta `cloud/` → Runtime *Docker* (Root Directory `cloud`) → añade las variables → Health Check Path `/healthz`.
**Railway:** New Project → Deploy from repo → Root Directory `cloud` → detecta el Dockerfile → añade las variables → Generate Domain.
Render ya inyecta `PORT`; el servidor lo respeta. Local: `cd cloud && npm install && node server.js` (con las variables exportadas).

Nota: el plan gratuito de Render duerme el servicio tras un rato sin tráfico; el agente reintenta solo y lo despierta, pero la primera orden puede tardar.

## 2. Local Bridge (laptop o Raspberry Pi)

```bash
cd agent
python3 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp config.example.json config.json                      # edita tus dispositivos y apps
```
Crea `agent/.env`:
```
CLOUD_URL=https://tu-app.onrender.com
API_KEY=el_mismo_valor_que_en_la_nube
NODE_NAME=Laptop-Sala
# ALLOW_POWER=1   # descomenta para permitir suspender/apagar el PC
```
Ejecuta `python agent.py`. Para dejarlo siempre activo: servicio `systemd` (Linux/RPi), Programador de tareas (Windows) o `launchd` (macOS).

Linux: para volumen/brillo hacen falta `pactl` o `amixer`, y `brightnessctl`. macOS: brillo con `brew install brightness`.

## 3. Cliente

Abre la URL de la nube en el móvil o laptop, entra con `ADMIN_PASSWORD` y usa «Añadir a pantalla de inicio». El micrófono requiere HTTPS (Render/Railway lo dan) y Chrome o Safari.

## Seguridad
- El Bridge se autentica con `API_KEY` (comparación en tiempo constante) y la PWA con JWT; login con límite de intentos.
- `ejecutar_comando_pc` no ejecuta comandos arbitrarios: solo acciones fijas y las apps listadas en `config.json`.
- Suspender/apagar el PC está desactivado hasta definir `ALLOW_POWER=1`.
- Si el Bridge cae, el Cloud Brain lo detecta, avisa al usuario y sigue respondiendo consultas generales.

## 4. Modo "Visión" (voz en el PC, tipo Jarvis)

El PC escucha en local la palabra de activación. Al oírla aparece un panel flotante, escucha tu orden, la manda a la nube y responde en voz alta. El reconocimiento es offline (Vosk): a la nube solo viaja el texto de la orden. Lo que dices en el PC también aparece en el chat de la web.

1. Instala las dependencias de voz: `pip install -r requirements-voice.txt`.
   Linux: `sudo apt install python3-tk libportaudio2 espeak-ng`.
2. Descarga el modelo `vosk-model-small-es-0.42` desde alphacephei.com/vosk/models, descomprímelo y renombra la carpeta a `agent/model-es` (o define `VOSK_MODEL`).
3. En `agent/.env` añade `VOICE=1`. Opcional: `WAKE_WORDS=visión,vision` y `SPEAK=0` para silenciar la voz.
4. Prueba con `python agent.py` y di «Visión»; cuando aparezca el panel, dicta la orden.
5. Arranque automático al iniciar sesión: `python install_autostart.py` (se quita con `--remove`).

Desde móvil, tablet u otra laptop se usa la misma URL de la nube. Los navegadores no pueden escuchar en segundo plano, así que allí se habla con el botón del micrófono.
