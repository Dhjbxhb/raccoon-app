import { clearStoredToken, setStoredToken } from '../utils/auth';
import { fetchTurnCredentials, getIceServers } from './webrtcConfig';

const originalFetch = global.fetch;
const createToken = (id, expiresAt = Date.now() / 1000 + 3600) =>
  `header.${btoa(JSON.stringify({ id, exp: expiresAt }))}.signature`;
const credentialResponse = (username) => ({
  ok: true,
  json: async () => ({
    username,
    credential: 'test-credential',
    ttl: 3600,
    uris: ['turn:turn.example.test:3478']
  })
});
const relayServers = () => getIceServers().iceServers.filter(({ username }) => username);

beforeEach(() => {
  global.fetch = jest.fn();
});

afterEach(() => {
  clearStoredToken();
  getIceServers();
  global.fetch = originalFetch;
  jest.restoreAllMocks();
});

test('skips requests for anonymous and expired sessions', async () => {
  expect(await fetchTurnCredentials()).toEqual([]);
  setStoredToken(createToken('expired', Date.now() / 1000 - 1));
  expect(await fetchTurnCredentials()).toEqual([]);
  expect(global.fetch).not.toHaveBeenCalled();
  expect(getIceServers().iceServers).toHaveLength(3);
});

test('sends bearer auth, coalesces requests and reuses an active session cache', async () => {
  const token = createToken('guest');
  setStoredToken(token);
  global.fetch.mockResolvedValue(credentialResponse('guest'));

  const [first, second] = await Promise.all([fetchTurnCredentials(), fetchTurnCredentials()]);
  expect(first).toEqual(second);
  expect(first[0].username).toBe('guest');
  expect(await fetchTurnCredentials()).toEqual(first);
  expect(global.fetch).toHaveBeenCalledTimes(1);
  expect(global.fetch).toHaveBeenCalledWith(expect.stringMatching(/\/api\/turn-credentials$/), {
    headers: { Authorization: `Bearer ${token}` },
    cache: 'no-store',
    signal: expect.any(AbortSignal)
  });

  clearStoredToken();
  expect(relayServers()).toEqual([]);
});

test('discards an in-flight response from a previous session', async () => {
  setStoredToken(createToken('first'));
  let resolveFirst;
  global.fetch.mockImplementationOnce(() => new Promise((resolve) => {
    resolveFirst = resolve;
  }));
  const first = fetchTurnCredentials();

  setStoredToken(createToken('second'));
  expect(relayServers()).toEqual([]);
  global.fetch.mockResolvedValueOnce(credentialResponse('second'));
  await fetchTurnCredentials();
  resolveFirst(credentialResponse('first'));

  expect(await first).toEqual([]);
  expect(relayServers()[0].username).toBe('second');
});

test('keeps STUN and drops cached relay credentials if a refresh is forbidden', async () => {
  const clock = jest.spyOn(Date, 'now');
  const start = Date.now();
  setStoredToken(createToken('member'));
  global.fetch.mockResolvedValueOnce(credentialResponse('member'));
  await fetchTurnCredentials();

  clock.mockReturnValue(start + 46 * 60 * 1000);
  global.fetch.mockResolvedValueOnce({ ok: false, status: 403 });
  expect(await fetchTurnCredentials()).toEqual([]);
  expect(getIceServers().iceServers).toHaveLength(3);
});

test('times out a stalled request and lets the same session retry', async () => {
  jest.useFakeTimers();
  jest.spyOn(console, 'error').mockImplementation(() => {});
  try {
    setStoredToken(createToken('member'));
    global.fetch.mockImplementationOnce((_url, { signal }) => new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
    }));

    const first = fetchTurnCredentials();
    jest.advanceTimersByTime(5000);
    expect(await first).toEqual([]);
    global.fetch.mockResolvedValueOnce(credentialResponse('member'));
    expect((await fetchTurnCredentials())[0].username).toBe('member');
  } finally {
    jest.useRealTimers();
  }
});
