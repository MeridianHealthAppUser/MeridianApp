/* Archive and restore stay on the current screen until an explicit confirmation. */
(window.MeridianPages?.register || ((_name, initialize) => initialize(null)))('archive_dialogs', (lifecycle) => {
  'use strict';
  if (!window.HTMLDialogElement || typeof HTMLDialogElement.prototype.showModal !== 'function') return;
  const listen = lifecycle ? lifecycle.on : (target, ...args) => target.addEventListener(...args);
  let dialog = null;
  let opener = null;
  let pending = null;
  let submitting = false;
  let disposed = false;
  let generation = 0;
  const active = () => !disposed && (!lifecycle || lifecycle.isActive);

  function removeDialog(restoreFocus = true) {
    if (dialog) {
      if (dialog.open) dialog.close();
      dialog.remove();
      dialog = null;
    }
    if (restoreFocus && opener?.isConnected) opener.focus();
  }

  function dismiss() {
    if (submitting) return;
    generation += 1;
    pending?.abort();
    pending = null;
    removeDialog();
  }

  function show(next) {
    removeDialog(false);
    dialog = next;
    dialog.removeAttribute('open');
    dialog.dataset.archiveDialog = '';
    document.body.append(dialog);
    listen(dialog, 'cancel', event => { event.preventDefault(); dismiss(); });
    listen(dialog, 'click', event => { if (event.target === dialog) dismiss(); });
    dialog.showModal();
    dialog.dispatchEvent(new CustomEvent('dialog:open'));
    const heading = dialog.querySelector('h2, h1');
    if (heading) { heading.tabIndex = -1; heading.focus(); }
  }

  function notice(message, url, loading = false) {
    const next = document.createElement('dialog');
    next.className = 'app-dialog inventory-safety-dialog';
    next.setAttribute('aria-labelledby', 'archive-dialog-notice-title');
    const body = document.createElement('div');
    body.className = 'app-dialog__body';
    const heading = document.createElement('h2');
    heading.id = 'archive-dialog-notice-title';
    heading.textContent = loading ? 'Loading record…' : 'Record unavailable';
    const description = document.createElement('p');
    description.setAttribute('role', loading ? 'status' : 'alert');
    description.textContent = message;
    const actions = document.createElement('div');
    actions.className = 'app-dialog__actions';
    const close = document.createElement('button');
    close.type = 'button'; close.className = 'console-button console-button--secondary';
    close.dataset.archiveClose = ''; close.textContent = 'Close';
    if (url && !loading) {
      const fallback = document.createElement('a');
      fallback.href = url; fallback.dataset.nativeNavigation = '';
      fallback.className = 'console-button console-button--secondary';
      fallback.textContent = 'Open confirmation page'; actions.append(fallback);
    }
    actions.append(close); body.append(heading, description, actions); next.append(body);
    show(next);
  }

  async function responseDialog(response, url) {
    if (response.status === 403 || response.status === 401) {
      notice('Your access has changed or the session has expired. Reload the page and sign in with Super Admin access.', url);
      return;
    }
    if (response.redirected) {
      notice('The session has changed. Reload the page before archiving or restoring this record.', url);
      return;
    }
    const html = await response.text();
    if (!active()) return;
    const next = new DOMParser().parseFromString(html, 'text/html').querySelector('dialog.app-dialog');
    if (!next || (!response.ok && response.status !== 400)) {
      notice('This record could not be loaded. Reload the page and try again.', url);
      return;
    }
    const form = next.querySelector('form');
    if (form && !form.getAttribute('action')) form.action = url;
    show(document.importNode(next, true));
  }

  async function open(trigger) {
    if (submitting) return;
    const url = new URL(trigger.href, window.location.href);
    if (url.origin !== window.location.origin) return;
    generation += 1;
    const current = generation;
    pending?.abort(); pending = new AbortController();
    opener = trigger;
    notice('Checking whether this record can be archived or restored.', null, true);
    try {
      const request = lifecycle ? lifecycle.fetch.bind(lifecycle) : window.fetch.bind(window);
      const response = await request(url.href, {credentials: 'same-origin', signal: pending.signal,
        headers: {'X-Archive-Dialog': '1'}});
      if (!active() || current !== generation) return;
      await responseDialog(response, url.href);
    } catch (error) {
      if (error.name !== 'AbortError' && active() && current === generation) {
        notice('Could not load the archive options. Check the connection and try again.', url.href);
      }
    } finally {
      if (current === generation) pending = null;
    }
  }

  listen(document, 'click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    const close = event.target.closest?.('[data-archive-close]');
    if (close && dialog?.contains(close)) { event.preventDefault(); dismiss(); return; }
    const trigger = event.target.closest?.('a[data-archive-open]');
    if (!trigger || new URL(trigger.href, location.href).origin !== location.origin) return;
    event.preventDefault(); open(trigger);
  });

  listen(document, 'submit', async event => {
    const form = event.target;
    if (!dialog?.contains(form) || form.tagName !== 'FORM') return;
    event.preventDefault();
    if (submitting || !form.reportValidity()) return;
    const url = new URL(form.getAttribute('action') || opener?.href || location.href, location.href);
    if (url.origin !== location.origin) return;
    const body = new FormData(form);
    if (event.submitter?.name) body.append(event.submitter.name, event.submitter.value);
    submitting = true;
    form.setAttribute('aria-busy', 'true');
    const buttons = [...form.querySelectorAll('button[type="submit"], input[type="submit"]')];
    const states = buttons.map(button => button.disabled);
    buttons.forEach(button => { button.disabled = true; });
    const status = document.createElement('p'); status.setAttribute('role', 'status');
    status.textContent = 'Saving change…'; form.append(status);
    try {
      // A submitted mutation must finish; navigation cleanup only aborts pending reads.
      const response = await fetch(url.href, {method: 'POST', body, credentials: 'same-origin',
        headers: {'X-Archive-Dialog': '1'}});
      if (!active()) return;
      if (response.ok && response.redirected) {
        const destination = new URL(response.url, location.href);
        if (destination.origin === location.origin && destination.pathname.endsWith('/settings/archived-records/')) {
          window.location.assign(destination.href); return;
        }
      }
      submitting = false;
      await responseDialog(response, url.href);
    } catch (error) {
      if (!active()) return;
      status.setAttribute('role', 'alert');
      status.textContent = 'The result could not be confirmed. Reload the page to check this record before trying again.';
    } finally {
      submitting = false;
      if (form.isConnected) {
        form.removeAttribute('aria-busy');
        buttons.forEach((button, index) => { button.disabled = states[index]; });
      }
    }
  });

  function cleanup() {
    disposed = true; generation += 1; pending?.abort(); pending = null;
    removeDialog(false);
  }
  listen(document, 'workspace:navigating', () => {
    generation += 1; pending?.abort(); pending = null; removeDialog(false);
  });
  lifecycle?.cleanup(cleanup);
});
