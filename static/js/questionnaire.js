(window.MeridianPages?.register || ((_name, initialize) => initialize(null)))('questionnaire', (lifecycle) => {
  const listen = lifecycle ? lifecycle.on : (target, ...args) => target?.addEventListener(...args);
(() => {
  const form = document.querySelector('#screening-form');
  if (!form) return;
  const heightInput = form.elements.namedItem('height_cm');
  const weightInput = form.elements.namedItem('weight_kg');
  const ageInput = form.elements.namedItem('age');
  const practiceInput = form.elements.namedItem('practice');
  const consentInput = form.elements.namedItem('service_consent');
  const documents = [...form.querySelectorAll('[data-practice-id]')];
  const bmiOutput = form.querySelector('#bmi-result');

  // A phone set to South Africa types a comma as the decimal mark (119,8), which the form accepts too.
  const measure = input => Number(String(input?.value ?? '').trim().replace(',', '.'));
  function bmi() {
    const height = measure(heightInput);
    const weight = measure(weightInput);
    const value = weight / ((height / 100) ** 2);
    return height > 0 && weight > 0 && Number.isFinite(value) && value < 1000 ? value : null;
  }
  // The rules compare the BMI as shown, to one decimal, so a BMI shown as 25.0 passes a limit of 25 (Dr Czech, 1 Dec
  // 2026; care.screening.shown_bmi on the server).
  function shownBmi() {
    const value = bmi();
    return value === null ? null : Math.round(value * 10) / 10;
  }
  function updateBmi() {
    const value = shownBmi();
    if (bmiOutput) bmiOutput.textContent = value === null ? '–' : value.toFixed(1);
  }
  function updatePracticeDocuments() {
    if (!practiceInput || !documents.length) return;
    documents.forEach(section => { section.hidden = section.dataset.practiceId !== practiceInput.value; });
  }
  listen(heightInput, 'input', updateBmi);
  listen(weightInput, 'input', updateBmi);
  listen(practiceInput, 'change', () => {
    // Each practice has its own screening questions: reload the form for the chosen practice (not while editing one).
    const params = new URLSearchParams(window.location.search);
    if (practiceInput.tagName === 'SELECT' && params.get('edit') !== '1') {
      params.set('practice', practiceInput.value);
      window.location.assign(`${window.location.pathname}?${params.toString()}`);
      return;
    }
    updatePracticeDocuments();
    if (consentInput) consentInput.checked = false;
  });
  updateBmi();
  updatePracticeDocuments();

  // --- Steps (Dr Czech, 30 Nov 2026): one at a time under a progress bar, Back and Next between them. ---------------
  const steps = [...form.querySelectorAll('[data-step]')];
  const back = form.querySelector('[data-step-back]');
  const next = form.querySelector('[data-step-next]');
  const submit = form.querySelector('[data-step-submit]');
  const progress = document.querySelector('[data-step-progress]');
  const card = document.querySelector('#questionnaire-assessment') || form;
  const preview = form.hasAttribute('data-preview');
  const embedded = document.documentElement.classList.contains('questionnaire-embed');
  const stepOf = element => Number(element?.closest('[data-step]')?.dataset.step || 0);
  let current = 1;
  let pushed = 0; // steps this page added to the browser's history, so Back can retrace them

  // The practice's rules (Screening Setup), checked on the step that completes them: a failed answer, an age under 18
  // or a BMI outside the limits shows the fail message there and stops the form. The server checks again on submit.
  const rules = form.dataset;
  const checks = [];
  if (rules.ageFails && ageInput) {
    checks.push({ step: stepOf(ageInput), fails: () => /^\d+$/.test(ageInput.value.trim()) && Number(ageInput.value) > 0 && Number(ageInput.value) < 18 });
  }
  const minimum = Number(rules.bmiMinimum);
  const conditionBelow = Number(rules.bmiConditionBelow);
  if (rules.bmiBelowFails && heightInput) {
    checks.push({ step: stepOf(heightInput), fails: () => { const value = shownBmi(); return value !== null && value < minimum; } });
  }
  const condition = form.querySelector('[data-question-key="weight_related_condition"]');
  if (rules.bmiConditionFails && heightInput && condition) {
    checks.push({
      step: Math.max(stepOf(heightInput), stepOf(condition)),
      fails: () => {
        const value = shownBmi();
        return value !== null && value >= minimum && value < conditionBelow && condition.querySelector('input:checked')?.value === 'no';
      },
    });
  }
  form.querySelectorAll('[data-fail-values]').forEach((question) => {
    const values = question.dataset.failValues.split(' ').filter(Boolean);
    checks.push({ step: stepOf(question), fails: () => [...question.querySelectorAll('input:checked')].some(input => values.includes(input.value)) });
  });
  const failing = () => checks.some(check => check.step && check.step <= current && check.fails());

  let failShown = false;
  function showFail(show) {
    failShown = show;
    steps.forEach((step) => {
      const box = step.querySelector('[data-step-fail]');
      if (box) box.hidden = !(show && Number(step.dataset.step) === current);
    });
    if (next) next.disabled = show && !preview;
    if (submit && !preview) submit.disabled = show;
  }
  const refresh = () => showFail(failing());

  // Next Step checks the step's own answers (James, 30 Nov 2026): every one missing or wrong is outlined red with a
  // short message under it, the first gets the focus, and each mark clears as soon as it's put right. Our own
  // messages rather than the browser's bubbles, which phones don't always show.
  // One wording for anything missing, shown small in capitals (James, 30 Nov 2026).
  const REQUIRED = 'This field is required';
  const MISSING = { text: REQUIRED, choice: REQUIRED, ticks: REQUIRED, consent: REQUIRED };
  function checksFor(step) {
    const units = [];
    step.querySelectorAll('.question-field').forEach((box) => {
      const field = box.querySelector('input:not([type="radio"]):not([type="checkbox"]):not([type="hidden"]), select, textarea');
      if (!field || !field.willValidate) return;
      units.push({ box, fields: [field], problem: () => {
        if (field.validity.valid) return '';
        return field.validity.valueMissing ? MISSING.text : field.validationMessage;
      } });
    });
    step.querySelectorAll('fieldset.questionnaire-question').forEach((box) => {
      const radios = [...box.querySelectorAll('input[type="radio"]')];
      const ticks = [...box.querySelectorAll('input[type="checkbox"]')];
      if (radios.some(radio => radio.required)) {
        units.push({ box, fields: radios, problem: () => (radios.some(radio => radio.checked) ? '' : MISSING.choice) });
      } else if (box.hasAttribute('data-required') && ticks.length) {
        units.push({ box, fields: ticks, problem: () => (ticks.some(tick => tick.checked) ? '' : MISSING.ticks) });
      }
    });
    step.querySelectorAll('.question-check').forEach((box) => {
      const tick = box.querySelector('input[type="checkbox"]');
      if (tick?.required) units.push({ box, fields: [tick], problem: () => (tick.checked ? '' : MISSING.consent) });
    });
    return units;
  }
  function mark(unit) {
    const problem = unit.problem();
    unit.box.classList.toggle('is-invalid', Boolean(problem));
    unit.fields.forEach((field) => { if (problem) field.setAttribute('aria-invalid', 'true'); else field.removeAttribute('aria-invalid'); });
    // The message sits inside the field's box, or just after the consent tick's row.
    const inside = !unit.box.classList.contains('question-check');
    let note = inside ? unit.box.querySelector(':scope > [data-client-error]') : unit.box.nextElementSibling;
    if (note && !note.hasAttribute('data-client-error')) note = null;
    if (problem) {
      if (!note) {
        note = document.createElement('small');
        note.className = 'field-error';
        note.setAttribute('data-client-error', '');
        if (inside) unit.box.append(note);
        else unit.box.after(note);
      }
      note.textContent = problem;
    } else {
      note?.remove();
    }
    return !problem;
  }
  function stepIsValid(step) {
    if (preview) return true;
    const invalid = checksFor(step).filter(unit => !mark(unit));
    if (!invalid.length) return true;
    const first = invalid[0];
    const target = first.fields.find(field => field.checked) || first.fields[0];
    target.focus({ preventScroll: true });
    scrollToElement(first.box);
    return false;
  }
  // Putting an answer right clears its mark straight away.
  function recheck(event) {
    const box = event.target.closest?.('.is-invalid');
    if (!box) return;
    const step = box.closest('[data-step]');
    if (step) checksFor(step).filter(unit => unit.box === box).forEach(mark);
  }
  function scrollToElement(element) {
    const top = Math.max(0, Math.round(element.getBoundingClientRect().top + window.pageYOffset) - 90);
    if (embedded) document.dispatchEvent(new CustomEvent('questionnaire:scroll-to', { detail: top }));
    else window.scrollTo({ top, behavior: 'smooth' });
  }

  function bringIntoView() {
    const top = Math.max(0, Math.round(card.getBoundingClientRect().top + window.pageYOffset) - 12);
    // Inside the practice's WordPress page the frame is as tall as the form: the page around it scrolls instead.
    if (embedded) document.dispatchEvent(new CustomEvent('questionnaire:scroll-to', { detail: top }));
    else if (card.getBoundingClientRect().top < 0) window.scrollTo({ top, behavior: 'smooth' });
  }

  function show(number, { push = true, focus = true } = {}) {
    current = Math.min(Math.max(number, 1), steps.length);
    steps.forEach((step) => { step.hidden = Number(step.dataset.step) !== current; });
    const last = current === steps.length;
    if (back) back.hidden = current === 1;
    if (next) next.hidden = last;
    if (submit) submit.hidden = !last;
    if (progress) {
      const percent = Math.round((current / steps.length) * 100);
      const fill = progress.querySelector('[data-step-bar]');
      fill.style.width = `${percent}%`;
      fill.textContent = `${percent}%`;
      progress.querySelector('[role="progressbar"]').setAttribute('aria-valuenow', String(percent));
      progress.querySelector('[data-step-label]').textContent = `Step ${current} of ${steps.length} · ${steps[current - 1].dataset.stepTitle}`;
    }
    refresh();
    if (push) {
      try {
        window.history.pushState({ screeningStep: current }, '');
        pushed += 1;
      } catch (error) { /* history unavailable */ }
    } else {
      try { window.history.replaceState({ screeningStep: current }, ''); } catch (error) { /* history unavailable */ }
    }
    if (focus) {
      bringIntoView();
      steps[current - 1].querySelector('.questionnaire-step__title')?.focus({ preventScroll: true });
    }
  }

  function goNext() {
    const step = steps[current - 1];
    if (!stepIsValid(step)) return;
    if (failing()) {
      showFail(true);
      return;
    }
    show(current + 1);
  }

  if (steps.length > 1) {
    form.classList.add('is-stepped');
    if (progress) progress.hidden = false;
    listen(next, 'click', goNext);
    listen(back, 'click', () => {
      if (pushed > 0) window.history.back(); // popstate shows the step before
      else show(current - 1, { push: false });
    });
    listen(form, 'submit', (event) => {
      // Enter in a box before the last step moves on rather than sending the form.
      if (current < steps.length) {
        event.preventDefault();
        goNext();
        return;
      }
      if (!stepIsValid(steps[current - 1]) || failing()) {
        event.preventDefault();
        refresh();
      }
    });
    // An answer changed: check again; while the message shows, typing a correction clears it straight away.
    listen(form, 'change', (event) => { recheck(event); refresh(); });
    listen(form, 'input', (event) => { recheck(event); if (failShown) refresh(); });
    // The phone's back button goes to the step before, not off the form.
    listen(window, 'popstate', (event) => {
      const step = event.state?.screeningStep;
      if (!step) return;
      pushed = Math.max(0, pushed + (step < current ? -1 : 1));
      show(step, { push: false });
    });
    // Sent back with mistakes: open the first step that has one; a problem with the form as a whole, the last step.
    const withError = steps.find(step => step.querySelector('.field-error'));
    const start = withError ? Number(withError.dataset.step) : (form.querySelector('.form-errors') ? steps.length : 1);
    show(start, { push: false, focus: start !== 1 });
  }

  // How It Works on a phone: the step titles down a line, each opening its text, so the form starts on the first
  // screen (James, 30 Nov 2026). Wider screens, and pages without scripts, show every step's text.
  const how = document.querySelector('[data-how-it-works]');
  const phone = window.matchMedia?.('(max-width: 40rem)');
  const chevron = '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="m6 9 6 6 6-6"/></svg>';
  function arrangeHowItWorks() {
    if (!how || !phone) return;
    how.querySelectorAll('.questionnaire-how__step').forEach((step) => {
      const heading = step.querySelector('h3');
      const text = step.querySelector('p[id]');
      if (!heading || !text) return;
      let toggle = heading.querySelector('.questionnaire-how__toggle');
      if (phone.matches && !toggle) {
        toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'questionnaire-how__toggle';
        toggle.setAttribute('aria-controls', text.id);
        toggle.setAttribute('aria-expanded', 'false');
        const title = document.createElement('span');
        title.textContent = heading.textContent;
        toggle.append(title);
        toggle.insertAdjacentHTML('beforeend', chevron);
        heading.replaceChildren(toggle);
        text.hidden = true;
        listen(toggle, 'click', () => {
          const open = toggle.getAttribute('aria-expanded') !== 'true';
          toggle.setAttribute('aria-expanded', String(open));
          text.hidden = !open;
        });
      } else if (!phone.matches && toggle) {
        heading.textContent = toggle.textContent;
        text.hidden = false;
      }
    });
  }
  arrangeHowItWorks();
  listen(phone, 'change', arrangeHowItWorks);

  // The Terms and Conditions and the Privacy Policy, each read in a dialog (Dr Czech, 26 Nov 2026), opened by their
  // names in the acceptance and, for the Privacy Policy, under the heading (1 Dec 2026). The chosen practice's own.
  // Inside the practice's WordPress page the frame is as tall as the form, so a centred dialog could open out of sight:
  // it opens by the words that opened it instead, and the page scrolls to it (static/js/questionnaire_embed.js).
  function consentDialog(kind) {
    const shown = documents.find(section => !section.hidden) || document;
    return shown.querySelector(`dialog[data-consent-dialog="${kind}"]`);
  }
  document.querySelectorAll('[data-consent-kind]').forEach((button) => {
    listen(button, 'click', (event) => {
      const dialog = consentDialog(button.dataset.consentKind);
      if (!dialog || typeof dialog.showModal !== 'function') return;
      event.preventDefault(); // inside the acceptance's label: open the document, leave the tick as it is
      if (embedded) {
        const top = Math.max(12, Math.round(button.getBoundingClientRect().top + window.pageYOffset) - 160);
        dialog.style.marginTop = `${top}px`;
        document.dispatchEvent(new CustomEvent('questionnaire:scroll-to', { detail: top }));
      }
      dialog.opener = button;
      dialog.showModal();
    });
  });
  form.querySelectorAll('dialog[data-consent-dialog]').forEach((dialog) => {
    listen(dialog, 'click', (event) => {
      // The close button, or a click on the shade around the dialog.
      if (event.target.closest('[data-consent-close]') || event.target === dialog) dialog.close();
    });
    listen(dialog, 'close', () => dialog.opener?.focus());
  });
})();

});
