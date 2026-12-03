/**
 * Warm bilingual Hinglish/Hindi+English UI labels, error guidance, and text-scale helpers (LOCKED).
 */

export const TEXT_SCALE_STORAGE_KEY = "biographer.textScale";

const VALID_TEXT_SCALES = new Set(["normal", "large", "xlarge"]);

export function getStoredTextScale() {
  try {
    const saved = localStorage.getItem(TEXT_SCALE_STORAGE_KEY);
    if (saved && VALID_TEXT_SCALES.has(saved)) {
      return saved;
    }
  } catch {
    // Ignore storage access errors in restricted browser contexts
  }
  return "normal";
}

export function applyTextScale(scale) {
  const resolved = VALID_TEXT_SCALES.has(scale) ? scale : "normal";
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.dataset.textScale = resolved;
    const buttons = document.querySelectorAll(".text-scale-btn");
    for (const btn of buttons) {
      const isMatch = btn.dataset && btn.dataset.textScale === resolved;
      btn.setAttribute("aria-pressed", isMatch ? "true" : "false");
      btn.classList.toggle("active", Boolean(isMatch));
    }
  }
  try {
    localStorage.setItem(TEXT_SCALE_STORAGE_KEY, resolved);
  } catch {
    // Ignore storage write errors
  }
  return resolved;
}

export function initTextScaleControls() {
  const initial = applyTextScale(getStoredTextScale());
  if (typeof document === "undefined") {
    return initial;
  }
  const buttons = document.querySelectorAll(".text-scale-btn");
  for (const btn of buttons) {
    if (btn.dataset && btn.dataset.scaleBound === "1") {
      continue;
    }
    if (btn.dataset) {
      btn.dataset.scaleBound = "1";
    }
    btn.addEventListener("click", () => {
      const nextScale = btn.dataset ? btn.dataset.textScale : "normal";
      applyTextScale(nextScale);
    });
  }
  return initial;
}

export function syncDocumentLang(languageMode) {
  if (typeof document === "undefined" || !document.documentElement) {
    return "en-IN";
  }
  const resolved = languageMode === "hindi" ? "hi" : "en-IN";
  document.documentElement.lang = resolved;
  return resolved;
}

export const LIVE_STATE_LABELS = Object.freeze({
  idle: "बातचीत के लिए तैयार · Ready to Listen",
  connecting: "जुड़ रहे हैं… · Connecting…",
  greeting_and_chatting: "नमस्ते! शुरू कर रहे हैं… · Greeting & Chatting",
  assistant_speaking:
    "बोल रहे हैं… बीच में बोलकर रोक सकते हैं · Speaking — Talk anytime to interrupt",
  listening: "सुन रहे हैं… बोलिए · Listening — Speak freely",
  user_speaking: "हम सुन रहे हैं… · Listening to you…",
  paused: "रुके हुए हैं · Paused",
  text_fallback: "लिखकर या रिकॉर्ड करके बताएं · Type or Record Voice",
});

export function formatLiveStateLabel(state) {
  const key = String(state || "").trim();
  return LIVE_STATE_LABELS[key] || LIVE_STATE_LABELS.idle;
}

const AFFECT_LABELS = Object.freeze({
  nostalgia_warm: "मीठी यादें · Warm Nostalgia",
  grief_loss: "कोमल व गहरी याद · Tender Memory",
  struggle_conflict: "हिम्मत और संघर्ष · Strength & Struggle",
  pride_milestone: "गर्व का पल · Proud Milestone",
  hesitant_skip: "आराम से, आगे बढ़ सकते हैं · Gentle Pace",
  neutral_detail: "कहानी का हिस्सा · Story Detail",
});

export function formatAffectLabel(affectTag) {
  const key = String(affectTag || "").trim();
  return AFFECT_LABELS[key] || AFFECT_LABELS.neutral_detail;
}

