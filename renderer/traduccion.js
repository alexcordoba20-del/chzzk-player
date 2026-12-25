// Subtítulos y voz en español de lo que dice el streamer.
//
// Los subtítulos van en una pista de texto nativa del <video>: así se ven
// también a pantalla completa, donde nada que esté fuera del vídeo se pinta.

const T = {
  activo: false,
  listo: false,
  voz: localStorage.getItem("trad-voz") === "1",
  video: null,
  pista: null,
  flujo: "",
  botones: null,
  instalando: null,       // { texto, pct } mientras se instala en segundo plano
  avisar: () => {}
};

const BAJADO = 0.25;          // volumen del directo mientras habla la voz
const TARDE_MAX = 12;         // retraso (s) a partir del cual se salta al presente
let ultimoSalto = 0;

const flujoDe = (video) => {
  const m = /[?&]_r=(\d+)/.exec(video.currentSrc || video.src || "");
  return m ? m[1] : "";
};

export function iniciarTraduccion(avisar) {
  T.avisar = avisar;
  if (PLATFORM.alTraducir) PLATFORM.alTraducir(recibir);
}

function recibir(m) {
  if (m.estado === "instalando") {
    T.instalando = m;
    return pintar();
  }
  if (/^instala/.test(m.estado || "")) {      // empieza, instalado o error
    if (m.estado !== "instalacion-empieza") T.instalando = null;
    pintar();
    return T.avisar(m.texto);
  }
  if (m.estado) {
    if (m.estado === "parado" || m.estado === "error") {
      T.activo = false;
      limpiar();
    }
    // Un "aviso" (una frase perdida) no cambia nada ni merece molestar.
    if (m.estado === "aviso") return console.warn(m.texto);
    T.listo = m.estado === "listo";
    // Lo que se dijo mientras cargaban los modelos ya ha pasado.
    if (T.listo && T.activo && T.video) PLATFORM.traducir(T.video.currentTime || 0).catch(() => {});
    pintar(m.estado === "cargando");
    return T.avisar(m.texto);
  }
  const v = T.video;
  if (!T.activo || !v || !document.body.contains(v) || String(m.flujo) !== flujoDe(v)) return;

  // Chromium desactiva la pista por su cuenta al cargar otra fuente (reconexión,
  // salto en un VOD), y con ella desactivada `cues` es null.
  T.pista.mode = "showing";
  const ahora = v.currentTime;
  const retraso = ahora - m.fin;
  if (retraso > TARDE_MAX) {
    if (Date.now() - ultimoSalto > 20000) {
      ultimoSalto = Date.now();
      T.avisar("La GPU no da abasto: salto a lo que suena ahora");
      PLATFORM.traducir(ahora).catch(() => {});
    }
    return;
  }

  // Si la frase llega con su momento ya empezado, sale en cuanto llega.
  const ini = Math.max(m.ini, ahora + 0.05);
  const fin = Math.max(m.fin + 0.8, ini + Math.max(1.5, m.texto.length / 17));
  const previas = T.pista.cues;
  const anterior = previas.length ? previas[previas.length - 1] : null;
  if (anterior && anterior.endTime > ini) anterior.endTime = Math.max(anterior.startTime + 0.1, ini);

  const cue = new VTTCue(ini, fin, m.texto);
  cue.line = -3;
  cue.addEventListener("enter", () => decir(v, m.texto));
  T.pista.addCue(cue);
}

function limpiar() {
  speechSynthesis.cancel();
  if (!T.pista) return;
  if (T.pista.mode === "disabled") T.pista.mode = "hidden";   // si no, no deja ver ni borrar
  for (const c of [...(T.pista.cues || [])]) T.pista.removeCue(c);
}

// ----------------------------------------------------------------- voz

function decir(video, texto) {
  if (!T.voz || !T.activo || video.paused) return;
  // Más vale perder una frase que ir comentando la jugada anterior.
  if (speechSynthesis.pending) speechSynthesis.cancel();
  const voces = speechSynthesis.getVoices();
  const frase = new SpeechSynthesisUtterance(texto);
  frase.voice = voces.find((v) => v.lang === "es-ES") || voces.find((v) => v.lang.startsWith("es")) || null;
  frase.lang = "es-ES";
  frase.rate = 1.2;
  frase.onstart = () => bajar(video);
  frase.onend = frase.onerror = () => { if (!speechSynthesis.pending) subir(video); };
  speechSynthesis.speak(frase);
}

