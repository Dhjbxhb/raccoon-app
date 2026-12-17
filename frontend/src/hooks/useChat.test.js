import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { useChat } from './useChat';

test('retry sends the failed message again and keeps the confirmed delivery status', async () => {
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
    act(() => jest.advanceTimersByTime(10000));
    expect(chat.messages[0].status).toBe('failed');
    act(() => chat.retryMessage(id));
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
