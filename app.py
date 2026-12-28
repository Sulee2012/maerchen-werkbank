# ============================================================
# Vorlesezeit-Werkbank v1.0
# Regie (Audio-Tags) -> KI-Check (Prüfbericht) -> TTS (Emilia)
# Keys liegen ausschließlich in Streamlit-Secrets, nie im Code!
# ============================================================
import io, json, re, time
import streamlit as st
from groq import Groq
from elevenlabs.client import ElevenLabs
from pydub import AudioSegment
from pydub.effects import normalize

st.set_page_config(page_title="Vorlesezeit-Werkbank", page_icon="📖", layout="wide")

# ---------------- Konstanten ----------------
GROQ_MODELS = ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"]
TTS_MODELS = {
    "Eleven v3 (expressiv, mit Tags)": "eleven_v3",
    "Multilingual v2 (stabil, ohne Tags)": "eleven_multilingual_v2",
}
# Nur dokumentierte v3-Tags verwenden – unbekannte Tags könnten Probleme machen
ERLAUBTE_TAGS = ["[pause]", "[whispers]", "[excited]", "[sad]", "[angry]",
                 "[laughs]", "[sighs]", "[suspenseful]", "[curious]"]

# grobe Schätzung: Deutsch ~900 Zeichen pro gesprochener Minute
CHARS_PER_MINUTE = 900
CHUNK_GROQ = 5000   # Zeichen pro Regie-Anfrage (Free-Tier-freundlich)
CHUNK_TTS  = 2500   # Zeichen pro TTS-Anfrage

# ---------------- Clients ----------------
def get_groq():
    return Groq(api_key=st.secrets["GROQ_API_KEY"])

def get_el():
    return ElevenLabs(api_key=st.secrets["ELEVENLABS_API_KEY"])
# ---------------- Dynamische Groq-Modellliste ----------------
GROQ_EXCLUDE = ["whisper", "tts", "guard", "embed", "distil"]  # keine Chat-Modelle

@st.cache_data(ttl=600)
def list_groq_models():
    """Lädt die aktuell verfügbaren Chat-Modelle aus deinem Groq-Konto."""
    try:
        resp = get_groq().models.list()
        data = getattr(resp, "data", resp)
        ids = []
        for m in data:
            mid = getattr(m, "id", str(m))
            if not any(x in mid.lower() for x in GROQ_EXCLUDE):
                ids.append(mid)
        return sorted(ids)
    except Exception:
        return []

def pick_default_model(ids):
    """Bevorzugt starke Allround-Modelle für deutschen Text."""
    prefs = ["llama-3.3-70b", "llama-4-maverick", "llama-4-scout",
             "gpt-oss-120b", "kimi-k2", "llama-4", "gpt-oss"]
    for p in prefs:
        for mid in ids:
            if p in mid.lower():
                return mid
    return ids[0] if ids else "openai/gpt-oss-120b"with st.sidebar:
# ---------------- Hilfsfunktionen ----------------
def est_minutes(text):
    return max(1, round(len(text) / CHARS_PER_MINUTE))

def split_paragraph_chunks(text, max_len):
    """Teilt Text an Absatz-Grenzen; Notfall: harte Teilung an Satzenden."""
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

def groq_chat(system, user, model, temperature=0.7, max_tokens=8000):
    """Ein Groq-Aufruf mit Retry bei Free-Tier-Rate-Limits."""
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
            time.sleep(15 * (attempt + 1))   # 15s, 30s warten
    raise RuntimeError(f"Groq-Aufruf fehlgeschlagen: {last_err}")

def extract_json(raw):
    """JSON aus Modell-Antwort holen – auch mit ```-Fences drumherum."""
    raw = raw.strip()
    raw = re.sub(r"^```(json)?\s*|\s*```$", "", raw, flags=re.MULTILINE)
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not m:
        raise ValueError("Kein JSON in der Antwort gefunden.")
    return json.loads(m.group(0))

