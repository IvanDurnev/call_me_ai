const body = document.body;
let websocketUrl = body.dataset.websocketUrl;
let realtimeProvider = body.dataset.realtimeProvider || "openai";
let characterSlug = body.dataset.characterSlug;
let characterName = body.dataset.characterName;
let characterDescription = body.dataset.characterDescription || "";
const startedFrom = body.dataset.startedFrom || "web";
const isMaxMiniapp = startedFrom === "max-miniapp";
const maxCallAvailabilityUrl = body.dataset.callAvailabilityUrl;
const maxPlatform = window.WebApp?.platform;
const maxMicrophonePermissions = isMaxMiniapp && (
  maxPlatform === "android" || maxPlatform === "web" ||
  (!maxPlatform && /Android/i.test(navigator.userAgent) && typeof window.WebViewHandler?.postEvent === "function")
) ? window.WebApp?.PermissionsManager : null;
const MAX_BUSY_MESSAGE = "Линия сейчас занята";
const appUserId = Number(body.dataset.appUserId || 0) || null;
let callAccessAvailable = body.dataset.callAccessAvailable === "true";

const logNode = document.getElementById("call-log");
const callWaveNode = document.getElementById("call-wave");
const micButton = document.getElementById("mic-btn");
const callPlansLink = document.getElementById("call-plans-link");
const maxMicSettingsButton = document.getElementById("max-mic-settings");
const connectionState = document.getElementById("connection-state");
const statusDot = document.getElementById("status-dot");
const callTimerNode = document.getElementById("call-timer");
const webCharactersNode = document.getElementById("web-characters-data");
const webChatTitleNode = document.getElementById("web-chat-title");
const webChatAvatarNode = document.getElementById("web-chat-avatar");
const webChatAvatarImageNode = document.getElementById("web-chat-avatar-image");
const webChatAvatarFallbackNode = document.getElementById("web-chat-avatar-fallback");
const webCharacterCardNodes = Array.from(document.querySelectorAll("[data-character-card]"));
const webChatInputNode = document.getElementById("web-chat-input");
const webChatSendNode = document.getElementById("web-chat-send");
const webChatSearchToggleNode = document.getElementById("web-chat-search-toggle");
const webChatSearchNode = document.getElementById("web-chat-search");
const webChatSearchInputNode = document.getElementById("web-chat-search-input");
const webChatSearchClearNode = document.getElementById("web-chat-search-clear");
const webChatBackNode = document.getElementById("web-chat-back");
const webCallIconGlyphNode = document.getElementById("web-call-icon-glyph");

const tg = window.Telegram?.WebApp;
if (tg) {
  tg.ready();
  tg.expand();
}

let socket;
let audioContext;
let mediaStream;
let mediaSource;
let processorNode;
let monitorGain;
let currentSource;
let assistantGainNode;
let assistantCompressorNode;
let speaking = false;
let micEnabled = false;
let awaitingResponse = false;
let manuallyClosed = false;
let callActive = false;
let connecting = false;
let requestingMicrophone = false;
let maxMicInitialization;
let refreshMaxMicPermissions = false;
let maxMicIssue;
let checkingCallAvailability = false;
let connectionStateVersion = 0;
let callQueued = false;
let queueTimedOut = false;
let callConnectedRequest = null;
let bufferedAudioMs = 0;
let turnPrimed = false;
let cancelInFlight = false;
let assistantResponseActive = false;
let responseRequested = false;
let cancelPendingOnCreate = false;
let commitPending = false;
let pendingResponseAfterCommit = false;
let pendingAutoEnd = false;
let speechFrameCount = 0;
let silenceStartedAt = 0;
let interruptLoggedAt = 0;
let callStartedAt = null;
let callTimerInterval = null;
let callBudgetTimeout = null;
let callEndReason = null;
let providerInputSampleRate = realtimeProvider !== "openai" ? 16000 : 24000;
let providerOutputSampleRate = realtimeProvider === "elevenlabs" ? 16000 : 24000;
let callSessionId = null;
let providerConversationId = null;
let finishingCallSession = false;
let localConversationLog = [];
const playbackQueue = [];
const CALL_END_PATTERNS = [
  /\b(пока|прощай|прощайте|до свидания|до встречи|до скорого)\b/,
  /\b(все|всё)[,.! ]*(разговор|достаточно|хватит|закончен|закончим)\b/,
  /\b(давай|давайте)\s+(закончим|заканчивать|завершим|завершать)\b/,
  /\b(можно|давай|давайте)\s+(закончить|завершить)\s+(разговор|звонок)\b/,
  /\b(мне пора|нам пора|пора идти|пора спать)\b/,
  /\b(я (?:пош[её]л|ухож[уы]|отключаюсь)|мне нужно идти)\b/,
];
const SPEECH_THRESHOLD = 0.035;
const INTERRUPT_THRESHOLD = 0.05;
const START_SPEECH_FRAMES = Math.max(1, Number(body.dataset.startSpeechFrames || 2));
const INTERRUPT_SPEECH_FRAMES = 3;
const END_SPEECH_MS = Math.max(250, Number(body.dataset.endSpeechMs || 550));
const MIN_TURN_AUDIO_MS = Math.max(120, Number(body.dataset.minTurnAudioMs || 160));
const AUDIO_MODE = body.dataset.audioMode || "default";
const IS_MOBILE_BROWSER = /Android|iPhone|iPad|iPod|Mobile|Windows Phone|IEMobile|Opera Mini/i
  .test(navigator.userAgent || "");
// MAX can present a desktop-like user agent on touch devices.
const ENABLE_MOBILE_LOUDNESS = IS_MOBILE_BROWSER ||
  (isMaxMiniapp && navigator.maxTouchPoints > 0 && window.matchMedia("(pointer: coarse)").matches);
const MOBILE_OUTPUT_GAIN = Math.max(1, Math.min(6, Number(body.dataset.mobileOutputGain || 3.8)));
const DESKTOP_OUTPUT_GAIN = Math.max(0.5, Math.min(2, Number(body.dataset.desktopOutputGain || 1)));
const OUTPUT_GAIN = ENABLE_MOBILE_LOUDNESS ? MOBILE_OUTPUT_GAIN : DESKTOP_OUTPUT_GAIN;
const TARGET_PLAYBACK_RMS = 0.26;
const MAX_ADAPTIVE_BOOST = 10;
const INTERRUPT_LOG_COOLDOWN_MS = 1500;
const CHUNK_FADE_MS = 0.008;
let playbackCursorTime = 0;
const WAVE_BAR_COUNT = 20;
let waveAnimationFrame = null;
let waveBars = [];
let wavePhase = 0;
let micLevel = 0;
let micLevelTarget = 0;
let assistantLevel = 0;
let assistantLevelTarget = 0;
let ringbackActive = false;
let ringbackTimeouts = [];
const webCharacters = parseWebCharacters();
const WEB_CHAT_STORAGE_KEY = "call_me_ai.web_chat_histories.v1";
const webChatHistories = loadWebChatHistories();
let webChatSending = false;
let webChatSendingSlug = null;
let chatSyncClient = null;
let chatSyncRevision = -1;
let remoteTypingSlugs = new Set();
let webChatSendError = "";
let legacyChatHistories = null;
let legacyImportRunning = false;
const hasWebTextChat = Boolean(webChatInputNode);
let webCallHistory = [];
let webCallHistoryError = "";
let webChatSearchQuery = "";
const mobileWebChatMedia = window.matchMedia("(max-width: 920px)");

function parseWebCharacters() {
  if (!webCharactersNode?.textContent) {
    return [];
  }
  try {
    const payload = JSON.parse(webCharactersNode.textContent);
    return Array.isArray(payload) ? payload : [];
  } catch {
    return [];
  }
}

function defaultChatHistory(character) {
  return [
    {
      role: "assistant",
      text: `Привет! Я ${character?.name || "герой"}. Чем помочь?`,
    },
  ];
}

function normalizeStoredHistory(items) {
  if (!Array.isArray(items)) {
    return [];
  }
  return items
    .filter((item) => item && typeof item === "object")
    .map((item) => ({
      role: String(item.role || "").trim().toLowerCase(),
      text: String(item.text || "").trim(),
    }))
    .filter((item) => ["user", "assistant"].includes(item.role) && item.text);
}

function loadWebChatHistories() {
  return new Map(webCharacters.map(item => [item.slug, defaultChatHistory(item)]));
}

function persistWebChatHistories() {
  // Server history is authoritative. The old unscoped browser cache is only
  // read by the explicit import action, never overwritten or auto-assigned.
}

function currentWebChatHistory() {
  if (!webChatHistories.has(characterSlug)) {
    const currentCharacter = webCharacters.find((item) => item.slug === characterSlug);
    webChatHistories.set(characterSlug, defaultChatHistory(currentCharacter));
  }
  return webChatHistories.get(characterSlug) || [];
}

function setIdleConnectionState() {
  if (!hasWebTextChat || callActive || connecting) {
    return;
  }
  setConnectionState((webChatSendingSlug === characterSlug || remoteTypingSlugs.has(characterSlug)) ? "печатает..." : "", false);
}

function closeWebChatSearch({ keepQuery = false } = {}) {
  if (!webChatSearchNode) {
    return;
  }
  webChatSearchNode.hidden = true;
  if (!keepQuery) {
    webChatSearchQuery = "";
    if (webChatSearchInputNode) {
      webChatSearchInputNode.value = "";
    }
    renderWebChatIntro();
  }
}

