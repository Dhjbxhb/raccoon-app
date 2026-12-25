import React from 'react';
import { RotateCcw } from 'lucide-react';
import { useOrientation } from '@/hooks/useOrientation';
import { useOrientationRequirement } from '@/contexts/OrientationContext';

/**
 * Renders children unchanged, and overlays a full-screen "rotate your device"
 * message when the current mobile orientation does not match what the active
 * page/feature requires (e.g. portrait-only general usage, landscape-only
 * Drawing & Guessing). Children stay mounted so an active call/game session
 * is never torn down by a transient rotation.
 */
const OrientationGate = ({ children }) => {
  const { isMobile, isPortrait } = useOrientation();
  const { requirement } = useOrientationRequirement();

  const blocked = isMobile && (
    (requirement === 'portrait' && !isPortrait) ||
    (requirement === 'landscape' && isPortrait)
  );

  return (
    <>
      {children}
      {blocked && (
        <div className="fixed inset-0 z-[9999] flex flex-col items-center justify-center gap-4 bg-[#0a0818] px-6 text-center">
          <RotateCcw className="h-12 w-12 animate-pulse text-purple-400" />
          <p className="text-lg font-semibold text-white">
            {requirement === 'landscape'
              ? 'Please rotate your device to landscape to continue'
              : 'Please rotate your device to portrait to continue'}
          </p>
        </div>
      )}
    </>
  );
};

export default OrientationGate;
