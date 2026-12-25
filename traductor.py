# Traductor de directos: audio -> Whisper (GPU) -> Ollama -> español.
#
# Lo lanza traductor.js. Protocolo, una línea JSON por mensaje:
#   entra:  {"flujo": id, "idioma": "ko"|"zh", "t0": s}   empieza otro audio
#           {"flujo": id, "pcm": base64}                  s16le mono 16 kHz
#   sale:   {"estado": "...", "texto": "..."}
#           {"flujo": id, "ini": s, "fin": s, "original": "...", "texto": "..."}
# Al cerrarse stdin, suelta la VRAM y termina.

import base64
import json
import os
import re
import sys
import threading
import time
import urllib.request

import numpy as np

SR = 16000
OLLAMA = os.environ.get("VIGIA_OLLAMA", "http://127.0.0.1:11434")
MODELO = os.environ.get("VIGIA_MODELO", "my-ai")
WHISPER = os.environ.get("VIGIA_WHISPER", "large-v3-turbo")

SILENCIO = 0.45      # pausa que cierra una frase
MAX_FRASE = 7.0      # sin pausas, se corta aquí para no comerse el colchón
MIN_FRASE = 0.35

IDIOMAS = {"ko": "coreano", "zh": "chino"}
PISTA = {
    "ko": "로스트아크 레이드 방송. 카운터, 무력화, 카제로스, 아브렐슈드, 서폿, 딜러.",
    "zh": "命运方舟直播，副本，破防，反击，辅助，输出。",
}
# Frases que Whisper se inventa cuando solo hay música o ruido.
INVENTADAS = ("시청해주셔서", "시청해 주셔서", "구독과 좋아요", "MBC 뉴스", "자막 제공", "한글자막",
              "请不吝点赞", "字幕by", "字幕由", "明镜", "谢谢观看", "感谢观看")

SISTEMA = """Eres intérprete simultáneo de directos de Lost Ark. Traduce del {idioma} al español de España lo que dice el streamer.
Responde SOLO con la traducción de la última frase, natural y breve, como un subtítulo. Sin notas, sin comillas y sin repetir el original.
La transcripción es automática y puede traer errores de oído: deduce lo que quiso decir por el contexto del juego, pero no inventes.
Glosario: 카운터/反击=counter, 무력화=stagger, 파괴/破防=romper partes, 전멸기=mecánica de wipe, 트라이=intentos, 숙제=raids semanales, 서폿/辅助=support, 딜러=DPS, 딜=daño, 잔혈=poca vida, 각인=grabado, 보석=gema, 재련=mejora de equipo, 카제로스=Kazeros, 아브렐슈드=Brelshaza, 카멘=Thaemine, 에키드나=Echidna, 베히모스=Behemoth, 에기르=Aegir, 모르둠=Mordum, 너프=nerf, 직업=clase.
Clases: 버서커/버섯=Berserker, 디트=Destroyer, 워로드=Gunlancer, 홀나=Paladin, 슬레이어=Slayer, 발키리=Valkyrie, 배마=Wardancer, 인파=Scrapper, 기공=Soulfist, 창술=Glaivier, 스커=Striker, 브레이커=Breaker, 데헌=Deadeye, 블래=Artillerist, 호크=Sharpshooter, 스카=Machinist, 건슬=Gunslinger, 바드=Bard, 서머너=Summoner, 알카=Arcanist, 소서=Sorceress, 블레=Deathblade, 데모닉=Shadowhunter, 리퍼=Reaper, 소울이터=Souleater, 도화가=Artist, 기상=Aeromancer, 환수사=Wildsoul.
Si un nombre de clase, build u objeto no está aquí o no lo reconoces, déjalo como suena en letras latinas; nunca lo cambies por otro."""

_candado = threading.Condition()
_flujo = {"id": None, "idioma": "ko", "t0": 0.0, "vez": 0, "trozos": []}
_cargado_por_mi = False