function openWebChatSearch() {
  if (!webChatSearchNode) {
    return;
  }
  webChatSearchNode.hidden = false;
  webChatSearchInputNode?.focus();
  webChatSearchInputNode?.select();
}

function openMobileWebChat() {
  if (!mobileWebChatMedia.matches) {
    return;
  }
  body.classList.add("web-mobile-chat-open");
}

function closeMobileWebChat() {
  if (!mobileWebChatMedia.matches) {
    return;
  }
  body.classList.remove("web-mobile-chat-open");
}

function syncMobileWebLayout() {
  if (!mobileWebChatMedia.matches) {
    body.classList.remove("web-mobile-chat-open");
  }
}

function scrollChatToBottom() {
  if (!logNode) {
    return;
  }
  const scrollContainer = logNode.parentElement;
  if (!scrollContainer) {
    return;
  }
  requestAnimationFrame(() => {
    scrollContainer.scrollTop = scrollContainer.scrollHeight;
  });
}

function setCurrentWebChatHistory(messages, slug = characterSlug) {
  webChatHistories.set(slug, normalizeStoredHistory(messages));
  persistWebChatHistories();
}

async function loadWebCallHistory() {
  if (!hasWebTextChat) return;
  let changed = false;
  try {
    const response = await fetch("/api/web/calls", { cache: "no-store" });
    const payload = await response.json();
    if (!response.ok || !payload.ok) {
      throw new Error(payload.error || "Не удалось загрузить историю звонков.");
    }
    changed = Boolean(webCallHistoryError) || JSON.stringify(webCallHistory) !== JSON.stringify(payload.calls || []);
    webCallHistory = payload.calls || [];
    webCallHistoryError = "";
  } catch (error) {
    const message = error instanceof Error ? error.message : "Не удалось загрузить историю звонков.";
    changed = webCallHistoryError !== message;
    webCallHistoryError = message;
  }
  if (changed && !callActive && !connecting) renderWebChatIntro({ preservePosition: true });
}

async function loadWebAccountSummary() {
  if (!document.getElementById("web-balance-value") && !callPlansLink) return;
  try {
    const response = await fetch("/api/web/account-summary", {cache: "no-store", signal: window.AbortSignal?.timeout?.(15000)});
    const payload = await response.json();
    if (!response.ok || !payload.ok || payload.user_id !== appUserId) return;
    const summary = payload.summary;
    for (const [id, value] of Object.entries({
      "web-balance-value": summary.minutes_label,
      "web-balance-detail": summary.minutes_detail,
      "web-subscription-name": summary.subscription_name,
      "web-subscription-status": summary.subscription_status,
    })) {
      const element = document.getElementById(id);
      if (element) element.textContent = value;
    }
    callAccessAvailable = summary.has_call_access;
    syncCallControls();
  } catch {
    // Preserve the last server-confirmed balance during a temporary connection loss.
  }
}

function renderMessageContent(node, text) {
  if (window.ChatMarkdown) window.ChatMarkdown.render(node, text);
  else node.textContent = String(text ?? "");
}

function renderWebCallHistory(query) {
  let count = 0;
  for (const call of webCallHistory) {
    if (call.character_slug !== characterSlug) continue;
    const date = call.started_at ? new Date(call.started_at).toLocaleString("ru-RU") : "Без даты";
    const transcript = Array.isArray(call.transcript) ? call.transcript : [];
    const label = `Звонок · ${date} · ${call.duration}`;
    if (query && ![label, ...transcript.map((line) => line.text)].join(" ").toLowerCase().includes(query)) continue;
    const card = document.createElement("details");
    card.className = "web-call-record";
    card.dataset.callId = String(call.id);
    card.open = Boolean(query);
    const summary = document.createElement("summary");
    summary.textContent = label;
    card.appendChild(summary);
    const conversation = document.createElement("div");
    conversation.className = "web-call-transcript";
    for (const line of transcript) {
      const p = document.createElement("div");
      p.className = `log-line ${line.role === "user" ? "log-line-user" : "log-line-character"}`;
      const speaker = document.createElement("span");
      speaker.className = "web-call-speaker";
      speaker.textContent = line.role === "user" ? "Вы" : call.character_name;
      const text = document.createElement("div");
      text.className = "web-call-message";
      renderMessageContent(text, line.text);
      p.append(speaker, text);
      conversation.appendChild(p);
    }
    if (!transcript.length) {
      const empty = document.createElement("p");
      empty.className = "log-line log-line-system";
      empty.textContent = "Транскрипция разговора пока не сохранена.";
      conversation.appendChild(empty);
    }
    card.appendChild(conversation);
    logNode.appendChild(card);
    count += 1;
  }
  if (webCallHistoryError) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "web-call-history-retry";
    retry.textContent = `${webCallHistoryError} Повторить`;
    retry.addEventListener("click", () => { void loadWebCallHistory(); });
    logNode.appendChild(retry);
  }
  return count;
}

function renderWebChatIntro({ preservePosition = false } = {}) {
  if (!logNode) {
    return;
  }
  const stage = logNode.parentElement;
  const oldScroll = stage.scrollTop;
  const wasAtBottom = stage.scrollHeight - stage.scrollTop - stage.clientHeight < 48;
  const openedCalls = new Set(Array.from(logNode.querySelectorAll(".web-call-record[open]")).map(node => node.dataset.callId));
  const finishRender = () => {
    for (const node of logNode.querySelectorAll(".web-call-record")) {
      if (openedCalls.has(node.dataset.callId)) node.open = true;
    }
    if (preservePosition && !wasAtBottom) stage.scrollTop = oldScroll;
    else scrollChatToBottom();
  };
  const history = currentWebChatHistory();
  const normalizedQuery = webChatSearchQuery.trim().toLowerCase();
  const visibleMessages = normalizedQuery
    ? history.filter((item) => item.text.toLowerCase().includes(normalizedQuery))
    : history;

  logNode.replaceChildren();
  const callCount = renderWebCallHistory(normalizedQuery);
  if (!visibleMessages.length && !callCount) {
    const emptyNode = document.createElement("p");
    emptyNode.className = "log-line log-line-system log-line-search-empty";
    emptyNode.textContent = "Ничего не найдено";
    logNode.appendChild(emptyNode);
    finishRender();
    return;
  }

  for (const item of visibleMessages) {
    const p = document.createElement("div");
    p.className = `log-line ${item.role === "user" ? "log-line-user" : "log-line-character"}`;
    renderMessageContent(p, item.text);
    logNode.appendChild(p);
  }
  finishRender();
}

function switchWebCharacter(nextSlug) {
  if (!nextSlug || nextSlug === characterSlug) {
    openMobileWebChat();
    webChatInputNode?.focus({ preventScroll: true });
    return;
  }
  if (connecting || callActive) {
    return;
  }

  const nextCharacter = webCharacters.find((item) => item.slug === nextSlug);
  if (!nextCharacter) {
    return;
  }

  characterSlug = nextCharacter.slug;
  characterName = nextCharacter.name || "";
  characterDescription = nextCharacter.description || "";
  realtimeProvider = nextCharacter.realtime_provider || "openai";
  websocketUrl = nextCharacter.websocket_url || "";
  providerInputSampleRate = realtimeProvider !== "openai" ? 16000 : 24000;
  providerOutputSampleRate = realtimeProvider === "elevenlabs" ? 16000 : 24000;
  localConversationLog = [];
  renderWebChatIntro();

  body.dataset.characterSlug = characterSlug;
  body.dataset.characterName = characterName;
  body.dataset.characterDescription = characterDescription;
  body.dataset.realtimeProvider = realtimeProvider;
  body.dataset.websocketUrl = websocketUrl;

  if (webChatTitleNode) {
    webChatTitleNode.textContent = characterName;
  }

  if (webChatAvatarNode) {
    if (nextCharacter.avatar_url) {
      webChatAvatarNode.classList.add("web-chat-avatar-image");
      if (webChatAvatarImageNode) {
        webChatAvatarImageNode.src = nextCharacter.avatar_url;
        webChatAvatarImageNode.alt = characterName;
        webChatAvatarImageNode.hidden = false;
      }
      if (webChatAvatarFallbackNode) {
        webChatAvatarFallbackNode.hidden = true;
      }
    } else {
      webChatAvatarNode.classList.remove("web-chat-avatar-image");
      if (webChatAvatarImageNode) {
        webChatAvatarImageNode.hidden = true;
      }
      if (webChatAvatarFallbackNode) {
        webChatAvatarFallbackNode.textContent = nextCharacter.emoji || "•";
        webChatAvatarFallbackNode.hidden = false;
      }
    }
  }

  webCharacterCardNodes.forEach((node) => {
    node.classList.toggle("is-active", node.dataset.characterSlug === characterSlug);
  });

  setIdleConnectionState();
  updateCallTimer();
  syncCallControls();
  updateWebChatComposerState();
  openMobileWebChat();
  webChatInputNode?.focus({ preventScroll: true });
}

function updateWebChatComposerState() {
  if (!webChatInputNode || !webChatSendNode) {
    return;
  }
  const hasText = Boolean(String(webChatInputNode.value || "").trim());
  const interactionLocked = !chatSyncClient?.loaded || webChatSending || remoteTypingSlugs.has(characterSlug) || callActive || connecting || isArchivedWebCharacter();
  webChatInputNode.disabled = interactionLocked;
  webChatSendNode.disabled = interactionLocked || !hasText;
}

