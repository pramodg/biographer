/**
 * Browser MediaRecorder, audio upload, and Web Speech progressive enhancement (M7-web).
 */

function pickMimeType() {
  if (typeof MediaRecorder === "undefined") {
    return "";
  }
  const candidates = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/ogg;codecs=opus",
    "audio/ogg",
    "audio/mp4",
  ];
  if (typeof MediaRecorder.isTypeSupported !== "function") {
    return "audio/webm";
  }
  for (const mime of candidates) {
    if (MediaRecorder.isTypeSupported(mime)) {
      return mime;
    }
  }
  return "";
}

function extensionForMime(mimeType) {
  const base = (mimeType || "").split(";")[0].trim().toLowerCase();
  if (base === "audio/ogg") {
    return "ogg";
  }
  if (base === "audio/mp4") {
    return "m4a";
  }
  if (base === "audio/wav") {
    return "wav";
  }
  if (base === "audio/mpeg") {
    return "mp3";
  }
  return "webm";
}

function getSpeechRecognitionCtor() {
  return window.SpeechRecognition || window.webkitSpeechRecognition || null;
}

const MAX_TTS_CHUNK_CHARS = 160;

function sliceByCodePoints(text, maxChars) {
  const cps = [...text];
  const out = [];
  for (let i = 0; i < cps.length; i += maxChars) {
    const part = cps.slice(i, i + maxChars).join("").trim();
    if (part) {
      out.push(part);
    }
  }
  return out;
}

function splitLongClause(clause, maxChars) {
  const cleaned = clause.replace(/\s+/g, " ").trim();
  if (!cleaned) {
    return [];
  }
  if ([...cleaned].length <= maxChars) {
    return [cleaned];
  }
  const words = cleaned.split(" ");
  const chunks = [];
  let current = "";
  for (const word of words) {
    if (!word) {
      continue;
    }
    const candidate = current ? `${current} ${word}` : word;
    if ([...candidate].length <= maxChars) {
      current = candidate;
    } else {
      if (current) {
        chunks.push(current);
        current = "";
      }
      if ([...word].length <= maxChars) {
        current = word;
      } else {
        const parts = sliceByCodePoints(word, maxChars);
        for (let i = 0; i < parts.length - 1; i += 1) {
          chunks.push(parts[i]);
        }
        current = parts[parts.length - 1] || "";
      }
    }
  }
  if (current) {
    chunks.push(current);
  }
  return chunks;
}

function splitTtsChunks(text, maxChars = MAX_TTS_CHUNK_CHARS) {
  const cleaned = String(text || "").replace(/\s+/g, " ").trim();
  if (!cleaned) {
    return [];
  }
  if ([...cleaned].length <= maxChars) {
    return [cleaned];
  }
  const sentences = cleaned.match(/[^।॥.!?;\n]+[।॥.!?;\n]*/g) || [cleaned];
  const chunks = [];
  let current = "";
  for (const rawSentence of sentences) {
    const sentence = rawSentence.trim();
    if (!sentence) {
      continue;
    }
    const candidate = current ? `${current} ${sentence}` : sentence;
    if ([...candidate].length <= maxChars) {
      current = candidate;
    } else {
      if (current) {
        chunks.push(current);
        current = "";
      }
      if ([...sentence].length <= maxChars) {
        current = sentence;
      } else {
        const subChunks = splitLongClause(sentence, maxChars);
        for (let i = 0; i < subChunks.length - 1; i += 1) {
          chunks.push(subChunks[i]);
        }
        current = subChunks[subChunks.length - 1] || "";
      }
    }
  }
  if (current) {
    chunks.push(current);
  }
  return chunks;
}

const NOVELTY_VOICE_NAMES = new Set([
  "albert",
  "bad news",
  "bahh",
  "bells",
  "boing",
  "bubbles",
  "cellos",
  "deranged",
  "good news",
  "hysterical",
  "jester",
  "organ",
  "superstar",
  "trinoids",
  "whisper",
  "zarvox",
  "fred",
  "junior",
  "kathy",
  "ralph",
]);

