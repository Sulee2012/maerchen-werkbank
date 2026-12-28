# ---------------- Session-State ----------------
for key, default in {"text_raw": "", "tagged": "", "bericht": None,
                     "audio": None, "mime": "audio/mpeg"}.items():
    if key not in st.session_state:
        st.session_state[key] = default

# ---------------- Sidebar ----------------
with st.sidebar:
    st.header("⚙️ Einstellungen")
    groq_model = st.selectbox("Groq-Modell (Autor/Regie/Check)", GROQ_MODELS)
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
