/**
 * myTNB Energy Analytics Lovelace Card
 * Zero-dependency Shadow DOM Web Component for Home Assistant.
 *
 * Usage:
 *   type: custom:mytnb-energy-card
 *   entity_prefix: sensor.mytnb_home   # optional; auto-detects if omitted
 *   title: Home Energy Analytics
 *
 * Adapted from sumanwhite666/homeassistant-MyTNB (MIT licence).
 */

// Text from TNB and from account names goes into innerHTML; escape it.
const mytnbEsc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// The first MyTNB account's sensor prefix, e.g. sensor.mytnb_home.
const mytnbFindPrefix = (hass, suffix) => {
  const match = Object.keys(hass?.states || {}).find(
    (id) => id.startsWith("sensor.mytnb_") && id.endsWith(`_${suffix}`)
  );
  return match ? match.slice(0, -`_${suffix}`.length) : "";
};

class MyTNBEnergyCard extends HTMLElement {
  // Prefills the card picker with the first account found.
  static getStubConfig(hass) {
    const prefix = mytnbFindPrefix(hass, "latest_daily_usage");
    return prefix ? { entity_prefix: prefix } : {};
  }

  setConfig(config) {
    this._config = {
      days: 21,
      title: "",
      ...(config || {}),
    };
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
    }
  }

  getCardSize() {
    return 9;
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  // The configured prefix if its sensors exist, else the first account's.
  _resolvePrefix() {
    const prefix = this._config?.entity_prefix;
    if (prefix && this._hass?.states?.[`${prefix}_latest_daily_usage`]) return prefix;
    return mytnbFindPrefix(this._hass, "latest_daily_usage") || prefix || "";
  }

  _s(suffix) {
    if (!this._prefix) return null;
    return this._hass?.states?.[`${this._prefix}_${suffix}`] || null;
  }

  _num(suffix, fallback = "—", digits = 2) {
    const st = this._s(suffix);
    if (!st || st.state === "unknown" || st.state === "unavailable") return fallback;
    const n = Number(st.state);
    return Number.isFinite(n) ? n.toFixed(digits) : st.state;
  }

  _renderDailySvg(days) {
    if (!days || !days.length) {
      return `<div class="empty">No daily smart meter readings available yet.</div>`;
    }
    const slice = days.slice(-this._config.days);
    const W = 680;
    const H = 200;
    const padL = 36;
    const padR = 12;
    const padT = 16;
    const padB = 28;
    const pw = W - padL - padR;
    const ph = H - padT - padB;
    const maxVal = Math.max(1, ...slice.map((d) => Math.max(d.kwh || 0, d.ma7_kwh || 0))) * 1.15;
    const slotW = pw / slice.length;
    const barW = Math.max(4, slotW - 4);

    let grid = "";
    for (let i = 0; i <= 4; i++) {
      const f = i / 4;
      const y = padT + ph - f * ph;
      grid += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(148,163,184,0.18)" stroke-dasharray="2,3"/>`;
      grid += `<text x="${padL - 5}" y="${y + 3}" text-anchor="end" fill="#94a3b8" font-size="9">${(maxVal * f).toFixed(0)}</text>`;
    }

    let bars = "";
    const maPts = [];
    slice.forEach((d, idx) => {
      const x = padL + idx * slotW + (slotW - barW) / 2;
      const xc = x + barW / 2;
      const pk = Number(d.peak_kwh || 0);
      // Non-ToU days have no Peak/Off-Peak split: draw the total.
      const off = d.peak_kwh == null && d.offpeak_kwh == null ? Number(d.kwh || 0) : Number(d.offpeak_kwh || 0);
      const offH = (off / maxVal) * ph;
      const pkH = (pk / maxVal) * ph;
      const yOff = padT + ph - offH;
      const yPk = yOff - pkH;

      const tip = `${d.date} (${d.weekday}): ${Number(d.kwh || 0).toFixed(2)} kWh | Peak ${pk.toFixed(2)} | Off-Peak ${off.toFixed(2)} | RM ${Number(d.rm || 0).toFixed(2)}`;
      bars += `<g><title>${mytnbEsc(tip)}</title>`;
      if (offH > 0) {
        bars += `<rect x="${x}" y="${yOff}" width="${barW}" height="${offH}" rx="2" fill="#38bdf8"/>`;
      }
      if (pkH > 0) {
        bars += `<rect x="${x}" y="${yPk}" width="${barW}" height="${pkH}" rx="2" fill="#f59e0b"/>`;
      }
      if (d.is_spike) {
        bars += `<circle cx="${xc}" cy="${Math.max(8, yPk - 5)}" r="3.5" fill="#f87171"/>`;
      }
      bars += `</g>`;

      if (d.ma7_kwh !== null && d.ma7_kwh !== undefined) {
        const yMa = padT + ph - (Number(d.ma7_kwh) / maxVal) * ph;
        maPts.push(`${xc.toFixed(1)},${yMa.toFixed(1)}`);
      }
      if (idx % Math.max(1, Math.ceil(slice.length / 7)) === 0 || idx === slice.length - 1) {
        bars += `<text x="${xc}" y="${H - 8}" text-anchor="middle" fill="#94a3b8" font-size="9">${String(d.date || "").slice(5)}</text>`;
      }
    });

    const maLine =
      maPts.length >= 2
        ? `<polyline fill="none" stroke="#22c55e" stroke-width="2" points="${maPts.join(" ")}"/>`
        : "";

    return `
      <svg viewBox="0 0 ${W} ${H}" class="chart-svg">
        ${grid}${bars}${maLine}
      </svg>
    `;
  }

  _renderMonthlySvg(months) {
    if (!months || !months.length) return "";
    const W = 680;
    const H = 140;
    const padL = 36;
    const padR = 12;
    const padT = 14;
    const padB = 24;
    const pw = W - padL - padR;
    const ph = H - padT - padB;
    const maxVal = Math.max(1, ...months.map((m) => Number(m.kwh || 0))) * 1.15;
    const slotW = pw / months.length;
    const barW = Math.max(12, Math.min(48, slotW - 10));

    let bars = "";
    months.forEach((m, idx) => {
      const x = padL + idx * slotW + (slotW - barW) / 2;
      const xc = x + barW / 2;
      const pk = Number(m.peak_kwh || 0);
      const off = Number(m.offpeak_kwh || 0);
      const tot = Number(m.kwh || 0);
      const useOff = pk + off > 0 ? off : tot;
      const offH = (useOff / maxVal) * ph;
      const pkH = (pk / maxVal) * ph;
      const yOff = padT + ph - offH;
      const yPk = yOff - pkH;
      const tip = `${m.month}: ${tot.toFixed(1)} kWh | RM ${Number(m.rm || 0).toFixed(2)} (${Number(m.effective_rate_sen || 0).toFixed(1)} sen/kWh)`;
      bars += `<g><title>${mytnbEsc(tip)}</title>`;
      if (offH > 0) bars += `<rect x="${x}" y="${yOff}" width="${barW}" height="${offH}" rx="2" fill="#0ea5e9"/>`;
      if (pkH > 0) bars += `<rect x="${x}" y="${yPk}" width="${barW}" height="${pkH}" rx="2" fill="#f59e0b"/>`;
      bars += `<text x="${xc}" y="${Math.max(11, yPk - 4)}" text-anchor="middle" fill="#cbd5e1" font-size="9">${tot.toFixed(0)}</text>`;
      bars += `<text x="${xc}" y="${H - 6}" text-anchor="middle" fill="#94a3b8" font-size="9">${mytnbEsc(m.month)}</text>`;
      bars += `</g>`;
    });
    return `<svg viewBox="0 0 ${W} ${H}" class="chart-svg">${bars}</svg>`;
  }

  _render() {
    if (!this._hass || !this._config) return;
    this._prefix = this._resolvePrefix();
    if (!this._prefix) {
      this.shadowRoot.innerHTML = `
        <ha-card header="${mytnbEsc(this._config.title || "myTNB Energy")}">
          <div class="card-content">
            No MyTNB account sensors found. Set <code>entity_prefix</code> to an
            account's sensor prefix, e.g. <code>sensor.mytnb_home</code> for
            <code>sensor.mytnb_home_latest_daily_usage</code>.
          </div>
        </ha-card>`;
      return;
    }
    const curUsage = this._s("current_cycle_usage");
    const latestDaily = this._s("latest_daily_usage");
    const avgSensor = this._s("daily_average_usage");
    const peakShare = this._s("peak_load_share");
    const recBudget = this._s("recommended_energy_budget");
    const amtDue = this._s("amount_due");
    const dueDate = this._s("bill_due_date");
    const monthly = this._s("last_billed_month_usage");
    const spikes = this._s("consumption_spike_days");
    const status = this._s("account_status");

    const ca = curUsage?.attributes?.ca_number || "";
    const accName = curUsage?.attributes?.account_name || "myTNB";
    const title = this._config.title || `myTNB ${accName} (${ca})`;
    const rateCat = curUsage?.attributes?.rate_category || status?.attributes?.rate_category || "";
    const meterCode = curUsage?.attributes?.smart_meter_code || "";
    const recentDays = latestDaily?.attributes?.recent_days || [];
    const recentMonths = monthly?.attributes?.recent_months || [];
    const peakPct = Number(peakShare?.state || 0);
    const offPct = Number(peakShare?.attributes?.offpeak_share_pct ?? (100 - peakPct));
    const bills = (amtDue?.attributes?.bill_pay_history || []).slice(0, 5);

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card {
          padding: 16px;
          background: var(--ha-card-background, #111827);
          color: var(--primary-text-color, #e2e8f0);
          border-radius: 14px;
        }
        .hdr { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; flex-wrap: wrap; gap: 8px; }
        .title { font-size: 1.15rem; font-weight: 700; color: #38bdf8; }
        .badges { display: flex; gap: 6px; font-size: 0.75rem; }
        .badge { background: rgba(56,189,248,0.14); color: #7dd3fc; padding: 3px 8px; border-radius: 999px; border: 1px solid rgba(56,189,248,0.28); }
        .badge.ok { background: rgba(34,197,94,0.14); color: #86efac; border-color: rgba(34,197,94,0.28); }
        .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; margin-bottom: 16px; }
        .kpi { background: rgba(30,41,59,0.65); border: 1px solid rgba(148,163,184,0.18); border-radius: 10px; padding: 10px 12px; }
        .kpi .lbl { font-size: 0.74rem; color: #94a3b8; }
        .kpi .val { font-size: 1.18rem; font-weight: 700; margin-top: 2px; color: #f8fafc; }
        .kpi .sub { font-size: 0.72rem; color: #94a3b8; margin-top: 2px; }
        .sec-title { font-size: 0.85rem; font-weight: 600; color: #cbd5e1; margin: 12px 0 6px; display: flex; justify-content: space-between; }
        .legend { display: flex; gap: 12px; font-size: 0.74rem; color: #94a3b8; }
        .dot { display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 4px; }
        .chart-svg { width: 100%; height: auto; background: rgba(15,23,42,0.55); border-radius: 10px; border: 1px solid rgba(148,163,184,0.15); }
        .split-bar { height: 10px; border-radius: 999px; overflow: hidden; display: flex; background: #1e293b; margin: 6px 0 12px; }
        .stats-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 8px; font-size: 0.8rem; margin-bottom: 12px; }
        .stat-pill { background: rgba(15,23,42,0.55); padding: 7px 10px; border-radius: 8px; border: 1px solid rgba(148,163,184,0.14); }
        table { width: 100%; border-collapse: collapse; font-size: 0.78rem; margin-top: 6px; }
        th, td { text-align: left; padding: 5px 8px; border-bottom: 1px solid rgba(148,163,184,0.15); }
        th { color: #94a3b8; font-weight: 600; }
        .empty { padding: 18px; text-align: center; color: #94a3b8; font-size: 0.85rem; }
      </style>
      <ha-card>
        <div class="hdr">
          <div class="title">${mytnbEsc(title)}</div>
          <div class="badges">
            ${rateCat ? `<span class="badge">${mytnbEsc(rateCat)}</span>` : ""}
            ${meterCode ? `<span class="badge">${mytnbEsc(meterCode)}</span>` : ""}
            <span class="badge ok">${mytnbEsc(status?.state || "Active")}</span>
          </div>
        </div>

        <div class="kpis">
          <div class="kpi">
            <div class="lbl">Current Cycle Usage</div>
            <div class="val" style="color:#38bdf8">${this._num("current_cycle_usage", "—", 1)} kWh</div>
            <div class="sub">${mytnbEsc(curUsage?.attributes?.period || "")}</div>
          </div>
          <div class="kpi">
            <div class="lbl">Current Cost / Projected</div>
            <div class="val" style="color:#2dd4bf">RM ${this._num("current_cycle_cost")}</div>
            <div class="sub">Proj: RM ${this._num("projected_bill_cost")}</div>
          </div>
          <div class="kpi">
            <div class="lbl">Amount Due</div>
            <div class="val" style="color:#f87171">RM ${this._num("amount_due")}</div>
            <div class="sub">Due: ${mytnbEsc(dueDate?.state || "—")}</div>
          </div>
          <div class="kpi">
            <div class="lbl">Latest Day (${mytnbEsc(latestDaily?.attributes?.data_as_of || "—")})</div>
            <div class="val">${this._num("latest_daily_usage", "—", 1)} kWh</div>
            <div class="sub">Pk ${this._num("latest_daily_peak_usage", "—", 1)} | Off ${this._num("latest_daily_off_peak_usage", "—", 1)}</div>
          </div>
          <div class="kpi">
            <div class="lbl">Daily Avg / 30d Est.</div>
            <div class="val" style="color:#22c55e">${this._num("daily_average_usage", "—", 1)} kWh/d</div>
            <div class="sub">30d: ${avgSensor?.attributes?.projected_cycle_kwh ?? "—"} kWh</div>
          </div>
          <div class="kpi">
            <div class="lbl">Effective Tariff & CO2</div>
            <div class="val" style="color:#a78bfa">${this._num("effective_tariff_rate", "—", 1)} sen</div>
            <div class="sub">Est CO2: ${this._num("estimated_co2", "—", 1)} kg</div>
          </div>
        </div>

        <div class="sec-title">
          <span>Daily Peak vs Off-Peak Consumption (Last ${this._config.days} Days)</span>
          <span class="legend">
            <span><i class="dot" style="background:#38bdf8"></i>Off-Peak</span>
            <span><i class="dot" style="background:#f59e0b"></i>Peak</span>
            <span><i class="dot" style="background:#22c55e"></i>7d Avg</span>
            <span><i class="dot" style="background:#f87171"></i>Spike</span>
          </span>
        </div>
        ${this._renderDailySvg(recentDays)}

        <div class="sec-title">
          <span>ToU Split: Off-Peak ${offPct.toFixed(1)}% vs Peak ${peakPct.toFixed(1)}%</span>
          <span>Spikes: ${spikes?.state ?? 0} | Rec. Budget: RM ${recBudget?.state ?? "—"}</span>
        </div>
        <div class="split-bar">
          <div style="width:${offPct}%;background:#38bdf8"></div>
          <div style="width:${peakPct}%;background:#f59e0b"></div>
        </div>

        <div class="stats-row">
          <div class="stat-pill">Mean: <b>${avgSensor?.attributes?.mean_kwh ?? "—"} kWh</b></div>
          <div class="stat-pill">Median: <b>${avgSensor?.attributes?.median_kwh ?? "—"} kWh</b></div>
          <div class="stat-pill">P90: <b>${avgSensor?.attributes?.p90_kwh ?? "—"} kWh</b></div>
          <div class="stat-pill">Weekday: <b>${avgSensor?.attributes?.weekday_avg_kwh ?? "—"}</b> | Weekend: <b>${avgSensor?.attributes?.weekend_avg_kwh ?? "—"}</b> (${avgSensor?.attributes?.weekend_delta_pct ?? 0}%)</div>
        </div>

        <div class="sec-title"><span>Monthly History (kWh)</span></div>
        ${this._renderMonthlySvg(recentMonths)}

        ${
          bills.length
            ? `<div class="sec-title"><span>Recent Bills & Payments</span></div>
               <table><thead><tr><th>Date</th><th>Type</th><th>Description</th><th>Amount</th></tr></thead>
               <tbody>${bills
                 .map(
                   (b) =>
                     `<tr><td>${mytnbEsc(b.date)}</td><td>${mytnbEsc(b.type)}</td><td>${mytnbEsc(b.description)}</td><td>RM ${Number(b.amount_rm || 0).toFixed(2)}</td></tr>`
                 )
                 .join("")}</tbody></table>`
            : ""
        }
      </ha-card>
    `;
  }
}

// Loaded by the integration and possibly also by an old manual
// /local/ resource: define the card only once.
if (!customElements.get("mytnb-energy-card")) {
  customElements.define("mytnb-energy-card", MyTNBEnergyCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "mytnb-energy-card",
    name: "myTNB Energy Analytics Card",
    description: "Displays Peak/Off-Peak daily charts, monthly history, ToU split, and billing analytics for myTNB.",
  });
}
