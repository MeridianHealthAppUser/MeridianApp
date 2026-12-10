// Legacy Patients (templates/portal/legacy_patients.html): ticking patients for Send Invites to Selected. Registered
// with the page loader (static/js/page_navigation.js), as the page's content arrives after its scripts.
(window.MeridianPages?.register || ((_name, initialize) => initialize(null)))('legacy-patients', (lifecycle) => {
  const listen = lifecycle ? lifecycle.on : (target, ...args) => target?.addEventListener(...args);
  const bar = document.querySelector('[data-legacy-bulk]');
  if (!bar) return;
  const button = bar.querySelector('[data-legacy-bulk-button]');
  const label = bar.querySelector('[data-legacy-selected]');
  const submit = document.querySelector('[data-legacy-bulk-submit]');
  const all = document.querySelector('[data-legacy-tick-all]');
  const boxes = () => [...document.querySelectorAll('[data-legacy-tick]')];
  const update = () => {
    const ticked = boxes().filter(box => box.checked).length;
    label.textContent = ticked ? `${ticked} ticked` : 'None ticked';
    button.disabled = ticked === 0;
    if (submit) submit.textContent = ticked === 1 ? 'Send 1 Invite' : `Send ${ticked} Invites`;
    if (all) {
      all.checked = ticked > 0 && ticked === boxes().length;
      all.indeterminate = ticked > 0 && ticked < boxes().length;
    }
  };
  listen(document, 'change', (event) => {
    if (event.target.matches('[data-legacy-tick-all]')) boxes().forEach((box) => { box.checked = event.target.checked; });
    if (event.target.matches('[data-legacy-tick], [data-legacy-tick-all]')) update();
  });
  if (all && !boxes().length) all.disabled = true;
  update();
});
