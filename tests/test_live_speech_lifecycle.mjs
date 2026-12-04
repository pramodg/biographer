import test from "node:test";
import assert from "node:assert/strict";

import { createAudioController } from "../web/js/audio.js";
import { createLiveSessionClient } from "../web/js/live_audio.js";

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function installBrowserHostStubs({
  voices = [],
  chunkDurationMs = 70,
  hangUtterances = false,
  autoFireVoicesOnResume = false,
} = {}) {
  const listeners = new Map();
  let currentVoices = [...voices];
  const spokenUtterances = [];
  let cancelCalls = 0;
  let resumeCalls = 0;
  let recorderStopped = 0;
  const sentWsMessages = [];
  const sentWsBinary = [];
  let activeWs = null;

  class FakeUtterance {
    constructor(text) {
      this.text = text;
      this.lang = "hi-IN";
      this.rate = 1;
      this.pitch = 1;
      this.voice = null;
      this.onend = null;
      this.onerror = null;
      this._timer = null;
      this._cancelled = false;
    }
  }

  const speechSynthesisStub = {
    speaking: false,
    paused: false,
    getVoices() {
      return currentVoices;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) {
        listeners.set(type, new Set());
      }
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent(evt) {
      const set = listeners.get(evt?.type);
      if (set) {
        for (const fn of [...set]) {
          fn(evt);
        }
      }
    },
    resume() {
      resumeCalls += 1;
      this.paused = false;
      if (autoFireVoicesOnResume && currentVoices.length === 0) {
        currentVoices = [{ name: "Google हिन्दी", lang: "hi-IN", localService: true }];
        this.dispatchEvent({ type: "voiceschanged" });
      }
    },
    cancel() {
      cancelCalls += 1;
      this.speaking = false;
      for (const utt of spokenUtterances) {
        if (!utt._done) {
          utt._cancelled = true;
          utt._done = true;
          if (utt._timer) {
            clearTimeout(utt._timer);
            utt._timer = null;
          }
        }
      }
    },
    speak(utterance) {
      utterance._done = false;
      spokenUtterances.push(utterance);
      this.speaking = true;
      if (hangUtterances) {
        return;
      }
      utterance._timer = setTimeout(() => {
        utterance._timer = null;
        if (utterance._cancelled || utterance._done) {
          return;
        }
        utterance._done = true;
        speechSynthesisStub.speaking = false;
        utterance.onend?.();
      }, chunkDurationMs);
    },
  };

  class FakeMediaStreamTrack {
    constructor() {
      this.readyState = "live";
      this.enabled = true;
    }
    stop() {
      this.readyState = "ended";
    }
  }

  class FakeMediaRecorder {
    static isTypeSupported() {
      return true;
    }
    constructor(stream) {
      this.stream = stream;
      this.mimeType = "audio/webm";
      this.state = "inactive";
      this._listeners = new Map();
    }
    addEventListener(type, fn) {
      if (!this._listeners.has(type)) {
        this._listeners.set(type, new Set());
      }
      this._listeners.get(type).add(fn);
    }
    removeEventListener(type, fn) {
      this._listeners.get(type)?.delete(fn);
    }
    start() {
      this.state = "recording";
    }
    stop() {
      recorderStopped += 1;
      this.state = "inactive";
      for (const fn of this._listeners.get("stop") || []) {
        fn();
      }
    }
  }

  class FakeWebSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;

    constructor(url) {
      this.url = url;
      this.readyState = FakeWebSocket.CONNECTING;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.onclose = null;
      activeWs = this;
      setTimeout(() => {
        if (this.readyState !== FakeWebSocket.CONNECTING) {
          return;
        }
        this.readyState = FakeWebSocket.OPEN;
        this.onopen?.();
      }, 10);
    }
    send(data) {
      if (typeof data === "string") {
        const parsed = JSON.parse(data);
        sentWsMessages.push(parsed);
        if (parsed.type === "session.start") {
          setTimeout(() => {
            if (this.readyState !== FakeWebSocket.OPEN) {
              return;
            }
            this.onmessage?.({
              data: JSON.stringify({
                type: "session.ready",
                session_id: "sess-1",
                profile_id: parsed.profile_id,
                provider: "local",
                interaction_mode: parsed.interaction_mode || "live_audio",
                language_mode: parsed.language_mode || "hinglish",
                status: "active",
              }),
            });
          }, 10);
        }
      } else {
        sentWsBinary.push(data);
      }
    }
    close(code = 1000, reason = "") {
      this.readyState = FakeWebSocket.CLOSED;
      this.onclose?.({ code, reason });
    }
    emitServer(payload) {
      if (this.readyState !== FakeWebSocket.OPEN) {
        return;
      }
      this.onmessage?.({ data: JSON.stringify(payload) });
    }
  }

  let capturedProcessor = null;
  class FakeAudioContext {
    constructor() {
      this.state = "suspended";
      this.sampleRate = 16000;
      this.currentTime = 0;
      this.destination = {};
      this._listeners = new Map();
      this.audioWorklet = null;
    }
    addEventListener(type, fn) {
      if (!this._listeners.has(type)) {
        this._listeners.set(type, new Set());
      }
      this._listeners.get(type).add(fn);
    }
    resume() {
      this.state = "running";
      return Promise.resolve();
    }
    createGain() {
      return {
        gain: {
          value: 1,
          cancelScheduledValues() {},
          setValueAtTime() {},
          linearRampToValueAtTime() {},
        },
        connect() {},
        disconnect() {},
      };
    }
    createMediaStreamSource() {
      return { connect() {}, disconnect() {} };
    }
    createScriptProcessor() {
      const proc = {
        onaudioprocess: null,
        connect() {},
        disconnect() {},
      };
      capturedProcessor = proc;
      return proc;
    }
  }

  const fakeMicStream = {
    getTracks() {
      return [new FakeMediaStreamTrack()];
    },
  };

  globalThis.window = {
    speechSynthesis: speechSynthesisStub,
    SpeechSynthesisUtterance: FakeUtterance,
    AudioContext: FakeAudioContext,
  };
  globalThis.location = {
    protocol: "http:",
    host: "127.0.0.1:8000",
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    writable: true,
    value: {
      mediaDevices: {
        async getUserMedia() {
          return {
            getTracks() {
              return [new FakeMediaStreamTrack()];
            },
          };
        },
      },
    },
  });
  globalThis.MediaRecorder = FakeMediaRecorder;
  globalThis.SpeechSynthesisUtterance = FakeUtterance;
  globalThis.WebSocket = FakeWebSocket;
  globalThis.AudioContext = FakeAudioContext;
  globalThis.Event = class FakeEvent {
    constructor(type) {
      this.type = type;
    }
  };

  return {
    speechSynthesisStub,
    spokenUtterances,
    sentWsMessages,
    sentWsBinary,
    fakeMicStream,
    getActiveWs: () => activeWs,
    getCapturedProcessor: () => capturedProcessor,
    getCounts: () => ({ cancelCalls, resumeCalls, recorderStopped }),
    getVoicesListenerCount: () => listeners.get("voiceschanged")?.size || 0,
    setVoices(next) {
      currentVoices = [...next];
    },
    pushMicRms(rmsValue, frames = 1) {
      const proc = capturedProcessor;
      if (!proc || typeof proc.onaudioprocess !== "function") {
        throw new Error("ScriptProcessor not initialized");
      }
      const samples = new Float32Array(320);
      samples.fill(rmsValue);
      for (let i = 0; i < frames; i += 1) {
        proc.onaudioprocess({
          inputBuffer: {
            getChannelData() {
              return samples;
            },
          },
        });
      }
    },
  };
}

