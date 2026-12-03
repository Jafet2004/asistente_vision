'use strict';
// Cloud Brain: API de chat (Gemini + Function Calling) y relé WebSocket hacia el Local Bridge.
const http = require('http');
const path = require('path');
const crypto = require('crypto');
const express = require('express');
const jwt = require('jsonwebtoken');
const { WebSocketServer } = require('ws');

const {
  PORT = 3000,
  GEMINI_API_KEY,
  GEMINI_MODEL = 'gemini-3.5-flash-lite',
  API_KEY,          // secreto compartido con el Local Bridge
  JWT_SECRET,       // firma de los tokens de sesión
  ADMIN_PASSWORD,   // contraseña con la que entras desde el móvil/laptop
  ASSISTANT_LANG = 'español',
  ASSISTANT_TZ = 'America/Managua',
} = process.env;

for (const [k, v] of Object.entries({ GEMINI_API_KEY, API_KEY, JWT_SECRET, ADMIN_PASSWORD })) {
  if (!v) { console.error(`Falta la variable de entorno ${k}`); process.exit(1); }
}

const sha = (s) => crypto.createHash('sha256').update(String(s)).digest();
const safeEqual = (a, b) => crypto.timingSafeEqual(sha(a), sha(b));
const verify = (t) => jwt.verify(String(t), JWT_SECRET, { algorithms: ['HS256'] });

// ---------- Herramientas expuestas al LLM ----------
const TOOLS = [{
  functionDeclarations: [
    {
      name: 'buscar_web',
      description: 'Busca en internet información actual (noticias, deportes, precios, datos recientes o que no conoces con certeza) y devuelve un resumen.',
      parameters: { type: 'object', properties: { consulta: { type: 'string', description: 'Qué buscar.' } }, required: ['consulta'] },
    },
    {
      name: 'clima',
      description: 'Clima actual y pronóstico de hoy y mañana en una ciudad.',
      parameters: { type: 'object', properties: { ciudad: { type: 'string', description: 'Ciudad, por ejemplo "Managua".' } }, required: ['ciudad'] },
    },
    {
      name: 'temporizador',
      description: 'Programa un temporizador o recordatorio que avisa por voz y en pantalla cuando termina.',
      parameters: {
        type: 'object',
        properties: {
          segundos: { type: 'number', description: 'Duración en segundos.' },
          etiqueta: { type: 'string', description: 'Para qué es, por ejemplo "la pasta".' },
        },
        required: ['segundos'],
      },
    },
    {
      name: 'escanear_red_wifi',
      description: 'Lista las IPs, MAC y nombres de los dispositivos activos en la red Wi-Fi local (incluye TVs Roku detectadas por SSDP).',
    },
    {
      name: 'controlar_tv_red',
      description: 'Envía una orden a una TV o dispositivo de la red local (Roku por ECP, o dispositivos HTTP definidos en la configuración).',
      parameters: {
        type: 'object',
        properties: {
          dispositivo: { type: 'string', description: 'Alias, nombre o IP del dispositivo, por ejemplo "sala" o "192.168.1.50".' },
          accion: {
            type: 'string',
            enum: ['encender', 'apagar', 'volumen_subir', 'volumen_bajar', 'silenciar', 'abrir_app', 'pausar', 'reproducir', 'inicio', 'atras'],
          },
          valor: { type: 'string', description: 'Nombre de la app para abrir_app, o número de pasos para el volumen.' },
        },
        required: ['dispositivo', 'accion'],
      },
    },
    {
      name: 'ejecutar_comando_pc',
      description: 'Controla el ordenador donde corre el puente local.',
      parameters: {
        type: 'object',
        properties: {
          accion: {
            type: 'string',
            enum: ['bloquear_pantalla', 'suspender', 'apagar', 'abrir_url', 'abrir_app',
              'volumen_subir', 'volumen_bajar', 'silenciar', 'fijar_volumen', 'fijar_brillo'],
          },
          valor: { type: 'string', description: 'URL para abrir_url, nombre de app para abrir_app, o número 0-100 para fijar_volumen/fijar_brillo.' },
        },
        required: ['accion'],
      },
    },
    {
      name: 'estado_sistema',
      description: 'Devuelve uso de CPU, RAM, batería y estado de conexión del nodo local.',
    },
  ],
}];
const KNOWN = new Set(TOOLS[0].functionDeclarations.map((f) => f.name));

