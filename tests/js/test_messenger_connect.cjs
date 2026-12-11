const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('static/messenger-connect.js', 'utf8');
const maxAuth = fs.readFileSync('static/max-auth.js', 'utf8');
const maxAuthBootstrap = maxAuth.slice(0, maxAuth.indexOf('\nif (maxConnectAccountUrl'));

test('Telegram Main Mini App opens the connection form only for an unlinked account', async () => {
  const telegramAuth = fs.readFileSync('static/telegram-auth.js', 'utf8');
  for (const linked of [true, false]) {
    const destinations = [];
    const context = {
      document: {
        body: {dataset: {
          telegramAuthUrl: '/auth/telegram-miniapp', telegramConnectAccountUrl: '/connect-account/telegram',
        }},
        getElementById: () => null,
      },
      window: {
        Telegram: {WebApp: {initData: 'signed-launch', ready() {}, expand() {}, close: () => assert.fail()}},
        location: {replace: (url) => destinations.push(url)},
      },
      async fetch(url, {body}) {
        assert.equal(url, '/auth/telegram-miniapp');
        assert.equal(JSON.parse(body).connect_in_app, true);
        return {ok: linked, json: async () => ({ok: linked, connect_required: !linked})};
      },
    };
    vm.createContext(context);
    vm.runInContext(telegramAuth.slice(0, telegramAuth.lastIndexOf('\nbootstrapTelegramAuth();')), context);
    await context.bootstrapTelegramAuth();
    assert.deepEqual(destinations, linked ? [] : ['/connect-account/telegram']);
  }
});

test('the email mini-app verifies the code for the same address and closes after confirmation', async () => {
  for (const channel of ['telegram', 'max']) {
    const requests = [];
    let closed = 0;
    const bridge = {initData: 'signed-launch', close() { closed++; }};
    const nodes = new Map();
    const context = {
      document: {
        body: {dataset: {connectChannel: channel, connectUrl: `/api/connect-account/${channel}`}},
        getElementById(id) {
          if (!nodes.has(id)) nodes.set(id, {querySelectorAll: () => [], addEventListener() {}, focus() {}});
          return nodes.get(id);
        },
      },
      window: channel === 'max' ? {WebApp: bridge} : {Telegram: {WebApp: bridge}},
      async fetch(path, {body}) {
        requests.push({path, ...JSON.parse(body)});
        const registration = channel === 'max';
        return {ok: true, json: async () => ({
          ok: true, notified: true, ...(requests.at(-1).action === 'send' && {registration_required: registration}),
        })};
      },
    };
    vm.createContext(context);
    vm.runInContext(source, context);
    await context.submitConnection('send', 'test@example.test');
    assert.equal(nodes.get('connect-email-form').hidden, true);
    assert.equal(nodes.get('connect-code-form').hidden, false);
    assert.equal(closed, 0);
    const newAccount = channel === 'max';
    assert.equal(nodes.get('connect-registration').hidden, !newAccount);
    assert.equal(nodes.get('connect-consent').required, newAccount);
    nodes.get('connect-consent').checked = newAccount;
    await vm.runInContext('submitConnection("verify", requestedEmail, "01234")', context);
    assert.deepEqual(requests[1], {
      path: `/api/connect-account/${channel}`,
      action: 'verify', email: 'test@example.test', code: '01234', init_data: 'signed-launch',
      consent_to_personal_data: newAccount,
    });
    assert.equal(nodes.get('connect-code-form').hidden, true);
    assert.equal(closed, 1);
  }
});

test('MAX routes the open_app start parameter to the connection form', () => {
  const destinations = [];
  vm.runInNewContext(maxAuth, {
    document: {
      body: {dataset: {maxConnectAccountUrl: '/connect-account/max'}},
      getElementById: () => null,
    },
    window: {
      WebApp: {initDataUnsafe: {start_param: 'connect_account'}},
      location: {replace: (url) => destinations.push(url)},
    },
  });
  assert.deepEqual(destinations, ['/connect-account/max']);
});

test('MAX Start opens the same form for an unlinked account without closing the mini-app', async () => {
  const destinations = [];
  const context = {
    document: {
      body: {dataset: {maxAuthUrl: '/auth/max-miniapp', maxConnectAccountUrl: '/connect-account/max'}},
      getElementById: () => null,
    },
    window: {
      WebApp: {initData: 'signed-launch', close: () => assert.fail('MAX should stay open')},
      location: {replace: (url) => destinations.push(url)},
    },
    async fetch(url, {body}) {
      assert.equal(url, '/auth/max-miniapp');
      assert.equal(JSON.parse(body).connect_in_app, true);
      return {ok: false, status: 404, json: async () => ({ok: false, connect_required: true})};
    },
  };
  vm.createContext(context);
  vm.runInContext(maxAuthBootstrap, context);
  await context.bootstrapMaxAuth();
  assert.deepEqual(destinations, ['/connect-account/max']);
});

test('MAX navigates to contacts only after the browser confirms the session cookie', async () => {
  for (const active of [true, false]) {
    const destinations = [];
    const requests = [];
    const status = {};
    const button = {};
    const body = {dataset: {}};
    const context = {
      document: {body, getElementById: (id) => id === 'max-auth-status' ? status : button},
      window: {
        WebApp: {initData: 'signed-launch'},
        location: {replace: (url) => destinations.push(url)},
      },
      async fetch(url) {
        requests.push(url);
        if (url === '/auth/max-miniapp') {
          return {ok: true, json: async () => ({ok: true, user: {name: 'User'}})};
        }
        return {ok: active, status: active ? 200 : 401};
      },
    };
    body.dataset = {
      maxAuthUrl: '/auth/max-miniapp', maxSessionUrl: '/auth/max-miniapp/session',
      maxAuthMode: 'redirect', maxNextUrl: '/max/miniapp', maxKeepOpen: 'true',
    };
    vm.createContext(context);
    vm.runInContext(maxAuthBootstrap, context);
    await context.bootstrapMaxAuth();
    assert.deepEqual(requests, ['/auth/max-miniapp', '/auth/max-miniapp/session']);
    assert.deepEqual(destinations, active ? ['/max/miniapp'] : []);
    if (!active) {
      assert.match(status.textContent, /не сохранил вход/);
      assert.equal(button.target, '_blank');
    }
  }
});
