// Theme tokens and Shadow DOM styles. Every token is a CSS custom property on
// the host, so a page restyles the widget from outside:
//   ai-search { --ai-search-color-accent: #8a1538; }
// The defaults below meet WCAG 2.2 AA (4.5:1 for text, 3:1 for borders and the
// focus ring) on the backgrounds they are paired with: see test/contrast.test.js.
// If you override a colour, check the pair you changed.

export const TOKENS = {
  '--ai-search-font-family': 'inherit',
  '--ai-search-font-size': '1rem',
  '--ai-search-color-fg': '#1a1a1a',
  '--ai-search-color-muted': '#595959',
  '--ai-search-color-bg': '#ffffff',
  '--ai-search-color-surface': '#f4f4f4',
  '--ai-search-color-border': '#767676',
  '--ai-search-color-divider': '#d4d4d4',
  '--ai-search-color-accent': '#0b5cad',
  '--ai-search-color-accent-fg': '#ffffff',
  '--ai-search-color-focus': '#0b5cad',
  '--ai-search-color-warning-bg': '#fff4e5',
  '--ai-search-color-warning-fg': '#5c3b00',
  '--ai-search-color-error': '#a40000',
  '--ai-search-radius': '6px',
  '--ai-search-gap': '1rem',
  '--ai-search-max-width': 'none',
};

// Pairs (foreground token, background token, minimum ratio) the defaults must meet.
export const CONTRAST_PAIRS = [
  ['--ai-search-color-fg', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-fg', '--ai-search-color-surface', 4.5],
  ['--ai-search-color-muted', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-muted', '--ai-search-color-surface', 4.5],
  ['--ai-search-color-accent', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-accent', '--ai-search-color-surface', 4.5],
  ['--ai-search-color-accent-fg', '--ai-search-color-accent', 4.5],
  ['--ai-search-color-warning-fg', '--ai-search-color-warning-bg', 4.5],
  ['--ai-search-color-error', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-border', '--ai-search-color-bg', 3],
  ['--ai-search-color-focus', '--ai-search-color-bg', 3],
  ['--ai-search-color-focus', '--ai-search-color-surface', 3],
];

const tokenDecls = Object.entries(TOKENS)
  .map(([k, v]) => `${k}:${v};`)
  .join('');

export const CSS = `
:host{${tokenDecls}display:block;max-width:var(--ai-search-max-width);color:var(--ai-search-color-fg);font-family:var(--ai-search-font-family);font-size:var(--ai-search-font-size);line-height:1.5}
:host([hidden]){display:none}
*,*::before,*::after{box-sizing:border-box}
.root{display:flex;flex-direction:column;gap:var(--ai-search-gap)}
.sr-only{position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;clip-path:inset(50%);white-space:nowrap;border:0}
form{display:flex;gap:.5rem}
input[type=search]{flex:1;min-width:0;min-height:2.75rem;padding:.5rem .75rem;font:inherit;color:var(--ai-search-color-fg);background:var(--ai-search-color-bg);border:1px solid var(--ai-search-color-border);border-radius:var(--ai-search-radius)}
input[type=search]::placeholder{color:var(--ai-search-color-muted);opacity:1}
button{min-width:2.75rem;min-height:2.75rem;padding:.5rem 1rem;font:inherit;font-weight:600;cursor:pointer;color:var(--ai-search-color-accent-fg);background:var(--ai-search-color-accent);border:1px solid var(--ai-search-color-accent);border-radius:var(--ai-search-radius)}
button.secondary{color:var(--ai-search-color-accent);background:var(--ai-search-color-bg)}
:focus-visible{outline:3px solid var(--ai-search-color-focus);outline-offset:2px}
.heading{margin:0;font-size:1.125rem;font-weight:700}
.count{margin:0;color:var(--ai-search-color-muted)}
.status{margin:0;color:var(--ai-search-color-muted)}
.error{margin:0;padding:.75rem 1rem;color:var(--ai-search-color-error);border:1px solid var(--ai-search-color-error);border-radius:var(--ai-search-radius);background:var(--ai-search-color-bg)}
.answer{padding:var(--ai-search-gap);background:var(--ai-search-color-surface);border-radius:var(--ai-search-radius)}
.answer .notice{margin:.25rem 0 .75rem;font-size:.875rem;color:var(--ai-search-color-muted)}
.answer-body p,.answer-body ul,.answer-body ol{margin:0 0 .75rem}
.answer-body ul,.answer-body ol{padding-inline-start:1.5rem}
.answer-body code{padding:0 .25rem;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.9em;background:var(--ai-search-color-bg);border-radius:3px}
.answer-body a[data-source=citation]{display:inline-block;min-width:1.5rem;min-height:1.5rem;text-align:center;font-size:.875em;vertical-align:baseline}
a{color:var(--ai-search-color-accent);text-underline-offset:.15em}
.warning{margin:0;padding:.5rem .75rem;color:var(--ai-search-color-warning-fg);background:var(--ai-search-color-warning-bg);border-radius:var(--ai-search-radius)}
.sources{margin:.5rem 0 0;padding:0;list-style:none;font-size:.875rem}
.sources li{min-height:1.5rem}
.group-title{margin:1rem 0 .25rem;font-size:1rem;font-weight:700}
ul.results{margin:0;padding:0;list-style:none}
.result{padding:.75rem 0;border-bottom:1px solid var(--ai-search-color-divider)}
.result a.title{display:inline-block;min-height:1.5rem;font-weight:600;font-size:1.0625rem}
.result .url{margin:0;font-size:.875rem;color:var(--ai-search-color-muted);overflow-wrap:anywhere}
.result .snippet{margin:.25rem 0 0}
.more{align-self:flex-start}
[hidden]{display:none!important}
@media (prefers-reduced-motion:no-preference){
  .streaming::after{content:"";display:inline-block;width:.5rem;height:.5rem;margin-inline-start:.25rem;border-radius:50%;background:var(--ai-search-color-muted);animation:ai-search-pulse 1.2s ease-in-out infinite}
  @keyframes ai-search-pulse{0%,100%{opacity:.25}50%{opacity:1}}
}
@media (forced-colors:active){
  button{border:1px solid ButtonText}
  .answer{border:1px solid CanvasText}
}
`;