function isArchivedWebCharacter() {
  return hasWebTextChat && webCharacters.find((item) => item.slug === characterSlug)?.is_active === false;
}

function setWebCharacterTyping(slug, typing) {
  const card = webCharacterCardNodes.find((node) => node.dataset.characterSlug === slug);
  const preview = card?.querySelector(".web-contact-preview");
  if (!preview) return;
  if (typing) {
    if (preview.dataset.idleText === undefined) preview.dataset.idleText = preview.textContent;
    preview.textContent = "печатает...";
  } else if (preview.dataset.idleText !== undefined) {
    preview.textContent = preview.dataset.idleText;
    delete preview.dataset.idleText;
  }
}

function applyChatSyncState(client) {
  if (!legacyImportRunning) legacyChatHistories = readLegacyChatHistories();
  if (!client.outbox.length && webChatSendError === "Ответ ещё готовится.") webChatSendError = "";
  remoteTypingSlugs = client.pendingSlugs;
  if (client.revision !== chatSyncRevision) {
    for (const character of webCharacters) {
      const messages = client.thread(character.slug);
      webChatHistories.set(character.slug, messages.length ? messages : defaultChatHistory(character));
    }
    chatSyncRevision = client.revision;
    if (!callActive && !connecting) renderWebChatIntro({ preservePosition: true });
  }
  for (const character of webCharacters) {
    setWebCharacterTyping(character.slug, character.slug === webChatSendingSlug || remoteTypingSlugs.has(character.slug));
  }
  setIdleConnectionState();
  updateWebChatComposerState();
  renderChatSyncNotice();
}

function readLegacyChatHistories() {
  try {
    const raw = localStorage.getItem(WEB_CHAT_STORAGE_KEY);
    if (!raw) return null;
    const key = `call_me_ai.chat_import.v1:${appUserId}`;
    if (localStorage.getItem(key) === raw) return null;
    const parsed = JSON.parse(raw);
    const histories = {};
    for (const character of webCharacters) {
      const items = normalizeStoredHistory(parsed[character.slug]);
      if (items[0]?.role === "assistant" && /^Привет! Я .+\. Чем помочь\?$/.test(items[0].text)) items.shift();
      if (items.length) histories[character.slug] = items;
    }
    return Object.keys(histories).length ? {histories, raw} : null;
  } catch { return null; }
}

function renderChatSyncNotice() {
  const notice = document.getElementById("web-chat-sync-notice");
  if (!notice || !chatSyncClient) return;
  notice.replaceChildren();
  const error = webChatSendError || chatSyncClient.error;
  const unsent = chatSyncClient.outbox.length;
  const message = error || (unsent && !webChatSending ? "Сообщение ожидает отправки." : "") ||
    (legacyChatHistories ? "На этом устройстве есть старая переписка. Если она ваша, перенесите её в текущий аккаунт." : "") ||
    (!chatSyncClient.loaded ? "Загружаем переписку…" : "");
  notice.hidden = !message;
  if (!message) return;
  const text = document.createElement("span");
  text.textContent = message;
  notice.appendChild(text);
  if (unsent && !webChatSending) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.textContent = "Повторить отправку";
    retry.addEventListener("click", () => { void sendWebChatMessage(chatSyncClient.outbox[0]); });
    notice.appendChild(retry);
  } else if (legacyChatHistories && chatSyncClient.loaded && !webChatSending) {
    const migrate = document.createElement("button");
    migrate.type = "button";
    migrate.disabled = legacyImportRunning;
    migrate.textContent = legacyImportRunning ? "Переносим…" : "Перенести переписку";
    migrate.addEventListener("click", () => { void importLegacyChatHistory(); });
    notice.appendChild(migrate);
  } else if (error && !webChatSending) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.textContent = "Обновить";
    retry.addEventListener("click", () => { webChatSendError = ""; void chatSyncClient.sync(); });
    notice.appendChild(retry);
  }
}

async function importLegacyChatHistory() {
  if (!legacyChatHistories || legacyImportRunning) return;
  legacyImportRunning = true;
  webChatSendError = "";
  renderChatSyncNotice();
  try {
    for (const [slug, messages] of Object.entries(legacyChatHistories.histories)) {
      const response = await fetch("/api/web-chat/import", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({character_slug: slug, messages})});
      const payload = await response.json();
      if (!response.ok || !payload.ok) throw new Error(payload.error || "Не удалось перенести историю.");
    }
    try { localStorage.setItem(`call_me_ai.chat_import.v1:${appUserId}`, legacyChatHistories.raw); } catch { /* The original remains intact. */ }
    legacyChatHistories = null;
    await chatSyncClient.sync();
  } catch (error) {
    webChatSendError = error.message;
  } finally {
    legacyImportRunning = false;
    renderChatSyncNotice();
  }
}

async function sendWebChatMessage(retryEntry = null) {
  if (!webChatInputNode || !chatSyncClient?.loaded || webChatSending || callActive || connecting) return;
  const sendingSlug = retryEntry?.character_slug || characterSlug;
  const text = retryEntry?.text || String(webChatInputNode.value || "").trim();
  if (!text) { updateWebChatComposerState(); return; }
  const entry = retryEntry || chatSyncClient.queueMessage(sendingSlug, text);
  if (!retryEntry) webChatInputNode.value = "";
  webChatSending = true;
  webChatSendingSlug = sendingSlug;
  webChatSendError = "";
  applyChatSyncState(chatSyncClient);
  try {
    await chatSyncClient.sendMessage(entry);
  } catch (error) {
    webChatSendError = error.message || "Не удалось отправить сообщение.";
  } finally {
    webChatSending = false;
    webChatSendingSlug = null;
    applyChatSyncState(chatSyncClient);
    if (characterSlug === sendingSlug) webChatInputNode?.focus({preventScroll: true});
  }
}

function logLine(text) {
  const raw = String(text || "").trim();
  if (!raw) {
    return;
  }

  let kind = "system";
  if (raw.startsWith("Вы:")) {
    kind = "user";
  } else if (characterName && raw.startsWith(`${characterName}:`)) {
    kind = "character";
  }

  const p = document.createElement("div");
  p.className = `log-line log-line-${kind}`;
  if (kind === "system") p.textContent = raw;
  else renderMessageContent(p, raw);
  logNode.appendChild(p);
  scrollChatToBottom();
}

function logError(text) {
  if (realtimeProvider === "openai" && socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({
      type: "client.error",
      message: text,
    }));
  }
}

function recordConversationLine(role, text, options = {}) {
  const normalizedText = String(text || "").trim();
  if (!normalizedText) {
    return;
  }

  const { replaceLastSameRole = false } = options;
  if (replaceLastSameRole && localConversationLog.length) {
    const lastItem = localConversationLog[localConversationLog.length - 1];
    if (lastItem?.role === role) {
      localConversationLog[localConversationLog.length - 1] = { role, text: normalizedText };
      return;
    }
  }

  localConversationLog.push({ role, text: normalizedText });
  if (localConversationLog.length > 200) {
    localConversationLog = localConversationLog.slice(-200);
  }
}

function normalizeTranscript(text) {
  return (text || "").toLowerCase().replace(/ё/g, "е").trim();
}

function shouldAutoEndCall(text) {
  const normalized = normalizeTranscript(text);
  if (!normalized) {
    return false;
  }
  return CALL_END_PATTERNS.some((pattern) => pattern.test(normalized));
}

function extractAssistantEndCall(text) {
  const raw = String(text || "").trim();
  if (!raw) {
    return { transcript: "", reason: null };
  }

  const marker = "<END_CALL:";
  let transcript = raw;
  let reason = null;

  const markerStart = transcript.lastIndexOf(marker);
  if (markerStart !== -1) {
    const markerEnd = transcript.indexOf(">", markerStart);
    if (markerEnd !== -1) {
      reason = transcript.slice(markerStart + marker.length, markerEnd).trim() || "разговор завершён";
      transcript = `${transcript.slice(0, markerStart)}${transcript.slice(markerEnd + 1)}`.trim();
    }
  }

  const functionMatch = transcript.match(/\b(?:end_call|endcall)\s*\((?:[^()]|\([^)]*\))*\)\s*$/i);
  if (functionMatch) {
    reason = reason || "разговор завершён";
    transcript = transcript.slice(0, functionMatch.index).trim();
  }

  return { transcript, reason };
}

function setMicButtonState(text, disabled = false) {
  const label = String(text || "").trim();
  if (micButton.dataset.iconMode === "true") {
    const labelNode = micButton.querySelector(".btn-label");
    if (labelNode) {
      labelNode.textContent = label;
    }
    if (webCallIconGlyphNode) {
      if (label === "Завершить" || label === "Отменить ожидание") {
        webCallIconGlyphNode.textContent = "✕";
      } else if (label === "Соединяем…") {
        webCallIconGlyphNode.textContent = "…";
      } else {
        webCallIconGlyphNode.textContent = "📞";
      }
    }
    micButton.setAttribute("aria-label", label);
    micButton.title = label;
  } else {
    micButton.textContent = label;
  }
  micButton.disabled = disabled;
}

function setMicButtonTone(tone) {
  micButton.classList.toggle("call-btn-primary", tone === "primary");
  micButton.classList.toggle("call-btn-danger", tone === "danger");
}

