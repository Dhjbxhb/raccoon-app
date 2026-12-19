import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { getIceServers, fetchTurnCredentials, getMediaConstraints, CONNECTION_TIMEOUT } from '../config/webrtcConfig';
import { getAutoPerformanceMode, PERFORMANCE_MODES, applyBitrateConstraints, cleanupStream } from '../config/performanceConfig';

function resetVideo(video) {
  if (video?.srcObject) {
    video.pause();
    video.srcObject = null;
    video.load();
  }
}

// How long a disconnected ICE path may recover before the call is ended (PDF section 11).
export const RECONNECT_GRACE_MS = 8000;

export const useWebRTC = (socket, sessionId, partnerId, autoStart = true, contextType = 'match', mediaMode = 'audio-video') => {
  const [performanceMode, setPerformanceMode] = useState(getAutoPerformanceMode);
  const performanceModeRef = useRef(performanceMode);
  const [localStream, setLocalStream] = useState(null);
  const [remoteStream, setRemoteStream] = useState(null);
  const [isVideoEnabled, setIsVideoEnabled] = useState(true);
  const [isAudioEnabled, setIsAudioEnabled] = useState(true);
  const [connectionState, setConnectionState] = useState('disconnected');
  const [error, setError] = useState(null);
  const localVideoRef = useRef(null);
  const remoteVideoRef = useRef(null);

  const scope = useMemo(
    () => ({ socket, sessionId, partnerId, contextType, mediaMode }),
    [socket, sessionId, partnerId, contextType, mediaMode]
  );
  const currentScope = useRef(null);
  const blockedScope = useRef(null);
  const activeCall = useRef(null);

  const perfSettings = PERFORMANCE_MODES[performanceMode] || PERFORMANCE_MODES.balanced;
  useEffect(() => {
    performanceModeRef.current = performanceMode;
  }, [performanceMode]);

  // Each call object is a generation. Async continuations only own the resources
  // on their original object, and must check it before touching the UI or socket.
  const isCurrent = useCallback((call) => (
    Boolean(call && activeCall.current === call && currentScope.current === call.scope && call.scope.socket.connected)
  ), []);
  const ownsPeer = useCallback((call, pc) => isCurrent(call) && call.peer === pc, [isCurrent]);

  const resetCallState = useCallback(() => {
    setLocalStream(null);
    setRemoteStream(null);
    setIsVideoEnabled(true);
    setIsAudioEnabled(true);
    setConnectionState('disconnected');
    setError(null);
  }, []);

  const disposeCall = useCallback(({ block = true, reset = true } = {}) => {
    if (block) blockedScope.current = currentScope.current;
    const call = activeCall.current;
    // Invalidate before closing anything, including callbacks already queued.
    activeCall.current = null;
    if (call) {
      clearTimeout(call.timeout);
      clearTimeout(call.reconnectTimer);
      cleanupStream(call.stream);
      call.remoteTracks.forEach((track) => track.stop());
      resetVideo(localVideoRef.current);
      resetVideo(remoteVideoRef.current);

      if (call.peer) {
        call.peer.ontrack = null;
        call.peer.onicecandidate = null;
        call.peer.oniceconnectionstatechange = null;
        call.peer.onnegotiationneeded = null;
        call.peer.close();
      }
    }
    if (reset) resetCallState();
  }, [resetCallState]);

  useLayoutEffect(() => {
    currentScope.current = scope;
    blockedScope.current = null;
    resetCallState();
    return () => {
      currentScope.current = null;
      disposeCall({ block: false, reset: false });
    };
  }, [scope, disposeCall, resetCallState]);

  const getCall = useCallback((explicitStart = false) => {
    if (currentScope.current !== scope || !socket?.connected || !sessionId) return null;
    if (blockedScope.current === scope && !explicitStart) return null;
    if (!activeCall.current) {
      blockedScope.current = null;
      activeCall.current = { scope, candidates: [], makingOffer: false, remoteTracks: new Set() };
    }
    return activeCall.current;
  }, [scope, socket, sessionId]);

  const getLocalStream = useCallback(async (call) => {
    if (!isCurrent(call)) return null;
    if (call.stream) return call.stream;
    if (call.cameraRequest) return call.cameraRequest;
    const settings = PERFORMANCE_MODES[performanceModeRef.current] || PERFORMANCE_MODES.balanced;
    const constraints = getMediaConstraints(settings);
    if (call.scope.mediaMode === 'audio-only') constraints.video = false;

    call.cameraRequest = (async () => {
      try {
        const stream = await navigator.mediaDevices.getUserMedia(constraints);
        if (!isCurrent(call)) {
          cleanupStream(stream);
          return null;
        }
        call.stream = stream;
        setLocalStream(stream);
        const video = localVideoRef.current;
        if (video) {
          video.srcObject = stream;
          video.play().catch((err) => {
            if (isCurrent(call)) console.warn('[WebRTC] Local video play warning:', err);
          });
        }
        return stream;
      } catch (err) {
        if (!isCurrent(call)) return null;
        setError('Camera access failed');
        throw err;
      }
    })();

    try {
      return await call.cameraRequest;
    } finally {
      call.cameraRequest = null;
    }
  }, [isCurrent]);

  const createPeerConnection = useCallback((call, stream) => {
    const { socket: callSocket, sessionId: callSessionId, contextType: callContext } = call.scope;
    const pc = new RTCPeerConnection(getIceServers());
    call.peer = pc;
    const failPeer = (message) => {
      if (!ownsPeer(call, pc)) return;
      disposeCall();
      setError(message);
      setConnectionState('failed');
    };

    pc.onicecandidate = ({ candidate }) => {
      if (candidate && ownsPeer(call, pc)) {
        callSocket.emit('webrtc_ice_candidate', { candidate, session_id: callSessionId, context_type: callContext });
      }
    };
    pc.ontrack = ({ track, streams }) => {
      if (!ownsPeer(call, pc)) {
        if (track.readyState !== 'ended') track.stop();
        return;
      }
      call.remoteTracks.add(track);
      const remote = streams?.[0];
      if (!remote) return;
      setRemoteStream(remote);
      const video = remoteVideoRef.current;
      if (video) {
        if (video.srcObject !== remote) video.srcObject = remote;
        video.play().catch((err) => {
          if (ownsPeer(call, pc)) console.warn('[WebRTC] Remote video play warning:', err);
        });
      }
    };
    pc.oniceconnectionstatechange = () => {
      if (!ownsPeer(call, pc)) return;
      const state = pc.iceConnectionState;
      if (state === 'connected' || state === 'completed') {
        clearTimeout(call.timeout);
        clearTimeout(call.reconnectTimer);
        setConnectionState('connected');
        setError(null);
        [localVideoRef.current, remoteVideoRef.current].forEach((video) => {
          if (video?.srcObject) video.play().catch(() => {});
        });
      } else if (state === 'failed') {
        failPeer('Connection failed');
      } else if (state === 'disconnected') {
        setConnectionState('reconnecting');
        // Give ICE a bounded window to recover; otherwise end the call instead of waiting forever.
        clearTimeout(call.reconnectTimer);
        call.reconnectTimer = setTimeout(() => {
          if (!['connected', 'completed'].includes(pc.iceConnectionState)) {
            failPeer('Connection lost');
          }
        }, RECONNECT_GRACE_MS);
      } else if (state === 'checking') {
        setConnectionState('connecting');
      }
    };

    pc.onnegotiationneeded = async () => {
      if (!ownsPeer(call, pc) || call.makingOffer) return;
      call.makingOffer = true;
      try {
        const offer = await pc.createOffer({ offerToReceiveAudio: true, offerToReceiveVideo: true });
        if (!ownsPeer(call, pc) || pc.signalingState !== 'stable') return;
        await pc.setLocalDescription(offer);
        if (ownsPeer(call, pc)) {
          callSocket.emit('webrtc_offer', {
            offer: pc.localDescription, session_id: callSessionId, context_type: callContext,
          });
        }
      } catch (err) {
        if (ownsPeer(call, pc)) console.error('Negotiation error:', err);
      } finally {
        call.makingOffer = false;
      }
    };

    stream.getTracks().forEach((track) => pc.addTrack(track, stream));
    call.timeout = setTimeout(() => {
      if (!['connected', 'completed'].includes(pc.iceConnectionState)) {
        failPeer('Connection timed out');
      }
    }, CONNECTION_TIMEOUT);
    return pc;
  }, [disposeCall, ownsPeer]);

  const preparePeer = useCallback(async (call) => {
    if (!isCurrent(call)) return null;
    if (call.setup) return call.setup;
    if (call.peer) return call.peer;

    call.setup = (async () => {
      const [stream] = await Promise.all([getLocalStream(call), fetchTurnCredentials()]);
      if (!stream || !isCurrent(call)) return null;

      // A camera restart while TURN was pending may have replaced the first stream.
      while (isCurrent(call)) {
        const currentStream = await getLocalStream(call);
        if (!currentStream || !isCurrent(call)) return null;
        if (currentStream === call.stream) return createPeerConnection(call, currentStream);
      }
      return null;
    })();

    try {
      return await call.setup;
    } finally {
      call.setup = null;
    }
  }, [createPeerConnection, getLocalStream, isCurrent]);

  const startCall = useCallback(async () => {
    const call = getCall(true);
    if (!call || call.started) return;
    call.started = true;
    setConnectionState('connecting');
    setError(null);

    try {
      const pc = await preparePeer(call);
      if (!pc || !ownsPeer(call, pc)) return;
      const settings = PERFORMANCE_MODES[performanceModeRef.current] || PERFORMANCE_MODES.balanced;
      await applyBitrateConstraints(pc, settings.bitrate);
    } catch (err) {
      if (!isCurrent(call)) return;
      disposeCall();
      setError(err.message || 'Failed to start call');
      setConnectionState('failed');
    }
  }, [disposeCall, getCall, isCurrent, ownsPeer, preparePeer]);

  const addPendingCandidates = useCallback(async (call, pc) => {
    for (const candidate of call.candidates.splice(0)) {
      if (!ownsPeer(call, pc)) return;
      try {
        await pc.addIceCandidate(new RTCIceCandidate(candidate));
      } catch {
        // Candidates can become invalid during negotiation rollback.
      }
    }
  }, [ownsPeer]);

  const handleOffer = useCallback(async (offer) => {
    const call = getCall();
    if (!call) return;

    let pc;
    try {
      pc = await preparePeer(call);
      if (!pc || !ownsPeer(call, pc)) return;

      // Preserve the existing polite/impolite negotiation roles.
      const polite = !partnerId || !socket.id || partnerId < socket.id;
      const offerCollision = call.makingOffer || pc.signalingState !== 'stable';
      if (!polite && offerCollision) return;

      await pc.setRemoteDescription(new RTCSessionDescription(offer));
      if (!ownsPeer(call, pc)) return;
      await addPendingCandidates(call, pc);
      if (!ownsPeer(call, pc)) return;
      const answer = await pc.createAnswer();
      if (!ownsPeer(call, pc)) return;
      await pc.setLocalDescription(answer);
      if (ownsPeer(call, pc)) {
        socket.emit('webrtc_answer', { answer: pc.localDescription, session_id: sessionId, context_type: contextType });
      }
    } catch (err) {
      if (!isCurrent(call)) return;
      if (!pc) {
        disposeCall();
        setError(err.message || 'Failed to start call');
        setConnectionState('failed');
      }
      console.error('[WebRTC] Handle offer error:', err);
    }
  }, [addPendingCandidates, contextType, disposeCall, getCall, isCurrent, ownsPeer, partnerId, preparePeer, sessionId, socket]);

  const handleAnswer = useCallback(async (answer) => {
    const call = activeCall.current;
    const pc = call?.peer;
    if (!pc || !ownsPeer(call, pc) || pc.signalingState === 'stable') return;
    try {
      await pc.setRemoteDescription(new RTCSessionDescription(answer));
      if (ownsPeer(call, pc)) await addPendingCandidates(call, pc);
    } catch (err) {
      if (ownsPeer(call, pc)) console.error('Handle answer error:', err);
    }
  }, [addPendingCandidates, ownsPeer]);

  const handleIceCandidate = useCallback(async (candidate) => {
    const call = getCall();
    if (!call) return;
    const pc = call.peer;
    if (!pc?.remoteDescription) {
      call.candidates.push(candidate);
      return;
    }
    try {
      await pc.addIceCandidate(new RTCIceCandidate(candidate));
    } catch {
      // The remote description might have changed during negotiation.
    }
  }, [getCall]);

  const toggleVideo = useCallback(() => {
    const stream = activeCall.current?.stream;
    if (!stream) return;
    stream.getVideoTracks().forEach((track) => { track.enabled = !track.enabled; });
    setIsVideoEnabled((previous) => !previous);
  }, []);

  const toggleAudio = useCallback(() => {
    const stream = activeCall.current?.stream;
    if (!stream) return;
    stream.getAudioTracks().forEach((track) => { track.enabled = !track.enabled; });
    setIsAudioEnabled((previous) => !previous);
  }, []);

  const endCall = useCallback(({ notifyPeer = false } = {}) => {
    if (currentScope.current !== scope) return;
    const alreadyEnded = blockedScope.current === scope;
    disposeCall();
    if (notifyPeer && !alreadyEnded && socket && sessionId) {
      socket.emit('webrtc_end_call', { session_id: sessionId, context_type: contextType });
    }
  }, [contextType, disposeCall, scope, sessionId, socket]);

  const restartCamera = useCallback(async () => {
    const call = getCall();
    if (!call) return false;
    if (call.restart) return call.restart;

    call.restart = (async () => {
      cleanupStream(call.stream);
      call.stream = null;
      resetVideo(localVideoRef.current);
      setLocalStream(null);
      try {
        const stream = await getLocalStream(call);
        if (!stream || !isCurrent(call)) return false;

        const pc = call.peer;
        for (const sender of pc?.getSenders() || []) {
          if (!ownsPeer(call, pc)) return false;
          const replacement = stream.getTracks().find((track) => track.kind === sender.track?.kind);
          if (replacement) await sender.replaceTrack(replacement);
        }
        return isCurrent(call);
      } catch (err) {
        if (isCurrent(call)) setError('Failed to restart camera');
        return false;
      }
    })();

    try {
      return await call.restart;
    } finally {
      call.restart = null;
    }
  }, [getCall, getLocalStream, isCurrent, ownsPeer]);

  useEffect(() => {
    if (!socket) return undefined;
    const forThisCall = (data) => (
      currentScope.current === scope && sessionId && partnerId
      && (!data?.from_user || data.from_user === partnerId)
      && (!data?.session_id || data.session_id === sessionId)
      && (!data?.context_type || data.context_type === contextType)
    );
    const onOffer = (data) => { if (forThisCall(data)) return handleOffer(data.offer); };
    const onAnswer = (data) => { if (forThisCall(data)) return handleAnswer(data.answer); };
    const onIce = (data) => { if (forThisCall(data)) return handleIceCandidate(data.candidate); };
    const onEnd = (data) => { if (forThisCall(data)) disposeCall(); };
    const onDisconnect = () => {
      if (currentScope.current === scope) disposeCall({ block: false });
    };

    socket.on('webrtc_offer', onOffer);
    socket.on('webrtc_answer', onAnswer);
    socket.on('webrtc_ice_candidate', onIce);
    socket.on('webrtc_end_call', onEnd);
    socket.on('disconnect', onDisconnect);
    return () => {
      socket.off('webrtc_offer', onOffer);
      socket.off('webrtc_answer', onAnswer);
      socket.off('webrtc_ice_candidate', onIce);
      socket.off('webrtc_end_call', onEnd);
      socket.off('disconnect', onDisconnect);
    };
  }, [contextType, disposeCall, handleAnswer, handleIceCandidate, handleOffer, partnerId, scope, sessionId, socket]);

  const connected = socket?.connected;
  useEffect(() => {
    if (!autoStart || !connected || !sessionId || !partnerId) return undefined;
    const timer = setTimeout(() => {
      if (currentScope.current === scope && blockedScope.current !== scope && socket.connected) startCall();
    }, 300);
    return () => clearTimeout(timer);
  }, [autoStart, connected, partnerId, scope, sessionId, socket, startCall]);

  return {
    localVideoRef, remoteVideoRef, localStream, remoteStream, isVideoEnabled, isAudioEnabled,
    connectionState, error, startCall, endCall, restartCamera, toggleVideo, toggleAudio,
    performanceMode, setPerformanceMode, perfSettings,
  };
};

export default useWebRTC;
