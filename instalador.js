// Instala por su cuenta lo que necesita la traducción en vivo en los PCs que no
// lo tienen: Python, Whisper, Ollama y un modelo a la medida de la gráfica.
//
// Todo va a %LOCALAPPDATA%\Vigia\traductor, sin permisos de administrador y sin
// tocar nada del sistema: borrar esa carpeta lo desinstala. Si se corta (se
// cierra la app, se cae la red), la próxima vez sigue por donde iba.

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const https = require("node:https");
const crypto = require("node:crypto");
const { spawn, execFile, spawnSync } = require("node:child_process");

// Entorno hecho a mano en el PC de Alex: si está, se usa ese y no se instala nada.
const PYTHON_PROPIO = process.env.VIGIA_PYTHON ||
  path.join(os.homedir(), "Herramientas", "WhisperX", "venv", "Scripts", "python.exe");

const DIR = process.env.VIGIA_DATOS ||
  path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local"), "Vigia", "traductor");
const PYTHON = path.join(DIR, "venv", "Scripts", "python.exe");
const OLLAMA = path.join(DIR, "ollama", "ollama.exe");
const LISTO = path.join(DIR, "listo.json");
const CERROJO = path.join(DIR, "instalando.lock");
// Puerto propio, para no mezclarse con un Ollama que ya tenga el usuario.
const PUERTO = 11439;
const URL_OLLAMA = `http://127.0.0.1:${PUERTO}`;

// Versiones fijas y con su huella: se instala exactamente lo que se probó.
// Al cambiar algo de aquí, subir ENTORNO para que los PCs ya instalados se pongan al día.
const ENTORNO = 5;
const VENV = 4;           // subir solo si cambia PAQUETES
const UV = {
  url: "https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-pc-windows-msvc.zip",
  sha: "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f"
};
const OLLAMA_ZIP = {
  url: "https://github.com/ollama/ollama/releases/download/v0.40.26/ollama-windows-amd64.zip",
  sha: "29af00634c3e9122d0c48bc4973b96b5a1fd62ce359b0a25043c36c522bfc891"
};
// cuDNN 9.9 y cuBLAS 12.8 a propósito: las siguientes ya no valen para las GTX 10,
// y las anteriores no valen para las RTX 50.
const PAQUETES = ["faster-whisper==1.2.1", "ctranslate2==4.9.0", "nvidia-cublas-cu12==12.8.4.1", "nvidia-cudnn-cu12==9.9.0.52",
  "edge-tts==7.4.2", "piper-tts==1.9.2", "soundfile", "msvc-runtime==14.51.36231"];
const WHISPER = "https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo/resolve/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf/";
const WHISPER_SHA = "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da";

// Voces locales de España, como (carpeta/archivo, nombre nuestro, huella).
const PIPER = "https://huggingface.co/rhasspy/piper-voices/resolve/6f75de497640247e030d7607ac2a5fe335b6f8e9/es/es_ES/";
const VOCES = [
  ["davefx/medium/es_ES-davefx-medium.onnx", "davefx.onnx", "d2c9224e122321aac3c33343957fff4d0f465226cb74c66b0f520ca3f8c0dd07"],
  ["sharvard/medium/es_ES-sharvard-medium.onnx", "sharvard.onnx", "234dc4cf0fdb53ccb76b9b2c4d7ef1330364762674c1b78c1b62d8608c528a54"]
];

// Aquí siempre el modelo ligero (1,8 GB en uso; con Whisper, unos 3,4). El de 7B
// es solo para el PC de Alex, que usa su propio entorno (PYTHON_PROPIO).
const MODELO = "hf.co/tencent/Hy-MT3-1.8B-GGUF:Q4_K_M";
const VRAM_MIN = 3800;    // MiB
// Los que instalaron versiones anteriores: se borran al actualizar.
const RETIRADOS = ["gemma4:12b", "gemma4:e4b", "gemma4:e2b", "hf.co/tencent/Hy-MT3-7B-GGUF:Q4_K_M"];
const DRIVER_MIN = 550;
const GB_LIBRES = 12;     // ocupa unos 8; el resto es margen y los zips sin borrar

