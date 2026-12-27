"""Constants for the Tenaga Nasional integration."""

from datetime import timedelta

DOMAIN = "mytnb"

CONF_SMARTMETER_URL = "smartmeter_url"
CONF_DEVICE_ID = "device_id"
# The CAs (account numbers) to track; absent means every account on the login.
CONF_ACCOUNTS = "accounts"
CONF_UPDATE_INTERVAL_HOURS = "update_interval_hours"
# Set once the "accept TNB's new Terms & Conditions" repair has been raised
# for the entry, so it is raised only once.
CONF_TERMS_NOTICE = "terms_notice_2026_12"
ISSUE_ACCEPT_TERMS = "accept_terms"

# TNB publishes data roughly two days late, so frequent polling gains
# nothing; four fetches a day picks up each newly published batch while
# keeping login traffic low. Configurable via the integration's options.
DEFAULT_UPDATE_INTERVAL_HOURS = 6

# How far back each refresh looks; statistics imports are incremental, so
# this only needs to comfortably cover TNB's ~2-day data publication lag.
FETCH_WINDOW = timedelta(days=30)
# After the smart meter portal fails, poll again this soon instead of waiting
# for the full update interval; a successful poll goes back to the interval.
RETRY_AFTER_FAILURE = timedelta(hours=1)
# While the portal is down, a day still missing from the smart meter's
# statistics this long after it ended is filled in from the app's daily
# usage, as one value at 23:00. Hourly detail for that day is then lost for
# good (imports never revisit an hour), so short outages are left for the
# portal to fill in once it's back.
DAILY_FALLBACK_AFTER = timedelta(days=3)

# A login page without the SSO form usually means a wrong password, but TNB
# also serves form-less error/WAF pages now and then. A reauth stops polling
# until the user acts, so a running entry only asks for one after this many
# polls in a row see it; earlier ones fail and retry like any other error.
CREDENTIALS_FAILURES_BEFORE_REAUTH = 3

CURRENCY_MYR = "MYR"

# Latest-bill fetching. Bills are issued monthly: from a chosen day of the
# month (clamped to its last day) the bill is checked daily until a bill dated
# no more than NEW_BILL_GRACE before that day is in, then not until next month.
CONF_BILL_ENABLED = "bill_enabled"
CONF_BILL_DAY = "bill_day"
CONF_BILL_TIME = "bill_time"
DEFAULT_BILL_ENABLED = True
DEFAULT_BILL_DAY = 1
NEW_BILL_GRACE = timedelta(days=7)
DEFAULT_BILL_TIME = "09:00:00"
