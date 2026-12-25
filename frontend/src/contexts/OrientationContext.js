import React, { createContext, useContext, useState } from 'react';

// Default value lets pages that call useOrientationRequirement render safely
// in tests that mount them without the full App provider tree (a no-op
// setter and the 'portrait' default). The real app always wraps with
// OrientationProvider below, which overrides this with live state.
const OrientationContext = createContext({
  requirement: 'portrait',
  setRequirement: () => {},
});

/**
 * Holds the app's current orientation requirement for mobile viewports.
 * Defaults to 'portrait' (general Raccoon mobile usage). A page can switch
 * this to 'landscape' while a landscape-only feature (e.g. Drawing & Guessing)
 * is active, and must restore 'portrait' when that feature ends or unmounts.
 */
export const OrientationProvider = ({ children }) => {
  const [requirement, setRequirement] = useState('portrait');

  return (
    <OrientationContext.Provider value={{ requirement, setRequirement }}>
      {children}
    </OrientationContext.Provider>
  );
};

export const useOrientationRequirement = () => useContext(OrientationContext);
