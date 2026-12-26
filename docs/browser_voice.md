# Browser voice (experimental)

A browser page on the backend computer can replace its microphone and speaker.
Recognition, chat, synthesis and playback order are unchanged, so any configured
ASR and TTS backend works, including local Qwen3-ASR and GPT-SoVITS.

## Try it

1. Start the backend without Electron, from the repository root:
   `uv run --locked --no-sync python -m server.app --port 17777`
2. In Chrome or Edge on the same computer, open
   `http://127.0.0.1:17777/render/web/browser_voice.html`.
   Use `127.0.0.1`, not `localhost`; the backend's origin check accepts only the former.
3. Select 连接语音 and allow the microphone. Then tap once per utterance.
   Tapping while she speaks interrupts the reply.

A backend owned by the Electron app requires its per-launch credential, so this
page cannot connect to it. The endpoint stays on loopback behind the same origin,
credential and readiness checks as `/ws`. It does not add remote access; the car
page talks through the separate [remote entry](remote_access.md) instead.

## Behaviour

- While a page is connected, its microphone and speaker are used for every voice
  feature. The local microphone is closed and the local speaker is silent.
- The newest page wins; the previous one is closed with code 4001.
- When the page disconnects, its reply stops and local audio returns. The local
  microphone reopens only when a local feature next listens.
- Microphone audio leaves the page only while an utterance is being recorded.
- Speech plays at twice its synthesized level through a limiter, because
  a car browser played test sounds quietly. The 语音音量 slider covers 50% to 400% and is remembered per browser;
  in `browser_audio.mjs` it is the `volume` option and property.
- A quiet microphone keeps its level. While VAD is available, silence is judged
  relative to the loudest part of the utterance, so soft syllables do not end it.
- Echo cancellation is the browser's. Speaking over a reply does not interrupt it
  here: the barge-in detector depends on the local speaker's timing.

## Protocol

`/audio/ws` carries mono PCM16 little-endian binary messages: 16 kHz microphone
audio up, speech down at the announced rate. The server also sends JSON text:
`ready` (`capture_sample_rate`), `playback.start` (`sample_rate`) and
`playback.flush` (discard unplayed audio). Chat and recognition use `/ws`:
`asr.start` with `source: "browser"`, `one_shot: true`, then `asr.recognized`,
then `chat.send`. `render/web/browser_audio.mjs` is the reusable client.

## Limits

- Recording needs a secure context: loopback, or HTTPS elsewhere.
- Firefox does not resample a microphone into a 16 kHz `AudioContext`; use a
  Chromium-based browser.
- Local models need a GPU for conversation. With Qwen3-ASR 0.6B and GPT-SoVITS v3
  on a 4-core CPU, about 15 s passed between the end of speech and the first sound.
- Without VAD, fixed thresholds start and end an utterance, and a very quiet
  microphone may never start one. Lower `ASR_ENERGY_START_RMS` (default 0.02) and
  `ASR_ENERGY_END_RMS` (default 0.008) together in that case.
- This page has not run in a Tesla. A separate check page did, on Chromium 155: the
  microphone worked, but its recording peaked at 9% of full scale and playback was quiet.
  Raising playback close to full scale fixed that, with the microphone closed first.
  This page keeps the microphone open while it plays; whether the car then lowers
  its speakers is unknown.