def emitir(**msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def ollama(ruta, cuerpo=None, espera=30):
    datos = None if cuerpo is None else json.dumps(cuerpo).encode("utf-8")
    pet = urllib.request.Request(OLLAMA + ruta, datos, {"Content-Type": "application/json"})
    with urllib.request.urlopen(pet, timeout=espera) as r:
        return json.load(r)


def salir():
    # Si el modelo ya estaba en memoria por otro programa, no se toca.
    if _cargado_por_mi:
        try:
            ollama("/api/generate", {"model": MODELO, "keep_alive": 0}, 5)
        except Exception:
            pass
    os._exit(0)


def leer_entrada():
    try:
        for linea in sys.stdin.buffer:
            m = json.loads(linea)
            with _candado:
                if "pcm" in m:
                    if m["flujo"] == _flujo["id"]:
                        _flujo["trozos"].append(base64.b64decode(m["pcm"]))
                else:
                    _flujo.update(id=m["flujo"], idioma=m["idioma"], t0=m["t0"], vez=_flujo["vez"] + 1, trozos=[])
                _candado.notify()
    finally:
        salir()


def traducir(texto, idioma, previas):
    mensajes = [{"role": "system", "content": SISTEMA.format(idioma=IDIOMAS[idioma])}]
    for orig, trad in previas[-4:]:
        mensajes += [{"role": "user", "content": orig}, {"role": "assistant", "content": trad}]
    mensajes.append({"role": "user", "content": texto})
    r = ollama("/api/chat", {
        "model": MODELO, "stream": False, "think": False, "keep_alive": "10m",
        "options": {"temperature": 0.2, "num_ctx": 4096, "num_predict": 160},
        "messages": mensajes,
    })
    return " ".join(r["message"]["content"].split())


def transcribir(whisper, audio, idioma):
    segmentos, _ = whisper.transcribe(
        audio, language=idioma, beam_size=3, condition_on_previous_text=False,
        initial_prompt=PISTA[idioma], without_timestamps=True, temperature=0.0)
    partes = [s.text.strip() for s in segmentos
              if s.avg_logprob > -1.0 and s.compression_ratio < 2.4
              and not (s.no_speech_prob > 0.6 and s.avg_logprob < -0.6)]
    texto = " ".join(p for p in partes if p)
    # Con ruido, Whisper a veces recita la pista ("카운터, 딜러."): dos o más
    # palabras y todas de ahí no es alguien hablando.
    palabras = re.findall(r"\w+", texto)
    eco = len(palabras) > 1 and all(p in PISTA[idioma] for p in palabras)
    if any(f in texto for f in INVENTADAS) or eco or not palabras:
        return ""
    return texto


def main():
    global _cargado_por_mi
    threading.Thread(target=leer_entrada, daemon=True).start()

    emitir(estado="cargando", texto="Cargando reconocimiento de voz…")
    try:
        import torch  # noqa: F401  (deja las DLL de CUDA localizables para ctranslate2)
    except ImportError:
        # Entorno de instalador.js: sin torch, las DLL vienen en los paquetes nvidia-*.
        nvidia = os.path.join(sys.prefix, "Lib", "site-packages", "nvidia")
        for d in (os.path.join(nvidia, p, "bin") for p in os.listdir(nvidia)):
            if os.path.isdir(d):
                os.add_dll_directory(d)
                os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
    from faster_whisper import WhisperModel, download_model
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    # Carpeta normal en vez del caché de HuggingFace: ese usa enlaces simbólicos,
    # que en Windows fallan sin permisos de administrador (WinError 1314).
    carpeta = os.path.join(sys.prefix, "..", "modelos", WHISPER)
    if not os.path.exists(os.path.join(carpeta, "listo")):
        emitir(estado="cargando", texto="Descargando el modelo de voz (1,6 GB, solo la primera vez)…")
        download_model(WHISPER, output_dir=carpeta)
        open(os.path.join(carpeta, "listo"), "w").close()
    try:
        whisper = WhisperModel(carpeta, device="cuda", compute_type="int8_float16")
    except ValueError:      # gráficas sin float16 eficiente (GTX 10xx)
        whisper = WhisperModel(carpeta, device="cuda", compute_type="int8")
    vad = VadOptions(min_silence_duration_ms=int(SILENCIO * 1000), speech_pad_ms=120)

    emitir(estado="cargando", texto="Cargando el modelo de traducción…")
    try:
        for intento in range(30):       # puede estar arrancando todavía
            try:
                activos = [m["name"] for m in ollama("/api/ps", espera=5)["models"]]
                break
            except OSError:
                if intento == 29:
                    raise
                time.sleep(1)
        _cargado_por_mi = MODELO not in activos and MODELO + ":latest" not in activos
        ollama("/api/generate", {"model": MODELO, "keep_alive": "10m", "options": {"num_ctx": 4096}}, 180)
        traducir("안녕하세요", "ko", [])
    except Exception as e:
        emitir(estado="error", texto=f"Ollama no responde o no tiene el modelo {MODELO}: {e}")
        salir()
    transcribir(whisper, np.zeros(SR, np.float32), "ko")   # calienta CUDA
    emitir(estado="listo", texto="Traducción activada")

    # "vez" cambia también al saltar dentro del mismo flujo.
    vez, ident, idioma, base = 0, None, "ko", 0.0
    pendiente = np.zeros(0, np.float32)
    resto = b""
    previas = []
    mirado = 0

    while True:
        with _candado:
            while _flujo["vez"] == vez and not _flujo["trozos"]:
                _candado.wait()
            if _flujo["vez"] != vez:
                vez = _flujo["vez"]
                ident, idioma, base = _flujo["id"], _flujo["idioma"], _flujo["t0"]
                pendiente, resto, previas, mirado = np.zeros(0, np.float32), b"", [], 0
            crudo = resto + b"".join(_flujo["trozos"])
            _flujo["trozos"].clear()
        corte = len(crudo) - len(crudo) % 2
        resto = crudo[corte:]
        if corte:
            nuevo = np.frombuffer(crudo[:corte], np.int16).astype(np.float32) / 32768
            pendiente = np.concatenate([pendiente, nuevo])

        # Saca todas las frases cerradas que haya en lo acumulado.
        while len(pendiente) - mirado >= SR * 0.4 and _flujo["vez"] == vez:
            ventana = pendiente[:int(SR * (MAX_FRASE + 1))]
            habla = get_speech_timestamps(ventana, vad)
            if not habla:
                # Conserva la cola: puede ser el principio de una palabra.
                fuera = max(0, len(ventana) - int(SR * 0.3))
                pendiente, base, mirado = pendiente[fuera:], base + fuera / SR, 0
                if fuera == 0 or len(pendiente) < SR * 0.4:
                    mirado = len(pendiente)
                continue
            ini, fin = habla[0]["start"], habla[0]["end"]
            cerrada = len(ventana) - fin >= SR * SILENCIO
            if not cerrada and fin - ini < SR * MAX_FRASE:
                if ini > SR * 0.3:      # recorta el silencio previo y sigue esperando
                    fuera = ini - int(SR * 0.2)
                    pendiente, base = pendiente[fuera:], base + fuera / SR
                    if len(pendiente) >= SR * MAX_FRASE:
                        mirado = 0
                        continue
                mirado = len(pendiente)
                break
            fin = min(fin, ini + int(SR * MAX_FRASE))
            t_ini, t_fin = base + ini / SR, base + fin / SR
            audio = pendiente[ini:fin]
            pendiente, base, mirado = pendiente[fin:], base + fin / SR, 0
            if len(audio) < SR * MIN_FRASE:
                continue
            try:
                t = time.time()
                original = transcribir(whisper, audio, idioma)
                t_voz = time.time() - t
                if not original:
                    continue
                texto = traducir(original, idioma, previas)
            except Exception as e:
                emitir(estado="aviso", texto=f"Frase perdida: {e}")
                continue
            if not texto:
                continue
            previas = (previas + [(original, texto)])[-4:]
            emitir(flujo=ident, ini=round(t_ini, 2), fin=round(t_fin, 2), original=original,
                   texto=texto, ms=[round(t_voz * 1000), round((time.time() - t - t_voz) * 1000)])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        emitir(estado="error", texto=str(e))
        salir()
