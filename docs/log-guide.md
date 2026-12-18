# RubinTV log guide

What RubinTV writes to its log, and what to look for when something seems
wrong. For settings, health endpoints and deployment, see the
[operator guide](operator-guide.md).

Every line the app logs is an *event*: a dotted name such as
`poll.current.error` plus fields. The names are unique, so searching for one,
or for a prefix such as `poll.current`, finds exactly those lines. The
[catalogue](#catalogue) at the end lists every event; a test
(`tests/test_log_guide.py`) fails when the code logs an event this guide
doesn't list, or when the catalogue lists one the code no longer logs.

## Getting at the logs

In the cluster the app runs in the `rubintv-frontend` Deployment. Its pod
has an init container, so name the app's container:

```bash
logs() { kubectl -n rubintv logs deploy/rubintv-frontend -c frontend "$@"; }

logs --since=1h | grep -F poll.current      # one event, or one area
logs -f | grep -F ws.                       # follow live
logs --previous                             # the run before the last restart
```

**Format.** The image logs JSON (`RUBINTV_JSON_LOGS=true`), one object per
line, with `event`, `level` and `timestamp` (ISO 8601, UTC) plus the
event's own fields. Lines logged while serving an HTTP request also carry
its `request_id`, the same value returned in the response's `X-Request-ID`
header. An `error` line from a caught exception carries the traceback in
`exception`.

uvicorn's own lines are plain text, not JSON: its startup and shutdown
messages, and the traceback of an error no handler caught. That traceback
has no `request_id`; the request's `http.request` line, with `status` 500
and the exception's type in `error`, is logged just before it. uvicorn's
access log is switched off; the app logs each request as `http.request`
instead. So when using `jq`, read raw lines and skip the ones that aren't
JSON:

```bash
# Warnings and errors only
logs --since=1h | jq -cR 'fromjson? | select(.level == "warning" or .level == "error")'
# The loudest events: a quick way to see what a pod has been doing
logs --since=24h | jq -rR 'fromjson? | .event' | sort | uniq -c | sort -rn | head -20
# Requests that failed, or took over a second to answer
logs --since=1h | jq -cR 'fromjson? | select(.event == "http.request" and (.status >= 400 or .duration_ms > 1000))'
# Who sent the requests for one path, busiest first (a page or a script?)
logs --since=1h | jq -rR 'fromjson? | select(.event == "http.request" and (.path | endswith("/dates/2026-11-09"))) | [.forwarded_for // .client, .user_agent] | @tsv' | sort | uniq -c | sort -rn
# Everything logged for one request
logs --since=1h | jq -cR 'fromjson? | select(.request_id == "<id>")'
# Each error with its traceback
logs --since=1h | jq -rR 'fromjson? | select(.exception) | .timestamp, .event, .exception'
```

**Locally** the app logs in colour, one event per line, with the fields
after the name, e.g.
`2026-11-05T12:55:50.123456Z [warning  ] cache.disabled  dir=/scratch/v3 error=...`.
Set `RUBINTV_JSON_LOGS=1` to get the cluster's format.

**Levels.** `RUBINTV_LOG_LEVEL` sets the threshold, `INFO` by default.

| Level | Meaning |
|---|---|
| `trace` | Everything `debug` logs, plus uvicorn's own protocol tracing: each ASGI message, and websockets' line for every WebSocket frame and keepalive ping. Only for a problem in the WebSocket protocol itself. |
| `debug` | Per-frame detail, and routine requests (the kubelet's probes, the page's status poll); off by default. On a quiet pod the probes are most of it; much more while clients are connected and data arrives. See "Watching the data flow" in the operator guide. |
| `info` | Normal operation: startup steps, sweeps completing, clients connecting, each HTTP request. |
| `warning` | Something degraded or was refused; the app carries on. Worth reading. |
| `error` | An operation failed; usually with a traceback. The loop or request that failed is retried or abandoned, never the whole app. |

## When something looks wrong

**The pod restarts or never becomes ready.** Startup logs `startup.begin`,
`s3.pool.ready`, `cache.loaded` (or `cache.disabled`), then
`startup.complete`; readiness only flips at `poll.ready`, once every
location's first current-day poll has ended, whether or not it reached its
bucket. Read `logs --previous` for the last event before a crash.
`logging.level.unknown` points at a misconfigured setting. A pod with no
`RAPID_ANALYSIS_LOCATION` stops before its first event, with a traceback
that ends in a validation error naming that variable. `s3.client.error`
for every location, and no `s3.pool.ready`, means no location's S3 client
could be built (the AWS config holds none of their profiles, say): with
nothing to serve, the app doesn't start.

**No new images appear, or the page says S3 is unreachable.**
Each location is polled by loops of its own, and every `poll.` line says
which `location` it is about: one whose bucket can't be reached fails its
own polls and holds up no other location's.
`s3.client.error` means a location's S3 client couldn't be built, and its
`error` says why: most often its AWS profile is missing from the
deployment's config. `s3.pool.ready` lists such locations as `unavailable`.
The app serves the others, and the build is tried again every 30 s, so a
corrected config is picked up without a restart (`s3.client.created`
follows). Until then the location's polls fail as below and requests for
its images answer 503.
`poll.current.error` (with a traceback) means a location's current-day
poll can't list its bucket. It retries every cycle and logs the traceback
again once a minute while that goes on; `poll.current.recovered` follows
when a cycle gets through. `poll.current.slow` means a cycle
took over 5 s, an early sign of a degrading link. When all is well,
`poll.current.heartbeat` appears about once a minute with the keys listed
and the cycle times since the last one; if it stops appearing, the poll
loop isn't running.
`poll.current.stalled` means a cycle began and hasn't ended a minute later,
so nothing new is being found although the last cycle to finish was fine;
the page says "Poll stalled". The events around it say what the cycle is
waiting on, and `poll.current.resumed` follows if it gets going again.

**Past dates are missing, or the "loading history" notice stays up.** The
history sweep logs `poll.recent.start` / `poll.recent.done` (the last
`RUBINTV_RECENT_WINDOW_DAYS`), then `poll.historical.start` /
`poll.historical.done`, then `poll.historical.idle` once, when the notice
clears. `poll.historical.error` means the sweep failed and will retry in a
minute. A date opened on demand logs `poll.scan.error` if its listing
fails. A traceback ending in `TruncatedListingError` means the bucket
answered a listing with a page marked incomplete and no way to ask for the
rest: the listing is thrown away, as one that failed is, and tried again.
`poll.historical.dates_unlisted` means the listing of a camera's dates
left out dates that still hold objects; they are kept, and a camera that
logs it on every sweep has a listing the storage admins should look at.

**Dates or images disappeared.** `store.reconcile.stale` and
`store.reconcile.date_dropped` record entries and whole dates dropped
because a re-listing no longer found them in the bucket.
`admin.flush_historical` records an admin clearing the cache and index.

**A metadata table is empty or out of date.** Look for
`metadata.fetch.failed` (the file couldn't be read from S3, or isn't valid
JSON): with `cached: true` the page keeps the last good version, otherwise
its request is answered 503 and it says the metadata is unavailable. The
page loads metadata from `/metadata/{date}/changes`, so those `http.request`
lines show whether it asked, and how long the answer took. A slow answer
is a file being read from S3 for the first time: `metadata.fetch` gives its
size and how long the download and the parse each took, and
`metadata.compress` how long it then took to compress.

**Images don't load, or stop part way.** `proxy.miss` is an image
requested that isn't in the bucket; `proxy.s3.failed` is one S3 refused,
or didn't answer in time, and says which (the request is answered 502 or
504); `proxy.stream.broken` is a download that failed mid-way and couldn't
be resumed (`proxy.stream.resume` is one that was). The location and
Channels cards show thumbnails: `thumbs.miss` and
`thumbs.unreadable` are their equivalents, and `thumbs.built` says how long
each took to fetch and shrink.