function bajar(video) {
  if (video.dataset.volumen) return;
  video.dataset.volumen = String(video.volume);
  video.volume = video.volume * BAJADO;
}

function subir(video) {
  if (!video.dataset.volumen) return;
  const antes = Number(video.dataset.volumen);
  delete video.dataset.volumen;
  // Si el usuario movió el volumen mientras hablaba la voz, manda el suyo.
  if (Math.abs(video.volume - antes * BAJADO) < 0.01) video.volume = antes;
}

// El volumen bajado por la voz no es el que ha elegido el usuario.
export const volumenElegido = (video) =>
  video.dataset.volumen && Math.abs(video.volume - Number(video.dataset.volumen) * BAJADO) < 0.01
    ? Number(video.dataset.volumen) : video.volume;

// ------------------------------------------------------------- botones

function pintar(cargando = false) {
  if (!T.botones) return;
  const { sub, voz } = T.botones;
  sub.classList.toggle("on", T.activo);
  sub.classList.toggle("cargando", cargando);
  sub.setAttribute("aria-pressed", String(T.activo));
  const inst = T.instalando;
  sub.textContent = cargando ? "Cargando…"
    : inst ? "Instalando…" + (inst.pct == null ? "" : ` ${inst.pct} %`)
    : "Traducir";
  sub.title = inst ? inst.texto : "Subtítulos en español de lo que dice (c)";
  voz.hidden = !T.activo;
  voz.classList.toggle("on", T.voz);
  voz.setAttribute("aria-pressed", String(T.voz));
}

export async function alternarTraduccion() {
  if (!T.video) return;
  if (T.activo) {
    T.activo = T.listo = false;
    limpiar();
    pintar();
    await PLATFORM.dejarDeTraducir();
    return T.avisar("Traducción desactivada");
  }
  T.activo = true;
  T.pista.mode = "showing";
  pintar(true);
  try {
    await PLATFORM.traducir(T.video.currentTime || 0);
  } catch (err) {
    T.activo = false;
    pintar();
    T.avisar(String(err.message || err).replace(/^Error invoking remote method '[^']+': Error: /, ""));
  }
}

function alternarVoz() {
  T.voz = !T.voz;
  localStorage.setItem("trad-voz", T.voz ? "1" : "0");
  if (!T.voz) { speechSynthesis.cancel(); subir(T.video); }
  pintar();
}

// Prepara el <video> y añade los botones a su barra.
export async function montarTraduccion(video, bar, antesDe) {
  if (!PLATFORM.traduccionDisponible) return;
  const estado = await PLATFORM.traduccionDisponible();
  if (!estado.visible) return;
  T.instalando = estado.instalando;
  if (!document.body.contains(video)) return;

  if (T.video !== video) {
    speechSynthesis.cancel();
    T.video = video;
    T.pista = video.addTextTrack("subtitles", "Español (traducción)", "es");
    T.pista.mode = "showing";
    // Reconexión, otra calidad o un salto en un VOD: el reloj vuelve a cero.
    video.addEventListener("loadstart", () => { if (T.video === video) limpiar(); });
    video.addEventListener("seeking", () => speechSynthesis.cancel());
    video.addEventListener("pause", () => speechSynthesis.cancel());
  }

  const boton = (texto, titulo, fn) => {
    const b = document.createElement("button");
    b.className = "btn trad";
    b.type = "button";
    b.textContent = texto;
    b.title = titulo;
    b.addEventListener("click", fn);
    return b;
  };
  T.botones = {
    sub: boton("Traducir", "Subtítulos en español de lo que dice (c)", () => void alternarTraduccion()),
    voz: boton("Voz", "Leer la traducción en voz alta", alternarVoz)
  };
  bar.insertBefore(T.botones.sub, antesDe && antesDe.parentNode === bar ? antesDe : null);
  T.botones.sub.after(T.botones.voz);
  pintar(T.activo && !T.listo);
}
