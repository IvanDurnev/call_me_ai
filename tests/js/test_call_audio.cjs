const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('static/call.js', 'utf8');

function audioContext({isMaxMiniapp = true, autoGainControl, mobileTouch = true, maxPlatform = 'android',
    maxMicrophonePermissions = null} = {}) {
  const connections = [];
  const mediaRequests = [];
  const createNode = (name) => ({
    name,
    gain: {value: 1},
    connect(destination) { connections.push([name, destination.name, this.gain.value]); },
  });
  const microphone = {getAudioTracks: () => [{getSettings: () => ({autoGainControl})}]};
  const context = {
    body: {dataset: {audioMode: isMaxMiniapp ? 'default' : 'loudspeaker'}},
    isMaxMiniapp,
    maxPlatform, maxMicrophonePermissions, maxMicInitialization: null, refreshMaxMicPermissions: false,
    DOMException,
    navigator: {
      userAgent: 'Desktop user agent',
      maxTouchPoints: mobileTouch ? 5 : 0,
      mediaDevices: {
        getUserMedia: async (constraints) => {
          mediaRequests.push(constraints);
          return microphone;
        },
        getSupportedConstraints: () => ({echoCancellation: true, noiseSuppression: true, autoGainControl: true}),
      },
    },
    window: {matchMedia: () => ({matches: mobileTouch})},
    AudioContext: class {
      destination = createNode('output');
      createMediaStreamSource() { return createNode('microphone'); }
      createScriptProcessor() { return createNode('processor'); }
      createGain() { return createNode('gain'); }
    },
    processorNode: null, audioContext: null, mediaStream: null, mediaSource: null, monitorGain: null,
  };
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf('const AUDIO_MODE'), source.indexOf('const TARGET_PLAYBACK_RMS')), context);
  for (const [start, end] of [
    ['function buildMicrophoneConstraints(', 'function ensureAssistantOutputChain('],
    ['function initializeMaxMicrophonePermissions(', 'async function enableMicrophone('],
  ]) {
    vm.runInContext(source.slice(source.indexOf(start), source.indexOf(end)), context);
  }
  return {context, connections, mediaRequests};
}

test('MAX requests voice processing and uses mobile playback on touch devices with a desktop user agent', () => {
  const {context} = audioContext();
  assert.equal(vm.runInContext('OUTPUT_GAIN', context), 3.8);
  assert.deepEqual(JSON.parse(JSON.stringify(context.buildMicrophoneConstraints())), {
    audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true},
  });
  const desktop = audioContext({mobileTouch: false}).context;
  assert.equal(vm.runInContext('OUTPUT_GAIN', desktop), 1);
});

test('MAX boosts the microphone before voice detection only when native gain control is unavailable', async () => {
  for (const autoGainControl of [true, false, undefined]) {
    const {context, connections} = audioContext({autoGainControl});
    await context.ensureAudioPipeline();
    assert.deepEqual(connections[0], ['microphone', autoGainControl === true ? 'processor' : 'gain', 1]);
    if (autoGainControl !== true) assert.deepEqual(connections[1], ['gain', 'processor', 1.5]);
  }
  const browser = audioContext({isMaxMiniapp: false, autoGainControl: false});
  await browser.context.ensureAudioPipeline();
  assert.deepEqual(browser.connections[0], ['microphone', 'processor', 1]);
});

test('MAX Android requests only microphone permission through the bridge before starting audio capture', async () => {
  const bridge = {
    isInited: false,
    async init() { this.isInited = true; },
    async requestAccess(permissions) {
      assert.equal(this.isInited, true);
      assert.deepEqual(Array.from(permissions), ['mic']);
      assert.equal(mediaRequests.length, 0);
      return {mic: {appAccessGranted: true, systemAccessGranted: true}};
    },
  };
  const {context, mediaRequests} = audioContext({maxMicrophonePermissions: bridge});
  await context.ensureAudioPipeline();
  assert.equal(mediaRequests.length, 1);
});

test('MAX distinguishes the mini-app and Android settings when either level denies permission', async () => {
  for (const [mode, settings] of [['app', 'openMaxSettings'], ['system', 'openSystemSettings']]) {
    for (const rejected of [true, false]) {
      const bridge = {
        isInited: true,
        async requestAccess() {
          if (rejected) throw {error: {code: `client.permissions_request_access.mic_${mode}_permission_denied`}};
          return {mic: {appAccessGranted: mode !== 'app', systemAccessGranted: mode !== 'system'}};
        },
      };
      const {context, mediaRequests} = audioContext({maxMicrophonePermissions: bridge});
      await assert.rejects(context.ensureAudioPipeline(), (error) => {
        assert.equal(context.describeMaxMicrophoneIssue(error).settings, settings);
        return true;
      });
      assert.equal(mediaRequests.length, 0);
    }
  }
});

test('MAX Web lets the browser ask for its own permission after MAX grants access', async () => {
  const {context, mediaRequests} = audioContext({
    maxPlatform: 'web',
    maxMicrophonePermissions: {
      isInited: true,
      async requestAccess() { return {mic: {appAccessGranted: true, systemAccessGranted: false}}; },
    },
  });
  await context.ensureAudioPipeline();
  assert.equal(mediaRequests.length, 1);
});
