// Text → HTML helpers shared by the renderer (loaded as a classic <script> before
// app.js) and the node:test suite (via module.exports). Everything that reaches
// innerHTML from the model, the backend, Overmind or an error must pass through
// one of these: the main window holds the full window.deepconsole IPC bridge.

/** Escape a value for use in HTML text or a quoted attribute. null/undefined → ''. */
function escapeHtml(value) {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Only absolute http(s) links become <a>. The URL is matched after escaping, so it
// can hold no quotes or angle brackets; whitespace is refused as well.
const SAFE_LINK_RE = /^https?:\/\/[^\s<>"']+$/i;

/** Render a small markdown subset (code, bold, italic, links, line breaks) as safe HTML. */
function formatText(text) {
  if (!text) return '';
  let escaped = escapeHtml(text);
  // Code blocks
  escaped = escaped.replace(/```(\w*)\n?([\s\S]*?)```/g, '<pre><code>$2</code></pre>');
  // Inline code
  escaped = escaped.replace(/`([^`]+)`/g, '<code>$1</code>');
  // Bold
  escaped = escaped.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  // Italic
  escaped = escaped.replace(/\*([^*]+)\*/g, '<em>$1</em>');
  // Links: http(s) only; anything else (javascript:, data:, relative...) stays as plain text.
  escaped = escaped.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (match, label, url) =>
    SAFE_LINK_RE.test(url)
      ? `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`
      : match);
  // Line breaks
  escaped = escaped.replace(/\n/g, '<br>');
  return escaped;
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { escapeHtml, formatText };
}
