# MyTNB for Home Assistant

Custom integration for [Tenaga Nasional Berhad](https://www.mytnb.com.my/) smart meters.
It logs into the myTNB portal, reads 30-minute usage and daily cost data from the
smartliving dashboard, and feeds it into Home Assistant.

## Features

- **Sensors**: latest usage (kWh), latest cost (MYR), month-to-date usage and cost.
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
  statistics (`mytnb:usage_<meter>` / `mytnb:cost_<meter>`), correctly backdated —
  TNB publishes data roughly two days late, and the statistics are recorded at
  the time the energy was actually used.
- **Every account on the login** (from the myTNB app's API), as its own device:
  current cycle usage and cost, projected bill, amount due and due date, latest
  daily usage and cost, last billed month, usage trend, daily average,
  effective tariff (sen/kWh), estimated CO₂, recommended budget, consumption
  spike days and account status. Accounts on a Time of Use (ToU) tariff also
  get Peak / Off-Peak sensors and statistics
  (`mytnb:usage_peak_<ca>`, `mytnb:usage_offpeak_<ca>`, and the same for cost).
  Accounts without the hourly smart meter data get daily
  `mytnb:usage_<ca>` / `mytnb:cost_<ca>` statistics. The app's API only has
  daily usage, in whole kWh, so hourly usage still comes from the portal.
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

You only need your myTNB **email** and **password**. The smart meter is found
automatically (the **View Energy Usage** link on your account dashboard), and
so is every electricity account on the login. Entries set up with an older
version keep the smart meter URL they were given.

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
| Bill check time | 09:00 | Malaysia time. Skipped during TNB's nightly maintenance (23:25–00:35). |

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

Three optional cards in [`lovelace/`](lovelace/) chart an account's sensors
(adapted from [sumanwhite666/homeassistant-MyTNB](https://github.com/sumanwhite666/homeassistant-MyTNB)):

- `custom:mytnb-energy-card`: overview with daily and monthly charts, spikes,
  statistics and recent bills.
- `custom:mytnb-tou-daily-card`: daily Peak vs Off-Peak usage (ToU accounts).
- `custom:mytnb-tou-vs-general-card`: the last months' cost on ToU vs the
  General tariff.

Copy the files to `/config/www/`, add each as a **JavaScript module** resource
(`/local/mytnb-energy-card.js`, …) in *Settings → Dashboards → ⋮ → Resources*,
then see [`lovelace/dashboard.yaml`](lovelace/dashboard.yaml) for an example.
`entity_prefix` is the account device's sensor prefix, e.g.
`sensor.mytnb_home` for `sensor.mytnb_home_latest_daily_usage`.

## How it works (and why it looks odd)

The TNB portal has no public API, so the integration replays the browser flow:
login → SSO handler → smart meter page → smartliving dashboard → commodity page
→ timeseries API. Two quirks are handled internally:

- The timeseries endpoint only answers a request made right after the matching
  commodity page was loaded; otherwise it replies with a redirect-to-login JSON
  even when the session is valid.
- Fresh sessions take a few seconds to propagate on TNB's side, so login-redirect
  responses are retried before the session is considered expired.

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
