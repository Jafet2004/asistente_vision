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

const systemPrompt = (online) =>
  `Eres un asistente doméstico por voz. Responde en ${ASSISTANT_LANG}, breve y natural (máximo 3 frases), sin markdown ni listas, porque tus respuestas se leen en voz alta. ` +
  `Usa las herramientas cuando el usuario pida algo sobre la red local, la TV o el ordenador. ` +
  `Antes de apagar o suspender el ordenador pide confirmación explícita. Si una herramienta devuelve un error, explícalo con claridad. ` +
  (online
    ? 'El puente local está CONECTADO.'
    : 'El puente local está DESCONECTADO: ahora mismo no puedes controlar dispositivos ni el ordenador. Si el usuario lo pide, dile que el puente local no está disponible y que revise que el agente esté en marcha y con internet. Para cualquier otra consulta responde con normalidad.');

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
        generationConfig: { temperature: 0.4 },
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
    timeZone: "America/Managua",
    hour: "numeric",
    minute: "2-digit",
    hour12: true
  }).format(now);

  const fecha = new Intl.DateTimeFormat("es-NI", {
    timeZone: "America/Managua",
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric"
  }).format(now);

  return `En Managua, Nicaragua, son las ${hora} del ${fecha}.`;
}

function isTimeQuestion(text) {
  return /\b(?:qué|que)\s+hora\s+(?:es|son|tienes|tenemos)\b|\bhora actual\b/i.test(text);
}


async function runChat(sub, text) {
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
        const r = KNOWN.has(name) ? await callBridge(name, args) : { ok: false, error: 'herramienta_desconocida' };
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
    res.status(502).json({ error: 'El cerebro en la nube no pudo responder. Inténtalo de nuevo.' });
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
    res.status(502).json({ error: 'El cerebro en la nube no pudo responder.' });
  }
});

function broadcastChat(role, text, tools = []) {
  const s = JSON.stringify({ type: 'chat', role, text, tools, source: 'voz' });
  for (const c of wssClient.clients) if (c.authed && c.readyState === 1) c.send(s);
}

// ---------- PWA: manifest, service worker e icono ----------
app.get('/manifest.webmanifest', (_, res) => res.type('application/manifest+json').json({
  name: 'Asistente de casa', short_name: 'Asistente', start_url: '/', display: 'standalone',
  background_color: '#e6ecee', theme_color: '#12303b', lang: 'es',
  icons: [{ src: '/icon.svg', sizes: 'any', type: 'image/svg+xml', purpose: 'any maskable' }],
}));
app.get('/icon.svg', (_, res) => res.type('image/svg+xml').send(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" fill="#12303b"/>' +
  '<circle cx="256" cy="256" r="120" fill="none" stroke="#e8912d" stroke-width="32"/><circle cx="256" cy="256" r="44" fill="#e6ecee"/></svg>'));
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
