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

export function createAudioController() {
  let mediaRecorder = null;
  let mediaStream = null;
  let chunks = [];
  let activeMime = "";
  let startedAt = 0;
  let recognition = null;
  let finalCaption = "";
  let interimCaption = "";

  const isSupported = Boolean(
    typeof MediaRecorder !== "undefined" &&
      navigator.mediaDevices &&
      typeof navigator.mediaDevices.getUserMedia === "function"
  );

  function stopTracks() {
    if (mediaStream) {
      for (const track of mediaStream.getTracks()) {
        track.stop();
      }
      mediaStream = null;
    }
  }

  function stopRecognition() {
    if (recognition) {
      try {
        recognition.stop();
      } catch {
        // Ignore already-stopped recognition errors
      }
      recognition = null;
    }
  }

  async function startRecording(options = {}) {
    if (!isSupported) {
      throw new Error("Microphone recording (MediaRecorder) is unavailable in this browser.");
    }
    if (mediaRecorder && mediaRecorder.state === "recording") {
      return { recording: true, mimeType: activeMime };
    }

    chunks = [];
    finalCaption = "";
    interimCaption = "";

    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    activeMime = pickMimeType();
    const recOptions = activeMime ? { mimeType: activeMime } : undefined;
    mediaRecorder = recOptions ? new MediaRecorder(mediaStream, recOptions) : new MediaRecorder(mediaStream);
    activeMime = mediaRecorder.mimeType || activeMime || "audio/webm";
    startedAt = Date.now();

    mediaRecorder.addEventListener("dataavailable", (evt) => {
      if (evt.data && evt.data.size > 0) {
        chunks.push(evt.data);
      }
    });

    // Request periodic chunks so even short recordings flush cleanly
    mediaRecorder.start(200);

    // Optional Web Speech live captioning (progressive enhancement)
    const SpeechRec = getSpeechRecognitionCtor();
    if (SpeechRec && options.enableSpeechCaption !== false) {
      try {
        recognition = new SpeechRec();
        recognition.lang = options.speechLang || "hi-IN";
        recognition.interimResults = true;
        recognition.continuous = true;
        recognition.onresult = (event) => {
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
      stopRecognition();
      return null;
    }

    const recorder = mediaRecorder;
    const mime = activeMime || recorder.mimeType || "audio/webm";

    const blob = await new Promise((resolve, reject) => {
      const handleStop = () => {
        recorder.removeEventListener("stop", handleStop);
        recorder.removeEventListener("error", handleError);
        const resultBlob = new Blob(chunks, { type: mime });
        resolve(resultBlob);
      };
      const handleError = (evt) => {
        recorder.removeEventListener("stop", handleStop);
        recorder.removeEventListener("error", handleError);
        reject(evt.error || new Error("Audio recording failed."));
      };
      recorder.addEventListener("stop", handleStop);
      recorder.addEventListener("error", handleError);
      try {
        recorder.stop();
      } catch (err) {
        reject(err);
      }
    });

    const durationMs = Math.max(1, Date.now() - startedAt);
    stopTracks();
    stopRecognition();
    mediaRecorder = null;

    const ext = extensionForMime(mime);
    const caption = [finalCaption, interimCaption].filter(Boolean).join(" ").trim();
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

  function speakText(text, hints = {}) {
    if (
      !text ||
      typeof window.speechSynthesis === "undefined" ||
      typeof window.SpeechSynthesisUtterance === "undefined"
    ) {
      return false;
    }
    const voices = refreshVoices();
    if (!voices || voices.length === 0) {
      return false;
    }
    try {
      window.speechSynthesis.cancel();
      const utterance = new SpeechSynthesisUtterance(String(text));
      const targetLang = hints && hints.lang ? String(hints.lang) : "hi-IN";
      utterance.lang = targetLang;
      if (hints && typeof hints.rate === "number") {
        utterance.rate = hints.rate;
      }
      if (hints && typeof hints.pitch === "number") {
        utterance.pitch = hints.pitch;
      }
      const match =
        voices.find((v) => v.lang === targetLang) ||
        voices.find((v) => v.lang && v.lang.startsWith(targetLang.split("-")[0]));
      if (match) {
        utterance.voice = match;
      }
      window.speechSynthesis.speak(utterance);
      return true;
    } catch {
      return false;
    }
  }

  // [A-TEAM-STUB:M4]
  function abortRecording() {
    stopTracks();
    stopRecognition();
  }

  // [A-TEAM-STUB:M4]
  function stopAllAudio() {
    abortRecording();
  }

  // [A-TEAM-STUB:M4]
  function speakQueue(_segments, _hints = {}, _callbacks = {}) {
    return false;
  }

  return {
    isSupported,
    isRecording,
    isSpeechRecognitionSupported,
    startRecording,
    stopRecording,
    abortRecording,
    stopAllAudio,
    speakText,
    speakQueue,
    hasVoicesReady,
    getVoices,
    onVoicesChanged,
  };
}