test("INV-4: 0-voice speakText/speakQueue return false synchronously and primeSpeechSynthesis never calls speak()", () => {
  const env = installBrowserHostStubs({ voices: [] });
  const audioCtrl = createAudioController();

  const primed = audioCtrl.primeSpeechSynthesis();
  assert.equal(primed, false);
  assert.equal(env.getCounts().resumeCalls, 1);
  assert.equal(env.spokenUtterances.length, 0);

  const spokeText = audioCtrl.speakText("Namaste");
  assert.equal(spokeText, false);
  assert.equal(env.spokenUtterances.length, 0);

  let errorPayload = null;
  const spokeQueue = audioCtrl.speakQueue(["Namaste"], {}, {
    onError: (err) => {
      errorPayload = err;
    },
  });
  assert.equal(spokeQueue, false);
  assert.equal(errorPayload?.reason, "no_voices");
  assert.equal(env.spokenUtterances.length, 0);
});

test("pickVoice prefers exact regional & natural/local voices over novelty voices", () => {
  const env = installBrowserHostStubs({
    voices: [
      { name: "Albert", lang: "en-US", localService: true },
      { name: "Zarvox", lang: "en-IN", localService: true },
      { name: "Microsoft Neerja Natural", lang: "en-IN", localService: false },
      { name: "Bad News", lang: "hi-IN", localService: true },
      { name: "Lekha", lang: "hi-IN", localService: true },
    ],
  });
  const audioCtrl = createAudioController();

  audioCtrl.speakText("Hello there", { lang: "en-IN" });
  assert.equal(env.spokenUtterances[0].voice.name, "Microsoft Neerja Natural");

  audioCtrl.speakText("Namaste ji", { lang: "hi-IN" });
  assert.equal(env.spokenUtterances[1].voice.name, "Lekha");
});

