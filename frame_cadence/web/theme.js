"use strict";

const themePresets = {
  dark: {canvas: "#101318", surface: "#1a1f27", accent: "#c2d9ed", user_bubble: "#232b36", assistant_text: "#eef2f6",
    fixed_node: "#f87171", ai_node: "#38bdf8", input_node: "#84cc16"},
  light: {canvas: "#ffffff", surface: "#f5f6f8", accent: "#2563eb", user_bubble: "#e9edf3", assistant_text: "#20242a",
    fixed_node: "#dc2626", ai_node: "#0284c7", input_node: "#4d7c0f"},
  warm: {canvas: "#f5f3ef", surface: "#eeebe5", accent: "#44665b", user_bubble: "#e1e7e0", assistant_text: "#292d2b",
    fixed_node: "#b45309", ai_node: "#0369a1", input_node: "#4d7c0f"},
};

function themeForeground(color) {
  const rgb = color.slice(1).match(/../g).map(value => {
    const channel = parseInt(value, 16) / 255;
    return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
  });
  const luminance = rgb[0] * 0.2126 + rgb[1] * 0.7152 + rgb[2] * 0.0722;
  return luminance > 0.179 ? "#171b21" : "#f4f6f8";
}

function applyTheme(value, persist = false) {
  const theme = {...themePresets.dark, ...value};
  if (!Object.values(theme).every(color => /^#[0-9a-f]{6}$/i.test(color))) return;
  const foreground = themeForeground(theme.canvas);
  const light = foreground === "#171b21";
  const variables = {canvas: theme.canvas, surface: theme.surface, accent: theme.accent,
    "fixed-node": theme.fixed_node, "ai-node": theme.ai_node, "input-node": theme.input_node,
    "user-bubble": theme.user_bubble, "user-text": themeForeground(theme.user_bubble),
    "assistant-text": theme.assistant_text, text: foreground, ink: themeForeground(theme.accent),
    sidebar: theme.surface, well: theme.canvas, line: light ? "#c9cdd3" : "#3b4552",
    muted: light ? "#59616d" : "#a6b0bd", error: light ? "#a52828" : "#f0b3a8", good: light ? "#267347" : "#a3d5bd"};
  for (const [key, color] of Object.entries(variables)) document.documentElement.style.setProperty("--" + key, color);
  document.documentElement.style.colorScheme = light ? "light" : "dark";
  if (persist) {
    try {localStorage.setItem("cadence-theme", JSON.stringify(theme));} catch {}
  }
}

try {applyTheme(JSON.parse(localStorage.getItem("cadence-theme")));} catch {}
if (document.body.classList.contains("canvas-page")) {
  fetch("/api/state").then(response => response.ok ? response.json() : null)
    .then(result => {if (result?.settings?.theme) applyTheme(result.settings.theme, true);}).catch(() => {});
}
