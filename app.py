# ============================================================
# Vorlesezeit-Werkbank v1.3
# Band-Logik · Diff-Übernahme · Kapitel · manifest.json · Bilder
# NEU v1.3: TTS-Engine edge-tts (Standard, kostenlos, ohne Keys) /
#           ElevenLabs optional · [pause] -> echte Stille bei
#           Nicht-Tag-Engines · manifest: tts_engine + stimme
# ACHTUNG: Datei besteht aus TEIL 1 + TEIL 2 + TEIL 3 – erst nach
#          allen dreien committen!
# ============================================================
import io, json, re, time, difflib, hashlib, zipfile, asyncio
from datetime import datetime
import streamlit as st
from groq import Groq
from elevenlabs.client import ElevenLabs
import edge_tts
from pydub import AudioSegment
from pydub.effects import normalize
from PIL import Image

st.set_page_config(page_title="Vorlesezeit-Werkbank", page_icon="📖", layout="wide")

# ---------------- Konstanten ----------------
BANDEN = {
    "3-5": {"label": "3–5 Jahre", "range": (3, 5)},
    "6-8": {"label": "6–8 Jahre", "range": (6, 8)},
    "8+":  {"label": "ab 8 Jahren", "range": (8, 99)},
}
GROQ_FALLBACK = ["openai/gpt-oss-120b"]
TTS_ENGINES = {
    "edge-tts (kostenlos, Standard)": "edge",
    "ElevenLabs (Premium, mit Tags)": "elevenlabs",
}
TTS_MODELS = {"Eleven v3 (expressiv, mit Tags)": "eleven_v3",
              "Multilingual v2 (ohne Tag-Support)": "eleven_multilingual_v2"}
EDGE_VOICES = {
    "Katja – weiblich, warm": "de-DE-KatjaNeural",
    "Seraphina – weiblich, weich": "de-DE-SeraphinaMultilingual",
    "Amala – weiblich, klar": "de-DE-AmalaNeural",
    "Conrad – männlich, ruhig": "de-DE-ConradNeural",
    "Killian – männlich, frisch": "de-DE-KillianNeural",
    "Florian – männlich, warm": "de-DE-FlorianMultilingual",
}
ERLAUBTE_TAGS = ["[pause]", "[whispers]", "[excited]", "[sad]", "[angry]",
                 "[laughs]", "[sighs]", "[suspenseful]", "[curious]"]
TAG_RE = re.compile(r"^\[(?:pause|whispers|excited|sad|angry|laughs|sighs|suspenseful|curious)\]$")
OTHER_TAGS_RE = re.compile(
    r"\[(?:whispers|excited|sad|angry|laughs|sighs|suspenseful|curious)\]", re.I)
PAUSE_MS = 600          # [pause] -> echte Stille bei Nicht-Tag-Engines
CHARS_PER_MINUTE = 900
CHUNK_GROQ = 5000
CHUNK_TTS = 2500
GROQ_EXCLUDE = ["whisper", "tts", "guard", "embed", "distil"]

# ---------------- Clients & Modellliste ----------------
def get_groq():
    return Groq(api_key=st.secrets["GROQ_API_KEY"])

def get_el():
    return ElevenLabs(api_key=st.secrets["ELEVENLABS_API_KEY"])

@st.cache_data(ttl=600)
def list_groq_models():
    try:
        resp = get_groq().models.list()
        data = getattr(resp, "data", resp)
        ids = [getattr(m, "id", str(m)) for m in data]
        return sorted(i for i in ids if not any(x in i.lower() for x in GROQ_EXCLUDE))
    except Exception:
        return []

def pick_default_model(ids):
    prefs = ["llama-3.3-70b", "llama-4-maverick", "llama-4-scout",
             "gpt-oss-120b", "kimi-k2", "llama-4", "gpt-oss"]
    for p in prefs:
        for mid in ids:
            if p in mid.lower():
                return mid
    return ids[0] if ids else "openai/gpt-oss-120b"

# ---------------- kleine Helfer ----------------
def est_minutes(text):
    return max(1, round(len(text) / CHARS_PER_MINUTE))

def fmt_dur(sec):
    return f"{int(sec // 60)}:{int(sec % 60):02d}"

def split_paragraph_chunks(text, max_len):
    if len(text) <= max_len:
        return [text]
    paras = [p for p in text.split("\n\n") if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        if cur and len(cur) + len(p) + 2 > max_len:
            chunks.append(cur.strip()); cur = p
        else:
            cur = (cur + "\n\n" + p) if cur else p
    if cur.strip():
        chunks.append(cur.strip())
    final = []
    for c in chunks:
        if len(c) <= max_len:
            final.append(c); continue
        sents, cur2 = re.split(r'(?<=[.!?…])\s+', c), ""
        for s in sents:
            if cur2 and len(cur2) + len(s) + 1 > max_len:
                final.append(cur2.strip()); cur2 = s
            else:
                cur2 = (cur2 + " " + s) if cur2 else s
        if cur2.strip():
            final.append(cur2.strip())
    return final

def repair_json(raw):
    s = raw.strip()
    s = re.sub(r"^```(json)?\s*|\s*```$", "", s, flags=re.MULTILINE)
    m = re.search(r"\{.*\}", s, flags=re.DOTALL)
    if not m:
        raise ValueError("Kein JSON in der Antwort gefunden.")
    s = m.group(0)
    s = re.sub(r",\s*([}\]])", r"\1", s)
    return s

def groq_chat(system, user, model, temperature=0.7, max_tokens=8000):
    client = get_groq()
    last_err = None
    for attempt in range(3):
        try:
            r = client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}],
                temperature=temperature, max_tokens=max_tokens)
            return r.choices[0].message.content
        except Exception as e:
            last_err = e
            time.sleep(15 * (attempt + 1))
    raise RuntimeError(f"Groq-Aufruf fehlgeschlagen: {last_err}")

