// Use each date's local midnight, even when the clocks change during the search.
(() => {
  'use strict';
  const form = document.querySelector('.history-search');
  form.addEventListener('submit', () => {
    for (const [field, zone] of [['since', 'start_zone'], ['through', 'end_zone']]) {
      const value = form.elements[field].value;
      const midnight = new Date(value + 'T00:00:00');
      if (field === 'through') midnight.setDate(midnight.getDate() + 1);
      form.elements[zone].value = value ? midnight.getTimezoneOffset() : '';
    }
  });
})();
