import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import DrawGame from './DrawGame';

jest.mock('@/styles/draw-game.css', () => ({}), { virtual: true });

const STROKE = {
  id: 'server-stroke', points: [[10, 10], [20, 20]], color: '#000000', width: 8, tool: 'pen',
};

function canvasState(overrides = {}) {
  return {
    game_id: 'game-one',
    session_id: 'session-one',
    round_time_limit: 30,
    current_round: 1,
    total_rounds: 2,
    current_drawer_id: 'drawer',
    is_drawer: true,
    players: [{ user_id: 'drawer', username: 'Drawer', score: 0 }],
    canvas_data: [],
    ...overrides,
  };
}

let mounted, root, socket, handlers, context;

beforeEach(() => {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  jest.useFakeTimers();
  context = {
    fillRect: jest.fn(), beginPath: jest.fn(), moveTo: jest.fn(), lineTo: jest.fn(), stroke: jest.fn(),
    drawImage: jest.fn(),
  };
  jest.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context);
  jest.spyOn(HTMLCanvasElement.prototype, 'getBoundingClientRect').mockReturnValue(
    { left: 0, top: 0, width: 800, height: 600 },
  );
  handlers = new Map();
  socket = {
    connected: true,
    on: (event, handler) => handlers.set(event, handler),
    off: (event) => handlers.delete(event),
    emit: jest.fn(),
  };
  mounted = document.createElement('div');
  document.body.appendChild(mounted);
  root = createRoot(mounted);
});

afterEach(() => {
  act(() => root.unmount());
  mounted.remove();
  jest.useRealTimers();
  jest.restoreAllMocks();
  delete global.IS_REACT_ACT_ENVIRONMENT;
});

function render(initialGameState) {
  act(() => root.render(
    <DrawGame socket={socket} sessionId="session-one" userId="drawer" initialGameState={initialGameState} />,
  ));
  act(() => jest.advanceTimersByTime(20));
}

function send(event, payload) {
  act(() => handlers.get(event)(payload));
  act(() => jest.advanceTimersByTime(20));
}

function gesture(canvas) {
  for (const [type, x] of [['mousedown', 10], ['mousemove', 20], ['mouseup', 20]]) {
    act(() => canvas.dispatchEvent(new MouseEvent(type, { bubbles: true, clientX: x, clientY: x })));
  }
  act(() => jest.advanceTimersByTime(20));
}

test('drawer retains only confirmed strokes and keeps shared history on rejection', () => {
  render(canvasState());
  const canvas = mounted.querySelector('canvas');
  gesture(canvas);
  expect(socket.emit).toHaveBeenCalledWith('draw_stroke', { stroke: expect.objectContaining({ points: STROKE.points }) });
  expect(context.stroke).not.toHaveBeenCalled();

  send('draw_stroke_received', { stroke: STROKE });
  expect(context.stroke).toHaveBeenCalledTimes(1);
  context.stroke.mockClear();
  send('draw_error', { message: 'Canvas is full. Undo a stroke or clear the canvas to keep drawing.' });
  expect(mounted.querySelector('[role=alert]').textContent).toContain('Canvas is full');
  expect(context.stroke).not.toHaveBeenCalled();

  send('draw_undo', { removed_stroke_id: STROKE.id });
  expect(mounted.querySelector('[role=alert]')).toBeNull();
  expect(context.stroke).not.toHaveBeenCalled();
});

test('fresh and mounted canvases restore the server history, and clear releases the canvas', () => {
  render(canvasState({ canvas_data: [STROKE] }));
  expect(context.stroke).toHaveBeenCalledTimes(1);

  context.stroke.mockClear();
  send('draw_game_started', { game_state: canvasState({ canvas_data: [STROKE, { ...STROKE, id: 'second' }] }) });
  expect(context.stroke).toHaveBeenCalledTimes(2);

  context.stroke.mockClear();
  send('draw_canvas_cleared', {});
  expect(context.stroke).not.toHaveBeenCalled();
});

test('offline gestures are not queued for a replacement game', () => {
  render(canvasState());
  socket.connected = false;
  gesture(mounted.querySelector('canvas'));
  expect(socket.emit).not.toHaveBeenCalled();
  expect(mounted.querySelector('[role=alert]').textContent).toContain('Reconnect');
});

test('preview frames only draw the draft over an unchanged committed canvas', () => {
  render(canvasState({ canvas_data: [STROKE] }));
  const canvas = mounted.querySelector('canvas');
  context.stroke.mockClear();
  context.drawImage.mockClear();
  act(() => canvas.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, clientX: 10, clientY: 10 })));
  act(() => jest.advanceTimersByTime(20));
  act(() => canvas.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: 20, clientY: 20 })));
  act(() => jest.advanceTimersByTime(20));
  expect(context.drawImage).toHaveBeenCalledTimes(2);
  expect(context.stroke).toHaveBeenCalledTimes(1);
  expect(socket.emit).not.toHaveBeenCalled();
});

test('a gesture completed in one event batch preserves every accepted point in order', () => {
  render(canvasState());
  const canvas = mounted.querySelector('canvas');
  act(() => {
    for (const [type, x] of [
      ['mousedown', 10], ['mousemove', 11], ['mousemove', 20], ['mousemove', 30], ['mouseup', 30],
    ]) {
      canvas.dispatchEvent(new MouseEvent(type, { bubbles: true, clientX: x, clientY: x }));
    }
  });
  expect(socket.emit).toHaveBeenCalledTimes(1);
  expect(socket.emit).toHaveBeenCalledWith('draw_stroke', {
    stroke: expect.objectContaining({ points: [[10, 10], [20, 20], [30, 30]] }),
  });
});