const nowText = () => new Intl.DateTimeFormat('es', { timeZone: ASSISTANT_TZ, dateStyle: 'full', timeStyle: 'short' }).format(new Date());

const systemPrompt = (online) =>
  `Eres Visión, un asistente de voz personal parecido a Alexa. Hablas en ${ASSISTANT_LANG}, con tono cercano y directo. ` +
  `Fecha y hora actuales (${ASSISTANT_TZ}): ${nowText()}. ` +
  `Tus respuestas se leen en voz alta: máximo 3 frases, sin markdown, sin listas y sin emojis. ` +
  `Puedes conversar y responder cualquier pregunta general, hacer cuentas, traducir, redactar y explicar. ` +
  `Usa buscar_web para noticias, datos recientes o cosas que no sepas con certeza, clima para el tiempo y temporizador para avisos. ` +
  `Si la laptop está conectada también tienes escanear_red_wifi, controlar_tv_red, ejecutar_comando_pc y estado_sistema. ` +
  `Antes de apagar o suspender el ordenador pide confirmación explícita. Si una herramienta falla, explícalo con claridad. ` +
  (online
    ? 'La laptop está conectada: puedes controlar el PC y la red local.'
    : 'La laptop no está conectada ahora: no uses las herramientas del equipo local. Si te piden controlar el PC, la TV o la red, di brevemente que necesitas la app Visión abierta en la laptop. Para todo lo demás responde con normalidad.');

// ---------- Estado del puente local ----------
const bridge = { ws: null, info: null, since: null, stats: null, pending: new Map() };
const bridgeOnline = () => !!(bridge.ws && bridge.ws.readyState === 1 && bridge.ws.authed);

function failPending(error) {
  for (const done of bridge.pending.values()) done({ ok: false, error });
  bridge.pending.clear();
}

function callBridge(name, args, timeoutMs = 45000) {
  return new Promise((resolve) => {
    if (!bridgeOnline()) return resolve({ ok: false, error: 'puente_local_no_disponible' });
    const id = crypto.randomUUID();
    const timer = setTimeout(() => {
      bridge.pending.delete(id);
      resolve({ ok: false, error: 'tiempo_agotado_esperando_al_puente_local' });
    }, timeoutMs);
    bridge.pending.set(id, (msg) => { clearTimeout(timer); resolve(msg); });
    try {
      bridge.ws.send(JSON.stringify({ type: 'call', id, name, args }));
    } catch {
      clearTimeout(timer);
      bridge.pending.delete(id);
      resolve({ ok: false, error: 'puente_local_no_disponible' });
    }
  });
}

// ---------- Herramientas que corren en la nube (no necesitan la laptop) ----------
const WMO = {
  0: 'despejado', 1: 'mayormente despejado', 2: 'parcialmente nublado', 3: 'nublado', 45: 'niebla', 48: 'niebla con escarcha',
  51: 'llovizna ligera', 53: 'llovizna', 55: 'llovizna intensa', 61: 'lluvia ligera', 63: 'lluvia', 65: 'lluvia fuerte',
  71: 'nieve ligera', 73: 'nieve', 75: 'nieve fuerte', 80: 'chubascos ligeros', 81: 'chubascos', 82: 'chubascos fuertes',
  95: 'tormenta', 96: 'tormenta con granizo', 99: 'tormenta fuerte con granizo',
};
const timers = new Map();
let timerSeq = 0;