function updateWaveLiveState(live) {
  body.classList.toggle("call-live", live);
  if (!callWaveNode) {
    return;
  }
  if (live) {
    startWaveAnimation();
    return;
  }
  stopWaveAnimation();
}

function syncCallControls() {
  updateWaveLiveState(callActive);
  updateWebChatComposerState();
  if (callPlansLink) callPlansLink.hidden = callAccessAvailable || callActive || connecting;
  if (isArchivedWebCharacter()) {
    setMicButtonState("Герой недоступен", true);
    return;
  }
  if (connecting) {
    setMicButtonState(callQueued ? "Отменить ожидание" : "Соединяем…", !socket || socket.readyState !== WebSocket.OPEN);
    setMicButtonTone("danger");
    return;
  }

  if (!callAccessAvailable && !callActive && !connecting) {
    setMicButtonState("Минуты закончились", true);
    setMicButtonTone("danger");
    return;
  }

  if (!callActive) {
    setMicButtonState(body.dataset.callButtonLabel || "Позвонить");
    setMicButtonTone("primary");
    return;
  }

  setMicButtonState("Завершить");
  setMicButtonTone("danger");
}

function setConnectionState(text, live = false) {
  connectionStateVersion++;
  if (connectionState.textContent !== text) connectionState.textContent = text;
  if (statusDot) {
    statusDot.classList.toggle("live", live);
  }
}

async function refreshMaxCallAvailability() {
  if (document.hidden || callActive || connecting || requestingMicrophone || maxMicIssue || checkingCallAvailability) return;
  checkingCallAvailability = true;
  const version = connectionStateVersion;
  let state;
  try {
    const response = await fetch(maxCallAvailabilityUrl, {
      cache: "no-store",
      signal: AbortSignal.timeout?.(8000),
    });
    if (response.ok) state = (await response.json()).state;
  } catch {
    // Keep the indicator neutral if availability could not be checked.
  } finally {
    checkingCallAvailability = false;
  }
  if (version !== connectionStateVersion || document.hidden) return;
  if (state === "ready") setConnectionState("Готов к звонку", true);
  else if (state === "busy") setConnectionState(MAX_BUSY_MESSAGE);
  else if (state === "unavailable") setConnectionState("Звонок сейчас недоступен");
  else setConnectionState("Не удалось проверить линию");
}

function formatCallTimer(totalSeconds) {
  const seconds = Math.max(0, Math.floor(totalSeconds || 0));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const secs = seconds % 60;
  if (hours > 0) {
    return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function updateCallTimer() {
  if (!callTimerNode) {
    return;
  }
  callTimerNode.hidden = !callStartedAt;
  if (!callStartedAt) {
    callTimerNode.textContent = "00:00";
    return;
  }
  callTimerNode.textContent = formatCallTimer((Date.now() - callStartedAt) / 1000);
}

function startCallTimer(budgetSeconds = null) {
  callStartedAt = Date.now();
  updateCallTimer();
  if (callTimerInterval) {
    window.clearInterval(callTimerInterval);
  }
  callTimerInterval = window.setInterval(updateCallTimer, 1000);
  if (Number.isFinite(budgetSeconds) && budgetSeconds > 0) {
    callBudgetTimeout = window.setTimeout(() => endCall("balance_limit"), budgetSeconds * 1000);
  }
}

function stopCallTimer() {
  window.clearTimeout(callBudgetTimeout);
  callBudgetTimeout = null;
  if (callTimerInterval) {
    window.clearInterval(callTimerInterval);
    callTimerInterval = null;
  }
  callStartedAt = null;
  updateCallTimer();
}

function base64FromArrayBuffer(arrayBuffer) {
  let binary = "";
  const bytes = new Uint8Array(arrayBuffer);
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const chunk = bytes.subarray(i, i + chunkSize);
    binary += String.fromCharCode(...chunk);
  }
  return window.btoa(binary);
}

function decodePcm16(base64Audio, sampleRate = providerOutputSampleRate) {
  const binary = window.atob(base64Audio);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }

  const view = new DataView(bytes.buffer);
  const samples = new Float32Array(bytes.byteLength / 2);
  for (let index = 0; index < samples.length; index += 1) {
    samples[index] = view.getInt16(index * 2, true) / 32768;
  }
  return { samples, sampleRate };
}

function applyChunkEnvelope(samples, sampleRate = providerOutputSampleRate) {
  const framed = new Float32Array(samples);
  const fadeSamples = Math.min(
    Math.floor(sampleRate * CHUNK_FADE_MS),
    Math.floor(framed.length / 2),
  );
  if (fadeSamples <= 0) {
    return framed;
  }

  for (let index = 0; index < fadeSamples; index += 1) {
    const gain = index / fadeSamples;
    framed[index] *= gain;
    framed[framed.length - 1 - index] *= gain;
  }

  return framed;
}

function boostAssistantLoudness(samples) {
  if (!ENABLE_MOBILE_LOUDNESS) {
    return samples;
  }
  if (!samples?.length) {
    return samples;
  }

  let peak = 0;
  let energy = 0;
  for (let index = 0; index < samples.length; index += 1) {
    const absSample = Math.abs(samples[index]);
    if (absSample > peak) {
      peak = absSample;
    }
    energy += samples[index] * samples[index];
  }

  const rms = Math.sqrt(energy / samples.length);
  const rmsBoost = rms > 0 ? TARGET_PLAYBACK_RMS / rms : MAX_ADAPTIVE_BOOST;
  const peakBoost = peak > 0 ? 0.95 / peak : MAX_ADAPTIVE_BOOST;
  const boost = Math.max(1, Math.min(MAX_ADAPTIVE_BOOST, rmsBoost, peakBoost));
  const shaped = new Float32Array(samples.length);

  for (let index = 0; index < samples.length; index += 1) {
    const boosted = samples[index] * boost;
    shaped[index] = Math.tanh(boosted * 1.15);
  }

  return shaped;
}

function buildMicrophoneConstraints() {
  if (isMaxMiniapp) {
    return {
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    };
  }

  const effectiveAudioMode = ENABLE_MOBILE_LOUDNESS ? AUDIO_MODE : "default";
  if (effectiveAudioMode !== "loudspeaker") {
    return { audio: true };
  }

  const supported = navigator.mediaDevices?.getSupportedConstraints?.() || {};
  const audio = {
    channelCount: 1,
  };
  if (supported.echoCancellation) {
    audio.echoCancellation = false;
  }
  if (supported.noiseSuppression) {
    audio.noiseSuppression = false;
  }
  if (supported.autoGainControl) {
    audio.autoGainControl = false;
  }
  return { audio };
}

function ensureAssistantOutputChain() {
  if (assistantGainNode && (assistantCompressorNode || !ENABLE_MOBILE_LOUDNESS)) {
    return;
  }
  assistantGainNode = audioContext.createGain();
  if (!ENABLE_MOBILE_LOUDNESS) {
    assistantGainNode.connect(audioContext.destination);
    return;
  }
  assistantCompressorNode = audioContext.createDynamicsCompressor();
  assistantCompressorNode.threshold.value = -32;
  assistantCompressorNode.knee.value = 8;
  assistantCompressorNode.ratio.value = 10;
  assistantCompressorNode.attack.value = 0.001;
  assistantCompressorNode.release.value = 0.22;
  assistantGainNode.connect(assistantCompressorNode);
  assistantCompressorNode.connect(audioContext.destination);
}

async function playNextChunk() {
  if (speaking || !playbackQueue.length) {
    return;
  }

  speaking = true;
  const { samples: rawSamples, sampleRate } = playbackQueue.shift();
  const boostedSamples = boostAssistantLoudness(rawSamples);
  const assistantRms = computeRmsLevel(boostedSamples);
  if (callActive) {
    assistantLevelTarget = Math.max(assistantLevelTarget, clamp01(assistantRms * 4.6));
  }
  const samples = applyChunkEnvelope(boostedSamples, sampleRate);
  audioContext = audioContext || new AudioContext({ sampleRate });
  ensureAssistantOutputChain();
  assistantGainNode.gain.setTargetAtTime(OUTPUT_GAIN, audioContext.currentTime, 0.02);

  const buffer = audioContext.createBuffer(1, samples.length, sampleRate);
  buffer.copyToChannel(samples, 0);

  const source = audioContext.createBufferSource();
  const sourceGain = audioContext.createGain();
  currentSource = source;
  source.buffer = buffer;
  source.connect(sourceGain);
  sourceGain.connect(assistantGainNode);

  const now = audioContext.currentTime;
  const startAt = Math.max(now, playbackCursorTime);
  const duration = buffer.duration;
  const fadeDuration = Math.min(CHUNK_FADE_MS, duration / 2);
  sourceGain.gain.setValueAtTime(0, startAt);
  sourceGain.gain.linearRampToValueAtTime(1, startAt + fadeDuration);
  sourceGain.gain.setValueAtTime(1, startAt + Math.max(0, duration - fadeDuration));
  sourceGain.gain.linearRampToValueAtTime(0, startAt + duration);
  playbackCursorTime = startAt + duration;

  source.onended = async () => {
    if (currentSource === source) {
      currentSource = null;
    }
    if (!playbackQueue.length) {
      playbackCursorTime = 0;
      if (realtimeProvider !== "openai") {
        assistantResponseActive = false;
      }
    }
    speaking = false;
    if (pendingAutoEnd && !playbackQueue.length && !assistantResponseActive) {
      endCall("auto-end");
      return;
    }
    await playNextChunk();
  };
  source.start(startAt);
}

