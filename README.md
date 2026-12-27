# MyTNB for Home Assistant

Custom integration for [Tenaga Nasional Berhad](https://www.mytnb.com.my/) smart meters.
Sign in with your myTNB email and password (no smart meter URL needed). It reads
hourly usage and daily cost from the smartliving dashboard, the latest bill,
and every electricity account on your login from the myTNB app's API, and feeds
them into Home Assistant.

> **Existing users: accept TNB's new Terms & Conditions.** TNB has updated its
> Terms & Conditions. Until you accept them, the myTNB portal won't open the
> smart meter dashboard, so the integration can't fetch **hourly usage**. To
> fix it:
>
> 1. Sign in at [www.mytnb.com.my](https://www.mytnb.com.my/) in a browser, using
>    the same account the integration uses.
> 2. When the new Terms & Conditions appear, read them and accept.
> 3. Open **View Energy Usage** once to check that the usage chart loads.
> 4. In Home Assistant, wait for the next poll, or reload the integration under
>    *Settings → Devices & Services → Tenaga Nasional → ⋮ → Reload*.
>
> You don't need to reconfigure the integration or re-enter your password.
> Hourly data for the missed days is filled in once access is restored, as far
> back as the portal still keeps it.

## Features

- **Smart meter sensors**: latest usage (kWh, the latest published hour),
  latest cost (MYR, the latest day), month-to-date usage and cost.
- **Latest bill**: the most recent bill PDF is downloaded on a schedule you
  choose (monthly, on the 1st by default; see [Options](#options)), read, and
  discarded (nothing is stored). This is optional and can be
  [turned off](#turning-off-bill-fetching). Sensors from it:

  | Sensor | On the bill |
  | --- | --- |
  | NEM balance (kWh) | Baki NEM |
  | NEM balance expiry (date) | Tarikh Luput |
  | Previous balance (MYR) | Baki Terdahulu |
  | Current NEM charge (MYR) | Caj Semasa NEM |
  | Rounding adjustment (MYR) | Pelarasan Penggenapan |
  | Accumulated NEM balance (MYR) | Baki NEM Terkumpul |
  | NEM balance carried forward (MYR) | Baki NEM Dibawa Ke Hadapan |
  | Meter import / export reading (kWh) | Bacaan Meter, Semasa — `(I)` / `(E)` rows |
  | Billed import / export (kWh) | Penggunaan Unit — `(I)` / `(E)` rows |
  | Maximum demand (kW) | Penggunaan Unit — kW row |

  The meter readings are cumulative totals, so they can be used as grid
  consumption / return-to-grid sources in the Energy dashboard (updated once
  per bill).
- **Energy dashboard**: hourly usage and cost are imported as external long-term
  statistics, correctly backdated — TNB publishes data roughly two days late,
  and the statistics are recorded at the time the energy was actually used.
  The login's own smart meter is always `mytnb:usage_<meter>` /
  `mytnb:cost_<meter>`; other selected accounts with a smart meter get
  `mytnb:usage_<ca>` / `mytnb:cost_<ca>`.
- **Every account on the login** (new in 1.3.0), from the myTNB app's API: each
  electricity account (CA) gets a device named after the account
  (e.g. **MyTNB Home**), with these sensors. The smart meter's own account
  shares one device with the smart meter and bill sensors above:

  | Sensor | Unit | Notes |
  | --- | --- | --- |
  | Current cycle usage | kWh | Usage so far this billing period. Attributes: period, rate category. |
  | Current cycle cost | MYR | Charges so far this billing period. |
  | Projected bill cost | MYR | TNB's estimate for the whole period. |
  | Latest daily usage | kWh | The most recent day TNB has published (whole kWh). Attributes: date, last 30 days (for the cards). |
  | Latest daily cost | MYR | Same day as above. |
  | Latest daily peak usage | kWh | ToU accounts only. |
  | Latest daily off-peak usage | kWh | ToU accounts only. |
  | Amount due | MYR | Negative means credit. Attributes: bill date, due date, current / outstanding charges, rounding, recent bills and payments. |
  | Bill due date | date | |
  | Last billed month usage | kWh | Attributes: month, cost, last 6 months (for the cards). |
  | Usage trend | % | Against the last bill period, as shown in the app. |
  | Daily average usage | kWh | Average of the recent published days (this cycle's, where TNB marks them). Attributes: mean, median, P90, weekday vs weekend, per-weekday profile. |
  | Effective tariff rate | sen/kWh | Cost ÷ usage this cycle. |
  | Peak load share | % | ToU accounts only: share of usage at peak times. |
  | Estimated CO2 | kg | Usage this cycle × 0.785 kg/kWh (Peninsular grid estimate). |
  | Recommended energy budget | MYR | TNB's recommendation. |
  | Consumption spike days | days | Days well above your usual usage. Attributes: which days. |
  | Account status | | Supply status, e.g. *Available*. |

  These update with each poll. The app's API only has daily usage, so hourly
  usage still comes from the portal. Accounts on a Time of Use (ToU) tariff
  also get Peak / Off-Peak statistics (`mytnb:usage_peak_<ca>`,
  `mytnb:usage_offpeak_<ca>`, and the same for cost). Accounts without the
  hourly smart meter data get daily `mytnb:usage_<ca>` / `mytnb:cost_<ca>`
  statistics. An account added to your login later appears after reloading
  the integration.
- **Lovelace cards** (optional): see [Cards](#cards).
- **Reauthentication flow**: if your password changes, Home Assistant prompts for
  the new one instead of failing silently.

## Installation

### HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=feiming&repository=homeassistant-MyTNB&category=integration)

OR 

1. HACS → Integrations → ⋮ → Custom repositories → add
   `https://github.com/feiming/homeassistant-MyTNB` as an **Integration**.
2. Search for "MyTNB" in HACS and install it.
3. Restart Home Assistant.

### Manual

1. Copy `custom_components/mytnb` into your Home Assistant `custom_components`
   directory.
2. Restart Home Assistant.

Then add the **Tenaga Nasional** integration via *Settings → Devices & Services*.

## Configuration

You only need your myTNB **email** and **password**.

Since 1.3.0 you no longer need to copy the smart meter URL: the integration
finds it on your account dashboard (the **View Energy Usage** link) and finds
every electricity account on the login. Existing setups keep working as they
are; there is nothing to change after upgrading.

If the login has more than one electricity account, setup asks which ones to
add (all are ticked to start with). You can change this later under
[Options](#options); unticking an account removes its sensors. With every
account ticked, an account added to the login later is picked up too.

The account must have a TNB **smart meter**; setup reports "MyTNB lists no smart
meter for this account" otherwise.

> **Malaysian IP required.** myTNB blocks requests from non-Malaysian IP
> addresses. If Home Assistant reaches the internet through a VPN, proxy, or a
> host outside Malaysia, updates fail with errors like *"MyTNB session rejected,
> will retry"*. Check from the HA Terminal add-on with
> `curl -s ipinfo.io/country` — it should print `MY`.

### Options

After setup, **Settings → Devices & services → Tenaga Nasional → Configure**:

| Option | Default | |
| --- | --- | --- |
| Polling interval (hours) | 6 | How often smart meter usage and cost are fetched. |
| Fetch latest bill | on | Turn off to stop downloading bills; the bill sensors are removed. |
| Bill check day of the month | 1 | From this day, checks daily until the new bill (dated up to 7 days before it) is in, then waits for next month. Days past a month's end (e.g. 31) fall on its last day. |
| Bill check time | 09:00 | Malaysia time. Skipped during TNB's nightly maintenance (23:25–01:00). |
| Accounts | all | Shown when the login has more than one electricity account. |

The bill is also fetched once when Home Assistant starts. A bill is recognised
by its bill date, so the same bill isn't fetched again and a late bill is still
picked up the day it appears. A failed fetch keeps the previous bill's values
and is retried on the next poll.

#### Turning off bill fetching

If you only want the smart meter usage and cost, you can stop the integration
from downloading bills:

1. Go to **Settings → Devices & services → Tenaga Nasional** and click the
   **⚙ Configure** (gear) icon.
2. Switch off **Fetch latest bill**.
3. Click **Submit**.

<img src="docs/images/options-fetch-latest-bill.png" width="500" alt="MyTNB options dialog with the Fetch latest bill toggle">

The integration reloads and stops downloading bills; the bill check day and
time are ignored. The bill sensors (NEM balance, account summary, meter
readings) are no longer provided and show as unavailable. You can delete them
from the entity list if you don't want them around. Usage, cost and the Energy
dashboard statistics keep updating as before. Switch it back on at any time to
bring the bill sensors back.

## Energy dashboard setup

In *Settings → Dashboards → Energy*, add **Grid consumption** and pick the
`MyTNB Usage` statistic; use `MyTNB Cost` for "Use an entity tracking the total costs".

<img src="docs/images/energy-dashboard-grid-config.png" width="500" alt="Configure grid connection dialog with MyTNB Usage selected">

Once configured, hourly usage shows up alongside your other energy sources:

<img src="docs/images/energy-dashboard-electricity.png" width="800" alt="Energy dashboard Electricity tab showing MyTNB usage bars">
<img src="docs/images/energy-dashboard-summary.png" width="800" alt="Energy dashboard Summary tab showing grid and solar totals">

## Cards

Three cards come with the integration and chart an account's sensors
(adapted from [sumanwhite666/homeassistant-MyTNB](https://github.com/sumanwhite666/homeassistant-MyTNB)):

- `custom:mytnb-energy-card`: overview with daily and monthly charts, spikes,
  statistics and recent bills.
- `custom:mytnb-tou-daily-card`: daily Peak vs Off-Peak usage (ToU accounts).
- `custom:mytnb-tou-vs-general-card`: the last months' cost on ToU vs the
  General tariff.

The integration loads them on every dashboard, so there is nothing to install:
add a card from the dashboard editor, or see
[`lovelace/dashboard.yaml`](lovelace/dashboard.yaml) for an example.
`entity_prefix` is the account device's sensor prefix, e.g.
`sensor.mytnb_home` for `sensor.mytnb_home_latest_daily_usage`. After an
upgrade, refresh the browser if a card still looks old.

> **Upgrading from 1.3.0 or earlier?** If you copied the cards to
> `/config/www/` by hand, remove their `/local/mytnb-*.js` entries under
> *Settings → Dashboards → ⋮ → Resources* (and the files), or the old copies
> may load instead of the ones that come with the integration.

## How it works (and why it looks odd)

The TNB portal has no public API, so the integration replays the browser flow:
login → SSO handler → smart meter page → smartliving dashboard → commodity page
→ timeseries API. Two quirks are handled internally:

- The timeseries endpoint only answers a request made right after the matching
  commodity page was loaded; otherwise it replies with a redirect-to-login JSON
  even when the session is valid.
- Fresh sessions take a few seconds to propagate on TNB's side, so login-redirect
  responses are retried before the session is considered expired.

[`docs/smartliving-api.md`](docs/smartliving-api.md) walks through each request.

The bill comes from the myaccount dashboard instead: its "View Bill" button
carries an encrypted account token, which `InitProtectID` exchanges for the
`billingNo` that `PrintPDF2` serves the PDF for. A failed bill download only
logs a warning and keeps the previous bill's values; smart meter data is
unaffected.

The account details come from the myTNB app's API, which takes requests
encrypted the way the app does (AES-256, with the key wrapped by the RSA public
key built into the app). It only supplements the portal: if it fails, the
previous account details are kept and the smart meter data is unaffected.

## Development

```
pip install -r requirements-test.txt
pytest
```

## License

[MIT](LICENSE)
