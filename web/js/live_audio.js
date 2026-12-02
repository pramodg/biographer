/**
 * Full-duplex live audio WebSocket client, double-talk VAD, and PCM16 player (M4-web-audio-core).
 */

export function createLiveSessionClient(_options = {}) {
  // [A-TEAM-STUB:M4] Implement AudioContext unlock, AEC getUserMedia, worklet/ScriptProcessor capture, double-talk VAD, PcmPlayer, and INV-9 teardown

  function unlockAudio() {
    // [A-TEAM-STUB:M4] Synchronously create/resume AudioContext during user gesture
    return null;
  }

  async function connect(_params = {}) {
    // [A-TEAM-STUB:M4] Open WS /api/v1/sessions/{sessionId}/live and send session.start
    return { connected: false };
  }

  function sendText(_text) {
    // [A-TEAM-STUB:M4] Send text.input frame over active WS
  }

  function commitInput(_transcriptHint = null) {
    // [A-TEAM-STUB:M4] Send input.commit frame
  }

  function interrupt(_reason = "manual") {
    // [A-TEAM-STUB:M4] Flush PcmPlayer with 12ms fade, cancel speechSynthesis, send barge_in
  }

  function pause(_draftText = "") {
    // [A-TEAM-STUB:M4] Stop mic & playback and send session.pause
  }

  function resume(_selectedThread = null) {
    // [A-TEAM-STUB:M4] Re-enable audio & send session.resume
  }

  function setMuted(_muted) {
    // [A-TEAM-STUB:M4] Mute/unmute uplink mic frames without tearing down session
  }

  function getDiagnostics() {
    // [A-TEAM-STUB:M4] Return live connection, activeSources, VAD, and AudioContext diagnostics
    return {
      state: "idle",
      activeSources: 0,
      bargeInCount: 0,
      connectionEpoch: 0,
      muted: false,
      trackCount: 0,
      wsReadyState: -1,
    };
  }

  function teardown() {
    // [A-TEAM-STUB:M4] INV-9 deterministic teardown of tracks, worklet, PcmPlayer, TTS, and WS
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
    getDiagnostics,
    teardown,
  };
}
