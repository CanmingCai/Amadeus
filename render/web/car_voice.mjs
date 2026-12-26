// Hands-free conversation for the car page: server/remote_live.py speaks one
// turn per "listen", and this side asks for the next one when she has finished
// speaking. The microphone is only sent while the server is listening, so her
// own voice is not heard as an answer.
import { BrowserAudio } from './browser_audio.mjs'

const MOUTH_INTERVAL_MS = 33
// Same scale as StreamPlayer.volume_multiplier in tts/playback.py.
const MOUTH_GAIN = 3.75
// Guess: lets the end of her speech leave the cabin before the microphone opens.
const ECHO_TAIL_MS = 400
const MESSAGES = {
  rate_limited: '说得太频繁了，请稍等一分钟。',
  busy: '上一条还在回复中，请稍后再试。',
  transcribe_failed: '电脑上的语音识别没有成功。',
  chat_failed: '电脑上的模型没有回复。',
  speech_failed: '电脑没能合成语音，这次只有字幕。',
  live_failed: '这次对话出错了，请再试一次。',
}

export class CarVoice {
  #state = 'off'
  #audio
  #volume
  #on
  #timers = new Set()
  #shown = 0 // id of the sentence being spoken
  #captions = new Map()
  #warning = '' // stays up until she hears the next words
  #busyUntil = 0 // when the last received sentence ends, on performance.now()

  constructor({ url, volume, ...handlers }) {
    this.url = url
    this.#volume = volume
    this.#on = handlers
  }

  set volume(value) {
    this.#volume = value
    if (this.#audio) this.#audio.volume = value
  }

  /** The one conversation key: start, stop listening, or interrupt her. */
  async tap() {
    if (this.#state === 'connecting') return
    if (this.#state === 'off') return this.#connect()
    const wasListening = this.#state === 'listening'
    this.#audio.capturing = false
    this.#audio.discard()
    this.#endSpeech()
    this.#on.onCaption('')
    this.#ask(wasListening ? 'stop' : 'listen')
    this.#enter(wasListening ? 'ready' : 'thinking')
  }

  #enter(state, message = '') {
    this.#state = state
    this.#on.onState(state, message)
  }

  #ask(type) { this.#audio.send({ type }) }

  async #connect() {
    this.#enter('connecting')
    if (!navigator.mediaDevices) {
      return this.#enter('off', '这个浏览器不允许网页使用麦克风。')
    }
    const audio = this.#audio = new BrowserAudio({
      url: this.url, volume: this.#volume,
      onMessage: message => this.#receive(message),
      onClose: (_reason, code) => this.#disconnected(code),
    })
    try {
      await audio.open()
    } catch (error) {
      this.#audio = undefined
      if (error.name === 'NotAllowedError') return this.#enter('off', '没有拿到麦克风权限。')
      if (error.name === 'NotFoundError') return this.#enter('off', '没有找到麦克风。')
      console.warn('[CarVoice] connection failed:', error)
      // A refused socket does not say why; the status route does.
      const status = await fetch('/api/status', { cache: 'no-store' }).catch(() => null)
      if (status?.status === 401) return this.#on.onLoginRequired()
      return this.#enter('off', '连接不上电脑，请检查网络后重试。')
    }
    this.#ask('listen')
  }

  #disconnected(code) {
    this.#audio = undefined
    this.#endSpeech()
    if (code === 4401) this.#on.onLoginRequired()
    else if (code === 4001) this.#enter('off', '另一个页面接管了对话。')
    else this.#enter('off', '语音连接断开了，点“对话”重新连接。')
  }

  #receive(message) {
    switch (message.type) {
      case 'listening':
        this.#audio.capturing = true
        this.#enter('listening', this.#warning)
        break
      case 'thinking':
        this.#audio.capturing = false
        this.#enter('thinking')
        break
      case 'heard':
        this.#warning = ''
        this.#on.onHeard(message.text)
        break
      case 'sentence': this.#schedule(message); break
      case 'subtitle':
        this.#captions.set(message.id, message.subtitle)
        if (this.#shown === message.id) this.#caption(message.id)
        break
      case 'turn.end': this.#finish(message); break
    }
  }

  // Its audio follows this message and joins the end of what is queued.
  #schedule({ id, seconds, text, subtitle, intent }) {
    const now = performance.now()
    const start = Math.max(this.#busyUntil, now + this.#audio.bufferedSeconds * 1000)
    // Without speech, leave time to read the caption.
    this.#busyUntil = start + (seconds * 1000 || 1500 + text.length * 150)
    if (subtitle) this.#captions.set(id, subtitle)
    this.#later(start - now, () => {
      if (this.#state !== 'speaking') {
        this.#enter('speaking')
        this.#every(MOUTH_INTERVAL_MS, () =>
          this.#on.onMouth(Math.min(1, this.#audio.level * MOUTH_GAIN)))
      }
      this.#shown = id
      this.#on.onSpeak(intent)
      this.#caption(id)
    })
  }

  #caption(id) {
    const text = this.#captions.get(id)
    if (text) this.#on.onCaption(text, Math.max(1500, this.#busyUntil - performance.now() + 1000))
  }

  #finish({ reason, error }) {
    this.#audio.capturing = false
    const wait = () => {
      const left = Math.max(this.#busyUntil - performance.now(), this.#audio.bufferedSeconds * 1000)
      if (left > 0) return this.#later(left, wait)
      this.#endSpeech()
      if (reason === 'no_speech') return this.#enter('ready', '没有听到说话，点“对话”继续。')
      if (error && error !== 'speech_failed') return this.#enter('ready', MESSAGES[error])
      this.#warning = MESSAGES[error] ?? ''
      this.#enter('thinking', this.#warning)
      this.#later(ECHO_TAIL_MS, () => this.#ask('listen'))
    }
    wait()
  }

  #endSpeech() {
    for (const cancel of this.#timers) cancel()
    this.#timers.clear()
    this.#captions.clear()
    this.#shown = this.#busyUntil = 0
    if (this.#state === 'speaking') this.#on.onQuiet()
  }

  #later(ms, run) {
    const cancel = () => clearTimeout(timer)
    const timer = setTimeout(() => { this.#timers.delete(cancel); run() }, ms)
    this.#timers.add(cancel)
  }

  #every(ms, run) {
    const timer = setInterval(run, ms)
    this.#timers.add(() => clearInterval(timer))
  }
}
