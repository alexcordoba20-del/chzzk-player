// Prueba de la traducción en vivo contra un directo (o VOD) real.
// Uso:  npx electron trad-test.js [#/ruta] [captura.png]
const { app, BrowserWindow } = require("electron");
const fs = require("node:fs");
const arg = process.argv.slice(2).filter((a) => !a.startsWith("--") && a !== "trad-test.js");
const ruta = arg.find((a) => a.startsWith("#")) || "";
const captura = arg.find((a) => a.endsWith(".png"));
app.commandLine.appendSwitch("autoplay-policy", "no-user-gesture-required");
require("./main.js");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

app.whenReady().then(async () => {
  await sleep(1500);
  const win = BrowserWindow.getAllWindows()[0];
  const js = (c) => win.webContents.executeJavaScript(c);
  win.webContents.on("console-message", (_e, n, m) => { if (n >= 2) console.log("consola:", m); });
  if (ruta) await js(`location.hash = ${JSON.stringify(ruta)}; 1`);
  if (!/^#\/b?watch/.test(ruta)) for (let i = 0; i < 40 && !(await js("document.querySelectorAll('.card:not(.unavailable)').length")); i++) await sleep(500);
  if (!/^#\/b?watch/.test(ruta)) await js("document.querySelector('.card:not(.unavailable)').click(); 1");
  for (let i = 0; i < 40 && !(await js("(document.querySelector('video')||{}).currentTime > 1 && !!document.querySelector('.btn.trad')")); i++) await sleep(500);
  // Cortes: cada 'loadstart' de más es una reconexión.
  await js(`window.__c = []; { const v = document.querySelector('video');
    for (const e of ['loadstart','ended','error','waiting']) v.addEventListener(e, () => window.__c.push(e + '@' + v.currentTime.toFixed(1))); } 1`);
  // Sin traductor (VIGIA_PYTHON=no) solo mide la reproducción, para comparar.
  if (!(await js("!!document.querySelector('.btn.trad')"))) {
    const a = await js("document.querySelector('video').currentTime");
    await sleep(45000);
    console.log("SIN TRADUCTOR: avanza", ((await js("document.querySelector('video').currentTime")) - a).toFixed(1), "s en 45 s", await js("window.__c.join(' ')"));
    return app.quit();
  }
  await js(`window.__l = []; PLATFORM.alTraducir((m) => {
    const v = document.querySelector('video');
    window.__l.push({ ...m, audio: m.audio && m.audio.length, t: +v.currentTime.toFixed(1), reloj: Date.now() });
  }); document.querySelector('video').muted = true; document.querySelector('.btn.trad').click(); 1`);
  // VOZ=1: enciende la voz y anota el volumen más bajo mientras habla.
  if (process.env.VOZ) await js(`window.__v = { hablo: 0, min: 1 }; localStorage.setItem('trad-voz', '0');
    [...document.querySelectorAll('.btn.trad')].find((b) => b.textContent === 'Voz').click();
    setInterval(() => { if (document.querySelector("video").dataset.volumen) { __v.hablo++; __v.min = Math.min(__v.min, document.querySelector('video').volume); } }, 200); 1`);
  // SOLOVOZ=1: además quita los subtítulos.
  if (process.env.SOLOVOZ) await js("[...document.querySelectorAll('.btn.trad')].find((b) => b.textContent === 'Subtítulos').click(); 1");
  const t0 = Date.now();
  let foto = false;
  let lineas = [];
  while (Date.now() - t0 < 100000) {
    await sleep(1000);
    lineas = await js("window.__l");
    if (!foto && captura && await js("[...document.querySelector('video').textTracks[0].activeCues || []].length > 0")) {
      foto = true; fs.writeFileSync(captura, (await win.webContents.capturePage()).toPNG());
    }
    const listo = lineas.find((l) => l.estado === "listo");
    if (lineas.some((l) => l.estado === "error" || l.estado === "parado")) break;
    if (listo && Date.now() - listo.reloj > 45000) break;
  }
  for (const l of lineas.filter((x) => x.estado)) console.log(((l.reloj - t0) / 1000).toFixed(1) + "s", l.estado, l.texto);
  for (const l of lineas.filter((x) => x.nota)) console.log(((l.reloj - t0) / 1000).toFixed(1) + "s nota:", l.nota);
  const f = lineas.filter((l) => l.texto && l.flujo);
  const w = lineas.filter((l) => l.audio);
  if (w.length) console.log("audios:", w.length, [...new Set(w.map((x) => x.tipo))].join(), "margen de cada uno:", w.map((x) => { const c = f.find((y) => y.frase === x.frase); return (c.ini - x.t).toFixed(1); }).join(" "));
  for (const l of f) console.log(`${l.ini}-${l.fin} margen ${(l.ini - l.t).toFixed(1)}s [${l.ms}ms] ${l.original} => ${l.texto}`);
  const b = await js("(() => { const v = document.querySelector('video'); return { t: v.currentTime, colchon: v.buffered.length ? v.buffered.end(v.buffered.length-1) - v.currentTime : 0, cues: v.textTracks[0].cues.length }; })()");
  console.log(JSON.stringify(b), 'cortes:', await js("window.__c.join(' ')") || 'ninguno');
  if (process.env.VOZ) console.log('voz:', await js('JSON.stringify(__v)'));
  // Los dos botones: solo voz, solo subtítulos, ambos, y nunca ninguno.
  const pulsar = (n) => js(`(() => { [...document.querySelectorAll('.btn.trad')].find((b) => b.textContent === '${n}').click();
    const on = (x) => [...document.querySelectorAll('.btn.trad')].find((b) => b.textContent === x).classList.contains('on');
    return 'subtítulos ' + on('Subtítulos') + ' (' + document.querySelector('video').textTracks[0].mode + '), voz ' + on('Voz'); })()`);
  for (const n of ["Subtítulos", "Voz", "Voz", "Subtítulos", "Subtítulos"]) console.log("pulso", n, "->", await pulsar(n));
  const ok = f.length > 0 && b.cues > 0;
  console.log(ok ? "RESULTADO: correcto" : "RESULTADO: sin subtítulos");
  app.quit();
});
