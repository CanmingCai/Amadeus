// Minimal voice page: one tap records one utterance, the reply is spoken here.
// Chat and recognition use the main /ws protocol; audio uses /audio/ws.
import { BrowserAudio } from './browser_audio.mjs'

const talk = document.getElementById('talk')
const stop = document.getElementById('stop')
const statusLine = document.getElementById('status')
const log = document.getElementById('log')
const volume = document.getElementById('volume')
const VOLUME_KEY = 'amadeus.browserVoice.volume'

let control, audio, sessionId, reply
let turnId = ''
let recording = false
const pending = new Map()

function applyVolume() {
  document.getElementById('volume-value').textContent = `${Math.round(volume.value * 100)}%`
  if (audio) audio.volume = Number(volume.value)
}

const showStatus = text => { statusLine.textContent = text }

function addLine(kind, text) {
  const line = document.createElement('p')
  line.className = kind
  line.textContent = text
  log.append(line)
  log.scrollTop = log.scrollHeight
  return line
}

function request(method, params = {}) {
  const id = crypto.randomUUID()
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject })
    control.send(JSON.stringify({ type: 'req', id, method, params }))
  })
}

function setRecording(value) {
  recording = value
  if (audio) audio.capturing = value
  talk.textContent = value ? '正在听…' : '点一下说话'
}

const events = {
  'asr.status': ({ status, source, error }) => {
    if (!recording) return
    if (status === 'loading') showStatus('正在加载语音识别模型…')
    else if (status === 'listening' && source === 'browser') showStatus('请说话，说完停顿一下即可。')
    else if (status === 'idle' && source === 'browser') {
      setRecording(false)
      showStatus('没有听到语音，请再试一次。')
    } else if (status === 'error') {
      setRecording(false)
      showStatus(`语音识别不可用：${error}`)
    }
  },
  'asr.recognized': async ({ text, source }) => {
    // Other sources are routed to chat by their own surfaces.
    if (source !== 'browser' || !recording) return
    setRecording(false)
    addLine('user', text)
    turnId = crypto.randomUUID()
    reply = addLine('assistant', '…')
    showStatus('正在思考…')
    await request('chat.send', { text, turn_id: turnId, session_id: sessionId, source: 'browser_voice' })
  },
  'chat.token': ({ token, turn_id }) => { if (turn_id === turnId) reply.textContent = token },
  'chat.complete': ({ full_text, turn_id }) => { if (turn_id === turnId) reply.textContent = full_text },
  'chat.error': ({ error, turn_id }) => { if (turn_id === turnId) showStatus(`回复失败：${error}`) },
  'tts.sentence_start': () => { if (!recording) showStatus('正在说话…') },
  'tts.turn_complete': () => { if (!recording) showStatus('可以继续说话。') },
}

function connectControl(url) {
  return new Promise((resolve, reject) => {
    control = new WebSocket(url)
    control.onopen = resolve
    control.onmessage = ({ data }) => {
      const { type, id, method, params } = JSON.parse(data)
      if (type === 'evt') return Promise.resolve(events[method]?.(params)).catch(fail)
      const waiter = pending.get(id)
      pending.delete(id)
      if (params.error) waiter?.reject(new Error(params.error))
      else waiter?.resolve(params)
    }
    control.onclose = ({ code, reason }) => {
      const error = new Error(`后端连接已断开（${reason || code}）`)
      reject(error)
      for (const waiter of pending.values()) waiter.reject(error)
      pending.clear()
      if (audio) disconnect(error.message)
    }
  })
}

function disconnect(message) {
  const [oldAudio, oldControl] = [audio, control]
  audio = control = undefined
  oldAudio?.close()
  oldControl?.close()
  recording = false
  stop.disabled = true
  talk.textContent = '连接语音'
  showStatus(message)
}

function fail(error) { showStatus(`出错了：${error.message}`) }

async function connect() {
  if (!navigator.mediaDevices) throw new Error('这个页面不能使用麦克风，需要 127.0.0.1 或 HTTPS 地址')
  const base = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}`
  showStatus('正在连接…')
  await connectControl(`${base}/ws`)
  audio = new BrowserAudio({ url: `${base}/audio/ws`, volume: Number(volume.value), onClose: reason => disconnect(`语音连接已断开（${reason}）`) })
  await audio.open()
  const { current_session_id: current } = await request('session.list')
  sessionId = current || (await request('session.create')).current_session_id
  stop.disabled = false
  setRecording(false)
  showStatus('已连接。点一下按钮，然后说话。')
}

// Silences the reply; keeps whatever work it started running.
async function interrupt() {
  audio.flush()
  const { accumulated_text = '' } = await request('chat.abort', { turn_id: turnId, stop_execution: false })
  await request('tts.interrupt', {
    annotate_history: true, source: 'browser_voice', turn_id: turnId, accumulated_text,
  })
}

async function record() {
  if (turnId) await interrupt()
  turnId = ''
  setRecording(true)
  const result = await request('asr.start', { source: 'browser', one_shot: true })
  if (result.status !== 'listening') {
    setRecording(false)
    showStatus(result.error || `麦克风正被其他功能使用（${result.status}）`)
  }
}

talk.onclick = async () => {
  talk.disabled = true
  try {
    if (!audio) await connect()
    else if (!recording) await record()
  } catch (error) {
    if (!sessionId || !audio) disconnect(`连接失败：${error.message}`)
    else { setRecording(false); fail(error) }
  } finally {
    talk.disabled = false
  }
}

stop.onclick = async () => {
  try {
    if (recording) {
      setRecording(false)
      await request('asr.stop', { source: 'browser' })
    } else if (turnId) await interrupt()
    showStatus('已停止。')
  } catch (error) { fail(error) }
}

volume.value = localStorage.getItem(VOLUME_KEY) ?? volume.value
volume.oninput = () => {
  localStorage.setItem(VOLUME_KEY, volume.value)
  applyVolume()
}
applyVolume()
