// AudioWorklet: turns microphone input into 32 ms mono PCM16 frames.
const FRAME_SAMPLES = 512

class CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super()
    this.frame = new Int16Array(FRAME_SAMPLES)
    this.filled = 0
  }

  process([input]) {
    const samples = input[0]
    if (!samples) return true
    for (const sample of samples) {
      this.frame[this.filled++] = Math.max(-1, Math.min(1, sample)) * 32767
      if (this.filled === FRAME_SAMPLES) {
        this.port.postMessage(this.frame.buffer, [this.frame.buffer])
        this.frame = new Int16Array(FRAME_SAMPLES)
        this.filled = 0
      }
    }
    return true
  }
}

registerProcessor('amadeus-capture', CaptureProcessor)
