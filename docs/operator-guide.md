# RubinTV Operator Guide

How to run, configure, and operate the rebuilt RubinTV server.

## What it is

A single-replica FastAPI app that indexes telescope data products from S3
and serves them to a React SPA over REST + WebSocket. It is **read-only**
against S3; data is written by external pipelines.

It learns of new objects by listing the buckets. Each location has loops
of its own: one lists the current day over and over, a cycle every second
or two, one the previous day every two minutes, and one the older dates on
a slower round (the `RUBINTV_*_SECONDS` settings below). The index is held
in memory and records which objects exist, not what is in them. When a
listing changes it, the pages showing that camera and date are told so over
the WebSocket and fetch the new state over REST. Cluster status and control
readbacks, which come from Redis, are the exception: those messages carry
their data.

[design/00-overview.md](../design/00-overview.md) is the plan the app was
first built from. It has not been kept in step with the code, and the note
at its head lists the main differences. This guide and the
[log guide](log-guide.md) describe the app as built.

## Configuration

All runtime config is environment variables. The app itself reads the
`RUBINTV_`-prefixed ones below (see [.env.example](../.env.example)); the
container entrypoint reads a second, unprefixed set for the sub-app builds it
runs at pod start (next table). The cameras/locations/channels themselves come
from the YAML at `RUBINTV_MODELS_PATH`. The app also reads a `.env` file in
the directory it is started from; a variable set in the environment wins
over the file.