**Live updates lag or stop for some viewers.** `ws.client.slow` means a
browser wasn't taking what it was sent, and its connection was closed (a
`ws.disconnect` follows); a page still there reconnects and fetches
everything again. `bus.subscriber.slow` means changes were dropped inside
the app, before reaching any browser.
`ws.pump.fan_out.error` means a change failed to reach subscribers.
`ws.connect` and `ws.disconnect` give the connection count as `total`.

**Cluster status or controls are stale.** `redis.disabled` at startup
means no Redis is configured: those panels stay empty. `redis.unavailable`
means Redis is configured but isn't answering; the app keeps trying, and
`redis.connected` is logged when it gets through (the Status page's Redis
line says which holds now). `redis.reader.error` is a reader stopped by
something other than the connection. `redis.keyspace.enabled` after startup
means Redis restarted. `redis.config_set.failed` means control values are
read back by poll alone, up to 10 seconds late.

**The night report is missing parts.** `nightreport.fetch.skip` and the
`nr_text.*` events name the items that were skipped and why.

**DDV doesn't load or hangs.** `subapp.skip` and `subapp.mount.failed`
say why DDV wasn't served. With it served, `ddv.worker.connected` shows the
analysis worker is attached; `ddv.job.dropped` and `ddv.worker.lost_job`
are requests that were lost. `ddv.worker.refused` is a worker connection
turned away because it came through the ingress: a real worker pointed at
the public address rather than the Service, or a user trying the path.

