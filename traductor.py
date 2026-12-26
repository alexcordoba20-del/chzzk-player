# Traductor de directos: audio -> Whisper (GPU) -> Ollama -> español.
#
# Lo lanza traductor.js. Protocolo, una línea JSON por mensaje:
#   entra:  {"flujo": id, "idioma": "ko"|"zh", "t0": s}   empieza otro audio
#           {"flujo": id, "pcm": base64}                  s16le mono 16 kHz
#           {"voz": "alvaro"|null}                        leer en voz alta
#   sale:   {"estado": "...", "texto": "..."}
#           {"flujo": id, "ini": s, "fin": s, "original": "...", "texto": "..."}
#           {"flujo": id, "frase": n, "audio": base64, "tipo": "audio/…"}  la voz de esa frase
# Al cerrarse stdin, suelta la VRAM y termina.

import asyncio
import base64
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request

import numpy as np

SR = 16000
OLLAMA = os.environ.get("VIGIA_OLLAMA", "http://127.0.0.1:11434")
# Hy-MT3, de Tencent: solo traducen, y por eso rinden tanto siendo pequeños.
# El normal ocupa 5,7 GB de VRAM; el ligero, 1,8, para poder jugar a la vez.
NORMAL = os.environ.get("VIGIA_MODELO", "hf.co/tencent/Hy-MT3-7B-GGUF:Q4_K_M")
LIGERO = os.environ.get("VIGIA_MODELO_LIGERO", "hf.co/tencent/Hy-MT3-1.8B-GGUF:Q4_K_M")
JUEGO = os.environ.get("VIGIA_JUEGO", "LOSTARK.exe")
VRAM_LIBRE_MIN = 9000    # MiB; con menos, el ligero aunque no haya juego
WHISPER = os.environ.get("VIGIA_WHISPER", "large-v3-turbo")

SILENCIO = 0.45      # pausa que cierra una frase
MAX_FRASE = 7.0      # sin pausas, se corta aquí para no comerse el colchón
MIN_FRASE = 0.35

PISTA = {
    "ko": "로스트아크 레이드 방송. 카운터, 무력화, 카제로스, 아브렐슈드, 서폿, 딜러.",
    "zh": "命运方舟直播，副本，破防，反击，辅助，输出。",
}
# Frases que Whisper se inventa cuando solo hay música o ruido.
INVENTADAS = ("시청해주셔서", "시청해 주셔서", "구독과 좋아요", "MBC 뉴스", "자막 제공", "한글자막",
              "请不吝点赞", "字幕by", "字幕由", "明镜", "谢谢观看", "感谢观看")