# ---------------- Regie (band-bewusst) ----------------
def regie_system(band):
    if band == "3-5":
        ziel = ("Zielgruppe 3–5 Jahre. Du DARFST einzelne harte Formulierungen kindgerecht weichen "
                "(Beispiel: 'verschlang sie' -> 'nahm sie mit'). ABER: NUR Formulierung und Schärfe – "
                "niemals Plot, Figuren oder das Ende ändern. Sehr lange Sätze leicht kürzen. "
                "Ändere so wenig wie möglich und nur, wo es für kleine Kinder wirklich nötig ist.")
    elif band == "8+":
        ziel = ("Zielgruppe ab 8 Jahren. Der Wortlaut bleibt UNVERÄNDERT – du fügst nur Tags ein. "
                "Spannende Stellen dürfen etwas stärker betont werden.")
    else:
        ziel = ("Zielgruppe 6–8 Jahre. Der Wortlaut bleibt HEILIG – verändere NIEMALS ein Wort. "
                "Du fügst nur Tags ein.")
    return ("Du bist die Regie einer deutschen Hörbuch-Produktion für kindgerechte Märchen.\n"
            f"{ziel}\n"
            "REGELN:\n"
            f"- Erlaubte Tags (NUR diese): {', '.join(ERLAUBTE_TAGS)}\n"
            "- [pause] sparsam: nach 'Es war einmal', vor Wendepunkten, vor dem Schluss.\n"
            "- [suspenseful] unmittelbar VOR spannenden Sätzen, [whispers] für Geheimes,\n"
            "  [excited] für Freude, [curious] bei Fragen, [laughs]/[sighs] nur bei echtem Anlass.\n"
            "- Nie zwei Tags direkt nebeneinander; Tags am Satz- oder Absatzanfang.\n"
            "- Behalte Absätze und '## Kapitel'-Überschriften EXAKT bei.\n"
            "- Gib NUR den bearbeiteten Text zurück – keine Erklärungen.")

def regie_pass(text, band, model, progress=None):
    chunks = split_paragraph_chunks(text, CHUNK_GROQ)
    out = []
    for i, ch in enumerate(chunks):
        antwort = groq_chat(regie_system(band), ch, model=model, temperature=0.5)
        antwort = re.sub(r"\[(?!pause|whispers|excited|sad|angry|laughs|sighs|suspenseful|curious)"
                         r"[^\]]{1,30}\]", "", antwort)
        out.append(antwort.strip())
        if progress:
            progress.progress((i + 1) / len(chunks), text=f"Regie: Chunk {i+1}/{len(chunks)}")
        if i < len(chunks) - 1:
            time.sleep(3)
    return "\n\n".join(out)

# === ENDE TEIL 1/3 ===
# ---------------- KI-Check (Prüfkatalog v1, JSON-Zwangsmodus) ----------------
CHECK_SYSTEM = (
    "Du bist eine deutsche Medienpädagogik-Redaktion und prüfst Märchen-Texte auf Kindsgerechtigkeit. "
    "Nutze diesen Prüfkatalog v1 (Stand 2027, kalibriert an heutigen Kindern):\n"
    "- Stufe 1: Für das Märchen-Genre normale, AUFGELOESTE Szenen (z.B. Wolf verschlingt Großmutter und "
    "beide werden gerettet; Jäger schneidet Wolfsbauch auf). Auch 'Friss'-Szenen im klaren Gut-Böse-Rahmen.\n"
    "- Stufe 2: Intensiver, aber aufgelöst: Hunger/Armut/Obdachlosigkeit, Tod von Bezugspersonen, "
    "religiöse Bezüge, langer Grusel ohne direkte Auflösung in derselben Szene. (Audio+Schlafenszeit-Kontext beachten!)\n"
    "- Stufe 3: UNAUFGELOESTE Bedrohung, realistische (nicht-märchentypische) Gewalt, "
    "verzweifelte Kinder ohne Trost, verstörende Details. -> nicht für unter 8.\n"
    "- schlafgeeignet: endet die Geschichte beruhigend und warm?\n\n"
    "Antworte AUSSCHLIESSLICH mit validem JSON (JSON-Objekt), genau diesem Schema gefüllt mit echten Werten:\n\n"
    '{"kindgerecht": true, "empfohlenes_alter": [4, 8], "schlafgeeignet": true, '
    '"zusammenfassung": "Kurzfassung in 2-3 Sätzen in einfachen Worten.", '
    '"szenen": [{"anteil": 0.35, "kategorie": "Bedrohung", "stufe": 1, '
    '"beschreibung": "Wolf erschreckt das Kind auf dem Weg.", "aufgeloest": true}], '
    '"gespraechskarten": ["Frage 1?", "Frage 2?", "Frage 3?"], "fussnote": ""}\n\n'
    "REGELN: 'anteil' ist EINE Dezimalzahl zwischen 0.0 und 1.0 (Position der Szene im Text). "
    "'stufe' ist die Zahl 1, 2 oder 3. 'aufgeloest' ist true oder false. "
    "'fussnote' ist \"\" falls keiner. Keine Kommentare, keine Felder ergänzen, "
    "kein Text außerhalb des JSON."
)

