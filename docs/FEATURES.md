# Features guide

What an operator can do in TV Plus STUDIO, and how each feature behaves. All times are
stream times (`EXT-X-PROGRAM-DATE-TIME`) shown in the browser's time zone.

## Overlay types

| Type | Layer | What viewers see | Options |
|---|---|---|---|
| L-band | squeeze | video squeezes top-right; art fills left and bottom | — |
| Right L | squeeze | video squeezes top-left; art fills right and bottom | — |
| Top band / Bottom band | squeeze | video pushed down / up; art across the top / bottom | — |
| PIP | squeeze | video shrinks into a window; art or a video clip fills the frame behind it | sound (clip or programme) |
| Double box | squeeze | video in a large box on the left; promo box beside it | — |
| Logo | graphic | an image or animation in a corner | corner, size, opacity, animation |
| QR code | graphic | a QR code in a corner, made for the link you give | link, corner, size, animation |
| Lower third | graphic | a headline strap, bottom left | headline, second line, animation |
| Ticker | graphic | text crawling right to left along a bottom bar | text, speed |
| Clock | graphic | stream time in your time zone, or a countdown | clock / countdown + target, corner, size |

- **Squeeze** layouts rescale the video, so only one can be on air at a time; scheduling refuses
  a clash (HTTP 409 with `code: "clash"`).
- **Graphics** stack on top of whatever is below them, including a squeeze layout.
- Animation for graphics: **Fade** (default), **Slide** (in from the nearest edge) or **Cut**.
- Text is drawn with the bundled Poppins font (`backend/app/art/fonts`, Latin characters).
  Text longer than the plate is shrunk to fit.
- Clocks and countdowns are computed from each segment's PROGRAM-DATE-TIME, so they are exact to
  the stream, not the server clock.

## Overlay library (Overlays page)

Each type has a built-in default image in the Samsung TV Plus style (`backend/app/art/defaults`,
rendered from `tools/default_art/templates` with `node tools/default_art/render.cjs`). You can
upload more images per type and pick any of them when scheduling. You can make any image the
default; the built-in one is always kept. Uploads are checked: full-frame types need 16:9 art,
and band layouts need a transparent area where the video shows.

## Motion art and video clips

Any type except QR codes can use motion art: an animated GIF or APNG, or a video
clip (WebM, MOV, MP4), up to 60 seconds and 80 MB. It loops for as long as the overlay
runs and plays on seamlessly from one segment to the next.

- With transparency (GIF, APNG, WebM VP9 with alpha, MOV ProRes 4444 / Animation) it is
  stored as lossless PNG frames in a MOV. Without, as H.264 in an MP4.
- Band layouts (L-band, right L, top and bottom band) need transparency where the video
  shows. PIP and double box do not: an ordinary MP4 plays behind the shrunken live video.
- **PIP with a video clip**: upload an MP4 to PIP or Double box and pick it when scheduling.
  If the clip has sound, choose **Sound: Clip** to play the clip's audio instead of the
  programme's for the overlay's window (with short crossfades), or keep **Programme**.
- The library shows motion art with its length and a sound badge; thumbnails are a still
  from the clip.

## Scheduling

- **After N seconds**, counted from the frame on screen in the output player.
- **At an exact time**, to the second.
- **Pick from stream**: choose an upcoming segment from its thumbnail, plus an offset into it.

A start is refused if it is sooner than the stream can be transcoded (`code: "too_early"`, with
the earliest possible time). An overlay that has not started can be moved or retimed
(Schedule tab, drag; or the edit button). Each change bumps its revision, so old renders are never
reused.

### When a segment is not ready in time

Each segment airs with the overlay only if every quality of it is ready; otherwise all of them
play the original segment. What happens to the rest of the overlay depends on its length:

- **2 minutes or less:** once it has been on air, the first missed segment ends it, so it does
  not vanish and come back. Tracking shows it as partly aired and cut short, with the cause.
- **Longer:** it skips the missed segment and carries on.
- A segment missed before anything has aired only makes the overlay start late.

`OVERLAY_STOP_AFTER_MISS_SECONDS` changes the limit; `0` lets every overlay carry on.

## Stopping and starting a channel

**Stop channel** ends the channel's output for every viewer. Players that are watching play what
is already listed and finish; new ones are refused (HTTP 410). Until it is started again, nothing
is read, scheduled or transcoded, and **ad breaks are not detected or recorded**.

**Start channel** begins a fresh output, so players have to load it again (the console does so by
itself). An ad break already under way is picked up from its `CUE-OUT-CONT` tags.

Both are listed under Tracking → Alerts with the time and the network address they came from.

## Ad breaks

Every HLS ad-marker style is read: `EXT-X-CUE-OUT` / `-CONT` / `-IN`, `EXT-X-DATERANGE`
(SCTE35-OUT/IN/CMD, interstitials), `EXT-X-SPLICEPOINT-SCTE35`, `EXT-X-SCTE35`, `EXT-OATCLS-SCTE35`.
SCTE-35 payloads (base64 or hex) are decoded for durations. Discontinuities are not treated as breaks.

- A segment with `CUE-OUT-CONT` is in a break, whatever the declared length was.
- `CUE-IN` ends the break, earlier or later than declared. After it, a new `CUE-OUT` or
  `CUE-OUT-CONT` is a new break.
- A `CUE-OUT` inside a break is one of its ads: it can make the break longer, never shorter. Ads
  in a row with no `CUE-IN` between are one break.
- A break with no duration stays open until its `CUE-IN`, or until `CUE-OUT-CONT` stops. With
  neither, it is assumed to last 10 minutes.
- Markers are read from the first quality, or from another one if only that has them.