# ---------------- Regie-Pass (Audio-Tags) ----------------
REGIE_SYSTEM = (
    "Du bist die Regie einer deutschen Hörbuch-Produktion für kindgerechte Märchen. "
    "Deine einzige Aufgabe: Füge in den Text Audio-Tags ein, damit die Stimme Ausdruck bekommt.\n"
    "REGELN:\n"
    f"- Erlaubte Tags (NUR diese): {', '.join(ERLAUBTE_TAGS)}\n"
    "- Verändere NIEMALS die Worte des Textes – nur Tags einfügen.\n"
    "- [pause] sparsam: nach 'Es war einmal', vor Wendepunkten, vor dem Schluss.\n"
    "- [suspenseful] unmittelbar VOR spannenden Sätzen, [whispers] für Geheimes/Flüstern,\n"
    "  [excited] für Freude, [sad]/[angry] nur wo die Szene es wirklich trägt,\n"
    "  [curious] bei Fragen der Figuren, [laughs]/[sighs] nur bei echtem Anlass.\n"
    "- Nie zwei Tags direkt nebeneinander; Tags immer am Satzanfang oder Satzende.\n"
    "- Gib NUR den getaggten Text zurück – keine Erklärungen, keine Anführungszeichen drumherum."
)

def regie_pass(text, model, progress=None):
    chunks = split_paragraph_chunks(text, CHUNK_GROQ)
    out = []
    for i, ch in enumerate(chunks):
        antwort = groq_chat(REGIE_SYSTEM, ch, model=model, temperature=0.5)
        # Sicherheitsnetz: Tags rausfiltern, die nicht erlaubt sind
        antwort = re.sub(r"\[(?!pause|whispers|excited|sad|angry|laughs|sighs|suspenseful|curious)[^\]]{1,30}\]", "", antwort)
        out.append(antwort.strip())
        if progress:
            progress.progress((i + 1) / len(chunks), text=f"Regie-Pass: Chunk {i+1}/{len(chunks)}")
        if i < len(chunks) - 1:
            time.sleep(3)   # Free-Tier schonen
    return "\n\n".join(out)

# ---------------- KI-Check (Prüfkatalog v1) ----------------
CHECK_SYSTEM = (
    "Du bist eine deutsche Medienpädagogik-Redaktion und prüfst Märchen-Texte auf Kindsgerechtigkeit. "
    "Nutze diesen Prüfkatalog v1 (Stand 2027, kalibriert an heutigen Kindern):\n"
    "- Stufe 1: Für das Märchen-Genre normale, AUFGELOESTE Szenen (z.B. Wolf verschlingt Großmutter und "
    "beide werden gerettet; Jäger schneidet Wolfsbauch auf). Auch 'Friss'-Szenen im klaren Gut-Böse-Rahmen.\n"
    "- Stufe 2: Intensiver, aber aufgelöst: Hunger/Armut/Obdachlosigkeit, Tod von Bezugspersonen, "
    "religiöse Bezüge, langer Grusel ohne direkte Auflösung in derselben Szene. (Audio+Schlafenszeit-Kontext beachten!)\n"
    "- Stufe 3: UNAUFGELOESTE Bedrohung, realistische (nicht-märchentypische) Gewalt, "
    "verzweifelte Kinder ohne Trost, verstörende Details. -> nicht für unter 8.\n"
    "- schlafgeeignet: endet die Geschichte beruhigend und warm? (Für Vorlesezeit am Abend wichtig.)\n"
    "Antworte AUSSCHLIESSLICH mit JSON in genau diesem Format:\n"
    '{"kindgerecht": true, "empfohlenes_alter": [4,8], "schlafgeeignet": true, '
    '"zusammenfassung": "2-3 Sätze in einfachen Worten", '
    '"szenen": [{"anteil": 0.0-1.0 (Position im Text als Dezimalzahl), "kategorie": "Kurzname", '
    '"stufe": 1-3, "beschreibung": "was passiert, 1 Satz", "aufgeloest": true/false}], '
    '"gespraechskarten": ["Frage 1", "Frage 2", "Frage 3"], "fussnote": "leer falls keiner, sonst Hinweis für Eltern"}'
)

def ki_check(text, model):
    antwort = groq_chat(CHECK_SYSTEM, f"Märchentext:\n\n{text}", model=model,
                        temperature=0.2, max_tokens=1500)
    bericht = extract_json(antwort)
    bericht.setdefault("szenen", [])
    bericht.setdefault("gespraechskarten", [])
    return bericht
  # ---------------- ElevenLabs: Stimmen & Guthaben ----------------
def list_voices():
    """Liefert [(name, voice_id), ...] – nutzt 'Stimmen: Gelesen'."""
    resp = get_el().voices.get_all()
    voices = getattr(resp, "voices", resp)
    return sorted([(v.name, v.voice_id) for v in voices])

