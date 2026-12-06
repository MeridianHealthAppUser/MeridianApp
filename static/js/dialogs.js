(window.MeridianPages?.register || ((_name, initialize) => initialize(null)))('dialogs', (lifecycle) => {
  const replaceUrl = value => window.MeridianNavigation?.replaceUrl ? window.MeridianNavigation.replaceUrl(value) : window.history.replaceState(window.history.state, '', value);
  const listen = lifecycle ? lifecycle.on : (target, ...args) => target?.addEventListener(...args);
/* Modal dialogs. A [data-modal-open="id"] button or link opens <dialog class="app-dialog" id="id"> as a modal;
   without scripts the link goes to a page with the same form instead. A dialog the server opened (after a form
   error) becomes a modal too. Cancel ([data-dialog-close]) or a click on the backdrop closes it, unless it has
   data-dialog-backdrop="static" to protect a long form from accidental dismissal. A dialog opens
   scrolled to its [data-dialog-scroll] element, if it has one. Opening one fires "dialog:open" on it, so a form
   inside can wait until it's shown (static/js/appointment_booking.js). */
(() => {
  const touchScreen = window.matchMedia('(hover: none) and (pointer: coarse)');
  function open(dialog) {
    if (dialog.open) dialog.close();
    // On a touch screen a dialog opens on its title, not its first box: a phone opens the box's keyboard or list
    // straight away when focus follows a tap, over the sheet as it appears (the Clinician list, Nov 2026). Tab goes on
    // to the first box. With a mouse it starts at the first box as it always has. A control marked autofocus still
    // takes it.
    const error = dialog.querySelector('.errorlist');
    const title = document.getElementById(dialog.getAttribute('aria-labelledby')) || dialog.querySelector('h2');
    if (touchScreen.matches && !error && title && dialog.contains(title) && !dialog.querySelector('[autofocus]')) {
      title.tabIndex = -1;
      title.setAttribute('autofocus', '');
    }
    dialog.showModal();
    dialog.dispatchEvent(new CustomEvent('dialog:open'));
    // After an error, start at the first field.
    const field = error ? dialog.querySelector('select, textarea, input:not([type="hidden"])') : null;
    if (field) field.focus();
    const mark = dialog.querySelector('[data-dialog-scroll]');
    if (mark) mark.scrollIntoView({ block: 'center' });
  }

  document.querySelectorAll('dialog.app-dialog').forEach((dialog) => {
    if (typeof dialog.showModal !== 'function') return;
    lifecycle?.cleanup(() => { if (dialog.open) dialog.close(); });
    // A dialog inside this one (Prescription changes over a subscription's timeline) closes only itself.
    dialog.querySelectorAll('[data-dialog-close]').forEach((button) => button.closest('dialog') === dialog && listen(button, 'click', (event) => {
      event.preventDefault();
      dialog.close();
    }));
    listen(dialog, 'click', (event) => {
      if (event.target === dialog && dialog.dataset.dialogBackdrop !== 'static') dialog.close();
    });
    if (dialog.hasAttribute('open')) open(dialog);
  });

  // Conversation headers can refresh while their existing dialogs stay in place.
  listen(document, 'click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    const trigger = event.target.closest('[data-modal-open]');
    if (!trigger) return;
    const dialog = document.getElementById(trigger.dataset.modalOpen);
    if (!dialog || typeof dialog.showModal !== 'function') return;
    event.preventDefault();
    open(dialog);
  });

  // The no-script link to a dialog (?update=status) leaves its query in the address; tidy it.
  const url = new URL(window.location.href);
  if (url.searchParams.has('update')) {
    url.searchParams.delete('update');
    replaceUrl(url.pathname + url.search + url.hash);
  }
})();

});