const NATURAL_VOICE_HINTS = [
  "google",
  "natural",
  "microsoft",
  "siri",
  "lekha",
  "veena",
  "rishi",
  "neerja",
];

const PREFERRED_REGIONAL_LANGS = new Set(["hi-in", "en-in", "en-us"]);

function isNoveltyVoiceName(name) {
  const lower = String(name || "").trim().toLowerCase();
  if (!lower) {
    return false;
  }
  for (const novelty of NOVELTY_VOICE_NAMES) {
    if (lower === novelty || lower.startsWith(`${novelty} (`) || lower.startsWith(`${novelty} `)) {
      return true;
    }
  }
  return false;
}

function isNaturalVoiceName(name) {
  const lower = String(name || "").toLowerCase();
  if (!lower) {
    return false;
  }
  return NATURAL_VOICE_HINTS.some((hint) => lower.includes(hint));
}

function pickVoice(voices, targetLang) {
  if (!Array.isArray(voices) || voices.length === 0) {
    return null;
  }
  const normTarget = String(targetLang || "hi-IN").replace("_", "-").toLowerCase();
  const baseTarget = normTarget.split("-")[0];

  let bestVoice = null;
  let bestScore = -Infinity;

  for (let i = 0; i < voices.length; i += 1) {
    const v = voices[i];
    if (!v || !v.lang) {
      continue;
    }
    const vLang = String(v.lang).replace("_", "-").toLowerCase();
    let score = 0;

    if (v.lang === targetLang || vLang === normTarget) {
      score += 1000;
    } else if (vLang.startsWith(`${baseTarget}-`)) {
      score += 600;
      if (PREFERRED_REGIONAL_LANGS.has(vLang)) {
        score += 100;
      }
    } else if (vLang === baseTarget) {
      score += 300;
    } else {
      continue;
    }

    if (v.localService === true) {
      score += 80;
    }
    if (isNaturalVoiceName(v.name)) {
      score += 120;
    }
    if (isNoveltyVoiceName(v.name)) {
      score -= 500;
    }
    if (v.default === true) {
      score += 10;
    }

    if (score > bestScore) {
      bestScore = score;
      bestVoice = v;
    }
  }

  return bestVoice;
}