function broadcastAlert(text) {
  const s = JSON.stringify({ type: 'alert', text });
  for (const c of wssClient.clients) if (c.authed && c.readyState === 1) c.send(s);
}
function notifyAll(text) {
  broadcastAlert(text);
  if (bridgeOnline()) { try { bridge.ws.send(JSON.stringify({ type: 'notify', text })); } catch { /* sin puente */ } }
}

const CLOUD_TOOLS = {
  async buscar_web({ consulta }) {
    const q = String(consulta || '').trim().slice(0, 300);
    if (!q) throw new Error('consulta vacía');
    const r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${GEMINI_MODEL}:generateContent`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-goog-api-key': GEMINI_API_KEY },
      body: JSON.stringify({
        systemInstruction: { parts: [{ text: `Responde en ${ASSISTANT_LANG}, con datos concretos y actuales, en menos de 120 palabras. Fecha actual: ${nowText()}.` }] },
        contents: [{ role: 'user', parts: [{ text: q }] }],
        tools: [{ google_search: {} }],
      }),
      signal: AbortSignal.timeout(30000),
    });
    if (!r.ok) throw new Error(`la búsqueda falló (${r.status})`);
    const d = await r.json();
    const c = d.candidates && d.candidates[0];
    const text = ((c && c.content && c.content.parts) || []).map((p) => p.text || '').join('').trim();
    const fuentes = ((c && c.groundingMetadata && c.groundingMetadata.groundingChunks) || [])
      .map((g) => g.web && g.web.title).filter(Boolean).slice(0, 3);
    return { respuesta: text.slice(0, 1500) || 'Sin resultados', fuentes };
  },

  async clima({ ciudad }) {
    const name = String(ciudad || '').trim().slice(0, 80);
    if (!name) throw new Error('falta la ciudad');
    const g = await (await fetch(`https://geocoding-api.open-meteo.com/v1/search?name=${encodeURIComponent(name)}&count=1&language=es`,
      { signal: AbortSignal.timeout(8000) })).json();
    const p = g.results && g.results[0];
    if (!p) throw new Error(`no encontré la ciudad "${name}"`);
    const w = await (await fetch(
      `https://api.open-meteo.com/v1/forecast?latitude=${p.latitude}&longitude=${p.longitude}` +
      '&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m' +
      '&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&timezone=auto&forecast_days=2',
      { signal: AbortSignal.timeout(8000) })).json();
    const c = w.current, d = w.daily;
    return {
      lugar: `${p.name}${p.country ? ', ' + p.country : ''}`,
      ahora: { temperatura_c: c.temperature_2m, sensacion_c: c.apparent_temperature, humedad_pct: c.relative_humidity_2m, viento_kmh: c.wind_speed_10m, estado: WMO[c.weather_code] || 'variable' },
      hoy: { max_c: d.temperature_2m_max[0], min_c: d.temperature_2m_min[0], prob_lluvia_pct: d.precipitation_probability_max[0] },
      manana: { max_c: d.temperature_2m_max[1], min_c: d.temperature_2m_min[1], prob_lluvia_pct: d.precipitation_probability_max[1] },
    };
  },

  async temporizador({ segundos, etiqueta }) {
    const s = Math.round(Number(segundos));
    if (!Number.isFinite(s) || s < 1 || s > 86400) throw new Error('segundos debe estar entre 1 y 86400');
    if (timers.size >= 20) throw new Error('demasiados temporizadores activos');
    const id = ++timerSeq;
    const label = String(etiqueta || '').trim().slice(0, 80);
    timers.set(id, setTimeout(() => {
      timers.delete(id);
      notifyAll(label ? `Tu temporizador de ${label} terminó.` : 'Tu temporizador terminó.');
    }, s * 1000));
    return { id, suena_en_segundos: s, etiqueta: label || null, nota: 'Se pierde si el servidor se reinicia o se duerme.' };
  },
};

async function runCloudTool(name, args) {
  try { return { ok: true, data: await CLOUD_TOOLS[name](args || {}) }; }
  catch (e) { return { ok: false, error: String(e.message || e).slice(0, 200) }; }
}

