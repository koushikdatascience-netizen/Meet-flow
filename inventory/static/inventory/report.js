(() => {
  let controller;
  const loading = document.getElementById('report-loading');
  const errorMessage = document.getElementById('report-load-error');
  const closePickers = (except) => {
    document.querySelectorAll('#stock-report .report-picker[open]').forEach(picker => {
      if (picker !== except) picker.open = false;
    });
  };

  // Native details controls retain keyboard behavior; only one menu opens at once.
  document.addEventListener('click', event => {
    const picker = event.target.closest('#stock-report .report-picker');
    closePickers(picker);
  });
  document.addEventListener('focusin', event => {
    closePickers(event.target.closest('#stock-report .report-picker'));
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const picker = event.target.closest('#stock-report .report-picker[open]');
    closePickers();
    if (picker) {
      event.preventDefault();
      picker.querySelector('summary').focus();
    }
  });

  document.addEventListener('change', async event => {
    const form = event.target.closest('#stock-report .filters');
    if (!form) return;
    const input = event.target;
    const picker = input.closest('.report-picker');
    const focusId = picker ? picker.id : null;
    const focusName = input.name;
    if (input.dataset.all) {
      form.querySelectorAll(`input[name="${input.dataset.all}"]`).forEach(option => option.checked = false);
      input.checked = true;
    } else if (input.type === 'checkbox') {
      form.querySelector(`[data-all="${input.name}"]`).checked = !form.querySelector(`input[name="${input.name}"]:checked`);
    }
    // Close on selection and keep the chosen values when the report is replaced.
    closePickers();
    if (picker) picker.querySelector('summary').focus();
    if (!form.reportValidity()) return;
    if (controller) controller.abort();
    const current = controller = new AbortController();
    const url = new URL(form.action || location.href);
    url.search = new URLSearchParams(new FormData(form)).toString();
    loading.hidden = false;
    document.getElementById('stock-report').setAttribute('aria-busy', 'true');
    errorMessage.hidden = true;
    try {
      const response = await fetch(url, {signal: current.signal});
      if (!response.ok) throw new Error('Report request failed');
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const report = doc.getElementById('stock-report');
      if (!report) throw new Error('Report missing');
      if (controller !== current) return;
      const restoreFocus = document.activeElement === (picker ? picker.querySelector('summary') : input);
      document.getElementById('stock-report').replaceWith(report);
      if (restoreFocus) {
        const control = focusId ? document.getElementById(focusId).querySelector('summary') : report.querySelector(`[name="${focusName}"]`);
        if (control) control.focus({preventScroll: true});
      }
      history.replaceState(null, '', url);
    } catch (error) {
      if (error.name !== 'AbortError' && controller === current) errorMessage.hidden = false;
    } finally {
      if (controller === current) {
        loading.hidden = true;
        document.getElementById('stock-report').removeAttribute('aria-busy');
      }
    }
  });
})();
