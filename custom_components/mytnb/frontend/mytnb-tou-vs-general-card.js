/**
 * myTNB Monthly Tariff Comparison Card: ToU vs General Tariff (Past 6 Months)
 * Uses TNB RP4 Domestic Tariff differential:
 *   - ToU Peak: +1.49 sen/kWh vs General
 *   - ToU Off-Peak: -2.60 sen/kWh vs General
 *   (Capacity 4.55 sen, Network 12.85 sen, Retail, AFA & EEI are identical for same kWh.)
 *
 * Usage:
 *   type: custom:mytnb-tou-vs-general-card
 *   entity_prefix: sensor.mytnb_home   # optional; auto-detects if omitted
 *   title: Monthly ToU vs General Tariff (6 Months)
 *   months: 6
 *   current_tariff: auto   # auto | tou | general
 *
 * Adapted from sumanwhite666/homeassistant-MyTNB (MIT licence).
 */

// Text from TNB and from account names goes into innerHTML; escape it.
const mytnbEsc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

class MyTNBTouVsGeneralCard extends HTMLElement {
  // Prefills the card picker with the first account found.
  static getStubConfig(hass) {
    const match = Object.keys(hass?.states || {}).find(
      (id) => id.startsWith("sensor.mytnb_") && id.endsWith("_last_billed_month_usage")
    );
    return match ? { entity_prefix: match.slice(0, -"_last_billed_month_usage".length) } : {};
  }

