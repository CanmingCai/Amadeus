// Browser side of server/browser_audio.py: microphone up, speech down.
//
// The page decides when audio is recorded: nothing leaves the browser until
// `capturing` is true. Recording requires a secure context (loopback or HTTPS)
// and `open()` must run inside a user gesture, or playback may stay muted.

const PLAYBACK_BUFFER_SECONDS = 0.15
// Speech peaks near 60% of full scale. The limiter lets it play louder than its
// peaks allow. The browser adds 1.71 dB of its own make-up gain for these
// settings (Web Audio specification); #applyVolume removes it again.
const LIMITER = { threshold: -3, knee: 0, ratio: 20, attack: 0.003, release: 0.1 }
const LIMITER_MAKEUP = 1.218

export class BrowserAudio {
  #volume

  /** @param {{url: string, volume?: number, onClose?: (reason: string) => void}} options */
  constructor({ url, volume = 2, onClose = () => {} }) {
    this.url = url
    this.#volume = volume
    this.onClose = onClose
    this.capturing = false
    this.sources = new Set()
    this.playhead = 0
  }

  async open() {
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      })
      const captureRate = await this.#connect()
      // The browser resamples the microphone to the context's rate.
      this.captureContext = new AudioContext({ sampleRate: captureRate })
      await this.captureContext.audioWorklet.addModule(new URL('browser_audio_capture.mjs', import.meta.url))
      const capture = new AudioWorkletNode(this.captureContext, 'amadeus-capture', {
        channelCount: 1, channelCountMode: 'explicit',
      })
      capture.port.onmessage = ({ data }) => {
        if (this.capturing && this.socket.readyState === WebSocket.OPEN) this.socket.send(data)
      }
      this.captureContext.createMediaStreamSource(this.stream).connect(capture)
      // Its output is silent; the connection keeps the worklet running.
      capture.connect(this.captureContext.destination)
      await this.captureContext.resume()
    } catch (error) {
      this.close()
      throw error
    }
  }

  /** Seconds of received speech that have not been played yet. */
  get bufferedSeconds() {
    return this.playbackContext ? Math.max(0, this.playhead - this.playbackContext.currentTime) : 0
  }

  /** Loudness factor for speech; 1 plays it as synthesized. Applies immediately. */
  get volume() { return this.#volume }

  set volume(value) {
    this.#volume = value
    this.#applyVolume()
  }

  /** Discard speech that has not been played yet. */
  flush() {
    for (const source of this.sources) source.stop()
    this.sources.clear()
    this.playhead = 0
  }

  close() {
    this.capturing = false
    this.flush()
    this.socket?.close()
    this.stream?.getTracks().forEach(track => track.stop())
    this.captureContext?.close()
    this.playbackContext?.close()
    this.captureContext = this.playbackContext = this.output = undefined
  }

  #applyVolume() {
    if (this.output) this.output.gain.value = this.#volume / LIMITER_MAKEUP
  }

  #connect() {
    return new Promise((resolve, reject) => {
      const socket = this.socket = new WebSocket(this.url)
      let ready = false
      socket.binaryType = 'arraybuffer'
      socket.onmessage = ({ data }) => {
        if (data instanceof ArrayBuffer) return this.#play(new Int16Array(data))
        const message = JSON.parse(data)
        if (message.type === 'ready') {
          ready = true
          resolve(message.capture_sample_rate)
        } else if (message.type === 'playback.start') {
          this.#startPlayback(message.sample_rate)
        } else if (message.type === 'playback.flush') {
          this.flush()
        }
      }
      socket.onclose = ({ code, reason }) => {
        const detail = reason || `code ${code}`
        if (!ready) reject(new Error(`audio connection refused: ${detail}`))
        else {
          this.close()
          this.onClose(detail)
        }
      }
    })
  }

  #startPlayback(sampleRate) {
    // A context at the speech rate joins consecutive buffers sample-exactly;
    // resampling each buffer on its own would click at every boundary.
    this.flush()
    this.playbackContext?.close()
    const context = this.playbackContext = new AudioContext({ sampleRate })
    this.output = context.createGain()
    this.#applyVolume()
    this.output.connect(new DynamicsCompressorNode(context, LIMITER)).connect(context.destination)
  }

  #play(pcm) {
    const context = this.playbackContext
    const buffer = context.createBuffer(1, pcm.length, context.sampleRate)
    const samples = buffer.getChannelData(0)
    for (let i = 0; i < pcm.length; i++) samples[i] = pcm[i] / 32767
    const source = context.createBufferSource()
    source.buffer = buffer
    source.connect(this.output)
    source.onended = () => this.sources.delete(source)
    if (this.playhead <= context.currentTime) {
      this.playhead = context.currentTime + PLAYBACK_BUFFER_SECONDS
    }
    source.start(this.playhead)
    this.playhead += buffer.duration
    this.sources.add(source)
  }
}
