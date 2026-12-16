class Pcm16CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.pending = [];
    this.chunkSamples = 2400; // 100 ms at 24 kHz
    this.phase = 0;
    this.previous = 0;
  }

  process(inputs) {
    const channels = inputs[0];
    if (!channels || !channels.length || !channels[0].length) return true;
    const frames = channels[0].length;
    const mono = new Float32Array(frames);
    for (let c = 0; c < channels.length; c++) {
      const channel = channels[c];
      for (let i = 0; i < frames; i++) mono[i] += channel[i] / channels.length;
    }
    const ratio = sampleRate / 24000;
    for (let i = 0; i < frames; i++) {
      const value = mono[i];
      this.phase += 1;
      if (this.phase >= ratio) {
        const fraction = 1 - (this.phase - ratio) / ratio;
        this.pending.push(this.previous + (value - this.previous) * fraction);
        this.phase -= ratio;
      }
      this.previous = value;
    }
    while (this.pending.length >= this.chunkSamples) {
      const chunk = this.pending.splice(0, this.chunkSamples);
      const pcm = new Int16Array(chunk.length);
      for (let i = 0; i < chunk.length; i++) {
        const sample = Math.max(-1, Math.min(1, chunk[i]));
        pcm[i] = sample < 0 ? sample * 32768 : sample * 32767;
      }
      this.port.postMessage(pcm.buffer, [pcm.buffer]);
    }
    return true;
  }
}

registerProcessor("pcm16-capture", Pcm16CaptureProcessor);