def default_voice_id(voices):
    """Emilia bevorzugen, sonst erste weiblich klingende / erste überhaupt."""
    for name, vid in voices:
        if "emilia" in name.lower():
            return vid
    return voices[0][1] if voices else None

def credits_info():
    """Zeichen-Verbrauch – nutzt 'Benutzer: Gelesen'."""
    try:
        sub = get_el().user.get_subscription()
        used = getattr(sub, "character_count", 0)
        limit = getattr(sub, "character_limit", 0)
        return used, limit
    except Exception:
        return None, None

# ---------------- TTS + Audio-Verarbeitung ----------------
def tts_chunk(voice_id, model_id, text):
    """Eine TTS-Anfrage -> MP3-Bytes. Nutzt 'Text zu Sprache: Zugriff'."""
    result = get_el().text_to_speech.convert(
        voice_id=voice_id, model_id=model_id, text=text,
        output_format="mp3_44100_128")
    if isinstance(result, bytes):
        return result
    return b"".join(result)   # SDK liefert teils einen Iterator

def generate_audio(voice_id, model_id, tagged_text, fmt="mp3", progress=None):
    """
    Alle Chunks generieren -> mit kurzer Pause zusammenfügen ->
    Mono + Loudness-Normalisierung -> kompaktes Exportformat.
    """
    chunks = split_paragraph_chunks(tagged_text, CHUNK_TTS)
    segs, silence = [], AudioSegment.silent(duration=300)
    for i, ch in enumerate(chunks):
        for attempt in range(3):
            try:
                data = tts_chunk(voice_id, model_id, ch)
                break
            except Exception as e:
                if attempt == 2:
                    raise RuntimeError(f"TTS fehlgeschlagen (Chunk {i+1}): {e}")
                time.sleep(20 * (attempt + 1))
        segs.append(AudioSegment.from_file(io.BytesIO(data), format="mp3"))
        if progress:
            progress.progress((i + 1) / len(chunks), text=f"TTS: Chunk {i+1}/{len(chunks)}")
        if i < len(chunks) - 1:
            time.sleep(1.5)   # Rate-Limits schonen
    full = segs[0]
    for s in segs[1:]:
        full += silence + s
    full = normalize(full.set_channels(1))     # Mono, gleiche Lautstärke
    out = io.BytesIO()
    if fmt == "m4a":
        full.export(out, format="ipod", bitrate="64k")   # klein (~0,5 MB/Min)
        mime = "audio/mp4"
    else:
        full.export(out, format="mp3", bitrate="96k")    # kompatibel
        mime = "audio/mpeg"
    return out.getvalue(), mime
  # ---------------- Session-State ----------------
for key, default in {"text_raw": "", "tagged": "", "bericht": None,
                     "audio": None, "mime": "audio/mpeg"}.items():
    if key not in st.session_state:
        st.session_state[key] = default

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
        groq_model = st.selectbox("Groq-Modell (Autor/Regie/Check)",
                                  ["openai/gpt-oss-120b"])
        st.warning("Modellliste nicht ladbar – Fallback aktiv. Prüfe GROQ_API_KEY.")
    tts_model_name = st.selectbox("TTS-Modell", list(TTS_MODELS.keys()))
    tts_model = TTS_MODELS[tts_model_name]
    export_fmt = st.radio("Exportformat", ["mp3", "m4a"],
                          help="mp3 = kompatibel · m4a = kleiner")
    st.divider()
    try:
        voices = list_voices()
        names = [n for n, _ in voices]
        picked = st.selectbox("Stimme", names)
        voice_id = dict(voices)[picked]
        used, limit = credits_info()
        if limit:
            rest = limit - used
            st.caption(f"Zeichen heute/Monat: {used:,} / {limit:,} (restlich: {rest:,})")
    except Exception as e:
        voices, voice_id = [], None
        st.error(f"ElevenLabs-Verbindung prüfen: {e}")

# ---------------- Hauptbereich ----------------
st.title("📖 Vorlesezeit-Werkbank v1.0")
st.caption("Text → Regie-Tags → KI-Check → fertige MP3/M4A für den Prototyp & R2")

st.subheader("1 · Geschichte")
titel = st.text_input("Titel", value=st.session_state.text_raw and "" or "")
datei = st.file_uploader("…oder .txt hochladen", type=["txt"])
if datei is not None:
    st.session_state.text_raw = datei.getvalue().decode("utf-8")