test("cancelActiveSpeech stops speech without aborting active MediaRecorder, while stopAllAudio aborts both", async () => {
  const env = installBrowserHostStubs({
    voices: [{ name: "Lekha", lang: "hi-IN", localService: true }],
    chunkDurationMs: 120,
  });
  const audioCtrl = createAudioController();
  const recRes = await audioCtrl.startRecording({ enableSpeechCaption: false });
  assert.equal(recRes.recording, true);
  assert.equal(audioCtrl.isRecording(), true);

  let cancelledCount = 0;
  let completedCount = 0;
  const longText = `${"Bachpan ki subah bahut pyari thi. ".repeat(6)} Aur dadi roz kahani sunati thin.`;
  const started = audioCtrl.speakQueue([longText], { lang: "hi-IN" }, {
    onCancel: () => {
      cancelledCount += 1;
    },
    onComplete: () => {
      completedCount += 1;
    },
  });
  assert.equal(started, true);
  assert.equal(env.spokenUtterances.length, 1);

  await sleep(30);
  audioCtrl.cancelActiveSpeech({ notifyCancel: true });
  assert.equal(cancelledCount, 1);
  assert.equal(completedCount, 0);
  assert.equal(audioCtrl.isRecording(), true);
  assert.equal(env.getCounts().recorderStopped, 0);

  await sleep(140);
  assert.equal(env.spokenUtterances.length, 1);

  audioCtrl.stopAllAudio();
  assert.equal(audioCtrl.isRecording(), false);
  assert.equal(env.getCounts().recorderStopped, 1);
});

test("speakQueue advances across async chunks and recovers cleanly on per-chunk stall watchdog", async (t) => {
  const env = installBrowserHostStubs({
    voices: [{ name: "Lekha", lang: "hi-IN", localService: true }],
    chunkDurationMs: 60,
  });
  const audioCtrl = createAudioController();

  const segments = [
    `${"Pehli subah gaon mein dhoop nikli thi. ".repeat(5)} Sab log aangan mein the.`,
  ];
  let completed = false;
  const ok = audioCtrl.speakQueue(segments, { lang: "hi-IN" }, {
    onComplete: () => {
      completed = true;
    },
  });
  assert.equal(ok, true);
  await sleep(220);
  assert.equal(completed, true);
  assert.ok(env.spokenUtterances.length >= 2);

  // Now verify per-chunk stall watchdog with mocked timers when onend never fires
  t.mock.timers.enable({ apis: ["setTimeout"] });
  try {
    const stallEnv = installBrowserHostStubs({
      voices: [{ name: "Lekha", lang: "hi-IN", localService: true }],
      hangUtterances: true,
    });
    const stallCtrl = createAudioController();
    let stallErr = null;
    const started = stallCtrl.speakQueue(["Chhoti si baat hai."], { lang: "hi-IN" }, {
      onError: (err) => {
        stallErr = err;
      },
    });
    assert.equal(started, true);
    assert.equal(stallEnv.getCounts().resumeCalls, 0);
    const cancelsBeforeStall = stallEnv.getCounts().cancelCalls;

    // Mid-point nudge fires at 4000ms for short chunk (max(8000, len * 180) / 2)
    t.mock.timers.tick(4000);
    assert.equal(stallEnv.getCounts().resumeCalls, 1);
    assert.equal(stallErr, null);

    // Stall watchdog fires at 8000ms
    t.mock.timers.tick(4000);
    assert.equal(stallErr?.reason, "tts_stall");
    assert.equal(stallEnv.getCounts().cancelCalls, cancelsBeforeStall + 1);
  } finally {
    t.mock.timers.reset();
  }
});