| Variable                      | Default                    | Purpose                                                       |
| ----------------------------- | -------------------------- | ------------------------------------------------------------- |
| `RAPID_ANALYSIS_LOCATION`     | none (required)            | Deployment site name (set by the Rapid Analysis environment; note: **not** `RUBINTV_`-prefixed). It picks the locations the app serves and the `admin_for` list that applies. Without it the app stops at startup; local development sets `local` in `.env`. The Rapid Analysis codes `SUMMIT`, `BTS`, `TTS` and `USDF` are read as the sites `summit`, `base`, `tucson` and `usdf-k8s`. A value that names no site in the models file's `bucket_configurations` stops the start too. `local` is not a sandbox: it serves the same four USDF locations as `usdf-k8s`, from the real buckets. |
| `RUBINTV_PATH_PREFIX`         | `/rubintv`                 | URL prefix everything is served under: API, WebSockets, sub-apps, SPA. One image serves any prefix (the SPA is told its prefix as `index.html` is served), so set it per deployment, e.g. `/rubintv-dev` for summit dev. Normalised to a leading `/` and no trailing slash; `""` serves at the root. When it is unset, `SAFIR_PATH_PREFIX` is used if that is set: the Phalanx chart sets it to the path its ingress routes, so the app follows the chart's prefix with no second setting. `RUBINTV_PATH_PREFIX` wins when both are set. |
| `RUBINTV_INSTANCE_ENV`        | `prod`                     | `prod` or `dev`. `dev` shows the "Development instance" strip and points `{dev}` link templates at the `-dev` services. Set it on every dev deployment: nothing else tells a dev instance from prod (summit dev runs the same site on the same host). Local, CI and test sites are flagged by `RAPID_ANALYSIS_LOCATION` regardless. |
| `RUBINTV_MODELS_PATH`         | packaged copy              | Validated cameras/locations/channels config. Unset = the copy shipped in the `lsst.ts.rubintv.models` package; set to override with an on-disk file. |
| `S3_ENDPOINT_URL`             | unset                      | Fallback S3 endpoint for a location with no `endpoint_url` in the models YAML (**not** `RUBINTV_`-prefixed; the name the Phalanx chart sets). A location's own endpoint wins. |
| `RUBINTV_CACHE_DIR`           | `/scratch`                 | PVC dir for the warm-start cache. A missing dir is created; one that can't be (no PVC) leaves the app without a cache, and the log says so (`cache.disabled`). A dir that is there but can't be written stays in use: each write warns and the Status page reports it. Set the variable empty (`RUBINTV_CACHE_DIR=`) to run with no cache. |
| `RUBINTV_REDIS_URL`           | unset                      | Redis for detector/admin live updates. Unset = built from `RA_REDIS_HOST` if that is set, else disabled. |
| `RA_REDIS_HOST` / `RA_REDIS_PASSWORD` / `RA_REDIS_PORT` | unset / unset / `6379` | Rapid Analysis Redis as the Phalanx chart supplies it (**not** `RUBINTV_`-prefixed; password from a secret). Used only when `RUBINTV_REDIS_URL` is unset. |
| `RUBINTV_POLL_INTERVAL_SECONDS` | `1.0`                    | Pause between current-day poll cycles. The next cycle starts this long after the last one ended, so the period is this plus the time a cycle takes: between one and two seconds on a pod at the default. Must be above zero. |
| `RUBINTV_RECENT_WINDOW_DAYS`  | `30`                       | Cold start scans this many recent observing days per camera before the full back-catalogue sweep. `0` = full sweep only. |
| `RUBINTV_PREVIOUS_DAY_REFRESH_SECONDS` | `120`             | Re-scan the previous observing day this often, for what lands after rollover (final movies, analysis catching up, metadata rewrites): one listing per camera. `0` = only with the recent window. |
| `RUBINTV_RECENT_REFRESH_SECONDS` | `7200`                  | Re-scan the recent window this often between full sweeps (recent dates are mutable). The window leaves out the current day and, while the previous-day refresh is on, the previous one: each has a faster loop. `0` = only with the 12h full sweep. |
| `RUBINTV_RECENT_KNOWN_DAYS`   | `5`                        | Each recent pass also re-scans this many of a camera's newest dates *with data* outside the window (from its calendar), so rarely-observing cameras stay fresh. `0` = window only. |
| `RUBINTV_METADATA_PRELOAD_DAYS` | `3`                      | Cold start pre-fetches `metadata.json` for this many recent dates per camera. `0` = on demand only. |
| `RUBINTV_RECONCILE_DRY_RUN`   | `false`                    | Log what reconciliation *would* remove from the index without removing it. Stale entries stay while set. |
| `RUBINTV_SPA_DIST`            | unset                      | Built SPA dir to serve. Unset (dev) = Vite serves the SPA.    |
| `RUBINTV_DDV_PATH`            | unset                      | Built DDV web app dir (Vite `dist`). Unset = `/ddv` not mounted. |
| `RUBINTV_EXP_CHECKER_ENABLED` | `false`                    | Mount the `exp_checker` sub-app at `/exp_checker`. In the image this also makes the entrypoint install it (see below). |
| `RUBINTV_EXP_CHECKER_MODULE`  | `lsst.ts.exp_checker`      | Import path of the exp_checker package (must expose `create_app()` or an `app`). |
| `RUBINTV_TRUSTED_ORIGINS`     | unset                      | Extra origins (`https://host[:port]`, comma-separated) whose pages may post to the app and open its WebSockets. Needed only behind a proxy that rewrites `Host`; see "Requests from other sites". |
| `RUBINTV_FRAME_ANCESTORS`     | unset                      | Extra origins (`https://host[:port]`, comma-separated) whose pages may show the app in a frame. Pages on the app's own hostname always may; see "Requests from other sites". |
| `RUBINTV_WITNESS_DETECTOR_KEY` | `RUBINTV_CONTROL_WITNESS_DETECTOR` | Redis control key the admin "Witness Detector" box writes to. |
| `RUBINTV_RESET_HEAD_NODE_KEY` | `RUBINTV_CONTROL_RESET_HEAD_NODE` | Redis control key the admin "Reset Head Node" button writes to. |
| `RUBINTV_RESET_HEAD_NODE_VALUE` | `1`                      | Value written to that key to trigger the reset.               |
| `RUBINTV_CONSDB_URL`          | unset                      | ConsDB query endpoint. In-cluster: `http://consdb-pq.consdb:8080/consdb/query` (no auth). **Unset = the observing guide is disabled** and hidden from the nav. |
| `RUBINTV_CONSDB_TOKEN_FILE`   | unset                      | File holding an RSP bearer token (`read:image` scope) for `RUBINTV_CONSDB_URL`. Only for an endpoint behind Gafaelfawr, i.e. local dev (see [Running the guide locally](#running-the-guide-locally)); in-cluster leave unset. A missing or empty file is logged and treated as no token. |
| `RUBINTV_GUIDE_INSTRUMENTS`   | `["lsstcam"]`              | JSON list of ConsDB instruments (`cdb_<name>` schemas) the guide builds blocks for. |
| `RUBINTV_GUIDE_SINCE`         | `2025-04-01`               | Earliest day_obs the guide sweeps.                            |
| `RUBINTV_GUIDE_POLL_INTERVAL_SECONDS` | `60`               | How often the guide asks ConsDB for exposures newer than its last. |
| `RUBINTV_GUIDE_MAX_GAP_MINUTES` | `15`                     | Longest pause between exposures of one program that keeps them in one block. |
| `RUBINTV_GUIDE_PAGE_SIZE`     | `50000`                    | Rows per ConsDB query during the sweep.                       |
| `RUBINTV_ZEPHYR_TOKEN_FILE`   | unset                      | Zephyr Scale API token file. Set = block descriptions refresh from the `BLOCK` project daily; unset = the snapshot bundled in the package is served. |
| `RUBINTV_ZEPHYR_URL`          | `https://api.zephyrscale.smartbear.com/v2` | Zephyr Scale Cloud API root.                  |
| `RUBINTV_ZEPHYR_PROJECT_KEY`  | `BLOCK`                    | Jira project holding the BLOCK-T test cases (Zephyr) and the plain BLOCK issues (Jira). |
| `RUBINTV_JIRA_TOKEN_FILE`     | unset                      | Jira credential file: base64 of `email:api-token`, the form of nightlydigest's `jira-api-token` secret, which deployments copy. Set = plain `BLOCK-123` programs are named by their Jira issue summaries, refreshed daily. |
| `RUBINTV_JIRA_URL`            | `https://rubinobs.atlassian.net` | Jira Cloud site.                                         |
| `RUBINTV_BLOCK_NAMES_REFRESH_SECONDS` | `86400`            | Zephyr and Jira refresh cadence.                              |
| `RUBINTV_LOG_LEVEL`           | `INFO`                     | Level of the app's log events: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, in upper or lower case. `WARN` and `FATAL` are read as `WARNING` and `CRITICAL`, and `TRACE` as `DEBUG`. A value that is none of these is reported on stderr at start and `INFO` is used. `run_rubintv` gives uvicorn's own logger the same level unless it is passed `-l`. |
| `RUBINTV_JSON_LOGS`           | `false` (dev), `true` (img)| JSON logs in production.                                      |
| `RUBINTV_GIT_SHA` / `RUBINTV_GIT_DATE` | set in the image  | The commit the image was built from and its date, written in when the image is built (CI passes them as build args). The Admin page shows them. Not for a deployment to set. |

### The cameras and locations file

The YAML is checked whole when the app starts, and a fault stops the
start with a `ConfigError` that names the item: a pod with a bad file
never serves. What is refused:

- a key nothing reads, at the top level or in any location, camera,
  channel, mosaic tile, cluster-status set or admin menu. A misspelt
  key is the usual cause (`endpointurl`, `text_color`); the legacy
  spellings the old app used (`bucket_name`, `color`, `mediaType`) are
  still read. The old app's keys for its picture buttons are refused
  with the rest, since no page draws them: `logo`, `text_shadow`,
  `icon` and `extra_buttons` anywhere, and `text_colour` on a location
  or camera (a channel's is still read);
- a key written twice in one mapping, which YAML would settle by keeping
  the last;
- two locations, cameras, channels of one camera, cluster-status sets or
  admin menus of one name;
- a name that isn't defined: a camera in a location's groups, a location
  in a site's `bucket_configurations` list, a camera's `metadata_from`
  (which may chain, but not in a circle), a mosaic tile's channel, a
  `primary_channel`;
- a site whose list is empty, or an `admin_for` entry that isn't a list;
- a location, camera or channel name that isn't lower-case letters,
  digits, `_` or `-`, or that is a word the app's own URLs use (`admin`,
  `status`, `mosaic`, `current` and the like);
- a colour that isn't `#rgb`, `#rrggbb` (with or without alpha) or
  `rgb()`/`rgba()`, and a mosaic `mediaType` other than `image` or
  `video`.

The file is checked for every site, not only the one the pod runs as,
so a mistake in another site's entries stops this one too. The top-level
`metadata_columns` and `locked_columns` maps are the exception: a camera
name there that no camera has is skipped.

### Container entrypoint

The image's entrypoint, [scripts/start.sh](../scripts/start.sh), builds the
DDV web app and installs exp_checker at container start (so a pod restart
picks up new commits of their repos without an image rebuild), then launches
the app. These variables are read by that script, not by the app, and are
set in the deployment's pod spec. Sub-app failures are non-fatal: the app
comes up without the sub-app and logs why.

| Variable                | Default                                          | Purpose                                                       |
| ----------------------- | ------------------------------------------------ | ------------------------------------------------------------- |
| `DDV_DEPLOY_BRANCH`     | unset                                            | Branch of the DDV repo to build. **Unset = no DDV build**, so `/ddv` is not mounted. Names a branch of `DDV_REPO` (the web app), not of the analysis service. |
| `DDV_REPO`              | `https://github.com/ugyballoons/rubintv-ddv`     | Repository the DDV web app is cloned from. Its charting library, rubin-charts, is a git dependency in the app's lockfile and needs no setting here. |
| `DDV_BASE_HREF`         | `RUBINTV_PATH_PREFIX` + `/ddv/`                  | URL path the DDV build is served under (baked into the build). Bookended by `/`. The default follows the app's prefix; override only if DDV is served elsewhere. Where the app takes its prefix from `SAFIR_PATH_PREFIX`, the build does too. |
| `DDV_CLIENT_WS_ADDRESS` | `RUBINTV_PATH_PREFIX` + `/ws/ddv`, no leading `/` | WebSocket path baked into the DDV client, relative to the page's host; the client appends `/client`. The default follows the app's prefix. |
| `DDV_BUILD_DIR`         | `/app/ddv-build`                                 | Scratch dir for the clone and build. `RUBINTV_DDV_PATH` (set in the image to `$DDV_BUILD_DIR/ddv/dist`) must point inside it. |
| `DDV_BUILD_TIMEOUT`     | `600`                                            | Seconds allowed for the clone + build before it is abandoned and the app starts without `/ddv`. |
| `EXP_CHECKER_REF`       | `main`                                           | Branch or tag of `lsst-sitcom/rubin_exp_checker` to install when `RUBINTV_EXP_CHECKER_ENABLED` is true. |
| `EXP_CHECKER_DIR`       | `/app/exp-checker-src`                           | Where that clone lands; its `python/` tree is put on `PYTHONPATH`. |
| `EXP_CHECKER_INSTALL_TIMEOUT` | `600`                                      | Seconds allowed for that clone and the install of its dependencies before they are abandoned and the app starts without `/exp_checker`. |
| `RUBINTV_HTTP_PORT`     | `8080`                                           | Port uvicorn listens on. Not `RUBINTV_PORT`: a Kubernetes Service named `rubintv` injects `RUBINTV_PORT=tcp://...` into every pod in the namespace, so that name is deliberately ignored. |

## Observing guide (ConsDB)

`/guide` is a port of the RubinTV Guide timeline: every science program's
run of exposures drawn as a block per observing night. It needs
`RUBINTV_CONSDB_URL`. On startup the app sweeps `cdb_<instrument>.exposure`
from `RUBINTV_GUIDE_SINCE` in `RUBINTV_GUIDE_PAGE_SIZE` pages (the page
shows "Sweeping ConsDB…" until it catches up), then polls for newer
exposures every `RUBINTV_GUIDE_POLL_INTERVAL_SECONDS`. The grouped blocks
are persisted under `RUBINTV_CACHE_DIR/guide/` so a restart is warm (a
cache in an older release's format is skipped, logging
`guide.cache.skipped`, and swept afresh; a directory that can't be created
there, such as the default `/scratch` on a pod without the PVC, means no
cache, after a single `guide.cache.disabled` warning); a ConsDB outage keeps
serving the last blocks with a warning pill.

The ConsDB pods accept in-cluster traffic from any namespace, so the
in-cluster URL needs no secret. The block descriptions come from two
places, because science programs are recorded under two kinds of key in
the `BLOCK` Jira project. `BLOCK-T123` is a Zephyr Scale test case, named
from Zephyr; without a Zephyr token the bundled snapshot is used.
Zephyr's test-case list leaves some test cases out (archived ones, it
seems), so the refresh also asks for each missing `BLOCK-T` key on its
own, about 60 extra requests a day. `BLOCK-123` is a Jira issue, named by
its summary from Jira's search API with an Atlassian API token; without
one, the ones observed so far are named from a temporary list in
[blocknames.py](../python/lsst/ts/rubintv/data/blocknames.py)
(`INTERIM_ISSUE_NAMES`) that the first Jira refresh overrides. The two
are different blocks despite the similar numbers (`BLOCK-365` is the
generic survey-imaging block, `BLOCK-T365` a field survey), so neither is
given the other's name.

A few programs belong with a test case recorded under another key, and the
guide draws them with it: mistyped ones (`BLOCK-487` for `BLOCK-T487`, a
fixed list, `KNOWN_TYPOS` in
[blocknames.py](../python/lsst/ts/rubintv/data/blocknames.py)) and Zephyr
test executions recorded as the program (`E13304`, `BLOCK-E8024`). With a
Zephyr token, the service checks the guide's programs every minute for
executions it hasn't seen and looks each up in Zephyr once, logging
`blocknames.executions.resolved` (or `blocknames.executions.failed`, to be
retried on the next check).

The tokens are read once at startup, so restart the pod after replacing a
secret. The first refresh runs straight away and logs
`blocknames.zephyr.connected` or `blocknames.jira.connected` for each
token that works, or `blocknames.refresh.failed` (with `source` and, for
example, `Zephyr HTTP 401`) for one that doesn't; one failing source
doesn't stop the other. The lines name the Jira site and the account the
token acts as (for Zephyr also when it expires). They also give
`token_sha256`, the first 12 hex digits of the token's SHA-256, so you can
confirm the pod loaded the new secret:
`printf %s "$TOKEN" | sha256sum | cut -c1-12`.
`blocknames.zephyr.disabled` or `blocknames.jira.disabled` means that
source has no token at all. `blocknames.jira.credential_unrecognised`
means the Jira file doesn't hold base64 of `email:api-token` (a bare API
token, say), so Jira will refuse it.

