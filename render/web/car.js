/**
 * In-car browser host for the desktop scene and character.
 *
 * renderer.js owns the character and wallpaper_scene.js owns the scene. This
 * file owns only the touch controls and how the two are fed: assets, bootstrap
 * and live events all come from the origin that served the page. Behind the
 * remote login, car_voice.mjs adds the conversation.
 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const stage = $("stage"), notice = $("notice"), subtitle = $("subtitle");

  const SCRIPTS = [
    "vendor/pixi.min.js", "vendor/pixi-basis-ktx2.global.js",
    "live2d_character.js", "model_character.js", "render_budget.js", "frame_store.js",
    "texture_cache.js", "frame_texture_backend.js", "renderer.js", "wallpaper_scene.js",
  ];
  // Estimates until the page is measured in the car. The renderer reads them
  // from the query string, so any of them can be overridden in the address.
  const RENDER_DEFAULTS = {
    // Without video every pose is its own ~0.4 MB texture, so ask for fewer.
    renderMaxFps: "VideoDecoder" in window ? "30" : "12",
    renderMaxResolution: "1",
    renderTextureSampling: "1",
    wallpaperSubtitle: "0", // Its text is sized for a desktop; the page has its own.
  };
  // The computer monitor in the wallpaper art, in image pixels.
  const MONITOR_RECT = [500, 125, 690, 565];
  const EXPRESSION_MS = 6000;
  const SUBTITLE_MS = 15000;

  // The renderer's own socket replays file:// frame lists meant for Electron.
  window.__DISABLE_RENDERER_WS__ = true;

  function setNotice(text) {
    notice.textContent = text || "";
    notice.hidden = !text;
  }

  function setKey(id, text, pressed) {
    $(id).querySelector("span").textContent = text;
    if (pressed !== undefined) $(id).setAttribute("aria-pressed", String(pressed));
  }

  // ---- Controls ----

  let captionsOn = true, subtitleTimer = 0;

  function setSubtitle(text, durationMs = SUBTITLE_MS) {
    subtitle.textContent = String(text || "").trim();
    subtitle.hidden = !captionsOn || !subtitle.textContent;
    clearTimeout(subtitleTimer);
    if (subtitle.textContent) subtitleTimer = setTimeout(() => setSubtitle(""), durationMs);
    window.wallpaperApp?.setSubtitle(text); // Counts as activity for the scene.
  }

  // The keys stay disabled until there is a scene for them to act on.
  function bindControls(calls) {
    const app = window.wallpaperApp;
    for (const id of ["view", "motion", "captions"]) $(id).disabled = false;

    let closeUp = true;
    const applyView = () => {
      app.scene.setFocusRect(closeUp ? MONITOR_RECT : null);
      setKey("view", closeUp ? "近景" : "全景", closeUp);
    };
    $("view").onclick = () => { closeUp = !closeUp; applyView(); };
    applyView();

    let moving = true;
    $("motion").onclick = () => {
      moving = !moving;
      app.setIdleAnimation(moving);
      setKey("motion", moving ? "开" : "关", moving);
    };

    // Offer only the expressions the installed pack can play.
    const graph = calls.find((call) => call.method === "loadSpriteForgeGraph")?.args[0];
    if (graph) {
      const labels = new Set(graph.graph.nodes.map((node) => node.label));
      const entries = graph.config.emotionEntryByIntent;
      const expressions = [
        ["严肃", "speaking_trans"], ["微笑", entries.smile], ["害羞", entries.shy],
        ["惊讶", entries.surprise], ["生气", entries.angry], ["难过", entries.sad],
      ].filter(([, label]) => labels.has(label));
      let next = 0, releaseTimer = 0;
      $("expression").disabled = expressions.length === 0;
      $("expression").onclick = () => {
        const [name, label] = expressions[next++ % expressions.length];
        app.wake(); // She may be out of the foreground in an ambient scene.
        app.triggerCharacterIntent(label);
        setKey("expression", name);
        clearTimeout(releaseTimer);
        releaseTimer = setTimeout(() => {
          app.releaseCharacter();
          setKey("expression", "待机");
        }, EXPRESSION_MS);
      };
    }
  }

  $("captions").onclick = () => {
    captionsOn = !captionsOn;
    subtitle.hidden = !captionsOn || !subtitle.textContent;
    setKey("captions", captionsOn ? "开" : "关", captionsOn);
  };

  if (document.fullscreenEnabled) {
    $("fullscreen").hidden = false;
    $("fullscreen").onclick = () => {
      const change = document.fullscreenElement
        ? document.exitFullscreen() : document.documentElement.requestFullscreen();
      change.catch((error) => console.warn("[Car] fullscreen refused:", error));
    };
    document.addEventListener("fullscreenchange", () =>
      setKey("fullscreen", document.fullscreenElement ? "退出" : "进入"));
  }

  // ---- Live events ----

  function connect() {
    const url = new URL("/ws", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const app = window.wallpaperApp;
    const handlers = {
      "render.emotion": (p) => app.setEmotion(p.emotion),
      "render.speaking": (p) => app.setSpeaking(p.speaking),
      "render.mouth": (p) => app.setMouth(p.value),
      "render.subtitle": (p) => setSubtitle(p.text),
      "render.character_intent": (p) => app.triggerCharacterIntent(p.label, p),
      "render.character_release": (p) => app.releaseCharacter(p),
    };
    let retryMs = 2000;
    (function open() {
      const socket = new WebSocket(url.href);
      socket.onopen = () => { retryMs = 2000; $("link").textContent = "已连接"; };
      socket.onmessage = (event) => {
        const message = JSON.parse(event.data);
        if (message.type === "evt") handlers[message.method]?.(message.params || {});
      };
      socket.onclose = () => {
        $("link").textContent = "仅画面";
        app.setSpeaking(false); // The end of an interrupted sentence will not arrive.
        setTimeout(open, retryMs);
        retryMs = Math.min(retryMs * 2, 30000);
      };
    })();
  }

  // ---- Conversation, only behind the remote login ----

  const TALK_KEYS = {
    off: "开始", connecting: "正在连接", ready: "继续", listening: "正在听",
    thinking: "正在想", speaking: "打断",
  };
  const VOLUMES = [1, 2, 3, 4];

  async function bindConversation(path) {
    const { CarVoice } = await import("./car_voice.mjs");
    const app = window.wallpaperApp;
    const url = new URL(path, window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";

    // Shared with browser_voice.mjs.
    const VOLUME_KEY = "amadeus.browserVoice.volume";
    let volume = Number(localStorage.getItem(VOLUME_KEY)) || 2;
    const showVolume = () => setKey("volume", `${Math.round(volume * 100)}%`);
    showVolume();

    const voice = new CarVoice({
      url: url.href, volume,
      onState: (state, message) => {
        $("talk").dataset.state = state;
        setKey("talk", TALK_KEYS[state]);
        $("link").textContent = state === "off" ? "语音未连接" : "语音已连接";
        setNotice(message);
      },
      onHeard: (text) => setSubtitle(`“${text}”`),
      onCaption: setSubtitle,
      onSpeak: (intent) => {
        app.wake(); // She may be out of the foreground in an ambient scene.
        if (intent) app.triggerCharacterIntent(intent.label, intent);
        app.setSpeaking(true);
      },
      onMouth: (value) => app.setMouth(value),
      onQuiet: () => {
        app.setSpeaking(false);
        app.setMouth(0);
        app.releaseCharacter({ presentation_handoff: "after_speech" });
      },
      onLoginRequired: () => window.location.assign("/"),
    });
    $("talk").onclick = () => voice.tap();
    $("volume").onclick = () => {
      volume = VOLUMES.find((value) => value > volume) ?? VOLUMES[0];
      localStorage.setItem(VOLUME_KEY, volume);
      voice.volume = volume;
      showVolume();
    };
    $("leave").onclick = () => window.location.assign("/");
    $("link").textContent = "语音未连接";
    for (const id of ["talk", "volume", "leave"]) $(id).hidden = false;
  }

  // ---- Start ----

  function applyRenderDefaults() {
    const url = new URL(window.location.href);
    for (const [name, value] of Object.entries(RENDER_DEFAULTS)) {
      if (!url.searchParams.has(name)) url.searchParams.set(name, value);
    }
    window.history.replaceState(null, "", url);
  }

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "./" + src;
      script.onload = resolve;
      script.onerror = () => reject(new Error("Script failed to load: " + src));
      document.head.appendChild(script);
    });
  }

  // The renderer cancels a texture once its moment has passed. On a slow link
  // that would discard almost every download, so let each one that has started
  // finish into the browser cache: the next loop of the clip plays from there.
  function keepTextureDownloads() {
    const MAX_RUNNING = 3; // Leaves connections free for video and live events.
    const adapter = window.PIXI.settings.ADAPTER, direct = adapter.fetch;
    const running = new Map();
    let waiting = [];

    const pump = () => {
      while (waiting.length && running.size < MAX_RUNNING) {
        const { url, init, resolve, reject } = waiting.shift();
        const job = fetch(url, { headers: init.headers, cache: "force-cache" })
          .then(async (response) => ({ response, bytes: await response.arrayBuffer() }))
          .finally(() => { running.delete(url); pump(); });
        running.set(url, job);
        job.then(resolve, reject);
      }
    };
    adapter.fetch = (url, init) => {
      if (!/\.ktx2\?v=/.test(url)) return direct(url, init);
      return new Promise((resolve, reject) => {
        const request = { url, init, resolve, reject };
        init.signal.addEventListener("abort", () => {
          waiting = waiting.filter((other) => other !== request);
          reject(init.signal.reason);
        }, { once: true });
        if (running.has(url)) running.get(url).then(resolve, reject);
        else { waiting.push(request); pump(); }
      }).then(({ response, bytes }) => new Response(bytes, response));
    };
  }

  function watchFirstFrame() {
    setNotice("正在加载角色…");
    const poll = setInterval(() => {
      if (window.renderApp._sprite.sprite.texture.width <= 1) return;
      clearInterval(poll);
      if (notice.textContent === "正在加载角色…") setNotice("");
    }, 250);
  }

  async function start() {
    const response = await fetch("/car/scene.json", { cache: "no-store" });
    if (!response.ok) throw new Error("Scene bootstrap failed: " + response.status);
    const scene = await response.json();
    // Shown through the transparent canvas until, or instead of, WebGL output.
    stage.style.backgroundImage = `url("${scene.backgroundUrl}")`;

    applyRenderDefaults();
    for (const src of SCRIPTS) await loadScript(src);
    if (!window.renderApp) {
      setNotice("此浏览器无法使用 WebGL，只能显示静态背景。");
      return;
    }
    keepTextureDownloads();
    window.addEventListener("amadeus-character-status", ({ detail }) => {
      const mode = detail.diagnostic?.frame_source?.mode;
      $("source").textContent = !scene.characterInstalled ? "无角色素材"
        : mode === "video" ? "视频画面" : "静态贴图";
    });
    for (const { method, args } of scene.calls) window.wallpaperApp[method](...args);
    bindControls(scene.calls);
    if (scene.characterInstalled) watchFirstFrame();
    else setNotice("没有可用的角色素材包，目前只显示场景。");
    if (scene.live) await bindConversation(scene.live);
    else connect();
  }

  $("start").onclick = () => {
    $("gate").remove();
    start().catch((error) => {
      console.error("[Car]", error);
      setNotice("画面加载失败，请检查连接后刷新页面。");
    });
  };
})();
