import '@testing-library/jest-dom/vitest';
import { afterEach, beforeEach } from 'vitest';
import { cleanup } from '@testing-library/react';

// The app saves its state in localStorage (persist.ts); start every test fresh.
beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  cleanup();
});