### Guide log events

Everything the guide logs; `grep -F guide.` or `grep -F blocknames.` finds
it in the pod's log.

| Event | Level | Meaning |
|---|---|---|
| `guide.enabled` | info | The guide is on: the `consdb_url` and the `instruments` it sweeps. |
| `guide.disabled` | info | No `RUBINTV_CONSDB_URL`, so no guide. |
| `guide.cache.loaded` | info | A warm start for an `instrument`: the `blocks` and `last_exposure_id` read from the cache. |
| `guide.cache.skipped` | info | The cache is from an older release or another `RUBINTV_GUIDE_SINCE`, so the instrument is swept afresh. |
| `guide.cache.load_failed` | error | The cache file couldn't be read (traceback attached); a cold start. |
| `guide.cache.disabled` | warning | The cache directory couldn't be created (`dir`, `error`), so the guide runs without a cache. Logged once. |
| `guide.cache.write_failed` | warning | Writing the cache failed (`path`, `error`); retried after the next poll. |
| `guide.page` | debug | A page of `rows` read from ConsDB. |
| `guide.swept` | info | An `instrument`'s first sweep caught up (`blocks`, `exposures`) and "Sweeping ConsDB…" clears. |
| `guide.consdb.error` | warning | A ConsDB query failed (`error`, e.g. `ConsDB HTTP 401`). The page shows it, keeps serving the last blocks, and the next poll retries. |
| `guide.poll.error` | error | A poll failed unexpectedly (traceback attached); retried at the next interval. |
| `token.unreadable` | warning | A token file (`path`) couldn't be read, so what it gates runs without it: the ConsDB token, the Zephyr token or the Jira credential. |
| `blocknames.zephyr.connected` | info | A Zephyr refresh worked: `count` test cases, and the token's identity. |
| `blocknames.jira.connected` | info | A Jira refresh worked: `count` issues, and the account. |
| `blocknames.zephyr.disabled` | info | No Zephyr token: `BLOCK-T` names come from the bundled snapshot. |
| `blocknames.jira.disabled` | info | No Jira credential: plain `BLOCK-n` names come from `INTERIM_ISSUE_NAMES`. |
| `blocknames.jira.credential_unrecognised` | warning | The Jira credential isn't base64 of `email:api-token`, so Jira will refuse it. |
| `blocknames.refresh.failed` | warning | One source's refresh failed (`source`, `error`). Its names stay as they were; the other source carries on. |
| `blocknames.refresh.empty` | warning | A source answered with no names. Treated as a failure, so the names aren't blanked. |
| `blocknames.refresh.error` | error | A refresh failed unexpectedly (traceback attached); retried at the next refresh. |
| `blocknames.executions.resolved` | info | Test executions newly linked to the test case each ran (`count`, `total`). |
| `blocknames.executions.failed` | warning | Looking up a test execution (`key`) failed; it and the rest wait for the next check, a minute later. |
| `blocknames.executions.error` | error | A round of execution lookups failed unexpectedly (traceback attached); retried a minute later. |

