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
for _h in HABILIDADES.replace("\n", " ").split(";"):
    _k, _, _v = _h.strip().partition("=")
    GLOSARIO.setdefault(_k, _v)
# Los de una o dos sílabas coreanas solo valen a principio de palabra o tras un número (después
# puede ir una partícula), y ninguno dentro de estas palabras corrientes.
# Los espacios de dentro son opcionales: Whisper los pone a su manera.
CORRIENTES = ("딜레이", "딜레마", "바드득", "무력감", "무력하", "버스트", "버스터", "성부장", "만개의", "알카리", "벨가모",
              "노브랜드", "데카르트", "하브루타", "원한다", "죽습니", "트라이벌", "아브라함")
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
    salen = dict.fromkeys(k for k in _TERMINOS.findall(texto) if "".join(k.split()) in _SIN_ESPACIOS)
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
