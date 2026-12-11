const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/call.js', 'utf8');

function setup(buttonLabel = "", relayPath, socketPath, maxCallAvailabilityUrl, budgetSeconds) {
  const calls = {timers: 0, budgets: [], connected: 0, queued: 0, finish: [], statuses: [], buttons: []};
  const deadlines = new Map();
  class Socket {
    static OPEN = 1;
    static CLOSING = 2;
    constructor(url) { this.url = String(url); this.listeners = {}; this.readyState = 1; }
    addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
    send() {}
    close() { this.readyState = 3; }
    async emit(type, payload = {}) {
      for (const handler of this.listeners[type] || []) await handler(payload);
    }
  }
  const context = {
    console: {log() {}, warn() {}}, WebSocket: Socket,
    URL, window: {location: {href: 'https://example.test/web'}},
    setTimeout(fn, delay) { deadlines.set(delay, fn); return delay; },
    clearTimeout(id) { deadlines.delete(id); },
    providerConversationId: null, socket: null, callActive: false, connecting: true,
    callQueued: false, queueTimedOut: false, manuallyClosed: false, callEndReason: null, callSessionId: 7,
    callConnectedRequest: null, realtimeProvider: socketPath ? 'yandex' : 'elevenlabs', characterName: 'Дед Мороз',
    playbackQueue: [], assistantResponseActive: false,
    providerOutputSampleRate: 16000,
    stopRingbackTone() {}, stopAssistantPlayback() { context.playbackQueue.length = 0; },
    startCallTimer(budget) { calls.timers++; calls.budgets.push(budget); }, stopCallTimer() {},
    setConnectionState(text) { calls.statuses.push(text); }, logLine() {},
    updateWaveLiveState() {}, updateWebChatComposerState() {}, isArchivedWebCharacter() { return false; },
    setMicButtonState(text, disabled) { calls.buttons.push({text, disabled}); }, setMicButtonTone() {},
    body: {dataset: {callButtonLabel: buttonLabel}},
    callPlansLink: null, callAccessAvailable: true, parseSampleRate() { return null; },
    maxCallAvailabilityUrl, MAX_BUSY_MESSAGE: "Линия сейчас занята",
    decodePcm16() { return 'audio'; }, async playNextChunk() {},
    fetch(path) {
      if (path.endsWith('/queued')) calls.queued++;
      else calls.connected++;
      return Promise.resolve({ok: true});
    },
    finishCallSession(reason) { calls.finish.push(reason); }, loadWebCallHistory() {},
  };
  vm.createContext(context);
  for (const name of ['syncCallControls', 'isCallCapacityError', 'attachCommonSocketHandlers', 'admitStreamingCall', 'connectStreamingCall']) {
    const start = source.indexOf(`function ${name}(`);
    assert.notEqual(start, -1);
    const next = source.slice(start + 1).search(/\n(?:async )?function /);
    vm.runInContext(source.slice(start, next < 0 ? undefined : start + 1 + next), context);
  }
  context.connectStreamingCall({
    signed_url: 'wss://example.invalid', relay_path: relayPath, socket_path: socketPath,
    call_budget_seconds: budgetSeconds,
    conversation_initiation_client_data: socketPath ? undefined : {},
  });
  return {context, calls, deadlines, socket: context.socket,
    message: (data) => context.socket.emit('message', {data: JSON.stringify(data)})};
}

test('only an admitted call starts counting down its available balance', async () => {
  const {calls, message} = setup('', undefined, '/ws/yandex/7', undefined, 60);
  await message({type: 'queue_status', queue_status_event: {status: 'waiting'}});
  await message({type: 'audio'});
  assert.deepEqual(calls.budgets, []);
  await message({type: 'queue_status', queue_status_event: {status: 'admitted'}});
  assert.deepEqual(calls.budgets, [60]);
});