// Registro para saber qué pasó en un PC que no tenemos delante.
const REGISTRO = path.join(path.dirname(DIR), "traductor.log");
function registrar(...partes) {
  const linea = partes.map((x) => (x instanceof Error ? x.stack : String(x))).join(" ").trim();
  if (!linea) return;
  console.log("traductor:", linea);
  try {
    fs.mkdirSync(path.dirname(REGISTRO), { recursive: true });
    if (fs.existsSync(REGISTRO) && fs.statSync(REGISTRO).size > 1e6) fs.renameSync(REGISTRO, REGISTRO + ".viejo");
    fs.appendFileSync(REGISTRO, `${new Date().toISOString()} ${linea}\n`);
  } catch { /* sin registro, pero que siga */ }
}

let avisar = () => {};
let grafica = false;      // ¿vale la gráfica de este PC?
let motivo = "";
let enCurso = false;
let ultimo = null;        // último aviso de progreso, para quien llegue a mitad
let hijo = null;
let servidor = null;

const propio = () => fs.existsSync(PYTHON_PROPIO);

function leerListo() {
  try {
    const l = JSON.parse(fs.readFileSync(LISTO, "utf8"));
    return l.entorno === ENTORNO && fs.existsSync(PYTHON) && fs.existsSync(OLLAMA) ? l : null;
  } catch { return null; }
}

// Lo que traductor.js necesita para arrancar, o null si aún no está.
function entorno() {
  if (propio()) return { python: PYTHON_PROPIO, env: {} };
  const l = leerListo();
  return l ? { python: PYTHON, env: { VIGIA_OLLAMA: URL_OLLAMA, VIGIA_MODELO: MODELO, VIGIA_MODELO_LIGERO: MODELO }, ollama: true } : null;
}

const estado = () => ({
  visible: !!entorno() || grafica,
  listo: !!entorno(),
  instalando: enCurso ? ultimo : null
});

function mirarGrafica() {
  return new Promise((resolve) => {
    execFile("nvidia-smi", ["--query-gpu=memory.total,driver_version,name", "--format=csv,noheader,nounits"],
      { windowsHide: true, timeout: 15000 }, (err, salida) => {
        if (err) { motivo = "Hace falta una gráfica NVIDIA para traducir."; return resolve(false); }
        registrar("gráfica:", salida.trim());
        const tarjetas = salida.trim().split(/\r?\n/).map((l) => l.split(",").map((x) => parseFloat(x)));
        const [mib, driver] = tarjetas.sort((a, b) => b[0] - a[0])[0];
        const memoria = Number(process.env.VIGIA_VRAM) || mib;
        if (!(memoria >= VRAM_MIN)) { motivo = "La gráfica no tiene memoria suficiente para traducir."; return resolve(false); }
        if (driver < DRIVER_MIN) {
          motivo = `Actualiza el driver de NVIDIA (tienes el ${driver}) para poder traducir.`;
          return resolve(false);
        }
        resolve(true);
      });
  });
}

function progreso(texto, pct = null) {
  if (!ultimo || ultimo.texto !== texto) registrar("instalando:", texto);
  ultimo = { estado: "instalando", texto, pct };
  avisar(ultimo);
}

// ------------------------------------------------------------- descargas

function huella(archivo) {
  return new Promise((resolve, reject) => {
    const h = crypto.createHash("sha256");
    fs.createReadStream(archivo).on("data", (d) => h.update(d)).on("error", reject)
      .on("end", () => resolve(h.digest("hex")));
  });
}

function pedir(url, cabeceras, saltos = 6) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { headers: { "User-Agent": "vigia-instalador", ...cabeceras }, timeout: 60000 }, (res) => {
      if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location && saltos > 0) {
        res.resume();
        return resolve(pedir(new URL(res.headers.location, url).toString(), cabeceras, saltos - 1));
      }
      resolve(res);
    });
    req.on("timeout", () => req.destroy(new Error("tiempo agotado")));
    req.on("error", reject);
  });
}