function stopAssistantPlayback() {
  playbackQueue.length = 0;
  playbackCursorTime = 0;
  if (currentSource) {
    currentSource.onended = null;
    try {
      currentSource.stop();
    } catch {
      // Ignore races when the source has already stopped.
    }
    currentSource = null;
  }
  speaking = false;
  assistantResponseActive = false;
  assistantLevel = 0;
  assistantLevelTarget = 0;
}

function interruptAssistant(reason = "voice") {
  const hasAssistantAudio = speaking || playbackQueue.length > 0 || assistantResponseActive || responseRequested;
  if (!hasAssistantAudio) {
    return;
  }

  stopAssistantPlayback();
  pendingResponseAfterCommit = false;

  if (realtimeProvider === "openai") {
    if (socket?.readyState === WebSocket.OPEN && assistantResponseActive) {
      cancelInFlight = true;
      socket.send(JSON.stringify({ type: "response.cancel" }));
    } else if (responseRequested) {
      cancelPendingOnCreate = true;
    }
  }

  if (reason === "voice") {
    const now = Date.now();
    if (now - interruptLoggedAt > INTERRUPT_LOG_COOLDOWN_MS) {
      interruptLoggedAt = now;
      logLine("Перебиваете персонажа, слушаю вас…");
    }
  }
}

function floatTo16BitPCM(float32Array) {
  const buffer = new ArrayBuffer(float32Array.length * 2);
  const view = new DataView(buffer);
  for (let index = 0; index < float32Array.length; index += 1) {
    let sample = Math.max(-1, Math.min(1, float32Array[index]));
    sample = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
    view.setInt16(index * 2, sample, true);
  }
  return buffer;
}

function downsampleBuffer(float32Array, inputSampleRate, outputSampleRate) {
  if (outputSampleRate >= inputSampleRate) {
    return float32Array;
  }

  const sampleRateRatio = inputSampleRate / outputSampleRate;
  const newLength = Math.round(float32Array.length / sampleRateRatio);
  const result = new Float32Array(newLength);
  let offsetResult = 0;
  let offsetBuffer = 0;

  while (offsetResult < result.length) {
    const nextOffsetBuffer = Math.round((offsetResult + 1) * sampleRateRatio);
    let accum = 0;
    let count = 0;
    for (let index = offsetBuffer; index < nextOffsetBuffer && index < float32Array.length; index += 1) {
      accum += float32Array[index];
      count += 1;
    }
    result[offsetResult] = accum / count;
    offsetResult += 1;
    offsetBuffer = nextOffsetBuffer;
  }

  return result;
}

function beginVoiceTurn() {
  if (realtimeProvider !== "openai") {
    return;
  }
  turnPrimed = false;
  bufferedAudioMs = 0;
  silenceStartedAt = 0;
  logLine("Слушаю вас…");
}

function requestAssistantReply() {
  if (realtimeProvider !== "openai") {
    return;
  }
  responseRequested = true;
  awaitingResponse = true;
  socket.send(JSON.stringify({
    type: "response.create",
    response: {
      modalities: ["audio", "text"],
      instructions: (
        `РЕЖИМ РОЛИ. Ты именно ${characterName}. `
        + `Описание персонажа: ${characterDescription}. `
        + "Ребёнок разговаривает по телефону со своим любимым персонажем. "
        + "Отвечай только в этой роли, естественно и по-русски. "
        + "Никогда не говори, что ты ИИ, голосовой помощник, программа, бот, модель или сервис. "
        + `Если спрашивают, кто ты, отвечай чётко: ты ${characterName}, `
        + "коротко опиши свой характер и чем можешь помочь ребёнку. "
        + "Нельзя говорить, что твоё имя зависит от пользователя или что тебя можно назвать как угодно."
      ),
    },
  }));
  logLine("Ждём ответ…");
}

function commitVoiceTurn() {
  if (realtimeProvider !== "openai") {
    return;
  }
  commitPending = true;
  socket.send(JSON.stringify({ type: "input_audio_buffer.commit" }));
}

function parseSampleRate(formatValue) {
  const match = String(formatValue || "").match(/(\d{4,6})/);
  return match ? Number(match[1]) : null;
}

function clamp01(value) {
  return Math.max(0, Math.min(1, value));
}

function computeRmsLevel(samples) {
  if (!samples?.length) {
    return 0;
  }
  let energy = 0;
  for (let index = 0; index < samples.length; index += 1) {
    energy += samples[index] * samples[index];
  }
  return Math.sqrt(energy / samples.length);
}

function ensureWaveBars() {
  if (!callWaveNode || waveBars.length) {
    return;
  }
  const fragment = document.createDocumentFragment();
  for (let index = 0; index < WAVE_BAR_COUNT; index += 1) {
    const bar = document.createElement("span");
    bar.className = "call-wave-bar";
    bar.style.height = "18%";
    bar.style.opacity = "0.45";
    fragment.appendChild(bar);
    waveBars.push(bar);
  }
  callWaveNode.appendChild(fragment);
}

function renderWaveFrame() {
  waveAnimationFrame = window.requestAnimationFrame(renderWaveFrame);
  if (!waveBars.length) {
    return;
  }

  wavePhase += 0.2;
  micLevel = micLevel + (micLevelTarget - micLevel) * 0.28;
  assistantLevel = assistantLevel + (assistantLevelTarget - assistantLevel) * 0.3;
  micLevelTarget *= 0.88;
  assistantLevelTarget *= 0.86;

  const mixedLevel = Math.max(micLevel, assistantLevel);
  const floorLevel = callActive ? 0.12 : 0.04;
  const amplitude = floorLevel + mixedLevel * 0.72;

  for (let index = 0; index < waveBars.length; index += 1) {
    const harmonicA = Math.sin(wavePhase + index * 0.48);
    const harmonicB = Math.sin(wavePhase * 0.63 + index * 0.31);
    const harmonicMix = (harmonicA + harmonicB + 2) / 4;
    const level = clamp01(amplitude * (0.42 + harmonicMix * 0.88));
    const heightPercent = 16 + level * 74;
    const bar = waveBars[index];
    bar.style.height = `${heightPercent}%`;
    bar.style.opacity = `${0.4 + level * 0.6}`;
  }
}

function startWaveAnimation() {
  ensureWaveBars();
  if (waveAnimationFrame !== null) {
    return;
  }
  renderWaveFrame();
}

function stopWaveAnimation() {
  if (waveAnimationFrame !== null) {
    window.cancelAnimationFrame(waveAnimationFrame);
    waveAnimationFrame = null;
  }
  micLevel = 0;
  micLevelTarget = 0;
  assistantLevel = 0;
  assistantLevelTarget = 0;
  for (const bar of waveBars) {
    bar.style.height = "18%";
    bar.style.opacity = "0.45";
  }
}

function queueRingbackTimeout(callback, delayMs) {
  const timeoutId = window.setTimeout(() => {
    ringbackTimeouts = ringbackTimeouts.filter((id) => id !== timeoutId);
    callback();
  }, delayMs);
  ringbackTimeouts.push(timeoutId);
}

function clearRingbackTimeouts() {
  for (const timeoutId of ringbackTimeouts) {
    window.clearTimeout(timeoutId);
  }
  ringbackTimeouts = [];
}

function playRingbackPulse(durationMs = 360) {
  if (!audioContext || audioContext.state !== "running") {
    return;
  }
  const now = audioContext.currentTime;
  const oscillator = audioContext.createOscillator();
  const gain = audioContext.createGain();
  oscillator.type = "sine";
  oscillator.frequency.value = 425;
  gain.gain.setValueAtTime(0.0001, now);
  gain.gain.exponentialRampToValueAtTime(0.06, now + 0.02);
  gain.gain.exponentialRampToValueAtTime(0.0001, now + durationMs / 1000);
  oscillator.connect(gain);
  gain.connect(audioContext.destination);
  oscillator.start(now);
  oscillator.stop(now + durationMs / 1000 + 0.02);
  oscillator.onended = () => {
    oscillator.disconnect();
    gain.disconnect();
  };
}

async function startRingbackTone() {
  if (ringbackActive) {
    return;
  }
  ringbackActive = true;
  audioContext = audioContext || new AudioContext();
  if (audioContext.state === "suspended") {
    try {
      await audioContext.resume();
    } catch {
      // Best effort: if resume fails, dialing continues without tone.
    }
  }

  const runCycle = () => {
    if (!ringbackActive || !connecting || callActive) {
      return;
    }
    playRingbackPulse(360);
    queueRingbackTimeout(() => {
      if (!ringbackActive || !connecting || callActive) {
        return;
      }
      playRingbackPulse(360);
    }, 700);
    queueRingbackTimeout(runCycle, 3200);
  };

  runCycle();
}

function stopRingbackTone() {
  ringbackActive = false;
  clearRingbackTimeouts();
}

function initializeMaxMicrophonePermissions() {
  if (!maxMicrophonePermissions || (maxMicrophonePermissions.isInited && !refreshMaxMicPermissions)) return;
  maxMicInitialization ??= maxMicrophonePermissions.init()
    .then(() => { refreshMaxMicPermissions = false; })
    .finally(() => { maxMicInitialization = null; });
  return maxMicInitialization;
}

