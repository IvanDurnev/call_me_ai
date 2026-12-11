const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('static/messenger-connect.js', 'utf8');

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
        return {ok: true, json: async () => ({ok: true, notified: true})};
      },
    };
    vm.createContext(context);
    vm.runInContext(source, context);
    await context.submitConnection('send', 'test@example.test');
    assert.equal(nodes.get('connect-email-form').hidden, true);
    assert.equal(nodes.get('connect-code-form').hidden, false);
    assert.equal(closed, 0);
    await vm.runInContext('submitConnection("verify", requestedEmail, "01234")', context);
    assert.deepEqual(requests[1], {
      path: `/api/connect-account/${channel}`,
      action: 'verify', email: 'test@example.test', code: '01234', init_data: 'signed-launch',
    });
    assert.equal(nodes.get('connect-code-form').hidden, true);
    assert.equal(closed, 1);
  }
});

test('MAX routes the open_app start parameter to the connection form', () => {
  const destinations = [];
  vm.runInNewContext(fs.readFileSync('static/max-auth.js', 'utf8'), {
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