export function createAudioController() {
  let mediaRecorder = null;
  let mediaStream = null;
  let chunks = [];
  let activeMime = "";
  let startedAt = 0;
  let recognition = null;
  let finalCaption = "";
  let interimCaption = "";
  let recordingEpoch = 0;
  let speechEpoch = 0;
  let activeQueue = null;

  const isSupported = Boolean(
    typeof MediaRecorder !== "undefined" &&
      navigator.mediaDevices &&
      typeof navigator.mediaDevices.getUserMedia === "function"
  );

  function stopTracks() {
    if (mediaStream) {
      for (const track of mediaStream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore track stop errors
        }
      }
      mediaStream = null;
    }
  }

  function stopRecognition(preferAbort = false) {
    if (recognition) {
      const rec = recognition;
      recognition = null;
      try {
        if (preferAbort && typeof rec.abort === "function") {
          rec.abort();
        } else {
          rec.stop();
        }
      } catch {
        try {
          rec.stop();
        } catch {
          // Ignore already-stopped recognition errors
        }
      }
    }
  }

  async function startRecording(options = {}) {
    if (!isSupported) {
      throw new Error("Microphone recording (MediaRecorder) is unavailable in this browser.");
    }
    if (mediaRecorder && mediaRecorder.state === "recording") {
      return { recording: true, mimeType: activeMime };
    }

    recordingEpoch += 1;
    const myEpoch = recordingEpoch;
    stopTracks();
    stopRecognition(true);
    chunks = [];
    finalCaption = "";
    interimCaption = "";

    const acquiredStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    if (myEpoch !== recordingEpoch) {
      for (const track of acquiredStream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore track stop errors
        }
      }
      return { recording: false, aborted: true, mimeType: "" };
    }

    mediaStream = acquiredStream;
    activeMime = pickMimeType();
    const recOptions = activeMime ? { mimeType: activeMime } : undefined;
    const rec = recOptions
      ? new MediaRecorder(mediaStream, recOptions)
      : new MediaRecorder(mediaStream);
    mediaRecorder = rec;
    activeMime = rec.mimeType || activeMime || "audio/webm";
    startedAt = Date.now();

    rec.addEventListener("dataavailable", (evt) => {
      if (mediaRecorder !== rec) {
        return;
      }
      if (evt.data && evt.data.size > 0) {
        chunks.push(evt.data);
      }
    });

    // Request periodic chunks so even short recordings flush cleanly
    rec.start(200);

    // Optional Web Speech live captioning (progressive enhancement)
    const SpeechRec = getSpeechRecognitionCtor();
    if (SpeechRec && options.enableSpeechCaption !== false) {
      try {
        const speechLang =
          (typeof options.getSpeechLang === "function"
            ? options.getSpeechLang()
            : options.speechLang) || "hi-IN";
        recognition = new SpeechRec();
        recognition.lang = speechLang;
        recognition.interimResults = true;
        recognition.continuous = true;
        recognition.onresult = (event) => {
          if (mediaRecorder !== rec) {
            return;
          }
          let builtFinal = "";
          let builtInterim = "";
          for (let i = 0; i < event.results.length; i += 1) {
            const res = event.results[i];
            const transcript = res[0] ? res[0].transcript : "";
            if (res.isFinal) {
              builtFinal += `${transcript} `;
            } else {
              builtInterim += transcript;
            }
          }
          finalCaption = builtFinal.trim();
          interimCaption = builtInterim.trim();
          if (typeof options.onCaption === "function") {
            const combined = [finalCaption, interimCaption].filter(Boolean).join(" ").trim();
            options.onCaption(combined);
          }
        };
        recognition.onerror = () => {
          // Degrade silently when browser speech service is unavailable
        };
        recognition.start();
      } catch {
        recognition = null;
      }
    }

    return { recording: true, mimeType: activeMime };
  }

  async function stopRecording() {
    if (!mediaRecorder || mediaRecorder.state === "inactive") {
      stopTracks();
      stopRecognition(false);
      mediaRecorder = null;
      chunks = [];
      return null;
    }

    const stopEpoch = recordingEpoch;
    const recorder = mediaRecorder;
    const mime = activeMime || recorder.mimeType || "audio/webm";

    const blob = await new Promise((resolve, reject) => {
      const handleStop = () => {
        recorder.removeEventListener("stop", handleStop);
        recorder.removeEventListener("error", handleError);
        if (stopEpoch !== recordingEpoch) {
          resolve(null);
          return;
        }
        const resultBlob = new Blob(chunks, { type: mime });
        resolve(resultBlob);
      };
      const handleError = (evt) => {
        recorder.removeEventListener("stop", handleStop);
        recorder.removeEventListener("error", handleError);
        if (stopEpoch !== recordingEpoch) {
          resolve(null);
          return;
        }
        reject(evt.error || new Error("Audio recording failed."));
      };
      recorder.addEventListener("stop", handleStop);
      recorder.addEventListener("error", handleError);
      try {
        recorder.stop();
      } catch (err) {
        recorder.removeEventListener("stop", handleStop);
        recorder.removeEventListener("error", handleError);
        reject(err);
      }
    });

    if (stopEpoch !== recordingEpoch || !blob) {
      stopTracks();
      stopRecognition(true);
      if (mediaRecorder === recorder) {
        mediaRecorder = null;
      }
      chunks = [];
      finalCaption = "";
      interimCaption = "";
      return null;
    }

    const durationMs = Math.max(1, Date.now() - startedAt);
    stopTracks();
    stopRecognition(false);
    mediaRecorder = null;
    chunks = [];

    const ext = extensionForMime(mime);
    const caption = [finalCaption, interimCaption].filter(Boolean).join(" ").trim();
    finalCaption = "";
    interimCaption = "";
    return {
      blob,
      mimeType: mime,
      durationMs,
      filename: `voice-note-${Date.now()}.${ext}`,
      caption,
    };
  }

  function isRecording() {
    return Boolean(mediaRecorder && mediaRecorder.state === "recording");
  }

  function isSpeechRecognitionSupported() {
    return Boolean(getSpeechRecognitionCtor());
  }

  let cachedVoices = [];
  const voiceListeners = new Set();

  function refreshVoices() {
    if (
      typeof window.speechSynthesis === "undefined" ||
      typeof window.speechSynthesis.getVoices !== "function"
    ) {
      cachedVoices = [];
      return cachedVoices;
    }
    try {
      const current = window.speechSynthesis.getVoices() || [];
      if (Array.isArray(current)) {
        cachedVoices = current;
      }
    } catch {
      // Preserve existing cache on browser speech errors
    }
    return cachedVoices;
  }

  function handleVoicesChanged() {
    const voices = refreshVoices();
    for (const cb of voiceListeners) {
      try {
        cb([...voices]);
      } catch {
        // Ignore subscriber callback errors
      }
    }
  }

  if (
    typeof window.speechSynthesis !== "undefined" &&
    typeof window.speechSynthesis.addEventListener === "function"
  ) {
    try {
      window.speechSynthesis.addEventListener("voiceschanged", handleVoicesChanged);
    } catch {
      // Ignore if browser does not support EventTarget on speechSynthesis
    }
  }
  refreshVoices();

  function hasVoicesReady() {
    return refreshVoices().length > 0;
  }

  function getVoices() {
    return [...refreshVoices()];
  }

  function onVoicesChanged(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    voiceListeners.add(callback);
    return () => {
      voiceListeners.delete(callback);
    };
  }

  function clearQueueTimers(queue) {
    if (!queue) {
      return;
    }
    if (queue.nudgeTimerId !== null && queue.nudgeTimerId !== undefined) {
      clearTimeout(queue.nudgeTimerId);
      queue.nudgeTimerId = null;
    }
    if (queue.stallTimerId !== null && queue.stallTimerId !== undefined) {
      clearTimeout(queue.stallTimerId);
      queue.stallTimerId = null;
    }
  }

  function primeSpeechSynthesis() {
    const voices = refreshVoices();
    if (
      typeof window.speechSynthesis !== "undefined" &&
      typeof window.speechSynthesis.resume === "function"
    ) {
      try {
        window.speechSynthesis.resume();
      } catch {
        // Ignore speechSynthesis resume errors
      }
    }
    return voices.length > 0;
  }

  function cancelActiveSpeech({ notifyCancel = true } = {}) {
    speechEpoch += 1;
    const prev = activeQueue;
    activeQueue = null;
    if (prev) {
      prev.finished = true;
      prev.activeUtterance = null;
      clearQueueTimers(prev);
    }
    if (
      typeof window.speechSynthesis !== "undefined" &&
      typeof window.speechSynthesis.cancel === "function"
    ) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        // Ignore speechSynthesis cancel errors
      }
    }
    if (notifyCancel && prev && typeof prev.callbacks?.onCancel === "function") {
      try {
        prev.callbacks.onCancel();
      } catch {
        // Ignore callback errors
      }
    }
  }

  function speakText(text, hints = {}) {
    if (
      !text ||
      typeof window.speechSynthesis === "undefined" ||
      typeof window.speechSynthesis.speak !== "function" ||
      typeof window.SpeechSynthesisUtterance === "undefined"
    ) {
      return false;
    }
    const voices = refreshVoices();
    if (!voices || voices.length === 0) {
      return false;
    }
    try {
      cancelActiveSpeech({ notifyCancel: true });
      const utterance = new SpeechSynthesisUtterance(String(text));
      const targetLang = hints && hints.lang ? String(hints.lang) : "hi-IN";
      utterance.lang = targetLang;
      if (hints && typeof hints.rate === "number" && Number.isFinite(hints.rate)) {
        utterance.rate = hints.rate;
      }
      if (hints && typeof hints.pitch === "number" && Number.isFinite(hints.pitch)) {
        utterance.pitch = hints.pitch;
      }
      const match = pickVoice(voices, targetLang);
      if (match) {
        try {
          utterance.voice = match;
        } catch {
          // Ignore non-native SpeechSynthesisVoice objects
        }
      }
      window.speechSynthesis.speak(utterance);
      return true;
    } catch {
      return false;
    }
  }

  function buildQueueItems(segments) {
    const rawList = Array.isArray(segments)
      ? segments
      : typeof segments === "string"
        ? [segments]
        : [];
    const items = [];
    for (let i = 0; i < rawList.length; i += 1) {
      const seg = rawList[i];
      const rawText = typeof seg === "string" ? seg : seg && seg.text ? seg.text : "";
      const segLang = seg && typeof seg === "object" && seg.lang ? String(seg.lang) : null;
      const textChunks = splitTtsChunks(rawText);
      if (textChunks.length > 0) {
        items.push({ index: i, lang: segLang, chunks: textChunks });
      }
    }
    return items;
  }

  function speakQueue(segments, hints = {}, callbacks = {}) {
    const safeCallbacks = callbacks && typeof callbacks === "object" ? callbacks : {};
    const items = buildQueueItems(segments);
    if (items.length === 0) {
      return false;
    }
    if (
      typeof window.speechSynthesis === "undefined" ||
      typeof window.speechSynthesis.speak !== "function" ||
      typeof window.SpeechSynthesisUtterance === "undefined"
    ) {
      try {
        safeCallbacks.onError?.({
          reason: "speech_synthesis_unavailable",
          message: "Speech synthesis is unavailable in this browser.",
        });
      } catch {
        // Ignore callback errors
      }
      return false;
    }
    const voices = refreshVoices();
    if (!voices || voices.length === 0) {
      try {
        safeCallbacks.onError?.({
          reason: "no_voices",
          message: "No speech synthesis voices are available.",
        });
      } catch {
        // Ignore callback errors
      }
      return false;
    }

    cancelActiveSpeech({ notifyCancel: true });
    const myEpoch = speechEpoch;
    const defaultLang = hints && hints.lang ? String(hints.lang) : "hi-IN";
    const queue = {
      epoch: myEpoch,
      items,
      itemIdx: 0,
      chunkIdx: 0,
      defaultLang,
      hints: hints && typeof hints === "object" ? hints : {},
      callbacks: safeCallbacks,
      finished: false,
      activeUtterance: null,
      nudgeTimerId: null,
      stallTimerId: null,
    };
    activeQueue = queue;

    function playNext() {
      if (queue.finished || queue.epoch !== speechEpoch || activeQueue !== queue) {
        return false;
      }
      if (queue.itemIdx >= queue.items.length) {
        clearQueueTimers(queue);
        queue.finished = true;
        queue.activeUtterance = null;
        if (activeQueue === queue) {
          activeQueue = null;
        }
        if (queue.epoch === speechEpoch) {
          try {
            queue.callbacks.onComplete?.();
          } catch {
            // Ignore callback errors
          }
        }
        return true;
      }

      const item = queue.items[queue.itemIdx];
      if (queue.chunkIdx === 0) {
        if (queue.epoch === speechEpoch) {
          try {
            queue.callbacks.onSegmentStart?.(item.index);
          } catch {
            // Ignore callback errors
          }
        }
        if (queue.finished || queue.epoch !== speechEpoch || activeQueue !== queue) {
          return false;
        }
      }

      const chunkText = item.chunks[queue.chunkIdx];
      const utterance = new SpeechSynthesisUtterance(chunkText);
      const targetLang = item.lang || queue.defaultLang;
      utterance.lang = targetLang;
      if (typeof queue.hints.rate === "number" && Number.isFinite(queue.hints.rate)) {
        utterance.rate = queue.hints.rate;
      }
      if (typeof queue.hints.pitch === "number" && Number.isFinite(queue.hints.pitch)) {
        utterance.pitch = queue.hints.pitch;
      }
      const currentVoices = refreshVoices();
      const match = pickVoice(currentVoices, targetLang);
      if (match) {
        try {
          utterance.voice = match;
        } catch {
          // Ignore non-native SpeechSynthesisVoice objects
        }
      }

      queue.activeUtterance = utterance;
      clearQueueTimers(queue);

      const chunkTimeoutMs = Math.max(8000, [...chunkText].length * 180);
      const nudgeDelayMs = Math.floor(chunkTimeoutMs / 2);

      queue.nudgeTimerId = setTimeout(() => {
        queue.nudgeTimerId = null;
        if (queue.finished || queue.epoch !== speechEpoch || activeQueue !== queue) {
          return;
        }
        if (
          typeof window.speechSynthesis !== "undefined" &&
          typeof window.speechSynthesis.resume === "function"
        ) {
          try {
            window.speechSynthesis.resume();
          } catch {
            // Ignore speechSynthesis resume errors
          }
        }
      }, nudgeDelayMs);

      queue.stallTimerId = setTimeout(() => {
        clearQueueTimers(queue);
        if (queue.finished || queue.epoch !== speechEpoch || activeQueue !== queue) {
          return;
        }
        queue.finished = true;
        queue.activeUtterance = null;
        if (activeQueue === queue) {
          activeQueue = null;
        }
        if (
          typeof window.speechSynthesis !== "undefined" &&
          typeof window.speechSynthesis.cancel === "function"
        ) {
          try {
            window.speechSynthesis.cancel();
          } catch {
            // Ignore speechSynthesis cancel errors
          }
        }
        if (queue.epoch === speechEpoch) {
          try {
            queue.callbacks.onError?.({
              reason: "tts_stall",
              message: "Speech synthesis chunk stalled.",
            });
          } catch {
            // Ignore callback errors
          }
        }
      }, chunkTimeoutMs);

      utterance.onend = () => {
        clearQueueTimers(queue);
        if (queue.finished || queue.epoch !== speechEpoch || activeQueue !== queue) {
          return;
        }
        queue.activeUtterance = null;
        queue.chunkIdx += 1;
        if (queue.chunkIdx >= item.chunks.length) {
          queue.itemIdx += 1;
          queue.chunkIdx = 0;
        }
        playNext();
      };

      utterance.onerror = (evt) => {
        clearQueueTimers(queue);
        if (queue.finished || queue.epoch !== speechEpoch || activeQueue !== queue) {
          return;
        }
        queue.finished = true;
        queue.activeUtterance = null;
        if (activeQueue === queue) {
          activeQueue = null;
        }
        const errCode = evt && evt.error ? String(evt.error) : "";
        if (errCode === "canceled" || errCode === "interrupted") {
          if (queue.epoch === speechEpoch) {
            try {
              queue.callbacks.onCancel?.();
            } catch {
              // Ignore callback errors
            }
          }
        } else if (queue.epoch === speechEpoch) {
          try {
            queue.callbacks.onError?.(evt || { reason: "speech_synthesis_error" });
          } catch {
            // Ignore callback errors
          }
        }
      };

      try {
        window.speechSynthesis.speak(utterance);
        return true;
      } catch (err) {
        clearQueueTimers(queue);
        queue.finished = true;
        queue.activeUtterance = null;
        if (activeQueue === queue) {
          activeQueue = null;
        }
        if (queue.epoch === speechEpoch) {
          try {
            queue.callbacks.onError?.(err);
          } catch {
            // Ignore callback errors
          }
        }
        return false;
      }
    }

    return playNext();
  }

  function abortRecording() {
    recordingEpoch += 1;
    const rec = mediaRecorder;
    mediaRecorder = null;
    if (rec && rec.state !== "inactive") {
      try {
        rec.stop();
      } catch {
        // Ignore already-stopped recorder errors
      }
    }
    stopTracks();
    stopRecognition(true);
    chunks = [];
    activeMime = "";
    startedAt = 0;
    finalCaption = "";
    interimCaption = "";
  }

  function stopAllAudio() {
    abortRecording();
    cancelActiveSpeech({ notifyCancel: true });
  }

  return {
    isSupported,
    isRecording,
    isSpeechRecognitionSupported,
    startRecording,
    stopRecording,
    abortRecording,
    stopAllAudio,
    cancelActiveSpeech,
    primeSpeechSynthesis,
    speakText,
    speakQueue,
    hasVoicesReady,
    getVoices,
    onVoicesChanged,
  };
}