def ki_check(text, model):
    user = f"Märchentext:\n\n{text}"
    client = get_groq()
    last_err = None
    for attempt in range(2):
        try:
            r = client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": CHECK_SYSTEM},
                          {"role": "user", "content": user}],
                temperature=0.2, max_tokens=1500,
                response_format={"type": "json_object"})
            bericht = json.loads(repair_json(r.choices[0].message.content))
            bericht.setdefault("szenen", [])
            bericht.setdefault("gespraechskarten", [])
            return bericht
        except Exception as e:
            last_err = e
            time.sleep(10)
    try:
        antwort = groq_chat(CHECK_SYSTEM, user, model=model, temperature=0.2, max_tokens=1500)
        bericht = json.loads(repair_json(antwort))
        bericht.setdefault("szenen", [])
        bericht.setdefault("gespraechskarten", [])
        return bericht
    except Exception:
        raise RuntimeError(f"Check fehlgeschlagen ({last_err}).")

# ---------------- Diff-Engine (token-basiert, whitespace-erhaltend) ----------------
def _tokens(text):
    return re.split(r"(\s+)", text)

def is_pure_tags(s):
    toks = [t for t in s.split() if t.strip()]
    return bool(toks) and all(TAG_RE.match(t) for t in toks)

def diff_changes(original, tagged):
    """Liefert (a, b, ops, changes). changes = veränderte Stellen OHNE reine Tag-Inserts
    (diese werden automatisch übernommen)."""
    a, b = _tokens(original), _tokens(tagged)
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    ops, changes = [], []
    for idx, (op, i1, i2, j1, j2) in enumerate(sm.get_opcodes()):
        ops.append((op, i1, i2, j1, j2))
        if op == "equal":
            continue
        o = "".join(a[i1:i2]).strip()
        n = "".join(b[j1:j2]).strip()
        if op == "insert" and is_pure_tags(n):
            continue
        changes.append({"idx": idx, "op": op, "orig": o, "neu": n})
    return a, b, ops, changes

def default_decision(band, change):
    """3-5: Weich-Vorschläge vorangekreuzt; 6-8/8+: abgekreuzt. Deletes: nie automatisch."""
    if change["op"] == "delete":
        return False
    return band == "3-5"

def build_final(a, b, ops, decisions):
    out = []
    for idx, (op, i1, i2, j1, j2) in enumerate(ops):
        if op == "equal":
            out.extend(a[i1:i2]); continue
        if op == "insert":
            seg = "".join(b[j1:j2])
            if is_pure_tags(seg) or decisions.get(idx, False):
                out.extend(b[j1:j2])
        elif op == "delete":
            if not decisions.get(idx, False):
                out.extend(a[i1:i2])
        elif op == "replace":
            out.extend(b[j1:j2] if decisions.get(idx, False) else a[i1:i2])
    text = "".join(out)
    return re.sub(r"[ \t]{2,}", " ", text).strip()

# ---------------- Kapitel ----------------
def split_chapters(text):
    """'## Titel'-Zeilen trennen Kapitel. Ohne Überschriften = ein Kapitel."""
    parts = re.split(r"^#{1,3}\s+(.+?)\s*$", text, flags=re.M)
    if len(parts) == 1:
        body = text.strip()
        return [("Gesamte Geschichte", body)] if body else []
    pre = parts[0].strip()
    out = []
    for i in range(1, len(parts), 2):
        titel = parts[i].strip()
        body = parts[i + 1].strip() if i + 1 < len(parts) else ""
        out.append([titel, body])
    if pre and out:
        out[0][1] = (pre + "\n\n" + out[0][1]).strip()
    return [(t, b) for t, b in out if b]

# ---------------- Bilder ----------------
def compress_image(data, max_w=1200, q=85):
    img = Image.open(io.BytesIO(data))
    # FIX v1.3: Transparenz -> weißer Hintergrund statt Schwarz
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    if img.width > max_w:
        img = img.resize((max_w, max(1, int(img.height * max_w / img.width))))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=q, optimize=True)
    return out.getvalue()

# ---------------- TTS · ElevenLabs (optional) ----------------
def list_voices():
    resp = get_el().voices.get_all()
    voices = getattr(resp, "voices", resp)
    return sorted([(v.name, v.voice_id) for v in voices])

def credits_info():
    try:
        sub = get_el().user.get_subscription()
        return getattr(sub, "character_count", 0), getattr(sub, "character_limit", 0)
    except Exception:
        return None, None