st.session_state.text_raw = st.text_area(
    "Märchentext (Absätze mit Leerzeilen trennen)",
    value=st.session_state.text_raw, height=260)
if st.session_state.text_raw:
    st.caption(f"{len(st.session_state.text_raw):,} Zeichen · geschätzte Länge: "
               f"~{est_minutes(st.session_state.text_raw)} Min")

st.subheader("2 · Regie-Pass (Audio-Tags)")
if st.button("🎬 Regie laufen lassen", disabled=not st.session_state.text_raw):
    p = st.progress(0.0)
    try:
        st.session_state.tagged = regie_pass(st.session_state.text_raw, groq_model, p)
        st.success("Regie-Pass fertig – unten prüfen/anpassen und weiter zu Schritt 3.")
    except Exception as e:
        st.error(str(e))
if st.session_state.tagged:
    st.session_state.tagged = st.text_area(
        "Getaggter Text (manuell korrigierbar!)",
        value=st.session_state.tagged, height=300)
    st.caption(f"{len(st.session_state.tagged):,} Zeichen – Credits werden hierfür gebraucht.")

st.subheader("3 · KI-Check (Kindsgerechtigkeit, Prüfkatalog v1)")
if st.button("🛡️ Prüfen", disabled=not st.session_state.text_raw):
    with st.spinner("Redaktion liest …"):
        try:
            st.session_state.bericht = ki_check(st.session_state.text_raw, groq_model)
        except Exception as e:
            st.error(f"Check fehlgeschlagen: {e}")
b = st.session_state.bericht
if b:
    ok = b.get("kindgerecht", False)
    st.markdown(f"**Prüfergebnis:** {'🟢 kindgerecht' if ok else '🔴 bedenken'} · "
                f"empfohlen {b.get('empfohlenes_alter', ['?','?'])[0]}–{b.get('empfohlenes_alter', ['?','?'])[1]} Jahre · "
                f"schlafgeeignet: {'ja ✅' if b.get('schlafgeeignet') else 'nein ⚠️'}")
    st.info(b.get("zusammenfassung", ""))
    if b.get("szenen"):
        st.markdown("**Markierte Szenen** (Minuten = Anteil × geschätzte Länge):")
        for s in b["szenen"]:
            min_pos = round(s.get("anteil", 0) * est_minutes(st.session_state.text_raw))
            icon = {1: "🟡", 2: "🟠", 3: "🔴"}.get(s.get("stufe", 1), "⚪")
            aufg = "aufgelöst ✅" if s.get("aufgeloest") else "**UNAUFGELOST** ⚠️"
            st.markdown(f"- {icon} ab ~Min {min_pos}: **{s.get('kategorie','?')}** (Stufe {s.get('stufe','?')}, {aufg}) – {s.get('beschreibung','')}")
    if b.get("gespraechskarten"):
        st.markdown("**Gesprächskarten:** " + " · ".join(b["gespraechskarten"]))
    if b.get("fussnote"):
        st.warning(f"Fußnote: {b['fussnote']}")

st.subheader("4 · TTS erzeugen")
if st.button("🎙️ Stimme generieren", disabled=(not st.session_state.tagged or not voice_id)):
    laenge = len(st.session_state.tagged)
    if limit and laenge > (limit - used):
        st.error(f"Nicht genug Zeichen übrig: {laenge:,} gebraucht, {limit-used:,} übrig. Morgen weiter oder Modell-Upgrade.")
    else:
        p = st.progress(0.0)
        try:
            st.session_state.audio, st.session_state.mime = generate_audio(
                voice_id, tts_model, st.session_state.tagged, export_fmt, p)
            st.success("Fertig! Unten anhören & herunterladen.")
        except Exception as e:
            st.error(str(e))
if st.session_state.audio:
    st.audio(st.session_state.audio, format=st.session_state.mime)
    ext = "m4a" if export_fmt == "m4a" else "mp3"
    fname = re.sub(r"[^\w\- ]", "", (titel or "maerchen")).strip() or "maerchen"
    st.download_button(f"⬇️ {fname}.{ext} speichern", st.session_state.audio,
                       file_name=f"{fname}.{ext}")

if st.button("🗑️ Alles zurücksetzen"):
    for k in ["text_raw", "tagged", "bericht", "audio"]:
        st.session_state[k] = "" if k in ("text_raw", "tagged") else (None if k == "bericht" else None)
    st.session_state["mime"] = "audio/mpeg"
    st.rerun()
