import {
  CONFIRMATION_FRAMES,
  createConfirmationStreak,
  isNsfwFrame,
} from './nsfwGuard';

describe('isNsfwFrame', () => {
  test('flags a high-probability Porn or Hentai prediction', () => {
    expect(isNsfwFrame([{ className: 'Porn', probability: 0.9 }])).toBe(true);
    expect(isNsfwFrame([{ className: 'Hentai', probability: 0.71 }])).toBe(true);
  });

  test('ignores neutral content and low probabilities', () => {
    expect(isNsfwFrame([{ className: 'Neutral', probability: 0.99 }])).toBe(false);
    expect(isNsfwFrame([{ className: 'Porn', probability: 0.7 }])).toBe(false);
    expect(isNsfwFrame([{ className: 'Drawing', probability: 0.95 }])).toBe(false);
  });

  test('handles empty or missing predictions', () => {
    expect(isNsfwFrame([])).toBe(false);
    expect(isNsfwFrame(undefined)).toBe(false);
  });
});

describe('createConfirmationStreak', () => {
  test('confirms only after consecutive candidate frames', () => {
    const observe = createConfirmationStreak(CONFIRMATION_FRAMES);
    expect(observe(true)).toBe(false);
    expect(observe(true)).toBe(true);
  });

  test('a clean frame resets the streak', () => {
    const observe = createConfirmationStreak(2);
    expect(observe(true)).toBe(false);
    expect(observe(false)).toBe(false);
    expect(observe(true)).toBe(false);
  });

  test('restarts after a confirmation so one stretch yields one confirmation', () => {
    const observe = createConfirmationStreak(2);
    expect(observe(true)).toBe(false);
    expect(observe(true)).toBe(true);
    expect(observe(true)).toBe(false);
  });
});