async function trozo(url, parcial, texto) {
  const tengo = fs.existsSync(parcial) ? fs.statSync(parcial).size : 0;
  const res = await pedir(url, tengo ? { Range: `bytes=${tengo}-` } : {});
  if (res.statusCode === 416) { res.resume(); return; }          // ya estaba entero
  if (res.statusCode !== 200 && res.statusCode !== 206) { res.resume(); throw new Error(`HTTP ${res.statusCode}`); }
  const sigue = res.statusCode === 206;
  let van = sigue ? tengo : 0;
  const total = van + Number(res.headers["content-length"] || 0);
  let antes = -1;
  await new Promise((resolve, reject) => {
    const salida = fs.createWriteStream(parcial, { flags: sigue ? "a" : "w" });
    res.on("data", (d) => {
      van += d.length;
      const pct = total ? Math.floor((van / total) * 100) : 0;
      if (pct !== antes) { antes = pct; progreso(texto, pct); }
    });
    res.on("error", reject);
    res.on("aborted", () => reject(new Error("conexión cortada")));
    salida.on("error", reject);
    salida.on("finish", resolve);
    res.pipe(salida);
  });
  if (total && van < total) throw new Error("descarga incompleta");
}

async function descargar(url, destino, sha, texto) {
  if (fs.existsSync(destino)) return;
  fs.mkdirSync(path.dirname(destino), { recursive: true });
  const parcial = destino + ".part";
  for (let intento = 1; ; intento++) {
    try { await trozo(url, parcial, texto); break; }
    catch (err) {
      if (intento >= 5) throw err;
      await new Promise((r) => setTimeout(r, 3000 * intento));
    }
  }
  if (sha && (await huella(parcial)) !== sha) {
    fs.rmSync(parcial, { force: true });
    throw new Error("la descarga llegó dañada: " + path.basename(destino));
  }
  fs.renameSync(parcial, destino);
}

function ejecutar(exe, args, env = {}) {
  return new Promise((resolve, reject) => {
    const p = spawn(exe, args, { windowsHide: true, env: { ...process.env, ...env }, stdio: ["ignore", "ignore", "pipe"] });
    hijo = p;
    let err = "";
    p.stderr.on("data", (d) => { err = (err + d).slice(-1500); });
    p.on("error", reject);
    p.on("close", (code) => {
      hijo = null;
      if (code === 0) resolve(); else reject(new Error(`${path.basename(exe)}: ${err.trim().split("\n").slice(-3).join(" ") || "código " + code}`));
    });
  });
}

// El tar de Windows abre zips y es mucho más rápido que Expand-Archive. Se
// extrae aparte y se renombra al final: a medias nunca parece instalado.
async function descomprimir(zip, destino) {
  const tmp = destino + ".tmp";
  fs.rmSync(tmp, { recursive: true, force: true });
  fs.mkdirSync(tmp, { recursive: true });
  await ejecutar(path.join(process.env.SystemRoot || "C:\\Windows", "System32", "tar.exe"), ["-xf", zip, "-C", tmp]);
  fs.rmSync(destino, { recursive: true, force: true });
  fs.renameSync(tmp, destino);
  fs.rmSync(zip, { force: true });
}

// ---------------------------------------------------------------- Ollama

async function responde() {
  try { return (await fetch(URL_OLLAMA + "/api/version", { signal: AbortSignal.timeout(2000) })).ok; }
  catch { return false; }
}

async function arrancarOllama() {
  if (await responde()) return;
  servidor = spawn(OLLAMA, ["serve"], {
    windowsHide: true, stdio: ["ignore", "ignore", fs.openSync(path.join(DIR, "ollama.log"), "w")],
    env: { ...process.env, OLLAMA_HOST: `127.0.0.1:${PUERTO}`, OLLAMA_MODELS: path.join(DIR, "ollama-modelos") }
  });
  servidor.on("error", (err) => registrar("ollama:", err));
  for (let i = 0; i < 60; i++) {
    if (await responde()) return;
    await new Promise((r) => setTimeout(r, 500));
  }
  throw new Error("Ollama no arranca");
}

