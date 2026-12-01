// Booking the initial consultation after the screening form (Dr Czech, 1 Dec 2026): another month or day on the
// calendar swaps just the calendar in place (?partial=calendar), with no page reload, and payment shows once a time
// is chosen. Without scripts the calendar's links load the page, and payment always shows.
(window.MeridianPages?.register || ((_name, initialize) => initialize(null)))('questionnaire-booking', (lifecycle) => {
  const listen = lifecycle ? lifecycle.on : (target, ...args) => target?.addEventListener(...args);
  const form = document.querySelector('#checkout-form');
  const calendar = form?.querySelector('[data-booking-calendar]');
  const payment = form?.querySelector('[data-booking-payment]');
  if (!form || !calendar) return;
  const embedded = document.documentElement.classList.contains('questionnaire-embed');

  function scrollToElement(element) {
    const top = Math.max(0, Math.round(element.getBoundingClientRect().top + window.pageYOffset) - 16);
    // Inside the practice's WordPress page the frame is as tall as the page: the page around it scrolls instead.
    if (embedded) document.dispatchEvent(new CustomEvent('questionnaire:scroll-to', { detail: top }));
    else window.scrollTo({ top, behavior: 'smooth' });
  }

  // Payment waits for a time, unless one is already chosen or the page came back with something to fix.
  const chosen = () => Boolean(calendar.querySelector('[data-booking-slot]:checked'));
  if (payment && !chosen() && !form.querySelector('.form-errors, .field-error') && !payment.querySelector('details[open]')) {
    payment.hidden = true;
  }
  listen(form, 'change', (event) => {
    if (!event.target.matches?.('[data-booking-slot]') || !payment) return;
    const wasHidden = payment.hidden;
    payment.hidden = false;
    if (wasHidden) scrollToElement(payment);
  });

  let loading = null;
  listen(calendar, 'click', async (event) => {
    const link = event.target.closest?.('a[data-calendar-link]');
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
    event.preventDefault();
    const url = new URL(link.href, window.location.href);
    url.hash = '';
    const partial = new URL(url);
    partial.searchParams.set('partial', 'calendar');
    loading?.abort();
    loading = new AbortController();
    calendar.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(partial, { credentials: 'same-origin', headers: { Accept: 'text/html' }, signal: loading.signal });
      // Anything but the calendar (the session ended, or the enquiry was booked elsewhere): load the page itself.
      if (!response.ok || response.redirected) {
        window.location.assign(url);
        return;
      }
      calendar.innerHTML = await response.text();
      try { window.history.replaceState(null, '', url); } catch (error) { /* history unavailable */ }
      if (payment && !chosen()) payment.hidden = true;
      // A month: its heading takes the focus. A day: its first time, or the message that it has none.
      const month = link.classList.contains('booking-calendar__nav');
      const target = month ? calendar.querySelector('#booking-month') : (calendar.querySelector('[data-booking-slot]') || calendar.querySelector('#booking-times'));
      target?.focus?.({ preventScroll: true });
      if (!month && window.matchMedia?.('(max-width: 40rem)').matches) scrollToElement(calendar.querySelector('#booking-times'));
    } catch (error) {
      if (error.name !== 'AbortError') window.location.assign(url);
    } finally {
      calendar.removeAttribute('aria-busy');
    }
  });
});