# Solo se le pasan al modelo los términos que salen en cada frase. Los nombres
# propios son los del cliente occidental, cruzados por número de objeto en
# lostarkcodex.com (/kr/ y /us/); la jerga es la que usan los jugadores.
# Fuera a propósito las abreviaturas que también son palabras corrientes
# ("고기" es carne, "가나" es Ghana): harían más daño que bien.
GLOSARIO = {
    # Combate
    "카운터": "counter", "무력화": "stagger", "무력": "stagger", "전멸기": "mecánica de wipe", "기믹": "mecánica",
    "광폭화": "enrage", "부위파괴": "romper partes", "부위 파괴": "romper partes", "부파": "romper partes",
    "딜러": "DPS", "딜": "daño", "서폿": "support", "시너지": "sinergia", "낙인": "marca (brand)", "공증": "buff de ataque",
    "백어택": "back attack", "헤드어택": "head attack", "사멸": "back attack", "아덴": "barra de identidad",
    "초각성": "hyper awakening", "각성기": "habilidad de awakening", "저스트 가드": "perfect guard",
    "피면": "reducción de daño", "경면": "inmunidad a empujes", "쿨감": "reducción de cooldown", "치적": "probabilidad de crítico",
    "치피": "daño crítico", "잔혈": "MVP de daño", "강투": "top de daño", "너프": "nerf", "버프": "buff",
    "고점": "techo de daño", "저점": "daño mínimo", "딜찍": "pasarlo a base de daño",
    # Grupos y rutina
    "트라이": "intentos", "리트라이": "reintento", "리트": "reiniciar", "숙제": "raids semanales", "공대장": "líder de raid",
    "공대": "grupo de raid", "공팟": "grupo aleatorio", "고정팟": "grupo fijo", "트팟": "grupo de práctica",
    "숙련팟": "grupo con experiencia", "숙팟": "grupo con experiencia", "학원팟": "grupo de aprendizaje", "버스": "bus (carry)",
    "본캐": "main", "부캐": "alter", "배럭": "alters", "원정대": "roster", "직업": "clase", "뉴비": "novato", "고인물": "veterano",
    "쌀먹": "vender oro por dinero real", "떠상": "mercader errante", "내실": "contenido horizontal", "호감도": "rapport",
    "카던": "Chaos Dungeon", "가토": "Guardian Raid", "가디언 토벌": "Guardian Raid", "필보": "jefe de campo",
    "필드보스": "jefe de campo", "필드 보스": "jefe de campo", "카오스게이트": "Chaos Gate", "모험섬": "isla de aventura",
    # Equipo y mejoras
    "상급 재련": "advanced honing", "상급재련": "advanced honing", "상재": "advanced honing", "재련": "honing",
    "장기백": "pity al 100 %", "스펙업": "mejorar el personaje", "템렙": "item level", "전투력": "poder de combate",
    "각인서": "libro de grabado", "유각": "libros de grabado reliquia", "각인": "grabado", "악세": "accesorios", "팔찌": "brazalete",
    "어빌리티 스톤": "Ability Stone", "보석": "gemas", "겁화": "Doomfire", "작열": "Blazing", "멸화": "Annihilation",
    "홍염": "Crimson Flame", "광휘": "Brilliant", "엘릭서": "elixir", "초월": "Transcendence", "아크 패시브": "Ark Passive",
    "아크패시브": "Ark Passive", "아크 그리드": "Ark Grid", "아크그리드": "Ark Grid", "젬": "Astrogem",
    "생명의 숨결": "aliento de vida", "용암의 숨결": "Lava's Breath", "빙하의 숨결": "Glacier's Breath",
    "운명의 파편": "Destiny Shard", "운명의 돌파석": "Destiny Leapstone", "운명의 수호석": "Destiny Guardian Stone",
    "운명의 파괴석": "Destiny Destruction Stone", "아비도스": "Abidos", "에브니 큐브": "Ebony Cube", "할의 모래시계": "Haal's Hourglass",
    "실링": "plata", "페온": "Pheon", "세구빛": "Light of Salvation", "세상을 구하는 빛": "Light of Salvation",
    "남바절": "Lostwind Cliff", "남겨진 바람의 절벽": "Lostwind Cliff",
    # Objetos de batalla
    "회오리 수류탄": "Whirlwind Grenade", "암흑 수류탄": "Dark Grenade", "암수": "Dark Grenade", "파괴 폭탄": "Destruction Bomb",
    "파폭": "Destruction Bomb", "시간 정지 물약": "Time Stop Potion", "시정": "Time Stop Potion", "성스러운 부적": "Sacred Charm",
    "성부": "Sacred Charm", "아드로핀": "Atropine", "각성 물약": "Stimulant", "신호탄": "Flare",
    # Raids y jefes
    "카제로스": "Kazeros", "아브렐슈드": "Brelshaza", "아브": "Brelshaza", "카멘": "Thaemine", "에키드나": "Echidna",
    "베히모스": "Behemoth", "에기르": "Aegir", "모르둠": "Mordum", "아르모체": "Armoche", "세르카": "Serca", "발탄": "Valtan",
    "비아키스": "Vykas", "쿠크세이튼": "Kakul-Saydon", "쿠크": "Kakul-Saydon", "일리아칸": "Akkan", "카양겔": "Kayangel",
    "상아탑": "Ivory Tower", "지평의 성당": "Horizon Cathedral", "종막": "Final Day", "나이트메어": "Nightmare", "익스트림": "Extreme",
    "벨가누스": "Velganos", "하누마탄": "Hanumatan", "소나벨": "Sonavel", "가르가디스": "Gargadeth", "베스칼": "Veskal",
    "아게오로스": "Argeos", "스콜라키아": "Skolakia", "드렉탈라스": "Drextalas", "크라티오스": "Krathios", "루멘칼리고": "Lumencaligo",
    # Personajes y lugares
    "실리안": "Thirain", "니나브": "Nineveh", "바훈투르": "Balthorr", "진저웨일": "Zinnervale", "카마인": "Kharmine",
    "루페온": "Regulus", "카단": "Kadan", "샨디": "Shandi", "이난나": "Inanna", "에스더": "Sidereal", "모코코": "Mokoko",
    "루테란": "Luterra", "아르데타인": "Arthetine", "페이튼": "Feiton", "파푸니카": "Punika", "볼다이크": "Voldis",
    "플레체": "Pleccia", "엘가시아": "Elgacia", "쿠르잔": "Kurzan", "림레이크": "Rimeria", "아크라시아": "Arkesia", "트리시온": "Trixion",
    # Clases
    "버서커": "Berserker", "디스트로이어": "Destroyer", "디트": "Destroyer", "워로드": "Gunlancer", "홀리나이트": "Paladin",
    "홀나": "Paladin", "슬레이어": "Slayer", "슬레": "Slayer", "발키리": "Valkyrie", "발키": "Valkyrie", "가디언나이트": "Guardianknight",
    "가디언 나이트": "Guardianknight", "배틀마스터": "Wardancer", "배마": "Wardancer", "인파이터": "Scrapper", "인파": "Scrapper",
    "기공사": "Soulfist", "창술사": "Glaivier", "스트라이커": "Striker", "브레이커": "Breaker", "데빌헌터": "Deadeye", "데헌": "Deadeye",
    "블래스터": "Artillerist", "호크아이": "Sharpshooter", "스카우터": "Machinist", "건슬링어": "Gunslinger", "건슬": "Gunslinger",
    "바드": "Bard", "서머너": "Summoner", "아르카나": "Arcanist", "알카나": "Arcanist", "알카": "Arcanist", "소서리스": "Sorceress",
    "소서": "Sorceress", "블레이드": "Deathblade", "데모닉": "Shadowhunter", "리퍼": "Reaper", "소울이터": "Souleater",
    "도화가": "Artist", "기상술사": "Aeromancer", "환수사": "Wildsoul", "차원술사": "Dimensionalist",
    # Builds (grabados de clase)
    "광전사의 비기": "Berserker Technique", "광기": "Mayhem", "분노의 망치": "Rage Hammer", "분망": "Rage Hammer",
    "중력 수련": "Gravity Training", "중수": "Gravity Training", "전투 태세": "Combat Readiness", "전투태세": "Combat Readiness",
    "전태": "Combat Readiness", "고독한 기사": "Lone Knight", "축복의 오라": "Blessed Aura", "심판자": "Judgment",
    "처단자": "Punisher", "포식자": "Predator", "오의 강화": "Esoteric Skill Enhancement", "오의난무": "Esoteric Flurry",
    "일격필살": "Deathblow", "충격 단련": "Shock Training", "충단": "Shock Training", "체술": "Taijutsu",
    "역천지체": "Robust Spirit", "역천": "Robust Spirit", "세맥타통": "Energy Overflow", "세맥": "Energy Overflow",
    "권왕파천무": "Brawl King Storm", "수라의 길": "Asura's Path", "강화 무기": "Enhanced Weapon", "핸드거너": "Pistoleer",
    "화력 강화": "Firepower Enhancement", "포격 강화": "Barrage Enhancement", "포강": "Barrage Enhancement",
    "죽음의 습격": "Death Strike", "죽습": "Death Strike", "두 번째 동료": "Loyal Companion", "두동": "Loyal Companion",
    "아르데타인의 기술": "Arthetinean Skill", "진화의 유산": "Evolutionary Legacy", "피스메이커": "Peacemaker", "피메": "Peacemaker",
    "사냥의 시간": "Time to Hunt", "절실한 구원": "Desperate Salvation", "절구": "Desperate Salvation", "진실된 용맹": "True Courage",
    "진용": "True Courage", "상급 소환사": "Master Summoner", "넘치는 교감": "Communication Overflow",
    "황후의 은총": "Grace of the Empress", "황제의 칙령": "Order of the Emperor", "점화": "Igniter", "환류": "Reflux",
    "잔재된 기운": "Remaining Energy", "잔재": "Remaining Energy", "완벽한 억제": "Perfect Suppression",
    "멈출 수 없는 충동": "Demonic Impulse", "억모닉": "Shadowhunter Perfect Suppression", "충모닉": "Shadowhunter Demonic Impulse",
    "달의 소리": "Lunar Voice", "만월의 집행자": "Full Moon Harvester", "만월": "Full Moon Harvester",
    "그믐의 경계": "Night's Edge", "그믐": "Night's Edge", "회귀": "Recurrence", "만개": "Full Bloom", "질풍노도": "Wind Fury",
    "질풍": "Wind Fury", "이슬비": "Drizzle",
    # Grabados de combate
    "원한": "Grudge", "예리한 둔기": "Keen Blunt Weapon", "예둔": "Keen Blunt Weapon", "아드레날린": "Adrenaline",
    "돌격대장": "Raid Captain", "돌대": "Raid Captain", "저주받은 인형": "Cursed Doll", "저받": "Cursed Doll",
    "질량 증가": "Mass Increase", "질증": "Mass Increase", "타격의 대가": "Hit Master", "타대": "Hit Master",
    "기습의 대가": "Ambush Master", "결투의 대가": "Master Brawler", "결대": "Master Brawler", "슈퍼 차지": "Super Charge",
    "구슬동자": "Drops of Ether", "중갑 착용": "Heavy Armor",
    # Chino
    "反击": "counter", "破防": "romper defensa", "爆发": "burst", "辅助": "support", "输出": "DPS", "副本": "raid",
}
# Los de una o dos sílabas coreanas solo valen a principio de palabra (después
# puede ir una partícula), y ninguno dentro de estas palabras corrientes.
CORRIENTES = ("딜레이", "딜레마", "바드득", "무력감", "무력하", "버스트", "버스터", "성부장", "만개의", "알카리")
_TERMINOS = re.compile("|".join([*(re.escape(c) for c in CORRIENTES)] + [
    (r"(?<!\w)" if len(k) < 3 and "가" <= k[0] <= "힣" else "") + re.escape(k)
    for k in sorted(GLOSARIO, key=len, reverse=True)]))      # "딜러" antes que "딜"

