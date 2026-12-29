# Billing: Square checkout for hosted pro

Only for the hosted agent-kit Cloud. The SDK and self-hosted servers are free and unlimited, and stay so: without
the settings below the server has no prices, no checkout, no sweep, and every `/v1/billing` route answers 404.

Customers pay on Square's hosted checkout page; card data never reaches the server. Square is the source of truth: a
webhook only says what to look up, the server reads the payment, subscription and invoice back from Square, and the
worker sweeps every hour for anything a lost webhook did not say. The card statement shows Rising Sun's Square
business name. Prices are in `PLANS` in `server/app/plans.py` (placeholders until set).

## Settings

Set on both the api and the worker container. Billing is on only when all of them are there.

| Setting | |
|---|---|
| `SQUARE_ENVIRONMENT` | `sandbox` or `production`. Sandbox is refused when the webhook or public URL is on the public site, however written. |
| `SQUARE_ACCESS_TOKEN` | the Square application's access token |
| `SQUARE_LOCATION_ID` | the location that takes the payments |
| `SQUARE_PLAN_VARIATION` | the subscription plan variation for pro, monthly, at the price in `PLANS` |
| `SQUARE_WEBHOOK_KEY` | the webhook subscription's signature key |
| `SQUARE_WEBHOOK_URL` | exactly as registered with Square: `https://<host>/v1/billing/square` |
| `AGENTKIT_SALES_OPEN` | `1` to sell. A switch apart from the credentials (below). |
| `AGENTKIT_PUBLIC_URL` | where checkout returns to; default `https://agentkit.eudaimonia.win` |

Subscribe the webhook to `payment.*`, `refund.*`, `subscription.*`, `invoice.*` and `dispute.*` events. The one
Square account is shared with other products: events that match none of our own checkouts are ignored.

## Routes (admin key)

- `GET /v1/billing`: state (`none`, `active`, `ending`, `past_due`, `unpaid`, `ended`, `refunded`, `disputed`),
  `until`, a `pay_url` for an overdue invoice, and, while on sale, the price and the statement note.
- `POST /v1/billing/checkout`: the address of a Square checkout page. Paying there, never this call, gives pro.
- `POST /v1/billing/cancel`: stop renewing; pro stays until the end of what was paid for.

`PATCH /v1/support/tier` cannot change the tier, and billing never reads `plan_metadata`: its state is in the
`billing_accounts` and `billing_payments` tables.

## What changes the plan

- A completed checkout payment of exactly the `PLANS` price in USD gives pro. Another amount or currency does not
  count and raises an alarm. A payment id counts once, for one org.
- A failed renewal keeps pro for 14 days with a link to pay; then the subscription is cancelled and the org is free.
- A refund of the checkout payment, or a refunded renewal, takes pro back and cancels the subscription.
- A dispute (chargeback), from its webhook or the hourly sweep, raises an alarm, ends pro and cancels the
  subscription.
- A paid checkout whose subscription cannot be found keeps pro for 31 days. The server keeps looking at every sweep
  and raises an alarm after 30 minutes. Cancelling then is remembered: the subscription is cancelled when found.
- Billing raises only a free org to pro and takes back only the pro it gave: a tier set with `set-tier` stays.

Alarms are log lines at ERROR that start with `BILLING ALARM:`; send those to the operator.

## Sandbox test

On a staging host (never the public site), with a Square sandbox application and the settings above:

1. Buy: `POST /v1/billing/checkout`, pay with a sandbox test card. The tier is `pro` within seconds (webhook) or the
   hour (sweep).
2. Renew: in the sandbox, move the subscription to its next billing date; `GET /v1/billing` shows the new `until`.
3. Fail: renew with a declining test card; the state is `past_due` with a `pay_url`, and `unpaid` (free) after 14 days.
4. Cancel: `POST /v1/billing/cancel`; the state is `ending` and pro stays until `until`.
5. Refund: refund the payment in the Square dashboard; the org is free and the subscription cancelled.

## Opening and closing sales

Open: set `AGENTKIT_SALES_OPEN=1` on the api and the worker, and restart them. Close: remove it and restart. Closed,
checkout answers 403 and the price is not shown; the worker closes every unpaid checkout page within a minute; those
who already pay are still followed, renewed, refunded and cancelled as before.

## Going back a version

Going back to a release before billing, with the settings still on the server: the settings are ignored, nothing is
sold or shown, and webhooks answer 404 (Square retries, then gives up). The tables stay, and a later upgrade picks
the customers up again at the next sweep. Plans that were paid stay as they were set, so check renewals and refunds
in the Square dashboard while on the older version. Going back never opens sales: only `AGENTKIT_SALES_OPEN=1`
does, and only in a version that has this page.