test('a provider capacity rejection shows busy and skips a relay retry', async () => {
  const {context, calls, socket, message} = setup('', '/ws/elevenlabs/7');
  await message({type: 'error', error: {code: 'too_many_concurrent_requests'}});
  await socket.emit('close', {code: 1006});
  assert.equal(context.socket, socket);
  assert.equal(calls.statuses.at(-1), 'Все линии заняты. Попробуйте чуть позже');
  assert.deepEqual(calls.finish, ['provider_busy']);
  assert.equal(calls.timers, 0);
});

test('server WebSocket capacity close shows busy for Yandex', async () => {
  const {calls, socket} = setup('', undefined, '/ws/yandex/7');
  await socket.emit('close', {code: 1013});
  assert.equal(calls.statuses.at(-1), 'Все линии заняты. Попробуйте чуть позже');
  assert.deepEqual(calls.finish, ['provider_busy']);
});

test('MAX shows the idle busy label after a capacity rejection', async () => {
  const {calls, socket} = setup('', undefined, '/ws/yandex/7', '/availability');
  await socket.emit('close', {code: 1013});
  assert.equal(calls.statuses.at(-1), 'Линия сейчас занята');
});

test('MAX refreshes the indicator without replacing a newer call status', async () => {
  let resolveResponse;
  const statuses = [];
  const context = {
    AbortSignal, document: {hidden: false}, maxCallAvailabilityUrl: '/availability',
    MAX_BUSY_MESSAGE: 'Линия сейчас занята', callActive: false, connecting: false,
    requestingMicrophone: false, maxMicIssue: null, checkingCallAvailability: false, connectionStateVersion: 0,
    setConnectionState(text, live = false) { statuses.push([text, live]); context.connectionStateVersion++; },
    fetch() { return new Promise((resolve) => { resolveResponse = resolve; }); },
  };
  vm.createContext(context);
  const start = source.indexOf('async function refreshMaxCallAvailability(');
  vm.runInContext(source.slice(start, source.indexOf('\nfunction ', start)), context);
  for (const [state, expected] of [['busy', ['Линия сейчас занята', false]], ['ready', ['Готов к звонку', true]]]) {
    const refresh = context.refreshMaxCallAvailability();
    resolveResponse({ok: true, json: async () => ({state})});
    await refresh;
    assert.deepEqual(statuses.at(-1), expected);
  }
  const refresh = context.refreshMaxCallAvailability();
  context.setConnectionState('На линии', true);
  resolveResponse({ok: true, json: async () => ({state: 'busy'})});
  await refresh;
  assert.deepEqual(statuses.at(-1), ['На линии', true]);
});

test('Yandex uses the application socket and starts timing with audio', async () => {
  const {socket, calls, deadlines, message} = setup('', undefined, '/ws/yandex/7');
  assert.equal(socket.url, 'wss://example.test/ws/yandex/7');
  await socket.emit('open');
  await message({type: 'conversation_initiation_metadata'});
  assert.equal(calls.timers, 0);
  assert.equal(deadlines.has(15000), true);
  await message({type: 'audio', audio_event: {audio_base_64: 'AAAA'}});
  assert.equal(calls.connected, 1);
  assert.equal(deadlines.has(15000), false);
  await socket.emit('close', {code: 1000});
  assert.deepEqual(calls.finish, ['disconnect']);
});

test('direct timeout retries once without finishing the call or accepting stale events', async () => {
  const {context, calls, deadlines, socket, message} = setup('', '/ws/elevenlabs/7');
  deadlines.get(5000)();
  assert.equal(context.socket.url, 'wss://example.test/ws/elevenlabs/7');
  assert.equal(socket.readyState, 3);
  assert.equal(calls.statuses.at(-1), 'Продолжаем дозваниваться..');
  await socket.emit('close', {code: 1006});
  await socket.emit('message', {data: JSON.stringify({type: 'audio'})});
  assert.deepEqual(calls.finish, []);
  assert.equal(calls.timers, 0);
  await message({type: 'audio', audio_event: {audio_base_64: 'AAAA'}});
  assert.equal(calls.timers, 1);
  assert.equal(deadlines.has(15000), false);
  await context.socket.emit('close', {code: 1006});
  assert.deepEqual(calls.finish, ['disconnect']);
});