def tts_chunk(voice_id, model_id, text):
    result = get_el().text_to_speech.convert(
        voice_id=voice_id, model_id=model_id, text=text,
        output_format="mp3_44100_128")
    if isinstance(result, bytes):
        return result
    return b"".join(result)

def _join(segs, silence_ms):
    out, sil = segs[0], AudioSegment.silent(duration=silence_ms)
    for s in segs[1:]:
        out = out + sil + s
    return out

def _tts_pieces_eleven(voice_id, model_id, text):
    chunks = split_paragraph_chunks(text, CHUNK_TTS)
    pieces = []
    for ch in chunks:
        data = None
        for attempt in range(3):
            try:
                data = tts_chunk(voice_id, model_id, ch)
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(20 * (attempt + 1))
        pieces.append(AudioSegment.from_file(io.BytesIO(data), format="mp3"))
        time.sleep(1.2)
    return pieces

# ---------------- TTS · edge-tts (NEU v1.3: Standard, kostenlos, ohne Keys) ----------------
async def _edge_stream(text, voice, rate):
    com = edge_tts.Communicate(text, voice=voice, rate=rate)
    buf = io.BytesIO()
    async for chunk in com.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    return buf.getvalue()

def _run_async(coro):
    """asyncio.run mit Fallback, falls im Thread schon ein Event-Loop läuft."""
    try:
        return asyncio.run(coro)
    except RuntimeError as e:
        if "running event loop" not in str(e):
            raise
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

def edge_tts_bytes(text, voice, rate):
    last_err = None
    for attempt in range(3):
        try:
            return _run_async(_edge_stream(text, voice, rate))
        except Exception as e:
            last_err = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"edge-tts fehlgeschlagen: {last_err}")

def _tts_pieces_edge(text, voice, rate):
    return [AudioSegment.from_file(io.BytesIO(edge_tts_bytes(text, voice, rate)),
                                   format="mp3")]

# ---------------- Tag-Regel für Nicht-Tag-Engines (NEU v1.3) ----------------
def split_pause_segments(text):
    """Zerlegt Text an [pause]-Marken; entfernt alle anderen Tags.
    Nur für Engines OHNE Tag-Support (edge-tts, Multilingual v2)."""
    parts = re.split(r"\[\s*pause\s*\]", text, flags=re.I)
    out = []
    for p in parts:
        p = OTHER_TAGS_RE.sub(" ", p)
        p = re.sub(r"\s+", " ", p).strip()
        if p:
            out.append(p)
    return out

# ---------------- Kapitel generieren (Engine-Dispatch, v1.3) ----------------
def generate_chapter(voice_id, model_id, ch_text, engine="elevenlabs",
                     edge_voice=None, edge_rate="+0%"):
    """Ein Kapitel als AudioSegment.
    elevenlabs + eleven_v3: Tag-Engine -> Text (mit Tags) 1:1 wie in v1.2.
    elevenlabs + Multilingual v2 / edge-tts: [pause] -> echte Stille (PAUSE_MS),
        alle anderen Tags werden entfernt."""
    if engine == "elevenlabs" and model_id == "eleven_v3":
        pieces = _tts_pieces_eleven(voice_id, model_id, ch_text)
        full = pieces[0] if len(pieces) == 1 else _join(pieces, 300)
        return normalize(full.set_channels(1))
    parts = split_pause_segments(ch_text)
    if not parts:
        raise RuntimeError("Kapitel enthält nach Tag-Bereinigung keinen sprechbaren Text.")
    segs = []
    for i, part in enumerate(parts):
        if engine == "edge":
            pieces = _tts_pieces_edge(part, edge_voice, edge_rate)
        else:
            pieces = _tts_pieces_eleven(voice_id, model_id, part)
        segs.append(pieces[0] if len(pieces) == 1 else _join(pieces, 300))
        if i < len(parts) - 1:
            segs.append(AudioSegment.silent(duration=PAUSE_MS))
    full = segs[0] if len(segs) == 1 else _join(segs, 0)
    return normalize(full.set_channels(1))

def generate_all(voice_id, model_id, chapters, fmt="mp3", progress=None,
                 engine="elevenlabs", edge_voice=None, edge_rate="+0%"):
    """Erzeugt je Kapitel eine Datei + die Gesamt-Datei. Rückgabe:
    (chapter_files=[(name, bytes)], full_bytes, full_name, durations=[sek])"""
    chapter_segs, total = [], len(chapters)
    for i, (titel, body) in enumerate(chapters):
        seg = generate_chapter(voice_id, model_id, body, engine=engine,
                               edge_voice=edge_voice, edge_rate=edge_rate)
        chapter_segs.append(seg)
        if progress:
            progress.progress((i + 1) / total, text=f"Kapitel {i+1}/{total}: {titel[:40]}")
    merged = chapter_segs[0] if len(chapter_segs) == 1 else _join(chapter_segs, 800)

    def export(seg):
        b = io.BytesIO()
        if fmt == "m4a":
            seg.export(b, format="ipod", bitrate="64k")
        else:
            seg.export(b, format="mp3", bitrate="96k")
        return b.getvalue()

    chapter_files = [(f"kapitel_{i+1:02d}.mp3", export(s)) for i, s in enumerate(chapter_segs)]
    full_name = f"gesamt_{fmt}"
    durations = [len(s) / 1000 for s in chapter_segs]
    return chapter_files, export(merged), full_name, durations