async function requestMaxMicrophonePermission() {
  if (!maxMicrophonePermissions) return;
  try {
    const initialization = initializeMaxMicrophonePermissions();
    if (initialization) await initialization;
  } catch {
    // Older MAX clients can still grant access through getUserMedia.
    return;
  }
  const permissions = await maxMicrophonePermissions.requestAccess(["mic"], "Чтобы поговорить с персонажем");
  if (permissions?.mic?.appAccessGranted === false) {
    throw new DOMException("MAX mini app microphone permission denied.", "MaxAppMicrophoneDenied");
  }
  if (maxPlatform !== "web" && permissions?.mic?.systemAccessGranted === false) {
    throw new DOMException("System microphone permission denied.", "MaxSystemMicrophoneDenied");
  }
}

function describeMaxMicrophoneIssue(error) {
  const code = error?.error?.code ?? "";
  if (error?.name === "MaxAppMicrophoneDenied" || code.endsWith("app_permission_denied")) {
    return {
      message: "Разрешите микрофон для мини-приложения в настройках MAX.",
      settings: "openMaxSettings",
      button: "Открыть настройки MAX",
    };
  }
  if (error?.name === "MaxSystemMicrophoneDenied" || code.endsWith("system_permission_denied")) {
    return {
      message: "Разрешите приложению MAX доступ к микрофону в настройках устройства.",
      settings: "openSystemSettings",
      button: "Открыть системные настройки",
    };
  }
  if (error?.name === "NotFoundError" || code.endsWith("mic_not_supported")) {
    return {message: "Микрофон не найден. Проверьте, что он доступен на устройстве."};
  }
  if (error?.name === "NotAllowedError" || error?.name === "SecurityError") {
    return {message: "Проверьте разрешение на микрофон в настройках MAX и устройства."};
  }
  return {message: "Не удалось включить микрофон. Попробуйте ещё раз."};
}

async function ensureAudioPipeline() {
  if (processorNode) {
    return;
  }

  if (maxMicrophonePermissions) await requestMaxMicrophonePermission();
  mediaStream = await navigator.mediaDevices.getUserMedia(buildMicrophoneConstraints());
  audioContext = audioContext || new AudioContext();
  mediaSource = audioContext.createMediaStreamSource(mediaStream);
  processorNode = audioContext.createScriptProcessor(2048, 1, 1);
  monitorGain = audioContext.createGain();
  monitorGain.gain.value = 0;

  processorNode.onaudioprocess = (event) => {
    if (!micEnabled || socket?.readyState !== WebSocket.OPEN || (realtimeProvider === "elevenlabs" && callQueued)) {
      return;
    }
    if (realtimeProvider === "yandex" && !callActive) return;

    const input = event.inputBuffer.getChannelData(0);
    let energy = 0;
    for (let index = 0; index < input.length; index += 1) {
      energy += input[index] * input[index];
    }
    const rms = Math.sqrt(energy / input.length);
    if (callActive) {
      micLevelTarget = Math.max(micLevelTarget, clamp01(rms * 5.2));
    }
    const isSpeech = rms >= SPEECH_THRESHOLD;
    const isInterruptSpeech = rms >= INTERRUPT_THRESHOLD;
    const assistantTalkingNow = speaking || playbackQueue.length > 0 || assistantResponseActive || responseRequested;

    if (isSpeech) {
      speechFrameCount += 1;
      silenceStartedAt = 0;
    } else {
      speechFrameCount = 0;
      if (realtimeProvider === "openai") {
        silenceStartedAt = silenceStartedAt || Date.now();
      }
    }

    if (
      isInterruptSpeech &&
      speechFrameCount >= INTERRUPT_SPEECH_FRAMES &&
      (speaking || playbackQueue.length > 0 || awaitingResponse)
    ) {
      interruptAssistant();
    }

    const downsampled = downsampleBuffer(input, audioContext.sampleRate, providerInputSampleRate);
    const pcm16 = floatTo16BitPCM(downsampled);

    if (realtimeProvider !== "openai") {
      socket.send(JSON.stringify({
        user_audio_chunk: base64FromArrayBuffer(pcm16),
      }));
      return;
    }

    const readyToStartTurn = assistantTalkingNow ? isInterruptSpeech : isSpeech;
    if (!turnPrimed && readyToStartTurn && speechFrameCount >= START_SPEECH_FRAMES) {
      beginVoiceTurn();
      turnPrimed = true;
      socket.send(JSON.stringify({ type: "input_audio_buffer.clear" }));
    }

    if (!turnPrimed) {
      return;
    }

    bufferedAudioMs += (downsampled.length / providerInputSampleRate) * 1000;
    socket.send(JSON.stringify({
      type: "input_audio_buffer.append",
      audio: base64FromArrayBuffer(pcm16),
    }));

    if (!isSpeech && silenceStartedAt && Date.now() - silenceStartedAt >= END_SPEECH_MS) {
      finishVoiceTurn();
    }
  };

  const micSettings = mediaStream.getAudioTracks()[0]?.getSettings?.();
  if (isMaxMiniapp && micSettings?.autoGainControl !== true) {
    const micGain = audioContext.createGain();
    micGain.gain.value = 1.5;
    mediaSource.connect(micGain);
    micGain.connect(processorNode);
  } else {
    mediaSource.connect(processorNode);
  }
  processorNode.connect(monitorGain);
  monitorGain.connect(audioContext.destination);
}

async function enableMicrophone() {
  if (micEnabled) {
    return;
  }

  await ensureAudioPipeline();

  if (audioContext.state === "suspended") {
    await audioContext.resume();
  }

  micEnabled = true;
  speechFrameCount = 0;
  silenceStartedAt = 0;
  if (callActive) {
    logLine("Микрофон включён. Можете говорить в любой момент.");
  }
}

function finishVoiceTurn() {
  if (realtimeProvider !== "openai") {
    return;
  }

  silenceStartedAt = 0;
  speechFrameCount = 0;
  turnPrimed = false;

  if (bufferedAudioMs < MIN_TURN_AUDIO_MS) {
    bufferedAudioMs = 0;
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: "input_audio_buffer.clear" }));
    }
    return;
  }

  if (cancelInFlight) {
    pendingResponseAfterCommit = true;
    return;
  }

  commitVoiceTurn();
}

function disableMicrophone() {
  if (!micEnabled) {
    return;
  }

  micEnabled = false;
  bufferedAudioMs = 0;
  turnPrimed = false;
  speechFrameCount = 0;
  silenceStartedAt = 0;
  if (callActive) {
    logLine("Микрофон выключен.");
  }
}

async function startCallSession() {
  finishingCallSession = false;
  callSessionId = null;
  providerConversationId = null;
  localConversationLog = [];
  const response = await fetch("/api/call-sessions/start", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      character_slug: characterSlug,
      started_from: startedFrom,
      corporate_page_id: Number(body.dataset.corporatePageId) || null,
      queue_aware: true,
      relay_fallback: true,
      yandex_streaming: true,
      app_user_id: appUserId,
      telegram_user_id: tg?.initDataUnsafe?.user?.id ?? null,
      telegram_username: tg?.initDataUnsafe?.user?.username ?? null,
    }),
  });
  const payload = await response.json().catch(() => ({ ok: false, error: "Invalid server response." }));
  if (!response.ok || !payload.ok) {
    const error = new Error(payload.error || "Не удалось создать звонок.");
    error.code = payload.code;
    throw error;
  }
  callSessionId = payload.call_session_id || null;
  return payload;
}

async function finishCallSession(reason = "client") {
  if (!callSessionId || finishingCallSession || realtimeProvider === "openai") {
    return;
  }
  finishingCallSession = true;
  try {
    if (callConnectedRequest) await callConnectedRequest;
    const response = await fetch(`/api/call-sessions/${callSessionId}/finish`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: realtimeProvider,
        conversation_id: providerConversationId,
        reason,
        local_conversation_log: localConversationLog,
      }),
      keepalive: true,
    });
    if (response.ok) {
      const {has_call_access: hasAccess} = await response.json();
      if (typeof hasAccess === "boolean") {
        callAccessAvailable = hasAccess;
        if (!hasAccess && !callActive && !connecting) setConnectionState("Доступные минуты исчерпаны", false);
        syncCallControls();
      }
      await Promise.all([loadWebCallHistory(), loadWebAccountSummary()]);
    }
  } catch {
    // Best-effort finish request.
  }
}

function isCallCapacityError(error) {
  if (error && typeof error === "object") {
    return ["error", "detail", "code", "status", "type", "message", "reason"]
      .some((key) => isCallCapacityError(error[key]));
  }
  if (error === 429 || error === 1013) return true;
  return typeof error === "string" &&
    /^(provider_busy|resource_exhausted|rate_limit_exceeded|rate_limit_error|quota_exceeded|too_many_concurrent_requests|concurrency_limit_exceeded|daily_(call_)?limit_exceeded|system_busy)$|quota exceeded|exceeded quota|too many concurrent|concurrency limit|daily call limit|daily limit exceeded|rate limit exceeded/i.test(error.trim());
}

