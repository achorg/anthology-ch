// "Copy Citation" button: copies the paper's BibTeX entry to the clipboard
// and shows it underneath so it can also be selected by hand.
document.addEventListener('DOMContentLoaded', function() {
  const button = document.getElementById('copy-citation');
  const box = document.getElementById('citation-box');
  const text = document.getElementById('citation-text');
  const status = document.getElementById('citation-status');
  if (!button || !box || !text || !status) return;

  let timer = null;

  function report(message, copied) {
    status.textContent = message;
    status.classList.toggle('is-copied', copied);
    clearTimeout(timer);
    if (copied) {
      timer = setTimeout(function() {
        status.textContent = 'BibTeX citation';
        status.classList.remove('is-copied');
      }, 3000);
    }
  }

  function selectText() {
    const range = document.createRange();
    range.selectNodeContents(text);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }

  const label = button.querySelector('span:not(.icon)');
  const icon = button.querySelector('i');

  function setOpen(open) {
    box.hidden = !open;
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (label) label.textContent = open ? 'Close Citation' : 'Copy Citation';
    if (icon) icon.className = open ? 'fas fa-xmark' : 'fas fa-copy';
  }

  button.addEventListener('click', function() {
    if (!box.hidden) {
      clearTimeout(timer);
      window.getSelection().removeAllRanges();
      setOpen(false);
      return;
    }
    setOpen(true);
    const copied = function() {
      report('Copied to clipboard!', true);
    };
    // Older browsers, and pages where the clipboard API is blocked: select
    // the text and try the legacy copy command before asking the reader.
    const failed = function() {
      selectText();
      let done = false;
      try { done = document.execCommand('copy'); } catch (e) { done = false; }
      if (done) {
        window.getSelection().removeAllRanges();
        copied();
      } else {
        report('Could not reach the clipboard. The citation is selected below; press Ctrl/Cmd+C to copy it.', false);
      }
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text.textContent).then(copied).catch(failed);
    } else {
      failed();
    }
  });
});
