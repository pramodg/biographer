/**
 * AudioWorkletProcessor emitting 16kHz PCM16 mono 20ms chunks + RMS level (M4-web-audio-core).
 */

const TARGET_SAMPLE_RATE = 16000;
const FRAME_SAMPLES = 320; // 20ms at 16kHz

class BiographerPcmProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._phase = 0;
    this._prevSample = 0;
    this._frameSamples = new Int16Array(FRAME_SAMPLES);
    this._sumSquares = 0;
    this._offset = 0;
    this._stopped = false;

    this.port.onmessage = (event) => {
      const data = event && event.data;
      const cmd = typeof data === "string" ? data : data && data.type;
      if (cmd === "flush") {
        this._emitPartialFrame();
      } else if (cmd === "stop") {
        this._emitPartialFrame();
        this._stopped = true;
      }
    };
  }

  _emitFrame(sampleCount) {
    if (sampleCount <= 0) {
      return;
    }
    const rms = Math.sqrt(this._sumSquares / sampleCount);
    const outBuffer = new ArrayBuffer(sampleCount * 2);
    const view = new DataView(outBuffer);
    for (let i = 0; i < sampleCount; i += 1) {
      view.setInt16(i * 2, this._frameSamples[i], true);
    }
    this.port.postMessage({ pcm16: outBuffer, rms }, [outBuffer]);
    this._offset = 0;
    this._sumSquares = 0;
  }

  _emitPartialFrame() {
    if (this._offset > 0) {
      this._emitFrame(this._offset);
    }
  }

  _pushResampledSample(floatVal) {
    const clamped = floatVal < -1 ? -1 : floatVal > 1 ? 1 : floatVal;
    this._sumSquares += clamped * clamped;
    const pcm =
      clamped < 0
        ? Math.max(-32768, Math.round(clamped * 32768))
        : Math.min(32767, Math.round(clamped * 32767));
    this._frameSamples[this._offset] = pcm;
    this._offset += 1;
    if (this._offset >= FRAME_SAMPLES) {
      this._emitFrame(FRAME_SAMPLES);
    }
  }

  process(inputs, _outputs, _parameters) {
    if (this._stopped) {
      return false;
    }
    const input = inputs && inputs[0];
    const channel = input && input[0];
    if (!channel || channel.length === 0) {
      return true;
    }

    const inRate =
      typeof sampleRate === "number" && sampleRate > 0 ? sampleRate : TARGET_SAMPLE_RATE;
    const step = inRate / TARGET_SAMPLE_RATE;
    const len = channel.length;

    while (this._phase <= len - 1) {
      const idx = Math.floor(this._phase);
      const frac = this._phase - idx;
      let s0;
      let s1;
      if (idx < 0) {
        s0 = this._prevSample;
        s1 = channel[0];
      } else if (idx >= len - 1) {
        s0 = channel[len - 1];
        s1 = channel[len - 1];
      } else {
        s0 = channel[idx];
        s1 = channel[idx + 1];
      }
      const interpolated = s0 + frac * (s1 - s0);
      this._pushResampledSample(interpolated);
      this._phase += step;
    }

    this._prevSample = channel[len - 1];
    this._phase -= len;
    return !this._stopped;
  }
}

registerProcessor("biographer-pcm-processor", BiographerPcmProcessor);