**Who did what.** Every admin action logs an `admin.*` event with the
`user` who made it. A refused one logs `admin.denied`; if every refusal
has `reason: no_user`, no login is reaching the app at all, which points at
the ingress rather than the admin list.

**Every admin action fails and pages never go live.** If the log fills
with `http.cross_site_refused` naming the app's own address as `origin`,
a proxy in front of the app is rewriting the `Host` header; set
`RUBINTV_TRUSTED_ORIGINS` (operator guide, "Requests from other sites").

## Catalogue

Grouped by area. Where an event is logged at two levels, both are given.

### Startup, shutdown and configuration

| Event | Level | Meaning |
|---|---|---|
| `startup.begin` | info | The app is starting; `site` and `version`. |
| `startup.complete` | info | Startup finished; the polls are running. |
| `shutdown.begin` | info | The app is shutting down. |
| `shutdown.complete` | info | Shutdown finished; the cache was written. |
| `shutdown.step.failed` | error | One step of the shutdown (`step`: `redis`, `websocket`, `polls`, `cache`, `thumbnails`, `metadata` or `s3`) raised; the traceback is in `exception`. The steps after it still ran. If the step was `cache`, the cache on disk is as the last scan left it. |
| `logging.level.unknown` | warning | `RUBINTV_LOG_LEVEL` isn't a level name; logging at `INFO` instead. |
| `http.request` | info / debug | One HTTP request: `method`, `path`, `status`, `duration_ms` (to the response headers) and `bytes` (before compression, except for a whole metadata document from `/metadata/{date}/changes`, which is kept compressed), and who sent it: `client` (the peer: in the cluster, the ingress or an in-cluster caller), `forwarded_for` (the `X-Forwarded-For` header, `null` without one) and `user_agent`. The access log; uvicorn's own is switched off. `debug` for routine traffic that succeeded: the kubelet's probes (user agent `kube-probe/`) and `/api/health/status`, which each open camera page polls every 5 s. Anything else, and any response of 400 or above, is `info`. A request that ended in an error no handler caught is logged with `status` 500, `bytes` `null` and `error`, the exception's type; uvicorn's plain-text traceback follows it. |
| `http.request.unhandled` | error | A request (`method`, `path`) raised an exception no handler caught, and was answered 500. The traceback is in `exception`, and the line carries the `request_id` the user was sent in the reply's `X-Request-ID` header. It follows the request's `http.request` line; uvicorn then logs the same traceback again in plain text, without the id. |
| `http.cross_site_refused` | warning | A request was refused (HTTP 403) because a browser sent it for a page on another origin: a post, or a WebSocket handshake (`kind` is `http` or `websocket`). `origin` is the page's origin, `path` what it asked for, `method` the HTTP method (`null` for a WebSocket) and `user` the logged-in user whose browser sent it. A stray one is another site's page at work in that user's browser; the app's own pages being refused, all with the app's address as `origin`, means a proxy is rewriting `Host`: see `RUBINTV_TRUSTED_ORIGINS` in the operator guide. |

### S3 clients

| Event | Level | Meaning |
|---|---|---|
| `s3.client.created` | info | An S3 client for a `location` and `role` (`default` or `poller`) and its `endpoint`. |
| `s3.client.error` | error | A `location`'s client for a `role` couldn't be built; `error` says why (a profile missing from the AWS config, mostly). The location is unavailable and the others are served. Logged as the trouble starts and when its cause changes; the build is tried again every 30 s. |
| `s3.pool.ready` | info | The clients are built: for every one of `locations` but those listed as `unavailable`. |
| `s3.client.closed` | info | A client closed at shutdown. |

