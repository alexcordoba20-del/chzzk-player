// Subtítulos y voz en español de lo que dice el streamer.
//
// Los subtítulos van en una pista de texto nativa del <video>: así se ven
// también a pantalla completa, donde nada que esté fuera del vídeo se pinta.

const T = {
  activo: false,
  listo: false,
  voz: localStorage.getItem("trad-voz") === "1",
  texto: localStorage.getItem("trad-texto") !== "0",   // ¿se ven los subtítulos?
  cual: localStorage.getItem("trad-voz-cual"),
  frases: new Map(),      // nº de frase -> { visto, audio, tipo }
  sonando: null,
  video: null,
  pista: null,
  flujo: "",
  botones: null,
  desde: 0,               // cuándo empezó a cargar
  fallo: false,
  instalando: null,       // { texto, pct } mientras se instala en segundo plano
  avisar: () => {}
};

// Todas de España. Las de internet son de Microsoft: suenan más humanas, pero
// reciben el texto traducido. Si no hay conexión, traductor.py usa una local.
const VOCES = {
  "Por internet (más humanas)": { alvaro: "Álvaro", elvira: "Elvira", ximena: "Ximena" },
  "En este PC (sin internet)": { dave: "David", hombre: "Hombre", mujer: "Mujer" }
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
  if (m.nota) return T.avisar(m.nota);
  if (m.estado) {
    if (m.estado === "parado" || m.estado === "error") {
      T.activo = false;
      T.fallo = true;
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

  if (m.audio) {
    const f = T.frases.get(m.frase);
    if (!f) return;
    f.audio = m.audio;
    f.tipo = m.tipo;
    // Llegó con el subtítulo ya en pantalla: aún vale si acaba de salir.
    if (f.visto && Date.now() - f.visto < 2500) decir(v, m.frase);
    return;
  }
  // Chromium desactiva la pista por su cuenta al cargar otra fuente (reconexión,
  // salto en un VOD), y con ella desactivada `cues` es null.
  mostrarPista();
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
  T.frases.set(m.frase, { visto: 0, audio: null });
  cue.addEventListener("enter", () => {
    const f = T.frases.get(m.frase);
    if (!f) return;
    f.visto = Date.now();
    if (f.audio) decir(v, m.frase);
  });
  T.pista.addCue(cue);
}

function limpiar() {
  callar();
  T.frases.clear();
  if (!T.pista) return;
  if (T.pista.mode === "disabled") T.pista.mode = "hidden";   // si no, no deja ver ni borrar
  for (const c of [...(T.pista.cues || [])]) T.pista.removeCue(c);
}

// ----------------------------------------------------------------- voz

// El audio lo genera traductor.py y llega antes que su subtítulo.
let siguiente = null;

function decir(video, n) {
  if (!T.voz || !T.activo || video.paused) return;
  // Más vale perder una frase que ir comentando la jugada anterior: en espera
  // solo se guarda la última.
  if (T.sonando) { siguiente = n; return; }
  const f = T.frases.get(n);
  T.frases.delete(n);
  if (!f || !f.audio) return;
  const url = URL.createObjectURL(new Blob([Uint8Array.from(atob(f.audio), (c) => c.charCodeAt(0))], { type: f.tipo }));
  const audio = new Audio(url);
  T.sonando = audio;
  bajar(video);
  audio.onended = audio.onerror = () => {
    URL.revokeObjectURL(url);
    if (T.sonando !== audio) return;
    T.sonando = null;
    const s = siguiente;
    siguiente = null;
    if (s != null) decir(video, s);
    if (!T.sonando) subir(video);
  };
  audio.play().catch(() => audio.onerror());
}

function callar() {
  siguiente = null;
  if (T.sonando) { const a = T.sonando; T.sonando = null; a.pause(); }
  if (T.video) subir(T.video);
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

let reloj = null;

function pintar(cargando = false) {
  clearInterval(reloj);
  if (cargando) {
    if (!T.desde) T.desde = Date.now();
    reloj = setInterval(() => {
      const seg = Math.round((Date.now() - T.desde) / 1000);
      if (T.botones && seg >= 5) T.botones.sub.textContent = `Cargando… ${seg} s`;
    }, 1000);
  } else {
    T.desde = 0;
  }
  if (!T.botones) return;
  const { sub, texto, voz, cual } = T.botones;
  sub.classList.toggle("on", T.activo);
  sub.classList.toggle("cargando", cargando);
  sub.setAttribute("aria-pressed", String(T.activo));
  const inst = T.instalando;
  sub.textContent = cargando ? "Cargando…"
    : inst ? "Instalando…" + (inst.pct == null ? "" : ` ${inst.pct} %`)
    : "Traducir";
  sub.title = inst ? inst.texto : "Traducir al español lo que dice (c)";
  T.botones.fallo.hidden = !T.fallo || T.activo;
  texto.hidden = !T.activo;
  texto.classList.toggle("on", T.texto);
  texto.setAttribute("aria-pressed", String(T.texto));
  voz.hidden = !T.activo;
  cual.hidden = !T.activo || !T.voz;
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
  T.fallo = false;
  mostrarPista();
  pintar(true);
  try {
    await PLATFORM.traducir(T.video.currentTime || 0);
  } catch (err) {
    T.activo = false;
    pintar();
    T.avisar(String(err.message || err).replace(/^Error invoking remote method '[^']+': Error: /, ""));
  }
}

const mandarVoz = () => PLATFORM.vozTraduccion(T.voz ? T.cual : null);

// "hidden" no los pinta, pero sigue avisando de cada frase: la voz lo necesita.
function mostrarPista() {
  T.pista.mode = T.texto ? "showing" : "hidden";
}

// Subtítulos y voz van por separado, pero sin ninguno de los dos no habría
// traducción que ver ni oír: al quitar el último se enciende el otro.
function elegir(texto, voz) {
  T.texto = texto;
  T.voz = voz;
  localStorage.setItem("trad-texto", texto ? "1" : "0");
  localStorage.setItem("trad-voz", voz ? "1" : "0");
  mostrarPista();
  if (!voz) callar();
  mandarVoz();
  pintar(T.activo && !T.listo);
}
const alternarTexto = () => elegir(!T.texto, T.voz || T.texto);
const alternarVoz = () => elegir(T.texto || T.voz, !T.voz);

// Prepara el <video> y añade los botones a su barra.
export async function montarTraduccion(video, bar, antesDe) {
  if (!PLATFORM.traduccionDisponible) return;
  const estado = await PLATFORM.traduccionDisponible();
  if (!estado.visible) return;
  T.instalando = estado.instalando;
  if (!document.body.contains(video)) return;

  if (T.video !== video) {
    callar();
    T.video = video;
    T.pista = video.addTextTrack("subtitles", "Español (traducción)", "es");
    mostrarPista();
    // Reconexión, otra calidad o un salto en un VOD: el reloj vuelve a cero.
    video.addEventListener("loadstart", () => { if (T.video === video) limpiar(); });
    video.addEventListener("seeking", callar);
    video.addEventListener("pause", callar);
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
    sub: boton("Traducir", "Traducir al español lo que dice (c)", () => void alternarTraduccion()),
    texto: boton("Subtítulos", "Ver la traducción escrita; quítalo para dejar solo la voz", alternarTexto),
    voz: boton("Voz", "Leer la traducción en voz alta", alternarVoz),
    fallo: boton("Ver fallo", "Abrir la carpeta con el registro (traductor.log)", () => PLATFORM.verRegistro())
  };
  bar.insertBefore(T.botones.sub, antesDe && antesDe.parentNode === bar ? antesDe : null);
  const cual = document.createElement("select");
  cual.className = "select";
  cual.title = "Voz que lee la traducción";
  cual.setAttribute("aria-label", cual.title);
  for (const [grupo, voces] of Object.entries(VOCES)) {
    const g = document.createElement("optgroup");
    g.label = grupo;
    for (const [id, nombre] of Object.entries(voces)) g.append(new Option(nombre, id));
    cual.append(g);
  }
  if (!Object.values(VOCES).some((v) => T.cual in v)) T.cual = "alvaro";
  cual.value = T.cual;
  cual.addEventListener("change", () => {
    T.cual = cual.value;
    localStorage.setItem("trad-voz-cual", T.cual);
    mandarVoz();
  });
  T.botones.cual = cual;
  T.botones.sub.after(T.botones.fallo, T.botones.texto, T.botones.voz, cual);
  mandarVoz();
  pintar(T.activo && !T.listo);
}