test('a direct close retries, but a second failure finishes the call', async () => {
  const {context, calls, socket} = setup('', '/ws/elevenlabs/7');
  await socket.emit('close', {code: 1006});
  const relay = context.socket;
  assert.notEqual(relay, socket);
  await relay.emit('close', {code: 1006});
  assert.equal(context.socket, relay);
  assert.deepEqual(calls.finish, ['disconnect']);
});

test('admission, queueing and manual cancellation suppress retry', async () => {
  for (const phase of ['active', 'queued', 'cancelled']) {
    const {context, socket, message, deadlines} = setup('', '/ws/elevenlabs/7');
    if (phase === 'active') await message({type: 'audio'});
    if (phase === 'queued') await message({type: 'queue_status', queue_status_event: {status: 'waiting'}});
    if (phase === 'cancelled') context.manuallyClosed = true;
    deadlines.get(5000)?.();
    await socket.emit('close', {code: 1006});
    assert.equal(context.socket, socket, phase);
  }
});

test('hold audio and metadata do not start a call; admission starts it once', async () => {
  const {context, calls, socket, message} = setup();
  await socket.emit('open');
  await message({type: 'conversation_initiation_metadata'});
  await message({type: 'queue_status', queue_status_event: {status: 'waiting'}});
  await message({type: 'queue_status', queue_status_event: {status: 'waiting'}});
  assert.equal(calls.queued, 1);
  await message({type: 'audio', audio_event: {audio_base_64: 'AAAA'}});
  assert.equal(calls.timers, 0);
  assert.equal(context.callActive, false);
  assert.equal(calls.buttons.at(-1).text, 'Отменить ожидание');
  assert.equal(calls.buttons.at(-1).disabled, false);
  await message({type: 'queue_status', queue_status_event: {status: 'admitted'}});
  await message({type: 'audio', audio_event: {audio_base_64: 'AAAA'}});
  assert.equal(calls.timers, 1);
  assert.equal(calls.connected, 1);
  assert.equal(context.callActive, true);
  assert.equal(context.callQueued, false);
});

test('immediate conversation starts on activity, without a queue event', async () => {
  const {calls, socket, message} = setup();
  await socket.emit('open');
  assert.equal(calls.timers, 0);
  await message({type: 'audio', audio_event: {audio_base_64: 'AAAA'}});
  assert.equal(calls.timers, 1);
});

test('queue timeout survives socket close and never starts the timer', async () => {
  const {calls, socket, message} = setup();
  await socket.emit('open');
  await message({type: 'queue_status', queue_status_event: {status: 'waiting'}});
  await message({type: 'queue_status', queue_status_event: {status: 'timed_out'}});
  await socket.emit('close', {code: 4300});
  assert.match(calls.statuses.at(-1), /Время ожидания истекло/);
  assert.deepEqual(calls.finish, ['queue_timeout']);
  assert.equal(calls.timers, 0);
});

test('late admission after manual cancellation cannot start the timer', async () => {
  const {context, calls, message} = setup();
  context.manuallyClosed = true;
  await message({type: 'queue_status', queue_status_event: {status: 'admitted'}});
  assert.equal(calls.timers, 0);
  assert.equal(calls.connected, 0);
});


test('custom corporate button label returns after a call finishes', () => {
  const {context, calls} = setup('Позвонить Деду Морозу');
  context.connecting = false;
  context.callActive = false;
  context.syncCallControls();
  assert.equal(calls.buttons.at(-1).text, 'Позвонить Деду Морозу');
  context.callActive = true;
  context.syncCallControls();
  assert.equal(calls.buttons.at(-1).text, 'Завершить');
  context.callActive = false;
  context.syncCallControls();
  assert.equal(calls.buttons.at(-1).text, 'Позвонить Деду Морозу');
});
