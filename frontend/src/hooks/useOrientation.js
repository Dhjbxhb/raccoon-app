import { useState, useEffect } from 'react';

// Matches the mobile breakpoint already used across Match.js, DrawGame.jsx and UnoGame.jsx.
const MOBILE_BREAKPOINT = 1024;

const readState = () => ({
  isMobile: window.innerWidth < MOBILE_BREAKPOINT,
  isPortrait: window.innerHeight >= window.innerWidth,
});

/**
 * Tracks viewport orientation and whether the current viewport counts as "mobile".
 * Orientation rules (portrait-only / landscape-only) should only ever be enforced
 * on mobile viewports, never on desktop.
 */
export const useOrientation = () => {
  const [state, setState] = useState(readState);

  useEffect(() => {
    const update = () => setState(readState());
    window.addEventListener('resize', update);
    window.addEventListener('orientationchange', update);
    return () => {
      window.removeEventListener('resize', update);
      window.removeEventListener('orientationchange', update);
    };
  }, []);

  return state;
};
