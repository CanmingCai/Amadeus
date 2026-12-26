// Browser side of server/browser_audio.py and server/remote_live.py: microphone
// up, speech down.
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
  #discarding = false

  /**
   * @param {{url: string, volume?: number, onClose?: (reason: string, code: number) => void,
   *          onMessage?: (message: {type: string}) => void}} options
   *   `onMessage` receives the control messages that this class does not handle.
   */
  constructor({ url, volume = 2, onClose = () => {}, onMessage = () => {} }) {
    this.url = url
    this.#volume = volume
    this.onClose = onClose
    this.onMessage = onMessage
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

  /** RMS level, 0 to 1, of the speech playing right now, before `volume`. */
  get level() {
    if (!this.meter) return 0
    const samples = new Float32Array(this.meter.fftSize)
    this.meter.getFloatTimeDomainData(samples)
    return Math.sqrt(samples.reduce((sum, sample) => sum + sample * sample, 0) / samples.length)
  }

  send(message) { this.socket.send(JSON.stringify(message)) }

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

  /** Like flush(), and also drop what is still on its way, up to the server's flush. */
  discard() {
    this.flush()
    this.#discarding = true
  }

  close() {
    this.capturing = false
    this.flush()
    this.socket?.close()
    this.stream?.getTracks().forEach(track => track.stop())
    this.captureContext?.close()
    this.playbackContext?.close()
    this.captureContext = this.playbackContext = this.output = this.meter = undefined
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
        if (data instanceof ArrayBuffer) {
          if (!this.#discarding) this.#play(new Int16Array(data))
          return
        }
        const message = JSON.parse(data)
        if (message.type === 'ready') {
          ready = true
          resolve(message.capture_sample_rate)
        } else if (message.type === 'playback.start') {
          this.#startPlayback(message.sample_rate)
        } else if (message.type === 'playback.flush') {
          this.#discarding = false
          this.flush()
        } else if (!this.#discarding) {
          this.onMessage(message)
        }
      }
      socket.onclose = ({ code, reason }) => {
        const detail = reason || `code ${code}`
        if (!ready) reject(new Error(`audio connection refused: ${detail}`))
        else {
          this.close()
          this.onClose(detail, code)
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
    this.meter = new AnalyserNode(context, { fftSize: 512 })
    this.meter.connect(this.output)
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
    source.connect(this.meter)
    source.onended = () => this.sources.delete(source)
    if (this.playhead <= context.currentTime) {
      this.playhead = context.currentTime + PLAYBACK_BUFFER_SECONDS
    }
    source.start(this.playhead)
    this.playhead += buffer.duration
    this.sources.add(source)
  }
}
