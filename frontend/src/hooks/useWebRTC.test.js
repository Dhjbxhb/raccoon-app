import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { fetchTurnCredentials } from '../config/webrtcConfig';
import { applyBitrateConstraints } from '../config/performanceConfig';
import { useWebRTC, RECONNECT_GRACE_MS } from './useWebRTC';

jest.mock('../config/webrtcConfig', () => ({
  getIceServers: () => ({ iceServers: [] }),
  fetchTurnCredentials: jest.fn(),
  getMediaConstraints: () => ({ video: true, audio: true }),
  CONNECTION_TIMEOUT: 15000,
}));
jest.mock('../config/performanceConfig', () => ({
  ...jest.requireActual('../config/performanceConfig'),
  applyBitrateConstraints: jest.fn(),
}));

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
};

function mediaStream() {
  const makeTrack = (kind) => ({
    kind, enabled: true, readyState: 'live',
    stop: jest.fn(function stop() { this.readyState = 'ended'; }),
  });
  const video = makeTrack('video');
  const audio = makeTrack('audio');
  return { getTracks: () => [video, audio], getVideoTracks: () => [video], getAudioTracks: () => [audio] };
}

class Peer {
  iceConnectionState = 'new';
  signalingState = 'stable';
  addTrack = jest.fn();
  addIceCandidate = jest.fn().mockResolvedValue(undefined);
  createOffer = jest.fn().mockResolvedValue({ type: 'offer' });
  createAnswer = jest.fn().mockResolvedValue({ type: 'answer' });
  setLocalDescription = jest.fn(async (description) => { this.localDescription = description; });
  setRemoteDescription = jest.fn(async (description) => { this.remoteDescription = description; });
  getSenders = jest.fn().mockReturnValue([]);
  close = jest.fn();
}

function makeSocket() {
  const listeners = new Map();
  return {
    id: 'socket', connected: true, emit: jest.fn(),
    on: (event, handler) => listeners.set(event, handler),
    off: (event, handler) => { if (listeners.get(event) === handler) listeners.delete(event); },
    receive: (event, data) => listeners.get(event)?.(data),
    listeners,
  };
}

let root;
let container;
let hook;
let socket;
let peers;
let getUserMedia;

function Call({ session = 'session-one', partner = 'partner-one', autoStart = false }) {
  hook = useWebRTC(socket, session, partner, autoStart);
  return <><video ref={hook.localVideoRef} /><video ref={hook.remoteVideoRef} /></>;
}

async function render(props = {}) {
  await act(async () => { root.render(<Call {...props} />); });
}

function startPendingCall() {
  let started;
  act(() => { started = hook.startCall(); });
  return started;
}

const expectStopped = (stream) => stream.getTracks().forEach((track) => {
  expect(track.stop).toHaveBeenCalledTimes(1);
  expect(track.readyState).toBe('ended');
});

beforeEach(() => {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  getUserMedia = jest.fn();
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });
  peers = [];
  global.RTCPeerConnection = jest.fn(() => {
    const peer = new Peer();
    peers.push(peer);
    return peer;
  });
  global.RTCSessionDescription = class { constructor(data) { Object.assign(this, data); } };
  global.RTCIceCandidate = global.RTCSessionDescription;
  jest.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
  jest.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
  jest.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
  fetchTurnCredentials.mockReset().mockResolvedValue([]);
  applyBitrateConstraints.mockReset().mockResolvedValue(undefined);
  socket = makeSocket();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  if (root) act(() => { root.unmount(); });
  container.remove();
  delete navigator.mediaDevices;
  delete global.IS_REACT_ACT_ENVIRONMENT;
  delete global.RTCPeerConnection;
  delete global.RTCSessionDescription;
  delete global.RTCIceCandidate;
  jest.restoreAllMocks();
  jest.useRealTimers();
});

