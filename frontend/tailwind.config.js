/**
 * Signal Clarity design system.
 *
 * Colour behaves like telemetry rather than decoration: Samsung blue orients and acts,
 * TV Plus pink marks intervention, and the blue → purple → pink spectrum appears only at
 * moments of high significance. No colour outside this system is introduced.
 *
 * @type {import('tailwindcss').Config}
 */
export default {
  darkMode: 'class',
  content: ['./index.html', './src/**/*.{js,jsx,ts,tsx}'],
  theme: {
    extend: {
      fontFamily: {
        // One UI Sans and SamsungOne are used where licensed; Inter is the web fallback.
        sans: ['"One UI Sans"', 'SamsungOne', 'Inter', 'Arial', 'sans-serif'],
        mono: ['"JetBrains Mono"', '"Roboto Mono"', 'ui-monospace', 'monospace'],
      },
      fontSize: {
        // The scale the brief specifies, so every screen reads at the same rhythm.
        label: ['11px', { lineHeight: '16px', letterSpacing: '0.06em', fontWeight: '600' }],
        micro: ['12px', { lineHeight: '16px' }],
        small: ['13px', { lineHeight: '20px' }],
        body: ['14px', { lineHeight: '22px' }],
        card: ['16px', { lineHeight: '24px', fontWeight: '600' }],
        section: ['20px', { lineHeight: '28px', fontWeight: '600' }],
        page: ['28px', { lineHeight: '36px', fontWeight: '600', letterSpacing: '-0.01em' }],
        metric: ['26px', { lineHeight: '32px', fontWeight: '600', letterSpacing: '-0.01em' }],
        metricLg: ['34px', { lineHeight: '40px', fontWeight: '600', letterSpacing: '-0.02em' }],
      },
      colors: {
        brand: {
          50: 'rgb(var(--c-brand-50) / <alpha-value>)',
          100: 'rgb(var(--c-brand-100) / <alpha-value>)',
          200: 'rgb(var(--c-brand-200) / <alpha-value>)',
          300: 'rgb(var(--c-brand-300) / <alpha-value>)',
          400: 'rgb(var(--c-brand-400) / <alpha-value>)',
          500: 'rgb(var(--c-brand-500) / <alpha-value>)',
          600: 'rgb(var(--c-brand-600) / <alpha-value>)',
          700: 'rgb(var(--c-brand-700) / <alpha-value>)',
          800: 'rgb(var(--c-brand-800) / <alpha-value>)',
          900: 'rgb(var(--c-brand-900) / <alpha-value>)',
        },
        violet: {
          50: 'rgb(var(--c-violet-50) / <alpha-value>)',
          100: 'rgb(var(--c-violet-100) / <alpha-value>)',
          200: 'rgb(var(--c-violet-200) / <alpha-value>)',
          300: 'rgb(var(--c-violet-300) / <alpha-value>)',
          500: 'rgb(var(--c-violet-500) / <alpha-value>)',
          600: 'rgb(var(--c-violet-600) / <alpha-value>)',
          700: 'rgb(var(--c-violet-700) / <alpha-value>)',
        },
        pink: {
          50: 'rgb(var(--c-pink-50) / <alpha-value>)',
          100: 'rgb(var(--c-pink-100) / <alpha-value>)',
          200: 'rgb(var(--c-pink-200) / <alpha-value>)',
          300: 'rgb(var(--c-pink-300) / <alpha-value>)',
          500: 'rgb(var(--c-pink-500) / <alpha-value>)',
          600: 'rgb(var(--c-pink-600) / <alpha-value>)',
          700: 'rgb(var(--c-pink-700) / <alpha-value>)',
        },
        clean: {
          50: 'rgb(var(--c-clean-50) / <alpha-value>)',
          100: 'rgb(var(--c-clean-100) / <alpha-value>)',
          500: 'rgb(var(--c-clean-500) / <alpha-value>)',
          600: 'rgb(var(--c-clean-600) / <alpha-value>)',
        },
        // A constant dark: backdrops, letterboxing behind images, tooltips. Same in both themes.
        night: '#0B1020',
        rail: {
          DEFAULT: '#0D1430', // navigation rail — the operator's fixed anchor
          hover: '#16204A',
          active: '#1B2755',
          border: '#222C55',
          muted: '#9AA4C4',
          text: '#E7EAF5',
        },
        ink: {
          DEFAULT: 'rgb(var(--c-ink) / <alpha-value>)',
          soft: 'rgb(var(--c-ink-soft) / <alpha-value>)',
          muted: 'rgb(var(--c-ink-muted) / <alpha-value>)',
          faint: 'rgb(var(--c-ink-faint) / <alpha-value>)',
        },
        surface: {
          DEFAULT: 'rgb(var(--c-surface) / <alpha-value>)',
          sunken: 'rgb(var(--c-surface-sunken) / <alpha-value>)',
          raised: 'rgb(var(--c-surface-raised) / <alpha-value>)',
          line: 'rgb(var(--c-surface-line) / <alpha-value>)',
          lineStrong: 'rgb(var(--c-surface-lineStrong) / <alpha-value>)',
        },
      },
      boxShadow: {
        card: '0 1px 2px rgba(11, 16, 32, 0.04)',
        raised: '0 2px 8px rgba(11, 16, 32, 0.06), 0 1px 2px rgba(11, 16, 32, 0.04)',
        rail: '1px 0 0 rgba(34, 44, 85, 0.6)',
        pop: '0 12px 32px rgba(11, 16, 32, 0.12)',
      },
      borderRadius: {
        card: '10px',
        tile: '8px',
        pill: '999px',
      },
      backgroundImage: {
        // Reserved for moments of high significance, so the spectrum keeps its impact.
        spectrum: 'linear-gradient(100deg, #1428A0 0%, #7B2CBF 58%, #FF2D55 100%)',
        'spectrum-soft': 'linear-gradient(100deg, #1428A0 0%, #7B2CBF 100%)',
      },
      transitionDuration: { 150: '150ms' },
    },
  },
  plugins: [],
}
