/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./src/**/*.{js,jsx}"],
  theme: {
    extend: {
      colors: {
        "fc-bg": "#0a0a0f",
        "fc-bg-sec": "#14141f",
        "fc-card": "#1a1a28",
        "fc-card-hover": "#222235",
        "fc-text": "#e8e6e1",
        "fc-text-sec": "#8a8898",
        "fc-gold": "#c9a84c",
        "fc-amber": "#e8a838",
        "fc-red": "#c44b4b",
        "fc-green": "#4ba870",
        "fc-border": "#2a2a3a",
      },
      fontFamily: {
        display: ['"DM Serif Display"', "Georgia", "serif"],
        body: ['"Outfit"', "system-ui", "sans-serif"],
      },
    },
  },
  plugins: [],
};
