# Smart meter data from the myTNB portal

TNB has no public API for smart meter data. The integration replays what a
browser does on the myTNB website, then calls the JSON endpoint behind the
smartliving charts. This page walks through each request. The code is in
[`custom_components/mytnb/api.py`](../custom_components/mytnb/api.py).

All requests share one cookie session. TNB blocks non-Malaysian IP addresses,
and the portal is down every night for maintenance (see
[Nightly maintenance](#nightly-maintenance)).

## 1. Log in

```
POST https://www.mytnb.com.my/api/sitecore/Account/Login
Content-Type: application/x-www-form-urlencoded

Email=<email>&Password=<password>
```

The response is an HTML page with a hidden SSO form. Collect every
`name="..." value="..."` pair from it. A page without the form (no `wresult`
field) means a wrong email or password.

## 2. Hand the login to myaccount

```
POST https://myaccount.mytnb.com.my/SSO/SSOHandler
Content-Type: application/x-www-form-urlencoded

<the form fields from step 1>
```

This sets the myaccount session cookies.

## 3. Find the smart meter page

```
GET https://myaccount.mytnb.com.my/AccountManagement/IndividualDashboard
```

The account dashboard's **View Energy Usage** links point to:

```
/AccountManagement/SmartMeter/Index/TRIL?caNo=<token>
```

Only the currently selected account's link is rendered on the page. The
account dropdown lists every account on the login as
`<li id="<selector>" class="list-group-item accountListItem">` with the CA in
its title; selecting an account calls:

```
GET /AccountManagement/IndividualDashboard/CheckIsPrepaymentCA?selectedAccountID=<selector>
```

which stores the selection in the session cookie (and answers `true` for a
prepaid account, which has no smart meter page). Loading the dashboard again
then renders that account's **View Energy Usage** link:

```
/AccountManagement/SmartMeter/Index/TRIL?caNo=<token>
```

`caNo` is an encrypted 50-character token, not the account number, so it can
only be read from this page. The HTML escapes the link's `&` as `&amp;`.
There's no such link if the account has no smart meter. The integration
selects each wanted account in turn and restores the original selection
afterwards.

## 4. Open the smart meter page

```
GET https://myaccount.mytnb.com.my/AccountManagement/SmartMeter/Index/TRIL?caNo=<token>
```

The page holds a hidden form the browser auto-submits to hand the session
over to smartliving, naming the account:

```
POST https://smartliving.myaccount.mytnb.com.my/login?renew
USERTOKEN=<hidden token>&CA_NO=<12-digit CA>
```

Without this POST, smartliving keeps showing whichever meter it last had, so
on a multi-account login it stays on the first account. The integration
reads the form and posts it before loading the smartliving dashboard.

## 5. Get the meter id

```
GET https://smartliving.myaccount.mytnb.com.my/dashboard
```

The page embeds:

- `"sdpudcid":"<digits>"`: the meter id that the data requests need.
- `accountnumber=<12 digits>`: the meter's Contract Account (CA), the same
  number the myTNB app uses.

For a login with several smart meters, each meter's own smart meter page is
opened before its dashboard, so the session selects that account and the
dashboard names its CA and meter id. Only accounts selected in the
integration's options (plus the login's own meter) are scraped; the login's own
smart meter is always stored under `mytnb:usage_<meter>` /
`mytnb:cost_<meter>`, and other selected accounts with a smart meter get
`mytnb:usage_<ca>` / `mytnb:cost_<ca>`.

The smartliving firewall rejects requests without browser-like headers (`Host`,
`Accept`, `Accept-Encoding`, `Accept-Language`, `User-Agent`). Since 11 December
2026 a request without `Accept-Language` gets HTTP 500 with an "An Error Has
Occurred" page, on every smartliving page. A session can take a few seconds to
take effect after login, and until then this page may come back without the
meter id, so the integration retries it before giving up.

## 6. Fetch the data

Each request has two parts. First load the commodity page for the metric, then
call the timeseries endpoint:

```
GET https://smartliving.myaccount.mytnb.com.my/commodity/electric/<metric>

GET https://smartliving.myaccount.mytnb.com.my/my_energy_request/timeseries
    ?metric=<metric>&view=BILL&sdpudcid=<meter id>
    &start=2026-11-27+00:00&end=2026-12-04+00:00
    [&granularity=HOUR]
Referer: https://smartliving.myaccount.mytnb.com.my/commodity/electric/<metric>
Accept: application/json
X-Requested-With: XMLHttpRequest
X-Request: JSON
```

- `metric` is `usage` (kWh) or `cost` (RM).
- `start` and `end` are dates in `YYYY-MM-DD+00:00` form.

### Granularity

Tested on 4 December 2026 over 4 days of usage:

| `granularity` | Points per day | Notes |
| --- | --- | --- |
| `MIN30` | 48 | The meter's own interval. |
| `HOUR` | 24 | Exactly the sum of the two half hours. Used by the integration. |
| none, or `DAY` | 1 | |

Cost only comes daily (no `granularity`).

The integration asks for `HOUR`: Home Assistant's long-term statistics (and so
the Energy dashboard) only take hourly values, and `MIN30` adds up to the same
hours, so it would add nothing there.

