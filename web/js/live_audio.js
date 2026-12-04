/**
 * Full-duplex live audio WebSocket client, double-talk VAD, and PCM16 player (M4-web-audio-core).
 */

import { buildLiveWsUrl } from "./api.js";
import { getSpeechLangForMode, normalizeConversationLang } from "./ui_labels.js";

const TARGET_INPUT_RATE = 16000;
const OUTPUT_SAMPLE_RATE = 24000;
const FRAME_SAMPLES = 320; // 20ms at 16kHz
const MAX_CANCELLED_IDS = 128;

function decodeBase64ToBytes(base64Str) {
  if (!base64Str) {
    return new Uint8Array(0);
  }
  const binary = atob(String(base64Str));
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function getAudioContextCtor() {
  return window.AudioContext || window.webkitAudioContext || null;
}

export class PcmPlayer {
  constructor(audioContext, options = {}) {
    this._ctx = audioContext;
    this._defaultSampleRate = options.sampleRate || OUTPUT_SAMPLE_RATE;
    this._prebufferMs = options.prebufferMs ?? 40;
    this._fadeMs = options.fadeMs ?? 12;
    this._onStart = typeof options.onStart === "function" ? options.onStart : null;
    this._onDrain = typeof options.onDrain === "function" ? options.onDrain : null;

    this._sources = new Set();
    this._fadingSources = new Set();
    this._fadingGains = new Set();
    this._pendingChunks = [];
    this._pendingSamples = 0;
    this._pendingSampleRate = this._defaultSampleRate;
    this._prebufferTimer = null;
    this._fadeTimers = new Set();

    this._carryByte = null;
    this._activeResponseId = null;
    this._cancelledResponseIds = new Set();
    this._cancelledOrder = [];
    this._nextStartTime = 0;
    this._startedBurst = false;

    this._gainNode = this._createGainNode();
  }

  _createGainNode() {
    if (!this._ctx || this._ctx.state === "closed") {
      return null;
    }
    const gain = this._ctx.createGain();
    gain.gain.value = 1.0;
    gain.connect(this._ctx.destination);
    return gain;
  }

  _recordCancelled(responseId) {
    if (!responseId || this._cancelledResponseIds.has(responseId)) {
      return;
    }
    this._cancelledResponseIds.add(responseId);
    this._cancelledOrder.push(responseId);
    while (this._cancelledOrder.length > MAX_CANCELLED_IDS) {
      const oldest = this._cancelledOrder.shift();
      this._cancelledResponseIds.delete(oldest);
    }
  }

  get activeSources() {
    return this._sources.size + this._fadingSources.size;
  }

  get isActivelyPlaying() {
    return this._sources.size > 0;
  }

  get activeResponseId() {
    return this._activeResponseId;
  }

  isResponseCancelled(responseId) {
    return Boolean(responseId && this._cancelledResponseIds.has(responseId));
  }

  cancelResponse(responseId) {
    if (responseId) {
      this._recordCancelled(responseId);
    }
    if (!responseId || responseId === this._activeResponseId) {
      this.flush();
    }
  }

  enqueueBase64(base64Str, responseId = null, sampleRate = this._defaultSampleRate) {
    const bytes = decodeBase64ToBytes(base64Str);
    return this.enqueueBytes(bytes, responseId, sampleRate);
  }

  enqueueBytes(bytesInput, responseId = null, sampleRate = this._defaultSampleRate) {
    if (!this._ctx || this._ctx.state === "closed") {
      return { enqueued: false, dropped: true, reason: "audio_context_closed" };
    }
    const rid = responseId || "__default__";
    if (this._cancelledResponseIds.has(rid)) {
      return { enqueued: false, dropped: true, reason: "cancelled_response_id" };
    }

    if (this._activeResponseId !== null && rid !== this._activeResponseId) {
      if (this._pendingChunks.length > 0) {
        this._schedulePending();
      }
      this._recordCancelled(this._activeResponseId);
      this._carryByte = null;
      this._activeResponseId = rid;
      this._startedBurst = false;
    } else if (this._activeResponseId === null) {
      this._carryByte = null;
      this._activeResponseId = rid;
      this._startedBurst = false;
    }

    const incoming =
      bytesInput instanceof Uint8Array ? bytesInput : new Uint8Array(bytesInput || 0);
    if (incoming.length === 0) {
      return { enqueued: true, samples: 0 };
    }

    let combined;
    if (this._carryByte !== null) {
      combined = new Uint8Array(1 + incoming.length);
      combined[0] = this._carryByte;
      combined.set(incoming, 1);
      this._carryByte = null;
    } else {
      combined = incoming;
    }

    let evenBytes;
    if (combined.length % 2 === 1) {
      this._carryByte = combined[combined.length - 1];
      evenBytes = combined.subarray(0, combined.length - 1);
    } else {
      evenBytes = combined;
    }

    if (evenBytes.length === 0) {
      return { enqueued: true, samples: 0, carried: true };
    }

    const sampleCount = evenBytes.length >> 1;
    const floatSamples = new Float32Array(sampleCount);
    const view = new DataView(evenBytes.buffer, evenBytes.byteOffset, evenBytes.byteLength);
    for (let i = 0; i < sampleCount; i += 1) {
      floatSamples[i] = view.getInt16(i * 2, true) / 32768.0;
    }

    if (this._ctx.state === "suspended" && typeof this._ctx.resume === "function") {
      void this._ctx.resume().catch(() => {});
    }

    const targetRate = Number(sampleRate) > 0 ? Number(sampleRate) : this._defaultSampleRate;
    if (this._pendingChunks.length > 0 && targetRate !== this._pendingSampleRate) {
      this._schedulePending();
    }
    this._pendingSampleRate = targetRate;
    this._pendingChunks.push(floatSamples);
    this._pendingSamples += sampleCount;

    const prebufferSamples = Math.max(
      1,
      Math.round((targetRate * this._prebufferMs) / 1000)
    );
    if (this._startedBurst || this._pendingSamples >= prebufferSamples) {
      this._schedulePending();
    } else if (this._prebufferTimer === null) {
      this._prebufferTimer = setTimeout(() => {
        this._prebufferTimer = null;
        this._schedulePending();
      }, this._prebufferMs + 5);
    }

    return { enqueued: true, samples: sampleCount };
  }

  _clearPrebufferTimer() {
    if (this._prebufferTimer !== null) {
      clearTimeout(this._prebufferTimer);
      this._prebufferTimer = null;
    }
  }

  _schedulePending() {
    this._clearPrebufferTimer();
    if (
      this._pendingChunks.length === 0 ||
      !this._ctx ||
      this._ctx.state === "closed"
    ) {
      return;
    }
    if (!this._gainNode) {
      this._gainNode = this._createGainNode();
    }
    if (!this._gainNode) {
      return;
    }

    const totalLen = this._pendingSamples;
    const rate = this._pendingSampleRate || this._defaultSampleRate;
    const chunks = this._pendingChunks;
    this._pendingChunks = [];
    this._pendingSamples = 0;

    const buffer = this._ctx.createBuffer(1, totalLen, rate);
    const channel = buffer.getChannelData(0);
    let offset = 0;
    for (const chunk of chunks) {
      channel.set(chunk, offset);
      offset += chunk.length;
    }

    const wasEmpty = this._sources.size === 0;
    const source = this._ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(this._gainNode);
    this._sources.add(source);

    const now = this._ctx.currentTime;
    const startTime = Math.max(this._nextStartTime, now + 0.008);
    this._nextStartTime = startTime + buffer.duration;
    this._startedBurst = true;

    source.onended = () => {
      this._sources.delete(source);
      try {
        source.disconnect();
      } catch {
        // Ignore disconnect errors on ended source
      }
      if (this._sources.size === 0 && this._pendingChunks.length === 0) {
        this._startedBurst = false;
        if (this._onDrain) {
          this._onDrain();
        }
      }
    };

    try {
      source.start(startTime);
    } catch {
      this._sources.delete(source);
      return;
    }

    if (wasEmpty && this._onStart) {
      this._onStart();
    }
  }

  markDone(responseId = null) {
    if (responseId && this._cancelledResponseIds.has(responseId)) {
      return;
    }
    this._carryByte = null;
    if (this._pendingChunks.length > 0) {
      this._schedulePending();
    } else if (this._sources.size === 0 && this._onDrain) {
      this._startedBurst = false;
      this._onDrain();
    }
  }

  resetSessionState() {
    this.flush({ immediate: true });
    this._cancelledResponseIds.clear();
    this._cancelledOrder.length = 0;
    this._activeResponseId = null;
    this._carryByte = null;
  }

  flush({ immediate = false } = {}) {
    this._clearPrebufferTimer();
    this._pendingChunks = [];
    this._pendingSamples = 0;
    this._startedBurst = false;
    this._nextStartTime = 0;
    this._carryByte = null;

    if (this._activeResponseId) {
      this._recordCancelled(this._activeResponseId);
      this._activeResponseId = null;
    }

    const active = Array.from(this._sources);
    this._sources.clear();

    if (immediate || !this._ctx || this._ctx.state !== "running") {
      for (const timerId of this._fadeTimers) {
        clearTimeout(timerId);
      }
      this._fadeTimers.clear();
      for (const src of active) {
        src.onended = null;
        try {
          src.stop(0);
          src.disconnect();
        } catch {
          // Ignore stop/disconnect errors
        }
      }
      for (const src of this._fadingSources) {
        src.onended = null;
        try {
          src.stop(0);
          src.disconnect();
        } catch {
          // Ignore stop/disconnect errors
        }
      }
      this._fadingSources.clear();
      for (const gain of this._fadingGains) {
        try {
          gain.disconnect();
        } catch {
          // Ignore disconnect errors
        }
      }
      this._fadingGains.clear();
      if (this._gainNode && this._ctx && this._ctx.state !== "closed") {
        const now = this._ctx.currentTime;
        try {
          this._gainNode.gain.cancelScheduledValues(now);
          this._gainNode.gain.setValueAtTime(1.0, now);
        } catch {
          // Ignore automation errors
        }
      }
      if (this._onDrain) {
        this._onDrain();
      }
      return;
    }

    const fadingGain = this._gainNode;
    this._gainNode = this._createGainNode();

    if (active.length === 0) {
      if (fadingGain) {
        try {
          fadingGain.disconnect();
        } catch {
          // Ignore disconnect errors
        }
      }
      if (this._onDrain) {
        this._onDrain();
      }
      return;
    }

    const now = this._ctx.currentTime;
    const fadeSec = this._fadeMs / 1000;
    if (fadingGain) {
      this._fadingGains.add(fadingGain);
      try {
        fadingGain.gain.cancelScheduledValues(now);
        fadingGain.gain.setValueAtTime(fadingGain.gain.value, now);
        fadingGain.gain.linearRampToValueAtTime(0.0, now + fadeSec);
      } catch {
        // Ignore automation errors
      }
    }

    const cleanupFading = () => {
      for (const src of active) {
        this._fadingSources.delete(src);
        src.onended = null;
        try {
          src.stop(0);
          src.disconnect();
        } catch {
          // Ignore already-stopped source
        }
      }
      if (fadingGain) {
        this._fadingGains.delete(fadingGain);
        try {
          fadingGain.disconnect();
        } catch {
          // Ignore disconnect errors
        }
      }
      if (
        this._sources.size === 0 &&
        this._fadingSources.size === 0 &&
        this._onDrain
      ) {
        this._onDrain();
      }
    };

    for (const src of active) {
      this._fadingSources.add(src);
      src.onended = () => {
        this._fadingSources.delete(src);
        try {
          src.disconnect();
        } catch {
          // Ignore disconnect errors
        }
        if (this._fadingSources.size === 0) {
          if (fadingGain) {
            this._fadingGains.delete(fadingGain);
            try {
              fadingGain.disconnect();
            } catch {
              // Ignore disconnect errors
            }
          }
          if (this._sources.size === 0 && this._onDrain) {
            this._onDrain();
          }
        }
      };
      try {
        src.stop(now + fadeSec);
      } catch {
        this._fadingSources.delete(src);
      }
    }

    const timerId = setTimeout(() => {
      this._fadeTimers.delete(timerId);
      cleanupFading();
    }, this._fadeMs + 15);
    this._fadeTimers.add(timerId);
  }
}

export function createLiveSessionClient(options = {}) {
  const audioController = options.audioController || null;
  const workletUrl = options.workletUrl || "/static/js/pcm-worklet.js";

  const vadConfig = {
    bargeInHoldMs: options.vad?.bargeInHoldMs ?? 160,
    postPlaybackHangoverMs: options.vad?.postPlaybackHangoverMs ?? 250,
    quietOnsetMs: options.vad?.quietOnsetMs ?? 120,
    utteranceMinMs: options.vad?.utteranceMinMs ?? 320,
    silenceCommitMs: options.vad?.silenceCommitMs ?? 420,
    maxUtteranceMs: options.vad?.maxUtteranceMs ?? 20000,
    minQuietThreshold: options.vad?.minQuietThreshold ?? 0.025,
    minDoubleTalkThreshold: options.vad?.minDoubleTalkThreshold ?? 0.1,
  };

  let audioCtx = null;
  let pcmPlayer = null;
  let micStream = null;
  let sourceNode = null;
  let workletNode = null;
  let scriptNode = null;
  let sinkGain = null;
  let ws = null;
  let recognition = null;
  let connectTimeoutId = null;
  let pendingConnectFinish = null;

  let connectionEpoch = 0;
  let clientState = "idle";
  let currentProfileId = null;
  let currentSessionId = null;
  let currentServerResponseId = null;
  let serverSpeaking = false;
  let openingExpectsPlayback = false;
  let ttsPlaybackActive = false;
  let ttsEpoch = 0;
  let ttsStallTimerId = null;
  let voicesUnsub = null;
  let lastSentHasTtsVoices = false;
  let isMuted = false;
  let micAvailable = false;
  let bargeInCount = 0;
  let activeLanguageMode = options.languageMode
    ? normalizeConversationLang(options.languageMode)
    : null;
  let explicitLanguageMode = activeLanguageMode;

  let noiseFloor = 0.008;
  let lastRms = 0;
  let lastPlaybackActiveAt = 0;
  let bargeInHoldAccumMs = 0;
  let quietOnsetAccumMs = 0;
  let activeSpeechMs = 0;
  let silenceAfterSpeechMs = 0;
  let inUserSpeech = false;
  let preRoll = [];

  const cancelledResponseIds = new Set();
  const cancelledOrder = [];

  function recordCancelledResponse(responseId) {
    if (!responseId || cancelledResponseIds.has(responseId)) {
      return;
    }
    cancelledResponseIds.add(responseId);
    cancelledOrder.push(responseId);
    while (cancelledOrder.length > MAX_CANCELLED_IDS) {
      const oldest = cancelledOrder.shift();
      cancelledResponseIds.delete(oldest);
    }
    if (pcmPlayer) {
      pcmPlayer.cancelResponse(responseId);
    }
  }

  function hasVoicesReady() {
    if (audioController && typeof audioController.hasVoicesReady === "function") {
      return audioController.hasVoicesReady();
    }
    if (
      typeof window.speechSynthesis !== "undefined" &&
      typeof window.speechSynthesis.getVoices === "function"
    ) {
      try {
        return (window.speechSynthesis.getVoices() || []).length > 0;
      } catch {
        return false;
      }
    }
    return false;
  }

  function clearTtsStallTimer() {
    if (ttsStallTimerId !== null) {
      clearTimeout(ttsStallTimerId);
      ttsStallTimerId = null;
    }
  }

  function cleanupVoicesListener() {
    if (typeof voicesUnsub === "function") {
      const unsub = voicesUnsub;
      voicesUnsub = null;
      try {
        unsub();
      } catch {
        // Ignore unsubscribe errors
      }
    }
  }

  function cancelSpeechSynthesis() {
    ttsEpoch += 1;
    clearTtsStallTimer();
    ttsPlaybackActive = false;
    lastPlaybackActiveAt = performance.now();
    if (audioController && typeof audioController.cancelActiveSpeech === "function") {
      try {
        audioController.cancelActiveSpeech({ notifyCancel: true });
      } catch {
        // Ignore TTS cancel errors
      }
      return;
    }
    if (
      typeof window.speechSynthesis !== "undefined" &&
      typeof window.speechSynthesis.cancel === "function"
    ) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        // Ignore TTS cancel errors
      }
    }
  }

  function resolveSpeechLang() {
    if (explicitLanguageMode) {
      return getSpeechLangForMode(explicitLanguageMode);
    }
    try {
      if (typeof options.getSpeechLang === "function") {
        const dynamicLang = options.getSpeechLang();
        if (dynamicLang) {
          return String(dynamicLang);
        }
      }
    } catch {
      // Fall back to static speechLang if dynamic getter fails
    }
    if (options.speechLang) {
      return String(options.speechLang);
    }
    return getSpeechLangForMode(activeLanguageMode || "hinglish");
  }

  function finishTtsPlayback(myTtsEpoch, myConnEpoch) {
    if (myTtsEpoch !== ttsEpoch || myConnEpoch !== connectionEpoch) {
      return;
    }
    clearTtsStallTimer();
    ttsPlaybackActive = false;
    lastPlaybackActiveAt = performance.now();
    if (
      !serverSpeaking &&
      !(pcmPlayer && pcmPlayer.isActivelyPlaying) &&
      clientState !== "paused" &&
      clientState !== "idle" &&
      clientState !== "user_speaking" &&
      clientState !== "listening"
    ) {
      clientState = "listening";
      options.onStateChange?.({ type: "live.state", state: "listening" });
    }
  }

  function splitFallbackTtsChunks(text, maxChars = 160) {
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
          const cps = [...sentence];
          for (let i = 0; i < cps.length; i += maxChars) {
            const part = cps.slice(i, i + maxChars).join("").trim();
            if (part) {
              chunks.push(part);
            }
          }
        }
      }
    }
    if (current) {
      chunks.push(current);
    }
    return chunks;
  }

  function speakFallbackText(text, hints = {}) {
    if (!text || !hasVoicesReady()) {
      ttsEpoch += 1;
      clearTtsStallTimer();
      ttsPlaybackActive = false;
      return false;
    }
    const strText = String(text);
    const targetLang = (hints && hints.lang ? String(hints.lang) : null) || resolveSpeechLang();

    cancelSpeechSynthesis();
    ttsEpoch += 1;
    const myTtsEpoch = ttsEpoch;
    const myConnEpoch = connectionEpoch;
    ttsPlaybackActive = true;
    lastPlaybackActiveAt = performance.now();

    const outerTimeoutMs = Math.max(15000, [...strText].length * 220);
    ttsStallTimerId = setTimeout(() => {
      if (myTtsEpoch !== ttsEpoch || myConnEpoch !== connectionEpoch) {
        return;
      }
      ttsStallTimerId = null;
      if (audioController && typeof audioController.cancelActiveSpeech === "function") {
        try {
          audioController.cancelActiveSpeech({ notifyCancel: false });
        } catch {
          // Ignore cancel errors
        }
      } else if (
        typeof window.speechSynthesis !== "undefined" &&
        typeof window.speechSynthesis.cancel === "function"
      ) {
        try {
          window.speechSynthesis.cancel();
        } catch {
          // Ignore cancel errors
        }
      }
      finishTtsPlayback(myTtsEpoch, myConnEpoch);
    }, outerTimeoutMs);

    if (audioController && typeof audioController.speakQueue === "function") {
      const started = audioController.speakQueue(
        [{ text: strText, lang: targetLang }],
        { ...hints, lang: targetLang },
        {
          onComplete: () => finishTtsPlayback(myTtsEpoch, myConnEpoch),
          onError: () => finishTtsPlayback(myTtsEpoch, myConnEpoch),
          onCancel: () => finishTtsPlayback(myTtsEpoch, myConnEpoch),
        }
      );
      if (!started) {
        if (myTtsEpoch === ttsEpoch) {
          clearTtsStallTimer();
          ttsPlaybackActive = false;
        }
        return false;
      }
      return true;
    }

    if (
      typeof window.speechSynthesis === "undefined" ||
      typeof window.speechSynthesis.speak !== "function" ||
      typeof window.SpeechSynthesisUtterance === "undefined"
    ) {
      clearTtsStallTimer();
      ttsPlaybackActive = false;
      return false;
    }

    const chunks = splitFallbackTtsChunks(strText);
    if (chunks.length === 0) {
      clearTtsStallTimer();
      ttsPlaybackActive = false;
      return false;
    }

    let chunkIdx = 0;
    const speakNextFallbackChunk = () => {
      if (myTtsEpoch !== ttsEpoch || myConnEpoch !== connectionEpoch) {
        return false;
      }
      if (chunkIdx >= chunks.length) {
        finishTtsPlayback(myTtsEpoch, myConnEpoch);
        return true;
      }
      const utterance = new SpeechSynthesisUtterance(chunks[chunkIdx]);
      utterance.lang = targetLang;
      if (hints && typeof hints.rate === "number" && Number.isFinite(hints.rate)) {
        utterance.rate = hints.rate;
      }
      if (hints && typeof hints.pitch === "number" && Number.isFinite(hints.pitch)) {
        utterance.pitch = hints.pitch;
      }
      utterance.onend = () => {
        if (myTtsEpoch !== ttsEpoch || myConnEpoch !== connectionEpoch) {
          return;
        }
        chunkIdx += 1;
        speakNextFallbackChunk();
      };
      utterance.onerror = () => {
        finishTtsPlayback(myTtsEpoch, myConnEpoch);
      };
      try {
        window.speechSynthesis.speak(utterance);
        return true;
      } catch {
        clearTtsStallTimer();
        ttsPlaybackActive = false;
        return false;
      }
    };

    const started = speakNextFallbackChunk();
    if (!started && myTtsEpoch === ttsEpoch) {
      clearTtsStallTimer();
      ttsPlaybackActive = false;
    }
    return started;
  }

  function resetVadCounters() {
    bargeInHoldAccumMs = 0;
    quietOnsetAccumMs = 0;
    activeSpeechMs = 0;
    silenceAfterSpeechMs = 0;
    inUserSpeech = false;
    preRoll = [];
  }

  function ensureAudioContext() {
    if (audioCtx && audioCtx.state !== "closed") {
      return audioCtx;
    }
    const Ctor = getAudioContextCtor();
    if (!Ctor) {
      return null;
    }
    audioCtx = new Ctor();
    audioCtx.addEventListener("statechange", () => {
      if (!audioCtx) {
        return;
      }
      if (audioCtx.state === "running") {
        options.onAudioUnlocked?.({ state: audioCtx.state, unlocked: true });
      } else if (audioCtx.state === "suspended") {
        options.onAudioBlocked?.({
          state: audioCtx.state,
          reason: "autoplay_suspended",
        });
      }
    });
    return audioCtx;
  }

  function ensurePcmPlayer() {
    const ctx = ensureAudioContext();
    if (!ctx) {
      return null;
    }
    if (!pcmPlayer || pcmPlayer._ctx !== ctx) {
      pcmPlayer = new PcmPlayer(ctx, {
        sampleRate: OUTPUT_SAMPLE_RATE,
        prebufferMs: options.prebufferMs ?? 40,
        fadeMs: options.fadeMs ?? 12,
        onStart: () => {
          lastPlaybackActiveAt = performance.now();
        },
        onDrain: () => {
          serverSpeaking = false;
          lastPlaybackActiveAt = performance.now();
        },
      });
    }
    return pcmPlayer;
  }

  function unlockAudio() {
    audioController?.primeSpeechSynthesis?.();
    const ctx = ensureAudioContext();
    if (!ctx) {
      return { state: "unavailable", unlocked: false };
    }
    if (ctx.state === "suspended" && typeof ctx.resume === "function") {
      void ctx.resume().catch(() => {
        options.onAudioBlocked?.({
          state: ctx.state,
          reason: "autoplay_suspended",
        });
      });
    }
    ensurePcmPlayer();
    const unlocked = ctx.state === "running";
    if (unlocked) {
      options.onAudioUnlocked?.({ state: ctx.state, unlocked: true });
    } else {
      options.onAudioBlocked?.({
        state: ctx.state,
        reason: "autoplay_suspended",
      });
    }
    return { state: ctx.state, unlocked };
  }

  function sendJson(frame) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    ws.send(JSON.stringify(frame));
    return true;
  }

  function sendBinary(buffer) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    ws.send(buffer);
    return true;
  }

  function interrupt(reason = "manual") {
    const activeRid =
      currentServerResponseId || (pcmPlayer ? pcmPlayer.activeResponseId : null);
    if (activeRid) {
      recordCancelledResponse(activeRid);
    }
    if (pcmPlayer) {
      pcmPlayer.flush();
    }
    cancelSpeechSynthesis();
    serverSpeaking = false;
    currentServerResponseId = null;
    bargeInCount += 1;

    const payload = {
      type: "barge_in",
      reason: String(reason || "manual"),
    };
    if (activeRid) {
      payload.response_id = activeRid;
    }
    sendJson(payload);
    if (clientState === "assistant_speaking" || clientState === "greeting_and_chatting") {
      clientState = "listening";
      options.onStateChange?.({ type: "live.state", state: "listening" });
    }
  }

  function commitInput(transcriptHint = null, languageModeOverride = null) {
    const payload = { type: "input.commit" };
    if (transcriptHint !== null && transcriptHint !== undefined) {
      payload.transcript_hint = String(transcriptHint);
    }
    const effectiveMode = languageModeOverride
      ? normalizeConversationLang(languageModeOverride)
      : explicitLanguageMode || activeLanguageMode;
    if (effectiveMode) {
      payload.language_mode = effectiveMode;
    }
    return sendJson(payload);
  }

  function sendText(text, languageMode = null) {
    const trimmed = String(text || "").trim();
    if (!trimmed) {
      return false;
    }
    const ttsSpeaking =
      ttsPlaybackActive ||
      (typeof window.speechSynthesis !== "undefined" &&
        Boolean(window.speechSynthesis.speaking));
    if (
      serverSpeaking ||
      ttsSpeaking ||
      (pcmPlayer && pcmPlayer.isActivelyPlaying)
    ) {
      interrupt("text_input");
    }
    const payload = { type: "text.input", text: trimmed };
    if (languageMode) {
      payload.language_mode = languageMode;
    }
    return sendJson(payload);
  }

  function handleMicFrame(pcm16Buffer, rms) {
    lastRms = rms;
    options.onVadLevel?.({
      rms,
      noiseFloor,
      state: clientState,
      muted: isMuted,
    });

    if (
      isMuted ||
      clientState === "paused" ||
      clientState === "idle" ||
      !ws ||
      ws.readyState !== WebSocket.OPEN
    ) {
      resetVadCounters();
      return;
    }

    const sampleCount = pcm16Buffer ? pcm16Buffer.byteLength >> 1 : FRAME_SAMPLES;
    const frameMs =
      sampleCount > 0 ? (sampleCount / TARGET_INPUT_RATE) * 1000 : 20;
    const nowMs = performance.now();

    const ttsSpeaking =
      ttsPlaybackActive ||
      (typeof window.speechSynthesis !== "undefined" &&
        Boolean(window.speechSynthesis.speaking));
    const playerPlaying = Boolean(pcmPlayer && pcmPlayer.isActivelyPlaying);
    const isPlaying = playerPlaying || ttsSpeaking || serverSpeaking;

    if (isPlaying) {
      lastPlaybackActiveAt = nowMs;
    }
    const inHangover =
      !isPlaying &&
      lastPlaybackActiveAt > 0 &&
      nowMs - lastPlaybackActiveAt < vadConfig.postPlaybackHangoverMs;
    const doubleTalkActive = !inUserSpeech && (isPlaying || inHangover);

    if (!inUserSpeech && !isPlaying && rms < Math.max(0.05, noiseFloor * 2.0)) {
      noiseFloor = Math.min(
        0.06,
        Math.max(0.002, noiseFloor * 0.95 + rms * 0.05)
      );
    }

    const quietThresh = Math.min(
      0.09,
      Math.max(vadConfig.minQuietThreshold, noiseFloor * 2.5)
    );
    const doubleTalkThresh = Math.min(
      0.2,
      Math.max(vadConfig.minDoubleTalkThreshold, noiseFloor * 3.5)
    );

    if (doubleTalkActive) {
      preRoll.push(pcm16Buffer);
      if (preRoll.length > 10) {
        preRoll.shift();
      }
      if (rms >= doubleTalkThresh) {
        bargeInHoldAccumMs += frameMs;
        if (isPlaying && bargeInHoldAccumMs >= vadConfig.bargeInHoldMs) {
          interrupt("vad_double_talk");
          inUserSpeech = true;
          activeSpeechMs = bargeInHoldAccumMs;
          silenceAfterSpeechMs = 0;
          bargeInHoldAccumMs = 0;
          for (const frame of preRoll) {
            sendBinary(frame);
          }
          preRoll = [];
          clientState = "user_speaking";
          options.onStateChange?.({ type: "live.state", state: "user_speaking" });
        } else if (
          !isPlaying &&
          inHangover &&
          bargeInHoldAccumMs >= vadConfig.quietOnsetMs
        ) {
          inUserSpeech = true;
          activeSpeechMs = bargeInHoldAccumMs;
          silenceAfterSpeechMs = 0;
          bargeInHoldAccumMs = 0;
          for (const frame of preRoll) {
            sendBinary(frame);
          }
          preRoll = [];
          clientState = "user_speaking";
          options.onStateChange?.({ type: "live.state", state: "user_speaking" });
        }
      } else {
        bargeInHoldAccumMs = 0;
      }
      return;
    }

    bargeInHoldAccumMs = 0;

    if (!inUserSpeech) {
      preRoll.push(pcm16Buffer);
      if (preRoll.length > 8) {
        preRoll.shift();
      }
      if (rms >= quietThresh) {
        quietOnsetAccumMs += frameMs;
        if (quietOnsetAccumMs >= vadConfig.quietOnsetMs) {
          inUserSpeech = true;
          activeSpeechMs = quietOnsetAccumMs;
          silenceAfterSpeechMs = 0;
          quietOnsetAccumMs = 0;
          for (const frame of preRoll) {
            sendBinary(frame);
          }
          preRoll = [];
          clientState = "user_speaking";
          options.onStateChange?.({ type: "live.state", state: "user_speaking" });
        }
      } else {
        quietOnsetAccumMs = 0;
      }
      return;
    }

    sendBinary(pcm16Buffer);
    if (rms >= quietThresh) {
      activeSpeechMs += frameMs;
      silenceAfterSpeechMs = 0;
    } else {
      silenceAfterSpeechMs += frameMs;
    }

    if (
      silenceAfterSpeechMs >= vadConfig.silenceCommitMs ||
      activeSpeechMs >= vadConfig.maxUtteranceMs
    ) {
      const shouldCommit = activeSpeechMs >= vadConfig.utteranceMinMs;
      inUserSpeech = false;
      activeSpeechMs = 0;
      silenceAfterSpeechMs = 0;
      clientState = "listening";
      options.onStateChange?.({ type: "live.state", state: "listening" });
      if (shouldCommit) {
        commitInput();
      }
    }
  }

  function teardownCaptureNodes() {
    if (recognition) {
      try {
        recognition.stop();
      } catch {
        // Ignore stop errors
      }
      recognition = null;
    }
    if (workletNode) {
      try {
        workletNode.port.postMessage("stop");
      } catch {
        // Ignore port stop errors
      }
      workletNode.port.onmessage = null;
      try {
        workletNode.disconnect();
      } catch {
        // Ignore disconnect errors
      }
      workletNode = null;
    }
    if (scriptNode) {
      scriptNode.onaudioprocess = null;
      try {
        scriptNode.disconnect();
      } catch {
        // Ignore disconnect errors
      }
      scriptNode = null;
    }
    if (sourceNode) {
      try {
        sourceNode.disconnect();
      } catch {
        // Ignore disconnect errors
      }
      sourceNode = null;
    }
    if (sinkGain) {
      try {
        sinkGain.disconnect();
      } catch {
        // Ignore disconnect errors
      }
      sinkGain = null;
    }
    if (micStream) {
      for (const track of micStream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore track stop errors
        }
      }
      micStream = null;
    }
    micAvailable = false;
  }

  function setupScriptProcessorFallback(ctx, srcNode, silentGain) {
    const proc = ctx.createScriptProcessor(1024, 1, 1);
    let phase = 0;
    let prevSample = 0;
    const frameSamples = new Int16Array(FRAME_SAMPLES);
    let offset = 0;
    let sumSquares = 0;

    proc.onaudioprocess = (evt) => {
      const channel = evt.inputBuffer.getChannelData(0);
      const inRate = ctx.sampleRate || TARGET_INPUT_RATE;
      const step = inRate / TARGET_INPUT_RATE;
      const len = channel.length;

      while (phase <= len - 1) {
        const idx = Math.floor(phase);
        const frac = phase - idx;
        let s0;
        let s1;
        if (idx < 0) {
          s0 = prevSample;
          s1 = channel[0];
        } else if (idx >= len - 1) {
          s0 = channel[len - 1];
          s1 = channel[len - 1];
        } else {
          s0 = channel[idx];
          s1 = channel[idx + 1];
        }
        const val = s0 + frac * (s1 - s0);
        const clamped = val < -1 ? -1 : val > 1 ? 1 : val;
        sumSquares += clamped * clamped;
        frameSamples[offset] =
          clamped < 0
            ? Math.max(-32768, Math.round(clamped * 32768))
            : Math.min(32767, Math.round(clamped * 32767));
        offset += 1;
        if (offset >= FRAME_SAMPLES) {
          const rms = Math.sqrt(sumSquares / FRAME_SAMPLES);
          const buf = new ArrayBuffer(FRAME_SAMPLES * 2);
          const view = new DataView(buf);
          for (let i = 0; i < FRAME_SAMPLES; i += 1) {
            view.setInt16(i * 2, frameSamples[i], true);
          }
          offset = 0;
          sumSquares = 0;
          handleMicFrame(buf, rms);
        }
        phase += step;
      }
      prevSample = channel[len - 1];
      phase -= len;
    };

    srcNode.connect(proc);
    proc.connect(silentGain);
    scriptNode = proc;
  }

  function stopLocalStream(stream) {
    if (!stream) {
      return;
    }
    for (const track of stream.getTracks()) {
      try {
        track.stop();
      } catch {
        // Ignore track stop errors
      }
    }
  }

  async function setupAudioCapture(stream, myEpoch) {
    const ctx = ensureAudioContext();
    if (!ctx) {
      return { ok: false, usedWorklet: false };
    }
    if (ctx.state === "suspended" && typeof ctx.resume === "function") {
      void ctx.resume().catch(() => {});
    }

    let workletModuleLoaded = false;
    if (ctx.audioWorklet && typeof ctx.audioWorklet.addModule === "function") {
      try {
        await ctx.audioWorklet.addModule(workletUrl);
        workletModuleLoaded = true;
      } catch {
        workletModuleLoaded = false;
      }
      if (myEpoch !== connectionEpoch) {
        stopLocalStream(stream);
        return { ok: false, usedWorklet: false, superseded: true };
      }
    }

    const src = ctx.createMediaStreamSource(stream);
    const silent = ctx.createGain();
    silent.gain.value = 0.0;
    silent.connect(ctx.destination);

    let usedWorklet = false;
    if (workletModuleLoaded) {
      try {
        const node = new AudioWorkletNode(ctx, "biographer-pcm-processor", {
          numberOfInputs: 1,
          numberOfOutputs: 1,
          channelCount: 1,
        });
        node.port.onmessage = (evt) => {
          if (myEpoch !== connectionEpoch) {
            return;
          }
          const payload = evt && evt.data;
          if (payload && payload.pcm16) {
            handleMicFrame(payload.pcm16, Number(payload.rms || 0));
          }
        };
        src.connect(node);
        node.connect(silent);
        workletNode = node;
        usedWorklet = true;
      } catch {
        setupScriptProcessorFallback(ctx, src, silent);
      }
    } else {
      setupScriptProcessorFallback(ctx, src, silent);
    }

    sourceNode = src;
    sinkGain = silent;
    micStream = stream;
    micAvailable = true;

    startSpeechRecognition(myEpoch);

    return { ok: true, usedWorklet };
  }

  function stopSpeechRecognition() {
    if (!recognition) {
      return;
    }
    const prev = recognition;
    recognition = null;
    prev.onresult = null;
    prev.onerror = null;
    try {
      prev.stop();
    } catch {
      try {
        prev.abort();
      } catch {
        // Ignore stop errors
      }
    }
  }

  function startSpeechRecognition(myEpoch) {
    stopSpeechRecognition();
    if (options.enableSpeechCaption !== true) {
      return null;
    }
    const SpeechRec =
      window.SpeechRecognition || window.webkitSpeechRecognition || null;
    if (!SpeechRec) {
      return null;
    }
    try {
      const speechLang = resolveSpeechLang();
      const rec = new SpeechRec();
      rec.lang = speechLang;
      rec.interimResults = true;
      rec.continuous = true;
      rec.onresult = (evt) => {
        if (myEpoch !== connectionEpoch || recognition !== rec) {
          return;
        }
        const last = evt.results[evt.results.length - 1];
        const transcript = last && last[0] ? String(last[0].transcript || "") : "";
        if (transcript.trim()) {
          sendJson({
            type: "user.transcript",
            text: transcript.trim(),
            is_final: Boolean(last.isFinal),
          });
        }
      };
      rec.onerror = () => {};
      recognition = rec;
      rec.start();
      return rec;
    } catch {
      recognition = null;
      return null;
    }
  }

  function handleServerMessage(msg, myEpoch) {
    if (myEpoch !== connectionEpoch || !msg || typeof msg !== "object") {
      return;
    }
    const type = msg.type;
    if (type === "session.ready") {
      if (msg.status === "paused") {
        openingExpectsPlayback = false;
        clientState = "paused";
      } else {
        clientState = openingExpectsPlayback ? "greeting_and_chatting" : "listening";
      }
      options.onSessionReady?.(msg);
      return;
    }
    if (type === "live.state") {
      if (msg.response_id) {
        currentServerResponseId = msg.response_id;
      }
      if (msg.state === "listening" && ttsPlaybackActive) {
        openingExpectsPlayback = false;
        serverSpeaking = false;
        lastPlaybackActiveAt = performance.now();
        return;
      }
      clientState = msg.state || clientState;
      if (msg.state === "assistant_speaking") {
        openingExpectsPlayback = false;
        serverSpeaking = true;
        lastPlaybackActiveAt = performance.now();
      } else if (
        msg.state === "listening" ||
        msg.state === "idle" ||
        msg.state === "paused"
      ) {
        openingExpectsPlayback = false;
        serverSpeaking = false;
        lastPlaybackActiveAt = performance.now();
        if (msg.state === "idle" || msg.state === "paused") {
          cancelSpeechSynthesis();
        }
      }
      options.onStateChange?.(msg);
      return;
    }
    if (type === "audio.output.delta") {
      const rid = msg.response_id || currentServerResponseId || "__default__";
      if (cancelledResponseIds.has(rid)) {
        return;
      }
      currentServerResponseId = rid;
      serverSpeaking = true;
      const player = ensurePcmPlayer();
      if (player && msg.data) {
        player.enqueueBase64(msg.data, rid, msg.sample_rate || OUTPUT_SAMPLE_RATE);
      }
      return;
    }
    if (type === "audio.output.done") {
      const rid = msg.response_id || null;
      if (rid && cancelledResponseIds.has(rid)) {
        return;
      }
      serverSpeaking = false;
      lastPlaybackActiveAt = performance.now();
      pcmPlayer?.markDone(rid);
      return;
    }
    if (type === "assistant.speak") {
      const rid = msg.response_id || null;
      if (rid && cancelledResponseIds.has(rid)) {
        return;
      }
      if (rid) {
        currentServerResponseId = rid;
      }
      speakFallbackText(msg.text, msg.tts_hints || {});
      options.onAssistantSpeak?.(msg);
      return;
    }
    if (type === "user.transcript.delta" || type === "user.transcript.done") {
      options.onUserTranscript?.(msg);
      return;
    }
    if (
      type === "assistant.transcript.delta" ||
      type === "assistant.transcript.done"
    ) {
      if (msg.response_id && cancelledResponseIds.has(msg.response_id)) {
        return;
      }
      options.onAssistantTranscript?.(msg);
      return;
    }
    if (type === "assistant.interrupted") {
      if (msg.response_id) {
        recordCancelledResponse(msg.response_id);
      }
      if (pcmPlayer) {
        pcmPlayer.flush();
      }
      cancelSpeechSynthesis();
      serverSpeaking = false;
      lastPlaybackActiveAt = performance.now();
      if (currentServerResponseId === msg.response_id) {
        currentServerResponseId = null;
      }
      options.onAssistantInterrupted?.(msg);
      return;
    }
    if (type === "turn.committed") {
      options.onTurnCommitted?.(msg);
      return;
    }
    if (type === "session.paused") {
      openingExpectsPlayback = false;
      clientState = "paused";
      serverSpeaking = false;
      if (pcmPlayer) {
        pcmPlayer.flush();
      }
      cancelSpeechSynthesis();
      options.onSessionPaused?.(msg);
      return;
    }
    if (type === "session.resumed") {
      openingExpectsPlayback = false;
      clientState = "listening";
      options.onSessionResumed?.(msg);
      return;
    }
    if (type === "error") {
      options.onError?.(msg);
      return;
    }
    if (type === "pong") {
      options.onPong?.(msg);
    }
  }

  function teardown() {
    connectionEpoch += 1;
    cleanupVoicesListener();
    lastSentHasTtsVoices = false;
    if (connectTimeoutId !== null) {
      clearTimeout(connectTimeoutId);
      connectTimeoutId = null;
    }
    const cancelPendingConnect = pendingConnectFinish;
    pendingConnectFinish = null;
    teardownCaptureNodes();
    if (pcmPlayer) {
      pcmPlayer.flush({ immediate: true });
    }
    cancelSpeechSynthesis();
    if (ws) {
      const socket = ws;
      ws = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      if (socket.readyState === WebSocket.OPEN) {
        socket.onopen = null;
        try {
          socket.close(1000, "teardown");
        } catch {
          // Ignore close errors
        }
      } else if (socket.readyState === WebSocket.CONNECTING) {
        socket.onopen = () => {
          try {
            socket.close(1000, "teardown");
          } catch {
            // Ignore close errors
          }
        };
      } else {
        socket.onopen = null;
      }
    }
    clientState = "idle";
    currentSessionId = null;
    currentProfileId = null;
    currentServerResponseId = null;
    serverSpeaking = false;
    openingExpectsPlayback = false;
    lastPlaybackActiveAt = 0;
    explicitLanguageMode = options.languageMode
      ? normalizeConversationLang(options.languageMode)
      : null;
    resetVadCounters();
    if (cancelPendingConnect) {
      cancelPendingConnect({
        connected: false,
        superseded: true,
        micAvailable: false,
      });
    }
  }

  async function connect(params = {}) {
    const {
      sessionId,
      profileId,
      action = "greeting",
      interactionMode = "live_audio",
      languageMode = null,
      provider = null,
      model = null,
      voice = null,
      ephemeralApiKey = null,
      speakRecapTurnId = null,
      mediaStreamOverride = null,
      wsUrlOverride = null,
      skipMic = false,
      connectTimeoutMs = 10000,
    } = params;

    if (!sessionId || !profileId) {
      throw new Error("connect requires both sessionId and profileId.");
    }

    teardown();
    const myEpoch = connectionEpoch;
    currentSessionId = sessionId;
    currentProfileId = profileId;
    if (languageMode) {
      activeLanguageMode = normalizeConversationLang(languageMode);
      explicitLanguageMode = activeLanguageMode;
    } else {
      explicitLanguageMode = options.languageMode
        ? normalizeConversationLang(options.languageMode)
        : null;
    }
    isMuted = false;
    openingExpectsPlayback =
      action === "greeting" || action === "resume" || Boolean(speakRecapTurnId);
    cancelledResponseIds.clear();
    cancelledOrder.length = 0;
    clientState = "connecting";

    const player = ensurePcmPlayer();
    if (player) {
      player.resetSessionState();
    }

    let micError = null;
    let acquiredStream = null;
    const wantMic = !skipMic && interactionMode !== "text_fallback";

    if (wantMic) {
      if (mediaStreamOverride) {
        acquiredStream = mediaStreamOverride;
      } else if (
        navigator.mediaDevices &&
        typeof navigator.mediaDevices.getUserMedia === "function"
      ) {
        try {
          acquiredStream = await navigator.mediaDevices.getUserMedia({
            audio: {
              echoCancellation: true,
              noiseSuppression: true,
              autoGainControl: true,
              channelCount: 1,
            },
          });
        } catch (err) {
          if (myEpoch !== connectionEpoch) {
            return { connected: false, superseded: true, micAvailable: false };
          }
          micError = err ? err.message || String(err) : "Microphone unavailable";
          options.onMicUnavailable?.(err || new Error(micError));
        }
      } else {
        micError = "getUserMedia is unavailable in this browser.";
        options.onMicUnavailable?.(new Error(micError));
      }
    }

    if (myEpoch !== connectionEpoch) {
      stopLocalStream(acquiredStream);
      return { connected: false, superseded: true, micAvailable: false };
    }

    if (acquiredStream) {
      const captureRes = await setupAudioCapture(acquiredStream, myEpoch);
      if (myEpoch !== connectionEpoch || !captureRes.ok) {
        stopLocalStream(acquiredStream);
        return { connected: false, superseded: true, micAvailable: false };
      }
    }

    if (myEpoch !== connectionEpoch) {
      return { connected: false, superseded: true, micAvailable: false };
    }

    const ctx = ensureAudioContext();
    if (ctx && ctx.state === "suspended") {
      if (typeof ctx.resume === "function") {
        void ctx.resume().catch(() => {});
      }
      if (ctx.state === "suspended") {
        options.onAudioBlocked?.({
          state: ctx.state,
          reason: "autoplay_suspended",
        });
      }
    }
    if (myEpoch !== connectionEpoch) {
      return { connected: false, superseded: true, micAvailable: false };
    }
    const supportsWorklet = Boolean(
      ctx && ctx.audioWorklet && typeof AudioWorkletNode !== "undefined"
    );
    const hasVoices = hasVoicesReady();
    lastSentHasTtsVoices = hasVoices;
    cleanupVoicesListener();
    const handleVoicesReady = () => {
      if (myEpoch !== connectionEpoch) {
        return;
      }
      const readyNow = hasVoicesReady();
      if (!lastSentHasTtsVoices && readyNow && ws && ws.readyState === WebSocket.OPEN) {
        lastSentHasTtsVoices = true;
        options.onVoicesReadyChanged?.(true);
        sendJson({
          type: "session.config",
          has_tts_voices: true,
        });
      }
    };
    if (audioController && typeof audioController.onVoicesChanged === "function") {
      voicesUnsub = audioController.onVoicesChanged(handleVoicesReady);
    } else if (
      typeof window.speechSynthesis !== "undefined" &&
      typeof window.speechSynthesis.addEventListener === "function"
    ) {
      try {
        window.speechSynthesis.addEventListener("voiceschanged", handleVoicesReady);
        voicesUnsub = () => {
          try {
            window.speechSynthesis.removeEventListener("voiceschanged", handleVoicesReady);
          } catch {
            // Ignore removeEventListener errors
          }
        };
      } catch {
        voicesUnsub = null;
      }
    }

    const wsUrl = wsUrlOverride || buildLiveWsUrl(sessionId);

    return new Promise((resolve) => {
      let settled = false;
      const finish = (result) => {
        if (settled) {
          return;
        }
        settled = true;
        if (pendingConnectFinish === finish) {
          pendingConnectFinish = null;
        }
        if (connectTimeoutId !== null) {
          clearTimeout(connectTimeoutId);
          connectTimeoutId = null;
        }
        resolve(result);
      };
      pendingConnectFinish = finish;

      const socket = new WebSocket(wsUrl);
      ws = socket;

      connectTimeoutId = setTimeout(() => {
        if (myEpoch !== connectionEpoch || settled) {
          return;
        }
        try {
          socket.close(1000, "connect_timeout");
        } catch {
          // Ignore
        }
        finish({
          connected: false,
          error: { code: "CONNECT_TIMEOUT", message: "Live WebSocket handshake timed out." },
          micAvailable,
          micError,
        });
      }, connectTimeoutMs);

      socket.onopen = () => {
        if (myEpoch !== connectionEpoch) {
          try {
            socket.close(1000, "superseded");
          } catch {
            // Ignore
          }
          finish({ connected: false, superseded: true, micAvailable });
          return;
        }
        const currentHasVoices = hasVoicesReady();
        lastSentHasTtsVoices = currentHasVoices;
        if (!hasVoices && currentHasVoices) {
          options.onVoicesReadyChanged?.(true);
        }
        const startPayload = {
          type: "session.start",
          profile_id: profileId,
          action,
          interaction_mode: interactionMode,
          client_capabilities: {
            has_tts_voices: currentHasVoices,
            supports_audio_worklet: supportsWorklet,
            input_sample_rate: TARGET_INPUT_RATE,
            output_sample_rate: OUTPUT_SAMPLE_RATE,
          },
        };
        if (languageMode) {
          startPayload.language_mode = languageMode;
        }
        if (provider) {
          startPayload.provider = provider;
        }
        if (model) {
          startPayload.model = model;
        }
        if (voice) {
          startPayload.voice = voice;
        }
        if (ephemeralApiKey) {
          startPayload.ephemeral_api_key = ephemeralApiKey;
        }
        if (speakRecapTurnId) {
          startPayload.speak_recap_turn_id = speakRecapTurnId;
        }
        socket.send(JSON.stringify(startPayload));
      };

      socket.onmessage = (event) => {
        if (myEpoch !== connectionEpoch) {
          return;
        }
        if (typeof event.data !== "string") {
          return;
        }
        let msg;
        try {
          msg = JSON.parse(event.data);
        } catch {
          return;
        }
        handleServerMessage(msg, myEpoch);
        if (!settled && msg && msg.type === "session.ready") {
          finish({
            connected: true,
            sessionReady: msg,
            micAvailable,
            micError,
          });
        } else if (!settled && msg && msg.type === "error") {
          finish({
            connected: false,
            error: msg,
            micAvailable,
            micError,
          });
        }
      };

      socket.onerror = () => {
        if (myEpoch !== connectionEpoch) {
          return;
        }
        if (!settled) {
          finish({
            connected: false,
            error: { code: "WS_ERROR", message: "WebSocket connection failed." },
            micAvailable,
            micError,
          });
        }
      };

      socket.onclose = (closeEvent) => {
        if (myEpoch !== connectionEpoch) {
          return;
        }
        if (ws === socket) {
          ws = null;
        }
        cleanupVoicesListener();
        cancelSpeechSynthesis();
        serverSpeaking = false;
        if (!settled) {
          finish({
            connected: false,
            closeCode: closeEvent.code,
            closeReason: closeEvent.reason || "",
            micAvailable,
            micError,
          });
        }
        clientState = "idle";
        options.onClose?.({
          code: closeEvent.code,
          reason: closeEvent.reason || "",
        });
      };
    });
  }

  function pause(draftText = "", reason = "user_pause") {
    if (pcmPlayer) {
      pcmPlayer.flush();
    }
    cancelSpeechSynthesis();
    serverSpeaking = false;
    resetVadCounters();
    clientState = "paused";
    if (micStream) {
      for (const track of micStream.getTracks()) {
        track.enabled = false;
      }
    }
    const payload = {
      type: "session.pause",
      profile_id: currentProfileId,
      reason,
    };
    if (draftText) {
      payload.draft_user_text = String(draftText);
    }
    return sendJson(payload);
  }

  function resume(selectedThread = null) {
    if (micStream) {
      for (const track of micStream.getTracks()) {
        track.enabled = !isMuted;
      }
    }
    if (recognition) {
      try {
        recognition.lang = resolveSpeechLang();
      } catch {
        // Ignore if browser disallows updating lang on active recognition
      }
    }
    resetVadCounters();
    clientState = "listening";
    const payload = {
      type: "session.resume",
      profile_id: currentProfileId,
    };
    if (selectedThread) {
      payload.selected_thread = String(selectedThread);
    }
    return sendJson(payload);
  }

  function setMuted(muted) {
    isMuted = Boolean(muted);
    resetVadCounters();
    if (micStream) {
      for (const track of micStream.getTracks()) {
        track.enabled = !isMuted;
      }
    }
    return isMuted;
  }

  function setLanguageMode(mode) {
    const normalized = normalizeConversationLang(mode);
    activeLanguageMode = normalized;
    explicitLanguageMode = normalized;
    if (
      recognition ||
      (micAvailable &&
        options.enableSpeechCaption === true &&
        ws &&
        ws.readyState === WebSocket.OPEN &&
        clientState !== "paused")
    ) {
      startSpeechRecognition(connectionEpoch);
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      sendJson({
        type: "session.config",
        language_mode: normalized,
      });
    }
    return normalized;
  }

  function refreshSpeechLang() {
    const speechLang = resolveSpeechLang();
    if (recognition) {
      startSpeechRecognition(connectionEpoch);
    }
    return speechLang;
  }

  function getDiagnostics() {
    const trackCount = micStream
      ? micStream.getTracks().filter((t) => t.readyState !== "ended").length
      : 0;
    return {
      state: clientState,
      activeSources: pcmPlayer ? pcmPlayer.activeSources : 0,
      bargeInCount,
      connectionEpoch,
      muted: isMuted,
      trackCount,
      wsReadyState: ws ? ws.readyState : -1,
      audioContextState: audioCtx ? audioCtx.state : "uninitialized",
      noiseFloor,
      lastRms,
      micAvailable,
      sessionId: currentSessionId,
      activeResponseId: currentServerResponseId,
      languageMode: explicitLanguageMode || activeLanguageMode || "hinglish",
      speechLang: resolveSpeechLang(),
      ttsPlaybackActive,
    };
  }

  return {
    unlockAudio,
    connect,
    sendText,
    commitInput,
    interrupt,
    pause,
    resume,
    setMuted,
    setLanguageMode,
    refreshSpeechLang,
    getDiagnostics,
    teardown,
  };
}