test("live_audio defers listening past server live.state(listening) until final chunk completes and cancels cleanly on interrupt()", async () => {
  const env = installBrowserHostStubs({
    voices: [{ name: "Lekha", lang: "hi-IN", localService: true }],
    chunkDurationMs: 80,
  });
  const audioCtrl = createAudioController();
  const states = [];
  const client = createLiveSessionClient({
    audioController: audioCtrl,
    onStateChange: (evt) => states.push(evt.state),
  });

  const unlockRes = client.unlockAudio();
  assert.equal(unlockRes.unlocked, true);
  assert.equal(env.getCounts().resumeCalls, 1);

  const conn = await client.connect({
    sessionId: "sess-1",
    profileId: "prof-1",
    action: "greeting",
    skipMic: true,
  });
  assert.equal(conn.connected, true);
  assert.equal(client.getDiagnostics().state, "greeting_and_chatting");

  const ws = env.getActiveWs();
  ws.emitServer({
    type: "live.state",
    state: "assistant_speaking",
    response_id: "resp-1",
  });
  const multiChunkText = `${"Namaste, main aapki jeevan kahani sunne ke liye taiyar hoon. ".repeat(4)} Shuru karte hain.`;
  ws.emitServer({
    type: "assistant.speak",
    response_id: "resp-1",
    text: multiChunkText,
    tts_hints: { lang: "hi-IN" },
  });

  assert.equal(client.getDiagnostics().ttsPlaybackActive, true);
  assert.equal(env.spokenUtterances.length, 1);

  // Server finishes local timing stream early and sends listening while chunk 1 is still speaking
  await sleep(25);
  ws.emitServer({ type: "live.state", state: "listening" });
  assert.equal(client.getDiagnostics().ttsPlaybackActive, true);
  assert.equal(client.getDiagnostics().state, "assistant_speaking");
  assert.ok(!states.includes("listening"));

  // Wait for both chunks (2 x 80ms = 160ms total) to finish
  await sleep(190);
  assert.equal(client.getDiagnostics().ttsPlaybackActive, false);
  assert.equal(client.getDiagnostics().state, "listening");
  assert.equal(states[states.length - 1], "listening");

  // Mid-chunk interrupt() must stop chunk 2 from starting and transition to listening
  ws.emitServer({
    type: "live.state",
    state: "assistant_speaking",
    response_id: "resp-2",
  });
  ws.emitServer({
    type: "assistant.speak",
    response_id: "resp-2",
    text: multiChunkText,
    tts_hints: { lang: "hi-IN" },
  });
  const uttCountBeforeInterrupt = env.spokenUtterances.length;
  await sleep(25);
  client.interrupt("manual");
  assert.equal(client.getDiagnostics().ttsPlaybackActive, false);
  assert.equal(client.getDiagnostics().state, "listening");
  await sleep(120);
  assert.equal(env.spokenUtterances.length, uttCountBeforeInterrupt);

  client.teardown();
  assert.equal(client.getDiagnostics().ttsPlaybackActive, false);
});

test("live_audio outer stall watchdog recovers to listening if speechSynthesis hangs without onend", async (t) => {
  const env = installBrowserHostStubs({
    voices: [{ name: "Lekha", lang: "hi-IN", localService: true }],
    hangUtterances: true,
  });
  const states = [];
  // Pass audioController without speakQueue to exercise live_audio's outer stall watchdog directly
  const minimalAudioCtrl = {
    hasVoicesReady: () => true,
    primeSpeechSynthesis: () => true,
    cancelActiveSpeech: () => env.speechSynthesisStub.cancel(),
    onVoicesChanged: () => () => {},
  };
  const client = createLiveSessionClient({
    audioController: minimalAudioCtrl,
    onStateChange: (evt) => states.push(evt.state),
  });

  const conn = await client.connect({
    sessionId: "sess-1",
    profileId: "prof-1",
    action: "greeting",
    skipMic: true,
  });
  assert.equal(conn.connected, true);

  t.mock.timers.enable({ apis: ["setTimeout"] });
  try {
    const ws = env.getActiveWs();
    ws.emitServer({
      type: "live.state",
      state: "assistant_speaking",
      response_id: "resp-hang",
    });
    ws.emitServer({
      type: "assistant.speak",
      response_id: "resp-hang",
      text: "Hello there.",
      tts_hints: { lang: "en-IN" },
    });
    ws.emitServer({ type: "live.state", state: "listening" });
    assert.equal(client.getDiagnostics().ttsPlaybackActive, true);
    assert.equal(client.getDiagnostics().state, "assistant_speaking");

    // Outer watchdog fires at max(15000, len * 220) = 15000ms
    t.mock.timers.tick(14999);
    assert.equal(client.getDiagnostics().ttsPlaybackActive, true);
    t.mock.timers.tick(2);
    assert.equal(client.getDiagnostics().ttsPlaybackActive, false);
    assert.equal(client.getDiagnostics().state, "listening");
    assert.equal(states[states.length - 1], "listening");
    client.teardown();
  } finally {
    t.mock.timers.reset();
  }
});