const FRIENDLY_ERROR_MESSAGES = Object.freeze({
  // 1. Provider / LLM / Settings errors
  LLM_AUTH_ERROR:
    "API कुंजी स्वीकार नहीं हुई या गायब है — कृपया Settings में कुंजी जांचें या Local विकल्प चुनें। Could not sign in with that API key; please check Settings or switch to Local.",
  LLM_UPSTREAM_ERROR:
    "बाहरी सेवा से अभी संपर्क नहीं हो पा रहा — आप आराम से Local विकल्प पर जारी रख सकते हैं। Could not reach the cloud service; you may continue using Local mode.",
  UNSUPPORTED_PROVIDER:
    "चुनी गई सेवा उपलब्ध नहीं है — कृपया Settings में सही विकल्प चुनें। Selected provider is not supported; please choose another in Settings.",
  INVALID_BASE_URL:
    "सेवा का URL पता सही नहीं लग रहा है — कृपया Settings में जांचें। The provider base URL looks invalid; please check Settings.",
  INVALID_PROVIDER_URL:
    "सेवा का पता सही नहीं लग रहा है — कृपया Settings में जांचें। The provider address looks invalid; please check Settings.",
  INVALID_MODEL:
    "चुने गए मॉडल का नाम सही नहीं है — कृपया Settings में मॉडल का नाम जांचें। That model name looks invalid; please check Settings.",
  INVALID_VOICE:
    "चुनी गई आवाज़ उपलब्ध नहीं है — कृपया Settings में कोई दूसरी आवाज़ चुनें। That voice name is not supported; please check Settings.",
  UNSUPPORTED_LIVE_PROVIDER:
    "इस सेवा के लिए सीधी आवाज़ (Live Audio) उपलब्ध नहीं है — कृपया लिखकर या रिकॉर्ड करके बताएं। Live voice is not supported for this provider; please use Text & Voice Clip.",

  // 2. Audio upload / validation errors
  UNSUPPORTED_AUDIO_TYPE:
    "यह ऑडियो फ़ॉर्मेट पढ़ नहीं पाए — कृपया माइक्रोफ़ोन से दोबारा रिकॉर्ड करें। Could not read that audio format; please record again.",
  INVALID_AUDIO_SIGNATURE:
    "यह ऑडियो फ़ाइल सही नहीं लग रही है — कृपया दोबारा रिकॉर्ड करके भेजें। The audio file could not be verified; please record again.",
  EMPTY_AUDIO:
    "कोई आवाज़ रिकॉर्ड नहीं हो पाई — कृपया माइक के पास थोड़ा ज़ोर से बोलकर फिर कोशिश करें। No sound was recorded; please try speaking again.",
  AUDIO_TOO_LARGE:
    "यह ऑडियो क्लिप थोड़ी बड़ी है — कृपया छोटा हिस्सा रिकॉर्ड करें। That audio clip is too large; please record a shorter clip.",
  UNSUPPORTED_AUDIO_PROVIDER:
    "यह सेवा सीधे ऑडियो फ़ाइल नहीं लेती — कृपया अपनी बात लिखकर भेजें या दूसरा विकल्प चुनें। This provider requires text rather than audio clips.",

  // 3. Resource not-found errors
  PROFILE_NOT_FOUND:
    "यह प्रोफ़ाइल नहीं मिल सकी — कृपया ऊपर से सही नाम चुनें। That storyteller profile could not be found.",
  SESSION_NOT_FOUND:
    "यह बातचीत सत्र नहीं मिल सका — कृपया नया सत्र शुरू करें। That interview session could not be found.",
  CHAPTER_NOT_FOUND:
    "यह अध्याय नहीं मिल सका — कृपया किताब फिर से तैयार करके देखें। That chapter could not be found.",
  ANNOTATION_NOT_FOUND:
    "यह टिप्पणी नहीं मिल सकी — कृपया पेज रीफ़्रेश करके देखें। That highlight note could not be found.",
  AUDIO_NOT_FOUND:
    "यह ऑडियो रिकॉर्डिंग नहीं मिल सकी — कृपया फिर से रिकॉर्ड करें। That audio recording could not be found.",
  MEMORY_NOT_FOUND:
    "यह याद सूची में नहीं मिली — कृपया पेज रीफ़्रेश करके देखें। That memory item could not be found.",
  REVISION_NOT_FOUND:
    "किताब का यह पुराना संस्करण नहीं मिल सका। That chapter revision could not be found.",

  // 4. Session lifecycle, book revision & live WS errors
  SESSION_PAUSED:
    "यह बातचीत अभी रुकी हुई है — आगे बढ़ने के लिए 'जारी रखें · Resume' दबाएं। This session is paused; tap Resume to continue.",
  SESSION_COMPLETED:
    "यह बातचीत पूरी हो चुकी है — आगे बात करने के लिए नया सत्र शुरू करें। This session is complete; please start a new session.",
  VERSION_CONFLICT:
    "किताब का नया रूप पहले ही बन चुका है — कृपया पेज रीफ़्रेश करके देखें। A newer chapter version already exists; please refresh.",
  STALE_REVISION:
    "यह टिप्पणी पुराने अध्याय पर थी — कृपया नए अध्याय पर फिर से चुनें। This note belongs to an older chapter draft; please select the current draft.",
  NOTHING_TO_EXPAND:
    "अध्याय बढ़ाने के लिए अभी कोई नई टिप्पणी या निर्देश नहीं मिला — कृपया पहले टिप्पणी जोड़ें। Add a highlight note or instruction before expanding the chapter.",
  TURN_CONFLICT:
    "पिछली बात अभी सहेजी जा रही है — कृपया एक पल रुककर फिर भेजें। Previous turn is still saving; please wait a moment and try again.",
  CONNECT_TIMEOUT:
    "आवाज़ से जुड़ने में समय लग रहा है — कृपया थोड़ी देर बाद कोशिश करें या लिखकर बताएं। Live voice connection timed out; please retry or type your story.",
  WS_ERROR:
    "सीधी आवाज़ का संपर्क टूट गया — आप फिर से जुड़ सकते हैं या लिखकर बताएं। Live audio connection had an issue; please reconnect or type.",
  WS_QUERY_SECRET_FORBIDDEN:
    "सुरक्षा के लिए API कुंजी सीधे लिंक में नहीं भेजी जा सकती। For security, API keys cannot be passed in the connection address.",
  SESSION_START_REQUIRED:
    "बातचीत शुरू करने के लिए सत्र की जानकारी दोबारा भेजी जा रही है। Session setup is required before speaking; please reconnect.",
  INTERNAL_LIVE_ERROR:
    "सीधी आवाज़ सेवा में कुछ तकनीकी दिक्कत आई — कृपया लिखकर या दोबारा जुड़कर बताएं। Live voice hit an unexpected problem; please reconnect or type.",
  VALIDATION_ERROR:
    "कृपया भरी हुई जानकारी एक बार जांच लें। Please check the entered details and try again.",
});