If an active channel's origin can't be read for 30 seconds, the timeline shows **Ad breaks not
being read** and an alert is raised.

**A break seems to be missing?** Check first that the channel is not stopped. Then `GET /api/channels/{cid}/ad-markers` lists every ad tag of the last
two hours, how it was read, and the break it belongs to. A tag marked `not recognised` is a format
the service does not know yet; it is also logged once. An empty list comes with a `note` saying why.

With **Keep overlays out of ad breaks** on (default, per channel):

- An overlay due during a break waits until the break ends plus the **wait after a break**
  (default 10 s). If the CUE-IN comes early, the overlay moves back.
- An overlay already on air stops at the break and **replays in full** afterwards. A replay that
  is cut short again is not replayed a second time.
- An automation occurrence that would be pushed into another overlay is **dropped** (only once the
  break's end is known); a manual one is pushed after it.
- No segment inside a known break is ever overlaid.

## Automation rules (Automation & ad breaks tab)

A rule creates its next few occurrences ahead of time as ordinary overlays, so they get the same
transcode lead and ad-break protection. Triggers:

| Trigger | Goes on air |
|---|---|
| On a cadence | every N minutes from when the rule was made |
| After each ad break | when each break ends, after the wait (plus an optional delay) |
| At programme starts | when programmes start in an XMLTV guide (channel + optional title filter, optional delay) |
| When fired (API) | only when its fire URL is called |

All triggers respect the rule's days, daily hours (in the time zone it was created in), active
dates and hourly cap.

**Fire URL** (API / webhook trigger): `POST /tvpstudio/api/rules/{id}/fire` puts the rule's
overlay on air as soon as it can be transcoded. The optional JSON body can override text for that
airing, and set `start_in_seconds` and `duration_s`:

```bash
curl -X POST https://<host>/tvpstudio/api/rules/<rule-id>/fire \
  -H 'Content-Type: application/json' \
  -d '{"options": {"title": "GOAL! 1-0", "subtitle": "23rd minute"}, "duration_s": 8}'
```

> There is no login yet: anyone who can reach the ALB can call this. The ALB's IP restriction is
> the only gate (see `INFRA_REQUEST.md`).

## Schedule (calendar)

Every overlay by stream time, in three lanes: squeeze layouts, graphics (stacked) and ad breaks.
You can zoom from 15 minutes to 24 hours and page earlier or later. Drag an upcoming overlay to
move it, or drag either edge to change its start or end. A clash with another squeeze layout,
a start that is too soon, or a landing in an ad break is flagged while dragging, and the
server has the final say when you drop.

## Tracking (Tracking tab)

Per channel, for the last hour, 6 hours, 24 hours or 7 days:

- **Tiles**: overlays aired (and partly aired), time on air, impressions, unique viewers, the
  share of covered segments delivered with the overlay, not aired / dropped, delayed by ads,
  and ad breaks.
- **Charts**: overlays aired and overlay segments delivered per hour (per day for 7 days).
- **As-run log**: what actually went out against what was scheduled, why it moved, segments
  missed, viewers, and a **proof** still from the aired segment (kept 30 days). Filter by
  Ran / Problems / Upcoming / All. **Export as CSV**, or open the **printable report**
  (print or save as PDF).
- **Alerts**: missed segments (with the cause: slow origin, waiting for a free encoder,
  transcode late or failed), overlays that never aired, drops, cut short by an
  ad break, failed transcodes, guide load failures. Set an **alert webhook** to have each one
  POSTed as JSON.

An *impression* is one viewer session that received at least one overlaid segment of an overlay.
Overlaid segment URLs carry the session (`?s=`) for this; origin segments are untouched.
Console preview players count as viewers.

With S3 and CloudFront on, the server no longer sees segment requests, so it counts from the
playlist instead: a segment counts once per viewer when it is first listed to them. That means
*offered*, so it can read slightly high (a viewer who leaves before playing a listed segment).

## New API endpoints

| Method | Path | Purpose |
|---|---|---|
| GET / POST | `/api/channels/{cid}/rules` | list / create automation rules |
| PUT / DELETE | `/api/rules/{id}` | change / delete a rule (upcoming occurrences are rebuilt / removed) |
| GET | `/api/rules/{id}/occurrences` | a rule's occurrences with status and history |
| POST | `/api/rules/{id}/fire` | fire a rule now (API / webhook trigger) |
| GET | `/api/epg/channels?url=` | channels and next programmes in an XMLTV guide |
| GET | `/api/channels/{cid}/ad-breaks` | ad breaks seen (live and saved) |
| GET | `/api/channels/{cid}/ad-markers` | every ad tag of the last 2 hours and how it was read |
| GET | `/api/channels/{cid}/dashboard?hours=` | the tracking dashboard's data |
| GET | `/api/channels/{cid}/as-run.csv?hours=` | the as-run log as CSV |
| GET | `/api/channels/{cid}/alerts?hours=` | alerts |
| GET | `/api/overlays/{id}/proof.jpg` | proof still of an aired overlay |
| GET | `/api/overlay-types` | overlay types, rules and current default images |
| GET / POST | `/api/assets` | overlay library: list / upload (multipart: `overlay_type`, `name`, `file`) |
| PATCH / DELETE | `/api/assets/{id}` | rename, make default / delete |
| GET | `/api/channels/{cid}/schedule-window` | output edge, earliest start, upcoming segments |
| PUT | `/api/overlays/{id}` | move / retime / change art of an overlay that has not started |

## Testing ad breaks locally

`python3 tools/gen_origin.py --port 8100 --ads 8:3` puts a 3-segment ad break every 8 segments
into the simulator's playlists, cycling through every marker style.
