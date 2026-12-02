/**
 * Browser MediaRecorder, audio upload, and Web Speech progressive enhancement (M7-web).
 */

export function createAudioController() {
  /* [A-TEAM-STUB:M7-web] */
  return {
    isSupported: typeof MediaRecorder !== "undefined",
    startRecording: async () => null,
    stopRecording: async () => null,
    speakText: (_text, _hints) => false,
  };
}