PROBAR = os.environ.get("VIGIA_PROBAR") == "1"      # el instalador: cargar todo una vez y salir
SOLO_CPU = os.environ.get("VIGIA_CPU") == "1"       # la gráfica se colgó al cargar

_candado = threading.Condition()
_flujo = {"id": None, "idioma": "ko", "t0": 0.0, "vez": 0, "trozos": []}
_modelo = NORMAL
_voz = None               # nombre de la voz, o None si está apagada
_por_leer = queue.Queue()


def emitir(**msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def ollama(ruta, cuerpo=None, espera=30):
    datos = None if cuerpo is None else json.dumps(cuerpo).encode("utf-8")
    pet = urllib.request.Request(OLLAMA + ruta, datos, {"Content-Type": "application/json"})
    with urllib.request.urlopen(pet, timeout=espera) as r:
        return json.load(r)


def salir():
    try:
        ollama("/api/generate", {"model": _modelo, "keep_alive": 0}, 5)
    except Exception:
        pass
    os._exit(0)


def salida_de(*orden):
    return subprocess.run(orden, capture_output=True, text=True, errors="replace", timeout=15,
                          stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout


def jugando():
    return JUEGO.lower() in salida_de("tasklist", "/FI", f"IMAGENAME eq {JUEGO}", "/NH").lower()


def poca_vram():
    try:
        libres = salida_de("nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits").split()
        return max(int(x) for x in libres) < VRAM_LIBRE_MIN
    except Exception:
        return False


def cargar(modelo):
    ollama("/api/generate", {"model": modelo, "keep_alive": "10m", "options": OPCIONES}, 180)


def vigilar_juego(siempre_ligero):
    """Cambia de modelo al abrir o cerrar el juego, sin parar la traducción."""
    global _modelo
    while not siempre_ligero and NORMAL != LIGERO:
        time.sleep(10)
        try:
            nuevo = LIGERO if jugando() else NORMAL
            if nuevo == _modelo:
                continue
            viejo = _modelo
            if nuevo == LIGERO:      # primero se suelta: el juego necesita el sitio ya
                ollama("/api/generate", {"model": viejo, "keep_alive": 0}, 10)
            cargar(nuevo)
            _modelo = nuevo
            ollama("/api/generate", {"model": viejo, "keep_alive": 0}, 10)
            emitir(nota="Lost Ark abierto: traduzco con el modelo ligero" if nuevo == LIGERO
                   else "Lost Ark cerrado: vuelvo al modelo bueno")
        except Exception as e:
            emitir(estado="aviso", texto=f"No se pudo cambiar de modelo: {e}")


def leer_entrada():
    global _voz
    try:
        for linea in sys.stdin.buffer:
            m = json.loads(linea)
            if "voz" in m:
                _voz = m["voz"]
                continue
            with _candado:
                if "pcm" in m:
                    if m["flujo"] == _flujo["id"]:
                        _flujo["trozos"].append(base64.b64decode(m["pcm"]))
                else:
                    _flujo.update(id=m["flujo"], idioma=m["idioma"], t0=m["t0"], vez=_flujo["vez"] + 1, trozos=[])
                _candado.notify()
    finally:
        salir()


OPCIONES = {"temperature": 0.2, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05, "num_ctx": 2048, "num_predict": 160}


def terminos(texto):
    salen = dict.fromkeys(k for k in _TERMINOS.findall(texto) if k in GLOSARIO)
    return [f"{k} translates to {GLOSARIO[k]}" for k in salen]


def traducir(texto, previas):
    # Formato de la ficha de Hy-MT3: contexto, glosario y encargo, en ese orden.
    partes = []
    if previas:
        partes.append("[Background Information]\nLive stream of the video game Lost Ark. The streamer just said: "
                      + " ".join(previas[-3:]))
    salen = terminos(texto)
    if salen:
        partes.append("Reference the following translations:\n" + "\n".join(salen))
    partes.append("Translate the following text into Spanish (Spain). Note that you should only output the "
                  "translated result without any additional explanation:\n\n" + texto)
    encargo = "\n\n".join(partes)
    modelo = _modelo
    comun = {"model": modelo, "stream": False, "keep_alive": "10m", "options": dict(OPCIONES)}
    if "Hy-MT3-1.8B" in modelo:
        # Ollama convierte mal la plantilla de este modelo y se come el texto, así
        # que el formato de conversación se le da ya montado.
        comun["options"]["stop"] = ["<｜hy_place▁holder▁no▁2｜>"]
        r = ollama("/api/generate", {**comun, "raw": True,
                                     "prompt": f"<｜hy_begin▁of▁sentence｜><｜hy_User｜>{encargo}<｜hy_Assistant｜>"})["response"]
    else:
        r = ollama("/api/chat", {**comun, "messages": [{"role": "user", "content": encargo}]})["message"]["content"]
    return " ".join(r.split())


# Todas con acento de España, comprobado midiendo que distinguen "caza" de "casa".
# Las de Microsoft suenan más humanas, pero mandan el texto traducido a internet;
# las de Piper van en la CPU de este PC. (modelo, nº de hablante) de Piper:
VOCES_LOCALES = {"dave": ("davefx", None), "hombre": ("sharvard", 0), "mujer": ("sharvard", 1)}
# (voz de Microsoft, suplente local si no hay conexión)
VOCES_RED = {"alvaro": ("es-ES-AlvaroNeural", "dave"), "elvira": ("es-ES-ElviraNeural", "mujer"),
             "ximena": ("es-ES-XimenaNeural", "mujer")}


def voz_de_red(texto, voz, velocidad):
    import edge_tts

    async def pedir():
        datos = b""
        async for trozo in edge_tts.Communicate(texto, voz, rate=f"+{round((velocidad - 1) * 100)}%").stream():
            if trozo["type"] == "audio":
                datos += trozo["data"]
        return datos
    return asyncio.run(asyncio.wait_for(pedir(), 6))


def voz_local(texto, voz, velocidad, cargadas={}):
    from piper_tts import PiperVoice, SynthesisConfig
    import soundfile
    modelo, hablante = VOCES_LOCALES[voz]
    if modelo not in cargadas:
        cargadas[modelo] = PiperVoice.load(os.path.join(sys.prefix, "..", "modelos", "piper", modelo + ".onnx"))
    trozos = list(cargadas[modelo].synthesize(texto, SynthesisConfig(speaker_id=hablante, length_scale=1 / velocidad)))
    wav = io.BytesIO()
    soundfile.write(wav, np.concatenate([t.audio_float_array for t in trozos]), trozos[0].sample_rate,
                    format="WAV", subtype="PCM_16")
    return wav.getvalue()


def leer_en_voz_alta():
    sin_red_hasta = 0
    while True:
        flujo, frase, texto, hueco = _por_leer.get()
        voz = _voz
        if not voz or flujo != _flujo["id"] or _por_leer.qsize() > 2 or not re.search(r"\w", texto):
            continue
        # Unas 15 letras por segundo a velocidad 1: si no cabe, habla más deprisa.
        velocidad = min(1.4, max(1.1, len(texto) / 15 / max(hueco, 1)))
        try:
            audio, tipo = None, "audio/mpeg"
            if voz in VOCES_RED:
                nombre, voz = VOCES_RED[voz]
                if time.time() > sin_red_hasta:
                    try:
                        audio = voz_de_red(texto, nombre, velocidad)
                    except Exception as e:
                        sin_red_hasta = time.time() + 60
                        print(f"voz de internet: {e!r}; uso la local", file=sys.stderr, flush=True)
            if not audio:
                audio, tipo = voz_local(texto, voz, velocidad), "audio/wav"
            emitir(flujo=flujo, frase=frase, audio=base64.b64encode(audio).decode(), tipo=tipo)
        except Exception as e:
            emitir(estado="aviso", texto=f"Voz: {e!r}")


def transcribir(whisper, audio, idioma):
    segmentos, _ = whisper.transcribe(
        audio, language=idioma, beam_size=1 if whisper.model.device == "cpu" else 3, condition_on_previous_text=False,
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


def cargar_whisper(carpeta):
    """La gráfica si se puede; si no (sin float16, sin soporte, sin memoria), la CPU."""
    from faster_whisper import WhisperModel
    intentos = [("cuda", "int8_float16"), ("cuda", "int8")]
    if SOLO_CPU:
        intentos = []
    for aparato, tipo in intentos + [("cpu", "int8")]:
        try:
            w = WhisperModel(carpeta, device=aparato, compute_type=tipo, cpu_threads=min(8, os.cpu_count() or 4))
            # Solo al usarlo se sabe si las librerías de CUDA sirven en esta gráfica.
            transcribir(w, np.zeros(SR, np.float32), "ko")
            print(f"whisper en {aparato} {tipo}", file=sys.stderr, flush=True)
            return w, aparato
        except Exception as e:
            error = e
            print(f"whisper en {aparato} {tipo}: {e!r}", file=sys.stderr, flush=True)
    raise error


def main():
    global _modelo
    if not PROBAR:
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
        # Visual C++: en un Windows recién puesto no está (paquete msvc-runtime).
        if not os.path.exists(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "msvcp140.dll")):
            import ctypes
            for dll in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll"):
                for d in (sys.prefix, os.path.join(sys.prefix, "Scripts")):
                    if os.path.exists(os.path.join(d, dll)):
                        ctypes.CDLL(os.path.join(d, dll))
                        break
    from faster_whisper import download_model
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    # Carpeta normal en vez del caché de HuggingFace: ese usa enlaces simbólicos,
    # que en Windows fallan sin permisos de administrador (WinError 1314).
    carpeta = os.path.join(sys.prefix, "..", "modelos", WHISPER)
    if not os.path.exists(os.path.join(carpeta, "listo")):
        emitir(estado="cargando", texto="Descargando el modelo de voz (1,6 GB, solo la primera vez)…")
        download_model(WHISPER, output_dir=carpeta)
        open(os.path.join(carpeta, "listo"), "w").close()
    whisper, aparato = cargar_whisper(carpeta)
    vad = VadOptions(min_silence_duration_ms=int(SILENCIO * 1000), speech_pad_ms=120)

    emitir(estado="cargando", texto="Cargando el modelo de traducción…")
    try:
        for intento in range(30):       # puede estar arrancando todavía
            try:
                ollama("/api/version", espera=5)
                break
            except OSError:
                if intento == 29:
                    raise
                time.sleep(1)
        apurada = poca_vram()
        if apurada or jugando():
            _modelo = LIGERO
        cargar(_modelo)
        traducir("안녕하세요", [])
    except Exception as e:
        emitir(estado="error", texto=f"Ollama no responde o no tiene el modelo {_modelo}: {e}")
        salir()
    if PROBAR:
        emitir(estado="probado", texto=aparato)
        salir()
    threading.Thread(target=vigilar_juego, args=(apurada,), daemon=True).start()
    threading.Thread(target=leer_en_voz_alta, daemon=True).start()
    emitir(estado="listo", texto="Traducción activada" + (" (modelo ligero)" if _modelo == LIGERO != NORMAL else "")
           + (" (voz en el procesador: irá más lento)" if aparato == "cpu" else ""), modelo=_modelo)

    # "vez" cambia también al saltar dentro del mismo flujo.
    vez, ident, idioma, base = 0, None, "ko", 0.0
    pendiente = np.zeros(0, np.float32)
    resto = b""
    previas = []
    mirado = 0
    n = 0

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
                texto = traducir(original, previas)
            except Exception as e:
                emitir(estado="aviso", texto=f"Frase perdida: {e}")
                continue
            if not texto:
                continue
            previas = (previas + [original])[-3:]
            n += 1
            emitir(flujo=ident, frase=n, ini=round(t_ini, 2), fin=round(t_fin, 2), original=original,
                   texto=texto, ms=[round(t_voz * 1000), round((time.time() - t - t_voz) * 1000)])
            if _voz:
                _por_leer.put((ident, n, texto, t_fin - t_ini + 0.8))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        emitir(estado="error", texto=str(e))
        salir()
