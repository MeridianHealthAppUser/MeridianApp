(window.MeridianPages?.register || ((_name, initialize) => initialize(null)))('conversations', (lifecycle) => {
  const listen = lifecycle ? lifecycle.on : (target, ...args) => target?.addEventListener(...args);
/* Conversations (the record's Messages tab, Patient messages and Team messages): newest message in
   view, Enter sends, and the reply box ready when a conversation was opened. The page stays at the
   top so the heading and tabs stay in view. On Patient messages and Team messages the block runs to
   the bottom of the window on desktop; the CSS uses where it starts. */
(() => {
  const block = document.querySelector('[data-record-messages]');
  if (!block) return;
  // On a phone a conversation's actions open as a sheet (.conversation-tools). Message Action there opens its own
  // dialog in place of the sheet rather than over it: this runs first (capture), then dialogs.js opens the next one.
  listen(document, 'click', (event) => {
    const trigger = event.target.closest?.('.conversation-tools[open] [data-modal-open]');
    if (trigger) trigger.closest('dialog').close();
  }, true);
  if (block.classList.contains('record-inbox--fill')) {
    const notes = block.querySelector('.conversation-notes');
    const thread = block.querySelector('[data-record-conversation]');
    // The conversation's height with the notes closed, kept while they are open.
    const keep = () => {
      if (thread && !(notes && notes.open)) block.style.setProperty('--conversation-height', `${thread.offsetHeight}px`);
    };
    // On a phone an open conversation fills the screen from under the top bar to just above the bottom bar, and its
    // messages scroll inside it (staff_mobile.css; James, 5 Dec 2026). This works out that height exactly, again when
    // the screen turns, and keeps the newest message in view.
    const phone = window.matchMedia('(max-width: 52rem)');
    const fitPhone = (first) => {
      if (!block.closest('.inbox-content--thread')) return;
      if (!phone.matches) {
        block.style.removeProperty('--staff-thread-height');
        return;
      }
      const atBottom = thread && thread.scrollHeight - thread.clientHeight - thread.scrollTop < 70;
      const bar = document.querySelector('.staff-mobile-nav');
      const barTop = bar && getComputedStyle(bar).position === 'fixed' ? bar.getBoundingClientRect().top : window.innerHeight;
      const top = block.getBoundingClientRect().top + window.scrollY;
      block.style.setProperty('--staff-thread-height', `${Math.max(256, Math.floor(barTop - top - 12))}px`);
      if (thread && (first || atBottom)) thread.scrollTop = thread.scrollHeight;
    };
    const fit = (first) => {
      block.style.setProperty('--inbox-top', `${Math.round(block.getBoundingClientRect().top + window.scrollY)}px`);
      fitPhone(first === true);
      keep();
    };
    if (notes) listen(notes.querySelector('summary'), 'click', keep);
    fit(true);
    listen(window, 'resize', fit);
    listen(window, 'load', fit);
    if (document.fonts) document.fonts.ready.then(() => { if (!lifecycle || lifecycle.isActive) fit(); });
  }
  const conversation = block.querySelector('[data-record-conversation]');
  if (conversation) conversation.scrollTop = conversation.scrollHeight;
  const reply = block.querySelector('[data-record-reply] textarea');
  if (reply) {
    const grow = () => { reply.style.height = 'auto'; reply.style.height = `${Math.min(reply.scrollHeight, 160)}px`; };
    listen(reply, 'input', grow);
    listen(reply, 'keydown', (event) => {
      // Enter sends; Shift+Enter starts a new line.
      if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
      event.preventDefault();
      if (reply.value.trim()) reply.form.requestSubmit();
    });
    const url = new URL(window.location.href);
    if (url.searchParams.has('thread') || url.searchParams.get('new') === '1' || reply.form.querySelector('.record-error')) {
      reply.focus({ preventScroll: true });
    }
  }
})();

});