// Ollama abre procesos hijos, así que hay que cerrar el árbol entero.
function matar(p) {
  if (p && p.exitCode == null && p.pid) {
    spawnSync("taskkill", ["/PID", String(p.pid), "/T", "/F"], { windowsHide: true, stdio: "ignore" });
  }
}
function pararOllama() { const p = servidor; servidor = null; matar(p); }

async function bajarModelo(modelo) {
  const res = await fetch(URL_OLLAMA + "/api/pull", { method: "POST", body: JSON.stringify({ model: modelo }) });
  if (!res.ok) throw new Error("Ollama: HTTP " + res.status);
  let cola = "", antes = -1, bien = false;
  const deco = new TextDecoder();
  for await (const d of res.body) {
    const lineas = (cola + deco.decode(d, { stream: true })).split("\n");
    cola = lineas.pop();
    for (const l of lineas.filter(Boolean)) {
      const m = JSON.parse(l);
      if (m.error) throw new Error("Ollama: " + m.error);
      if (m.status === "success") bien = true;
      const pct = m.total ? Math.floor(((m.completed || 0) / m.total) * 100) : antes;
      if (m.total > 1e8 && pct !== antes) { antes = pct; progreso("Descargando el modelo de traducción", pct); }
    }
  }
  if (!bien) throw new Error("la descarga del modelo se cortó");
}

// Python no puede leer dentro de app.asar, así que el guion se saca a disco.
function sacarGuion(carpeta) {
  const guion = path.join(carpeta, "traductor.py");
  fs.mkdirSync(carpeta, { recursive: true });
  fs.writeFileSync(guion, fs.readFileSync(path.join(__dirname, "traductor.py")));
  return guion;
}

// Carga todo una vez, como al pulsar Traducir. La primera carga es la lenta (el
// antivirus revisa gigas de librerías, CUDA prepara su caché): mejor aquí.
function probar() {
  return new Promise((resolve) => {
    const p = spawn(PYTHON, ["-u", sacarGuion(DIR)], {
      windowsHide: true, stdio: ["ignore", "pipe", "pipe"],
      env: { ...process.env, VIGIA_OLLAMA: URL_OLLAMA, VIGIA_MODELO: MODELO, VIGIA_MODELO_LIGERO: MODELO, VIGIA_PROBAR: "1", PYTHONUTF8: "1" }
    });
    hijo = p;
    const reloj = setTimeout(() => { registrar("prueba: no acaba en 10 min"); matar(p); }, 600000);
    p.stdout.on("data", (d) => registrar("prueba:", d));
    p.stderr.on("data", (d) => registrar("prueba:", d));
    p.on("error", (err) => registrar("prueba:", err));
    p.on("close", (code) => { clearTimeout(reloj); hijo = null; registrar("prueba: código", code); resolve(); });
  });
}

// ----------------------------------------------------------- instalación

function cogerCerrojo() {
  try {
    const pid = Number(fs.readFileSync(CERROJO, "utf8"));
    if (pid && pid !== process.pid) { process.kill(pid, 0); return false; }   // otra ventana está en ello
  } catch { /* no hay cerrojo, o su dueño ya no existe */ }
  fs.writeFileSync(CERROJO, String(process.pid));
  return true;
}

