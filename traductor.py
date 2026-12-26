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
    "생명의 숨결": "Life's Breath", "용암의 숨결": "Lava's Breath", "빙하의 숨결": "Glacier's Breath",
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
    # Abreviaturas de foros y títulos de directo coreanos, vistas en su contexto
    "나메": "Nightmare", "벨가르딘": "Belgardin", "벨가나메": "Belgardin Nightmare", "벨나": "Belgardin Nightmare", "벨가": "Belgardin",
    "하르카": "Serca Hard", "노르카": "Serca Normal", "나르카": "Serca Nightmare", "하멘": "Thaemine Hard", "노멘": "Thaemine Normal",
    "하브": "Brelshaza Hard", "노브": "Brelshaza Normal", "종하": "Final Day Hard", "종노": "Final Day Normal", "베히": "Behemoth",
    "1막": "Act 1", "2막": "Act 2", "3막": "Act 3", "4막": "Act 4", "관문": "gate", "데카": "vidas (death count)", "낙사": "caída al vacío",
    "짤패턴": "patrones normales", "짤패": "patrones normales", "클경": "experiencia de haberlo pasado",
    "숙코": "falso experto", "셀박": "autodenuncia pública", "박제": "denuncia pública", "먹튀": "coger el botín y largarse",
    "팅김": "desconexión", "경미참": "sin pujar en la subasta", "랏폿": "solo falta el support", "폿": "support",
    "반숙팟": "grupo con algo de experiencia", "반숙방": "grupo con algo de experiencia", "반숙": "con algo de experiencia",
    "숙련방": "grupo con experiencia", "숙제방": "grupo para la raid semanal", "지인팟": "grupo de amigos", "길드팟": "grupo del gremio",
    "깐부": "compañero fijo", "쌀숭이": "vendedor de oro", "일숙": "tareas diarias", "투력": "poder de combate", "딱렙": "nivel mínimo justo",
    "원대렙": "nivel de roster", "귀골": "oro vinculado", "유통골드": "oro comerciable", "겁작": "gemas Doomfire y Blazing",
    "노보석": "sin gemas", "배템": "objetos de batalla", "아암각": "Atropine, Dark Grenade y Stimulant", "할모시": "Haal's Hourglass",
    "슈모익": "Super Mokoko Express", "아크부스터": "Ark Booster", "가디언 프론티어": "Guardian Frontier", "동료 레이드": "raid con compañeros",
    "딜키리": "Valkyrie DPS", "딜홀나": "Paladin DPS", "트레이서": "Tracer", "셀레스티얼": "Celestial", "셀레": "Celestial", "퀘이사": "Quasar",
    "세이크리아": "Sacria", "라하르트": "Thar", "프로켈": "Prokel", "모르페": "Morphe", "에아달린": "Ealyn", "바르칸": "Varkan",
    "에버그레이스": "Vairgrys", "라우리엘": "Lauriel", "프리우나": "Prunya", "라자람": "Lazaram", "아르케": "Arkia",
    "프로키온": "Procyon", "안타레스": "Antares", "아델": "Avele", "섬의 마음": "Island Soul", "섬마": "Island Soul", "거인의 심장": "Giant's Heart",
    # Builds, tal como los llaman en los foros de cada clase
    "비기": "Berserker Technique", "고기로드": "Gunlancer Lone Knight", "고기워로드": "Gunlancer Lone Knight", "전태워로드": "Gunlancer Combat Readiness",
    "처단": "Punisher", "포식": "Predator", "초심배마": "Wardancer First Intention", "초심": "First Intention",
    "오의배마": "Wardancer Esoteric Skill Enhancement", "오의": "Esoteric Skill", "대붕인파": "Scrapper", "절제": "Control", "절정": "Pinnacle",
    "일격스커": "Striker Deathblow", "일격 스커": "Striker Deathblow", "난무": "Esoteric Flurry", "스커": "Striker",
    "권왕": "Brawl King Storm", "수라": "Asura's Path", "브커": "Breaker", "핸건": "Pistoleer", "화강": "Firepower Enhancement",
    "유산스카": "Machinist Evolutionary Legacy", "기술스카": "Machinist Arthetinean Skill", "스카": "Machinist",
    "사시": "Time to Hunt", "고창": "Ancient Spear", "교감": "Communication Overflow", "상소": "Master Summoner", "섬너": "Summoner",
    "억제 데모닉": "Shadowhunter Perfect Suppression", "갈증": "Hunger", "달소": "Lunar Voice", "슬비": "Drizzle",
    "야성": "Ferality", "환수 각성": "Phantom Beast Awakening", "업화": "Hellfire Successor", "드레드 로어": "Dreadful Roar",
    "드드": "Dreadful Roar", "호크": "Sharpshooter", "여호크": "Sharpshooter", "블래": "Artillerist", "블레": "Deathblade",
    # Estadísticas, Ark Passive y análisis
    "뭉툭한 가시": "Blunt Thorn", "뭉가": "Blunt Thorn", "입식 타격가": "Standing Striker", "입타": "Standing Striker",
    "음속 돌파": "Supersonic Breakthrough", "음돌": "Supersonic Breakthrough", "앜패": "Ark Passive", "특화": "Specialization",
    "신속": "Swiftness", "치명타": "crítico", "다중치명타": "crítico múltiple", "특성비": "reparto de estadísticas", "극신": "todo Swiftness",
    "특신": "Specialization y Swiftness", "특치": "Specialization y Crit", "치신": "Crit y Swiftness", "공이속": "velocidad de ataque y movimiento",
    "공속": "velocidad de ataque", "이속": "velocidad de movimiento", "피증": "aumento de daño", "진피증": "aumento de daño real",
    "뎀감": "reducción de daño", "속행": "Quick Recharge", "초각스": "habilidad de hyper awakening", "트포": "tripod", "트라이포드": "tripod",
    "싸이클": "rotación", "사이클": "rotación", "전분": "análisis de combate", "허수아비": "muñeco de entrenamiento", "허수": "muñeco de entrenamiento",
    "밸패": "parche de equilibrio", "세팅": "configuración", "스킬트리": "build de habilidades", "아드": "Adrenaline",
    # Raids en extremo y vida de streamer
    "익르둠": "Mordum Extreme", "나르둠": "Mordum Nightmare", "익카제": "Kazeros Extreme", "익제로스": "Kazeros Extreme",
    "카제나메": "Kazeros Nightmare", "카제": "Kazeros", "종익": "Final Day Extreme", "익스": "Extreme", "성불": "completado",
    "막주": "última semana", "라방": "directo", "로아온": "LOA ON", "로아": "Lost Ark", "로펙": "Lopec", "스마게": "Smilegate",
    # Parte 2 (23 de diciembre de 2026): nombres de la versión global donde ya existen; el resto, traducidos
    "동료": "compañero", "동료 시스템": "sistema de compañeros", "동료 모드": "modo compañeros", "동료 원정대": "Companion Roster",
    "동료 패키지": "pack de compañeros", "동료 패키": "pack de compañeros", "전설 동료": "compañero legendario", "유물 동료": "compañero reliquia",
    "동료 선택권": "vale de compañero a elegir",
    "모험가 의뢰": "Adventurer Requests", "전투 의뢰": "encargo de combate", "퀘스트 의뢰": "encargo de misión", "의뢰": "encargo",
    "모험가 연맹": "gremio de aventureros", "가프": "Guardian Frontier", "월드 보스": "World Boss", "월보": "World Boss", "에온": "Eon",
    "길드 소집": "convocatoria del gremio", "황금 나침반": "Golden Compass",
    "페이토 멤버스": "Peyto Members", "페이토 주화": "monedas de Peyto", "페이토": "Peyto", "토이피아": "Toypia", "토이페": "Toype",
    "서바이벌 체스": "Survival Chess", "티카투카": "Tika Tuka", "별사탕": "caramelos estrella", "미스터리 구슬": "Mystery Marble", "로잘린": "Rosalyn",
    "눈꽃 축제": "Festival del Copo de Nieve", "눈꽃 페스타": "Fiesta del Copo de Nieve", "핫타임": "Hot Time", "드롭스": "drops",
    "보상 전투력": "Reward Combat Power", "최소 전투력": "poder de combate mínimo", "투력컷": "mínimo de poder de combate",
    "스펙컷": "mínimo de equipo", "아크 부스터 플러스": "Ark Booster Plus", "앜부": "Ark Booster", "모험 상단": "caravana de aventureros",
    "장비 연마": "Refining", "연마 효과": "efecto de Refining", "연마": "Refining", "효과 변환": "cambio de efecto", "조율석": "tuning stone",
    "번뜩임": "destello (efecto al máximo)", "마력 주입 주문서": "Magick Infusion Scroll", "주입 주문서": "Magick Infusion Scroll",
    "마력 주입": "Magick Infusion", "마력핵": "Magick Core", "마력 제어기": "Magick Controller", "마력 변성": "cambio de efecto mágico",
    "위상 단계": "rango de infusión", "위상작": "subir el rango de infusión", "위상": "rango de infusión",
    "완갑": "Vambraces", "견갑": "Shoulders", "허리띠": "Belt", "성물": "Halidom", "인장": "Sigil", "보구": "artefactos (Halidom y Sigil)",
    "생명의 파괴석": "Destruction Stone of Life", "생명의 수호석": "Guardian Stone of Life", "루멘테르": "Lumenter", "장인의 기운": "Artisan's Energy",
    "이관": "transferencia", "귀속 골드": "oro vinculado", "거래 가능": "comerciable",
    "기량": "Prowess", "공격 증폭력": "amplificación de ataque", "극대화": "Maximization", "숙련도": "proficiency", "스킬 위력": "poder de habilidad",
    "스킬 피해": "daño de habilidad", "가호": "Blessing", "성흔": "Stigma", "최소 피해량": "daño mínimo", "최대 피해량": "daño máximo",
    "일반 속성": "atributo normal", "대표 효과": "efecto representativo", "각인 비법서": "Engraving Manual", "각인 슬롯": "hueco de grabado",
    "성휘의 보석": "Radiant Gem", "성휘": "Radiant", "광휘의 보석": "Brilliant Gem", "원정대 보석": "gemas del roster", "고대 코어": "núcleo antiguo",
    "고코선": "cofre de núcleo antiguo a elegir",
    "파티 모드": "modo grupo", "싱글 모드": "modo solo", "매칭 모드": "modo emparejamiento", "마스터 난이도": "dificultad Master",
    "벨가 마스터": "Belgardin Master", "세르카 마스터": "Serca Master", "벨하": "Belgardin Hard", "벨가노말": "Belgardin Normal",
    "벨가하드": "Belgardin Hard", "지평": "Horizon Cathedral", "그림자 레이드": "Shadow Raid", "샤르니에": "Charnier", "엔드 콘텐츠": "contenido final",
    "골드 획득 캐릭터": "personaje que gana oro", "칼엘": "Caliligos", "더 퍼스트": "The First", "더퍼": "The First", "종언의 잔영": "Eco del Final",
    "신성제국 세이크리아": "Sacred Empire Sacria", "신성제국": "Sacred Empire", "신들의 전쟁": "War of the Gods", "진멸의 주인": "Señor de la Aniquilación",
    "길이 되는 빛": "The Light That Shows the Way", "라사모아": "Rasamoa", "바체레노": "Bachereno", "클로리안": "Clorian", "유즈": "Yaruz",
    "황혼의 사제": "Sacerdote del Crepúsculo", "황혼의 주교": "Obispo del Crepúsculo", "그늘진 처리장": "Shaded Disposal Site",
    "태존자": "los que existen desde el principio", "할족": "tribu Haal", "카다룸 제도": "Cadarum", "카다룸": "Cadarum",
    "알데바란의 바다": "Sea of Aldebaran", "알데바란": "Aldebaran", "골드러시 아일랜드": "Gold Rush Island", "골드러시": "Gold Rush Island",
    "니헬타로프의 그늘": "Shade of Niheltalop", "니헬타로프": "Niheltalop", "아누스의 보물섬": "Anoos's Treasure Island", "트라이얼 아일랜드": "Trial Island",
    "트위스터 섬": "Twister Island", "너울 섬": "isla Neoul", "도어도르": "Doordor", "무병장수 온천도": "isla termal de la Longevidad", "베렌타": "Berenta",
    "볼트라크": "Voltrak", "블랙킵": "Blackkeep", "페스티아": "Festia", "페르마타": "Fermata", "바다 낚시": "pesca en el mar", "황금어장": "caladero dorado",
    "미끼": "cebo", "월척": "pez récord", "모험의 서": "Adventurer's Tome",
    "셀레스티얼 보우": "Celestial Bow", "퀘이사 프로토콜": "Quasar Protocol", "퀘이사 시프트": "Quasar Shift", "궁니르": "Gungnir", "애로우 슬램": "Arrow Slam",
    "퓨실레이드": "Fusillade", "트라이 벡터": "Tri Vector", "스텔라 트레이스": "Stella Trace", "이그니션 드로우": "Ignition Draw", "크로스컷": "Crosscut",
    "체이싱 볼트": "Chasing Bolt", "볼트 스톰": "Bolt Storm", "롤링 스파이럴": "Rolling Spiral", "레조넌스 볼트": "Resonance Bolt",
    "디바이드 스톰": "Divide Storm", "블리츠 샷": "Blitz Shot", "피어싱 게일": "Piercing Gale", "백스텝 스캐터": "Backstep Scatter", "오버드로우": "Overdraw",
    "리포지셔닝": "Repositioning", "솔라 에너지": "Solar Energy", "포톤 애로우": "Photon Arrow", "실버 게이지": "Silver Gauge", "드로우 스킬": "habilidad Draw",
    "신궁": "Tracer Divine Archer", "포톤 리피터": "Photon Repeater", "광자 가속": "Photon Acceleration", "오로라 아처": "Aurora Archer",
    "스트릿 헌트리스": "Street Huntress", "무명의 사수": "Nameless Shooter",
    "임점": "mantenimiento de emergencia", "임시점검": "mantenimiento de emergencia", "순단": "microcorte de conexión",
    "직각": "grabado de clase", "직변권": "vale de cambio de clase", "직변": "cambio de clase", "점핑권": "Powerpass",
    "점핑": "subida directa de nivel", "지식전수": "Knowledge Transfer", "모코코 베이스캠프": "Mokoko Base Camp", "모베캠": "Mokoko Base Camp",
    "모배캠": "Mokoko Base Camp", "모캠": "Mokoko Base Camp", "압타": "skin de avatar", "전압": "avatar legendario", "드레드": "Dreadful Roar",
    "곰수사": "Wildsoul oso", "원트원클": "pasarlo a la primera", "입꾹닫": "callarse como si nada", "적반하장": "encararse teniendo la culpa",
    "다캐릭": "muchos personajes", "뇌빼기": "sin pensar", "컨닝페이퍼": "chuleta", "이병탁": "Lee Byeong-tak", "병탁": "Byeong-tak (el director)",
    "전재학": "Jeon Jae-hak", "딸깍": "hacerlo de un clic", "허수아비 배율": "multiplicador en el muñeco", "신캐": "clase nueva", "깼어": "pasarse la raid", "깼다": "pasarse la raid", "깼네": "pasarse la raid", "가챠": "gacha", "가차": "gacha", "아만": "Armen", "아크": "Ark",
    # Clases, núcleos y habilidades, tal como los acortan en el foro de cada clase
    "망소빙": "build Possession de Souleater", "광사부": "build Deathlord's Call de Souleater", "닼크센": "build Dark Moon de Souleater",
    "소울": "Souleater", "데무웰": "build Demon Fire de Artillerist", "탄질오": "build Ammo Collector de Artillerist", "화방": "Flamethrower",
    "네팜": "Napalm Shot", "텔포": "teletransporte", "오버히트": "Overheat", "옵드": "Shotgun Overload", "오버로드": "Shotgun Overload",
    "블하": "Bloodhound", "전탄": "Tactical Bullet", "종빠준": "Sign of Apocalypse con Quick Prep", "빠준": "Quick Prep",
    "키리": "Valkyrie", "폿키리": "Valkyrie support", "폿홀나": "Paladin support", "폿바드": "Bard support", "폿바": "Bard support",
    "신성검": "Holy Sword", "율법": "God's Decree", "신보": "Holy Protection", "빛충": "Light Shock", "차붕": "Rage Hammer de carga",
    "차징디트": "Destroyer de carga", "클래식중수": "Gravity Training clásico", "즉발": "instantáneo", "격폭": "Rage Explosion", "회오리": "Tornado",
    "블슬": "Blood Slash", "레더": "Red Dust", "퓨메": "Fury Method", "헬블": "Hell Blade", "파불": "Fire Bullet", "고기": "Lone Knight",
    "대붕": "Earth Collapse", "충억": "Shock Suppression", "충폭": "Shock Burst", "방천격": "Sweeping Kick", "철량추": "Thorn Jab",
    "창식": "Yeon-Style Spear Technique", "연격": "Barrage", "산군": "Lord of Tigers", "광파섬": "Speed of Light", "호령": "Tiger's Roar",
    "뇌호": "Lightning Tiger", "뇌호격": "Lightning Tiger Strike", "청염각": "Charging Kick", "수라결": "Asura War", "원기옥": "genkidama",
    "무상": "Shadowless",
    "피어싱": "Piercing Arrow", "버스팅": "Bursting Arrow", "니들레인": "Piercing Rain", "컨버전": "Conversion", "리퍼볼트": "Reaper Bolt",
    "스톰리피터": "Rapidfire", "그활": "Shadow Arrow", "로즈": "Midnight Rose", "잔향": "Echoes of the Banquet", "건법": "Way of the Gun",
    "무법": "Lawless Land", "기술슼": "Machinist Arthetinean Skill",
    "잠모닉": "Shadowhunter Reality's Faded Edge", "쉐닷": "Shadow Vortex", "콜옵": "Call of the Knife", "블링크": "Shadow Double",
    "황후": "Empress's Grace", "황제": "Order of the Emperor", "인풀마": "build Infinity Deck de Arcanist", "불완전": "Incomplete Combustion",
    "혹부": "Frost's Call", "종날": "Doomsday", "윈오뮤": "Wind of Music", "광시": "Rhapsody of Light", "음진": "Sonic Vibration", "해우물": "Sun Well",
    "교머너": "Summoner Communication Overflow", "순환상소": "Master Summoner Circulate", "고창섬너": "Summoner Ancient Spear", "마질": "Steed Charge",
    "기공": "Soulfist", "창술": "Glaivier", "도화": "Artist", "기상": "Aeromancer", "차술": "Dimensionalist", "가나": "Guardianknight",
    "약자 무시": "Disrespect", "정기 흡수": "Spirit Absorption", "에테르 포식자": "Ether Predator", "안정된 상태": "Stabilized Status",
    "안상": "Stabilized Status", "위기 모면": "Crisis Evasion", "급소 타격": "Vital Point Hit", "최대 마나 증가": "Max MP Increase",
    "마나 효율 증가": "MP Efficiency Increase", "마효증": "MP Efficiency Increase", "분쇄의 주먹": "Crushing Fist", "실드관통": "Shield Piercing",
    "달인의 저력": "Master's Tenacity", "여신의 가호": "Divine Protection", "폭발물 전문가": "Explosive Expert", "강화 방패": "Enhanced Shield",
    "선수필승": "Preemptive Strike", "부러진 뼈": "Broken Bone", "부뼈": "Broken Bone", "번개의 분노": "Lightning Fury", "마나의 흐름": "Magick Stream",
    "마흐": "Magick Stream", "바리케이드": "Barricade", "시선 집중": "Sight Focus", "속전속결": "All-Out Attack", "속속": "All-Out Attack",
    "전문의": "Expert", "정밀 단도": "Precise Dagger", "정단": "Precise Dagger", "노아드": "sin Adrenaline", "추진력": "Propulsion",
    # Combate, contenidos y vida de foro
    "자치적": "crítico propio", "딜증": "aumento de daño", "상면": "inmunidad a estados", "경직 면역": "inmunidad a tambaleo",
    "쿨정렬": "cuadrar los cooldowns", "극딜": "soltar todo el daño", "딜타임": "momento de pegar", "딜몰이": "ventana de burst", "전멸": "wipe",
    "처클": "primer clear", "클전분": "análisis de combate del clear", "밑강": "con equipo por debajo", "앜그": "Ark Grid",
    "스킬코드": "código de habilidades", "클뜯": "datamining", "비법소스": "truco secreto", "변신스킨": "skin de transformación", "배율": "multiplicador",
    "트라이팟": "grupo de progreso", "리롤": "reroll", "일퀘": "misión diaria", "증명의 전장": "Proving Grounds", "증전": "Proving Grounds",
    "경쟁전": "partidas competitivas", "섬멸전": "Team Deathmatch", "낙원": "Paradise", "카게": "Chaos Gate", "큐브": "Ebony Cube",
    "프론티어": "Guardian Frontier", "플필": "Platinum Fields", "영지": "Stronghold", "벌목": "Logging", "채광": "Mining", "고고학": "Excavating",
    "채집": "Foraging", "수렵": "Hunting", "낚시": "pesca", "유물도구": "herramienta reliquia", "유물삽": "pala reliquia", "세계수의 잎": "World Tree Leaf",
    "세계수": "World Tree", "섬 순회": "recorrido por las islas", "섬밀기": "hacer islas",
    "노방종": "directo sin fin", "찍먹": "probarlo un poco", "뇌정지": "quedarse en blanco", "무과금": "sin gastar dinero", "갓겜": "juegazo",
    "망겜": "juego acabado", "훈수": "consejos de espectador", "치특신기": "Crit, Specialization, Swiftness y Prowess", "특치기": "Specialization, Crit y Prowess", "특기신": "Specialization, Prowess y Swiftness", "치신기": "Crit, Swiftness y Prowess", "구해요": "busco", "구합니다": "busco", "구함": "busco",
    # Chino
    "反击": "counter", "破防": "romper defensa", "爆发": "burst", "辅助": "support", "输出": "DPS", "副本": "raid",
}
# Habilidades de todas las clases, de la misma fuente. Solo nombres de cuatro
# sílabas o más: los cortos ("돌진", carga) son palabras corrientes.
HABILIDADES = """
가디언 백래시=Guardian Backlash; 가디언의 낙뢰=Guardian's Thundercrack; 가디언의 수호=Guardian's Protection; 가디언즈 크래시=Guardian Clash;
간파 베기=Foresight Slash; 갈고리 사슬=Hook Chain; 개틀링건=Gatling Gun; 갤럭시 브레이크=Galaxy Break; 건너 찌르기=Cross Thrust;
게이트 오브 이럽션=Gate of Eruption; 경계 돌파=Boundary Break; 계시의 검=Sword of Revelation; 계시의 진격=Approach of Revelation;
계시의 집행=Execution of Revelation; 고대의 창=Ancient Spear; 고스트 스텝=Ghost Step; 고압열탄=Pressurized Heatbomb;
고어 블리딩=Gore Bleeding; 고전압탄=High Voltage Bullet; 골든 아이=Golden Eye; 공간 베기=Airsplitter; 공간 절단=Spatial Slash;
공간 조작=Spatial Manipulation; 공의연무=Spear Dive; 공중 폭격=Air Raid; 과충전 배터리=Overcharged Battery; 구원의 은총=Blessing of Salvation;
구원의 터=Salvation Site; 권왕의 진격=Brawl King's Advance; 그라비티 임팩트=Gravity Impact; 그라비티 컴프레이션=Gravity Compression;
그라비티 포스=Gravitational Energy; 그라운드 스매시=Ground Smash; 그라인드 체인=Grind Chain; 그림자 화살=Shadow Arrow; 극상마섬광=Decimation Ray;
글러트니=Gluttony; 금강난격=Adamantine Assault; 급소 베기=Deadly Slash; 기동 타격=Mobile Shot; 길로틴 스윙=Guillotine Swing;
길로틴 스핀=Guillotine Spin; 까마귀 대소동=Crow Commotion; 까마귀 대행진=Crow Parade; 꼬리 바람=Tailwind; 꿀밤 강타=Smack Smite;
끈적이는 이끼늪=Sticky Moss Swamp; 나르가의 칼날=Narr's Blade; 나선의 추적자=Spiral Tracker; 낙일멸천옥=Falling Sun; 난타연권=Battering Fists;
날아가기=Fly; 날카로운 창=Sharp Gunlance; 내공연소=Energy Combustion; 내려찍기=Downward Strike; 너머 베기=Cross Slash; 네오 파이어=Neo Fire;
네이팜탄=Napalm Shot; 넬라시아의 기운=Nelasia's Energy; 뉴트럴라이저=Neutralizer; 다연장로켓포=Multi-Rocket Launcher; 다이빙 슬래쉬=Diving Slash;
다크 리저렉션=Dark Resurrection; 다크 악셀=Dark Axel; 다크니스 블라스트=Darkness Blast; 단죄의 성흔=Judgment Stigmata;
단죄의 속삭임=Whisper of Judgment; 단죄의 쇄도=Crushing Condemnation; 단천벽력수=Skysplitting Fist; 대구경 폭발 탄환=High-Caliber HE Bullet;
대쉬 어퍼 파이어=Dash Upper Fire; 대지 붕괴=Earth Collapse; 대지파쇄권=Earthbreaker; 댄싱 오브 스파인플라워=Dancing of Spineflower;
댄싱 오브 퓨리=Dance of Fury; 더 페이탈리티=Fatality; 더블 슬래쉬=Double Slash; 데굴방아=Rolling Wheel; 데드 엔드=Dead End; 데들리 케이지=Deadly Cage;
데모닉 슬래쉬=Demonic Slash; 데몬 그랩=Demon's Grip; 데몬 비전=Demon Vision; 데몰리션=Demolition; 데스 브링어=Deathbringer;
데스 사이드=Deathscythe; 데스 센텐스=Death Sentence; 데스 슬래쉬=Deathly Slash; 데스 야드=Death Yard; 데스 오더=Death Order;
데스 위핑=Death Slash; 데스 콤비네이션=Deadly Combination; 데스 클로=Death Claw; 데스 피날레=Fatal Finale; 데스파이어=Death Fire;
데스페라도=Desperado; 데시메이트=Decimate; 돌개바람=Tornado; 두둥실 여우곰=Floating Foxbear; 둠스 데이=Doom Shot; 뒤틀린 운명=Twisted Fate;
드레드노트=Dreadnaught; 디스토션=Distortion; 디스트럭션=Destruction; 딥 임팩트=Deep Impact; 라그나 브레이크=Ragna Break;
라그나 블레이드=Ragna Deathblade; 라바 블래스트=Lava Blast; 라스트 그래피티=Glowing Brand; 라이징 스피어=Rising Gunlance; 라이징 클로=Rising Claw;
라이트닝 볼텍스=Lightning Vortex; 라이트닝 볼트=Lightning Bolt; 래피드 샷=Rapid Shot; 래피드 파이어=Quick Fire; 러닝 글레이셔=Rushing Glacier;
러닝 크래쉬=Running Crash; 러스트 네일=Rusted Nail; 레드 더스트=Red Dust; 레이 오브 루인=Ray of Ruin; 레이네의 가호=Reine's Protection;
레이저 블레이드=Laser Blade; 레이지 블레이드=Rage Deathblade; 레이지 스피어=Rage Spear; 레이지 슬래셔=Rage Slasher; 레인 오브 불릿=Bullet Rain;
레퀴엠 델 솔=Requiem del Sol; 렌딩 피니셔=Rending Finisher; 루나틱 엣지=Lunatic Edge; 루인 러쉬=Ruining Rush; 리듬 벅샷=Rhythm Buckshot;
리버스 그래비티=Reverse Gravity; 리벤지 블로우=Vengeful Blow; 리벤지 스피어=Avenging Spear; 리탈 스피닝=Lethal Spinning; 리프 블로우=Leaping Blow;
리프 어택=Leap Attack; 마구 쪼기=Ruthless Pecking; 마력의 결정체=Crystalline Magick; 마력의 질주=Steed Charge; 마리포사=Mariposa;
마엘스톰=Maelstrom; 마운틴 크래쉬=Mountain Crash; 마운틴 클리브=Mountain Cleave; 마주바람=Face to Face; 마탄의 사수=Sharpshooter;
맹룡난무=Dragon's Rampage; 맹룡열파=Raging Dragon Slash; 메일스톰=Maelstrom; 메테오 스트림=Meteor Stream; 몰아치기=Rage;
몽중백화원=Dream Blossom Garden; 무간의 옥=Eternal Imprisonment; 문라이트 소닉=Moonlight Sonic; 물의 정령=Water Elemental;
미사일 런처=Missile Launcher; 미사일 포화=Missile Barrage; 미사일 폭격=Homing Barrage; 미티어 크래시=Meteor Crash; 민첩한 사격=Dexterous Shot;
밀고 나가기=Continuous Push; 바그론의 광란=Bagron's Frenzy; 바그론의 분노=Bagron's Wrath; 바람송곳=Wind Gimlet; 바람의 속삭임=Wind's Whisper;
방출된 의지=Released Will; 방패 격동=Shield Shock; 방패 돌진=Shield Charge; 방패 밀치기=Shield Bash; 배틀쉽 오퍼레이션=Battleship Operation;
백 플러쉬=Dealer's Flip; 백플립 스트라이크=Backflip Strike; 버서크 퓨리=Berserk Fury; 버스트 블로우=Surge Blow; 버스트 캐넌=Surge Cannon;
버스팅 플레어=Bursting Flare; 번개의 속삭임=Lightning Whisper; 베스티지=Vestige; 보이드 스트라이크=Void Strike; 볼케이노 이럽션=Volcanic Eruption;
불릿 해일=Bullet Hail; 불스 아이=Bullseye; 불협화음=Dissonance; 브레스 오브 엠버레스=Embereth's Breath; 브레이브 슬래쉬=Brave Slash;
브레이킹 문=Breaking Moon; 브뢴디아의 계시=Brundia's Epiphany; 브뢴디아의 성역=Brundia's Sanctuary; 브뢴디아의 의식=Brundia's Ritual;
브뢴디아의 화신=Brundia's Incarnation; 브루탈 임팩트=Brutal Impact; 브루탈 크로스=Brutal Cross; 블라우어 블리츠=Blauer Blitz; 블랙 미스트=Black Mist;
블러드 마쉬=Blood Marsh; 블러드 매서커=Blood Massacre; 블러드 볼텍스=Blood Vortex; 블러드 슬래시=Blood Slash; 블러드 피어싱=Bloody Piercing;
블러디 버스트=Bloody Surge; 블레이드 댄스=Blade Dance; 블레이드 스톰=Blade Storm; 블레이드 어설트=Blade Assault; 블레이즈=Blaze;
블레이즈 스윕=Blaze Sweep; 블레이즈 플래시=Blazing Flash; 블리츠 러시=Blitz Rush; 빙글빙글 꽝=Ursine Windup; 빛의 광시곡=Rhapsody of Light;
빛의 충격=Light Shock; 사운드 쇼크=Sound Shock; 사운드 웨이브=Sound Wave; 사운드 홀릭=Soundholic; 사이즈믹 해머=Seismic Hammer;
사일런트 스매셔=Silent Rage; 사형 집행=Enforce Execution; 샤벨 스팅거=Piercing Blade; 샤프 슈터=Sharpshooter; 샷건 연사=Shotgun Rapid Fire;
샷건의 지배자=Shotgun Dominator; 서프라이즈 어택=Surprise Attack; 선풍용류각=Leaping Dragon; 선풍참혼=Soul Cutter; 섬광 베기=Flash Slash;
섬광 찌르기=Flash Thrust; 섬열란아=Flash Heat Fang; 성운멸쇄권=Nebula Crusher; 세렌디피티=Serendipity; 세븐 샷건=Seven Shotguns;
셀레스티얼 레인=Celestial Rain; 소나티네=Sonatina; 소드 스톰=Sword Storm; 소용돌이=Whirlpool; 소울 드레인=Soul Drain; 소울 디바이드=Soul Divide;
소울 시너스=Reaper's Scythe; 소울 앱소버=Soul Absorber; 숄더 차지=Shoulder Charge; 수호의 맹세=Guardian's Oath; 수호의 연주=Guardian Tune;
순간 타격=Instant Hit; 순간 폭발=Flash Explosion; 숭고한 도약=Seraphic Leap; 숭고한 맹세=Seraphic Oath; 숭고한 해일=Seraphic Hail;
쉐도우 나이프=Shadow Knife; 쉐도우 닷=Shadow Vortex; 쉐도우 스톰=Shadow Storm; 쉐도우 트랩=Shadow Trap; 슈퍼 노바=Supernova; 스나이프=Snipe;
스크래치 딜러=Scratch Dealer; 스트림 오브 엣지=Lightstream; 스티그마=Stigma; 스파이럴 블레이드=Spiral Deathblade; 스파이럴 애로우=Spiral Arrow;
스파이럴 엣지=Spiral Edge; 스파이럴 플레임=Spiral Flame; 스펙트럴 코핀=Spectral Coffin; 스피닝 다이브=Spinning Dive; 스피닝 대거=Spinning Dagger;
스피닝 소드=Spinning Sword; 스피닝 웨폰=Spinning Weapon; 스피닝 플레임=Spinning Flame; 스피릿 캐치=Spirit Catch; 스피어 샷=Gunlance Shot;
스핀 커터=Spincutter; 슬러그 샷=Slugshot; 시간 분쇄=Temporal Crush; 시간의 굴레=Shackles of Time; 시크릿 가든=Secret Garden;
신룡창세=Divine Dragon Creation; 신비한 쇄도=Mysterious Stampede; 신성 지역=Holy Area; 신성 폭발=Holy Explosion; 신성한 보호=Holy Protection;
신성한 정의=Divine Justice; 신의 분노=Wrath of God; 신의 율법=God's Decree; 신의 증명=Divine Confirmation; 실드 대시=Shield Dash;
심판의 날=Judgment Day; 심판의 빛=Light of Judgment; 심판의 시간=Hour of Judgment; 심판의 창=Lance of Judgment; 심판자 켈시온=Judge Kelsion;
심포니 칸타빌레=Symphony Melody; 심포니아=Symphonia; 싱크 프로토콜=Sync Protocol; 싹쓸바람=Wiping Wind; 썸머솔트샷=Somersault Shot;
쏜살 바람새=Fleeting Gale Bird; 쓰러스트=Thrust; 쓰러스트 임팩트=Thrust Impact; 아바돈 플레임=Abaddon's Flame; 아발란체=Avalanche; 아스타로스=Astaros;
아이스 애로우=Rime Arrow; 아카샤의 너울=Akasha's Wave; 아토믹 애로우=Atomic Arrow; 아토믹 익스플로전=Atomic Explosion; 아포칼립스=Apocalypse;
안식의 비=Requiem Rain; 안식의 재=Requiem Ash; 안식의 폭풍=Requiem Storm; 알리사노스의 격노=Alithanes's Rage; 알리사노스의 빛=Alithanes's Light;
알리사노스의 심판=Alithanes's Judgment; 알리사노스의 헌신=Alithanes's Devotion; 애로우 샤워=Arrow Shower; 애로우 해일=Arrow Wave;
어나힐레이션 모드=Annihilation Mode; 어설트 블레이드=Assault Blade; 어스 스매셔=Earth Smasher; 어스 슬래쉬=Earth Cleaver; 어스 웨이브=Earth Wave;
어스 이터=Earth Eater; 어웨이큰=Awaken; 어퍼 슬래쉬=Upper Slash; 언리미티드 셔플=Unlimited Shuffle; 업의 경계=Karmic Verdict;
에너지 방출=Energy Discharge; 에너지 버스터=Energy Buster; 에너지 필드=Energy Field; 에어 스트라이크=Air Strike; 엑셀리온 빔=Echelon Beam;
엔비스카의 권능=Enviska's Might; 엘레기안의 손길=Elegian's Touch; 엘리멘탈 리액트=Esoteric Reaction; 여래신장=Celestial Palm;
여름 햇살=Summer Sunlight; 여우 구슬=Fox Orb; 여우 꼬리물기=Fox Illusion; 여우 불꽃=Fox Flame; 여우 폴짝=Fox Leap; 여우불의 춤=Fox Fire Dance;
연막 화살=Smokescreen Arrow; 연속전격=Flashstep; 연쇄 돌풍=Hurricane Chain; 연의붕권=Yeon Galestorm Strike;
연환파신권=Chain Destruction Fist; 열혈폭격=Blazing Bombardment; 오라토리오=Oratorio; 오버드라이브=Overdrive; 와일드 러시=Wild Rush;
와일드 스톰프=Wild Stomp; 와일드 슬래쉬=Wild Slash; 와일드 어퍼=Wild Uppercut; 용맹의 포효=Roar of Courage; 용왕불패=Undefeated Dragon King;
용의 강림=Dragon Advent; 우당탕탕 대난투=Chaos Brawl; 우레바람=Thunderwind; 운명의 부름=Call of Destiny; 운명의 수레바퀴=Wheel of Fortune;
원샷원킬=One Shot One Kill; 윈드 블레이드=Wind Blade; 윈드 오브 뮤직=Wind of Music; 윙 스팅어=Soaring Strike; 윙드 스피릿=Winged Spirit;
유성 낙하=Falling Star; 유성 찌르기=Meteor Strike; 유성강천=Starfall Pounce; 율동의 하프=Harp of Rhythm; 음양신장=Yin Yang Palm;
음파 진동=Sonic Vibration; 음표 뭉치=Note Bundle; 이동 베기=Moving Slash; 이블리스토=Reaper's Call; 이스케이프=Fiery Escape;
이퀄리브리엄=Equilibrium; 이터널 플래시=Eternal Flash; 익스큐션=Execute; 익스플로전=Explosion; 익스플로전 피니셔=Exploding Finisher;
인듀어 페인=Endure Pain; 인페르노=Inferno; 일망 타진=Roundup Sweep; 일월신권=Celestial Fist; 일점 관통=Pinpoint Strike; 일제 사격=Salvo;
임페일 쇼크=Piercing Shock; 잔혹한 추적자=Cruel Tracker; 잠룡승천축=Sweeping Hidden Dragon; 적룡필살=Deadly Red Dragon;
전기 폭풍=Electric Storm; 전류 방출=Electricity Release; 전방 찌르기=Forward Thrust; 전방 포격=Forward Barrage; 전술 사격=Strategic Fire;
전진 찌르기=Lunging Stab; 전진의 일격=Charging Blow; 전진패도격=Advancing Strike; 절멸의 탄환=Dual Buckshot; 점프 포격=Jump Barrage;
점핑 스매쉬=Jumping Smash; 정의 실현=Justice Served; 정의 집행=Execution of Justice; 정의의 검=Sword of Justice; 제노사이드=Demonic Clone;
조준 사격=Aimed Shot; 종말의 날=Doomsday; 종말의 부름=Apocalypse Call; 종말의 전조=Sign of Apocalypse; 죽음의 선고=Death Rattle;
죽음의 운명=Deathbound; 죽음의 전주곡=Prelude of Death; 죽음의 표적=Mark of Death; 중력 폭발=Gravity Explosion; 증오의 함성=Shout of Hatred;
지진 방아=Earthquake Pound; 진 용출권=Potent Rising Fist; 진 파공권=Explosive Fist; 진리의 륜=Circle of Truth; 진리의 선고=Truth's Decree;
질주 베기=Dash Slash; 집요한 추적=Stalker; 집행자의 검=Executioner's Sword; 징벌의 파도=Punishing Wave; 짙은 안개=Thick Fog;
차원 가르기=Rift Cutter; 차원의 틈=Dimensional Break; 차지 스팅거=Charged Stinger; 천견지종=Heavenly Punishment;
천기심권=Celestial Force Barrage; 천류나선장=Heavenly Spiral Palm; 천문격파=Celestial Door; 천상의 연주=Heavenly Tune;
천상의 축복=Heavenly Blessings; 천왕지무=Heavenly King's War Dance; 천지파권=Heaven and Earth Strike; 천하군림보=Rule the World;
천하섬멸옥=World Decimation; 철포난격=Iron Cannon Blow; 청룡출수=Blue Dragon's Claw; 청월난무=Zaffre Nova; 체인 소드=Chain Sword;
체인 스트라이크=Chain Strike; 체인 오브 벤전스=Chain of Vengeance; 체크메이트=Checkmate; 초신마섬광=Supernova Purgation Ray; 초신성 폭발=Supernova;
초월자의 심판=Transcendent Judgment; 최후의 만찬=Last Request; 카덴차 델 루나=Cadenza de la Luna; 카오틱 블레이드=Chaotic Deathblade;
카운터 스피어=Counter Gunlance; 칸의 영역=Kahn's Territory; 코멧 스트라이크=Comet Strike; 콘체르토=Concerto; 콜 오브 나이프=Call of the Knife;
쿼드라 엑셀레이트=Quadra Accelerate; 퀘이크 스매시=Quake Smash; 크라임 해저드=Crime Hazard; 크레모아 지뢰=Claymore Mine; 크로스 블레이드=Cross Blade;
크루얼 커터=Cruel Cutter; 크루얼 피어스=Cruel Pierce; 크림슨 브레이커=Crimson Breaker; 클레이 폭격=Clay Bombardment; 타겟 다운=Target Down;
터닝 슬래쉬=Turning Slash; 테라 브레이크=Terra Break; 템페스트 슬래쉬=Tempest Slash; 트윈 쉐도우=Twin Shadows; 파쇄의 강타=Crushing Smite;
파워 브레이크=Power Break; 파워 숄더=Power Shoulder; 파워 스트라이크=Power Strike; 파이널 블로=Final Blow; 파이어 불릿=Fire Bullet;
파천섬광=Eye of the Storm; 판결 집행=Execution of Judgment; 팬텀 댄서=Phantom Dancer; 퍼니싱 드로=Punishing Draw; 퍼펙트 샷=Perfect Shot;
퍼펙트 스윙=Perfect Swing; 펄스 파이어=Pulse Fire; 페이탈 소드=Fatal Sword; 페이탈 웨이브=Fatal Wave; 펜리르의 전령=Fenrir's Messenger;
포인트 익스클루션=Point Exclusion; 포커스 샷=Focused Shot; 포탑 소환=Summon Turret; 폭풍의 서곡=Prelude of Storm; 폴른 루인=Fallen Ruin;
풀배럴 캐넌=Full Barrel Cannon; 풍랑주의보=Storm's Approach; 풍뢰일광포=Tempest Blast; 퓨리 메소드=Fury Method; 퓨리 블레이드=Fury Blade;
퓨리어스 클로=Furious Claw; 프랜지 사이드=Frenzy Scythe; 프렌지 스윕=Frenzy Sweep; 프로젝트 타이탄=Project Titan; 프리즈매틱 미러=Prismatic Mirror;
프리즌 불릿=Bullet Prison; 플라잉 스트라이크=Flying Strike; 플라즈마 불릿=Plasma Bullet; 플라즈마 스톰=Plasma Storm; 플래시 블레이드=Flash Blade;
플래시 블링크=Flash Blink; 플레임 블레이드=Flame Deathblade; 피니쉬 스텝=Finishing Step; 피니쉬 스트라이크=Finish Strike; 피스키퍼=Peace Keeper;
피어스 쏜=Piercing Thorn; 하베스트=Harvest; 하이퍼 빅뱅=Hyper Big Bang; 허리케인 소드=Hurricane Sword; 헤드 헌트=Head Hunt;
헤비 크러쉬=Heavy Crush; 헤비 터렛=Heavy Turret; 헬 블레이드=Hell Blade; 혹한의 부름=Frost's Call; 화염방사기=Flamethrower;
화조강림=Phoenix Advent; 환무월명권=Butterfly Sting; 황혼의 눈=Eye of Twilight; 황후의 기사=Knight of the Empress; 회선격추=Bolting Crash;
회심의 일격=Critical Blow; 회오리 걸음=Tornado Dance; 회전 베기=Spin Slash; 회피 사격=Evasive Fire; 휘두르기=Swing
"""
# Núcleos del Ark Grid, personajes (por sus cartas), zonas, islas, tripulantes y melodías.
NOMBRES = """
콤비네이션=Combination; 전술 제어=Tactical Control; 신의 권능=Divine Power; 블러드 하운드=Bloodhound; 피어싱 애로우=Piercing Arrow; 퀀텀 오퍼레이티브=Quantum Operative;
티거 미스트리스=Eye of the Tigress; 충격 폭주=Shock Burst; 파천섬결=Sky Shattering Strike; 연격강타=Smite Barrage; 적룡의 기운=Red Dragon Energy;
정령 결속=Elemental Entwinement; 엣지 오브 페이트=Edge of Fate; 불굴의 세레나데=Serenade of Fortitude; 마력의 촉매=Magick Catalyst; 블레이드 버스트=Deathblade Surge;
달의 향기=Moonscent; 아더 디멘션=Another Dimension; 파죽지세=Unstoppable Force; 변신술사=Shapeshifter!; 타임 키퍼=Timekeeper; 오버 파워=Overpower;
차원 붕괴=Dimensional Collapse; 성스러운 일격=Sacred Strike; 분노압축=Compressed Fury; 에이전트 SMG=SMG Agent; 슛 앤 스쿳=Shoot & Scoot;
연회의 잔향=Echoes of the Banquet; 광류연파=Brilliant Rush; 극의귀원=Enlightened Origin; 적룡연격=Red Dragon Barrage; 강화 폭주=Enhanced Burst;
인피니티 덱=Infinity Deck; 템페스트 리프레인=Tempest Refrain; 불완전 연소=Incomplete Combustion; 살상연희=Slaughter Spectacle; 이터널 블러드=Eternal Blood;
달의 낙하=Falling Moon; 래피드 데스=Swift Demise; 기류 조절=Current Control; 일필휘지=Single Stroke; 곰은 사람을 찢어=Bear Frenzy; 매니페스트=Manifest;
왜곡된 시간선=Twisted Timeline; 심판 예고=Forewarned Judgment; 격노폭발=Rage Explosion; 속삭이는 검=Whispering Sword; 샷건 오버로드=Shotgun Overload;
버스팅 애로우=Bursting Arrow; 펄스 노바=Pulse Nova; 포화 전차=Bombardier Tank; 트루 에임=True Aim; 충격 억제=Shock Suppression; 백연쇄공=Hundred Chain Strike;
삼문 개방=Opening Three Gates; 연가 창식=Yeon-Style Spear Technique; 충전된 충격=Charged Shock; 루인 서브셋=Ruin Subset; 쇼크 루프=Shock Loop;
종말의 시작=Beginning of the End; 블레이드 러시=Deathblade Rush; 오미너스=Ominous; 두 개의 달=The Two Moons; 망자의 발걸음=Footsteps of the Dead;
여우가 될 운명=Fox-To-Be!; 차원 소멸=Dimensional Annihilation; 방패 연계=Shield Combo; 천상의 대리인=Heavenly Agent; 차오르는 분노=Seething Fury;
빛의 은총=Light's Grace; 섀도우 불릿=Shadow Bullet; 볼트 랩터=Bolt Raptor; 아스트라 슈트=Astral Suit; 탄약 수집가=Ammo Collector; 미드나잇 로즈=Midnight Rose;
무영무상=Shadowless; 패황불패=Undefeated Overlord; 질풍연격=Galewind Barrage; 세라픽 엑센트=Seraphic Accent; 아츠 마스터=Art Master; 서프레서=Devil Suppression;
갈증의 악몽=Ravening Nightmare; 싸라기눈=Graupel; 햇살의 품=Sun's Embrace; 무한 각성=Infinite Awakening; 차지 인핸스=Charge Enhancement;
공간 검술=Spatial Swordcraft; 파워드라이브=Power Drive; 중력 파괴=Gravity Destruction; 성스러운 맹약=Sacred Oath; 퀘이사 캐넌 슈트=Quasar Cannon Suit;
데몬 파이어=Demon Fire; 무법지대=Lawless Land; 반복 도약=Repeated Leap; 무상기연=Supreme Connection; 화룡순환=Undying Fire Dragon; 연가일섬=Yeon-Style Slash;
노말 인핸스=Normal Enhancement; 브레이브 엑센트=Brave Accent; 집중의 일격=Focused Strike; 서징 스톰=Surging Storm; 치명적인 발걸음=Lethal Step;
사신의 부름=Deathlord's Call; 마른 하늘에 날벼락=Bolt From the Blue; 브랜디쉬=Brandish; 찌르기의 대가=Master Impaler; 홀드 엣지=Holding Edge; 그라비티 코어=Gravity Core;
빛의 축복=Blessing of Light; 빛이 생명을 새긴다=Light Carves Life; 데드 토스=Deadly Tracker; 타이탄 슈트=Titan Suit; 투지 억제=Tenacity Suppression;
축기회류=Force Cycle; 오기강체=Quintuple Resilience; 맹룡오격=Raging Dragon Quintuple Strike; 그림자 주먹=Shadow Fist; 임팩트 메이트=Impact Check;
아리아 엑센트=Aria Accent; 매시브 컨슘=Mass Absorption; 피의 갈증=Blood Thirst; 살귀의 밤=Ghastly Evening; 해님이 지켜줘요=Sun's Protection; 까마귀의 왕=Crow King;
에이펙스=Apex; 차원 절단=Severed Dimension; 피의 순환=Blood Circulation; 완벽한 제어=Absolute Control; 방어 전술=Defense Tactics; 징벌의 시간=Hour of Punishment;
단죄의 칼날=Blade of Judgment; 종언의 기사=Knight of Finality; 산탄강화=Buckshot Enhancement; 버드 스트라이크=Avian Strike;
생체 개조 기술=Bio Modification Technique; 래피드 탱크=Rapid Tank; 연환섬멸=Chain Annihilation; 초강풍각=Mighty Wind Kick; 일점 집중=Pinpoint Focus;
천뢰포효=Storm's Roar; 권왕태세=Brawl King Stance; 결속 증폭=Amplified Entwinement; 엣지 콤보=Edge Combo; 기원의 세레나데=Pious Serenade; 점화의 문장=Ignition Emblem;
버스트 코어=Surge Core; 블러디 데몬=Bloody Demon; 페르소나=Persona; 우산의 춤=Umbrella Dance; 조화의 완성=Perfect Harmony; 노바 플레임=Nova Flame;
컴바인 웨폰=Combine Weapon; 오버 버스트=Over Surge; 스트라이크 포인트=Strike Point; 천상의 검=Heavenly Sword; 빛의 안식=Light's Rest; 무결점 조준=Flawless Aim;
실버 레인=Silver Rain; 불릿 템페스트=Bullet Tempest; 과열된 포탄=Overheated Shell; 체인지 암즈=Weapon Switch; 대지 연타=Earth Combo; 천류섬열풍=Heavenly Squall;
귀원화신=Origin State; 진 파천섬광=Ultimate Eye of the Storm; 폭주 집중=Burst Focus; 체인 드로우=Chain Draw; 세컨드 임팩트=Second Impact; 쌍검난무=Twin Swords Dance;
사일런트=Silent; 상승기류=Upward Current; 리버레이션=Liberation; 브레이크 대시=Break Dash; 중력 질주=Gravity Run; 랜스 차지=Gunlance Charge;
광란의 해결사=Frenzied Specialist; 특제 고폭약=Special High Explosive; 에너지 아포칼립스=Apocalyptic Energy; 세이프 존=Safehouse; 방패 조준=Shield Targeting;
회기탄환=Recovery Bullet; 벽뢰호각=Thunderclap Strike; 강풍 진화=Ever-Changing Gale; 루인 풀셋=Ruin Full Set; 조화의 연주=Harmonious Confluence;
반복된 종말=Repeated Apocalypse; 데스 블리츠=Death Blitz; 미닛 템포=Minute Tempo; 어둠의 격류=Dark Torrent; 천상의 결의=Heavenly Resolve; 코어 임팩트=Core Impact;
빛의 서사=Epic of Light; 하늘의 지배자=Midair Maven; 버드 스톰=Avian Storm; 퍼펙트 싱크=Perfect Sync; 질풍 포병=Galewind Artillerist; 철갑파쇄탄=Armor-Piercing Shell;
투지 강화=Fighting Spirit Enhancement; 진무상격=True Rising Fist; 패황지도=Way of the Overlord; 맹룡의 기운=Raging Dragon Energy;
개 파천섬광=Awakened Eye of the Storm; 황제의 심장=Emperor's Heart; 세라픽 펄스=Seraphic Pulse; 아츠 코어=Arts Core; 트리니티 코어=Trinity Core;
치명적 악몽=Fatal Nightmare; 크레센트=Luminous Crescent; 비바람이 치던 바다=Stormy Sea; 환수 해방=Phantom Beast Liberation; 검술 강화=Swordcraft Enhancement;
래피드 슬래쉬=Rapid Slash; 중력 순환=Gravitational Circulation; 함성 돌진=War Cry Charge; 신성한 대의=Divine Cause; 분노격화=Fury Escalation;
구원의 서약=Pledge of Salvation; 긴박한 해결사=Emergency Specialist; 고강도 케이블=Reinforced Cable; 제로 펄스 에너지=Zero Pulse Energy;
무한 연소=Infinite Combustion; 불릿 무빙=Bullet Blitz; 치명적인 도약=Fatal Leap; 신장대멸겁=Divine Extermination; 화룡진천=Fire Dragon Skyshaker;
비기승화=Apotheosis; 뇌호파천=Lightning Tiger Break; 오쉬의 지원=Osh's Support; 스택 홀드=Stack Hold; 브레이브 펄스=Brave Pulse; 라스트 스피어=Final Spear;
환영문짝=Illusory Door; 플러리쉬=Flourish; 사이클론 슬래쉬=Cyclone Slash; 몰아치는 중력=Gravitational Rush; 여명이 세상을 깨우는 순간=Break of Dawn;
이터널 리볼버=Eternal Revolver; 연사 보조기=Rapid Fire Support; 어썰트 타이탄=Assault Titan; 상시 강화=Continuous Enhancement; 연환 타격=Chain Hit;
파한오의=Void Ascension; 정령의 고리=Elemental Ring; 다크 메이트=Dark Check; 아리아 펄스=Aria Pulse; 블레이드 웨이브=Deathblade Wave; 서브 스톰=Substorm;
달이 내린 예언=Lunar Prophecy; 까마귀 내려온다=Crow's Descent; 도미넌트=Dominant; 분쇄 폭풍=Crushing Storm; 끊어진 사슬=Broken Chains; 방어 포격=Defensive Barrage;
참하는 검=Punishing Sword; 진정한 종언=True End; 탄환 폭발=Bullet Explosion; 자동 제어 스코프=Smart Scope; 배터리 출력 강화=Battery Output Enhancement;
시 오브 파이어=Sea of Fire; 오브 폭발=Orb Explosion; 극선풍각=Ultimate Wind Kick; 뇌호극권=Lightning Tiger Fist; 권왕십이식=Brawl King Twelve Forms;
증폭 공명=Amplified Resonance; 원소의 잔향=Elemental Echo; 피의 폭발=Bloody Explosion; 할루시네이션=Delusory Sights; 이계의 지배자=Otherworldly Monarch;
휘몰아치기=Driving Hit; 끝없는 파죽=Endless Shattering Strike; 돌격 곰 여우=Tandem Charge; 라스트 스탠드=Last Stand; 결합 강화=Fusion Enhancement;
몰아치는 해방=Turbulent Release; 확정된 포격=Confirmed Attack; 신성한 검=Divine Sword; 성휘의 집행=Holy Blade's Execution; 아이언 사이트=Iron Sights;
일렉트릭 노바=Electric Nova; 소각 집행=Incinerating Execution; 타임 온 타겟=Time on Target; 파공나선=Piercing Spiral; 한 점 돌파=Single Point Breakthrough;
쌍극광폭진=Dual Berserk Circle; 파천 돌파=Skyshatter; 명령 각성=Command Awakening; 페이탈 핸드=Fatal Hand; 사운드 블리츠=Sound Blitz; 삼중 파동=Triple Wave;
쾌도난마=Swift Resolution; 치명적인 할퀴기=Critical Claws; 암살자의 그림자=Assassin's Shadow; 수확의 밤=Deathly Harvest; 일점돌파=Breakthrough; 엑스큐셔너=Executioner;
무모한 한방=Reckless Blow; 크로스 랜스=Cross Gunlance; 꿰뚫는 검=Piercer; 신중한 강타=Deliberate Smite; 지배자의 탄환=Dominator Shell; 도트 사이트=Dot Sight;
제로백 버스트=Accelerated Burst; 축기탄공=Energy Burst; 용류 강화=Dragon Style Enhancement; 맹룡 회도=Raging Dragon Slash; 섬호뇌격=Thunderflash Strike;
포스 건틀릿=Force Gauntlet; 전술 명령=Tactical Command; 루인 마이너셋=Ruin Minor Set; 듀얼 쇼크=Binary Shock; 종말의 시=Apocalyptic Poem;
얼음과 불의 검=Frostfire Blade; 혼돈의 악마=Chaos Demon; 데스 루프=Death Loop; 강풍일섬=Gale Slash; 별빛 여우=Starlight Fox; 추격 시작=Start Pursuit;
검의 기도=Sword's Prayer; 수호의 선고=Declaration of Protection; 불릿 샤워=Bullet Shower; 레이저사이트=Laser Sight; 초감각 동기화=Extrasensory Synchronization;
아이언 샤워=Iron Rain; 극멸진공=Annihilating Void; 창풍극의=Ultimate Azure Gale; 이중 비기=Dual Technique; 신왕화신=Divine King's Manifestation;
다크 콜렉션=Dark Collection; 페이탈 스트라이크=Lethal Strike; 급습 악몽=Nightmarish Plunge; 그믐의 지배자=Dark Moon Monarch; 눈에 돌넣기=Snow Shower Tempest;
분침 조정=Minute Hand Calibration; 바위 칼날=Rock Blade; 전차 돌진=Chariot Charge; 폭발의 기도=Prayer of Divine Surge; 수호의 륜=Ring of Protection;
실버 불릿=Silver Bullet; 근력 보조 장갑=Strength Support Gloves; 아틸러리 스탠스=Artillery Stance; 풀 매거진=Full Magazine; 흑룡의 도약=Black Dragon's Leap;
폭룡천상=Rising Fiery Dragon; 초극뇌연격=Cloudburst Barrage; 창세의 힘=Power of Creation; 셔플 댄스=Shuffle Dance; 사운드 플러드=Sound Deluge;
사신의 힘=Deathlord's Power; 차원의 문=Dimensional Gate; 붕붕 펀치=Boom Boom Punch; 찌르기 연계=Chain Thrust; 지옥 뒤집기=Hell Flip; 대지 부수기=Shattered Earth;
광역 낙뢰=Resounding Thunder; 빛의 기도=Prayer of Light; 파괴의 바람=Wind of Destruction; 성휘의 재=Holy Blade's Ashes; 끝없는 나선=Endless Spiral;
사지 안정기=Limb Stabilizer; 코어 리액터 증폭=Core Reactor Amplification; 오토 락온=Auto Lock-On; 힐 스트라이크=Heel Strike; 연격 난무=Wild Barrage;
정령 인도자=Elemental Guide; 스피드 메이트=Speed Check; 벅샷 가속=Buckshot Acceleration; 죽음의 검기=Death Sword Energy; 다가오는 죽음=Approaching Death;
잠식된 경계=Reality's Faded Edge; 나그네의 외투를 벗긴건=Hearth and Hospitality; 먹물 뿌리기=Ink Spray; 다중 절단=Multislash; 신념의 강화=Faith Enhancement;
흐르는 마나=Flowing Magick; 불굴의 강화=Fortitude Enhancement; 불타는 일격=Smoldering Strike; 흡수의 일격=Absorbing Strike; 부수는 일격=Crushing Strike;
낙인의 흔적=Echoing Brand; 강철의 흔적=Echoing Steel; 치명적인 흔적=Echoing Death;
가디언 계곡=Guardian Canyon; 가디언 루=Guardian Luen; 가디언의 광기=Guardian's Mayhem; 가디언의 분노=Guardian's Fury;
가디언의 수장=Guardian Chief; 가디언의 위협=Guardian's Threat; 가디언의 응징=Guardian's Punishment; 가디언의 증오=Guardian's Hatred;
가디언의 포효=Guardian's Roar; 가비슈=Gabrian; 각성한 진저웨일=Awakened Zinnervale; 갇힌 자의 성역=Sanctum of the Trapped;
갈기파도 항구=Wavestrand Port; 갈기파도 항구 네리아=Wavestrand Port Neria; 갈라진 땅=Scraplands; 갈망의 섬=Isle of Yearning;
감사를 전하는 실리안=Grateful Thirain; 감사를 전하는 아만=Grateful Armen; 감춰진 진실=Hidden Truth; 강철의 문 제어장치=Iron Gate Control Unit;
개와 늑대의 시간=Time Between Dog and Wolf; 객주도사=Sir Druden; 거대 소용돌이=Giant Whirlpool; 거대버섯 섬=Giant Mushroom Island;
거룩한 안식의 묘원=The Necropolis of Sacred Rest; 거센 파도의 숨결=Powerful Wind's Breath; 거신 카스피엘=Caspiel the Giant God;
거울 계곡=Prisma Valley; 거울의 미궁=Maze of Mirrors; 거인 토토이크=Tortoyk the Giant; 검붉은 대지의 상흔=Scarred Crimson Land;
검은 가시나무 성당=Blackthorn Cathedral; 검은 망령 빌리어드=Dark Specter Biliad; 검은 비 평원=Dark Rain Plains;
검은 산의 포식자=Dark Mountain Predator; 검은 피 들판=Blackblood Field; 검은모루 작업장=Black Anvil Mine; 검은사슬 감옥=Black Chain Prison;
검은이빨=Blackfang; 검은이빨의 주둔지=Blackfang's Den; 게르디아=Gherdia; 게메트=Gemet; 격돌하는 마력=Clashing Magick; 격류의 섬=Wildwater Island;
격전의 평야=Battlebound Plains; 결계가 쳐진 벨리오나르=Barrier-Blocked Velyonar; 결전의 고원=Highland of the Final Battle; 결전의 날=D-Day;
경계의 틈 너머=Beyond the Rift; 계승되는 의지=Where There's a Will; 계약의 방=Contract Chamber; 고대 기사의 유적=Ancient Knight Ruins;
고대 유적 엘베리아=Ancient Elveria; 고대의 수련장=Ancient Training Grounds; 고대의 태엽 장치=Ancient Clockwork Device;
고대의 화원=Ancient Garden; 고르곤=Gorgon; 고르곤의 둥지=Gorgon's Nest; 고르카그로스=Kagros; 고립된 영원의 섬=Eternity Isle;
고블린 마을=Goblin Village; 고블린 섬=Goblin Island; 고블린 장로 발루=Goblin Elder Balu; 고성 아탈란테=Atalanta Keep; 고스트 버스터즈=Ghost Busters;
고요의 섬=Serenity Isle; 고요의 엘리지=Elegy of Serenity; 고요의 절벽=Serene Cliff; 고요한 밤의 샤=Tranquil Night Shae;
고요한 샨디의 집=Shandi's Tranquil House; 고요한 수호자의 봉우리=Silent Guardian's Peak; 고요한 안식의 섬=Tranquil Isle;
고요한 에버그레이스의 둥지=Tranquil Vairgrys's Nest; 고요한 이나스 절벽=Tranquil Inath Cliff; 고요한 카르코사=Tranquil Karkosa;
고요한 환영감옥=Silent Illusion Prison; 고즈넉한 테르미아 도서관=Rustic Termia Library; 곤다르 감시탑=Gondar Watchtower;
공명의 노래=Song of Resonance; 공명의 샘=Spring of Echoes; 과거와 현재와 미래=Past, Present, and Future; 과거의 델파이 현=Past Delphi Township;
광기를 잃은 쿠크세이튼=Weakened Kakul-Saydon; 광기의 대지=Mayhem Lands; 광기의 축제=Festival of Mayhem; 광기의 협곡=Valley of Mayhem;
광휘의 능선=Brilliant Ridge; 교활한 카마인=Cunning Kharmine; 교회당 지하=Blackrose Basement; 구스토=Gustaven; 구원의 섬=Island of Salvation;
구원의 종탑=Salvation Bell Tower; 국경지대=Rethramis Border; 국왕 실리안=King Thirain; 군단장 레이드=Legion Raid;
굳센 대지의 숨결=Strong Earth's Breath; 굶주린 늑대의 길=Path of the Starving Wolf; 권좌의 길=Thronespire; 귀환의 노래=Song of Return;
균열 너머의 세계=The World Beyond the Rift; 그노시스=Gnosis; 그늘진 대우림=Shadowed Great Rainforest; 그늘진 절벽=Shady Cliff;
그늘진 침묵의 늪=Shadowed Swamp of Silence; 그늘진 칼날바람 언덕=Shadowed Bitterwind Hill; 그땐 그랬지=The Way it Was;
그릇된 욕망의 섬=Death's Hold Island; 그림자 수도원=Shadow Monastery; 그림자 시장=Shadow Market; 그림자달 시장=Shadowmoon Market;
그림자도 밟지 말라 했거늘=Don't Step on my Shadow; 그림자를 헤매는 유령선=Shadow Ghost Ship; 그림자의 감옥=Prison of Shadow; 그림자의 섬=Shadow Island;
그윽한 바닷길=Mellow Beach; 그을린 배=Scorched Ship; 금기를 걷는 자 발리나크=Forbidden Disciple Valinak; 금지된 제단=Forbidden Altar;
기드온=Gideon; 기록되지 않은 승부=Off the Record; 기막힌 양조장=Wonderful Brewery; 기묘한 특별 전시실=Special Exhibition Room;
기사의 나라 루테란=Luterra, Country of Knights; 기사의 몰락지=Knightfall; 기약의 땅=Hall of Promise; 기약의 섬=Promise Isle;
기억의 오르골=Music Box of Memories; 기원의 섬=Origin Island; 기자 마티아스=Mathias; 기회의 섬=Opportunity Isle;
긴장감이 감도는 아비도스 주둔지=Tension-Filled Abidos Garrison; 길 잃은 허무의 땅=The Pathless Lands; 까마귀 협곡=Crowbelly Gulch;
까마득한 그늘=Black Shadow; 깨어나는 새벽의 숲=Awakening Dawn Forest; 꿈꾸는 갈매기 섬=Dreamgull Island; 꿈꾸는 추억의 섬=Isle of Remembrance;
나루니=Naruni; 나루니 섬=Naruni Island; 나른한 온천탕=Sleepy Hot Spring Bath; 나리나리=Narinari; 나베갈=Navegal; 나베르=Naber;
나스카 온천=Naruna Hot Springs; 나크라세나=Nacrasena; 나크슌=Nakshun; 나히니르=Navinos; 난민 파밀리아=Refugee Pamil;
날랜 뇌전의 숨결=Swift Thunderbolt's Breath; 남부에 떠오른 태양=A Sun That Rose in the South; 너그러운 축제의 섬=Festivity Island;
너는 계획이 다 있구나=You Have A Plan; 너의 목소리가 들려=I Can Hear You; 넌 말을 소중히 하지 않았지=Undervalued Words; 네리아 주점=Neria's Tavern;
네리아의 주점=Neria's Tavern; 네바티안 석실=Nevatia Stone Chamber; 네벨호른=Nebelhorn; 네페르=Nefer; 노래가 흐르는 바람의 언덕=Windy Knoll of Songs;
노래하는 파도의 가호=Melodious Tide Protection; 노토스 섬=Notos Island; 노틸러스의 흔적=The Nautilus Ruins; 녹슨 닻 무덤=Anchor's Rest;
누크만의 협곡=Nukman Valley; 누크만의 환영석=Nukman's Illusion Stone; 눈보라의 신전=Blizzard Temple; 늑대의 노래=Song of Wolves;
니나브와 아이들=Nineveh and Children; 니나브의 집=Nineveh's Home; 니아 마을=Nia Village; 니헬타로프의 상념=Niheltalop's Thoughts; 닐라이=Nilai;
다람쥐 욤=Yom the Squirrel; 다르네트의 악몽=Darnett's Nightmare; 다르시=Danika; 다르키엘=Narkiel; 다르키엘의 저주=Narkiel's Curse;
다시 살아난다 말할까=Back Again; 다이나웨일=Dyna; 다쿠쿠=Dakudaku; 단델라이온=Dandelion; 달콤살벌 미로 정원=Naughty and Nice Maze Garden;
달콤한 숲=Sweetwater Forest; 대광장의 결의=Grand Plaza's Resolution; 대륙의 리더들=Great Leaders; 대사부 시험=Grand Master Trial;
더위 사냥꾼=Heat Hunter; 데런 아만=Delain Armen; 데메타르=Demetar; 데스칼루다=Deskaluda; 델파이 객잔=Delphi Inn; 델파이 현=Delphi Township;
도굴단장 우고=Ugo; 도륙자 아르르=Butcher Arre; 도망자들의 마을=Runaways Island; 도발하는 사샤=Posh Sasha; 도철을 다루는 웨이=Dochul Wielder Wei;
독기로 물든 바다=Miasma-Infested Sea; 독발톱 도굴단의 동굴=Toxiclaw Cavern; 독발톱 도굴단의 은신처=Toxiclaw Robbers Hideout; 동력 제어소=Dynamo Core;
두근두근 파푸니카=The Excitement of Punika; 두뇌 풀가동=The Mind's Potential; 두키 주식회사=Tooki Corporation; 두키두키 팡팡=Tooki Bangbang;
두키칼리버=Tookalibur; 두키킹=Tooki King; 둥지 위로 날아간 뻐꾸기=Cuckoo's Flight Home; 드넓은 바다의 어느 곳=Somewhere in the Vast Sea;
등나무 언덕=Rattan Hill; 디멘션 큐브=Dimensional Cube; 디아스페로 점령지=Diaspero Territory; 디오게네스=Diogenes; 디오리카 평원=Dyorika Plain;
라니아 마을=Rania Village; 라스트라 숲=Lastra Forest; 라이아 단구=Leyar Terrace; 라이아의 은인=Leyar's Savior; 라일라이 아일랜드=Lailai Island;
라제니스 대광장=Lazenith Grand Plaza; 라제니스를 이끄는 니나브=Nineveh, the Lazenith Leader; 라제니스의 검=Sword of the Lazeniths;
라제니스의 노래=Song of the Lazeniths; 라제니스의 운명=Fate of the Lazeniths; 라카이서스=Rakathus; 라카이서스 감시탑=Rakathus Watchtower;
라크리마 신전=Lakrima Temple; 람파르 분지=Rampar Basin; 레갸르방크 대평원=Regarbank Great Plains; 레바노스=Levanos; 레온하트=Prideholme;
레온하트 네리아=Prideholme Neria; 레이든=Ramis; 레이크바=Lakebar; 레이크바 마을=Lakebar Village; 레이크바 호수=Iron Lake; 레퓌스=Revellos;
로나운의 영지=Nahun's Domain; 로맨틱 웨폰=Romantic Weapon; 로블롬=Rovlen; 로웬 아르마둘라 호=Rowen Armadulla; 로웬 젠로드=Rowen Zenlord;
로잘린 베디체=Rosaline Vediche; 로헨델 클레멘티아 호=Rohendel Clementia; 루기네=Lujean; 루나패스=Runa Pass; 루드릭=Rudric; 루드벡=Ludwig;
루메루스=Lumerus; 루벤스타인 델 아르코=Rubenstein del Orzo; 루아브=Ruave; 루키루키=Rukyruky; 루테란 성=Luterra Castle;
루테란 성 네리아=Luterra Castle Neria; 루테란 성 대연회장=Luterra Castle Great Ballroom; 루테란 왕위 쟁탈전=Struggle for Succession;
루테란 왕의 무덤=Tomb of the Great King Luterra; 루테란의 시련=Luterra's Ordeal; 루테란의 왕좌=Throne of Luterra; 루티아=Lutia; 리게아스=Ligheas;
리겐스 광장=Rigens Plaza; 리겐스 마을=Rigens Village; 리베하임=Liebeheim; 리비아의 게롤트=Geralt of Rivia; 리웰라=Riwella; 리제 폭포=Riza Falls;
릭투스=Rictus; 림레이크의 네 장로=Rimeria's Four Elders; 마네스=Maneth; 마녀의 집=Witch's House; 마레가=Marega;
마력의 축복을 받은 자들=Blessed by Magick; 마리 파우렌츠=Mari; 마리나=Marinna; 마리우=Mariu; 마법사 로나운=Mage Nahun; 마수의 골짜기=Demon Beast Canyon;
마스터 셰프 아크라시아=Master Chef of Arkesia; 마을 입구 통로=Village Entrance; 마음을 다해 부르면=Call with All Your Heart;
마음의 칸타빌레=Heart's Melody; 마티마티=Matimati; 마하라카 레이싱=Maharaka Racetrack; 마하라카 파라다이스=Maharaka Paradise;
만월의 고택=Moonmist Manor; 말할 수 없는 비밀=Unspeakable Secret; 망자의 무덤=Tomb of the Dead; 맥동하는 융해의 동굴=Reverberating Molten Cave;
맹목적인 사랑=Blind Love; 머무른 시간의 호수=Lake Eternity; 메넬리크의 서=Menelik's Tome; 메데이아=Medeia; 메드리닉 수도원=Medrick Monastery;
메드리닉 지하 무덤=Medrick Catacombs; 메르시아=Mercia; 메마른 절규의 땅=Woeful Drylands; 메마른 통곡의 대지=Wailing Wastes; 메마른 통로=Arid Path;
메모리얼 그랑프리=Blooming Mokokos!; 메테오라=Meteora; 메투스 제도=Metus Islands; 멜피셔스=Mephitious; 명예의 도서관 서편=Library of Honor West;
명예의 시험장=Trial of Honor; 모라이 유적=Morai Ruins; 모라이 유적지=Morai Ruins; 모르페오=Morpheo; 모리나=Morina; 모리모리=Morimori;
모카모카=Mokamoka; 모코리 들판=Mokori Fields; 모코모코 야시장=Mokomoko Night Market; 모코코마을=Mokoko Village; 모코코즈=Mokokos;
모코코즈 놀이터=Mokokos Playground; 모코콩 아일랜드=Moko Island; 모험가 길드의 의뢰=Adventurer's Guild Quest;
목마른 쾌락의 정원=Garden of Crimson Delight; 몬테르크=Monterque; 몰아치는 뇌전의 가호=Raging Thunderbolt Protection;
못다한 승부=Unfinished Match; 몽환궁전 힐데브리뉴=Hildebrandt Palace; 몽환에 잠식된 유령선=Phantom Ghost Ship; 몽환의 궁전=Phantom Palace;
몽환의 나이트=Phantom Knight; 몽환의 대지=Phantom Lands; 몽환의 룩=Phantom Rook; 몽환의 비숍=Phantom Bishop; 몽환의 섬=Fantasm Island;
몽환의 아스탤지어=Phantom Astalgia; 몽환의 아페이론=Phantom Apeiron; 몽환의 퀸=Phantom Queen; 몽환의 킹=Phantom King; 몽환의 폰=Phantom Pawn;
몽환의 화원=Phantom Flower Garden; 무기여 잘 있거라=Farewell, Weapon; 무너진 디아스페로=Collapsed Diaspero;
무너진 크라테르 사원=Collapsed Temple of Sceptrum; 무능의 무덤=The Reject Pile; 무릉도원=Shangra; 무명의 요새=Nameless Fortress;
무법자의 섬=Outlaw Isle; 무쇠망치 작업장=Iron Hammer Mine; 무쇠팔 무쇠다리=Iron Arms and Legs; 무의식의 공간=Chamber of the Mind;
무쿠라 숲=Mukura Forest; 문학소녀 아나벨=Literary Girl Anabel; 물의 성소=Sanctum of Water; 뮨 히다카=Myun Hidaka; 미스트라시아=Mystracia;
미스트라시아의 비밀=Mystracia's Secret; 미완의 정원=Unfinished Garden; 미지의 섬=Unknown Island; 미카엘과 노메드=Mikeel and Nomed;
미카엘이 숨겨둔 과거=Past Hidden by Mikeel; 바다의 요람 페르마타=Cradle of the Sea Fermata; 바다의 재앙=Disaster at Sea;
바다향기 숲=Seaswept Woods; 바라카스=Barakas; 바람 부는 아카샤 호숫가=Windy Akasha Lake; 바람결 구릉지=Windbringer Hills;
바람의 요람=Cradle of Winds; 바람이 머무는 꽃밭=Windhaven Garden; 바람향기 언덕=Breezesome Brae; 바루투=Varut; 바스키아=Baskia; 바스티안=Bastian;
바실리오=Valicio; 바에단=Vrad; 바에단의 은신처=Vrad's Hideout; 바위의 요람=Cradle of Stone; 바콘다의 늪=Vakonda Swamp;
반반무마니 섬=Wild Wing Island; 반짝이의 왕=King of All That Shines; 발길이 끊긴 고대유적=Neglected Ancient Ruin;
발란카르 레인저식 복수=A Ranger's Revenge; 발란카르 산맥=Balankar Mountains; 발푸르기스=Walpurgis; 발푸르기스의 밤=Walpurgis Night;
배꽃나무 자생지=Flowering Orchard; 배틀 아레나=Battle Arena; 버려진 로나운의 생가=Nahun's Abandoned Birthplace; 버즐링 아일랜드=Buzzling Island;
벗에게 보내는 편지=A Letter to My Friend; 베나르=Benard; 베라드=Verad; 베르너의 대저택=Werner's Manor; 베르닐 삼림=Vernese Forest; 베르베로=Berver;
베르토지=Bertoge; 베르투스=Vertus; 베르하트=Berhart; 베른 성 광장=Vern Castle Plaza; 베른 아네모스 호=Anemos; 베른 아네모스호=Anemos;
베른 젠로드=Vern Zenlord; 베스트셀러=Bestseller; 베스페르의 붉은 조짐=Vesper's Red Sign; 베아트리스=Beatrice; 베히모스의 은신처=Behemoth's Hideout;
벤거버그의 예니퍼=Yennefer of Vengerberg; 벨루마테=Belomet; 벨리오나르 승전지=Velyonar Site of Triumph; 벨리온 유적지=Bellion Ruins;
벨리온 항구=Bellion Port; 벨리타=Bellita; 벨크루제=Velcruze; 벨크루제를 찾아서=To Find Velcruze; 변신은 무죄=Nothing Wrong; 변절자 제페토=Geppetto;
별모래 해변=Starsand Beach; 별무리 숲=Stardust Forest; 별빛 등대의 섬=Starlight Isle; 별빛의 노래=Song of Starlight;
별이 지는 한밤의 숲=Gleaming Midnight Forest; 별자리 큰뱀=Great Celestial Serpent; 보레아 기사단=Borea Knights; 보레아 영지=Borea's Domain;
보석 보관장=Jewelry Storage; 복수는 나의 것=Revenge Is Mine; 복수의 늑대들=The Wolves of Vengeance; 볼다이크 아샤날라 호=Voldis Ferry Ashanalla;
볼다이크의 현자들=Sages of Voldis; 볼라르 섬=Volare Island; 봄의 노래=Song of Spring; 부둣가 창고=Warehouse; 부르는 소리 있도다=A Voice Calls;
부서진 감시탑=Destroyed Watchtower; 부서진 결계의 땅=Land of Shattered Seal; 부서진 빙하의 섬=Glacier Isle; 부패의 일리아칸=Rotten Akkan;
부패의 판데모니움=Corrupt Pandemonium; 부패한 군주의 판데모니움=Corrupt Lord's Pandemonium; 부활하는 카제로스=Resurrecting Kazeros;
부활한 기억의 사원=Temple of Reconstructed Memory; 부활한 마수의 심장=Resurrected Demon Beast Lair;
불안정한 선율의 공방=Unstable Melody Workshop; 불타는 레온하트=Prideholme on Fire; 불타는 이스테르=Burning Isteri;
붉게 찢어진 고원=Torn Crimson Plateau; 붉은 남작 에디=Ed the Red; 붉은 달의 흔적=Red Moonshade; 붉은 모래 사막=Red Sand Desert;
붉은 손 용병단 거주지=Redhand Mercenary Residence; 붉은고래 해적 소굴=Redfin Den; 붉은귀 도적단 아지트=Red-Eared Bandit Den;
붉은안개 해적단 점거지=Red Mist Conquest; 붉은장막 투기장=Red Curtain Arena; 붐블링 아일랜드=Boombling Island; 붕괴하는 페트라니아=Collapsing Petrania;
브레사 항구=Port Bresa; 브리아레오스=Brealeos; 블루홀 섬=Lagoon Island; 비누스 주둔지=Vinus Outpost; 비밀던전=Secret Dungeon;
비밀스러운 연구실=Secret Laboratory; 비밀의 숲=Secret Forest; 비비안=Vivian; 비슈츠=Bishu; 비올레=Levi; 비웃는 세이튼=Sardonic Saydon;
비키니 아일랜드=Aiwana Island; 비탄의 섬=Anguished Isle; 비통의 지배자 마우르그=Griefbringer Maurug; 비틀린 군주의 회랑=Hall of the Twisted Warlord;
빌브린숲=Bilbrin Forest; 빌헬름=Wilhelm; 빙결의 극지=Polar Ice; 빙결의 레기오로스=Icy Legoros; 빙결의 성소=Sanctum of Frost;
빙벽의 성지=Glacial Wall Sanctuary; 빛바랜 망각의 폐허=Faded Oblivion Ruins; 빛을 맞이하는 바훈투르=Balthorr Under the Starlight;
빛을 맞이하는 실리안=Thirain Under the Starlight; 빛을 맞이하는 아제나=Azena Under the Starlight; 빛을 맞이하는 카단=Kadan Under the Starlight;
빛의 생명체들=Creatures of Light; 빛이 드리운 정오의 숲=Bright Noon Forest; 뼈대있는 가문=Historic Family; 사교도 대제사장=Heretic High Priest;
사라진 자들의 골짜기=Valley of the Lost; 사랑의 세레나데=Serenade of Love; 사령기지=Command Post; 사령술사의 근원=Necromancer's Origin;
사령술사의 은신처=Necromancer's Hideout; 사령술의 대가=Master of Necromancy; 사령의 동굴=Foul Hollow;
사무친 절규의 협곡=Valley of Piercing Screams; 사비에 협곡 요새=Xavier Valley Fortress; 사슬전쟁의 에스더=Sidereals in the Chain War;
사슬전쟁의 종장=The Chain War's Final Battle; 사이더스의 은신처=Sidus's Hideout; 사이카=Zaika; 사일러스=Sylus; 사자탈=Lion Mask;
사자탈과 함께 춤을=Lion Dance; 사트라=Satra; 사피라 동굴=Sapira Cave; 산맥의 틈새=Mountain Pass; 살란드 구릉지=Saland Hill;
살아남은 자들의 밤=Night of the Survivors; 살아서 다시 보길 바란다=We'll Meet Again; 삶과 죽음의 경계=Bleak Edge; 새가 아닙니다=Not a Bird;
새벽의 사제=Dawn Priest; 새벽이 내린 절벽=Dawning Cliff; 생명을 침식하는 유령선=Decaying Ghost Ship;
생활 조합 시험장=Trade Skill Combo Testing Area; 서리감옥 고원=Iceblood Plateau; 서부의 혁명군=Western Revolutionary Army;
서쪽 정원 안쪽=Inside the Western Garden; 서클사이드=Frostpeak Temple; 서클사이드의 문=Frostpeak Gate; 선택한 아만=Chosen Armen;
선혈의 투기장 상급=Arena of Blood High; 선혈의 투기장 중급=Arena of Blood Medium; 선혈의 투기장 초급=Arena of Blood Low; 성장의 방=Training Area;
성큼바위 숲=Skyreach Steppe; 세 우마르가 오리라=Three Umar Families; 세계의 방랑자=World Wanderer; 세리아=Seria; 세비엘=Seville;
세우트 협곡=Seuht Valley; 세우트 협곡 최전선=Seuht Valley Front Line; 세월의 섬=Island of Time; 세이크리아의 사제=Sacrian Priest;
세크메라 평원=Sekmera Plains; 세티노=Setino; 세티노의 천막=Setino Tent; 세헤라데=Zeherade; 소금거인=Salt Giant; 소년이여 신화가 되어라=A Legendary Boy;
소란스러운 루테란 성=Noisy Luterra Castle; 소리의 숲=Melody Forest; 소멸한 세녹=Extinct Senok; 소용돌이 해역=Maelstrom Sea;
속삭이는 작은 섬=Whispering Islet; 솔 그랑데=Sol Grande; 수령도사=Sir Valleylead; 수신 아포라스=Sea God Aporas; 수호자 에오로=Guardian Eolh;
수호자 티르=Guardian Tir; 수호자 페오스=Guardian Peroth; 수호자의 봉우리=Guardian's Peak; 수호자의 안식처=Grave of the Guardian;
술이 들어간다=Keep Drinking; 숨겨진 데런 거주지=Hidden Delain Residence; 숲의 미뉴에트=Forest's Minuet; 슈샤이어 에스파다 호=The Espada;
슈테른 네리아=Stern Neria; 슈헤리트=Scherrit; 스노우팡 아일랜드=Snowpang Island; 스산한 어스름 골목=Cold Dusk Alley;
스산한 타이예르 마을=Bleak Tarunian Village; 스산한 페누 동굴=Bleak Fenu Cave; 스텔라=Stella; 스피다 섬=Spida Island; 슬라임 아일랜드=Slime Island;
습격당한 보레아=Assaulted Borea; 습격받은 델파이 현=Ambushed Delphi Township; 습격받은 레온하트=Prideholme under Attack;
습격받은 엘리야베크=Eliyabeck Under Attack; 시계 광장=Clockwork Square; 시그나투스=Signatus; 시련의 회랑=Hall of Trials; 시릴라=Cirilla;
시엔 여관=Sien Inn; 시이라=Siera; 시작되는 운명=Premier Destiny; 시작되는 축제의 노래=Festival Overture; 시작의 땅=Yorn's Cradle;
시작의 샘=Spring of Beginning; 신들의 정원=Garden of the Gods; 신뢰의 아크 아스타=Ark of Trust Asta; 신수의 제단=Altar of the Beast;
신월의 섬=Crescent Isle; 실페리온=Sylperion; 실험체 타르마쿰=Experimental Tarmakum; 심연의 군주 카제로스=Abyss Lord Kazeros;
심연의 방랑자=Abyss Wanderer; 심연의 성채=Abyssal Fortress; 쌍떡잎 식물=Dicotyledon; 쏟아지는 번개의 땅=Land of Raining Lightning; 아그리스=Agris;
아길로스의 꼬리=Aquilok's Tail; 아길로스의 머리=Aquilok's Head; 아나벨=Anabel; 아늑한 파후의 집=Pahu's Cozy House; 아드린느=Adrinne; 아드모스=Admos;
아르고스=Argos; 아르노=Arno; 아르데타인 디히터 호=The Schreiber; 아르카디아=Alaric; 아르카디아의 성역=Alaric's Sanctuary; 아리안오브=Ereonnor;
아만의 과거 속으로=Into Armen's Past; 아브렐슈드의 악몽=Brelshaza's Nightmare; 아비도스 주둔지=Abidos Garrison; 아비시나=Abyssina; 아슈타로테=Ashtarot;
아이라의 눈=Aira's Oculus; 아이작=Isaac; 아이히만 박사=Bergstrom; 아이히만의 연구기지=Dr. Bergstrom's Laboratory; 아자란=Azaran; 아자키엘=Azakiel;
아카샤 호수=Akasha Lake; 아카테스=Achates; 아크라시아 그랑프리=Arkesia Grand Prix; 아크라시아 오케스트라=Arkesian Orchestra;
아크의 수호자 오셀=Ark Guardian Occel; 아트로포스=Atropos; 악몽을 떠도는 유령선=Nightmare Ghost Ship; 악몽의 게헤나=Nightmare Gehenna;
악몽의 아브렐슈드=Nightmare Brelshaza; 악몽의 헬카서스=Nightmare Helkasirs; 안개의 섬=Island of Mist;
안개의 성소 미스트라시아=Sanctum of Mist Mystracia; 안게모스 산 기슭=Ankumo Mountain; 안식의 묘원=Necropolis of Rest; 안토니오 주교=Bishop Antonio;
알 수 없는 곳=Unknown Place; 알라케르=Alakkir; 알레그로=Allegro; 알레그로가 들려주는 이야기=Allegro's Tale; 알리페르=Alifer; 알베르토=Alberto;
알비온=Albion; 알키오네=Alcaone; 알트아이젠=Alteisen; 알폰스 베디체=Alfonso Vediche; 앙케의 비밀 연구실=Anke's Secret Research Lab;
애니츠 청운 호=The Clearcloud; 애니츠의 수호신=Anikka's Guardian; 약속의 언덕=Promise Hill; 얕은 바닷길=Tideshelf Path;
어그러진 안개의 숲=Aberrant Mist Forest; 어금니의 강=Fang River; 어둠의 날=Day of Darkness; 어둠의 대지=Dark Lands; 어둠의 레기오로스=Dark Legoros;
어둠의 바라트론=Dark Baratron; 어둠의 성채=Fortress of Darkness; 어둠의 주술=Dark Sorcery; 어둠의 카오스게이트=Dark Chaos Gate;
어둠이 내려앉은 고원=Highlands of Subdued Darkness; 어린 아만=Young Armen; 어수선한 카다룸 제도=Troubled Cadarum Isles; 얼어붙은 바다=Frozen Sea;
얼음 미로의 섬=Ice Maze Isle; 얼음과 불의 섬=Frostfire Island; 얼음나비 절벽=Icewing Heights; 업화의 궤멸자=Hellfire Annihilator;
업화의 혈투사=Hellfire Warrior; 에드워드=Edward; 에라스모=Erasmo; 에라스모의 섬=Erasmo's Island; 에르제베트=Ezrebet; 에버그레이스의 둥지=Vairgrys's Nest;
에스더 갈라투르=Galatur; 에스더 루테란=Luterra; 에스더 시엔=Sidereal Sien; 에스텔라=Astella; 에어가이츠=Verdantier; 에어가이츠 계획=Verdantier Plan;
에이케르=Eikerr; 에페르니아=Ephernia; 엔비스카=Enviska; 엘네아드=Elnead; 엘네아드 대회의실=Elnead Meeting Chamber;
엘네아드 수복전=The Restoration of Elnead; 엘레노아=Lenora; 엘리트 큐브=Elite Cube; 엘버하스틱=Alberhastic; 엘베리아의 기적=Elveria's Miracle;
엘조윈의 그늘=Elzowin's Shade; 엘조윈의 선택=Elzowin's Choice; 여왕의 방=Queen's Chamber; 여왕의 정원=Queen's Garden;
여우 사피아노=Sapiano the Fox; 역병 인도자=Plaguebringer; 역병군단 바르토=Plague Legion Varto; 역병의 인도자들=Plaguebringers;
연의 결계=Yeon's Barrier; 연합군 사령부=Allied Forces Headquarters; 연합군 승전식=Allied Forces Site of Triumph;
열대 과일농장=Tropical Fruit Orchard; 열리는 나르가의 문=Opening Narr's Door; 영겁의 감옥=Prison of Eternity; 영겁의 정수=Eternity Essence;
영광의 벽=Glorious Wall; 영원의 노래=Song of Eternity; 영원의 아크 카양겔=Ark of Eternity Kayangel; 영원의 절벽=Eternal Cliff;
영원한 빛의 요람=Eternal Cradle of Light; 영혼의 단짝=Soulmates; 영혼의 레퀴엠=Soulful Requiem; 영혼의 잎사귀=Soul Leaf;
예지의 아크 아가톤=Ark of Prescience Agaton; 오늘도 퇴근은 글렀군=Can't Go Home Again; 오도리크=Ordorik; 오래된 예배당=East Oratory;
오레하 프라바사=Oreha Preveza; 오레하의 악연=Oreha's Star-crossed Love; 오레하의 우물=Oreha's Well; 오렐다=Orelda; 오르비스 섬=Orvis Island;
오만의 방주=Ark of Arrogance; 오백 년의 세월=Five Hundred Years; 오스피어=Osphere; 오염된 대지=Contaminated Land; 오즈혼 구릉지=Ozhorn Hill;
오크 장로 질록=Gillock; 오픈을 축하하는 마리=Smiling Mari; 왕관을 쓴 자=Who Wears the Crown; 왕비를 찾습니다=Seeking the Queen;
왕위를 물려받을 준비=Succession Plans; 왕의 기사 침실=King's Knight Bedroom; 왕의 침소=King's Chamber; 왜곡된 차원의 섬=Distorted Island;
외로운 섬 오페르=Opher, the Lonely Island; 외로운 여왕의 은신처=Lonely Queen's Hideout; 요즈문드=Yozmund; 욕망의 비아키스=Covetous Vykas;
욕망의 아타락시움=Ataraxium of Desire; 욕심에는 끝이 없다=Greed Without End; 욘 그라페인 호=The Seasmith; 용기의 노래=Song of Valor;
용병 세이라=Mercenary Zeira; 용암 크로마니움=Lava Chromanium; 우거진 갈대의 섬=Lush Reed Island; 우레치는 절벽=Thundering Cliff;
우레치는 폭풍의 탑=Thunderous Storm Tower; 우르누잔의 섬=Yornujan Island; 우르닐=Ur'nil; 우르르=Urr; 우리도 기억해줘=Remember Us;
우마르 부조상=Umar Sculpture; 운다트=Undart; 운명의 고원=Destiny Plateau; 운명의 무게=Weight of Destiny; 울부짖는 늪지대=Wailing Swamp;
울부짖는 천둥의 땅=Wailing Thunderlands; 울타리 밖=Outside the Fence; 울타리 안=Inside the Fence; 웅크린 늑대의 땅=The Wolflands;
워터팡 아레나=Waterpop Arena; 워터풀 아일랜드=Waterpool Island; 원로원의 계략=The Senate's Plot; 월향도사=Madam Moonscent;
웨이의 거처=Wei Residence; 위대한 기억의 노래=Song of Great Memories; 위대한 성=Great Castle; 위대한 성 네리아=Great Castle Neria;
위쳐의 추적=Witcher's Tracking; 윌리윌리=Wili-Wili; 유디아 고대수로=Old Yudian Canal; 유랑민 회합장=Nomads' Meeting Place;
유리연꽃 호수=Glass Lotus Lake; 유적 리엘바르=Rielvarr Ruins; 유적을 찾은 카단=Kadan, the Relic Finder; 유즈의 집=Yaruz's House; 유클리드=Euclid;
유혹의 노래=Song of Temptation; 은빛물결 호수=Lake Shiverwave; 음산한 판잣집=Gloomy Shack;
이그니스 대성당 지하성소=Ignis Cathedral Underground Sanctum; 이그렉시온=Igrexion; 이나스 절벽=Inath Cliff; 이름 없는 협곡=Nameless Valley;
이름없는 영지=Nameless Territory; 이마르=Imar; 이별의 섬=Farewell Isle; 이스테르=Isteri; 이슬라 광산=Isla Mine; 이와르=Indar;
인간으로 죽는다는 것=Death Approaches; 인간의 적은 인간=The Enemy of Humanity is Humankind; 인디고 섬=Indigo Island;
잊혀진 땅 트루아=Trua, the Forgotten Land; 잊혀진 자들의 도시=Lost City; 잊힌 명예의 신전=Forgotten Temple of Honor; 자고라스 산=Mount Zagoras;
자고라스 요새=Zagoras Fortress; 자베른=Javern; 자연의 정령들=Nature's Elementals; 자유의 섬=Freedom Isle; 자이언트 웜=Giant Worm; 자크라=Zakra;
자크라와 사르타=Zakra and Sarta; 자하라=Jahara; 자히아=Jahia; 작은 행운의 섬=Little Luck Island;
작전을 논의하는 연합군=Allied Forces Discussing Operations; 작전을 지휘하는 샨디=Mission Captain Shandi; 잔혹한 장난감 성=Cruel Toy Castle;
잘못된 만남=A Mistaken Encounter; 잠식당한 슈테른=Shadowfallen Stern; 잠식된 크라테르사원=Eroded Sceptrum Temple; 잠식된 토트리치=Eroded Totrich;
잠자는 노래의 섬=Lullaby Island; 잠재우는 대지의 가호=Sleeping Earth Protection; 재의 고원=Ashen Highland; 재의 큐브=Ashen Cube;
적안회 사령기지=Redeye Command Post; 적의 결계=Jeok's Barrier; 전설의 네 장로=Four Legendary Elders; 전설의 대장간=Legendary Smithy;
전설의 비밀 주점=Legendary Secret Tavern; 전운이 감도는 아비도스=Abidos Shrouded in Winds of War; 전장을 지배하는 아제나=Battle Commander Azena;
전쟁 후에 남는 것=What's Left After a War; 전투 개미 둥지=Soldier Ant Nest; 절망의 늪=Swamp of Despair; 절망의 레키엘=Rekiel of Despair;
절망의 카멘=Thaemine of Despair; 절벽 위 선로=Cliff Tracks; 점령전 고요한 안식의 섬=Siege of Tranquil Isle;
점령전 그릇된 욕망의 섬=Siege of Death's Hold Island; 점령전 나루니 섬=Siege of Naruni Island; 점령전 메데이아=Siege of Medeia;
점령전 볼라르 섬=Siege of Volare Island; 점령전 스노우팡 아일랜드=Siege of Snowpang Island; 점령전 슬라임 아일랜드=Siege of Slime Island;
점령전 알트아이젠=Siege of Alteisen; 정령의 땅=Realm of Elementals; 제레온=Xereon; 제복 검은이빨=Uniformed Blackfang;
조각난 선혈의 흉터=Fragmented Blood Scar; 조롱하는 쿠크=Mocking Kakul; 조용한 바위의 마을=Silent Boulder Village; 조화의 노래=Song of Harmony;
조화의 방주=Ship of Harmony; 좋은 단백질 공급원=Good Source of Protein; 죄를 짊어진 유령선=Sinful Ghost Ship; 죄악의 동굴=Cave of Sin;
죽음과 질서의 대지=Land of Death and Order; 죽음도 막지 못한 자=One Unclaimed by Death; 죽음의 종언을 기다리는 자들=Those Awaiting Death's End;
죽음의 협곡=Oblivion Isle; 중갑 나크라세나=Armored Nacrasena; 지고의 섬=Sublime Isle; 지그문트=Sigmund; 지스브로이=Gesbroy; 지혜의 섬=Wisdom Isle;
지혜의 아크 라디체=Ark of Wisdom Ratik; 지휘관 솔=Commander Sol; 진 매드닉=Madnick; 진리의 신전=Temple of Truth;
진멸의 창=Spear of Annihilation; 진정한 복수=True Vengeance; 진화의 군주 카인=Lord of Evolution Krause;
질병에 물든 유령선=Plague-Ridden Ghost Ship; 질병의 대지=Plague Lands; 질병의 첨탑=Plague Steeple; 질서의 요람=Cradle of Order;
집행관 솔라스=Executor Solas; 짓밟힌 정원=Trampled Garden; 짙은 안개 능선=Foggy Ridge; 짙은 황혼의 프레테리아=Deep Twilight Praeteria;
찢겨진 발탄=Torn Valtan; 참크리=Chamkuri; 창조의 아크 오르투스=Ark of Creation Ortuus; 창조의 알=Egg of Creation; 창천 대회장=Changhun Arena;
창천 비무제=Changhun Tournament; 창천의 수호자=Guardian of Changhun; 책을 읽읍시다=Cherish Your Books; 천공의 노래=Song of the Heavens;
천둥날개=Thunderwings; 천상의 하모니=Heavenly Harmony; 촌장의 집=Village Chief's Home; 총사령관 실리안=Supreme General Thirain;
최고의 짝꿍=Best Partner; 최후의 날=Final Day; 추락한 긍지의 용광로=Forge of Fallen Pride; 추락한 태양=Falling Sun; 축제광장=Festival Plaza;
축제를 즐기는 니나브=Nineveh enjoying the festival; 축제를 즐기는 사샤=Sasha enjoying the festival;
축제를 즐기는 에르제베트=Ezrebet enjoying the festival; 춤추는 쿠크세이튼=Dancing Kakul-Saydon;
칠흑의 숭배자 킬리네사=Killineza the Dark Worshipper; 침묵의 고리=Whirling Silence; 침묵의 회랑=Hall of Silence;
침묵이 흐르는 밤=Night of Silence; 침묵이 흐르는 화장터=Silent Crematorium; 침묵하는 거인의 숲=Forest of Giants; 카단의 행방=Kadan's Whereabouts;
카도건=Cadogan; 카드리=Cadri; 카마인의 주둔지=Kharmine's Lair; 카멘의 절망=Thaemine's Despair; 카바티안 왕국의 후예=Descendent of Encavia;
카오스 던전=Chaos Dungeon; 카오스게이트 출몰지=Chaos Gate Site; 카오스게이트의 전조=Chaos Gate Sign; 카이슈르=Kaishur; 카이슈테르=Kaishuter;
카인의 친위대=Krause's Personal Guard; 카제로스 님께 바칠 제물=Offering to Kazeros; 카제로스의 군단장=Kazeros's Legion Commanders;
카트린느=Catherine; 칸다리아 네리아=Candaria Neria; 칸다리아 영지=Candaria Territory; 칼날바람 언덕=Bitterwind Hill; 칼도르=Kaldor; 칼라도세=Celedan;
칼라자 마을=Kalaja; 칼리나리=Kalinar; 칼리나리 네리아=Kalinar Neria; 칼바서스=Calvasus; 칼벤투스=Calventus; 칼스 모론토=Cals Moronto;
칼엘리고스=Caliligos; 칼테이야=Kaltaya; 칼트말루스=Kalmaris; 칼트헤르츠=Kalthertz; 케누아트 요새=Kenuart Fortress; 케이사르=Kaysarr; 코니코니=Coniconi;
코일즈 숲 유적지=Kolsh Ruins; 코코리코=Cocorico; 쿠르잔 전선=Kurzan Front; 쿠르잔의 아사르=Assar of Kurzan; 쿠크세이튼의 비소=Kakul-Saydon's Arsenic;
쿤겔라니움=Kungelanium; 쿵덕쿵 아일랜드=Drumbeat Island; 크누트=Knut; 크누트의 무덤=Knut's Grave; 크라그마의 사멸지=Kragma's Demise;
크라잉스톰=Stormcry Grotto; 크라테르 사원=Temple of Sceptrum; 크라테르의 눈=Eye of Sceptrum; 크라테르의 심장=Heart of Sceptrum;
크란테루스=Kranterus; 크로나 항구=Port Krona; 크로마니움=Chromanium; 크로커니스 해변=Croconys Seashore;
크리스마스 눈꽃 사슴=Joytide Snowflake Reindeer; 크리스틴=Krissa; 클라우디아=Claudia; 클럽 아비뉴=Revelry Row; 키르케=Kirke; 키에사=Kiessa;
키즈라=Kyzra; 키케라=Cicerra; 킬리언=Killian; 타나토스=Thanatos; 타냐 벤텀=Tanay; 타라코룸=Tarakolum; 타락한 불꽃=Corrupted Flame;
타르고의 둥지=Targo's Nest; 타르밀라=Tarmila; 타르실라=Tarsila; 타무트=Tamut; 타워 오브 데스티니=Fortunespire; 타워 오브 쉐도우=Shadespire;
타워 오브 페이트=Fatespire; 타이탈로스=Tytalos; 탄식의 길=Road of Lament; 탄식의 정원=Garden of Despair; 탈출의 노래=Song of Escape;
태만의 바다=Sea of Indolence; 태양의 기사단=Solar Knights; 태양의 찬가=Hymn of the Sun; 태양의 회랑=Hall of the Sun;
태초의 그림자 세이튼=Primal Shadow Saydon; 태초의 섬=Primal Island; 태초의 악몽=Primordial Nightmare; 태초의 조각=Creation Fragment;
테르나크=Ternark; 토토마=Totoma; 토토실버 섬=Toto Silver Island; 토토이끼=Totoiki; 토토이크 몸 속=Tortoyk's Heart;
토토이크 파라파라 크루즈=Tortoyk Parapara Cruise; 토토이크의 수호자=Guardian of Tortoyk; 토토피아=Totopia; 토트리치=Totrich;
토트리치 시장=Totrich Market; 통솔자 루가루=Leader Lugaru; 트리스 메리골드=Triss Merigold; 트리시온 수련장=Trixion Training Grounds;
트리시온의 기록=Trixion's Records; 트리시온의 노래=Song of Trixion; 티카티카 군락지=Tikatika Colony;
파괴된 곤다르 감시탑=Destroyed Gondar Watchtower; 파괴된 제나일=Xeneela Ruins; 파괴된 혼돈의 성역=Destroyed Chaos Sanctuary;
파괴자 루카스=Destroyer Lucas; 파르나 숲=Parna Forest; 파르메니온=Fermenion; 파르쿠나스=Perkunas; 파멸의 성채=Fortress of Destruction;
파이어혼=Firehorn; 파푸니카 클레하노아이=Punika Kleanoi; 판다 푸푸=Panda Puppa; 판다 푸푸 섬=Panda Island; 패자의 검=Vanquisher; 페데리코=Jederico;
페스나르 고원=Fesnar Highland; 페이튼 바루카스 호=Feiton Varukas; 페일린=Payla; 평온한 영지의 노래=Song of Hearth and Home; 폐기물 처리장=Junkyard;
폐허가 된 고성=Ruined Castle; 폐허가 된 항구=Ruined Port; 포르투나=Fortuna; 포모나 섬=Fomona Island; 포이포이=Poipoi;
폭주한 봉인지=Ruptured Seal Site; 폭풍사원=Storm Temple; 폭풍을 부르는 유령선=Tempest Ghost Ship; 폭풍의 베히모스=Behemoth of Storm;
표류소녀 엠마=Stranded Temma; 푸른 바람의 섬=Azure Wind Island; 푸른 피의 모험가=Azure Hemetic Adventurer; 푸름 전사 브리뉴=Brinewt;
프란 항구=Port Fran; 프레이야 아일랜드=Freja Island; 프레테리아=Praeteria; 프록시마=Proxima; 프롤로그의 인연=Ties to the Beginning;
프리힐리아 마을 외곽=Prehilia Village Outskirts; 프리힐리아 평원=Prehilia Prairie; 플라티나의 주민들=Platina's People;
플레체 갈락시아스 호=Pleccia Galaxias; 피어나는 화염의 가호=Frozen Wildfire Protection; 피에르=Piyer; 피엘라=Piela; 피요르긴=Fjorgin;
피요르긴을 휘두르는 바훈투르=Balthorr, Wielder of Fjorgin; 필레니소스 산=Mount Phylantos; 하늘 고래=Sky Whale; 하늘을 비추는 사막=Desert of Sky;
하르잘=Harzal; 하리야=Hariya; 하모니 섬=Harmony Island; 하셀링크=Cassleford; 하얀 늑대의 안식처=White Wolf's Haven; 하얀파도 섬=White Wave Island;
하울로크=Halrock; 하이거=Haiger; 하이거의 저택=Haiger Manor; 하이비 집행관=Hybee Executioner; 하트비트 섬=Heartbeat Island;
한밤중의 서커스=Midnight Circus; 한이 서린 여인=Vengeful Spirit; 할아버지의 연구실=Grandpa's Lab;
함락된 사비에 협곡 요새=Fallen Xavier Valley Fortress; 항구도시 창천=Port City Changhun; 해무리 언덕=Sunbright Hill;
해바라기 들판=Sunflower Fields; 해바라기의 섬=Sunflower Island; 해상 낙원 페이토=Peyto; 해저 동굴=Undersea Cave; 해적 소굴=Pirates' Den;
해적 주둔지=Pirate Post; 해적마을 아틀라스=Atlas; 허상의 탑=Miragekeep; 헌신의 길=Dedicated Path; 헌신의 아크 카르타=Ark of Devotion Karta;
헤스테라 정원=Hestera Garden; 헤아누=Heanu; 헬가이아=Helgaia; 현자 시험장=Sage Testing Area; 현자의 탑=Sage's Tower;
호기심 천국=Heaven for the Curious; 호박당의 원한=The Harvesters' Grudge; 혹한의 안식처=Frost Haven; 혹한의 헬가이아=Frost Helgaia;
혼돈의 권좌=Throne of Chaos; 혼돈의 균열=Chaos Rift; 혼돈의 사선=Chaos Line; 혼돈의 사이카=Chaotic Zaika; 혼돈의 상아탑=Ivory Tower of Chaos;
혼돈의 요새=Fortress of Chaos; 혼돈의 자고라스 산=Chaos Mount Zagoras; 혼재의 추오=Chaotic Chuo; 홍염의 요호=Flame Fox Yoho;
화신의 능선=Volcanic Ridge; 환각의 섬=Illusion Isle; 환상의 듀오=The Fantastic Duo; 환영 나비 섬=Phantomwing Island; 환영달=Illusion Moon;
환영미로 칸=Illusion Maze of Kahn; 황금 열매 나무=Golden Trees; 황금물결 섬=Golden Wave Island; 황혼의 레퀴엠=Requiem of Twilight;
황혼의 섬=Twilight Isle; 황혼의 언덕=Twilight Hill; 황혼의 연무=Twilight Mists; 황혼의 예배당=Twilight Chapel; 황혼이 지는 서고=Twilight Library;
회상의 노래=Song of Reminiscence; 회상의 방=Memory Chamber; 회상의 섬=Reminiscence Isle; 회색망치 광산=Grayhammer Mine;
후끈후끈 노천온천=Steaming Hot Spring; 휴양지 그라비스=Gravis; 흑야의 요호=Night Fox Yoho; 흑장미 교회당=Blackrose Chapel;
흑장미 교회당 본당=Blackrose Chapel Hall; 희락의 성전 아타락시움=Ataraxium, Temple of Joy; 희망의 섬=Hope Island;
희망의 아크 엘피스=Ark of Hope Elpon; 희생의 제단=Altar of Sacrifice; 히바이크=Hiebike; 히프노스의 눈=Hypnos's Eyes;
힘찬 화염의 숨결=Spirited Flame's Breath
"""
for _h in (HABILIDADES + ";" + NOMBRES).replace("\n", " ").split(";"):
    _k, _, _v = _h.strip().partition("=")
    GLOSARIO.setdefault(_k, _v)