function attachCommonSocketHandlers(connection = socket, onClose, reportedBusy = () => false) {
  connection.addEventListener("close", (event) => {
    if (connection !== socket || onClose?.(event)) return;
    const timedOut = queueTimedOut || (realtimeProvider === "elevenlabs" && event.code === 4300);
    const busy = !manuallyClosed && !timedOut && (reportedBusy() || isCallCapacityError(event.code) || isCallCapacityError(event.reason));
    const busyMessage = maxCallAvailabilityUrl ? MAX_BUSY_MESSAGE : "Все линии заняты. Попробуйте чуть позже";
    connecting = false;
    callQueued = false;
    stopRingbackTone();
    callActive = false;
    stopCallTimer();
    micEnabled = false;
    bufferedAudioMs = 0;
    turnPrimed = false;
    cancelInFlight = false;
    assistantResponseActive = false;
    responseRequested = false;
    cancelPendingOnCreate = false;
    commitPending = false;
    pendingResponseAfterCommit = false;
    pendingAutoEnd = false;
    const showBusy = busy || (timedOut && maxCallAvailabilityUrl);
    setConnectionState(!callAccessAvailable ? "Доступные минуты исчерпаны"
      : showBusy ? busyMessage : timedOut ? "Время ожидания истекло. Попробуйте позвонить позже." : "Соединение завершено", false);
    stopAssistantPlayback();
    awaitingResponse = false;
    syncCallControls();
    logLine(busy ? busyMessage : timedOut ? "Все линии заняты. Попробуйте позвонить позже." : manuallyClosed ? "Звонок завершён." : "Соединение оборвалось.");
    void finishCallSession(busy ? "provider_busy" : timedOut ? "queue_timeout" : callEndReason || "disconnect");
    if (realtimeProvider === "openai") {
      void loadWebCallHistory();
      void loadWebAccountSummary();
    }
  });
}

function connectOpenAi() {
  socket = new WebSocket(websocketUrl);

  socket.addEventListener("open", () => {
    connecting = false;
    stopRingbackTone();
    callActive = true;
    startCallTimer();
    setConnectionState("На линии", true);
    syncCallControls();
    socket.send(JSON.stringify({
      type: "call.start",
      app_user_id: appUserId,
      character_slug: characterSlug,
      telegram_user_id: tg?.initDataUnsafe?.user?.id ?? null,
      telegram_username: tg?.initDataUnsafe?.user?.username ?? null,
      started_from: startedFrom,
    }));
    logLine(`Соединение с ${characterName} установлено.`);
  });

  socket.addEventListener("message", async (event) => {
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch {
      logError("Получен неожиданный ответ от сервера.");
      return;
    }

    if (payload.type === "call.ready") {
      logLine(`${payload.character.name} готов говорить.`);
      return;
    }

    if (payload.type === "call.balance_limit") {
      if (typeof payload.has_call_access === "boolean") callAccessAvailable = payload.has_call_access;
      manuallyClosed = true;
      return;
    }

    if (payload.type === "session.created" || payload.type === "session.updated") {
      logLine("Аудиосессия готова.");
      return;
    }

    if (payload.type === "response.audio.delta" && payload.delta) {
      playbackQueue.push(decodePcm16(payload.delta, providerOutputSampleRate));
      assistantResponseActive = true;
      await playNextChunk();
      return;
    }

    if (payload.type === "call.transcript" && payload.transcript) {
      const speaker = payload.role === "user" ? "Вы" : characterName;
      logLine(`${speaker}: ${payload.transcript}`);
      recordConversationLine(payload.role, payload.transcript);
      if (payload.role === "user" && shouldAutoEndCall(payload.transcript)) {
        logLine("Похоже, вы завершили разговор. Закрываю звонок.");
        endCall("auto-end");
      }
      return;
    }

    if (payload.type === "call.end_requested") {
      pendingAutoEnd = true;
      logLine(`${characterName} завершает разговор.`);
      if (!assistantResponseActive && !speaking && !playbackQueue.length) {
        endCall("auto-end");
      }
      return;
    }

    if (payload.type === "response.created") {
      assistantResponseActive = true;
      responseRequested = false;
      if (cancelPendingOnCreate) {
        cancelPendingOnCreate = false;
        cancelInFlight = true;
        socket.send(JSON.stringify({ type: "response.cancel" }));
      }
      return;
    }

    if (payload.type === "input_audio_buffer.committed") {
      commitPending = false;
      if (cancelInFlight || assistantResponseActive) {
        pendingResponseAfterCommit = true;
      } else {
        requestAssistantReply();
        bufferedAudioMs = 0;
      }
      return;
    }

    if (payload.type === "input_audio_buffer.cleared") {
      commitPending = false;
      return;
    }

    if (payload.type === "response.done") {
      assistantResponseActive = false;
      awaitingResponse = false;
      if (cancelInFlight) {
        cancelInFlight = false;
        if (pendingResponseAfterCommit) {
          pendingResponseAfterCommit = false;
          requestAssistantReply();
          bufferedAudioMs = 0;
        }
      }
      if (pendingAutoEnd && !speaking && !playbackQueue.length) {
        endCall("auto-end");
      }
      return;
    }

    if (payload.type === "error") {
      const message = payload.message || payload.error?.message || "unknown";
      awaitingResponse = false;
      responseRequested = false;
      assistantResponseActive = false;
      cancelInFlight = false;
      cancelPendingOnCreate = false;
      if (message.includes("buffer too small")) {
        commitPending = false;
        pendingResponseAfterCommit = false;
        bufferedAudioMs = 0;
      }
      if (message.includes("no active response found")) {
        if (pendingResponseAfterCommit && bufferedAudioMs >= MIN_TURN_AUDIO_MS) {
          pendingResponseAfterCommit = false;
          commitVoiceTurn();
        } else {
          pendingResponseAfterCommit = false;
        }
      }
      syncCallControls();
      logError(message);
    }
  });

  attachCommonSocketHandlers();
}

function admitStreamingCall(budgetSeconds) {
  if (callActive || manuallyClosed || queueTimedOut) return;
  callQueued = false;
  connecting = false;
  stopRingbackTone();
  stopAssistantPlayback();
  callActive = true;
  startCallTimer(budgetSeconds);
  setConnectionState("На линии", true);
  syncCallControls();
  callConnectedRequest = fetch(`/api/call-sessions/${callSessionId}/connected`, {method: "POST"}).catch(() => null);
  logLine(`Соединение с ${characterName} установлено.`);
}

function connectStreamingCall(sessionPayload, throughRelay = false) {
  providerConversationId = null;
  const path = throughRelay ? sessionPayload.relay_path : sessionPayload.socket_path;
  const url = path ? new URL(path, window.location.href) : null;
  if (url) url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const connection = new WebSocket(url || sessionPayload.signed_url);
  socket = connection;
  let busy = false;
  const retry = () => {
    if (connection !== socket || throughRelay || !sessionPayload.relay_path || busy ||
        manuallyClosed || callActive || callQueued || queueTimedOut) return false;
    setConnectionState("Продолжаем дозваниваться..", false);
    connectStreamingCall(sessionPayload, true);
    if (connection.readyState < WebSocket.CLOSING) connection.close();
    return true;
  };
  const deadline = (sessionPayload.relay_path || sessionPayload.socket_path) ? setTimeout(() => {
    if (connection !== socket || callActive || callQueued || queueTimedOut || manuallyClosed) return;
    if (!retry()) connection.close();
  }, path ? 15000 : 5000) : null;

  connection.addEventListener("open", () => {
    if (connection !== socket || manuallyClosed) return;
    stopRingbackTone();
    if (!throughRelay) setConnectionState("Подключаем к разговору…", false);
    syncCallControls();
    if (sessionPayload.conversation_initiation_client_data) {
      connection.send(JSON.stringify(sessionPayload.conversation_initiation_client_data));
    }
  });

  connection.addEventListener("message", async (event) => {
    if (connection !== socket || manuallyClosed) return;
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch {
      return;
    }

    const conversationMetadata = payload.conversation_initiation_metadata_event || payload.conversation_initiation_metadata || {};
    providerConversationId = conversationMetadata.conversation_id || payload.conversation_id || providerConversationId;
    const inputRate = parseSampleRate(conversationMetadata.user_input_audio_format);
    const outputRate = parseSampleRate(conversationMetadata.agent_output_audio_format);
    if (inputRate) {
      providerInputSampleRate = inputRate;
    }
    if (outputRate) {
      providerOutputSampleRate = outputRate;
    }

    if (payload.type === "ping") {
      connection.send(JSON.stringify({
        type: "pong",
        event_id: payload.ping_event?.event_id,
      }));
      return;
    }

    if (payload.type === "conversation_initiation_metadata") {
      if (!sessionPayload.socket_path) clearTimeout(deadline);
      return;
    }

    if (payload.type === "queue_status") {
      clearTimeout(deadline);
      const status = payload.queue_status_event?.status;
      if (status === "waiting" && !callActive) {
        if (!callQueued) {
          void fetch(`/api/call-sessions/${callSessionId}/queued`, {method: "POST"}).catch(() => null);
        }
        callQueued = true;
        setConnectionState("Все линии заняты. Ожидаем подключения — до 3 минут.", false);
        logLine("Вы в очереди. Соединим автоматически, когда освободится линия. Время ожидания не расходует минуты.");
        syncCallControls();
      } else if (status === "admitted") {
        admitStreamingCall(sessionPayload.call_budget_seconds);
      } else if (status === "timed_out") {
        queueTimedOut = true;
        setConnectionState("Время ожидания истекло. Попробуйте позвонить позже.", false);
      }
      return;
    }

    // Immediate connections have no queue_status; wait for actual conversation activity.
    // Queue hold audio arrives after the waiting event and must not start the timer.
    if (!callQueued && ["audio", "user_transcript", "agent_response", "agent_response_correction"].includes(payload.type)) {
      clearTimeout(deadline);
      admitStreamingCall(sessionPayload.call_budget_seconds);
    }

    if (payload.type === "audio" && payload.audio_event?.audio_base_64) {
      playbackQueue.push(decodePcm16(payload.audio_event.audio_base_64, providerOutputSampleRate));
      assistantResponseActive = !callQueued;
      await playNextChunk();
      return;
    }

    if (payload.type === "user_transcript" && payload.user_transcription_event?.user_transcript) {
      const transcript = payload.user_transcription_event.user_transcript;
      logLine(`Вы: ${transcript}`);
      recordConversationLine("user", transcript);
      if (shouldAutoEndCall(transcript)) {
        logLine("Похоже, вы завершили разговор. Закрываю звонок.");
        endCall("auto-end");
      }
      return;
    }

    if (payload.type === "agent_response" && payload.agent_response_event?.agent_response) {
      const { transcript, reason } = extractAssistantEndCall(payload.agent_response_event.agent_response);
      if (transcript) {
        logLine(`${characterName}: ${transcript}`);
        recordConversationLine("agent", transcript);
      }
      if (reason) {
        logLine(`${characterName} завершает разговор.`);
        pendingAutoEnd = true;
        if (!assistantResponseActive && !speaking && !playbackQueue.length) {
          endCall("auto-end");
        }
      }
      return;
    }

    if (payload.type === "agent_response_correction" && payload.agent_response_correction_event?.corrected_agent_response) {
      const { transcript, reason } = extractAssistantEndCall(payload.agent_response_correction_event.corrected_agent_response);
      if (transcript) {
        logLine(`${characterName}: ${transcript}`);
        recordConversationLine("agent", transcript, { replaceLastSameRole: true });
      }
      if (reason) {
        logLine(`${characterName} завершает разговор.`);
        pendingAutoEnd = true;
        if (!assistantResponseActive && !speaking && !playbackQueue.length) {
          endCall("auto-end");
        }
      }
      return;
    }

    if (payload.type === "interruption") {
      stopAssistantPlayback();
      return;
    }

    if (payload.type === "error") {
      if (isCallCapacityError(payload)) {
        busy = true;
        clearTimeout(deadline);
        connection.close();
        return;
      }
      const message = payload.message || payload.error?.message || "unknown";
      setConnectionState("Ошибка соединения", false);
      logLine(`Ошибка звонка: ${message}`);
    }
  });

  attachCommonSocketHandlers(connection, (event) => {
    clearTimeout(deadline);
    return event.code !== 4300 && !busy && !isCallCapacityError(event.code) && !isCallCapacityError(event.reason) && retry();
  }, () => busy);
}