# === ENDE TEIL 2/3 ===
# ---------------- Manifest & ZIP ----------------
def build_manifest(titel, band, bericht, chapters, chapter_files, full_name,
                   durations, images, tts_engine="unbekannt", stimme=""):
    slug = re.sub(r"[^\w-]", "", (titel or "maerchen").lower().strip().replace(" ", "_"))[:40] or "maerchen"
    return {
        "schema": "vorlesezeit/v1.3",
        "id": f"{slug}_{datetime.now().strftime('%Y%m%d')}",
        "titel": titel or "Ohne Titel",
        "band": band,
        "tts_engine": tts_engine,      # NEU v1.3
        "stimme": stimme,              # NEU v1.3
        "empfohlenes_alter": (bericht or {}).get("empfohlenes_alter",
                                                 list(BANDEN[band]["range"])),
        "schlafgeeignet": (bericht or {}).get("schlafgeeignet", True),
        "zusammenfassung": (bericht or {}).get("zusammenfassung", ""),
        "gespraechskarten": (bericht or {}).get("gespraechskarten", []),
        "fussnote": (bericht or {}).get("fussnote", ""),
        "dauer_min": round(sum(durations) / 60, 1),
        "kapitel": [{"nr": i + 1, "titel": chapters[i][0],
                     "datei": f"audio/{chapter_files[i][0]}",
                     "sekunden": int(durations[i])}
                    for i in range(min(len(chapters), len(chapter_files)))],
        "audio_gesamt": f"audio/{full_name}",
        "bilder": [{"datei": f"bilder/{n}"} for n, _ in images],
        "erstellt": datetime.now().isoformat(timespec="seconds"),
    }

def build_zip(manifest, chapter_files, images, full_name, full_bytes):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        z.writestr(f"audio/{full_name}", full_bytes)
        for n, data in chapter_files:
            z.writestr(f"audio/{n}", data)
        for n, data in images:
            z.writestr(f"bilder/{n}", data)
    return buf.getvalue()

# ============================================================
# TEIL 3/3 – UI der Vorlesezeit-Werkbank v1.3
# ============================================================

# ---------------- Session-State ----------------
for key, default in {"text_raw": "", "titel": "", "band": "6-8",
                     "band_at_regie": None, "regie_sig": None, "tagged": "",
                     "diff": None, "text_final": "", "check_sig": None,
                     "bericht": None, "images": [], "img_sig": None,
                     "audio_chapters": None, "full_audio": None,
                     "full_name": None, "durations": None,
                     "manifest": None, "zip_bytes": None}.items():
    if key not in st.session_state:
        st.session_state[key] = default

BAND_HINTS = {
    "3-5": "Weichung erwartet: Wort-Änderungen der Regie sind vorangekreuzt – du entscheidest pro Stelle.",
    "6-8": "Wortlaut heilig: nur Tags. Unerwartete Wort-Änderungen erscheinen abgekreuzt (mit Warnung).",
    "8+":  "Wortlaut heilig, mehr Spannung erlaubt: nur Tags.",
}

# ---------------- Sidebar ----------------
with st.sidebar:
    st.header("⚙️ Einstellungen")
    model_ids = list_groq_models()
    if model_ids:
        d = pick_default_model(model_ids)
        order = [d] + [m for m in model_ids if m != d]
        groq_model = st.selectbox("Groq-Modell (Autor/Regie/Check)", order,
                                  help="Automatisch aus deinem Groq-Konto geladen")
    else:
        groq_model = st.selectbox("Groq-Modell (Autor/Regie/Check)", GROQ_FALLBACK)
        st.warning("Modellliste nicht ladbar – Fallback aktiv. Prüfe GROQ_API_KEY.")

    # NEU v1.3: TTS-Engine-Auswahl (edge = Standard, läuft ganz ohne Keys)
    tts_engine_name = st.selectbox("TTS-Engine", list(TTS_ENGINES.keys()),
                                   help="edge-tts: kostenlos, keine Keys, keine Flags · "
                                        "ElevenLabs: Premium (eleven_v3 mit Tag-Support)")
    tts_engine = TTS_ENGINES[tts_engine_name]

    voice_label, voice_id, used, limit = "", None, None, None
    edge_voice_id, edge_rate, tts_model = None, "+0%", "eleven_v3"
    if tts_engine == "edge":
        edge_name = st.selectbox("Stimme (edge-tts)", list(EDGE_VOICES.keys()))
        edge_voice_id = EDGE_VOICES[edge_name]
        voice_label = edge_voice_id
        rate_pct = st.slider("Sprechtempo (%)", -20, 10, 0, 1,
                             help="Negativ = langsamer (schön fürs Vorlesen), positiv = schneller")
        edge_rate = f"{rate_pct:+d}%"
        st.caption("✅ Läuft komplett kostenlos – keine API-Keys, keine Credits, keine Flags.")
    else:
        tts_model_name = st.selectbox("ElevenLabs-Modell", list(TTS_MODELS.keys()),
                                      help="v3 interpretiert Audio-Tags · v2 nicht "
                                           "([pause] wird bei v2 zur Stille, Rest-Tags entfallen)")
        tts_model = TTS_MODELS[tts_model_name]
        try:
            voices = list_voices()
            names = [n for n, _ in voices]
            picked = st.selectbox("Stimme", names)
            voice_id = dict(voices)[picked]
            voice_label = picked
            used, limit = credits_info()
            if limit:
                st.caption(f"Zeichen: {used:,} / {limit:,} (restlich: {limit - used:,})")
        except Exception as e:
            voices, voice_id, used, limit = [], None, None, None
            st.error(f"ElevenLabs-Verbindung prüfen: {e}")

    export_fmt = st.radio("Exportformat (Gesamtaudio)", ["mp3", "m4a"],
                          help="mp3 = kompatibel · m4a = kleiner (Kapitel immer mp3)")
    st.divider()
    st.caption("📖 Vorlesezeit-Werkbank · Mensch + KI · Keys bleiben in den Secrets")

