/**
 * AudioWorkletProcessor emitting 16kHz PCM16 mono 20ms chunks + RMS level (M4-web-audio-core).
 */

class BiographerPcmProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    // [A-TEAM-STUB:M4] Initialize 16kHz resampler accumulator and 320-sample chunk ring buffer
  }

  process(inputs, _outputs, _parameters) {
    // [A-TEAM-STUB:M4] Downsample input channel to 16kHz PCM16 LE and post { pcm16, rms } frames
    void inputs;
    return true;
  }
}

registerProcessor("biographer-pcm-processor", BiographerPcmProcessor);