test('starts one normal call, keeps signaling payloads, and cleans up once', async () => {
  const stream = mediaStream();
  const remote = mediaStream();
  getUserMedia.mockResolvedValue(stream);
  await render();
  await act(async () => { await Promise.all([hook.startCall(), hook.startCall()]); });
  expect(getUserMedia).toHaveBeenCalledTimes(1);
  expect(peers).toHaveLength(1);
  expect(peers[0].addTrack).toHaveBeenCalledTimes(2);

  await act(async () => {
    await peers[0].onnegotiationneeded();
    peers[0].onicecandidate({ candidate: { candidate: 'local' } });
    for (const track of remote.getTracks()) peers[0].ontrack({ track, streams: [remote] });
    peers[0].iceConnectionState = 'connected';
    peers[0].oniceconnectionstatechange();
  });
  expect(hook.connectionState).toBe('connected');
  expect(hook.localVideoRef.current.srcObject).toBe(stream);
  expect(hook.remoteVideoRef.current.srcObject).toBe(remote);
  expect(socket.emit.mock.calls).toEqual([
    ['webrtc_offer', { offer: { type: 'offer' }, session_id: 'session-one', context_type: 'match' }],
    ['webrtc_ice_candidate', { candidate: { candidate: 'local' }, session_id: 'session-one', context_type: 'match' }],
  ]);

  act(() => { hook.endCall({ notifyPeer: true }); hook.endCall({ notifyPeer: true }); });
  expectStopped(stream);
  expectStopped(remote);
  expect(peers[0].close).toHaveBeenCalledTimes(1);
  expect(hook.localVideoRef.current.srcObject).toBeNull();
  expect(hook.remoteVideoRef.current.srcObject).toBeNull();
  expect(hook.connectionState).toBe('disconnected');
  expect(socket.emit.mock.calls.filter(([event]) => event === 'webrtc_end_call')).toEqual([
    ['webrtc_end_call', { session_id: 'session-one', context_type: 'match' }],
  ]);
});

test('stops camera permission results that arrive after End Call', async () => {
  const camera = deferred();
  const stream = mediaStream();
  getUserMedia.mockReturnValue(camera.promise);
  await render();
  const started = startPendingCall();
  act(() => { hook.endCall(); });
  await act(async () => { camera.resolve(stream); await started; });
  expectStopped(stream);
  expect(hook.localStream).toBeNull();
  expect(hook.localVideoRef.current.srcObject).toBeFalsy();
  expect(peers).toHaveLength(0);
});

test('mounting an idle WebRTC hook does not request TURN credentials', async () => {
  await render();
  expect(fetchTurnCredentials).not.toHaveBeenCalled();
  expect(peers).toHaveLength(0);
});

test('an active call overlaps capture with TURN and waits for both before making a peer', async () => {
  const camera = deferred();
  const turn = deferred();
  getUserMedia.mockReturnValue(camera.promise);
  fetchTurnCredentials.mockReturnValue(turn.promise);
  await render();
  const started = startPendingCall();
  expect(getUserMedia).toHaveBeenCalledTimes(1);
  expect(fetchTurnCredentials).toHaveBeenCalledTimes(1);
  await act(async () => { turn.resolve([]); });
  expect(peers).toHaveLength(0);
  await act(async () => { camera.resolve(mediaStream()); await started; });
  expect(peers).toHaveLength(1);
});

test.each(['start', 'offer'])('End Call blocks a late TURN response on the %s path', async (path) => {
  const turn = deferred();
  const stream = mediaStream();
  getUserMedia.mockResolvedValue(stream);
  await render();
  fetchTurnCredentials.mockReturnValueOnce(turn.promise);
  let started;
  await act(async () => {
    started = path === 'start'
      ? hook.startCall()
      : socket.receive('webrtc_offer', { offer: { type: 'offer' }, from_user: 'partner-one' });
  });
  expect(fetchTurnCredentials).toHaveBeenCalledTimes(1);
  act(() => { hook.endCall(); });
  expectStopped(stream);
  await act(async () => { turn.resolve([]); await started; });
  expect(peers).toHaveLength(0);
  expect(socket.emit).not.toHaveBeenCalled();
});

test('a rapid restart keeps the new stream when the old camera grant arrives', async () => {
  const oldCamera = deferred();
  const oldStream = mediaStream();
  const newStream = mediaStream();
  getUserMedia.mockReturnValueOnce(oldCamera.promise).mockResolvedValueOnce(newStream);
  await render();
  const old = startPendingCall();
  act(() => { hook.endCall(); });
  await act(async () => { await hook.startCall(); });
  await act(async () => { oldCamera.resolve(oldStream); await old; });
  expectStopped(oldStream);
  expect(newStream.getTracks()[0].stop).not.toHaveBeenCalled();
  expect(hook.localStream).toBe(newStream);
  expect(peers).toHaveLength(1);
  expect(peers[0].close).not.toHaveBeenCalled();
});

