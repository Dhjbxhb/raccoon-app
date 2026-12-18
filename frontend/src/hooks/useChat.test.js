import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { useChat } from './useChat';

test.each(['timeout', 'moderation_unavailable', 'blocked'])('chat retry behavior for %s', async reason => {
  const previous = globalThis.IS_REACT_ACT_ENVIRONMENT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  jest.useFakeTimers();
  const handlers = {};
  const socket = {
    id: 'test',
    on: (event, fn) => { handlers[event] = fn; },
    off: jest.fn(),
    emit: jest.fn(),
  };
  let chat;
  function Harness() {
    chat = useChat(socket, 'call', 'me');
    return null;
  }
  const root = createRoot(document.createElement('div'));
  try {
    await act(async () => root.render(<Harness />));
    act(() => chat.sendMessage('hello'));
    const id = chat.messages[0].temp_id;
    if (reason === 'timeout') {
      act(() => jest.advanceTimersByTime(10000));
    } else {
      act(() => handlers.message_failed({ temp_id: id, error: reason, retryable: reason !== 'blocked' }));
    }
    expect(chat.messages[0].status).toBe('failed');
    act(() => chat.retryMessage(id));
    if (reason === 'blocked') {
      expect(socket.emit.mock.calls.filter(([name]) => name === 'send_message')).toHaveLength(1);
      expect(chat.messages[0].status).toBe('failed');
      return;
    }
    expect(socket.emit.mock.calls.filter(([name]) => name === 'send_message')).toHaveLength(2);
    expect(chat.messages[0].status).toBe('sending');
    act(() => handlers.message_confirmed({ temp_id: id, message_id: 'saved' }));
    act(() => jest.advanceTimersByTime(10000));
    expect(chat.messages).toHaveLength(1);
    expect(chat.messages[0].status).toBe('delivered');
  } finally {
    act(() => root.unmount());
    jest.useRealTimers();
    globalThis.IS_REACT_ACT_ENVIRONMENT = previous;
  }
});