# ---------------- Hauptbereich ----------------
st.title("📖 Vorlesezeit-Werkbank v1.3")
st.caption("Upload → Band → Regie → Diff-Entscheidung → Check → Kapitel-Audio → manifest.json")

# ---------------- 1 · Geschichte & Band ----------------
st.subheader("1 · Geschichte & Ziel-Alter")
titel = st.text_input("Titel", key="titel")
datei = st.file_uploader("…oder .txt hochladen (Absätze mit Leerzeilen · Kapitel optional als '## Überschrift')",
                         type=["txt"], key="story_file")
if datei is not None:
    st.session_state.text_raw = datei.getvalue().decode("utf-8")
st.session_state.text_raw = st.text_area("Märchentext", value=st.session_state.text_raw,
                                         height=220)
band = st.radio("🎯 Ziel-Alter (steuert Regie & Check)", options=list(BANDEN.keys()),
                format_func=lambda k: BANDEN[k]["label"], key="band", horizontal=True)
st.caption(BAND_HINTS[band])
if st.session_state.text_raw:
    st.caption(f"{len(st.session_state.text_raw):,} Zeichen · geschätzte Länge: "
               f"~{est_minutes(st.session_state.text_raw)} Min")

# ---------------- 2 · Regie ----------------
st.subheader("2 · Regie-Pass (Audio-Tags" + (", Weichung" if band == "3-5" else "") + ")")
if st.session_state.get("band_at_regie") and st.session_state["band_at_regie"] != band \
        and st.session_state.get("tagged"):
    st.warning("Band wurde nach der Regie geändert – bitte die Regie neu laufen lassen.")
if st.session_state.get("regie_sig") and \
        st.session_state["regie_sig"] != hashlib.sha256(st.session_state.text_raw.encode()).hexdigest():
    st.warning("Der Text wurde seit der Regie geändert – bitte die Regie neu laufen lassen.")
if st.button("🎬 Regie laufen lassen", disabled=not st.session_state.text_raw):
    p = st.progress(0.0)
    try:
        st.session_state.tagged = regie_pass(st.session_state.text_raw, band, groq_model, p)
        st.session_state.band_at_regie = band
        st.session_state.regie_sig = hashlib.sha256(
            st.session_state.text_raw.encode()).hexdigest()
        a, b, ops, changes = diff_changes(st.session_state.text_raw, st.session_state.tagged)
        st.session_state.diff = {"a": a, "b": b, "ops": ops, "changes": changes}
        st.session_state.text_final = ""
        st.session_state.bericht = None
        st.session_state.audio_chapters = None
        st.session_state.full_audio = None
        st.success("Regie fertig – jetzt Schritt 3.")
    except Exception as e:
        st.error(str(e))

tagged = st.session_state.get("tagged", "")
if tagged:
    with st.expander("📚 Getaggter Text ansehen"):
        st.code(tagged)

# ---------------- 3 · Änderungen prüfen ----------------
st.subheader("3 · Änderungen prüfen (Weichung / Original)")
changes = (st.session_state.get("diff") or {}).get("changes", [])
if not tagged:
    st.caption("Nach dem Regie-Pass erscheinen hier die Wort-Änderungen zur Entscheidung.")
elif not changes:
    st.success("Nur Tags ergänzt – der Wortlaut ist unverändert. ✅ Keine Entscheidungen nötig.")
