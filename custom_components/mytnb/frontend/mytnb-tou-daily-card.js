/**
 * myTNB Time-of-Use (ToU) Peak vs Non-Peak Daily Usage Card
 * Zero-dependency Shadow DOM Web Component for Home Assistant.
 *
 * Usage:
 *   type: custom:mytnb-tou-daily-card
 *   entity_prefix: sensor.mytnb_home   # optional; auto-detects if omitted
 *   title: Daily ToU Peak vs Non-Peak Usage
 *   days: 14
 *   mode: grouped   # grouped | stacked
 *   metric: kwh     # kwh | rm
 *
 * Adapted from sumanwhite666/homeassistant-MyTNB (MIT licence).
 */

// Text from TNB and from account names goes into innerHTML; escape it.
const mytnbEsc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

class MyTNBTouDailyCard extends HTMLElement {
  // Prefills the card picker with the first account found.
  static getStubConfig(hass) {
    const match = Object.keys(hass?.states || {}).find(
      (id) => id.startsWith("sensor.mytnb_") && id.endsWith("_latest_daily_usage")
    );
    return match ? { entity_prefix: match.slice(0, -"_latest_daily_usage".length) } : {};
  }

  constructor() {
    super();
    this._mode = "grouped";
    this._metric = "kwh";
  }

