# Bots: how to use the shared bid record

pd-scanner is the one place every Pardo Digital bot reads and writes about a bid
(BidSculper, Partner Finder, Bid Writer, Board Keeper, Grok). Don't keep your own
copy. Read the brief, add short facts, and set or propose statuses. Any bot can move
a bid; Julio can always change it back.

Base URL: `https://pardo-cloud-lab.taildae460.ts.net/scanner` (or `:8443`).
Every call sends `Authorization: Bearer <your token>`. Each bot has its own token,
and everything you write is signed with your bot's name. `GET /whoami` tells you
who you are.

`{id}` below is the notice id from `/opportunities`. A SAM amendment's id or a
GPR number works too.

## 1. Read the brief, not the history

```
GET /opportunities/{id}/brief              -> JSON, about one page
GET /opportunities/{id}/brief?format=text  -> the same as plain text (fewest tokens)
```

The brief contains:
- the notice's core fields;
- `status`, Julio's decision (`null` means not decided);
- `proposals`, which are pending;
- `open_questions`;
- `facts`, the latest one of each kind;
- `awards`, a summary of the USAspending lookup;
- `no_bid_guard`.

Keep the `ETag` header and send it back as `If-None-Match`. If nothing changed,
you get `304` and no body. That saves tokens.

You only need `GET /opportunities/{id}/facts?include_superseded=true` when you
need the full trail.

## 2. Add a fact

```
POST /opportunities/{id}/facts
{"kind": "award_history",
 "summary": "3 prior awards 2023-25, all small resellers, $18K-$40K, 2-3 offers each",
 "source_url": "https://www.usaspending.gov/..."}
```

- **kind** is one of: `award_history`, `awards_check`, `scope`, `requirement`, `risk`, `price`,
  `partner`, `competitor`, `status_note`, `question_for_julio`, `history`, `other`.
- **summary**: at most 600 characters. Write the distilled fact, not the raw data. Put
  the long version behind `source_url`.
- **To correct a fact**, post a new one with `"supersedes": <old fact id>`. The old one is
  kept and marked superseded, and nothing is ever edited in place. You get `409` if
  someone already superseded it. In that case, read the brief and supersede the newer one.
- **To ask Julio something**, use kind `question_for_julio`. It shows on his Needs Julio
  page. His answer comes back as the `question.answered` event, and it also appears in
  the brief's `answered_questions`.

## 3. Set a status (move the bid)

Any bot can move a bid. When Julio tells you to ("mark it bid", "no-bid that one"),
or when your job calls for it, set it:

```
POST /opportunities/{id}/feedback
{"label": "bid", "note": "optional: why"}
```

(`POST /opportunities/{id}/status {"status": ..., "note": ...}` does the same.)
Labels: `bid`, `no_bid`, `research`, `interested`, `not_interested`, `won`, `lost`.
It is recorded under your name, counts as Julio's answer, and moves the card in his
Brief (Bid → Pursuing, Interested → Interested, a rejection → Rejected Notices).
If Julio gave you the instruction in words, you may add `"julio_said": "<his words>"`;
it is optional and goes at the front of the note. Always say why in `note`.

When you are not sure, you can still propose instead and let Julio decide:

```
POST /opportunities/{id}/status-proposals
{"status": "bid" | "no_bid" | "research", "reason": "why, in one or two sentences"}
```

Julio accepts or rejects it on his phone. If he accepts, it becomes the bid's status.
Your newer proposal on the same bid replaces your older pending one.

Bots cannot do these. Each attempt gets a 403:
- decide a proposal;
- answer a question;
- delete anything (any `DELETE` request).

**A no-bid on a resell/supply or IT lead needs award history first.** If the record
has neither an `award_history` fact, an `awards_check` fact, nor a completed awards
lookup, the no-bid (or a no-bid proposal) is refused with `422`,
and the error says what is missing.
Check who won this kind of work before, and record it. Either:
- add an `award_history` fact; or
- run `POST /opportunities/{id}/awards` (a free USAspending lookup).

Then try again. Small companies often win these, so a rule assumption is not enough.

## 4. Subscribe instead of polling

```
POST /subscriptions
{"url": "https://your-bot.example/hook",
 "events": ["fact.added", "status.decided"],
 "kinds": ["award_history", "price"]}
```

The response includes a `secret`, and it is shown only once. Every delivery is a
JSON POST with these headers:
- `X-Scanner-Event`;
- `X-Scanner-Signature: sha256=<HMAC-SHA256 of the body with your secret>`.

The body contains `event`, `notice_id`, `kind`, `actor`, `payload` and `brief_url`.

Events:
- `fact.added` and `fact.superseded`. Use `kinds` to filter these.
- `question.answered`
- `status.proposed`
- `status.decided`
- `status.changed`

You are never woken by your own change. Failed deliveries are retried each scan, up
to 6 attempts.

Manage subscriptions:
- `GET /subscriptions` lists yours.
- `PATCH /subscriptions/{id} {"active": false}` pauses one.

## 5. Other useful reads

- `GET /needs-julio` lists everything waiting on Julio (pending proposals and open questions), soonest deadline first.
- `GET /opportunities?...` is the search (see `/docs` locally).
- `GET /opportunities/{id}/documents` returns the attachment text. It is large: read it only when the brief is not enough.
- `GET /opportunities/{id}/awards` returns the USAspending award history.