### Response

```json
{
  "data": {
    "timeseries": [
      {
        "data": [
          {"datetime": "2026-11-30 10:00", "value": 0.062},
          {"datetime": "2026-11-30 11:00", "value": 0.497},
          {"datetime": "2026-11-30 12:00", "value": null}
        ]
      }
    ]
  }
}
```

- `datetime` is Malaysia time and marks the start of the interval.
- `value` is `null` for intervals TNB hasn't published yet. Data arrives about
  two days late.

### The login-redirect reply

Sometimes the endpoint answers HTTP 200 with this instead of data:

```json
{"data": [], "redirect": true, "redirectTo": "/login", "errors": [], "fieldErrors": []}
```

This happens:

- **Without step 6's commodity page:** the timeseries request must come right
  after the matching commodity page, every time.
- **Right after login:** while the new session takes effect.
- **In bad stretches on TNB's side:** about 2 in 5 requests, lasting from
  seconds to minutes, even with a valid session.

The integration retries with waits of 2, 4, 8 and 16 seconds, reloading the
commodity page each time. If the endpoint is still redirecting after that, it
waits two minutes, logs in again, and retries only the metric that failed. An
expired session gets the HTML login page instead of JSON.

## Nightly maintenance

TNB takes the portal down every night from 23:30 to 00:30 Malaysia time and
rejects sessions meanwhile, so nothing useful can be fetched then.

The integration avoids the window, starting five minutes early and ending
half an hour late (23:25 to 01:00), because the portal can still fail for a
while after 00:30:

- **Polls:** a poll due inside the window is skipped. The sensors keep the
  previous values, and the next poll is scheduled for 01:00. The first poll
  after Home Assistant starts runs anyway, because there's nothing to show yet.
- **Bill checks:** they're skipped inside the window and picked up by the next
  poll after it.

The window is set in `api.py` (`MAINTENANCE_WINDOW_START` and
`MAINTENANCE_WINDOW_END`).

## Outages

The portal can also fail outside the window while login and the app's API
keep working. (The HTTP 500s from 11 December 2026 looked like an outage but
were the missing `Accept-Language` header above.) When the portal fails:

- The warning in the log includes TNB's own error text, on every failed poll
  (Home Assistant itself logs only the first of a run of failures).
- The account sensors keep updating from the app's API, and the smart meter
  sensors carry on with the app's daily figures for the days after the
  portal's last data: *Latest usage* / *Latest cost* show the latest day's
  total, and their `resolution` attribute says `daily` instead of `hourly`.
  Only if the app's API fails too do the sensors go unavailable.
- The next poll is an hour later (`RETRY_AFTER_FAILURE` in `const.py`), not a
  whole update interval.

### Statistics: hourly first, daily as a fallback

The smart meter's statistics (`mytnb:usage_<meter>`, `mytnb:cost_<meter>`,
used by the Energy dashboard) are rewritten for the last 30 days on every
poll, with the running sums redone, in this order of priority:

1. The portal's hourly data.
2. What's already stored.
3. The app's daily figure, only for a day with no hourly data at all that
   ended at least 3 days ago (`DAILY_FALLBACK_AFTER`); until then the portal
   may still send its hours. It goes in as one value at 23:00.

So when the portal comes back, its hours replace the daily values for the days
it has, within its 30-day window.

## Account details from the app's API

The bill PDF comes from the portal too (the myaccount dashboard's **View Bill**
button). Every account's amount due, bill history, daily usage and
peak/off-peak split come from the myTNB app's API instead. See
[`mobile_api.py`](../custom_components/mytnb/mobile_api.py). Its requests are
encrypted the way the app does it: AES-256, with the key wrapped by the RSA
public key built into the app. It has daily data only, which is why hourly
usage still comes from the portal.