else:
    if band != "3-5":
        st.warning("⚠️ Die Regie hätte bei diesem Band KEINE Wort-Änderungen machen dürfen. "
                   "Prüfe jede Stelle – Standard ist abgekreuzt (Original bleibt).")
    st.caption(f"{len(changes)} Wort-Änderungen gefunden. Häkchen = Vorschlag übernehmen, "
               "kein Häkchen = Original behalten.")
    cA, cB = st.columns(2)
    if cA.button("✅ Alle Vorschläge übernehmen"):
        for c in changes:
            st.session_state[f"chg_{c['idx']}"] = True
    if cB.button("↩️ Alle verwerfen (Original behalten)"):
        for c in changes:
            st.session_state[f"chg_{c['idx']}"] = False
    for c in changes:
        key = f"chg_{c['idx']}"
        if key not in st.session_state:
            st.session_state[key] = default_decision(band, c)
        if c["op"] == "delete":
            desc = f"✂️ Entfernen: „{c['orig'][:60]}“"
        else:
            desc = f"„{c['orig'][:60]}“ → „{c['neu'][:70]}“"
        st.checkbox(desc, key=key)
    if band == "3-5":
        behalten = [c for c in changes if not st.session_state.get(f"chg_{c['idx']}", False)]
        if behalten:
            st.info(f"ℹ️ Du behältst den Original-Wortlaut an {len(behalten)} Stelle(n). "
                    "Schritt 4 zeigt dir, ob das Alter noch zum Band 3–5 passt.")
    if st.button("✅ Finalisieren (Text festsetzen)", type="primary"):
        decisions = {c["idx"]: st.session_state.get(f"chg_{c['idx']}", False) for c in changes}
        d = st.session_state.diff
        st.session_state.text_final = build_final(d["a"], d["b"], d["ops"], decisions)
        st.session_state.bericht = None
        st.session_state.check_sig = None
        st.session_state.audio_chapters = None
        st.session_state.full_audio = None
        st.success("Finaler Text steht – Schritt 4 kann auf IHM prüfen.")

# ---------------- 3b · Finaler Text ----------------
text_final = st.session_state.get("text_final", "")
if text_final:
    st.subheader("3b · Finaler Text (editierbar)")
    st.session_state.text_final = st.text_area("Finaler Text", value=text_final,
                                               height=280, label_visibility="collapsed")
    text_final = st.session_state.text_final
    st.caption(f"{len(text_final):,} Zeichen · ~{est_minutes(text_final)} Min · "
               "Was du hier änderst, nutzen Check und TTS (der Check warnt, wenn er veraltet ist).")

# ---------------- 4 · KI-Check ----------------
st.subheader("4 · KI-Check (auf finaler Fassung)")
if st.button("🛡️ Prüfen", disabled=not text_final):
    with st.spinner("Redaktion liest …"):
        try:
            st.session_state.bericht = ki_check(text_final, groq_model)
            st.session_state.check_sig = hashlib.sha256(text_final.encode()).hexdigest()
        except Exception as e:
            st.error(f"Check fehlgeschlagen: {e}")

b = st.session_state.get("bericht")
if b:
    if st.session_state.get("check_sig") != \
            hashlib.sha256(text_final.encode()).hexdigest():
        st.warning("⚠️ Dieser Bericht stammt von einem früheren Textstand – bitte neu prüfen.")
    band_range = BANDEN[band]["range"]
    rec = b.get("empfohlenes_alter", list(band_range))
    try:
        rec = [int(x) for x in rec]
    except Exception:
        rec = list(band_range)
    if rec[0] > band_range[1]:
        if band == "3-5":
            st.warning(f"⚠️ **Achtung:** Der Check stuft die aktuelle Fassung als ab **{rec[0]}** "
                       "ein – dein Band (3–5) ist unterschritten. Empfehlung: Weich-Vorschläge "
                       "in Schritt 3 übernehmen und neu prüfen, oder das Ziel-Alter hochsetzen.")
        else:
            st.warning(f"⚠️ **Achtung:** Check empfiehlt ab {rec[0]} – dein Band "
                       f"({BANDEN[band]['label']}) ist unterschritten. Text prüfen oder Band anpassen.")
    elif rec[1] < band_range[0]:
        st.info(f"ℹ️ Der Check hält die Fassung für jünger geeignet (bis {rec[1]}) – "
                f"dein Band ({BANDEN[band]['label']}) ist konservativ. Völlig okay.")
    else:
        st.success(f"✅ Check und Band passen: gewählt {BANDEN[band]['label']}, "
                   f"empfohlen {rec[0]}–{rec[1]}.")
    ok = b.get("kindgerecht", False)
    st.markdown(f"**Prüfergebnis:** {'🟢 kindgerecht' if ok else '🔴 bedenken'} · "
                f"schlafgeeignet: {'ja ✅' if b.get('schlafgeeignet') else 'nein ⚠️'}")
    st.info(b.get("zusammenfassung", ""))
    if b.get("szenen"):
        st.markdown("**Markierte Szenen** (Minuten = Anteil × geschätzte Länge):")
        for s in b["szenen"]:
            min_pos = round(s.get("anteil", 0) * est_minutes(text_final))
            icon = {1: "🟡", 2: "🟠", 3: "🔴"}.get(s.get("stufe", 1), "⚪")
            aufg = "aufgelöst ✅" if s.get("aufgeloest") else "**UNAUFGELOST** ⚠️"
            st.markdown(f"- {icon} ab ~Min {min_pos}: **{s.get('kategorie','?')}** "
                        f"(Stufe {s.get('stufe','?')}, {aufg}) – {s.get('beschreibung','')}")
    if b.get("gespraechskarten"):
        st.markdown("**Gesprächskarten:** " + " · ".join(b["gespraechskarten"]))
    if b.get("fussnote"):
        st.warning(f"Fußnote: {b['fussnote']}")

