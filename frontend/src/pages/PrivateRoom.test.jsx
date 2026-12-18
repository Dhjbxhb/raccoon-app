import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import PrivateRoom from './PrivateRoom';

let mockSocket;
let mockLobbyRoom;
let mockRoomChat;
const mockNavigate = jest.fn();
const mockResetGame = jest.fn();

jest.mock('react-router-dom', () => ({ useNavigate: () => mockNavigate }), { virtual: true });
jest.mock('sonner', () => ({ toast: { error: jest.fn(), success: jest.fn() } }));
jest.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { user_id: 'me', is_premium: true } }),
}));
jest.mock('@/contexts/SocketContext', () => ({
  useSocket: () => ({ socket: mockSocket, connected: true }),
}));
jest.mock('@/contexts/RoomLobbyContext', () => ({
  useRoomLobby: () => ({
    roomState: mockLobbyRoom, roomChat: mockRoomChat, roomVoice: {},
    roomGameState: {}, resetRoomGameState: mockResetGame,
  }),
}));

function makeSocket() {
  const events = new Map();
  const listeners = name => events.get(name) || [];
  return {
    listeners,
    on(name, handler) { events.set(name, [...listeners(name), handler]); },
    off(name, handler) {
      if (!handler) events.delete(name);
      else events.set(name, listeners(name).filter(current => current !== handler));
    },
    once(name, handler) {
      const once = (...args) => { this.off(name, once); handler(...args); };
      this.on(name, once);
    },
    receive(name, data) { listeners(name).forEach(handler => handler(data)); },
    emit: jest.fn(),
  };
}

let root;
let container;
let previousActEnvironment;

beforeEach(() => {
  previousActEnvironment = globalThis.IS_REACT_ACT_ENVIRONMENT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  jest.useFakeTimers();
  mockSocket = makeSocket();
  mockLobbyRoom = null;
  mockRoomChat = { messages: [], retryMessage: jest.fn() };
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  if (root) await act(async () => { root.unmount(); });
  container.remove();
  jest.restoreAllMocks();
  jest.useRealTimers();
  globalThis.IS_REACT_ACT_ENVIRONMENT = previousActEnvironment;
});

const query = id => container.querySelector(`[data-testid="${id}"]`);

test('room shows Retry for unavailable checks and no Retry for blocked messages', async () => {
  mockLobbyRoom = { room_id: 'room', code: 'ABCDE', players: [{ id: 'me' }], status: 'waiting' };
  const failed = { sender_id: 'me', status: 'failed', content: 'Test', temp_id: 'retry', error: 'Please retry.' };
  mockRoomChat.messages = [
    failed,
    { ...failed, temp_id: 'blocked', retryable: false, error: 'Blocked' },
  ];
  await act(async () => root.render(<PrivateRoom />));
  const alerts = container.querySelectorAll('[role="alert"]');
  expect(alerts[0].textContent).toContain('Please retry.');
  alerts[0].querySelector('button').click();
  expect(mockRoomChat.retryMessage).toHaveBeenCalledWith('retry');
  expect(alerts[1].querySelector('button')).toBeNull();
});
const click = id => act(async () => { query(id).click(); });

async function enterCode(code) {
  const input = query('room-code-input');
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, code);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

test('private room unmount preserves the global room state subscription', async () => {
  const sharedHandler = jest.fn();
  mockSocket.on('room_state', sharedHandler);
  await act(async () => { root.render(<PrivateRoom />); });
  expect(mockSocket.listeners('room_state')).toHaveLength(2);
  await act(async () => { root.unmount(); });
  root = null;
  mockSocket.receive('room_state', { code: 'ABCDE' });
  expect(sharedHandler).toHaveBeenCalledWith({ code: 'ABCDE' });
  expect(mockSocket.listeners('room_state')).toEqual([sharedHandler]);
});

test('rejected and timed-out joins leave no extra room update listeners', async () => {
  const setTimeoutSpy = jest.spyOn(globalThis, 'setTimeout');
  const clearTimeoutSpy = jest.spyOn(globalThis, 'clearTimeout');
  await act(async () => { root.render(<PrivateRoom />); });
  await click('join-room-btn');
  await enterCode('ABCDE');
  for (let i = 0; i < 3; i++) {
    await click('join-submit-btn');
    await act(async () => { mockSocket.receive('room_error', { message: 'Synthetic failure' }); });
  }
  expect(mockSocket.listeners('room_updated')).toHaveLength(1);
  await click('join-submit-btn');
  await act(async () => { jest.advanceTimersByTime(3000); });
  expect(query('join-submit-btn').disabled).toBe(false);
  expect(mockSocket.listeners('room_updated')).toHaveLength(1);
  await click('join-submit-btn');
  expect(query('join-submit-btn').disabled).toBe(true);
  const timerIndex = setTimeoutSpy.mock.calls.findLastIndex(([, delay]) => delay === 3000);
  const joinTimer = setTimeoutSpy.mock.results[timerIndex].value;
  await act(async () => {
    mockSocket.receive('room_updated', { room_id: 'room', max_players: 2, code: 'ABCDE', status: 'waiting', players: [] });
  });
  expect(query('leave-room-btn')).not.toBeNull();
  expect(clearTimeoutSpy).toHaveBeenCalledWith(joinTimer);
});

test('private room renders the shared room snapshot on return before a new socket reply', async () => {
  mockLobbyRoom = {
    room_id: 'restored', code: 'ABCDE', max_players: 2, status: 'waiting', players: [{ id: 'me' }],
  };
  await act(async () => { root.render(<PrivateRoom />); });
  expect(query('room-player-count').textContent).toContain('1/2 Players');
  expect(query('leave-room-btn')).not.toBeNull();
});