test('camera denial reports a failure and allows a fresh call', async () => {
  const stream = mediaStream();
  getUserMedia.mockRejectedValueOnce(new DOMException('Permission denied', 'NotAllowedError'))
    .mockResolvedValueOnce(stream);
  await render();
  await act(async () => { await hook.startCall(); });
  expect(hook.error).toBe('Permission denied');
  expect(hook.connectionState).toBe('failed');
  expect(peers).toHaveLength(0);
  act(() => { hook.endCall(); });
  expect(hook.error).toBeNull();
  expect(hook.connectionState).toBe('disconnected');
  await act(async () => { await hook.startCall(); });
  expect(hook.error).toBeNull();
  expect(hook.localStream).toBe(stream);
});

test('a late TURN response cannot replace a peer from a newer call', async () => {
  const oldTurn = deferred();
  const oldStream = mediaStream();
  const newStream = mediaStream();
  getUserMedia.mockResolvedValueOnce(oldStream).mockResolvedValueOnce(newStream);
  await render();
  fetchTurnCredentials.mockReturnValueOnce(oldTurn.promise);
  let pending;
  await act(async () => { pending = hook.startCall(); });
  expect(fetchTurnCredentials).toHaveBeenCalledTimes(1);

  act(() => { hook.endCall(); });
  await act(async () => { await hook.startCall(); });
  await act(async () => { oldTurn.resolve([]); await pending; });
  expectStopped(oldStream);
  expect(hook.localStream).toBe(newStream);
  expect(peers).toHaveLength(1);
  expect(peers[0].close).not.toHaveBeenCalled();
});

test.each(['camera', 'turn'])('unmount invalidates pending %s work and removes listeners', async (path) => {
  const task = deferred();
  const stream = mediaStream();
  getUserMedia.mockReturnValue(path === 'camera' ? task.promise : Promise.resolve(stream));
  await render();
  if (path === 'turn') fetchTurnCredentials.mockReturnValueOnce(task.promise);
  let started;
  await act(async () => { started = hook.startCall(); });
  act(() => { root.unmount(); });
  root = null;
  await act(async () => { task.resolve(path === 'camera' ? stream : []); await started; });
  expectStopped(stream);
  expect(peers).toHaveLength(0);
  expect(socket.listeners.size).toBe(0);
});

test('an old offer and delayed answer work cannot affect the next match', async () => {
  getUserMedia.mockImplementation(async () => mediaStream());
  await render();
  await act(async () => { await hook.startCall(); });
  const oldPeer = peers[0];
  const outbound = deferred();
  const inbound = deferred();
  oldPeer.createOffer.mockReturnValueOnce(outbound.promise);
  oldPeer.setRemoteDescription.mockReturnValueOnce(inbound.promise);
  let sending;
  let receiving;
  await act(async () => {
    sending = oldPeer.onnegotiationneeded();
    receiving = socket.receive('webrtc_offer', { offer: { type: 'offer' }, from_user: 'partner-one' });
  });
  expect(oldPeer.setRemoteDescription).toHaveBeenCalledTimes(1);

  await render({ session: 'session-two', partner: 'partner-two' });
  await act(async () => { await hook.startCall(); });
  await act(async () => {
    outbound.resolve({ type: 'offer' });
    inbound.resolve();
    await Promise.all([sending, receiving]);
    await socket.receive('webrtc_end_call', { from_user: 'partner-one' });
  });
  expect(oldPeer.close).toHaveBeenCalledTimes(1);
  expect(oldPeer.createAnswer).not.toHaveBeenCalled();
  expect(peers[1].close).not.toHaveBeenCalled();
  expect(socket.emit).not.toHaveBeenCalled();
});

test('answers an incoming offer using the current attempt and drains its own ICE', async () => {
  getUserMedia.mockResolvedValue(mediaStream());
  await render();
  await act(async () => {
    await socket.receive('webrtc_ice_candidate', { candidate: { candidate: 'remote' }, from_user: 'partner-one' });
    await socket.receive('webrtc_offer', { offer: { type: 'offer' }, from_user: 'partner-one' });
  });
  expect(peers).toHaveLength(1);
  expect(peers[0].addIceCandidate).toHaveBeenCalledWith(expect.objectContaining({ candidate: 'remote' }));
  expect(socket.emit).toHaveBeenCalledWith('webrtc_answer', {
    answer: { type: 'answer' }, session_id: 'session-one', context_type: 'match',
  });
});