test("AEC protects inter-chunk TTS gaps and 250ms post-TTS hangover against speaker tail echo", async () => {
  const env = installBrowserHostStubs({
    voices: [{ name: "Lekha", lang: "hi-IN", localService: true }],
    chunkDurationMs: 70,
  });
  const audioCtrl = createAudioController();
  const states = [];
  const client = createLiveSessionClient({
    audioController: audioCtrl,
    vad: {
      quietOnsetMs: 80,
      bargeInHoldMs: 160,
      postPlaybackHangoverMs: 250,
    },
    onStateChange: (evt) => states.push(evt.state),
  });

  client.unlockAudio();
  const conn = await client.connect({
    sessionId: "sess-1",
    profileId: "prof-1",
    action: "listen",
    mediaStreamOverride: env.fakeMicStream,
  });
  assert.equal(conn.connected, true);

  const ws = env.getActiveWs();
  ws.emitServer({
    type: "live.state",
    state: "assistant_speaking",
    response_id: "resp-aec",
  });
  ws.emitServer({
    type: "assistant.speak",
    response_id: "resp-aec",
    text: "Ek chhoti si baat.",
    tts_hints: { lang: "hi-IN" },
  });
  // Server transitions to listening immediately, while browser TTS still plays
  ws.emitServer({ type: "live.state", state: "listening" });

  // Simulate inter-chunk gap where speechSynthesis.speaking momentarily flipped false while ttsPlaybackActive is true
  env.speechSynthesisStub.speaking = false;
  assert.equal(client.getDiagnostics().ttsPlaybackActive, true);
  // Push echo-level frames (rms 0.05 < minDoubleTalkThreshold 0.1) for 100ms (5 x 20ms frames)
  env.pushMicRms(0.05, 5);
  assert.equal(client.getDiagnostics().bargeInCount, 0);
  assert.equal(env.sentWsBinary.length, 0);
  assert.equal(client.getDiagnostics().state, "assistant_speaking");

  // Wait for TTS chunk to finish (70ms -> finishes around ~90ms)
  await sleep(95);
  assert.equal(client.getDiagnostics().ttsPlaybackActive, false);
  assert.equal(client.getDiagnostics().state, "listening");

  // Immediately inside 250ms post-TTS hangover: echo-level 0.05 RMS must still be suppressed
  env.pushMicRms(0.05, 5);
  assert.equal(env.sentWsBinary.length, 0);
  assert.equal(client.getDiagnostics().state, "listening");

  // Wait past 250ms hangover, then real quiet speech (0.05 RMS for 100ms >= quietOnsetMs 80ms) must engage user_speaking
  await sleep(270);
  env.pushMicRms(0.05, 6);
  assert.equal(client.getDiagnostics().state, "user_speaking");
  assert.ok(env.sentWsBinary.length > 0);

  client.teardown();
});

test("voiceschanged emits session.config(has_tts_voices=true) once per connection and cleans up on teardown()", async () => {
  const env = installBrowserHostStubs({ voices: [] });
  const audioCtrl = createAudioController();
  const readyChanges = [];
  const client = createLiveSessionClient({
    audioController: audioCtrl,
    onVoicesReadyChanged: (ready) => readyChanges.push(ready),
  });

  const conn = await client.connect({
    sessionId: "sess-1",
    profileId: "prof-1",
    action: "greeting",
    skipMic: true,
  });
  assert.equal(conn.connected, true);
  assert.equal(env.sentWsMessages[0].client_capabilities.has_tts_voices, false);

  // Reconnect once to ensure no duplicate voiceschanged listeners accumulate
  await client.connect({
    sessionId: "sess-1",
    profileId: "prof-1",
    action: "listen",
    skipMic: true,
  });

  // Flip voices false -> true and dispatch voiceschanged twice
  env.setVoices([{ name: "Lekha", lang: "hi-IN", localService: true }]);
  env.speechSynthesisStub.dispatchEvent({ type: "voiceschanged" });
  env.speechSynthesisStub.dispatchEvent({ type: "voiceschanged" });

  const configMsgs = env.sentWsMessages.filter((m) => m.type === "session.config");
  assert.equal(configMsgs.length, 1);
  assert.deepEqual(configMsgs[0], {
    type: "session.config",
    has_tts_voices: true,
  });
  assert.deepEqual(readyChanges, [true]);

  // Teardown must remove voiceschanged listener and reset ttsPlaybackActive
  client.teardown();
  assert.equal(client.getDiagnostics().ttsPlaybackActive, false);
  env.speechSynthesisStub.dispatchEvent({ type: "voiceschanged" });
  assert.equal(readyChanges.length, 1);
  assert.equal(
    env.sentWsMessages.filter((m) => m.type === "session.config").length,
    1
  );
});
