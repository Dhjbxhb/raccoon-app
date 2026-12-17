import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import ChatPanel from './ChatPanel';

test('typing updates leave the existing message rows alone and failed rows still retry', async () => {
  const previousActEnvironment = globalThis.IS_REACT_ACT_ENVIRONMENT;
  const previousScrollIntoView = HTMLElement.prototype.scrollIntoView;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  HTMLElement.prototype.scrollIntoView = jest.fn();
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  const timestampReads = jest.fn(() => '2026-01-01T10:00:00Z');
  const retry = jest.fn();
  const own = {
    temp_id: 'pending', sender_id: 'me', content: 'Retry this', status: 'failed',
    get timestamp() { return timestampReads(); },
  };
  const received = {
    message_id: 'received', sender_id: 'partner', content: 'New reply', status: 'delivered',
    timestamp: '2026-01-01T10:06:00Z',
  };
  const messages = [own];
  const render = (items, partnerTyping = false) => act(async () => {
    root.render(<ChatPanel messages={items} currentUserId="me" onRetryMessage={retry} partnerTyping={partnerTyping} />);
  });
  try {
    await render(messages);
    expect(timestampReads).toHaveBeenCalled();
    timestampReads.mockClear();
    await render(messages, true);
    expect(timestampReads).not.toHaveBeenCalled();
    expect(container.querySelector('[data-status="failed"]').textContent).toContain('Retry this');
    await act(async () => { container.querySelector('[data-testid="retry-0"]').click(); });
    expect(retry).toHaveBeenCalledWith('pending');
    await render([own, received]);
    expect(container.querySelector('[data-testid="message-1"]').textContent).toContain('New reply');
    expect(container.querySelectorAll('.chat-panel__timestamp')).toHaveLength(2);
  } finally {
    await act(async () => { root.unmount(); });
    container.remove();
    HTMLElement.prototype.scrollIntoView = previousScrollIntoView;
    globalThis.IS_REACT_ACT_ENVIRONMENT = previousActEnvironment;
  }
});

test('incoming messages preserve reading position until the user jumps to the latest', async () => {
  const previous = globalThis.IS_REACT_ACT_ENVIRONMENT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement('div');
  const root = createRoot(container);
  const render = count => act(async () => {
    const messages = Array.from({ length: count }, (_, i) => ({
      message_id: String(i), sender_id: 'partner', content: 'Message ' + i,
    }));
    root.render(<ChatPanel messages={messages} currentUserId="me" />);
  });
  try {
    await render(5);
    const list = container.querySelector('[role="log"]');
    Object.defineProperties(list, { scrollHeight: { value: 900 }, clientHeight: { value: 200 } });
    list.scrollTop = 50;
    act(() => { list.dispatchEvent(new Event('scroll')); });
    await render(7);
    expect(list.scrollTop).toBe(50);
    const jump = container.querySelector('[data-testid="scroll-to-bottom"]');
    expect(jump.textContent).toContain('2 new');
    act(() => jump.click());
    expect(list.scrollTop).toBe(list.scrollHeight);
    expect(container.querySelector('[data-testid="scroll-to-bottom"]')).toBeNull();
  } finally {
    await act(async () => root.unmount());
    globalThis.IS_REACT_ACT_ENVIRONMENT = previous;
  }
});