export function formatFriendlyError(code, fallbackMessage) {
  const cleanCode = typeof code === "string" ? code.trim() : "";
  const cleanFallback = typeof fallbackMessage === "string" ? fallbackMessage.trim() : "";
  const mapped = cleanCode ? FRIENDLY_ERROR_MESSAGES[cleanCode] : "";

  if (mapped) {
    return `${mapped} (${cleanCode})`;
  }
  if (cleanCode && cleanFallback) {
    if (cleanFallback.includes(cleanCode)) {
      return cleanFallback;
    }
    return `${cleanFallback} (${cleanCode})`;
  }
  if (cleanCode) {
    return `कुछ दिक्कत आई है — कृपया फिर से कोशिश करें। Something went wrong (${cleanCode})`;
  }
  return (
    cleanFallback ||
    "कुछ दिक्कत आई है — कृपया आराम से दोबारा कोशिश करें। Something went wrong; please try again."
  );
}

const MEMORY_TYPE_LABELS = Object.freeze({
  person: "रिश्ते / लोग · Person",
  place: "जगह · Place",
  era: "दौर / समय · Era",
  theme: "विषय · Theme",
  sensory_cue: "खुशबू / स्वाद / एहसास · Sensory Cue",
  open_thread: "आगे की बात · Open Thread",
  style_pref: "पसंद · Style Preference",
});

export function formatMemoryTypeLabel(itemType) {
  const key = String(itemType || "").trim();
  return MEMORY_TYPE_LABELS[key] || key || "याद · Memory";
}

const MEMORY_VALENCE_LABELS = Object.freeze({
  warm: "मीठी याद · Warm",
  tender_grief: "कोमल भावना · Tender",
  grief_loss: "कोमल भावना · Tender",
  resilient_struggle: "हिम्मत · Resilient",
  proud: "गर्व · Proud",
  guarded: "सहज / आराम से · Gentle",
  neutral: "सामान्य · Neutral",
});

export function formatMemoryValenceLabel(valence) {
  const key = String(valence || "").trim();
  return MEMORY_VALENCE_LABELS[key] || key || MEMORY_VALENCE_LABELS.neutral;
}

