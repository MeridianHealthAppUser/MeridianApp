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
    const month = link.classList.contains('booking-calendar__nav');
    loading?.abort();
    const request = new AbortController();
    loading = request;
    let leaving = false;
    // While it loads (James, 1 Dec 2026): a spinner over what is changing, the times for a day or the month for a
    // month, and a tapped day is chosen at once.
    if (!month) {
      calendar.querySelectorAll('.booking-calendar__day.is-selected').forEach((day) => {
        day.classList.remove('is-selected');
        day.removeAttribute('aria-current');
      });
      link.classList.add('is-selected');
      link.setAttribute('aria-current', 'date');
      if (window.matchMedia?.('(max-width: 40rem)').matches) scrollToElement(calendar.querySelector('#booking-times'));
    }
    calendar.setAttribute('aria-busy', 'true');
    calendar.dataset.loading = month ? 'month' : 'day';
    try {
      const response = await fetch(partial, { credentials: 'same-origin', headers: { Accept: 'text/html' }, signal: request.signal });
      // Anything but the calendar (the session ended, or the enquiry was booked elsewhere): load the page itself.
      if (!response.ok || response.redirected) {
        leaving = true;
        window.location.assign(url);
        return;
      }
      const html = await response.text();
      calendar.innerHTML = html;
      try { window.history.replaceState(null, '', url); } catch (error) { /* history unavailable */ }
      if (payment && !chosen()) payment.hidden = true;
      // A month: its heading takes the focus. A day: its first time, or the message that it has none.
      const target = month ? calendar.querySelector('#booking-month') : (calendar.querySelector('[data-booking-slot]') || calendar.querySelector('#booking-times'));
      target?.focus?.({ preventScroll: true });
    } catch (error) {
      if (error.name !== 'AbortError') {
        leaving = true;
        window.location.assign(url);
      }
    } finally {
      // A later click has taken over, or the page itself is loading: the spinner stays.
      if (loading === request && !leaving) {
        calendar.removeAttribute('aria-busy');
        delete calendar.dataset.loading;
      }
    }
  });
});
