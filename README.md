# CalendarSync

Bidirectional calendar synchronization between Google Calendar and iCloud Calendar. Runs as a Docker container with automatic sync intervals and optional notifications.

## Features

- ✅ **Bidirectional Sync** - Events sync both ways between Google and iCloud
- ➡️ **One-Way Mirror Calendars** - Mirror extra Google calendars into iCloud (with a title prefix), never synced back to Google
- 🔄 **Automatic Sync** - Runs continuously on a configurable interval (default: 15 minutes)
- 🗑️ **Deletion Propagation** - Deleting an event in one calendar removes it from the other
- 📱 **Smart Notifications** - Get notified only when events are added/deleted (via ntfy.sh)
- 🐳 **Docker-based** - Easy deployment with Docker Compose
- 💾 **State Tracking** - Prevents duplicate syncing and tracks event sources
- 🔒 **Secure** - OAuth2 for Google, app-specific password for iCloud

## Quick Start

### Prerequisites

- Docker and Docker Compose
- Google Cloud account with Calendar API access
- iCloud account with app-specific password
- (Optional) ntfy.sh channel for notifications

### 1. Setup

```bash
# Clone/download the repository
cd CalendarSync

# Run setup script
./scripts/setup.sh
```

### 2. Configure Google Calendar

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select existing one
3. Enable **Google Calendar API**
4. Go to **OAuth consent screen**:
   - Choose "External" user type
   - Fill in app name and your email
   - Add yourself as a **test user** (important!)
5. Go to **Credentials** → Create **OAuth 2.0 Client ID**:
   - Application type: **Desktop app**
   - Download the JSON file as `data/credentials.json`

### 3. Configure iCloud