# ---------------- 5 · Bilder ----------------
st.subheader("5 · Bilder (optional)")
imgs_up = st.file_uploader("Bilder (JPEG/PNG/WebP) – Reihenfolge = Reihenfolge im Text",
                           type=["jpg", "jpeg", "png", "webp"],
                           accept_multiple_files=True, key="bilder_up")
img_sig = tuple((f.name, f.size) for f in (imgs_up or []))
if img_sig != st.session_state.get("img_sig"):
    st.session_state.images = [(f.name.lower(), compress_image(f.getvalue()))
                               for f in (imgs_up or [])]
    st.session_state.img_sig = img_sig
if st.session_state.images:
    kb = sum(len(d) for _, d in st.session_state.images) // 1024
    st.caption(f"{len(st.session_state.images)} Bild(er) aktiv, automatisch komprimiert "
               f"(~{kb} KB gesamt).")

# ---------------- 6 · TTS ----------------
st.subheader("6 · TTS erzeugen")
edge_ok = (tts_engine == "edge" and edge_voice_id)
el_ok = (tts_engine == "elevenlabs" and voice_id)
if st.button("🎙️ Kapitel & Gesamtaudio generieren",
             disabled=(not text_final or not (edge_ok or el_ok)), type="primary"):
    chars_final = len(text_final)
    if tts_engine == "elevenlabs" and limit and chars_final > (limit - used):
        st.error(f"Nicht genug Zeichen übrig: {chars_final:,} gebraucht, "
                 f"{limit - used:,} übrig. Kleiner Text testen oder später weiter.")
    else:
        chapters = split_chapters(text_final)
        if not chapters:
            st.error("Text konnte nicht in Kapitel zerlegt werden.")
        else:
            p = st.progress(0.0)
            try:
                chapter_files, full, full_name, durations = generate_all(
                    voice_id, tts_model, chapters, export_fmt, p,
                    engine=tts_engine, edge_voice=edge_voice_id, edge_rate=edge_rate)
                manifest = build_manifest(titel, band, st.session_state.get("bericht"),
                                          chapters, chapter_files, full_name, durations,
                                          st.session_state.get("images", []),
                                          tts_engine=tts_engine, stimme=voice_label)
                zipb = build_zip(manifest, chapter_files,
                                 st.session_state.get("images", []), full_name, full)
                st.session_state.audio_chapters = chapter_files
                st.session_state.full_audio = full
                st.session_state.full_name = full_name
                st.session_state.durations = durations
                st.session_state.manifest = manifest
                st.session_state.zip_bytes = zipb
                st.success(f"Fertig! {len(chapters)} Kapitel · {tts_engine_name} · "
                           f"Gesamtdauer ~{fmt_dur(sum(durations))}")
            except Exception as e:
                st.error(str(e))

full_audio = st.session_state.get("full_audio")
if full_audio:
    st.audio(full_audio, format="audio/mp4" if export_fmt == "m4a" else "audio/mpeg")
    manifest = st.session_state.get("manifest") or {}
    st.caption(f"🎧 Engine: {manifest.get('tts_engine', '?')} · "
               f"Stimme: {manifest.get('stimme', '?')}")
    if manifest.get("kapitel"):
        st.markdown("**Kapitel:** " + " · ".join(
            f"{c['nr']}. {c['titel']} ({fmt_dur(c['sekunden'])})" for c in manifest["kapitel"]))
    fname_base = re.sub(r"[^\w\- ]", "", (titel or "maerchen")).strip() or "maerchen"
    ext = "m4a" if export_fmt == "m4a" else "mp3"
    c1, c2, c3 = st.columns(3)
    c1.download_button(f"⬇️ {fname_base}.{ext}", full_audio,
                       file_name=f"{fname_base}.{ext}",
                       key=f"dl_full_{ext}")
    c2.download_button("⬇️ manifest.json",
                       json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
                       file_name="manifest.json", mime="application/json",
                       key="dl_manifest")
    c3.download_button(f"⬇️ {fname_base}_paket.zip", st.session_state.get("zip_bytes"),
                       file_name=f"{fname_base}_paket.zip", mime="application/zip",
                       key="dl_zip")
    with st.expander("⬇️ Einzelkapitel herunterladen"):
        for n, data in st.session_state.get("audio_chapters", []):
            st.download_button(f"⬇️ {n}", data, file_name=n, key=f"dl_{n}")
    st.caption("📦 Das ZIP enthält manifest.json + audio/ + bilder/ – exakt die Struktur "
               "für R2 und die App. Herunterladen, bevor du die Seite schließt!")

# ---------------- Reset ----------------
if st.button("🗑️ Alles zurücksetzen"):
    # FIX v1.3: auch die Checkbox-Keys aus Schritt 3 aufräumen
    for k in list(st.session_state.keys()):
        if k.startswith("chg_"):
            st.session_state.pop(k, None)
    for k in ["text_raw", "titel", "band_at_regie", "regie_sig", "tagged", "diff",
              "text_final", "check_sig", "bericht", "images", "img_sig",
              "audio_chapters", "full_audio", "full_name", "durations",
              "manifest", "zip_bytes"]:
        st.session_state.pop(k, None)
    st.session_state.band = "6-8"
    st.rerun()