// ---------- Gemini ----------
async function gemini(contents, online) {
  const r = await fetch(
    `https://generativelanguage.googleapis.com/v1beta/models/${GEMINI_MODEL}:generateContent`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-goog-api-key': GEMINI_API_KEY },
      body: JSON.stringify({
        systemInstruction: { parts: [{ text: systemPrompt(online) }] },
        contents,
        tools: TOOLS,
      }),
      signal: AbortSignal.timeout(45000),
    },
  );
  if (!r.ok) throw new Error(`Gemini ${r.status}: ${(await r.text()).slice(0, 300)}`);
  return r.json();
}

// Historial por sesión (en memoria). Se recorta siempre en un turno de usuario con texto.
const sessions = new Map();
function trimHistory(c) {
  while (c.length > 40) {
    c.shift();
    while (c.length && !(c[0].role === 'user' && c[0].parts.some((p) => p.text))) c.shift();
  }
  return c;
}

// ---------- HTTP ----------
const app = express();
app.set('trust proxy', 1);
app.disable('x-powered-by');
app.use(express.json({ limit: '32kb' }));
app.use((_, res, next) => {
  res.set({ 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY' });
  next();
});

app.get('/healthz', (_, res) => res.json({ ok: true, bridge: bridgeOnline() }));

const fails = new Map();
app.post('/api/login', (req, res) => {
  const now = Date.now();
  const f = fails.get(req.ip) || { n: 0, t: now };
  if (now - f.t > 15 * 60e3) { f.n = 0; f.t = now; }
  if (f.n >= 8) return res.status(429).json({ error: 'Demasiados intentos. Espera unos minutos.' });
  const pw = req.body && req.body.password;
  if (typeof pw !== 'string' || !safeEqual(pw, ADMIN_PASSWORD)) {
    f.n++; fails.set(req.ip, f);
    return res.status(401).json({ error: 'Contraseña incorrecta' });
  }
  fails.delete(req.ip);
  res.json({ token: jwt.sign({ sub: 'owner' }, JWT_SECRET, { expiresIn: '30d' }) });
});

function auth(req, res, next) {
  try {
    req.user = verify((req.get('authorization') || '').replace(/^Bearer /, ''));
    next();
  } catch {
    res.status(401).json({ error: 'Sesión no válida' });
  }
}


function getManaguaTime() {
  const now = new Date();

  const hora = new Intl.DateTimeFormat("es-NI", {
    timeZone: ASSISTANT_TZ,
    hour: "numeric",
    minute: "2-digit",
    hour12: true
  }).format(now);

  const fecha = new Intl.DateTimeFormat("es-NI", {
    timeZone: ASSISTANT_TZ,
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric"
  }).format(now);

  return `${ASSISTANT_TZ === 'America/Managua' ? 'En Managua, Nicaragua, son' : 'Son'} las ${hora} del ${fecha}.`;
}

function isTimeQuestion(text) {
  return /\b(?:qué|que)\s+hora\s+(?:es|son|tienes|tenemos)\b|\bhora actual\b/i.test(text);
}


async function runChat(sub, text) {
  if (isTimeQuestion(text)) return { reply: getManaguaTime(), tools: [], bridge: bridgeOnline() };
  const contents = sessions.get(sub) || [];
  const base = contents.length;
  contents.push({ role: 'user', parts: [{ text }] });
  const toolsUsed = [];
  try {
    let reply = '';
    for (let i = 0; i < 5; i++) {
      const data = await gemini(contents, bridgeOnline());
      const cand = data.candidates && data.candidates[0];
      const parts = (cand && cand.content && cand.content.parts) || [];
      if (!parts.length) {
        reply = data.promptFeedback && data.promptFeedback.blockReason
          ? 'No puedo responder a eso.' : 'No obtuve respuesta del modelo.';
        break;
      }
      contents.push(cand.content);
      const calls = parts.filter((p) => p.functionCall);
      if (!calls.length) { reply = parts.map((p) => p.text || '').join('').trim(); break; }

      const responses = await Promise.all(calls.map(async (p) => {
        const { name, args = {} } = p.functionCall;
        const r = CLOUD_TOOLS[name] ? await runCloudTool(name, args)
          : KNOWN.has(name) ? await callBridge(name, args) : { ok: false, error: 'herramienta_desconocida' };
        toolsUsed.push({ name, args, ok: !!r.ok });
        return { functionResponse: { name, response: r.ok ? { result: r.data } : { error: r.error } } };
      }));
      contents.push({ role: 'user', parts: responses });
    }
    sessions.set(sub, trimHistory(contents));
    return { reply: reply || 'No pude completar la acción.', tools: toolsUsed, bridge: bridgeOnline() };
  } catch (e) {
    contents.length = base;
    sessions.set(sub, contents);
    throw e;
  }
}

app.post('/api/chat', auth, async (req, res) => {
  const text = String((req.body && req.body.message) || '').trim().slice(0, 2000);
  if (!text) return res.status(400).json({ error: 'Mensaje vacío' });
  try {
    res.json(await runChat(req.user.sub, text));
  } catch (e) {
    console.error('chat error:', e.message);
    res.status(502).json({ error: 'El cerebro no pudo responder: ' + String(e.message).slice(0, 200) });
  }
});

// Órdenes de voz desde el PC (voice.py). Se autentica con la API_KEY y comparte historial con la web.
app.post('/api/voice', async (req, res) => {
  const k = 'v' + req.ip;
  const f = fails.get(k) || { n: 0, t: Date.now() };
  if (Date.now() - f.t > 15 * 60e3) { f.n = 0; f.t = Date.now(); }
  if (f.n >= 8) return res.status(429).json({ error: 'Demasiados intentos' });
  const key = req.get('x-api-key');
  if (typeof key !== 'string' || !safeEqual(key, API_KEY)) {
    f.n++; fails.set(k, f);
    return res.status(401).json({ error: 'No autorizado' });
  }
  const text = String((req.body && req.body.message) || '').trim().slice(0, 2000);
  if (!text) return res.status(400).json({ error: 'Mensaje vacío' });
  broadcastChat('user', text);
  try {
    const r = await runChat('owner', text);
    broadcastChat('bot', r.reply, r.tools);
    res.json(r);
  } catch (e) {
    console.error('voice error:', e.message);
    res.status(502).json({ error: 'El cerebro no pudo responder: ' + String(e.message).slice(0, 200) });
  }
});

function broadcastChat(role, text, tools = []) {
  const s = JSON.stringify({ type: 'chat', role, text, tools, source: 'voz' });
  for (const c of wssClient.clients) if (c.authed && c.readyState === 1) c.send(s);
}

// ---------- PWA: manifest, service worker e icono ----------
app.get('/manifest.webmanifest', (_, res) => res.type('application/manifest+json').json({
  name: 'Visión', short_name: 'Visión', start_url: '/', display: 'standalone',
  background_color: '#08130f', theme_color: '#08130f', lang: 'es',
  icons: [{ src: '/icon.svg', sizes: 'any', type: 'image/svg+xml', purpose: 'any maskable' }],
}));
app.get('/icon.svg', (_, res) => res.type('image/svg+xml').send(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" fill="#08130f"/>' +
  '<circle cx="256" cy="256" r="120" fill="none" stroke="#d6ae42" stroke-width="32"/><circle cx="256" cy="256" r="44" fill="#edf4ed"/></svg>'));
const SW = `const C='asistente-v1';
self.addEventListener('install',()=>self.skipWaiting());
self.addEventListener('activate',e=>e.waitUntil(clients.claim()));
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.origin!==location.origin||u.pathname.startsWith('/api'))return;
  e.respondWith(fetch(e.request).then(r=>{const c=r.clone();caches.open(C).then(x=>x.put(e.request,c));return r;}).catch(()=>caches.match(e.request)));
});`;
app.get('/sw.js', (_, res) => res.type('application/javascript').set('Cache-Control', 'no-cache').send(SW));
app.use(express.static(path.join(__dirname, 'public')));

// ---------- WebSockets: /agent (Local Bridge) y /client (PWA) ----------
const server = http.createServer(app);
const wssAgent = new WebSocketServer({ noServer: true, maxPayload: 256 * 1024 });
const wssClient = new WebSocketServer({ noServer: true, maxPayload: 16 * 1024 });

server.on('upgrade', (req, socket, head) => {
  const p = new URL(req.url, 'http://x').pathname;
  const wss = p === '/agent' ? wssAgent : p === '/client' ? wssClient : null;
  if (!wss) return socket.destroy();
  wss.handleUpgrade(req, socket, head, (ws) => wss.emit('connection', ws, req));
});

const statusMsg = () => JSON.stringify({
  type: 'status', bridge: bridgeOnline(), node: bridge.info, since: bridge.since, stats: bridge.stats,
});
function broadcast() {
  const s = statusMsg();
  for (const c of wssClient.clients) if (c.authed && c.readyState === 1) c.send(s);
}

wssAgent.on('connection', (ws) => {
  ws.isAlive = true; ws.authed = false;
  ws.on('pong', () => { ws.isAlive = true; });
  const timer = setTimeout(() => { if (!ws.authed) ws.close(4001, 'auth timeout'); }, 5000);

  ws.on('message', (raw) => {
    let m; try { m = JSON.parse(raw); } catch { return; }
    if (!ws.authed) {
      if (m.type === 'hello' && typeof m.key === 'string' && safeEqual(m.key, API_KEY)) {
        ws.authed = true; clearTimeout(timer);
        if (bridge.ws && bridge.ws !== ws) bridge.ws.close(4000, 'replaced');
        bridge.ws = ws; bridge.since = Date.now(); bridge.stats = null;
        bridge.info = { name: String(m.name || 'nodo').slice(0, 60), os: String(m.os || '').slice(0, 60) };
        ws.send(JSON.stringify({ type: 'welcome' }));
        broadcast();
      } else {
        ws.close(4003, 'unauthorized');
      }
      return;
    }
    if (m.type === 'result' && bridge.pending.has(m.id)) {
      bridge.pending.get(m.id)(m); bridge.pending.delete(m.id);
    } else if (m.type === 'stats' && m.stats && typeof m.stats === 'object') {
      bridge.stats = { cpu: Number(m.stats.cpu) || 0, ram: Number(m.stats.ram) || 0 };
      broadcast();
    }
  });

  ws.on('close', () => {
    clearTimeout(timer);
    if (bridge.ws === ws) {
      bridge.ws = null; bridge.info = null; bridge.stats = null; bridge.since = null;
      failPending('puente_local_desconectado');
      broadcast();
    }
  });
});

wssClient.on('connection', (ws) => {
  ws.isAlive = true; ws.authed = false;
  ws.on('pong', () => { ws.isAlive = true; });
  const timer = setTimeout(() => { if (!ws.authed) ws.close(4001, 'auth timeout'); }, 5000);
  ws.on('message', (raw) => {
    let m; try { m = JSON.parse(raw); } catch { return; }
    if (ws.authed || m.type !== 'auth') return;
    try { verify(m.token); ws.authed = true; clearTimeout(timer); ws.send(statusMsg()); }
    catch { ws.send(JSON.stringify({ type: 'auth_error' })); ws.close(4003, 'unauthorized'); }
  });
  ws.on('close', () => clearTimeout(timer));
});



// Latido: elimina conexiones muertas (el agente se reconecta solo).
setInterval(() => {
  for (const wss of [wssAgent, wssClient]) {
    wss.clients.forEach((ws) => {
      if (!ws.isAlive) return ws.terminate();
      ws.isAlive = false; ws.ping();
    });
  }
}, 25000);

server.listen(PORT, '0.0.0.0', () => console.log(`Cloud Brain escuchando en :${PORT} (modelo ${GEMINI_MODEL})`));
