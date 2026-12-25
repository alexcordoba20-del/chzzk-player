// Traducción en vivo de lo que dice el streamer.
//
// ffmpeg saca, además del vídeo, una copia del audio en PCM (ver pipeFfmpeg).
// Ese audio llega ANTES de que se reproduzca, porque el <video> lleva varios
// segundos de colchón: de ahí sale el tiempo para transcribir y traducir sin
// que el subtítulo llegue tarde. El trabajo pesado lo hace traductor.py en la GPU.

const { app } = require("electron");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");
const instalador = require("./instalador");

const BYTES_SEG = 16000 * 2;
const MAX_GUARDADO = 600 * BYTES_SEG;   // 10 min; de sobra para el colchón del <video>

let avisar = () => {};
let proceso = null;
let grifo = null;        // audio del stream que se está viendo
let activo = false;
let voz = null;          // "alvaro", "dave"… o null si no se lee en alto

// También mientras se instala: así, al terminar, el directo abierto ya tiene audio.
const disponible = () => instalador.estado().visible;

function enviar(msg) {
  if (proceso && proceso.stdin.writable) proceso.stdin.write(JSON.stringify(msg) + "\n");
}

function enviarAudio(g, pcm) {
  enviar({ flujo: g.id, pcm: pcm.toString("base64") });
}

// Registra el audio de un ffmpeg nuevo. Se guarda aunque la traducción esté
// apagada, para que al encenderla ya haya texto de lo que está por sonar.
function conectar(id, idioma, flujo) {
  const g = { id, idioma, trozos: [], bytes: 0, inicio: 0 };
  grifo = g;
  if (activo) enviar({ flujo: id, idioma, t0: 0 });
  flujo.on("error", () => { /* ffmpeg terminó */ });
  // Hay que leerlo siempre: si esta tubería se llena, ffmpeg se para entero.
  flujo.on("data", (pcm) => {
    if (grifo !== g) return;
    g.trozos.push(pcm);
    g.bytes += pcm.length;
    while (g.bytes > MAX_GUARDADO) {
      const viejo = g.trozos.shift();
      g.bytes -= viejo.length;
      g.inicio += viejo.length;
    }
    if (activo) enviarAudio(g, pcm);
  });
}

function activar(segundo) {
  const { listo, instalando } = instalador.estado();
  if (!listo) {
    void instalador.instalar();
    throw new Error(instalando
      ? `El traductor se está instalando: ${instalando.texto}${instalando.pct == null ? "" : ` (${instalando.pct} %)`}`
      : "Instalando el traductor; avisaré cuando esté listo.");
  }
  activo = true;
  if (!proceso) lanzar();
  if (!grifo) return;

  // Lo ya reproducido no interesa: se manda desde el segundo actual.
  const desde = Math.max(grifo.inicio, Math.floor(Number(segundo) || 0) * BYTES_SEG);
  enviar({ flujo: grifo.id, idioma: grifo.idioma, t0: desde / BYTES_SEG });
  let pos = grifo.inicio;
  for (const t of grifo.trozos) {
    if (pos + t.length > desde) enviarAudio(grifo, t.subarray(Math.max(0, desde - pos)));
    pos += t.length;
  }
}

const SIN_RESPUESTA = 180000;   // ms callado durante la carga = colgado

function lanzar(cpu = false) {
  const { registrar } = instalador;
  const guion = instalador.sacarGuion(app.getPath("userData"));
  registrar("arranca", app.getVersion(), path.basename(__dirname), cpu ? "(solo CPU)" : "");

  const { python, env, ollama } = instalador.entorno();
  const p = spawn(python, ["-u", guion], {
    windowsHide: true,
    stdio: ["pipe", "pipe", "pipe"],
    env: { ...process.env, ...env, PYTHONUTF8: "1", VIGIA_CPU: cpu ? "1" : "", HF_HUB_DISABLE_SYMLINKS_WARNING: "1" }
  });
  proceso = p;
  enviar({ voz });
  // Que nunca le quite CPU al juego ni al vídeo.
  try { os.setPriority(p.pid, os.constants.priority.PRIORITY_BELOW_NORMAL); } catch { /* ya murió */ }
  // traductor.py espera a que responda; arranca a la vez que carga Whisper.
  if (ollama) instalador.arrancarOllama().catch((err) => registrar(err));

  // Una gráfica no compatible puede matar el proceso o dejarlo colgado al cargar:
  // en ambos casos se prueba una vez más con el reconocimiento en la CPU.
  let cargado = false;
  let etapa = "";
  let explicado = false;   // traductor.py ya contó el error
  let reloj = null;
  const vigilar = () => {
    clearTimeout(reloj);
    if (cargado) return;
    reloj = setTimeout(() => {
      registrar("colgado en:", etapa);
      p.kill();
    }, SIN_RESPUESTA);
  };
  vigilar();

  let cola = "";
  p.stdout.setEncoding("utf8");
  p.stdout.on("data", (texto) => {
    if (proceso !== p) return;
    const lineas = (cola + texto).split("\n");
    cola = lineas.pop();
    for (const l of lineas) {
      let m;
      try { m = JSON.parse(l); } catch { registrar("python:", l); continue; }
      if (m.estado) {
        registrar(m.estado, m.texto);
        etapa = m.texto;
        if (m.estado === "error") explicado = true;
        if (m.estado === "listo") cargado = true;
        vigilar();
      }
      avisar(m);
    }
  });
  p.stderr.setEncoding("utf8");
  p.stderr.on("data", (t) => registrar("python:", t));
  p.stdin.on("error", () => { /* murió: lo cuenta 'close' */ });

  const fin = (motivo) => {
    clearTimeout(reloj);
    if (proceso !== p) return;
    proceso = null;
    registrar("cerrado:", motivo, "en:", etapa);
    if (!cargado && !cpu && /voz/.test(etapa)) {
      avisar({ estado: "cargando", texto: "La gráfica no responde: pruebo con el procesador…" });
      return lanzar(true);
    }
    activo = false;
    if (!explicado) avisar({ estado: "parado", texto: "El traductor se ha cerrado. Pulsa «Ver fallo» para ver el motivo." });
  };
  p.on("error", (err) => fin(err.message));
  p.on("close", (code) => {
    fin("código " + code);
    if (ollama && !proceso) instalador.pararOllama();
  });
}

// Cerrar su stdin basta: traductor.py libera la VRAM y termina.
function desactivar() {
  activo = false;
  const p = proceso;
  proceso = null;
  if (p) p.stdin.end();
}

function ponerVoz(nombre) {
  voz = /^[a-z]{3,12}$/.test(nombre || "") ? nombre : null;
  enviar({ voz });
}

module.exports = {
  ponerVoz,
  disponible, conectar, activar, desactivar,
  alAvisar: (fn) => { avisar = fn; }
};
