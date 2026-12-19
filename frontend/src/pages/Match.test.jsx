import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import Match from './Match';

const mockNavigate = jest.fn();
const mockMatch = {
  state: 'matched', sessionId: 'call', partner: { user_id: 'partner' },
  endSession: jest.fn(), setAutoRejoin: jest.fn(), skipMatch: jest.fn(),
};
const mockCall = { localVideoRef: React.createRef(), remoteVideoRef: React.createRef(), endCall: jest.fn() };
let mockPrivate;
jest.mock('react-router-dom', () => ({
  useNavigate: () => mockNavigate,
  useLocation: () => ({ state: { privateRoomLaunch: mockPrivate } }),
}), { virtual: true });
jest.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { user_id: 'me' } }) }));
jest.mock('@/contexts/SocketContext', () => ({ useSocket: () => ({ connected: true }) }));
jest.mock('@/contexts/RoomLobbyContext', () => ({
  useRoomLobby: () => ({ setPendingMatchReturn: jest.fn(), clearPendingMatchReturn: jest.fn() }),
}));
jest.mock('@/hooks/useMatching', () => ({ useMatching: () => mockMatch }));
jest.mock('@/hooks/useWebRTC', () => ({ useWebRTC: () => mockCall }));
jest.mock('@/components/games/FeudGame', () => () => null);
jest.mock('@/components/games/UnoGame', () => () => null);
jest.mock('@/components/games/DrawGame', () => () => null);
jest.mock('@/components/MatchingFilters', () => () => null);
jest.mock('@/components/match/ReportModal', () => () => null);
jest.mock('@/components/premium/PremiumGate', () => ({ PremiumPromptModal: () => null }));

test.each([false, true])('Leave ends the call without skipping and returns to dashboard (private=%s)', async privateRoom => {
  mockPrivate = privateRoom;
  const previous = globalThis.IS_REACT_ACT_ENVIRONMENT;
  const originalObserver = globalThis.ResizeObserver;
  const disconnect = jest.fn();
  let resizeChat;
  globalThis.ResizeObserver = class {
    constructor(callback) {
      this.observe = element => {
        if (element.matches('.chat-panel__messages')) resizeChat = callback;
      };
      this.disconnect = disconnect;
    }
  };
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement('div');
  const root = createRoot(container);
  try {
    await act(async () => root.render(<Match />));
    const leave = container.querySelector('[data-testid="leave-button"]');
    expect(container.querySelector('[data-testid="skip-button"]').nextElementSibling).toBe(leave);
    act(() => leave.click());
    expect(mockMatch.setAutoRejoin).toHaveBeenCalledWith(false);
    expect(mockCall.endCall).toHaveBeenCalledTimes(1);
    expect(mockMatch.endSession).toHaveBeenCalledTimes(1);
    expect(mockMatch.skipMatch).not.toHaveBeenCalled();
    expect(mockNavigate).toHaveBeenCalledWith('/dashboard', { replace: true });
    // Simulate route removal followed by an already queued resize notification.
    await act(async () => root.render(null));
    expect(disconnect).toHaveBeenCalled();
    expect(() => resizeChat()).not.toThrow();
  } finally {
    await act(async () => root.unmount());
    if (originalObserver === undefined) delete globalThis.ResizeObserver;
    else globalThis.ResizeObserver = originalObserver;
    globalThis.IS_REACT_ACT_ENVIRONMENT = previous;
  }
});

test('a failed call ends the session once and resumes searching', async () => {
  mockCall.connectionState = 'failed';
  mockMatch.skipMatch.mockClear();
  mockCall.endCall.mockClear();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement('div');
  const root = createRoot(container);
  try {
    await act(async () => root.render(<Match />));
    expect(mockMatch.skipMatch).toHaveBeenCalledTimes(1);
    expect(mockCall.endCall).toHaveBeenCalled();
    await act(async () => root.render(<Match />));
    expect(mockMatch.skipMatch).toHaveBeenCalledTimes(1);
  } finally {
    mockCall.connectionState = undefined;
    await act(async () => root.render(null));
  }
});
