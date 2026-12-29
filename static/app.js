(() => {
  // Display-only dashboard: no clickable UI, no scrolling.
  const state = {
    today: null,
    monthData: null,
    status: null,
  };

  const els = {
    monthLabel: document.getElementById('monthLabel'),
    calendarGrid: document.getElementById('calendarGrid'),
    agendaTitle: document.getElementById('agendaTitle'),
    agendaSub: document.getElementById('agendaSub'),
    agendaList: document.getElementById('agendaList'),
    legend: document.getElementById('legend'),
    statusLine: document.getElementById('statusLine'),
  };

  function pad(n) { return String(n).padStart(2, '0'); }

  function parseYmd(s) {
    const [y, m, d] = s.split('-').map(Number);
    return new Date(y, m - 1, d);
  }

  function monthName(year, month1) {
    const d = new Date(year, month1 - 1, 1);
    return d.toLocaleString(undefined, { month: 'long', year: 'numeric' });
  }

  function nthWeekdayOfMonth(year, monthIndex, weekday, n) {
    // monthIndex 0-based (0=Jan), weekday 0=Sun..6=Sat
    const first = new Date(year, monthIndex, 1);
    const offset = (weekday - first.getDay() + 7) % 7;
    return 1 + offset + (n - 1) * 7;
  }

  function easterSunday(year) {
    // Anonymous Gregorian algorithm
    const a = year % 19;
    const b = Math.floor(year / 100);
    const c = year % 100;
    const d = Math.floor(b / 4);
    const e = b % 4;
    const f = Math.floor((b + 8) / 25);
    const g = Math.floor((b - f + 1) / 3);
    const h = (19 * a + b - d - g + 15) % 30;
    const i = Math.floor(c / 4);
    const k = c % 4;
    const l = (32 + 2 * e + 2 * i - h - k) % 7;
    const mth = Math.floor((a + 11 * h + 22 * l) / 451);
    const month = Math.floor((h + l - 7 * mth + 114) / 31);
    const day = ((h + l - 7 * mth + 114) % 31) + 1;
    return { month, day };
  }

  function getHoliday(dateStr) {
    const [y, m, d] = dateStr.split('-').map(Number);
    const fixed = {
      '1-1':   { name: "New Year",     icon: '★', cls: 'h-newyear' },
      '2-14':  { name: "Valentine's",  icon: '♥', cls: 'h-valentine' },
      '3-17':  { name: "St Pat's",     icon: '☘', cls: 'h-stpat' },
      '7-4':   { name: "July 4th",     icon: '★', cls: 'h-july4' },
      '10-31': { name: "Halloween",    icon: '☾', cls: 'h-halloween' },
      '11-11': { name: "Veterans",     icon: '★', cls: 'h-veterans' },
      '12-24': { name: "Xmas Eve",     icon: '✦', cls: 'h-xmas' },
      '12-25': { name: "Christmas",    icon: '✦', cls: 'h-xmas' },
      '12-31': { name: "NYE",          icon: '★', cls: 'h-newyear' },
    };
    const key = m + '-' + d;
    if (fixed[key]) return fixed[key];

    // US Thanksgiving: 4th Thursday of November
    if (m === 11) {
      const tg = nthWeekdayOfMonth(y, 10, 4, 4);
      if (d === tg) return { name: 'Thanks', icon: '❧', cls: 'h-thanks' };
    }
    // Easter Sunday
    const e = easterSunday(y);
    if (m === e.month && d === e.day) return { name: 'Easter', icon: '✿', cls: 'h-easter' };
    // Mother's Day (US): 2nd Sunday in May
    if (m === 5) {
      const md = nthWeekdayOfMonth(y, 4, 0, 2);
      if (d === md) return { name: "Mom's Day", icon: '❀', cls: 'h-mothers' };
    }
    return null;
  }

  function formatDayLong(dateStr) {
    const d = parseYmd(dateStr);
    return d.toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' });
  }

  function formatTime(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  }

  function formatTimeRange(ev) {
    if (ev.all_day) return 'All day';
    const s = formatTime(ev.start);
    const e = formatTime(ev.end);
    if (!s) return '';
    if (!e || s === e) return s;
    return `${s}–${e}`;
  }

  // Compact start time for month cells (less wrapping, so event names stay larger)
  function formatCompactTime(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    let h = d.getHours();
    const m = d.getMinutes();
    const suffix = h >= 12 ? 'p' : 'a';
    h = h % 12 || 12;
    return m ? `${h}:${String(m).padStart(2, '0')}${suffix}` : `${h}${suffix}`;
  }

  function escapeHtml(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function hexToRgbTriplet(hex) {
    const m = String(hex || '').trim().match(/^#?([0-9a-f]{6})$/i);
    if (!m) return '74, 120, 184';
    const n = parseInt(m[1], 16);
    return `${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}`;
  }

  function applyMode(dark) {
    document.body.dataset.mode = dark ? 'dark' : 'light';
  }

  // OLED burn-in mitigation: shift the whole display by whole pixels every few minutes.
  let oledShiftMinutes = null;
  let oledShiftTimer = null;
  function setupOledShift(minutes) {
    const mins = Number(minutes) || 0;
    if (mins === oledShiftMinutes) return;
    oledShiftMinutes = mins;
    if (oledShiftTimer) {
      clearInterval(oledShiftTimer);
      oledShiftTimer = null;
    }
    const appEl = document.getElementById('app');
    if (mins < 1 || !appEl) {
      if (appEl) appEl.style.transform = '';
      return;
    }
    const offsets = [[0, 0], [2, 0], [2, 2], [0, 2]];
    let step = 0;
    const apply = () => {
      const [x, y] = offsets[step % offsets.length];
      appEl.style.transform = `translate(${x}px, ${y}px)`;
      step += 1;
    };
    apply();
    oledShiftTimer = setInterval(apply, mins * 60 * 1000);
  }

  async function api(path) {
    const res = await fetch(path, { headers: { 'Accept': 'application/json' }, cache: 'no-store' });
    const text = await res.text();
    let data;
    try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
    if (!res.ok) throw new Error((data && data.error) ? data.error : `Request failed (${res.status})`);
    return data;
  }

  async function loadStatus() {
    try {
      const s = await api('/api/status');
      state.status = s;
      if (s.today) state.today = s.today;
      if (typeof s.dark === 'boolean') applyMode(s.dark);
      if (s.oled_shift_minutes !== undefined) setupOledShift(s.oled_shift_minutes);
      renderStatus();
    } catch (e) {
      els.statusLine.textContent = `Status unavailable`;
    }
  }

  function renderStatus() {
    const s = state.status;
    if (!s) return;
    const sources = (s.sources || []).filter(x => x.enabled);
    const errs = sources.filter(x => x.last_status === 'error');
    const syncing = sources.filter(x => x.last_status === 'syncing').length;
    if (errs.length) {
      const names = errs.map(x => x.name).join(', ');
      els.statusLine.textContent = `Sync issue: ${names}`;
      els.statusLine.style.color = '#a04040';
    } else if (syncing) {
      els.statusLine.textContent = 'Syncing…';
      els.statusLine.style.color = '';
    } else {
      els.statusLine.textContent = ''; // keep header clean
      els.statusLine.style.color = '';
    }
    renderLegend(sources);
  }

  function renderLegend(sources) {
    if (!sources.length) {
      els.legend.innerHTML = '';
      return;
    }
    // keep legend compact
    const max = 4;
    const shown = sources.slice(0, max);
    const more = sources.length - shown.length;
    let html = shown.map(s => {
      const dim = s.last_status === 'error' ? 'opacity:0.55;' : '';
      return `<span class="legend-item"><span class="legend-dot" style="background:${escapeHtml(s.color || '#6ea8ff')};${dim}"></span>${escapeHtml(s.name)}</span>`;
    }).join('');
    if (more > 0) html += `<span class="legend-item">+${more}</span>`;
    els.legend.innerHTML = html;
  }

  function getMonthToShow() {
    // Always show current month based on server/local-today value
    const base = state.today ? parseYmd(state.today) : new Date();
    return { year: base.getFullYear(), month: base.getMonth() + 1 };
  }

  function themeForMonth(month) {
    const map = {
      1: 'newyear',
      2: 'valentine',
      3: 'spring',
      4: 'spring',
      10: 'halloween',
      11: 'harvest',
      12: 'xmas',
    };
    return map[month] || 'default';
  }

  function applyTheme(month) {
    const theme = themeForMonth(month);
    document.body.dataset.theme = theme;
  }

  async function loadMonth() {
    const { year, month } = getMonthToShow();
    const data = await api(`/api/month?year=${year}&month=${month}`);
    // Collapse identical events published by both calendars so no day shows duplicates.
    for (const k of Object.keys(data.days || {})) data.days[k] = dedupeEvents(data.days[k]);
    data.today_events = dedupeEvents(data.today_events);
    state.monthData = data;
    if (data.today) state.today = data.today;
    if (data.sources) {
      state.status = { ...(state.status || {}), sources: data.sources, today: data.today, display_timezone: data.display_timezone };
      renderStatus();
    }
    if (typeof data.dark === 'boolean') applyMode(data.dark);
    applyTheme(data.month);
    renderMonth();
    renderAgenda(data.today_events || [], data.today);
  }

  function dedupeEvents(events) {
    const seen = new Set();
    return (events || []).filter(ev => {
      const key = [
        String(ev.title || '').trim().toLowerCase(),
        ev.start, ev.end, ev.all_day ? '1' : '0',
      ].join('|');
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }

  function renderMonth() {
    const data = state.monthData;
    if (!data) return;
    els.monthLabel.textContent = monthName(data.year, data.month);

    const days = data.days || {};
    let keys = Object.keys(days).sort();
    const today = data.today;
    const monthStart = data.month_start;
    const monthEnd = data.month_end_exclusive;

    // Drop a trailing week that is entirely outside the month (5-row months get taller cells).
    if (keys.length === 42 && keys.slice(35).every(k => k < monthStart || k >= monthEnd)) {
      keys = keys.slice(0, 35);
    }
    const rowCount = Math.ceil(keys.length / 7);

    // Give the agenda more room only on unusually busy days; otherwise maximize the month grid.
    const todayCount = (data.today_events || []).length;
    document.querySelector('.app').style.gridTemplateRows = todayCount > 5
      ? 'auto minmax(0, 2.1fr) minmax(0, 1.05fr)'
      : 'auto minmax(0, 2.7fr) minmax(0, 0.62fr)';

    // Show EVERY event for each day, with time and full name (never "+N more").
    let html = '';
    for (const dayKey of keys) {
      const d = parseYmd(dayKey);
      const inMonth = dayKey >= monthStart && dayKey < monthEnd;
      const isToday = dayKey === today;
      const events = days[dayKey] || [];

      const chips = events.map(ev => {
        const color = ev.color || '#4a78b8';
        const when = ev.all_day ? 'All day' : formatCompactTime(ev.start);
        const cat = ev.category_color ? `--cat-color:${escapeHtml(ev.category_color)};` : '';
        return `
          <div class="event-chip" style="${cat}--chip-color:${escapeHtml(color)};--chip-rgb:${hexToRgbTriplet(color)};">
            <span class="event-chip-time">${escapeHtml(when)}</span><span class="event-chip-title">${escapeHtml(ev.title)}</span>
          </div>`;
      }).join('');

      const holiday = getHoliday(dayKey);
      const wm = holiday
        ? ` data-wm="${escapeHtml(holiday.name.toUpperCase())}" style="--wm-size:${Math.max(1.6, Math.min(3.0, 22 / Math.max(3, holiday.name.length))).toFixed(2)}"`
        : '';

      html += `
        <div class="day-cell ${inMonth ? '' : 'outside'} ${isToday ? 'today' : ''} ${holiday ? `holiday ${holiday.cls}` : ''}"${wm}>
          <div class="day-cell-top">
            <span class="day-num">${d.getDate()}</span>
          </div>
          <div class="day-events">
            <div class="day-events-inner">${chips}</div>
          </div>
        </div>`;
    }

    els.calendarGrid.innerHTML = html;
    balanceGridRows(rowCount);
    fitGridText();
  }

  // Size each week row from the actual height its events need, so busy rows are taller.
  function balanceGridRows(rowCount) {
    const grid = els.calendarGrid;
    const cells = Array.from(grid.querySelectorAll('.day-cell'));
    const weights = [];
    for (let r = 0; r < rowCount; r += 1) {
      let maxNeed = 0;
      for (const cell of cells.slice(r * 7, r * 7 + 7)) {
        const cs = getComputedStyle(cell);
        const top = cell.querySelector('.day-cell-top');
        const inner = cell.querySelector('.day-events-inner');
        if (!top || !inner) continue;
        const need = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom)
          + top.offsetHeight + parseFloat(cs.rowGap) + inner.offsetHeight;
        if (need > maxNeed) maxNeed = need;
      }
      weights.push(Math.max(maxNeed, 20));
    }
    const total = weights.reduce((a, b) => a + b, 0);
    grid.style.gridTemplateRows = weights.map(w => `${(w * 100 / total).toFixed(2)}fr`).join(' ');
  }

  // Keep event text readable: compress spacing first, then shrink only modestly (never tiny).
  function fitGridText() {
    const minFont = Math.max(10, Math.min(window.innerWidth / 120, window.innerHeight / 90) * 1.05);
    els.calendarGrid.querySelectorAll('.day-cell').forEach(cell => {
      const box = cell.querySelector('.day-events');
      const inner = cell.querySelector('.day-events-inner');
      const chip = inner && inner.querySelector('.event-chip');
      const title = inner && inner.querySelector('.event-chip-title');
      if (!box || !inner || !chip || !title) return;

      const baseFont = Math.max(minFont, parseFloat(getComputedStyle(title).fontSize) || 12);
      const basePad = parseFloat(getComputedStyle(chip).paddingTop) || 1;
      const baseGap = parseFloat(getComputedStyle(inner).rowGap) || 0;
      const fits = () => inner.scrollHeight <= box.clientHeight + 1;

      const steps = [
        { f: 1.0, p: 1.0, g: 1.0 },
        { f: 1.0, p: 0.6, g: 0.5 },
        { f: 1.0, p: 0.25, g: 0.1 },
        { f: 1.0, p: 0.0, g: 0.0 },
        { f: 0.92, p: 0.0, g: 0.0 },
        { f: 0.84, p: 0.0, g: 0.0 },
      ];
      for (const s of steps) {
        box.style.setProperty('--chip-font', Math.max(minFont, baseFont * s.f) + 'px');
        box.style.setProperty('--chip-pad', (basePad * s.p) + 'px');
        box.style.setProperty('--chip-gap', (baseGap * s.g) + 'px');
        if (fits()) return;
      }
      // Even on extreme days, keep a readable size and only gently scale down.
      const scale = Math.max(0.82, box.clientHeight / inner.offsetHeight);
      inner.style.transform = `scale(${scale})`;
      inner.style.width = (100 / scale) + '%';
    });
  }

  function agendaItemHtml(ev) {
    const color = ev.color || '#4a78b8';
    const time = formatTimeRange(ev);
    const meta = ev.location ? `<div class="agenda-meta">${escapeHtml(ev.location)}</div>` : '';
    const allDayClass = ev.all_day ? 'all-day' : '';
    const cat = ev.category_color ? `--cat-color:${escapeHtml(ev.category_color)};` : '';
    return `
      <div class="agenda-item" style="${cat}--chip-color:${escapeHtml(color)};--chip-rgb:${hexToRgbTriplet(color)};">
        <div class="agenda-time"><span class="${allDayClass}">${escapeHtml(time)}</span></div>
        <div class="agenda-main">
          <div class="agenda-name">
            <span class="agenda-name-text">${escapeHtml(ev.title)}</span>
          </div>
          ${meta}
        </div>
      </div>`;
  }

  function renderAgenda(events, today) {
    const holiday = today ? getHoliday(today) : null;
    const base = today ? formatDayLong(today) : '';
    els.agendaTitle.textContent = today ? 'Today' : 'Events';
    els.agendaSub.textContent = holiday ? `${base}  •  ${holiday.name}` : base;

    const list = els.agendaList;
    const inner = list.querySelector('.agenda-list-inner');
    list.classList.remove('compact');
    list.style.removeProperty('--ag-font');
    list.style.removeProperty('--ag-gap');
    list.style.removeProperty('--ag-pad');
    list.style.removeProperty('--ag-cols');
    inner.style.transform = '';
    inner.style.width = '';

    if (!events.length) {
      inner.innerHTML = `<div class="empty">No events today</div>`;
      return;
    }

    // Show ALL of today's events with full names, using columns/compression to fit without scrolling.
    inner.innerHTML = events.map(agendaItemHtml).join('');
    fitAgenda(events.length);
  }

  function fitAgenda(count) {
    const list = els.agendaList;
    const inner = list.querySelector('.agenda-list-inner');
    const fits = () => inner.scrollHeight <= list.clientHeight + 1;

    const width = list.clientWidth;
    const maxCols = Math.max(1, Math.min(4, Math.floor(width / 260)));
    let cols = Math.min(maxCols, count <= 3 ? 1 : (count <= 6 ? 2 : 3));
    cols = Math.max(1, cols);
    list.style.setProperty('--ag-cols', String(cols));
    if (fits()) return;

    // Progressively compress spacing and typography (names stay fully visible).
    const densities = [
      { gap: 0.7, pad: 0.7, font: 0.92 },
      { gap: 0.4, pad: 0.4, font: 0.85 },
      { gap: 0.2, pad: 0.15, font: 0.78 },
      { gap: 0, pad: 0, font: 0.72 },
    ];
    const u = Math.min(window.innerWidth / 120, window.innerHeight / 90);
    for (const d of densities) {
      list.style.setProperty('--ag-gap', (u * 0.4 * d.gap) + 'px');
      list.style.setProperty('--ag-pad', (u * 0.6 * d.pad) + 'px');
      list.style.setProperty('--ag-font', String(d.font));
      if (fits()) return;
    }

    // Hide locations before reducing columns or scaling.
    list.classList.add('compact');
    if (fits()) return;

    for (let c = cols + 1; c <= maxCols; c += 1) {
      list.style.setProperty('--ag-cols', String(c));
      if (fits()) return;
    }

    // Final fallback: proportional scale; every event stays visible, nothing is omitted.
    const scale = Math.max(0.5, list.clientHeight / inner.offsetHeight);
    inner.style.transform = `scale(${scale})`;
    inner.style.width = (100 / scale) + '%';
  }

  async function refresh() {
    try {
      await loadStatus();
      await loadMonth();
    } catch (e) {
      // keep last render visible; just show status
      els.statusLine.textContent = 'Offline / unable to refresh';
    }
  }

  async function init() {
    await refresh();

    // Periodic refresh (local API is cheap; sync runs server-side)
    setInterval(refresh, 60 * 1000);

    // Re-render on resize so agenda row limit matches the square layout
    let resizeTimer = null;
    window.addEventListener('resize', () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (state.monthData) {
          renderMonth();
          renderAgenda(state.monthData.today_events || [], state.monthData.today);
        }
      }, 100);
    });
  }

  init();
})();
