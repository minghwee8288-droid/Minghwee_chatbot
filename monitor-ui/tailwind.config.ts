import type { Config } from 'tailwindcss';

const config: Config = {
  content: ['./app/**/*.{ts,tsx}', './components/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        brand: '#003E60',
        danger: '#DF0000',
        ok: '#1B7F3B',
        warn: '#B26A00',
      },
    },
  },
  plugins: [],
};

export default config;