const LANGUAGE_NAME_LABELS = Object.freeze({
  auto: "मिली-जुली भाषा · Auto (Hindi & Hinglish)",
  hinglish: "हिंग्लिश · Hinglish (Roman)",
  hindi: "हिंदी · Hindi (देवनागरी)",
});

export function formatLanguageName(lang) {
  const key = String(lang || "").trim();
  return LANGUAGE_NAME_LABELS[key] || key || LANGUAGE_NAME_LABELS.auto;
}

export const PROVENANCE_LABELS = Object.freeze({
  turn: "बातचीत · Interview Turn",
  transcript_log: "मूल रिकॉर्ड · Raw Transcript",
  annotation: "किताब की टिप्पणी · Book Highlight Note",
  audio: "आवाज़ क्लिप · Voice Clip",
  story_entry: "जीवन प्रसंग · Story Entry",
  memory_item: "याद कड़ी · Memory Graph",
  chapter_revision: "अध्याय ड्राफ़्ट · Chapter Draft",
  chapter_paragraph: "अनुच्छेद स्रोत · Paragraph Source",
  summary_toggle: "स्रोत और समय देखें · View Sources & Timestamps",
  no_sources: "अभी इस हिस्से के लिए कोई अलग स्रोत दर्ज नहीं है। No source records linked yet.",
  logs_summary: "सत्र के मूल टाइमस्टैम्प लॉग · Raw Timestamped Transcript Logs",
  logs_include_interim: "अधूरे लाइव बोल भी दिखाएं · Include interim captions",
  logs_download_jsonl: "JSONL डाउनलोड करें · Download JSONL",
  logs_empty: "इस सत्र में अभी कोई लॉग दर्ज नहीं हुआ है। No transcript logs recorded yet.",
});

export function formatProvenanceSourceLabel(sourceKind) {
  const key = String(sourceKind || "").trim();
  return PROVENANCE_LABELS[key] || key || PROVENANCE_LABELS.turn;
}

export const EVENT_TYPE_LABELS = Object.freeze({
  "session.greeting": "शुरुआती अभिवादन · Opening Greeting",
  "session.pause": "बातचीत रोकी · Session Paused",
  "session.resume": "बातचीत फिर शुरू · Session Resumed",
  "turn.user": "आपकी बात · Your Turn",
  "turn.user_transcribed": "आवाज़ से लिखा गया · Voice Transcribed",
  "turn.assistant": "जीवनीकार का उत्तर · Biographer Reply",
  "ws.user_caption_interim": "लाइव बोल (अस्थायी) · Live Caption (Interim)",
  "ws.user_caption_final": "लाइव बोल (पक्का) · Live Caption (Final)",
  "ws.input_commit": "बोलकर भेजा · Voice Input Committed",
  "ws.text_input": "लिखकर भेजा · Text Input Sent",
  "ws.assistant_speak": "जीवनीकार बोले · Biographer Spoke",
  "ws.assistant_interrupted": "बीच में रोका गया · Interrupted (Barge-In)",
  "memory.created": "याद जोड़ी · Memory Added",
  "memory.updated": "याद बदली · Memory Updated",
  "memory.deleted": "याद हटाई · Memory Removed",
  "book.annotation_created": "टिप्पणी जोड़ी · Highlight Added",
  "book.annotation_updated": "टिप्पणी बदली · Highlight Updated",
  "book.audio_transcribed": "किताब ऑडियो लिखा गया · Book Audio Transcribed",
  "book.expand": "अध्याय बढ़ाया · Chapter Expanded",
  "book.restore": "पुराना ड्राफ़्ट बहाल · Revision Restored",
});

export function formatTranscriptEventLabel(eventType) {
  const key = String(eventType || "").trim();
  return EVENT_TYPE_LABELS[key] || key || "सत्र गतिविधि · Transcript Event";
}

export function formatTimestampUtc(isoTimestamp, timestampMs = null) {
  const rawIso = typeof isoTimestamp === "string" ? isoTimestamp.trim() : "";
  let dateObj = null;
  if (typeof timestampMs === "number" && Number.isFinite(timestampMs) && timestampMs > 0) {
    dateObj = new Date(timestampMs);
  } else if (rawIso) {
    dateObj = new Date(rawIso);
  }
  if (dateObj && !Number.isNaN(dateObj.getTime())) {
    const iso = dateObj.toISOString();
    return `${iso.slice(0, 10)} ${iso.slice(11, 19)} UTC`;
  }
  return rawIso || "—";
}