### Current-day polling

The current day's prefixes are listed every `RUBINTV_POLL_INTERVAL_SECONDS`
(1 s by default), each location's by a loop of its own. Every line here
but `poll.ready` and `day.rollover` carries the `location`.

| Event | Level | Meaning |
|---|---|---|
| `poll.current.start` | info | A location's current-day poll started; the `day` and the `prefixes` it lists. |
| `poll.current.heartbeat` | info | Every 60 cycles while polling, so about once a minute: the `cycles` it covers, their shortest, mean and longest time (`cycle_seconds_min`, `cycle_seconds_mean`, `cycle_seconds_max`), and `keys_last_cycle`. A cycle has no line of its own, and nor do its listings unless they changed something (`poll.scan`). Its absence means the loop isn't running. |
| `poll.current.slow` | warning | A cycle took longer than 5 s (`cycle_seconds`); logged on entering the slow state. The page shows an "S3 slow" notice. |
| `poll.current.error` | error | A cycle failed, nearly always S3 unreachable; traceback attached. `fault` says which side it was on: `s3` for the bucket (its endpoint can't be reached or timed out, it refused the request, the location has no client, or a listing was cut short), `app` for an error in the app's own code. The location's pages show "S3 unreachable" for either, and the poll retries every cycle. Logged as the failures begin and then once a minute while every cycle goes on failing, with how long that has been (`failing_seconds`). |
| `poll.current.recovered` | info | A cycle reached S3 again after `failed_seconds` of failing ones. |
| `poll.current.stalled` | error | A cycle has been running for over 60 s (`running_seconds`) and hasn't finished, so today's index is no longer following the bucket; `last_poll_age_seconds` is how long since a cycle last succeeded. Logged once per stall, by a watchdog that looks every 10 s. The page shows "Poll stalled". |
| `poll.current.resumed` | info | A stalled cycle ended after `cycle_seconds`, and the poll carries on. |
| `poll.loop.exited` | error | One of the poll loops ended while the app was running: `task` names it (`poll-current-`, `poll-previous-` or `poll-historical-` and its `location`, or `poll-watchdog`, which has no location), with a traceback if it raised. A loop is meant to run until shutdown, and nothing starts it again: what it did has stopped (for a current-day loop the location's "Last poll" age only grows) until the pod is restarted. |
| `poll.ready` | info | Every location's first current-day poll has ended (failed and stalled ones count); the pod reports ready from here. |
| `day.rollover` | info | The observing day changed at 12:00 UTC (`from_`, `to`). Logged once, by the first location's poll to notice. |

### History

Startup lists the last `RUBINTV_RECENT_WINDOW_DAYS` first, so recent dates
are browsable within seconds, then sweeps the whole bucket: for each
camera, one listing of the dates it has, then a listing of each date,
newest first. The full sweep
repeats every 12 hours, and the recent window is re-listed every
`RUBINTV_RECENT_REFRESH_SECONDS` (2 hours) in between. The previous
observing day is re-listed every `RUBINTV_PREVIOUS_DAY_REFRESH_SECONDS`
(2 minutes), since movies, late analysis and metadata rewrites go on
landing in it after rollover. Neither the recent window nor the full
sweep touches the current day or the previous one: each has its
own, faster poll. Every location runs all of this on its own, and the
lines below carry the `location`. A sweep that fails is retried from the
camera it failed on.

| Event | Level | Meaning |
|---|---|---|
| `poll.recent.start` | info | Listing the recent window: `cameras` still to do, `days`. |
| `poll.recent.done` | info | The recent window is listed: `events` found, the `listings` made, and the `pass_seconds` it took, which here includes fetching each camera's recent metadata. |
| `poll.recent.refresh` | info | A periodic re-listing of the recent window finished: `events` found, the `listings` made, and the `pass_seconds` it took. |
| `poll.recent.error` | error | A periodic re-listing failed; retried at the next one. |
| `poll.previous.refresh` | debug | The previous day was re-listed: the `day`, `keys` listed and `cycle_seconds`. A listing that changed the index also logs `poll.scan` (scope `day`). |
| `poll.previous.error` | error | Re-listing the previous day failed; traceback attached. Retried at the next one. |
| `poll.historical.start` | info | The full sweep started: `cameras` still to do. |
| `poll.historical.done` | info | The full sweep finished: `events` found, the `listings` made (one per date, and one per camera for its dates), and the `sweep_seconds` it took. |
| `poll.historical.idle` | info | The location's history is complete for the first time since startup or a rescan; its "loading history" notice clears. |
| `poll.historical.error` | error | The recent pass or the sweep failed; traceback attached. Retried after 60 s from the camera it failed on, and the loading notice stays up meanwhile. |
| `poll.historical.rescan` | info | A rescan was requested (by an admin flush) and starts now. |
| `poll.historical.dates_unlisted` | warning | The listing of a `camera`'s dates left out `unlisted` dates the index holds, and `still_there` of them turned out to hold objects when listed themselves. Those are kept; the rest were empty and dropped (each logs `store.reconcile.date_dropped`). Not logged when every date left out was empty, which is the ordinary case of dates deleted from the bucket. |
| `poll.scan` | info / debug | One listing: `scope` (`day`, `recent`, `historical`, `on-demand` or `push`), `location`, `prefix`, `keys` and `slices_touched`. `info` when it changed the index. One that changed nothing is logged, at `debug`, only when made on demand: the loops make theirs by the hundred (the current day has one per camera every second, a recent pass one per camera per day), and each loop's own line counts them (`poll.current.heartbeat`, `poll.previous.refresh`, `poll.recent.done`, `poll.recent.refresh`, `poll.historical.done`). |
| `poll.scan.error` | error | Listing a date opened on demand failed. |
| `poll.scan.empty_cached` | debug | A date opened on demand is already known to be empty, so it isn't listed again. |
| `poll.reconcile.deferred` | debug | A listing of a `date` wasn't used to drop anything, because a push source added to the date after the listing began and the listing may not have seen it. The date's next listing does the dropping. |
| `poll.push` | info | A push source reported objects written and the index changed: `events` reported, `slices_touched`. Not logged until a push source is built; the app only lists its buckets today. |
| `poll.push.error` | error | A push source reported an object removed and listing its date again (`prefix`) failed; traceback attached. The next recent pass or full sweep lists the date. |
| `poll.metadata.warm.error` | error | Preloading a camera's metadata failed. Harmless: it loads when first viewed. |
| `metadata.preloaded` | info | After the recent window is listed, a camera's newest `dates` (up to `RUBINTV_METADATA_PRELOAD_DAYS`) have their metadata loaded, so the first table view is fast. |

### Index and reconciliation

| Event | Level | Meaning |
|---|---|---|
| `store.apply` | debug | A listing that changed the index: `events` seen and `changes` published. A listing that changed nothing isn't logged. |
| `store.reconcile.stale` | info | A re-listing no longer found some of a date's entries in the bucket; they're dropped (`entries`, with a summary per kind). Logged before the drop. |
| `store.reconcile.date_dropped` | info | Every entry for a date is gone, so the date leaves the calendar. |
| `store.reconcile.dry_run_enabled` | warning | `RUBINTV_RECONCILE_DRY_RUN` is on: entries deleted from the bucket are reported but stay listed. |

### Disk cache

The index is cached under `RUBINTV_CACHE_DIR` (the `/scratch` PVC by
default) so a restart is warm. A cache that can't be read or written, or a
volume that has stopped answering, also shows on the Status page ("Cache
unreadable", "Cache not writable", "Cache not responding").

| Event | Level | Meaning |
|---|---|---|
| `cache.loaded` | info | A warm start: `location_cameras` and `date_slices` read from the cache. |
| `cache.disabled` | info / warning | No cache, so every start is cold. A `warning` (with the `error`) means the directory couldn't be created; an `info` line follows it, and is the only line when no directory is configured. The `info` line's `reason` says which of the two it was. |
| `cache.load.skip` | warning | A cache file couldn't be read and was skipped; its dates come from the next listing. |
| `cache.load.unconfigured` | info | At startup, `slices` in the cache belong to `cameras` (each `location/camera`) the config no longer has, and weren't loaded. The files stay on the volume. |
| `cache.load.empty` | info | At startup, `slices` in the cache held nothing (an older version could write one) and weren't loaded, so their dates aren't on the calendar. The files stay on the volume. |
| `cache.written` | info | A `location`'s cache was written after its full sweep. |
| `cache.write.failed` | warning | Writing one cache file failed (disk full, say); the app carries on. |
| `cache.write.stalled` | warning | The cache volume hasn't taken a write within `waited_seconds` (5 s for the `slices` a scan changed, 60 s for the `rewrite` after a full sweep; `what` says which). Scans stop waiting for it and carry on, so the pages stay live, but the cache falls behind until it finishes: a restart meanwhile would start from an older index. A volume that has hung, not failed, looks like this. |
| `cache.write.resumed` | info | A stalled write finished after `write_seconds`, and what queued behind it is being written. |
| `cache.write.error` | error | A cache write raised something other than a file error; traceback attached. The scan that asked for it carries on. |
| `cache.delete.failed` | warning | Removing one cache file failed. |
| `cache.cleared` | info | An admin flush deleted the cache's `files`. |
| `cache.clear.failed` | warning | One file couldn't be deleted during a flush. |

### Metadata

| Event | Level | Meaning |
|---|---|---|
| `metadata.fetch` | info / debug | A metadata file (`location`, `camera`, `date`) was read from S3 because it is new or was rewritten: its `rows` and `bytes`, the `requests` it took (a file over 4 MiB is read as 2 MiB ranges, several at once), and where the time went: `s3_ms` to download it, `parse_ms` to parse it and work out what changed. `info` when it took a second or more, `debug` otherwise. A file that hasn't changed costs one HEAD and logs nothing. |
| `metadata.compress` | info / debug | A metadata document was gzipped to be sent whole (`location`, `camera`, `date`): `bytes` in, `gzipped_bytes` out, `duration_ms`. Once per version of a file, the first time a page opens that night (or as it is preloaded); later pages are sent the kept copy and nothing is logged. `info` when it took a second or more. |
| `metadata.fetch.failed` | warning | A metadata file (`location`, `camera`, `date`) couldn't be read from S3 or parsed (`error`). With `cached: true` the last good version is served instead; otherwise the request is answered 503. Either way the next request tries again. |

### Image proxy

| Event | Level | Meaning |
|---|---|---|
| `proxy.miss` | info | A requested image wasn't found, by its expected name or by listing its `prefix`; answered 404. |
| `proxy.nr_plot.miss` | info | A requested night-report plot wasn't in the bucket; answered 404. |
| `proxy.s3.failed` | warning | An S3 call for an image, a thumbnail or a night-report plot failed before any of it was sent: `call` (`get_object`, `list_objects_v2`, or `read` of a thumbnail's frame), `bucket`, `key` (the prefix, for a listing), `error` (S3's own code, such as `AccessDenied` or `SlowDown`, or the exception's type when S3 didn't answer, such as `ReadTimeoutError` or `EndpointConnectionError`), `detail` and the `status` answered: 504 for a timeout, otherwise 502. One line per request, so many at once for one bucket point at its endpoint; if it is down, that location's poll is failing too (`poll.current.error`). |
| `proxy.stream.resume` | info | A download broke mid-way and was resumed from `offset`. |
| `proxy.stream.broken` | warning | A download broke mid-way and couldn't be resumed (too many retries, or the object changed since it began); the browser's download is cut short. |
| `thumbs.built` | info | A card's thumbnail was made from a frame (`location`, `camera`, `channel`, `date`, `seq`): `bytes` shrunk to `thumb_bytes`, taking `fetch_ms` to get from S3 and `shrink_ms` to resize. Once per frame; later requests are served from memory. |
| `thumbs.miss` | info | A thumbnail was asked for a frame that isn't in the bucket under `prefix`; answered 404. |
| `thumbs.unreadable` | warning | A frame (`key`) couldn't be decoded to make a thumbnail, or is larger (in bytes or in pixels) than a thumbnail is made from (`error`); the browser is redirected to the full-size frame. The frame isn't fetched again for five minutes, though each request for its thumbnail in that time still logs this. |

### WebSocket

| Event | Level | Meaning |
|---|---|---|
| `ws.connect` | info | A browser connected; `total` connections, and the `user` whose browser it is (the login the ingress passes on; `null` without one). `conn` identifies the connection on its later lines. |
| `ws.disconnect` | info | A browser disconnected; `total`, the connection's `user`, and its `frames_sent` and `bytes_sent`. |
| `ws.client.slow` | warning | A browser's (`user`) send queue was full (`queued` messages) when one of `type` was to be added: a client that has stalled or gone without closing. Its connection is closed with code 1013, so a page still there reconnects and fetches everything again. |
| `ws.pump.fan_out.error` | error | A change couldn't be sent to subscribers; the pump carries on with the next. |
| `background.task.exited` | error | A task meant to run for the life of the process (`task`) has ended, though nothing stopped it: `error` and the traceback say what it raised (`error` is `null` if it simply returned). For `ws-bus-pump`, no page is sent another live update until the pod is restarted. |
| `ws.frame.recv` | debug | A request from a browser: `subscribe` or `unsubscribe`. |
| `ws.frame.sent` | debug | A frame sent: `type`, `bytes`. A connection with nothing else to carry is sent a `heartbeat` every 20 s, which is how a page tells a quiet night from a dead socket. |
| `bus.subscriber.slow` | warning | An internal subscriber's queue was full, so a change was dropped for it. |

### Redis (cluster status and controls)

Redis is optional. Without it the cluster-status panels stay empty and
admin controls answer 503. Two readers use it, `readback` (control values)
and `detectors` (cluster status); each connects by itself and, when it
can't read, tries again after 1 s, doubling to 30 s, for as long as the app
runs. A long outage is therefore one `redis.unavailable` per reader, then
one `redis.connected`.

| Event | Level | Meaning |
|---|---|---|
| `redis.connected` | info | Every reader is reading Redis at `url` (any password masked as `***`): at startup, and each time after an outage. |
| `redis.disabled` | warning | No Redis configured (`RUBINTV_REDIS_URL` or `RA_REDIS_HOST`), or the URL isn't one (`error`). Nothing is retried. |
| `redis.unavailable` | warning | Reader `reader` can't reach Redis (`error`), at startup or later. It keeps trying; this is logged once, not at every try, and again only if the failure changes. |
| `redis.keyspace.enabled` | info | Keyspace notifications were off (`was` is what the server held) and have been turned on. Expected once at startup; later it means Redis restarted and lost the setting. |
| `redis.config_set.failed` | warning | Keyspace notifications couldn't be read or turned on (a managed Redis may forbid it), so control values are read back by the 10-second poll alone. Logged once. |
| `redis.reader.error` | error | A reader (`readback` or `detectors`) was stopped by something other than the connection, such as a reply it can't use; traceback attached. It is restarted like any other failure, and logged once. |
| `redis.readback.seed` | info | On each (re)connect, the configured controls' current `*_READBACK` values were read: `found` of `keys` had one, and `readbacks` maps each found key to its value. `found: 0` with controls set means the analysis side isn't writing readbacks. |
| `redis.readback.change` | info | The analysis side wrote a readback: `key` (a `*_READBACK`) now holds `value`. `via` is `event` (a keyspace notification) or `poll` (found by the 10-second read; the notification was lost). A control sent from the Admin page (`admin.control.set`) with no matching change after it was never acknowledged. |
| `redis.readback.gone` | info | A readback `key` the Admin page was showing no longer exists in Redis (deleted, expired, or flushed), so it is no longer shown. |
| `redis.detector.seed_failed` | warning | A detector status stream couldn't be read on connect (its key holds something other than a stream); it is left out until the next connect. |
| `redis.detector.bad_payload` | warning | A detector status entry wasn't a JSON object and was ignored. |
| `redis.set` | info | A control value was written (`key`). |
| `redis.flushdb` | warning | The whole Redis database was flushed by an admin. What the app held of it goes too: Cluster Status and the Admin page's readbacks are empty until Redis is written to again. |
| `redis.detector.seed_start` | debug | Seeding detector status from the latest stream entries. Set `DEBUG` to trace cluster status end to end. |
| `redis.detector.seed_entry` | debug | One stream's latest entry read. |
| `redis.detector.seed_empty` | debug | A stream had no entries. |
| `redis.detector.seed_publish` | debug | Seeded status published to browsers. |
| `redis.detector.seed_nothing` | debug | Nothing to seed. |
| `redis.detector.live_entry` | debug | A new entry arrived on a stream. |
| `redis.detector.live_publish` | debug | Updated status published to browsers. |
| `redis.detector.apply` | debug | An entry applied to a detector set (`workers`). |
| `redis.reader.reconnect` | debug | A reader that failed tries again after `backoff_seconds`. |

### Admin actions

Each logs the authenticated `user` (`admin.denied`: whoever asked).

| Event | Level | Meaning |
|---|---|---|
| `admin.control.set` | info | A site-wide control `key` was set to `value` (from a menu, the free-form box or the witness-detector box). |
| `admin.control.rejected` | warning | A control write for a `key` that isn't allowed (outside the control namespace, or a `*_READBACK`) was refused (400). |
| `admin.reset_head_node` | warning | A head-node reset was requested. |
| `admin.restart_workers` | warning | A detector `set`'s workers were asked to restart. |
| `admin.flush_historical.request` | warning | A flush of the cache and index was requested. |
| `admin.flush_historical` | warning | The flush happened (`slices_removed`); a full rescan follows. |
| `admin.flush_historical.skipped` | warning | A flush was asked for while the rescan from an earlier one was still running, and nothing was done: it would have emptied the index again and started the load over. The Admin page says so. |
| `admin.flush_redis.request` | warning | A flush of the whole Redis database was requested. |
| `admin.denied` | warning | An admin request was refused (403). `reason` is `no_user` (no `X-Auth-Request-User` reached the app; `user` is `null`) or `not_admin` (signed in, but not on the site's `admin_for` list); also the `path`. |

### Night report

| Event | Level | Meaning |
|---|---|---|
| `nightreport.fetch.skip` | warning | A night-report text file (`key`) couldn't be read or parsed and was left out. |
| `nr_text.invalid_item` | warning | A text item failed validation and was left out; `errors` says why. |
| `nr_text.shape_date_mismatch` | debug | A report's file is in the old (object) or new (list) format but its date says it should be the other; it's read anyway. Every report written today is one of these (the old format is still what is written), so it is not a warning. |
| `nr_text.skip_old_item` | warning | An old-format item of a kind that can't be converted was left out. |
| `nr_text.unsupported_top_level` | warning | A report file is neither a list nor an object (`kind`), so it has no items. |

### Frontend and sub-apps

| Event | Level | Meaning |
|---|---|---|
| `spa.mounted` | info | The web app is served from `dir` under `prefix`, as instance `env`. |
| `spa.skip` | info | No web-app build; the API is served alone. Normal in local development. |
| `spa.index_without_head` | warning | The build's `index.html` has no `</head>`, so the deployment settings couldn't be added and the web app won't route. A broken build. |
| `subapp.mounted` | info | A sub-app (`ddv` or `exp_checker`) is served at `path`. |
| `subapp.skip` | info / warning | A sub-app isn't served: `info` when it's disabled or not built (normal locally), `warning` when the DDV build is incomplete. |
| `subapp.mount.failed` | warning | A sub-app failed to mount (`error`); the rest of the app is unaffected. |

### DDV broker

DDV's browser clients send jobs that the broker relays to the analysis
worker pod.

| Event | Level | Meaning |
|---|---|---|
| `ddv.worker.connected` | info | A worker connected. Without one, DDV jobs queue. |
| `ddv.worker.disconnected` | info | A worker disconnected. |
| `ddv.worker.refused` | warning | A worker connection was refused (HTTP 403) because it came through a proxy; `headers` lists the proxy headers found and `user` is the login, if any. Workers must connect to the Service directly. |
| `ddv.worker.lost_job` | warning | A worker disconnected mid-job; that job is lost. |
| `ddv.worker.send_failed` | warning | A job couldn't be sent to a worker, which has gone. The job goes back to the head of the queue. |
| `ddv.client.connected` | info | A browser connected. This and every line logged while serving that browser carry its `user` (the login the ingress passes on; `null` without one). |
| `ddv.client.disconnected` | info | A browser disconnected; its queued jobs are dropped. |
| `ddv.client.send_failed` | info | A result couldn't be sent because the browser had left. |
| `ddv.job.queued` | info | No worker was free, so a job was queued (`depth`). |
| `ddv.job.started` | info | A job was sent to a worker. |
| `ddv.job.unclaimed` | info | A result arrived for a browser that had gone. |
| `ddv.job.dropped` | warning | The queue was full (512 jobs, or 32 MiB of them), so a job was dropped: the oldest one of the browser (`client_id`) with the most waiting. `depth` and `bytes` are what the queue holds afterwards. |
