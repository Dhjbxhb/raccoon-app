import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { io } from 'socket.io-client';
import { toast } from 'sonner';
import { SocketProvider } from './SocketContext';

jest.mock('./AuthContext', () => ({ useAuth: () => ({ token: 'test' }) }));
jest.mock('socket.io-client', () => ({ io: jest.fn() }));
jest.mock('sonner', () => ({ toast: { warning: jest.fn(), error: jest.fn() } }));

test('one shared socket displays warnings and account restrictions and cleans up', async () => {
  const previous = globalThis.IS_REACT_ACT_ENVIRONMENT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const root = createRoot(document.createElement('div'));
  const socket = { on: jest.fn(), disconnect: jest.fn(), removeAllListeners: jest.fn() };
  io.mockReturnValue(socket);
  try {
    await act(async () => root.render(<SocketProvider />));
    const handler = name => {
      const calls = socket.on.mock.calls.filter(([event]) => event === name);
      expect(calls).toHaveLength(1);
      return calls[0][1];
    };
    handler('message_warning')({ message: 'Test warning' });
    expect(toast.warning).toHaveBeenCalledWith('Test warning', expect.any(Object));
    const banned = handler('user_banned');
    banned({ reason: 'Test', expires_at: '2030-01-01T12:00:00Z' });
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('until'), expect.objectContaining({ description: 'Test' }));
    banned({ expires_at: null });
    expect(toast.error).toHaveBeenLastCalledWith('Account access restricted', expect.any(Object));
  } finally {
    await act(async () => root.unmount());
    globalThis.IS_REACT_ACT_ENVIRONMENT = previous;
  }
  expect(socket.removeAllListeners).toHaveBeenCalledTimes(1);
});
