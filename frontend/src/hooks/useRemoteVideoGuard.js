import { useEffect } from 'react';
import {
  createConfirmationStreak,
  isNsfwFrame,
  loadNsfwModel,
} from '@/services/nsfwGuard';

export const SAMPLE_INTERVAL_MS = 3000;
export const SEND_COOLDOWN_MS = 10000; // the server enforces its own limit as well
const FRAME_SIZE = 224;
const FRAME_QUALITY = 0.6;

// Samples the partner's incoming video and sends a frame to the server only after
// the on-device model flags consecutive frames. The server confirms the frame before
// any action. Nothing is stored on the client, and sampling pauses while the tab is hidden.
export function useRemoteVideoGuard({ socket, sessionId, videoRef, enabled }) {
  useEffect(() => {
    if (!enabled || !socket || !sessionId) return undefined;

    let cancelled = false;
    let timer = null;
    let busy = false;
    let lastSentAt = 0;
    let model = null;
    const observe = createConfirmationStreak();
    const canvas = document.createElement('canvas');
    canvas.width = FRAME_SIZE;
    canvas.height = FRAME_SIZE;
    const context = canvas.getContext('2d');

    const sample = async () => {
      const video = videoRef.current;
      if (busy || !model || document.hidden || !video || video.readyState < 2 || !video.videoWidth) {
        return;
      }
      busy = true;
      try {
        context.drawImage(video, 0, 0, FRAME_SIZE, FRAME_SIZE);
        const predictions = await model.classify(canvas);
        if (cancelled) return;
        const confirmed = observe(isNsfwFrame(predictions));
        if (confirmed && Date.now() - lastSentAt >= SEND_COOLDOWN_MS) {
          lastSentAt = Date.now();
          socket.emit('camera_frame', {
            session_id: sessionId,
            frame: canvas.toDataURL('image/jpeg', FRAME_QUALITY),
          });
        }
      } catch (error) {
        // Documented choice: a failed sample is skipped and the next one is tried.
        // Frames are never logged.
        void error;
      } finally {
        busy = false;
      }
    };

    loadNsfwModel()
      .then((loaded) => {
        if (cancelled) return;
        model = loaded;
        timer = setInterval(sample, SAMPLE_INTERVAL_MS);
      })
      .catch(() => {
        // Model unavailable (for example, blocked offline): the guard stays off for this call.
      });

    return () => {
      cancelled = true;
      if (timer) clearInterval(timer);
    };
  }, [enabled, socket, sessionId, videoRef]);
}