  setConfig(config) {
    this._config = {
      months: 6,
      title: "Monthly Tariff Comparison: ToU vs General",
      current_tariff: "auto",
      ...(config || {}),
    };
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
    }
  }

  getCardSize() {
    return 7;
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _resolvePrefix() {
    if (this._config?.entity_prefix) {
      const explicit = `${this._config.entity_prefix}_last_billed_month_usage`;
      if (this._hass?.states?.[explicit]) {
        return this._config.entity_prefix;
      }
    }
    const states = this._hass?.states || {};
    const match = Object.keys(states).find(
      (id) => id.startsWith("sensor.mytnb_") && id.endsWith("_last_billed_month_usage")
    );
    if (match) {
      return match.slice(0, -"_last_billed_month_usage".length);
    }
    return this._config?.entity_prefix || "";
  }

  _s(prefix, suffix) {
    if (!prefix) return null;
    return this._hass?.states?.[`${prefix}_${suffix}`] || null;
  }

  _detectCurrentTariff(prefix) {
    const cfg = (this._config?.current_tariff || "auto").toLowerCase();
    if (cfg === "tou" || cfg === "general") return cfg;
    const cur = this._s(prefix, "current_cycle_usage");
    const status = this._s(prefix, "account_status");
    const rateCat = String(
      cur?.attributes?.rate_category || status?.attributes?.rate_category || ""
    ).toUpperCase();
    if (rateCat.includes("TOU")) return "tou";
    return "general";
  }

  _computeMonthComparison(m, currentTariff) {
    const kwh = Number(m.kwh || 0);
    const actualRm = Number(m.rm || 0);
    const pkKwh = Number(m.peak_kwh || 0);
    const offKwh = Number(m.offpeak_kwh || 0);
    const hasTouSplit = pkKwh + offKwh > 0;

    // RP4 Domestic energy charge difference: ToU - General
    // Peak: +1.49 sen/kWh (+RM 0.0149), Off-Peak: -2.60 sen/kWh (-RM 0.0260)
    const deltaRm = hasTouSplit ? pkKwh * 0.0149 - offKwh * 0.0260 : 0;

    let touRm = actualRm;
    let genRm = actualRm;

    if (actualRm > 0 && hasTouSplit) {
      if (currentTariff === "tou") {
        touRm = actualRm;
        genRm = Math.max(0, actualRm - deltaRm);
      } else {
        genRm = actualRm;
        touRm = Math.max(0, actualRm + deltaRm);
      }
    } else if (kwh > 0 && hasTouSplit) {
      // Fallback RP4 baseline if actual RM is not available
      const genEnergy = kwh > 1500 ? 0.3703 : 0.2703;
      const base = kwh * (genEnergy + 0.0455 + 0.1285) + (kwh > 600 ? 10 : 0);
      genRm = base;
      touRm = Math.max(0, base + deltaRm);
    }

    const diffRm = touRm - genRm; // negative = ToU is cheaper
    return {
      month: m.month || "",
      kwh,
      pkKwh,
      offKwh,
      hasTouSplit,
      touRm,
      genRm,
      diffRm,
      notBilled: Boolean(m.not_billed),
    };
  }

  _renderChart(rows) {
    if (!rows.length) {
      return `<div class="empty">No monthly billing data available yet.</div>`;
    }

    const W = 680;
    const H = 225;
    const padL = 46;
    const padR = 14;
    const padT = 20;
    const padB = 30;
    const pw = W - padL - padR;
    const ph = H - padT - padB;

    const maxVal = Math.max(1, ...rows.map((r) => Math.max(r.touRm, r.genRm))) * 1.18;

    let grid = "";
    for (let i = 0; i <= 4; i++) {
      const f = i / 4;
      const y = padT + ph - f * ph;
      grid += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(148,163,184,0.18)" stroke-dasharray="2,3"/>`;
      grid += `<text x="${padL - 6}" y="${y + 3}" text-anchor="end" fill="#94a3b8" font-size="9.5">${(maxVal * f).toFixed(0)}</text>`;
    }

    const slotW = pw / rows.length;
    const innerPad = Math.max(6, slotW * 0.16);
    const gap = Math.max(3, slotW * 0.06);
    const barW = Math.max(8, Math.min(34, (slotW - innerPad * 2 - gap) / 2));

    let bars = "";
    rows.forEach((r, idx) => {
      const slotX = padL + idx * slotW;
      const groupW = barW * 2 + gap;
      const xTou = slotX + (slotW - groupW) / 2;
      const xGen = xTou + barW + gap;
      const xc = slotX + slotW / 2;

      const touH = (r.touRm / maxVal) * ph;
      const genH = (r.genRm / maxVal) * ph;
      const yTou = padT + ph - touH;
      const yGen = padT + ph - genH;

      const diffLbl =
        r.diffRm < 0
          ? `ToU saves RM ${Math.abs(r.diffRm).toFixed(2)}`
          : `General saves RM ${r.diffRm.toFixed(2)}`;
      const tip = `${mytnbEsc(r.month)}${r.notBilled ? " (Unbilled)" : ""}&#10;Total: ${r.kwh.toFixed(1)} kWh (Peak ${r.pkKwh.toFixed(1)} | Off-Peak ${r.offKwh.toFixed(1)})&#10;ToU Tariff: RM ${r.touRm.toFixed(2)}&#10;General Tariff: RM ${r.genRm.toFixed(2)}&#10;${diffLbl}`;

      bars += `<g><title>${tip}</title>`;
      if (touH > 0) {
        bars += `<rect x="${xTou}" y="${yTou}" width="${barW}" height="${touH}" rx="2.5" fill="#38bdf8"/>`;
      }
      if (genH > 0) {
        bars += `<rect x="${xGen}" y="${yGen}" width="${barW}" height="${genH}" rx="2.5" fill="#a78bfa"/>`;
      }
      bars += `<text x="${xTou + barW / 2}" y="${Math.max(12, yTou - 4)}" text-anchor="middle" fill="#7dd3fc" font-size="8.5">${r.touRm.toFixed(0)}</text>`;
      bars += `<text x="${xGen + barW / 2}" y="${Math.max(12, yGen - 4)}" text-anchor="middle" fill="#c4b5fd" font-size="8.5">${r.genRm.toFixed(0)}</text>`;
      bars += `<text x="${xc}" y="${H - 8}" text-anchor="middle" fill="#94a3b8" font-size="9.5">${mytnbEsc(r.month)}</text>`;
      bars += `</g>`;
    });

    return `
      <svg viewBox="0 0 ${W} ${H}" class="chart-svg">
        <text x="${padL}" y="12" fill="#64748b" font-size="9">RM</text>
        ${grid}${bars}
      </svg>
    `;
  }

  _render() {
    if (!this._hass || !this._config || !this.shadowRoot) return;

    const prefix = this._resolvePrefix();
    const monthly = this._s(prefix, "last_billed_month_usage");
    const rawMonths = monthly?.attributes?.recent_months || [];
    const nMonths = Math.max(1, Number(this._config.months || 6));
    const slice = rawMonths.slice(-nMonths);
    const currentTariff = this._detectCurrentTariff(prefix);
    const rows = slice.map((m) => this._computeMonthComparison(m, currentTariff));

    const totTou = rows.reduce((a, r) => a + r.touRm, 0);
    const totGen = rows.reduce((a, r) => a + r.genRm, 0);
    const totDiff = totTou - totGen;
    const totPk = rows.reduce((a, r) => a + r.pkKwh, 0);
    const totOff = rows.reduce((a, r) => a + r.offKwh, 0);
    const totSplitKwh = totPk + totOff;
    const pkPct = totSplitKwh > 0 ? (totPk / totSplitKwh) * 100 : 0;
    const pctSaved = totGen > 0 ? (Math.abs(totDiff) / totGen) * 100 : 0;
    const touWins = totDiff <= 0;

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
        .badge { background: rgba(56,189,248,0.14); color: #7dd3fc; padding: 3px 9px; border-radius: 999px; border: 1px solid rgba(56,189,248,0.28); font-size: 0.74rem; font-weight: 600; }
        .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 8px; margin-bottom: 12px; }
        .kpi { background: rgba(30,41,59,0.65); border: 1px solid rgba(148,163,184,0.16); border-radius: 10px; padding: 9px 11px; }
        .kpi .lbl { font-size: 0.72rem; color: #94a3b8; }
        .kpi .val { font-size: 1.08rem; font-weight: 700; margin-top: 2px; }
        .kpi .sub { font-size: 0.72rem; color: #94a3b8; margin-top: 2px; }
        .legend-row { display: flex; justify-content: space-between; align-items: center; font-size: 0.76rem; color: #94a3b8; margin-bottom: 6px; flex-wrap: wrap; gap: 6px; }
        .legend { display: flex; gap: 12px; }
        .dot { display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 4px; }
        .chart-svg { width: 100%; height: auto; background: rgba(15,23,42,0.55); border-radius: 10px; border: 1px solid rgba(148,163,184,0.15); }
        table { width: 100%; border-collapse: collapse; font-size: 0.77rem; margin-top: 10px; }
        th, td { text-align: left; padding: 5px 8px; border-bottom: 1px solid rgba(148,163,184,0.14); }
        th { color: #94a3b8; font-weight: 600; }
        .pos { color: #22c55e; font-weight: 600; }
        .neg { color: #f59e0b; font-weight: 600; }
        .note { font-size: 0.7rem; color: #64748b; margin-top: 8px; }
        .empty { padding: 20px; text-align: center; color: #94a3b8; font-size: 0.85rem; background: rgba(15,23,42,0.45); border-radius: 10px; }
      </style>
      <ha-card>
        <div class="hdr">
          <div class="title">${mytnbEsc(this._config.title)}</div>
          <span class="badge">Active: ${currentTariff === "tou" ? "ToU Tariff" : "General Tariff"}</span>
        </div>

        <div class="kpis">
          <div class="kpi">
            <div class="lbl">${rows.length}m ToU Total</div>
            <div class="val" style="color:#38bdf8">RM ${totTou.toFixed(2)}</div>
            <div class="sub">Avg RM ${(totTou / Math.max(1, rows.length)).toFixed(2)}/mo</div>
          </div>
          <div class="kpi">
            <div class="lbl">${rows.length}m General Total</div>
            <div class="val" style="color:#a78bfa">RM ${totGen.toFixed(2)}</div>
            <div class="sub">Avg RM ${(totGen / Math.max(1, rows.length)).toFixed(2)}/mo</div>
          </div>
          <div class="kpi">
            <div class="lbl">${touWins ? "ToU Savings" : "General Savings"}</div>
            <div class="val" style="color:${touWins ? "#22c55e" : "#f59e0b"}">RM ${Math.abs(totDiff).toFixed(2)}</div>
            <div class="sub">${touWins ? "ToU cheaper" : "General cheaper"} by ${pctSaved.toFixed(1)}%</div>
          </div>
          <div class="kpi">
            <div class="lbl">${rows.length}m Peak Share</div>
            <div class="val" style="color:${pkPct < 63.6 ? "#22c55e" : "#f59e0b"}">${pkPct.toFixed(1)}%</div>
            <div class="sub">Break-even: 63.6% Peak</div>
          </div>
        </div>

        <div class="legend-row">
          <span>Past ${rows.length} Months Comparison (RM)</span>
          <span class="legend">
            <span><i class="dot" style="background:#38bdf8"></i>ToU Tariff</span>
            <span><i class="dot" style="background:#a78bfa"></i>General Tariff</span>
          </span>
        </div>

        ${this._renderChart(rows)}

        ${
          rows.length
            ? `<table>
                <thead>
                  <tr>
                    <th>Month</th>
                    <th>kWh (Pk / Off)</th>
                    <th>ToU</th>
                    <th>General</th>
                    <th>ToU vs Gen</th>
                  </tr>
                </thead>
                <tbody>
                  ${rows
                    .slice()
                    .reverse()
                    .map((r) => {
                      const cls = r.diffRm <= 0 ? "pos" : "neg";
                      const sign = r.diffRm <= 0 ? "-" : "+";
                      return `<tr>
                        <td>${mytnbEsc(r.month)}${r.notBilled ? "*" : ""}</td>
                        <td>${r.kwh.toFixed(0)} (${r.pkKwh.toFixed(0)}/${r.offKwh.toFixed(0)})</td>
                        <td>RM ${r.touRm.toFixed(2)}</td>
                        <td>RM ${r.genRm.toFixed(2)}</td>
                        <td class="${cls}">${r.hasTouSplit ? `${sign}RM ${Math.abs(r.diffRm).toFixed(2)}` : "N/A"}</td>
                      </tr>`;
                    })
                    .join("")}
                </tbody>
              </table>
              <div class="note">RP4 Domestic differential: ToU Peak +1.49 sen/kWh, Off-Peak -2.60 sen/kWh vs General. * = current unbilled cycle.</div>`
            : ""
        }
      </ha-card>
    `;
  }
}

// Loaded by the integration and possibly also by an old manual
// /local/ resource: define the card only once.
if (!customElements.get("mytnb-tou-vs-general-card")) {
  customElements.define("mytnb-tou-vs-general-card", MyTNBTouVsGeneralCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "mytnb-tou-vs-general-card",
    name: "myTNB Monthly ToU vs General Tariff Card",
    description: "Compares past 6 months electricity cost under TNB ToU Tariff vs General Tariff.",
  });
}