1. Go to [appleid.apple.com](https://appleid.apple.com/)
2. Sign in and go to **Security** section
3. Generate an **app-specific password**
4. Save this password for the next step

### 4. Edit Configuration

Edit `data/config.json`:

```json
{
  "google_calendar_id": "primary",
  "icloud": {
    "url": "https://caldav.icloud.com/",
    "username": "your-apple-id@icloud.com",
    "password": "xxxx-xxxx-xxxx-xxxx",
    "calendar_name": "Calendar"
  },
  "sync_target_updates": {
    "to_google": true,
    "to_icloud": true
  },
  "oneway_google_calendars": [
    {
      "calendar_id": "team-calendar-id@group.calendar.google.com",
      "prefix": "[Team] ",
      "writeback": false
    }
  ],
  "notify_url": "https://ntfy.sh/your-unique-channel",
  "healthchecks_url": "https://hc-ping.com/your-uuid"
}
```

**Configuration notes:**
- `google_calendar_id`: Use `"primary"` for your main calendar, or specific calendar ID
- `calendar_name`: Name of your iCloud calendar (usually "Calendar", run sync to see available names in error message if wrong)
- `sync_target_updates`: Optional - see [Editing the Copy (write-back)](#editing-the-copy-write-back) below. Both directions default to `true`; set either to `false`, or the whole block to `false`, to disable.
- `oneway_google_calendars`: Optional - see [One-Way Mirror Calendars](#one-way-mirror-calendars) below. Omit or set to `[]` to disable.
- `notify_url`: Optional - set to `null` or `""` to disable notifications
- `healthchecks_url`: Optional - see [Dead Man's Switch (healthchecks.io)](#dead-mans-switch-healthchecksio) below. Omit to disable.

#### Dead Man's Switch (healthchecks.io)

ntfy tells you about failures the sync is *alive enough to report*. It cannot tell you
about silence: a hung network call, a stopped container, a Pi that never came back. For
that, point the sync at a [healthchecks.io](https://healthchecks.io) check (or a
self-hosted instance - any ping URL works):

```json
"healthchecks_url": "https://hc-ping.com/your-uuid"
```

Each sync pings `/start` when it begins, the plain URL when it succeeds, and `/fail` when
it raises or when an event could not be carried over, with the run summary or error as the ping body, so the event log on
healthchecks.io shows what each run did. If the success ping stops arriving,
healthchecks.io alerts you by its own schedule, from outside the machine that is stuck.

Configure the check with **Period** = your `SYNC_INTERVAL` (default 15 minutes) and a
**Grace Time** comfortably above one run - 10 minutes is plenty. A ping that fails is
logged and ignored: monitoring never breaks the sync it watches.

#### Editing the Copy (write-back)

Every event has an *owner*: the calendar it was created in. By default an edit made on the
**copy** — renaming, rescheduling, or changing the recurrence of the mirrored version —
is written back to the owner, so it does not silently disappear on the next sync:

```json
"sync_target_updates": {
  "to_google": true,
  "to_icloud": true
}
```

- `to_google`: an event you created in **Google** but edited in **iCloud** is patched back
  into Google.
- `to_icloud`: an event you created in **iCloud** but edited in **Google** is written back
  into the iCloud event.

Set either to `false` (or the whole block to `false`) to make the owning calendar strictly
authoritative and discard edits made on the copy.

**Conflict rule:** if the same event is edited on *both* sides within one sync interval,
the **Google-side edit wins** — the Google → iCloud pass runs first, and the losing edit is
overwritten rather than bounced back and forth. The winner replaces the other side with all its
fields: title, description, times and, for a series, the rule. The same holds if an edit could not be
carried over at first (say, iCloud refused it) and the other side is edited meanwhile: the version in
Google is kept, and you are told.

Write-backs are reported separately in notifications, prefixed with `↩`.

One-way mirrored calendars are **not** covered by this flag; they have their own per-calendar
`writeback` opt-in (see below).

#### One-Way Mirror Calendars

In addition to the bidirectional pair above, you can **one-way mirror** any number of
*extra* Google calendars into your iCloud calendar. Each mirrored event gets a
configurable title **prefix** so you can tell it apart from your regular events:

```json
"oneway_google_calendars": [
  { "calendar_id": "team-calendar-id@group.calendar.google.com", "prefix": "[Team] " },
  { "calendar_id": "another-id@group.calendar.google.com",       "prefix": "[Ops] ", "writeback": true }
]
```

- `calendar_id`: The ID of the extra Google calendar to mirror (find it under Google
  Calendar → Settings → *Integrate calendar* → *Calendar ID*). The account authorized
  during setup must have read access to it.
- `prefix`: Text prepended to each event's title in iCloud (e.g. `"[Team] "`). Include a
  trailing space if you want one. The source event in Google is never modified, and the
  prefix never accumulates across syncs.

- `writeback`: Optional, defaults to `false`. When `true`, an edit you make to the mirrored
  copy in iCloud is patched back into **that source calendar** — never into your primary.
  Leave it off for calendars shared with you read-only: the patch would be rejected. If that
  happens anyway, the failure is reported once and then suppressed rather than retried every
  cycle. Recurring mirrored events are never written back (the mirror stores a single
  expanded occurrence, so a patch would edit just that one occurrence of the source series).

**Guarantees:**
- **Never into your primary calendar.** These events flow Google → iCloud, and are **never**
  added to your primary Google calendar or any calendar other than the one they came from.
  Without `writeback`, they are never written back at all. They never interfere with the
  primary bidirectional sync.
- **Same iCloud calendar.** Mirrored events land in the calendar named by `calendar_name`,
  distinguished only by their prefix.
- **Deletions propagate.** Removing an event from the source Google calendar removes its
  mirrored copy from iCloud on the next sync.

> Note: because mirrored events exist only in iCloud (by design), the standalone
> `reconcile.py` audit lists them under their own "Mirrored (ok)" heading rather than
> counting them as drift.

#### PartnerPlanner bridge

Optional, and **off by default**. [PartnerPlanner](https://github.com/solorisx/PartnerPlanner) is a
planner app for couples that shows the paired calendar and can change it. The bridge sends the app
what is in your paired **Google** calendar, and applies changes made in the app to it; the normal
sync carries them over to iCloud. The app gets no Google or iCloud credentials.

1. In PartnerPlanner, create a bridge (Settings → Calendar). It shows a token once, and a config block.
2. Put the token into `.env` next to `docker-compose.yml` on the machine that runs the container
   (`deploy.sh` doesn't copy that file):
   ```
   PARTNERPLANNER_TOKEN=ppb_...
   ```
3. Add the block to `data/config.json`:
   ```json
   "partnerplanner": {
     "base_url": "https://your-app.example.com",
     "command_poll_seconds": 60,
     "window_past_days": 90,
     "window_future_days": 730,
     "extra_sources": []
   }
   ```
4. Recreate the container: `docker-compose up -d --build`. The log says "PartnerPlanner bridge is on".

Without the block, or without the token, nothing changes: the module isn't used and the main loop is
the same as before. To switch it off again, remove the block or set `"enabled": false`, and restart.

- **What is sent:** title, description, location, times, recurrence and IDs of the events in the
  window. No attendees and nothing else. The calendar is always `google_calendar_id`; one-way
  mirrored calendars are not included.
- **What the app can do:** create, change and delete events in that calendar, also single occurrences
  of a series. If the event was changed in the calendar since the app last saw it, the calendar wins.
- **How often:** it asks for changes every `command_poll_seconds` (at least 30), and starts a sync pass
  right after applying one. If the app can't be reached, it asks less often and tells you once.
  If Google or the app stops answering, the remaining changes wait for the next poll, so that the
  calendar sync keeps its rhythm.
- **`extra_sources`** (optional): other Google calendars that the app shows as "busy", e.g.
  `{"key": "work", "calendar_id": "...", "name": "Work"}`. Their titles and locations are not sent
  unless you add `"details": true`. Entries without `key` or `calendar_id` are ignored, and you are
  told once.
- **Limits of the sync also apply here:** location and changes to a single occurrence stay in Google
  and don't reach iCloud (a cancelled occurrence does).

### 5. Initial Authentication

Run OAuth authentication locally (Docker can't open a browser):

```bash
# Create virtual environment
python3 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Run initial authentication
python initial_auth.py
```

A browser window will open. Sign in with your Google account and authorize the app.

### 6. Start the Service

```bash
# Start in background
docker-compose up -d

# View logs
docker-compose logs -f
```

## Usage

### View Logs

```bash
# Direct Docker command
docker-compose logs -f

# Or use the helper script
./scripts/logs.sh          # Local (default)
./scripts/logs.sh remote   # Remote deployment
```

### Manual Sync

Trigger an immediate sync without waiting for the interval:

```bash
# Direct Docker command
docker-compose exec calendar-sync python sync_once.py

# Or use the helper script
./scripts/sync-now.sh          # Local (default)
./scripts/sync-now.sh remote   # Remote deployment
```

### Restart Service

```bash
docker-compose restart
```

### Stop Service

```bash
docker-compose down
```

### Change Sync Interval

Edit `docker-compose.yml` and change `SYNC_INTERVAL` (in seconds):

```yaml
environment:
  - SYNC_INTERVAL=300  # 5 minutes
```

Then restart: `docker-compose restart`

## How It Works

### Sync Process

1. **Every 15 minutes** (configurable), the service:
   - Fetches events from Google Calendar (yesterday to +5 years by default; configurable via `SYNC_PAST_DAYS` / `SYNC_FUTURE_DAYS`)
   - Fetches events from iCloud Calendar (same range)
   - Compares with previously synced events
   - Adds new events to the opposite calendar
   - Removes events that were deleted from their source

2. **State tracking** prevents duplicates:
   - Each event is tracked by its UID
   - Source is recorded (Google or iCloud)
   - Already-synced events are skipped

3. **Notifications** (if configured):
   - Sent only when events are added or deleted
   - Includes event names and dates
   - Shows up to 5 events per category
   - Errors are reported only once (no spam). An event that can't be synced is tried again in
     every pass, but reported again only when the number of such events changes

### Deletion Propagation

- Delete an event in Google Calendar → automatically deleted from iCloud
- Delete an event in iCloud Calendar → automatically deleted from Google Calendar
- Only events created by this sync tool are deleted (based on source tracking)

### Recurring Events

Recurring events sync as **real recurring series** (they carry their `RRULE`), so a
weekly meeting is a single recurring event on both sides — not dozens of copies.
Deleting a single occurrence propagates as an exclusion (`EXDATE`). Editing or moving a
*single* occurrence of a series (an override) is not synced separately in this version.

Series keep their time zone on both sides, so a 19:00 event stays at 19:00 when daylight saving time
changes. Copies written by versions before this fix are in UTC and move by an hour; each one is
corrected the next time its original is edited.

Edits and deletions of a series reach the other calendar also long after its first occurrence.
Ending a series ("delete this and all following") counts as an edit. A series that is over stays
in both calendars.

Before a series is deleted in Google because it is gone from iCloud, the sync looks for it twice: at
its address, and in the list of the whole calendar. If one of the two finds it or fails, nothing is
deleted and the next pass asks again.

Switching off "repeat" for a series in iCloud does not reach Google, where it goes on repeating.
Change it in Google instead, or end the series.

**Updating from a version that stopped following a series two days after its first occurrence.**
Differences that arose in the meantime stay until the next edit, and then the edited side overwrites
the other with all its fields. An end that was set only in Google, for example, is lost if you then
change the title on the iPhone. So compare the calendars *before* the new version starts:

```bash
docker-compose down
cp data/sync_state.json data/sync_state.before-update.json
git pull
docker-compose build
docker-compose run --rm calendar-sync python reconcile.py   # changes nothing in the calendars
# correct each reported difference by hand, on both sides, and run it again until none is left
docker-compose up -d
```

- `reconcile.py` compares the occurrences of a series from yesterday on, so another spelling of the
  same rule is not reported. A copy in UTC (see above) is: its times are wrong for part of the year.
- The first sync then adds, changes and deletes nothing. The exception is a series that was deleted on
  one side only: it is listed as missing there, and unless you delete it on the other side too, it
  comes back.
- Running series from iCloud count as Google's from then on: delete them in Google to have them
  deleted on both sides.
- To go back to the older version, keep the current `sync_state.json`. The copy is for the case that
  the file gets damaged. Don't restore it weeks later: the older version would then take
  occurrences cancelled long ago for a change, and they would reappear in iCloud (in the past).

**One-time cutover after upgrading:** earlier versions expanded recurring series into many
per-occurrence copies. After upgrading, each series becomes one recurring event, but the old
copies remain in Google Calendar. They are **not** deleted automatically. To clean them up:

```bash
docker-compose run --rm calendar-sync python reconcile.py --list-fanout
```

This is **read-only** — it lists the leftover duplicate events (grouped by series) so you can
delete them by hand in Google Calendar. The sync state self-heals afterward.

### Editing an Event on Either Side

Edits made on the *copy* of an event propagate back to the calendar that owns it, in both
directions, and are reported in notifications with a `↩` prefix. This is on by default and
controlled by [`sync_target_updates`](#editing-the-copy-write-back).

If the same event is edited on both sides within one interval, the Google-side edit wins.

Two things are still not synced, in either direction:
- Editing or moving a **single occurrence** of a recurring series (deleting one occurrence
  does propagate, as an `EXDATE`).
- Fields beyond title, description, start, end and recurrence — location, attendees and
  status are left alone on both sides.

## Notifications

### Setting up ntfy.sh

1. Generate a unique, random channel name:
   ```bash
   echo "https://ntfy.sh/calendar-sync-$(openssl rand -hex 12)"
   ```

2. Add the URL to `data/config.json`

3. Subscribe to notifications:
   - Visit the URL in your browser, OR
   - Install ntfy app on your phone and subscribe to your channel

### Notification Format

```
Calendar Sync

Added 2 from Google:
  + Team Meeting (2025-10-15)
  + Doctor Appointment (2025-10-16)

Updated 1 in iCloud:
  ~ Standup (2025-10-14)

Written back 1 to Google:
  ↩ Dentist (2025-10-17)

Deleted 1 from iCloud:
  - Old Event (2025-10-10)
```

`+` added, `~` updated from its owning calendar, `↩` an edit you made on the copy pushed
back to the calendar that owns the event, `-` deleted.

## Troubleshooting

### Error: "Access blocked: CalendarSync has not completed Google verification"

**Solution:** Add yourself as a test user in Google Cloud Console:
- OAuth consent screen → Test users → Add your email

### Error: "Google Calendar API has not been used in project..."

**Solution:** Enable the Google Calendar API:
- APIs & Services → Library → Search "Google Calendar API" → Enable

### Error: "iCloud calendar 'X' not found"

**Solution:** Check available calendar names:
1. Run sync once - error message shows available calendars
2. Update `calendar_name` in `data/config.json` with correct name
3. Restart: `docker-compose restart`

### Error: "could not locate runnable browser"

**Solution:** Run initial OAuth locally, not in Docker:
```bash
python initial_auth.py
```

### No events syncing

**Possible causes:**
1. **Time range** - Syncs events from yesterday to +5 years by default (`SYNC_PAST_DAYS` / `SYNC_FUTURE_DAYS`)
2. **Already synced** - Check `data/sync_state.json` to see tracked events
3. **Wrong calendar** - Verify `google_calendar_id` and `calendar_name`
4. **API errors** - Rate limits, by default failed syncs will not be retried, reset state as below

**To reset sync state:**
```bash
echo '{"last_sync": null, "synced_events": {}, "last_error": null}' > data/sync_state.json
docker-compose restart
```

## Security Notes

- **OAuth tokens** are stored in `data/token.pickle` - keep this secure
- **iCloud password** is stored in plain text in `data/config.json` - use an app-specific password, not your main password
- **Notification URL** acts like a password - use a long random string (24+ characters)
- **Don't commit** `data/` directory to version control (.gitignore excludes it)

## License

MIT License - feel free to use and modify as needed.

## Deployment to Raspberry Pi

Deploy and manage CalendarSync on a remote Raspberry Pi:

### Initial Deployment

```bash
# Default (assumes raspberrypi hostname, pi user, ~/CalendarSync path)
./scripts/deploy.sh

# Custom settings
REMOTE_HOST=192.168.1.100 REMOTE_USER=myuser ./scripts/deploy.sh
```

The deploy script will:
- Test SSH connection
- Sync all project files (excluding data directory)
- Stop, rebuild, and restart containers
- Show recent logs

**First-time deployment:** The script will detect if this is the first deployment and guide you through setting up credentials.

### Remote Management

```bash
# View logs from remote
./scripts/logs.sh remote

# Trigger immediate sync on remote
./scripts/sync-now.sh remote

# SSH into the Pi
ssh pi@raspberrypi
cd ~/CalendarSync
```

### Environment Variables

Set these to customize remote connection (or use defaults):

```bash
export REMOTE_HOST=raspberrypi      # Default: raspberrypi
export REMOTE_USER=pi                # Default: pi
export REMOTE_PATH=~/CalendarSync    # Default: ~/CalendarSync
```

## Project Structure

```
CalendarSync/
├── scripts/              # Utility scripts
│   ├── setup.sh         # Initial setup
│   ├── deploy.sh        # Deploy to Raspberry Pi
│   ├── logs.sh          # View logs (local/remote)
│   └── sync-now.sh      # Trigger sync (local/remote)
├── data/                # Persistent data (gitignored)
│   ├── config.json      # Configuration
│   ├── credentials.json # Google OAuth credentials
│   ├── token.pickle     # Google OAuth tokens
│   └── sync_state.json  # Sync state tracking
├── sync_calendars.py    # Main sync service
├── sync_once.py         # One-time sync script
├── partnerplanner_bridge.py # Optional PartnerPlanner bridge (off by default)
├── initial_auth.py      # OAuth setup helper
├── docker-compose.yml   # Docker configuration
├── Dockerfile           # Container definition
└── requirements.txt     # Python dependencies
```

## Support

For issues and questions:
- Check the troubleshooting section above
- Check Docker logs: `./scripts/logs.sh` or `docker-compose logs -f`