test.each(['outgoing', 'incoming'])('a stalled %s call releases its peer and capture at the deadline', async (direction) => {
  jest.useFakeTimers();
  const stream = mediaStream();
  getUserMedia.mockResolvedValue(stream);
  await render();
  await act(async () => {
    if (direction === 'outgoing') await hook.startCall();
    else await socket.receive('webrtc_offer', { offer: { type: 'offer' }, from_user: 'partner-one' });
  });
  expect(peers).toHaveLength(1);
  act(() => { jest.advanceTimersByTime(14999); });
  expect(peers[0].close).not.toHaveBeenCalled();
  act(() => { jest.advanceTimersByTime(1); });
  expect(hook.connectionState).toBe('failed');
  expectStopped(stream);
  expect(peers[0].close).toHaveBeenCalledTimes(1);
  expect(hook.localVideoRef.current.srcObject).toBeNull();
});

test('terminal ICE failure releases only its generation and transient disconnection keeps it alive', async () => {
  const oldStream = mediaStream();
  const nextStream = mediaStream();
  getUserMedia.mockResolvedValueOnce(oldStream).mockResolvedValueOnce(nextStream);
  await render();
  await act(async () => { await hook.startCall(); });
  const oldPeer = peers[0];
  const onState = oldPeer.oniceconnectionstatechange;
  oldPeer.iceConnectionState = 'disconnected';
  act(onState);
  expect(hook.connectionState).toBe('reconnecting');
  expect(oldPeer.close).not.toHaveBeenCalled();
  oldPeer.iceConnectionState = 'failed';
  act(onState);
  expectStopped(oldStream);
  expect(oldPeer.close).toHaveBeenCalledTimes(1);
  expect(hook.connectionState).toBe('failed');

  await act(async () => { await hook.startCall(); });
  act(onState);
  expect(peers).toHaveLength(2);
  expect(peers[1].close).not.toHaveBeenCalled();
  expect(hook.localStream).toBe(nextStream);
});

test('explicit End Call also cancels a scheduled auto-start', async () => {
  jest.useFakeTimers();
  await render({ autoStart: true });
  act(() => { hook.endCall(); jest.advanceTimersByTime(300); });
  expect(getUserMedia).not.toHaveBeenCalled();
});

test('a disconnected call that does not recover within the grace period is ended', async () => {
  jest.useFakeTimers();
  const stream = mediaStream();
  getUserMedia.mockResolvedValue(stream);
  await render();
  await act(async () => { await hook.startCall(); });
  const pc = peers[0];
  pc.iceConnectionState = 'disconnected';
  act(pc.oniceconnectionstatechange);
  expect(hook.connectionState).toBe('reconnecting');
  act(() => { jest.advanceTimersByTime(RECONNECT_GRACE_MS - 1); });
  expect(hook.connectionState).toBe('reconnecting');
  act(() => { jest.advanceTimersByTime(1); });
  expect(hook.connectionState).toBe('failed');
  expect(hook.error).toBe('Connection lost');
  expect(pc.close).toHaveBeenCalledTimes(1);
  expectStopped(stream);
});

test('a disconnection that recovers inside the grace period keeps the call alive', async () => {
  jest.useFakeTimers();
  getUserMedia.mockResolvedValue(mediaStream());
  await render();
  await act(async () => { await hook.startCall(); });
  const pc = peers[0];
  pc.iceConnectionState = 'disconnected';
  act(pc.oniceconnectionstatechange);
  act(() => { jest.advanceTimersByTime(RECONNECT_GRACE_MS / 2); });
  pc.iceConnectionState = 'connected';
  act(pc.oniceconnectionstatechange);
  expect(hook.connectionState).toBe('connected');
  act(() => { jest.advanceTimersByTime(RECONNECT_GRACE_MS * 2); });
  expect(hook.connectionState).toBe('connected');
  expect(pc.close).not.toHaveBeenCalled();
});
