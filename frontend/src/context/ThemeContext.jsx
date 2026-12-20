import { createContext, useContext, useState, useEffect, useLayoutEffect, useCallback, useRef, useMemo } from 'react';

import { applyThemeToRoot, createThemeTransitionController } from '../lib/utils/themeDom.js';

const ThemeContext = createContext(null);
const THEME_KEY = 'inkora-theme';
const NOISE_KEY = 'inkora-noise';

function getSystemTheme() {
  if (typeof window === 'undefined') return 'light';
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function getStoredTheme() {
  try {
    return localStorage.getItem(THEME_KEY);
  } catch {
    return null;
  }
}

function storeTheme(theme) {
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch {
    // ignore
  }
}

function getStoredNoise() {
  try {
    return localStorage.getItem(NOISE_KEY);
  } catch {
    return null;
  }
}

function storeNoise(value) {
  try {
    localStorage.setItem(NOISE_KEY, value ? '1' : '0');
  } catch {
    // ignore
  }
}

export function ThemeProvider({ children }) {
  const transitionRef = useRef(null);
  const [systemTheme, setSystemTheme] = useState(getSystemTheme);
  const [theme, setThemeState] = useState(() => {
    const stored = getStoredTheme();
    return stored || 'system';
  });

  const [noise, setNoiseState] = useState(() => {
    const stored = getStoredNoise();
    return stored === '1';
  });

  const resolvedTheme = theme === 'system' ? systemTheme : theme;
  const prevResolvedRef = useRef(resolvedTheme);

  useLayoutEffect(() => {
    const root = document.documentElement;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (!transitionRef.current) {
      transitionRef.current = createThemeTransitionController(root, {
        raf: (callback) => window.requestAnimationFrame(callback),
        cancelRaf: (id) => window.cancelAnimationFrame(id),
        isHidden: () => document.hidden,
      });
    }
    if (prevResolvedRef.current === resolvedTheme) {
      applyThemeToRoot(root, resolvedTheme, meta);
    } else {
      transitionRef.current.apply(() => applyThemeToRoot(root, resolvedTheme, meta));
      prevResolvedRef.current = resolvedTheme;
    }
  }, [resolvedTheme]);

  useLayoutEffect(() => () => {
    transitionRef.current?.cancel();
    transitionRef.current = null;
  }, []);

  // Hidden tabs pause requestAnimationFrame: drop the suppression instead of leaving it pending.
  useEffect(() => {
    const handleVisibility = () => {
      if (document.hidden) transitionRef.current?.cancel();
    };
    document.addEventListener('visibilitychange', handleVisibility);
    return () => document.removeEventListener('visibilitychange', handleVisibility);
  }, []);

  useEffect(() => {
    const root = document.documentElement;
    if (noise) {
      root.classList.add('u-noise');
    } else {
      root.classList.remove('u-noise');
    }
  }, [noise]);

  useEffect(() => {
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const handler = (event) => setSystemTheme(event.matches ? 'dark' : 'light');
    mq.addEventListener('change', handler);
    // Also catch a preference change between initialization and subscription.
    setSystemTheme(mq.matches ? 'dark' : 'light');
    return () => mq.removeEventListener('change', handler);
  }, []);

  const setTheme = useCallback((next, origin) => {
    setThemeState(next);
    storeTheme(next);
  }, []);

  const toggleTheme = useCallback((origin) => {
    const next = resolvedTheme === 'dark' ? 'light' : 'dark';
    setThemeState(next);
    storeTheme(next);
  }, [resolvedTheme]);

  const setNoise = useCallback((value) => {
    setNoiseState(value);
    storeNoise(value);
  }, []);

  const toggleNoise = useCallback(() => {
    setNoiseState((current) => {
      const next = !current;
      storeNoise(next);
      return next;
    });
  }, []);

  const value = useMemo(() => ({
    theme, resolvedTheme, setTheme, toggleTheme, noise, setNoise, toggleNoise,
  }), [theme, resolvedTheme, setTheme, toggleTheme, noise, setNoise, toggleNoise]);

  return (
    <ThemeContext.Provider value={value}>
      {children}
    </ThemeContext.Provider>
  );
}

export function useTheme() {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error('useTheme must be used within ThemeProvider');
  return ctx;
}