async function connect() {
  connecting = true;
  callQueued = false;
  queueTimedOut = false;
  callConnectedRequest = null;
  manuallyClosed = false;
  callEndReason = null;
  finishingCallSession = false;
  syncCallControls();
  await startRingbackTone();

  if (realtimeProvider !== "openai") {
    const sessionPayload = await startCallSession();
    connectStreamingCall(sessionPayload);
    return;
  }

  connectOpenAi();
}

function endCall(reason = "manual") {
  manuallyClosed = true;
  callEndReason = reason;
  pendingAutoEnd = false;
  stopRingbackTone();
  if (socket?.readyState === WebSocket.OPEN) {
    interruptAssistant(reason);
    if (realtimeProvider === "openai") {
      socket.send(JSON.stringify({ type: "call.stop" }));
    }
    socket.close();
    return;
  }

  if (socket?.readyState === WebSocket.CONNECTING) {
    socket.close();
  }
}

micButton.addEventListener("click", async () => {
  if (!callAccessAvailable && !callActive && !connecting) {
    logLine("Доступные минуты исчерпаны. Перейдите в личный кабинет.");
    return;
  }

  if (connecting) {
    if (socket) endCall("manual");
    return;
  }

  if (callActive) {
    endCall("manual");
    return;
  }

  if (requestingMicrophone) return;
  requestingMicrophone = true;
  maxMicIssue = null;
  if (maxMicSettingsButton) maxMicSettingsButton.hidden = true;
  setConnectionState("Запрашиваем доступ к микрофону…", false);
  logLine("Нужен доступ к микрофону, чтобы начать звонок.");

  try {
    await enableMicrophone();
  } catch (error) {
    logLine(`Не удалось получить доступ к микрофону: ${error?.message || error?.error?.code || "ошибка доступа"}`);
    if (isMaxMiniapp) {
      maxMicIssue = describeMaxMicrophoneIssue(error);
      setConnectionState(maxMicIssue.message);
      if (maxMicSettingsButton && typeof maxMicrophonePermissions?.[maxMicIssue.settings] === "function") {
        maxMicSettingsButton.textContent = maxMicIssue.button;
        maxMicSettingsButton.hidden = false;
      }
    } else {
      setConnectionState("Микрофон не разрешён", false);
    }
    syncCallControls();
    return;
  } finally {
    requestingMicrophone = false;
  }

  setConnectionState("Соединяем…", false);
  logLine(`Звоним ${characterName}…`);
  try {
    await connect();
  } catch (error) {
    connecting = false;
    stopRingbackTone();
    if (error.code === "minutes_exhausted") callAccessAvailable = false;
    syncCallControls();
    setConnectionState(!callAccessAvailable ? "Доступные минуты исчерпаны"
      : maxCallAvailabilityUrl && isCallCapacityError(error) ? MAX_BUSY_MESSAGE : "Соединение не удалось", false);
    logLine(error instanceof Error ? error.message : String(error));
    await finishCallSession("setup_failed");
  }
});

maxMicSettingsButton?.addEventListener("click", async () => {
  if (!maxMicIssue?.settings) return;
  const {settings, message} = maxMicIssue;
  maxMicSettingsButton.disabled = true;
  refreshMaxMicPermissions = true;
  try {
    await maxMicrophonePermissions[settings]();
    if (maxMicIssue?.settings === settings) {
      setConnectionState(`${message} Затем снова нажмите «Позвонить».`);
    }
  } catch {
    // The existing status also tells the user where to change the permission manually.
  } finally {
    maxMicSettingsButton.disabled = false;
  }
});

if (maxCallAvailabilityUrl) {
  void initializeMaxMicrophonePermissions()?.catch(() => {});
  void refreshMaxCallAvailability();
  window.setInterval(refreshMaxCallAvailability, 10000);
  document.addEventListener("visibilitychange", refreshMaxCallAvailability);
} else {
  setConnectionState("Готов к звонку", false);
}
updateCallTimer();
syncCallControls();
if (!callAccessAvailable) {
  setConnectionState("Доступные минуты исчерпаны", false);
}
if (callPlansLink) {
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void loadWebAccountSummary(); });
}

webCharacterCardNodes.forEach((node) => {
  node.addEventListener("click", () => {
    closeWebChatSearch();
    switchWebCharacter(node.dataset.characterSlug || "");
  });
});

if (webChatInputNode) {
  webChatInputNode.addEventListener("input", () => {
    updateWebChatComposerState();
  });
  webChatInputNode.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void sendWebChatMessage();
    }
  });
}

if (webChatSendNode) {
  webChatSendNode.addEventListener("click", () => {
    void sendWebChatMessage();
  });
}

if (webChatSearchToggleNode) {
  webChatSearchToggleNode.addEventListener("click", () => {
    if (webChatSearchNode?.hidden) {
      openWebChatSearch();
      return;
    }
    closeWebChatSearch();
  });
}

if (webChatSearchInputNode) {
  webChatSearchInputNode.addEventListener("input", () => {
    webChatSearchQuery = String(webChatSearchInputNode.value || "").trim();
    renderWebChatIntro();
  });
  webChatSearchInputNode.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      closeWebChatSearch();
      webChatInputNode?.focus();
    }
  });
}

if (webChatSearchClearNode) {
  webChatSearchClearNode.addEventListener("click", () => {
    closeWebChatSearch();
    webChatInputNode?.focus();
  });
}

if (webChatBackNode) {
  webChatBackNode.addEventListener("click", () => {
    closeMobileWebChat();
  });
}

if (mobileWebChatMedia.addEventListener) {
  mobileWebChatMedia.addEventListener("change", syncMobileWebLayout);
} else if (mobileWebChatMedia.addListener) {
  mobileWebChatMedia.addListener(syncMobileWebLayout);
}

renderWebChatIntro();
if (hasWebTextChat && window.ChatSyncClient) {
  legacyChatHistories = readLegacyChatHistories();
  chatSyncClient = new window.ChatSyncClient(appUserId, applyChatSyncState);
  chatSyncClient.start();
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void loadWebCallHistory(); });
  window.setInterval(() => { if (!document.hidden && !callActive && !connecting) void loadWebCallHistory(); }, 20000);
  window.setInterval(() => { if (!document.hidden) void loadWebAccountSummary(); }, 30000);
  window.addEventListener("focus", () => { void loadWebAccountSummary(); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void loadWebAccountSummary(); });
}
void loadWebCallHistory();
updateWebChatComposerState();
syncMobileWebLayout();