### Running the guide locally

The in-cluster URL only resolves inside Kubernetes. On your own machine,
point the app at the ConsDB endpoint a Rubin Science Platform (RSP)
publishes instead. That endpoint sits behind Gafaelfawr, so it needs a
token:

1. **Get a token.** On the USDF dev RSP, open
   <https://usdf-rsp-dev.slac.stanford.edu/auth/tokens/> and create a token
   with the `read:image` scope, which is the scope the ConsDB ingress
   requires. Save it to a file only you can read, e.g. `~/.lsst/rsp_token`
   with `chmod 600`. A token only works on the RSP that issued it: a
   usdf-rsp-dev token gets a 401 from the production RSP
   (`usdf-rsp.slac.stanford.edu`), and the reverse.

2. **Check the token** before starting the app. This prints the latest
   LSSTCam day_obs the endpoint holds:

   ```sh
   curl -sS -X POST https://usdf-rsp-dev.slac.stanford.edu/consdb/query \
     -H "Authorization: Bearer $(cat ~/.lsst/rsp_token)" \
     -H "Content-Type: application/json" \
     -d '{"query": "SELECT max(day_obs) FROM cdb_lsstcam.exposure"}'
   ```

   A good token returns `{"columns":["max"],"data":[[20261101]]}` or similar.
   A 401 means no token, or a token from a different RSP; a 403 means the
   token lacks the `read:image` scope.

3. **Configure the app.** Put these in `.env` in the directory you start the
   backend from (the repo root; copy [.env.example](../.env.example)), or
   export them in that shell:

   ```sh
   RUBINTV_CONSDB_URL=https://usdf-rsp-dev.slac.stanford.edu/consdb/query
   RUBINTV_CONSDB_TOKEN_FILE=~/.lsst/rsp_token
   RUBINTV_CACHE_DIR=./cache
   ```

   The app expands the `~` itself, so it works in `.env` too.
   `RUBINTV_CACHE_DIR` is optional but keeps the swept blocks (under
   `cache/guide/`) between restarts.