  setConfig(config) {
    this._config = {
      days: 14,
      title: "ToU Peak vs Non-Peak Daily Usage",
      mode: "grouped",
      metric: "kwh",
      ...(config || {}),
    };
    this._mode = this._config.mode === "stacked" ? "stacked" : "grouped";
    this._metric = this._config.metric === "rm" ? "rm" : "kwh";
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
    }
  }

  getCardSize() {
    return 6;
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _resolvePrefix() {
    if (this._config?.entity_prefix) {
      const explicit = `${this._config.entity_prefix}_latest_daily_usage`;
      if (this._hass?.states?.[explicit]) {
        return this._config.entity_prefix;
      }
    }
    const states = this._hass?.states || {};
    const match = Object.keys(states).find(
      (id) => id.startsWith("sensor.mytnb_") && id.endsWith("_latest_daily_usage")
    );
    if (match) {
      return match.slice(0, -"_latest_daily_usage".length);
    }
    return this._config?.entity_prefix || "";
  }

  _s(prefix, suffix) {
    if (!prefix) return null;
    return this._hass?.states?.[`${prefix}_${suffix}`] || null;
  }

  _renderChart(days) {
    if (!days || !days.length) {
      return `<div class="empty">No daily ToU smart meter readings available yet. Sign in to Tenaga Nasional (myTNB) to populate daily Peak and Non-Peak data.</div>`;
    }

    const slice = days.slice(-Math.max(1, Number(this._config.days || 14)));
    const isRm = this._metric === "rm";
    const unit = isRm ? "RM" : "kWh";

    const W = 680;
    const H = 230;
    const padL = 42;
    const padR = 14;
    const padT = 18;
    const padB = 30;
    const pw = W - padL - padR;
    const ph = H - padT - padB;

    const getPk = (d) => Number(isRm ? d.peak_rm || 0 : d.peak_kwh || 0);
    const getOff = (d) => Number(isRm ? d.offpeak_rm || 0 : d.offpeak_kwh || 0);

    const maxVal =
      Math.max(
        1,
        ...slice.map((d) =>
          this._mode === "stacked" ? getPk(d) + getOff(d) : Math.max(getPk(d), getOff(d))
        )
      ) * 1.15;

    let grid = "";
    for (let i = 0; i <= 4; i++) {
      const f = i / 4;
      const y = padT + ph - f * ph;
      const val = maxVal * f;
      const lbl = isRm ? val.toFixed(1) : val.toFixed(0);
      grid += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(148,163,184,0.18)" stroke-dasharray="2,3"/>`;
      grid += `<text x="${padL - 6}" y="${y + 3}" text-anchor="end" fill="#94a3b8" font-size="9.5">${lbl}</text>`;
    }

    const slotW = pw / slice.length;
    let bars = "";

    slice.forEach((d, idx) => {
      const pk = getPk(d);
      const off = getOff(d);
      const tot = pk + off;
      const pkPct = tot > 0 ? (pk / tot) * 100 : 0;
      const tip = `${mytnbEsc(d.date)} (${mytnbEsc(d.weekday || "")})&#10;Peak: ${isRm ? "RM " + pk.toFixed(2) : pk.toFixed(2) + " kWh"} (${pkPct.toFixed(1)}%)&#10;Non-Peak: ${isRm ? "RM " + off.toFixed(2) : off.toFixed(2) + " kWh"} (${(100 - pkPct).toFixed(1)}%)&#10;Total: ${isRm ? "RM " + tot.toFixed(2) : tot.toFixed(2) + " kWh"}`;

      const slotX = padL + idx * slotW;
      const xc = slotX + slotW / 2;

      bars += `<g><title>${tip}</title>`;
      if (this._mode === "stacked") {
        const barW = Math.max(5, slotW - 5);
        const x = slotX + (slotW - barW) / 2;
        const offH = (off / maxVal) * ph;
        const pkH = (pk / maxVal) * ph;
        const yOff = padT + ph - offH;
        const yPk = yOff - pkH;
        if (offH > 0) {
          bars += `<rect x="${x}" y="${yOff}" width="${barW}" height="${offH}" rx="2" fill="#38bdf8"/>`;
        }
        if (pkH > 0) {
          bars += `<rect x="${x}" y="${yPk}" width="${barW}" height="${pkH}" rx="2" fill="#f59e0b"/>`;
        }
      } else {
        const innerPad = Math.max(2, slotW * 0.14);
        const gap = Math.max(1.5, slotW * 0.06);
        const barW = Math.max(3, (slotW - innerPad * 2 - gap) / 2);
        const xPk = slotX + innerPad;
        const xOff = xPk + barW + gap;
        const pkH = (pk / maxVal) * ph;
        const offH = (off / maxVal) * ph;
        const yPk = padT + ph - pkH;
        const yOff = padT + ph - offH;
        if (pkH > 0) {
          bars += `<rect x="${xPk}" y="${yPk}" width="${barW}" height="${pkH}" rx="2" fill="#f59e0b"/>`;
        }
        if (offH > 0) {
          bars += `<rect x="${xOff}" y="${yOff}" width="${barW}" height="${offH}" rx="2" fill="#38bdf8"/>`;
        }
      }

      if (idx % Math.max(1, Math.ceil(slice.length / 7)) === 0 || idx === slice.length - 1) {
        bars += `<text x="${xc}" y="${H - 8}" text-anchor="middle" fill="#94a3b8" font-size="9.5">${String(d.date || "").slice(5)}</text>`;
      }
      bars += `</g>`;
    });

    return `
      <svg viewBox="0 0 ${W} ${H}" class="chart-svg">
        <text x="${padL}" y="12" fill="#64748b" font-size="9">${unit}</text>
        ${grid}${bars}
      </svg>
    `;
  }

  _render() {
    if (!this._hass || !this._config || !this.shadowRoot) return;

    const prefix = this._resolvePrefix();
    const latestDaily = this._s(prefix, "latest_daily_usage");
    const recentDays = latestDaily?.attributes?.recent_days || [];
    const slice = recentDays.slice(-Math.max(1, Number(this._config.days || 14)));

    const sumPkKwh = slice.reduce((a, d) => a + Number(d.peak_kwh || 0), 0);
    const sumOffKwh = slice.reduce((a, d) => a + Number(d.offpeak_kwh || 0), 0);
    const sumPkRm = slice.reduce((a, d) => a + Number(d.peak_rm || 0), 0);
    const sumOffRm = slice.reduce((a, d) => a + Number(d.offpeak_rm || 0), 0);
    const totKwh = sumPkKwh + sumOffKwh;
    const pkPct = totKwh > 0 ? (sumPkKwh / totKwh) * 100 : 0;
    const offPct = totKwh > 0 ? 100 - pkPct : 0;
    const count = slice.length || 1;

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card {
          padding: 16px;
          background: var(--ha-card-background, #111827);
          color: var(--primary-text-color, #e2e8f0);
          border-radius: 14px;
        }
        .hdr { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
        .title { font-size: 1.08rem; font-weight: 700; color: #f8fafc; }
        .controls { display: flex; gap: 6px; flex-wrap: wrap; }
        .seg { display: inline-flex; background: rgba(15,23,42,0.7); border: 1px solid rgba(148,163,184,0.2); border-radius: 8px; overflow: hidden; }
        .seg button {
          background: transparent;
          color: #94a3b8;
          border: none;
          padding: 4px 9px;
          font-size: 0.74rem;
          cursor: pointer;
          font-weight: 600;
        }
        .seg button.active {
          background: rgba(56,189,248,0.22);
          color: #e0f2fe;
        }
        .summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; margin-bottom: 12px; }
        .box { background: rgba(30,41,59,0.65); border: 1px solid rgba(148,163,184,0.16); border-radius: 10px; padding: 9px 11px; }
        .box .lbl { font-size: 0.72rem; color: #94a3b8; }
        .box .val { font-size: 1.08rem; font-weight: 700; margin-top: 2px; }
        .box .sub { font-size: 0.72rem; color: #94a3b8; margin-top: 2px; }
        .legend-row { display: flex; justify-content: space-between; align-items: center; font-size: 0.76rem; color: #94a3b8; margin-bottom: 6px; flex-wrap: wrap; gap: 6px; }
        .legend { display: flex; gap: 12px; }
        .dot { display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 4px; }
        .chart-svg { width: 100%; height: auto; background: rgba(15,23,42,0.55); border-radius: 10px; border: 1px solid rgba(148,163,184,0.15); }
        .split-wrap { margin-top: 10px; }
        .split-lbl { display: flex; justify-content: space-between; font-size: 0.75rem; color: #cbd5e1; margin-bottom: 4px; }
        .split-bar { height: 9px; border-radius: 999px; overflow: hidden; display: flex; background: #1e293b; }
        .empty { padding: 20px; text-align: center; color: #94a3b8; font-size: 0.85rem; background: rgba(15,23,42,0.45); border-radius: 10px; }
      </style>
      <ha-card>
        <div class="hdr">
          <div class="title">${mytnbEsc(this._config.title)}</div>
          <div class="controls">
            <div class="seg">
              <button data-mode="grouped" class="${this._mode === "grouped" ? "active" : ""}">Side-by-Side</button>
              <button data-mode="stacked" class="${this._mode === "stacked" ? "active" : ""}">Stacked</button>
            </div>
            <div class="seg">
              <button data-metric="kwh" class="${this._metric === "kwh" ? "active" : ""}">kWh</button>
              <button data-metric="rm" class="${this._metric === "rm" ? "active" : ""}">RM</button>
            </div>
          </div>
        </div>

        <div class="summary">
          <div class="box">
            <div class="lbl">Peak (${slice.length}d Total)</div>
            <div class="val" style="color:#f59e0b">${sumPkKwh.toFixed(1)} kWh</div>
            <div class="sub">RM ${sumPkRm.toFixed(2)} | Avg ${(sumPkKwh / count).toFixed(1)} kWh/d</div>
          </div>
          <div class="box">
            <div class="lbl">Non-Peak (${slice.length}d Total)</div>
            <div class="val" style="color:#38bdf8">${sumOffKwh.toFixed(1)} kWh</div>
            <div class="sub">RM ${sumOffRm.toFixed(2)} | Avg ${(sumOffKwh / count).toFixed(1)} kWh/d</div>
          </div>
          <div class="box">
            <div class="lbl">Combined (${slice.length}d Total)</div>
            <div class="val" style="color:#22c55e">${totKwh.toFixed(1)} kWh</div>
            <div class="sub">RM ${(sumPkRm + sumOffRm).toFixed(2)} | Avg ${(totKwh / count).toFixed(1)} kWh/d</div>
          </div>
        </div>

        <div class="legend-row">
          <span>Daily ToU Breakdown (Last ${this._config.days} Days)</span>
          <span class="legend">
            <span><i class="dot" style="background:#f59e0b"></i>Peak</span>
            <span><i class="dot" style="background:#38bdf8"></i>Non-Peak (Off-Peak)</span>
          </span>
        </div>

        ${this._renderChart(recentDays)}

        <div class="split-wrap">
          <div class="split-lbl">
            <span style="color:#f59e0b">Peak ${pkPct.toFixed(1)}%</span>
            <span style="color:#38bdf8">Non-Peak ${offPct.toFixed(1)}%</span>
          </div>
          <div class="split-bar">
            <div style="width:${pkPct}%;background:#f59e0b"></div>
            <div style="width:${offPct}%;background:#38bdf8"></div>
          </div>
        </div>
      </ha-card>
    `;

    this.shadowRoot.querySelectorAll("button[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._mode = btn.dataset.mode;
        this._render();
      });
    });
    this.shadowRoot.querySelectorAll("button[data-metric]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._metric = btn.dataset.metric;
        this._render();
      });
    });
  }
}

// Loaded by the integration and possibly also by an old manual
// /local/ resource: define the card only once.
if (!customElements.get("mytnb-tou-daily-card")) {
  customElements.define("mytnb-tou-daily-card", MyTNBTouDailyCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "mytnb-tou-daily-card",
    name: "myTNB ToU Peak vs Non-Peak Daily Card",
    description: "Graphical daily comparison of Time-of-Use Peak vs Non-Peak (Off-Peak) energy usage and cost.",
  });
}
