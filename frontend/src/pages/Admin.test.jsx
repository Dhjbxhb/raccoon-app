import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import Admin from './Admin';

const mockNavigate = jest.fn();
const mockAdmin = { user_id: 'synthetic-admin', is_admin: true };
jest.mock('react-router-dom', () => ({ useNavigate: () => mockNavigate }), { virtual: true });
jest.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: mockAdmin }) }));
jest.mock('@/components/admin/AdminActionLogs', () => ({ __esModule: true, default: () => null }));

const response = {
  ok: true,
  json: async () => ({
    overview: {}, live: {}, today: {}, comparisons: {}, alerts: {}, weekly: {}, monthly: {},
    users: [], reports: [], sessions: [], matches: [], countries: [], data: [],
    pagination: { page: 1, total: 0, pages: 1 },
  }),
};

let root;
let container;
let previousFetch;
let previousActEnvironment;
let previousToken;

beforeEach(() => {
  previousActEnvironment = globalThis.IS_REACT_ACT_ENVIRONMENT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  previousFetch = globalThis.fetch;
  previousToken = localStorage.getItem('raccoon_token');
  localStorage.setItem('raccoon_token', 'synthetic-test-token');
  globalThis.fetch = jest.fn().mockResolvedValue(response);
  jest.useFakeTimers();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  if (root) await act(async () => { root.unmount(); });
  container.remove();
  jest.useRealTimers();
  globalThis.fetch = previousFetch;
  globalThis.IS_REACT_ACT_ENVIRONMENT = previousActEnvironment;
  if (previousToken === null) localStorage.removeItem('raccoon_token');
  else localStorage.setItem('raccoon_token', previousToken);
});

const mount = () => act(async () => { root.render(<Admin />); });
const tab = label => act(async () => {
  Array.from(container.querySelectorAll('button')).find(button => button.textContent.trim() === label).click();
});
const paths = () => globalThis.fetch.mock.calls.map(([url]) => url.split('/api/admin/')[1]);

test('each list tab sends a single initial request', async () => {
  await mount();
  for (const [name, path] of [['Users', 'users?'], ['Reports', 'reports?'], ['Premium', 'premium?']]) {
    globalThis.fetch.mockClear();
    await tab(name);
    expect(paths()).toHaveLength(1);
    expect(paths()[0]).toContain(path);
  }
});

test('a second dashboard tick skips pending reads and leaving stops the poll', async () => {
  await mount();
  globalThis.fetch.mockClear();
  globalThis.fetch.mockImplementation(() => new Promise(() => {}));
  await act(async () => { jest.advanceTimersByTime(30000); });
  await act(async () => { jest.advanceTimersByTime(30000); });
  expect(paths()).toEqual(['dashboard', 'sessions/live?limit=10']);
  const signals = globalThis.fetch.mock.calls.map(([, options]) => options.signal);
  await tab('Users');
  expect(signals.every(signal => signal.aborted)).toBe(true);
  globalThis.fetch.mockClear();
  await act(async () => { jest.advanceTimersByTime(60000); });
  expect(paths()).toEqual([]);
});

test('superseded searches abort and only the current response updates the users list', async () => {
  await mount();
  await tab('Users');
  const pending = new Map();
  globalThis.fetch.mockClear();
  globalThis.fetch.mockImplementation((url, options) => new Promise(resolve => {
    const query = new URL(url, 'http://127.0.0.1').searchParams.get('search');
    pending.set(query, { resolve, signal: options.signal });
  }));
  const input = container.querySelector('input[placeholder^="Search users"]');
  const search = value => act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await search('older');
  await search('current');
  expect(paths()).toHaveLength(2);
  expect(pending.get('older').signal.aborted).toBe(true);
  const answer = (query, username) => act(async () => {
    pending.get(query).resolve({
      ok: true,
      json: async () => ({
        users: [{ user_id: query, username }], pagination: { page: 1, total: 1, pages: 1 },
      }),
    });
  });
  await answer('current', 'Current fixture user');
  await answer('older', 'Stale fixture user');
  expect(container.textContent).toContain('Current fixture user');
  expect(container.textContent).not.toContain('Stale fixture user');
});