4. **Start the backend** as usual (see [Running](#running)); the startup log
   should not show `guide.disabled`. The first start with an empty cache
   sweeps every exposure since `RUBINTV_GUIDE_SINCE`, a few hundred thousand
   rows for LSSTCam, and `/guide` shows "Sweeping ConsDB…" with a running
   count until it catches up. Later starts load the cache and fetch only
   newer exposures. For a quicker first sweep, set `RUBINTV_GUIDE_SINCE` to
   a recent date.

No VPN or sshuttle tunnel is needed: the RSP is public HTTPS, unlike the
USDF S3 endpoints. The dev RSP's ConsDB is a replica, so it can lag
production; the `max(day_obs)` query above shows how far it goes. To read
production ConsDB instead, use a token from
<https://usdf-rsp.slac.stanford.edu/auth/tokens/> and
`https://usdf-rsp.slac.stanford.edu/consdb/query`.

Block descriptions need none of this, because the bundled snapshot is
served when `RUBINTV_ZEPHYR_TOKEN_FILE` is unset. To refresh them from
Zephyr locally, set it to a file holding a Zephyr Scale API token (from your
Jira profile: Zephyr API Access Tokens). To name the plain `BLOCK-123`
programs too, set `RUBINTV_JIRA_TOKEN_FILE` to a file holding base64 of
your Atlassian email address and an API token (from
<https://id.atlassian.com/manage-profile/security/api-tokens>), joined by
a colon. With them in `$EMAIL` and `$TOKEN`:

```bash
printf %s "$EMAIL:$TOKEN" | base64 > ~/.lsst/jira_credential
chmod 600 ~/.lsst/jira_credential
```

## Health & readiness

These are under the path prefix like everything else the app serves. They
are shown here with the default, `/rubintv`: put the deployment's own
prefix in its place. A probe sent to `/api/health/ready` with no prefix
gets a 404 on any deployment that has one. The one path answered outside
the prefix is a bare `/`, which redirects to `{prefix}/`.

- `GET /rubintv/api/health/live` — process is up (liveness probe).
- `GET /rubintv/api/health/ready` — 200 once **every location's first
  current-day poll** has ended; 503 before that. Use as the k8s readiness
  probe so traffic is not routed to an empty store. A poll that failed
  counts, and so does one that has stalled: a location whose bucket can't
  be reached doesn't keep the app from serving the others. (The Phalanx
  chart probes `/` instead: see "How Phalanx deploys this".)
- `GET /rubintv/api/health/status` — `{ ready, historical_loading }`.
  `historical_loading` is true until the first full back-catalogue scan
  finishes; the SPA shows a non-blocking "still loading" affordance.
  It also reports the current-day poll: `s3_healthy`, `s3_slow` and
  `s3_last_cycle_seconds` describe the last cycle to finish (slow is over
  5 s, a threshold that is not a setting), `poll_stalled`
  is true when the cycle now running has gone over a minute without
  finishing, and `last_poll_age_seconds` is how long ago a cycle last
  succeeded. Once that is over 30 s old a page says so, in amber beside
  the current day's date ("as of HH:MM:SS UTC · 40 s ago"); while it is
  recent the page shows no time. A tab that was out of view stops asking
  for the status, so on coming back it asks at once and is not called
  late for the time it was away. Each location is polled by
  loops of its own, so `locations` gives these, and `historical_loading`,
  for each one, and that is what a page on a location shows: a bucket the
  server can't reach, or that is slow to answer, is that location's
  trouble and holds up no other. The top-level fields sum them, the worst
  of each, for a page with no location in view. `redis` reports the Redis
  readers: `configured`, `connected`, how long that has held
  (`changed_age_seconds`) and how long ago Redis last answered
  (`read_age_seconds`, a few seconds at most while connected).
- `GET /rubintv/api/health/cache` — what the disk cache holds, for the Status page,
  and `problems` with the volume: `not_responding` (a write, or this
  endpoint's check of the dir, hasn't returned), `unreadable` (the cache dir
  or the index in it can't be listed) and `not_writable` (the last write
  failed, or the server's user may not write there). The app only reads the
  cache at startup, so none of these shows on the data pages: the Status
  page is where to look, and the cost is a next start from an older index,
  or a cold one. The check is a few calls on the dir and is waited on for
  10 s. Sizing the entries stats every cached file, which takes seconds on
  the PVC and up to a minute while a sweep is writing to it, so the sizes
  are measured every five minutes and served with `entries_age_seconds` in
  between (`null`, with no entries, until the first sizing finishes). A
  slow sizing is not reported as a problem.

## Startup behaviour (cache warming)

- **With a PVC** (mounted at `RUBINTV_CACHE_DIR`, default `/scratch`): the store loads cached per-date
  slices on startup and serves immediately, then reconciles against S3 in
  the background. The cache is **never** trusted as truth — every load is
  reconciled by a real scan. Corrupt or version-mismatched slices are
  skipped and rebuilt.
- **Without a PVC**: a full S3 scan runs at startup. Config and live data
  are served right away; history streams in as it loads.

A PVC write failure mid-run is non-fatal — caching is best-effort.

A location whose S3 client can't be built, most often because its AWS
profile is missing from the mounted config, doesn't stop the app: the
other locations are served, and that one's pages say its S3 is
unreachable and its images answer 503. The log names it
(`s3.client.error`), and the build is tried again every 30 s, so
correcting the config needs no restart. Only when no location's client
can be built does the app fail to start.

## Redis (optional)

If neither `RUBINTV_REDIS_URL` nor `RA_REDIS_HOST` is set, detector
status and admin control-readback live updates are disabled with a logged
warning. The rest of the app serves S3 data normally — there is no silent,
total degradation.

A Redis that is configured but not answering, at startup or later, is
retried for as long as the app runs: after 1 s, doubling to 30 s, so one
that comes back is picked up within half a minute and no restart is needed.
Until then the Cluster Status and Admin pages say that Redis isn't
answering and since when: the cluster picture is drawn back, the Admin
page's values are labelled "Last read" and its controls are disabled. The
Status page has a Redis pill and the time Redis last answered. A connection
that goes silent without closing is given up after 15 s.

`*_READBACK` values reach the Admin page two ways. Keyspace notifications
deliver a change at once; the app turns them on itself (it adds `K$` to the
server's `notify-keyspace-events`, on connect and whenever it finds them
off, since the setting is lost when Redis restarts), so the server needn't
set them. And every 10 s the app reads `K_READBACK` outright for every menu
key and the witness-detector key, which catches a change whose notification
was lost and drops a value whose key has gone.

The head node acknowledges an AOS pipeline by its full name: sent `DANISH`,
it writes `AOS_DANISH` as the readback (`AOS_FAM_DANISH` for the FAM menu).
A menu's `readback_prefix` in the models file says what is put in front, and
the Admin page takes it off, so "Current" shows `DANISH` and the menu marks
that item. A readback without the prefix, such as the head node's
`REJECTED_BETWEEN_PAIR!`, is shown as written.

Cluster status is only written when it changes, so each set on the Cluster
Status page shows when it last did. That age is the producer's: a set that
is merely quiet and one whose producer has stopped look the same apart from
it, as the producer sends no heartbeat.

Admin writes are confined to the `RUBINTV_CONTROL_` namespace (plus any
configured key outside it), and a `*_READBACK` key is refused wherever it
sits: those are the analysis side's to write. The Admin page's free-form
box writes to the namespace as V2's did: the typed key is prefixed (unless
typed in full) and uppercased, with anything but letters, digits and `_`
turned to `_`, and the value uppercased with spaces collapsed to `_`. Its menus send a value as soon as it's picked, also as
V2's did, and every box reports its own send. Each write is logged as an
`admin.control.set` with the user, key and value. A send the analysis side
never acknowledges shows in the log as an `admin.control.set` with no
`redis.readback.change` for that key after it.

## Shutdown and restarts

On SIGTERM uvicorn, the server the app runs in, stops accepting
connections and closes the open WebSockets itself, with code 1012
("service restart"); the app has no close of its own. It then waits up to
20 s for requests in flight and cancels any still running. Only after that
does the app's own shutdown run: it stops the Redis readers and the task
that feeds the WebSockets, cancels the background pollers, writes the
whole cache to the PVC (if there is one) and closes the S3 clients.
`shutdown.begin` and `shutdown.complete` in the log mark that last part.

The cache write at shutdown is every slice, thousands of small files, and
it comes after the wait above, so the pod's termination grace period has
to cover both. A pod killed before it finishes loses little: slices are
also written as scans change them, each file is written whole or not at
all, and whatever the next start loads is reconciled against S3.

A restart is not seamless. There is one replica, and its replacement
serves nothing until the start script has finished (with DDV enabled the
DDV build runs before the app binds its port, and may take up to
`DDV_BUILD_TIMEOUT`) and the cache has loaded. Where the old pod is stopped
before the new one starts, as it must be when the cache volume can be
mounted by one pod at a time, all of that is downtime. Pages reconnect by
themselves once the new pod answers, and refetch what they show.

## Admin access

The caller is identified by the `X-Auth-Request-User` header that
Gafaelfawr's ingress sets from the login session. A request without that
header is never an admin.

Who is an admin comes from `admin_for` in `models_data.yaml`: the entry
for the site that `RAPID_ANALYSIS_LOCATION` names is copied into every
location's `admin_users`. `"*"` means any authenticated user, and is
honoured as written: base and tucson are open this way, summit and USDF
name their admins. A site with no entry has no admins.

The Admin page's actions need a site admin (in any location's list):
`POST /api/admin/controls/set` (e.g. the AOS Pipeline menu),
`/api/admin/witness-detector`, `/api/admin/reset-head-node`,
`/api/admin/flush-historical` and `/api/admin/flush-redis`. So does
`/api/detectors/{set}/restart`, which no page offers: the Cluster
Status page's "Restart Workers" buttons are hidden from everyone.
`GET /api/admin/status` reports `is_admin` and the `user` so the
frontend can disable these controls and say why; the endpoints are
gated regardless.

A refused request logs `admin.denied` with the `user` and a `reason`:
`no_user` means no login reached the app (look at the ingress),
`not_admin` means the user isn't in `admin_for`.

The header is trusted because the only route in from outside is the
chart's GafaelfawrIngress, which requires a login over the whole path
prefix and overwrites any `X-Auth-Request-User` a client sends. Anything
that reaches the pod's Service directly from inside the cluster bypasses
Gafaelfawr: it could set the header itself, or read the app with no login
at all. The app can't tell such a caller from the ingress, so the
deployment has to keep it out. The chart needs a NetworkPolicy on the
frontend pod that admits port 8080 only from the ingress pods (those
labelled `gafaelfawr.lsst.io/ingress: "true"`, the rule other Phalanx
applications carry) and from the chart's own DDV worker pods. The app is
embargoed and not publicly reachable; there is no other auth layer.

### Requests from other sites

The login is a cookie, and a browser sends it with every request for the
app, whichever page makes the request. Gafaelfawr turns away cross-origin
requests that a browser asks leave for first (CORS preflights) from
anywhere outside the Science Platform, but passes the ones a browser
sends unasked, a form post or a WebSocket handshake, and
[leaves those to the app](https://gafaelfawr.lsst.io/user-guide/cors.html).
Unchecked, a page on any other site could post an admin action, or open
the WebSocket, through the browser of a logged-in user who opened it.

So the app refuses what a browser marks as coming from another origin:

- any request that isn't a `GET`, `HEAD` or `OPTIONS`, with a 403;
- any WebSocket handshake, also with a 403.

The browser's `Sec-Fetch-Site` header decides it; without one, the
`Origin` header must name the `Host` the request was sent to. A page can
set neither. The test is the exact origin, so a page on another host of
the same domain (`*.stanford.edu`, `*.lsst.codes`) is refused too. A
request with neither header is not from a browser (a script with a token,
`curl`) and passes. A DDV worker passes too: it sends an `Origin` built
from the address it connects to, which is its `Host`. Each refusal logs
`http.cross_site_refused` with the `origin`, the `path` and the `user`.
This covers the sub-apps as well.

It can't tell the app's pages from those of another application served
on the same hostname, as the Science Platform's other applications are
unless the platform gives them subdomains of their own.

If the app's own pages are refused (every admin action fails and no page
goes live), something in front of the app rewrites `Host`. The ingress
doesn't. Put the address users type, as `https://host`, in
`RUBINTV_TRUSTED_ORIGINS`.

The app's pages can be shown in a frame only by a page on the app's own
hostname (`Content-Security-Policy: frame-ancestors 'self'`), so another
site can't lay the Admin page under its own and have an admin click
through to it. LOVE, which embeds `?headerless` views, is served from the
same hostname as RubinTV on the Science Platform
(`summit-lsp.lsst.codes/love` at the summit) and so is let through. If a
display that embeds RubinTV from another hostname shows an empty frame,
add that page's origin to `RUBINTV_FRAME_ANCESTORS`.

### DDV workers

DDV's analysis workers connect to `{prefix}/internal/ddv/worker`
(`/rubintv/internal/ddv/worker` by default) and are handed the jobs that
browsers send; what a worker replies is shown to the browser that asked.
Workers must connect straight to the pod's Service from inside the cluster
(`ws://rubintv:8080/...`, as the chart's worker script does), never through
the ingress.

The path is under the prefix, so the ingress routes it like any other. The
app therefore refuses a worker connection that came through a proxy: one
whose handshake carries `X-Forwarded-For`, `X-Forwarded-Host`, `X-Real-IP`,
`Forwarded` or `X-Auth-Request-User`, which the ingress adds and a caller
beyond it can't remove. The caller gets an HTTP 403 and the app logs
`ddv.worker.refused` with the headers found and the `user`. A logged-in
user's browser, or a script holding their token, can't register as a
worker.

As with the admin header, this does not stop a pod inside the cluster that
reaches the Service directly. If a real worker is refused, something sits
between it and the Service: point it at the Service itself.

## Running

Dev (with `RAPID_ANALYSIS_LOCATION=local` in `.env`, as
[.env.example](../.env.example) has it):

```sh
uv run uvicorn lsst.ts.rubintv.main:app --reload    # backend on :8000
cd web && npm run dev                        # SPA on :5173, proxies /api,/ws
```

Production (container serves API + SPA from one process):

```sh
docker build -t rubintv .
docker run -p 8080:8080 -e RAPID_ANALYSIS_LOCATION=summit rubintv   # container listens on 8080
```

The container starts the app with `run_rubintv`. Its `--host` (default
`0.0.0.0`) and `--port` (default 8000; the entrypoint passes 8080) are
flags only, with no environment variable behind them. It runs one worker
process and can't be given more: the index is in that process's memory.
`-l/--log-level` sets uvicorn's own logger; the app's events follow
`RUBINTV_LOG_LEVEL`.

## Branch model

Work flows through three long-lived branches, matching the TSSW
convention:

- `tickets/DM-NNNNN` — one branch per unit of work, cut from `develop`.
  Opens a PR into `develop` for review.
- `develop` — the integration branch. Ticket PRs merge here after review;
  this is where features accumulate between releases.
- `main` — the release branch and the repo default. `develop` merges into
  `main` via a reviewed PR, and the merge commit is tagged (see Releasing
  below) to cut a production version.

`main` is protected by a GitHub *ruleset* (Settings → Rules → Rulesets),
not the file-based config in the repo. The ruleset requires a PR with at
least one approval, blocks force-pushes and deletion, and lets admins
bypass in a break-glass situation. GitHub is the source of truth for the
active rules: the payload the ruleset was created from is not kept in the
repository. Applying or changing the default branch and the ruleset both
require repo **admin**; `maintain` (which most contributors have) cannot.

## Releasing

The git tag is the single source of truth for the version — no files are
edited to cut a release:

```sh
git tag -a v3.1.0 -m "RubinTV 3.1.0"
git push origin v3.1.0
```

Everything else follows from the tag automatically:

- setuptools_scm derives the package version (`3.1.0`) from it and writes
  `_version.py`, which is what `__version__` (and the Admin page) report.
- The tag push triggers CI's image build, which passes the computed version
  plus the commit sha/date as build args; the image lands at
  `ghcr.io/lsst-ts/rubintv-v3:v3.1.0` (the docker tag is the git ref name).
  Every image CI builds, from a tag or a branch, is also pushed as
  `sha-<short commit>`.
- Untagged commits self-describe as dev versions (`3.1.1.dev5+g<sha>`), so
  ticket-branch images are always distinguishable from releases.

Tags must be `vX.Y.Z` on a commit reachable from the deployed branch. The
`web/package.json` version is vestigial (nothing reads it); sync it if tidiness
demands, but nothing breaks when it drifts.

## How Phalanx deploys this

The deployment is the `rubintv` chart in Phalanx, which this repository
does not hold. What follows is what the chart did as of December 2026, as
far as this app depends on it. The chart is the authority: check it before
relying on any of this.

- **Readiness is a request for `/`.** The chart's readiness probe asks for
  the bare `/`, which the app answers with a redirect as soon as it is
  serving. It does not ask for `/rubintv/api/health/ready`, so Kubernetes
  does not wait for the first poll: a pod is marked ready, and sent
  traffic, while its current day may still be empty. With a warm cache the
  older dates are already there.
- **The image tag moves.** The chart runs the tag `deploy`, which CI
  pushes again on every push to the branch of that name, and it pulls the
  image whenever a container starts. A push to `deploy` therefore changes
  nothing by itself: the pod has to be restarted to pick the build up. And
  any restart, a crash included, picks up whatever was pushed last. The
  Admin page shows the commit a pod is running. No deployment of this app
  runs one of the release tags described under "Releasing".
- **The prefix comes from the chart.** The chart sets `SAFIR_PATH_PREFIX`
  to the path its ingress routes, and the app serves under that unless
  `RUBINTV_PATH_PREFIX` is set.

## Rolling back

While the deployments run a moving tag there is no release to fall back
to, so going back means choosing an earlier build.

1. Find what is running: the Admin page shows the build's commit and its
   date.
2. Go back to an earlier build in one of two ways:
   - Pin it. Every image is also pushed as `sha-<short commit>`, the short
     hash the Admin page shows, and that tag is never moved. Set it as the
     image tag in the environment's Phalanx values. The pod then stays on
     that build across restarts until the tag is set back. Images built
     before CI began pushing these tags (December 2026) have none.
   - Or revert the offending commits on the deployed branch and push. CI
     runs its tests, builds, and pushes the moving tag again; then restart
     the pod.
3. Nothing else needs undoing. Each format of the disk cache has a
   directory of its own, a build reads only the one it knows, and whatever
   it loads is reconciled against S3. The server keeps no other state.

## Observability

Structured logs (JSON in prod) carry a per-request `request_id` (honours an
inbound `X-Request-ID` from the proxy, else generated, echoed on the
response). The [log guide](log-guide.md) covers reading them in the cluster,
what to look for when something is wrong, and what every event means. There
is no metrics endpoint: the figures are in the log events below and on the
Status page.

### Watching the data flow

At `DEBUG` the logs carry the timing and size of every hop, so a local
session can be measured without a profiler:

| Event | Fields | What it measures |
|---|---|---|
| `http.request` | `method`, `path`, `status`, `duration_ms`, `bytes`, `client`, `forwarded_for`, `user_agent` | every REST/proxy request: time to response headers, uncompressed body size (the object's size for proxied media; `null` for a response that declares no length, such as a 304; the compressed size for a whole metadata document, which is sent from a stored compressed copy) |
| `ws.frame.sent` | `type`, `bytes`, `camera`, `date` | every WebSocket frame put on the wire, including the `heartbeat` a connection with nothing else to carry is sent every 20 s |
| `metadata.fetch` | `rows`, `bytes`, `requests`, `s3_ms`, `parse_ms` | each metadata.json read from S3 (a new or rewritten file; an unchanged one costs a HEAD and logs nothing): download time against parse time. `info` when it took a second or more |
| `ws.disconnect` | `frames_sent`, `bytes_sent` | a connection's lifetime totals |
| `metadata.compress` | `bytes`, `gzipped_bytes`, `duration_ms` | each whole metadata document gzipped, once per version; a page's first open of a night waits for the fetch and then this |
| `poll.current.heartbeat` | `cycles`, `cycle_seconds_min`, `cycle_seconds_mean`, `cycle_seconds_max`, `keys_last_cycle` | the current-day cycles, summed every 60 of them (`info`): the spread of their wall times and the keys last listed |
| `poll.scan` | `scope`, `prefix`, `keys`, `slices_touched` | an S3 listing that changed the index (`info`), or one made on demand that didn't (`debug`); the loops' silent re-listings aren't logged, their own lines count them |
| `store.apply` | `events`, `changes` | how much of a listing was actually new; logged only when something was |

Capture a session and summarise it:

```bash
RUBINTV_JSON_LOGS=1 RUBINTV_LOG_LEVEL=DEBUG uv run uvicorn lsst.ts.rubintv.main:app \
  2>&1 | tee /tmp/rubintv.jsonl
# ... click around the app ...
python scripts/flow_summary.py /tmp/rubintv.jsonl
```

`flow_summary.py` prints p50/p95 request times and bytes per endpoint,
WebSocket bytes per message type, poll cycle times, and the ratio of events
seen to changes published. Ad hoc: `jq -c 'select(.event=="ws.frame.sent")'`.
On the browser side, `localStorage.setItem("rubintv:debug","1")` turns on
the SPA's `[rubintv:*]` console logging after a reload (the flag is read
once, as the page loads), and DevTools' Network tab shows the same requests
and WebSocket frames from the client's end.

## Migration / cutover

Run old and new side by side against the same buckets. Diff the API/table
output (`/api/.../dates/{date}`, `/calendar`) for a set of dates and cameras
before cutover; investigate any divergence with the producer team since S3
is authoritative.

[scripts/check_reconcile.py](../scripts/check_reconcile.py) checks the new
app's indexing against a real bucket without writing to it: it lists the
prefixes it is given, indexes the listing and reconciles the index against
that same listing, which must remove nothing. Its docstring has the usage.

Page links in the old app's URL shapes (the date or channel in the path,
`/slac/...`, the `type`/`visit` event addresses) are redirected to the new
routes under the same prefix, so bookmarks to pages keep working after
cutover. The old app's image, plot and movie file addresses and its JSON
API are not carried over: nothing redirects them.

## API docs

The schema of every REST route is committed at the repo root as
[openapi.json](../openapi.json) and is what the frontend's types are
generated from (`cd web && npm run gen:api`).

The running app serves the interactive docs at `/docs` and the schema at
`/openapi.json`, at the root and not under the path prefix. The ingress
routes only the prefix, so neither can be reached through it: use a local
run (`http://localhost:8000/docs`) or a port-forward to the pod.

OpenAPI describes no WebSocket routes. There are three: `{prefix}/ws` for
the app's pages, `{prefix}/ws/ddv/client` for DDV's pages and
`{prefix}/internal/ddv/worker` for DDV's workers (see "DDV workers").