# Los de una o dos sílabas coreanas solo valen a principio de palabra o tras un número (después
# puede ir una partícula), y ninguno dentro de estas palabras corrientes.
# Los espacios de dentro son opcionales: Whisper los pone a su manera.
CORRIENTES = ("딜레이", "딜레마", "바드득", "무력감", "무력하", "버스트", "버스터", "성부장", "만개의", "알카리", "벨가모",
              "노브랜드", "데카르트", "하브루타", "원한다", "죽습니", "트라이벌", "아브라함", "블레이크", "스카이", "스카우트",
              "사이클링", "아드리", "화강암", "비기독", "절정기", "아크로바", "아크릴", "가차없", "키리아트", "바드야", "딜로크")
# También son palabras de la calle ("갈증" es sed; "초심", los comienzos): solo
# cuentan si en la frase hay otro término que sea claramente del juego.
DUDOSOS = set("""갈증 초심 절제 절정 포식 포식자 처단 처단자 난무 수라 야성 교감 회귀 만개 질풍 점화 환류 이슬비 슬비 광기 원한 만월 그믐 잔재 비기 오의
상소 업화 심판자 신속 특화 버스 작열 광휘 성불 절구 역천 두동 진용 중수 체술 사시 고창 전분
동료 의뢰 연마 위상 성물 인장 보구 허리띠 기량 극대화 숙련도 가호 성흔 이관 유즈 에온 월보 지평 미끼 월척 직각 전압 압타 신궁 드레드 깼어 깼다 깼네 점핑 황혼의주교 크로스컷 페르마타 적반하장
소울 화방 고기 회오리 즉발 연격 산군 호령 무상 피어싱 컨버전 로즈 잔향 무법 블링크 황후 황제 불완전 기공 창술 도화 기상 가나 전문의 바리케이드 추진력 전멸 큐브 낙원 영지 벌목 채광 고고학 채집 수렵 낚시 세계수 프론티어 마흐 폿바 신보 율법 오버히트 오버로드 레더 키리 섬멸전 경쟁전 안정된상태 여신의가호 강화방패 번개의분노 훈수 배율 구해요 구합니다 구함 뇌호 전탄 음진""".split())
_SIN_ESPACIOS = {k.replace(" ", ""): v for k, v in GLOSARIO.items()}
_TERMINOS = re.compile("|".join([*(re.escape(c) for c in CORRIENTES)] + [
    (r"(?<![^\W\d])" if len(k) < 3 and not "一" <= k[0] <= "鿿" else "") + r"\s?".join(map(re.escape, k.split()))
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
    salen = [k for k in dict.fromkeys(_TERMINOS.findall(texto)) if "".join(k.split()) in _SIN_ESPACIOS]
    if all(k in DUDOSOS for k in salen) and len(salen) < 2:
        return []
    return [f"{k} translates to {_SIN_ESPACIOS[''.join(k.split())]}" for k in salen]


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


def transcribir(whisper, audio, idioma, pista=True):
    segmentos, _ = whisper.transcribe(
        audio, language=idioma, beam_size=1 if whisper.model.device == "cpu" else 3, condition_on_previous_text=False,
        initial_prompt=PISTA[idioma] if pista else None, without_timestamps=True, temperature=0.0)
    partes = [s.text.strip() for s in segmentos
              if s.avg_logprob > -1.0 and s.compression_ratio < 2.4
              and not (s.no_speech_prob > 0.6 and s.avg_logprob < -0.6)]
    texto = " ".join(p for p in partes if p)
    palabras = re.findall(r"\w+", texto)
    if any(f in texto for f in INVENTADAS) or not palabras:
        return ""
    # Con ruido, Whisper a veces recita la pista ("카운터."). Si todo sale de ahí,
    # se le vuelve a preguntar sin ella: si alguien lo dijo, lo repetirá.
    if pista and all(p in PISTA[idioma] for p in palabras):
        otra = transcribir(whisper, audio, idioma, pista=False)
        return texto if any(p in otra for p in palabras) else ""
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