async function instalar() {
  if (enCurso || entorno()) return;
  enCurso = true;
  let mio = false;
  try {
    if (!grafica) grafica = await mirarGrafica();
    if (!grafica) return console.log("Traductor:", motivo);

    fs.mkdirSync(DIR, { recursive: true });
    if (!(mio = cogerCerrojo())) return;
    const libre = fs.statfsSync(DIR);
    const gb = (libre.bavail * libre.bsize) / 1e9;
    const falta = fs.existsSync(OLLAMA) ? 4 : GB_LIBRES;
    if (gb < falta) throw new Error(`hacen falta ${falta} GB libres en el disco y hay ${Math.floor(gb)}`);

    avisar({ estado: "instalacion-empieza", texto: "Instalando el traductor en segundo plano. Puedes seguir usando la app." });

    const uv = path.join(DIR, "uv", "uv.exe");
    if (!fs.existsSync(uv)) {
      const zip = path.join(DIR, "uv.zip");
      await descargar(UV.url, zip, UV.sha, "Preparando Python");
      await descomprimir(zip, path.join(DIR, "uv"));
    }
    const uvEnv = {
      UV_PYTHON_INSTALL_DIR: path.join(DIR, "python"), UV_CACHE_DIR: path.join(DIR, "cache"),
      UV_PYTHON_PREFERENCE: "only-managed", UV_NO_CONFIG: "1"
    };
    const marca = path.join(DIR, "venv", `paquetes-${VENV}`);
    if (!fs.existsSync(marca)) {
      progreso("Instalando el reconocimiento de voz");
      // Si ya hay entorno, uv solo baja lo que cambie. Si se estropea, se rehace.
      const nuevo = !fs.existsSync(PYTHON);
      if (nuevo) await ejecutar(uv, ["venv", "--python", "3.12", "--clear", path.join(DIR, "venv")], uvEnv);
      try { await ejecutar(uv, ["pip", "install", "--python", PYTHON, ...PAQUETES], uvEnv); }
      catch (err) {
        if (nuevo) fs.rmSync(path.join(DIR, "venv"), { recursive: true, force: true });
        throw err;
      }
      fs.writeFileSync(marca, "");
      fs.rmSync(path.join(DIR, "cache"), { recursive: true, force: true });
    }

    const voz = path.join(DIR, "modelos", "large-v3-turbo");
    for (const f of ["config.json", "preprocessor_config.json", "tokenizer.json", "vocabulary.json", "model.bin"]) {
      await descargar(WHISPER + f, path.join(voz, f), f === "model.bin" ? WHISPER_SHA : null, "Descargando el modelo de voz");
    }
    fs.writeFileSync(path.join(voz, "listo"), "");

    for (const [ruta, nombre, sha] of VOCES) {
      const destino = path.join(DIR, "modelos", "piper", nombre);
      await descargar(PIPER + ruta + ".json", destino + ".json", null, "Descargando la voz en español");
      await descargar(PIPER + ruta, destino, sha, "Descargando la voz en español");
    }
    fs.rmSync(path.join(DIR, "modelos", "supertonic-3"), { recursive: true, force: true });   // entorno 4

    if (!fs.existsSync(OLLAMA)) {
      const zip = path.join(DIR, "ollama.zip");
      await descargar(OLLAMA_ZIP.url, zip, OLLAMA_ZIP.sha, "Descargando el motor de traducción");
      progreso("Instalando el motor de traducción");
      await descomprimir(zip, path.join(DIR, "ollama"));
    }
    await arrancarOllama();
    await bajarModelo(MODELO);
    for (const model of RETIRADOS) {
      await fetch(URL_OLLAMA + "/api/delete", { method: "DELETE", body: JSON.stringify({ model }) }).catch(() => {});
    }
    progreso("Comprobando que todo funciona (la primera vez tarda)");
    await probar();
    pararOllama();

    fs.writeFileSync(LISTO, JSON.stringify({ entorno: ENTORNO, modelo: MODELO, fecha: new Date().toISOString() }));
    enCurso = false;
    avisar({ estado: "instalado", texto: "El traductor ya está listo: pulsa Traducir en cualquier directo." });
  } catch (err) {
    pararOllama();
    enCurso = false;
    registrar("instalación:", err);
    avisar({ estado: "instalacion-error", texto: `No se pudo instalar el traductor: ${err.message}. Se reintentará al abrir la app.` });
  } finally {
    enCurso = false;
    if (mio) fs.rmSync(CERROJO, { force: true });
  }
}

// Al abrir la app: mira la gráfica y, si hace falta, instala sin preguntar.
async function iniciar() {
  if (entorno()) return;
  grafica = await mirarGrafica();
  if (grafica) setTimeout(() => void instalar(), 5000);
  else console.log("Traductor:", motivo);
}

function cerrar() {
  matar(hijo);
  pararOllama();
  if (enCurso) fs.rmSync(CERROJO, { force: true });
}

module.exports = {
  registrar, sacarGuion, REGISTRO,
  iniciar, instalar, entorno, estado, arrancarOllama, pararOllama, cerrar,
  alAvisar: (fn) => { avisar = fn; }
};
