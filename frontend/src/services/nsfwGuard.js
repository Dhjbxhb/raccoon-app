// Client-side nudity signal using NSFWJS. It produces a candidate only: nothing
// is enforced from this module alone. Consumers must confirm with the server.

export const NSFW_CLASSES = ['Porn', 'Hentai'];
export const NSFW_PROBABILITY_THRESHOLD = 0.7;
export const CONFIRMATION_FRAMES = 2;

// Served from /public (see public/vendor and public/models). Order matters: the model
// definition and weights must load before the NSFWJS bundle, which carries TensorFlow.js.
const SCRIPT_URLS = [
  '/models/mobilenet_v2/model.min.js',
  '/models/mobilenet_v2/group1-shard1of1.min.js',
  '/vendor/nsfwjs/nsfwjs.min.js',
];

let modelPromise = null;

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = src;
    script.onload = resolve;
    script.onerror = () => reject(new Error(`Failed to load ${src}`));
    document.head.appendChild(script);
  });
}

// Loaded once, on first use, and only on pages that need it (the call page).
export function loadNsfwModel() {
  if (!modelPromise) {
    modelPromise = (async () => {
      for (const src of SCRIPT_URLS) {
        await loadScript(src);
      }
      if (typeof window.nsfwjs?.load !== 'function') {
        throw new Error('NSFWJS did not initialise');
      }
      return window.nsfwjs.load('MobileNetV2');
    })().catch((error) => {
      modelPromise = null; // allow a later retry after a transient failure
      throw error;
    });
  }
  return modelPromise;
}

export function isNsfwFrame(predictions, threshold = NSFW_PROBABILITY_THRESHOLD) {
  return (predictions || []).some(
    (p) => NSFW_CLASSES.includes(p.className) && p.probability > threshold
  );
}

// Counts consecutive candidate frames. Returns true once the streak is confirmed,
// then starts over so one suspicious stretch yields one confirmation.
export function createConfirmationStreak(requiredFrames = CONFIRMATION_FRAMES) {
  let hits = 0;
  return (isCandidate) => {
    hits = isCandidate ? hits + 1 : 0;
    if (hits >= requiredFrames) {
      hits = 0;
      return true;
    }
    return false;
  };
}
