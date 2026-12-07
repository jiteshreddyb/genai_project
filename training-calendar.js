/* Calendar dates are schedule-local dates, independent of the browser's timezone. */
(() => {
  const weekdays = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const monthName = new Intl.DateTimeFormat('en-GB', {month: 'long', year: 'numeric', timeZone: 'UTC'});
  const dayName = new Intl.DateTimeFormat('en-GB', {dateStyle: 'full', timeZone: 'UTC'});
  const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[char]);
  const dateKey = (month, day) => month + '-' + String(day).padStart(2, '0');
  const dateOf = key => new Date(key + 'T00:00:00Z');
  const monthsOf = year => Array.from({length: 12}, (_, index) => year + '-' + String(index + 1).padStart(2, '0'));
  const labelMonth = month => monthName.format(dateOf(dateKey(month, 1)));

  function monthDays(month) {
    const day = dateOf(dateKey(month, 1));
    const weeks = Array((day.getUTCDay() + 6) % 7).fill('');
    while (day.toISOString().slice(0, 7) === month) {
      weeks.push(day.toISOString().slice(0, 10));
      day.setUTCDate(day.getUTCDate() + 1);
    }
    while (weeks.length % 7) weeks.push('');
    return weeks;
  }

  class TrainingCalendar extends HTMLElement {
    byDay = new Map();
    months = [];
    selected = '';
    snapshot = '';
    overview = false;

    connectedCallback() {
      if (this.innerHTML) return;
      this.innerHTML = '<p class="calendar-empty" role="status">Loading calendar…</p>';
      this.addEventListener('click', event => this.select(event));
      this.addEventListener('change', event => {
        if (event.target.matches('[data-calendar-year]')) this.move(event.target.value + this.month.slice(4), '[data-calendar-year]');
      });
    }

    setSchedule({years, sessions, snapshot = ''}) {
      this.months = years.flatMap(monthsOf);
      this.snapshot = snapshot;
      this.byDay = new Map();
      for (const session of sessions) {
        const day = session.start.slice(0, 10);
        if (!this.byDay.has(day)) this.byDay.set(day, []);
        this.byDay.get(day).push(session);
      }
      if (!this.months.length) {
        this.selected = '';
      } else if (!this.months.includes(this.month)) {
        this.selected = this.months.includes(snapshot.slice(0, 7)) ? snapshot : dateKey(this.months[0], 1);
      }
      this.render();
    }

    get month() { return this.selected.slice(0, 7); }

    move(month, focus) {
      if (!this.months.includes(month)) return;
      this.selected = this.byDay.has(this.snapshot) && this.snapshot.startsWith(month) ?
        this.snapshot : monthDays(month).find(day => this.byDay.has(day)) ?? dateKey(month, 1);
      this.render(focus);
    }

    select(event) {
      const button = event.target.closest('button');
      if (!button || !this.contains(button)) return;
      if (button.dataset.calendarDay) {
        this.selected = button.dataset.calendarDay;
        this.render('[aria-pressed="true"][data-calendar-day]');
      } else if (button.dataset.calendarMonth) {
        this.overview = false;
        this.move(button.dataset.calendarMonth, '[aria-pressed="true"][data-calendar-day]');
      } else if (button.dataset.calendarStep) {
        const index = this.months.indexOf(this.month) + Number(button.dataset.calendarStep) * (this.overview ? 12 : 1);
        this.move(this.months[index], '[data-calendar-step="' + button.dataset.calendarStep + '"]');
      } else if (button.hasAttribute('data-calendar-toggle')) {
        this.overview = !this.overview;
        this.render('[data-calendar-toggle]');
      } else if (button.hasAttribute('data-calendar-plan')) {
        this.dispatchEvent(new CustomEvent('calendar-plan', {detail: this.selected}));
      }
    }

    render(focus) {
      if (!this.months.length) {
        this.innerHTML = '<p class="calendar-empty">No calendar years available.</p>';
        return;
      }
      const year = this.month.slice(0, 4);
      const index = this.months.indexOf(this.month);
      const step = this.overview ? 12 : 1;
      const options = [...new Set(this.months.map(month => month.slice(0, 4)))];
      this.innerHTML = `
        <div class="calendar-controls">
          <div class="calendar-navigation">
            <button type="button" class="outline-button" data-calendar-step="-1" aria-label="Previous ${this.overview ? 'year' : 'month'}" ${index < step ? 'disabled' : ''}>‹</button>
            <h3 class="calendar-title" aria-live="polite">${this.overview ? year : labelMonth(this.month)}</h3>
            <button type="button" class="outline-button" data-calendar-step="1" aria-label="Next ${this.overview ? 'year' : 'month'}" ${index + step >= this.months.length ? 'disabled' : ''}>›</button>
          </div>
          <div class="calendar-navigation">
            <select data-calendar-year aria-label="Calendar year">${options.map(value =>
              '<option' + (value === year ? ' selected' : '') + '>' + value + '</option>').join('')}</select>
            <button type="button" class="outline-button" data-calendar-toggle>${this.overview ? 'Month view' : 'Year overview'}</button>
          </div>
        </div>
        ${this.overview ? this.renderYear(year) : this.renderMonth() + this.renderAgenda()}
      `;
      if (focus) {
        const element = this.querySelector(focus);
        (element && !element.disabled ? element : this.querySelector('[data-calendar-year]'))?.focus({preventScroll: true});
      }
    }

    renderYear(year) {
      return '<p class="calendar-key">Highlighted dates have training sessions.</p><div class="calendar-year">' +
        monthsOf(year).map(month => {
          const days = monthDays(month);
          const total = days.reduce((count, day) => count + (this.byDay.get(day)?.length ?? 0), 0);
          return `<button type="button" class="calendar-mini" data-calendar-month="${month}">
            <strong>${labelMonth(month).split(' ')[0]}</strong><small>${total} ${total === 1 ? 'session' : 'sessions'}</small>
            <span class="calendar-mini-grid" aria-hidden="true">
              ${weekdays.map(day => '<b>' + day[0] + '</b>').join('')}
              ${days.map(day => '<span' + (this.byDay.has(day) ? ' class="has-sessions"' : '') + '>' + (day ? Number(day.slice(-2)) : '') + '</span>').join('')}
            </span></button>`;
        }).join('') + '</div>';
    }

    renderMonth() {
      const cells = monthDays(this.month).map(day => {
        if (!day) return '<td class="calendar-outside"></td>';
        const total = this.byDay.get(day)?.length ?? 0;
        const count = total + (total === 1 ? ' session' : ' sessions');
        const label = escape(dayName.format(dateOf(day)) + ', ' + count + (day === this.snapshot ? ', attendance snapshot' : ''));
        return `<td><button type="button" class="calendar-day" data-calendar-day="${day}"
          aria-label="${label}" aria-pressed="${day === this.selected}"><span>${Number(day.slice(-2))}</span>
          ${total ? '<span class="calendar-count" aria-hidden="true">' + total + '<span class="calendar-count-label"> ' + (total === 1 ? 'session' : 'sessions') + '</span></span>' : ''}
          </button></td>`;
      });
      const weeks = [];
      for (let i = 0; i < cells.length; i += 7) weeks.push('<tr>' + cells.slice(i, i + 7).join('') + '</tr>');
      return `<table class="calendar-month" aria-label="${labelMonth(this.month)}">
        <thead><tr>${weekdays.map(day => '<th scope="col">' + day + '</th>').join('')}</tr></thead>
        <tbody>${weeks.join('')}</tbody></table>`;
    }

    renderAgenda() {
      const sessions = this.byDay.get(this.selected) ?? [];
      const items = sessions.map(session => {
        const time = session.start.slice(11, 16) + (session.end ? '–' + session.end.slice(11, 16) : '');
        const meta = [
          session.trainer,
          session.seats_left == null ? (session.capacity ? 'Capacity ' + session.capacity : '') :
            session.seats_left + ' of ' + session.capacity + ' seats open',
          session.status,
          session.disruption?.replaceAll('_', ' '),
          session.disruption_known_at ? 'Reported ' + session.disruption_known_at : '',
          'roster' in session ? session.roster || 'No drivers assigned' : '',
        ].filter(Boolean);
        return `<li><time datetime="${escape(session.start.replace(' ', 'T'))}">${escape(time)}</time>
          <div><strong>${escape(session.title)}</strong>${meta.length ? '<small>' + escape(meta.join(' · ')) + '</small>' : ''}</div></li>`;
      });
      const plan = this.hasAttribute('planning') && this.snapshot && this.selected >= this.snapshot;
      return `<div class="calendar-agenda">
        <div class="calendar-controls"><h3>${dayName.format(dateOf(this.selected))}</h3>
          ${plan ? '<button type="button" class="outline-button" data-calendar-plan>Review in planner</button>' : ''}</div>
        ${items.length ? '<ul>' + items.join('') + '</ul>' : '<p class="calendar-empty">No sessions scheduled.</p>'}
      </div>`;
    }
  }

  customElements.define('training-calendar', TrainingCalendar);
})();
