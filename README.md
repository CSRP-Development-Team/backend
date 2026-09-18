# ERM Panel Backend

The private backend the [ERM frontend](../frontend) proxies to, and the data
service for the [CSRPModeration](../CSRPModeration) Discord bot.

The frontend is a pure SSR proxy: it holds no database and every server-side
fetch it makes is `${VITE_INTERNAL_URL}/...` with the user's session token sent
as a raw `Authorization` header. This service answers all of those calls.

## Where each piece lives

```
browser ──► frontend (SvelteKit)  ──► THIS BACKEND ──► MongoDB   (the bot's data)
                                                   ├─► Discord API (roles, members)
                                                   ├─► Roblox API  (profiles, avatars)
                                                   ├─► ER:LC / PRC (live server, commands)
                                                   └─► bot IPC API (anything needing the gateway)

bot (CSRPModeration) ──► THIS BACKEND  /Internal/*, Sync* (live panel events)
```

Two rules shape the whole codebase:

- **The database is shared with the bot.** Shifts, punishments, infractions,
  LOAs and settings are read and written in place, using the same document
  shapes `datamodels/` uses. Nothing is duplicated.
- **Anything needing a live gateway connection goes to the bot.** Sending a
  Discord message, editing a member, posting a LOA menu. Those are forwarded to
  the bot's own FastAPI server (`utils/api.py`) over `BOT_API_URL`.

Responses are PascalCase where the frontend expects PascalCase (`Shifts`,
`Moderations`, `PunishmentTypes`) and snake_case where it expects snake_case
(`priorities`, `logs`, `presets`). Those choices are the frontend's, not ours;
`src/lib/server/*.ts` is the contract.

## Setup

```bash
pip install -r requirements.txt
cp .env.template .env      # then fill it in
python main.py             # or: uvicorn app.main:app --port 5000
```

Requires Python 3.12 (3.10+ works) and access to the bot's MongoDB.

### Wiring it to the frontend

In the frontend's `.env`:

```
VITE_INTERNAL_URL=http://127.0.0.1:5000     # private, server-to-server
BACKEND_PUBLIC_URL=https://api.example.com  # browser-reachable, for OAuth
```

`BACKEND_PUBLIC_URL` matters because two things hit this service from the
user's browser rather than the frontend server: the Discord OAuth redirect and
the PRC webhook URL shown in server settings.

### Wiring it to the bot

In the bot's `.env`:

```
BIND_PORT=5001                              # this backend wants 5000
PANEL_API_URL=http://127.0.0.1:5000
PANEL_STATIC_AUTH=<same as ours>
INTERNAL_API_AUTH=<same as ours>
API_STATIC_TOKEN=<our BOT_API_TOKEN>
```

The bot and this backend both default to port 5000, so one of them has to move.

### Discord application

Register `<BACKEND_PUBLIC_URL>/Auth/Discord/Callback` as an OAuth2 redirect URI.
The bot token is used for guild, role, channel and member reads; the OAuth
credentials are used for login and for the user's own guild list.

## Login flow

1. The frontend's `/login` form verifies Turnstile, then redirects the browser
   to `<BACKEND_PUBLIC_URL>/Auth/Discord`.
2. We store a short-lived state, then send the browser to Discord.
3. Discord returns to `/Auth/Discord/Callback`; we exchange the code, create a
   session and redirect to `<FRONTEND_URL>/auth?token=...`.
4. The frontend stores that token in a 30-day httpOnly cookie and sends it as
   `Authorization` on every later call.

Session tokens are stored as SHA-256 hashes with a TTL index. A `403` carrying
`{"Terminated": true}` is what the frontend reads as a terminated account.

## Permissions

Two systems overlap, both resolved in `app/core/permissions.py`:

| Level | Name | Source |
|---|---|---|
| 3 | Management | `staff_management.management_role`, guild owner, or Discord Administrator |
| 2 | Administrator | `staff_management.admin_role` |
| 1 | Moderator | `staff_management.role` |
| 0 | None | everything else |

On top of that, a guild can switch to **custom mode** and map Discord roles to
fine-grained keys (`dashboard.<section>.view`, `dashboard.<section>.manage`,
`panel.<action>`, `panel.player.<command>`). A custom grant lets a member reach
a section their numeric level would not allow. `/{guild}/permissions/catalogue`
is the generated list of every valid key.

## Guild visibility

`/Users/Guilds` intersects the user's Discord guilds with the guilds the bot is
in, then keeps the ones where they have any level or custom grant.

The frontend additionally filters that list against `/Users/Affiliates`, so
that endpoint returns **every** guild the bot serves. Entries that also have a
document in `panel_affiliates` carry branding (name, slogan, logo); the rest are
ID-only, which allow-lists the guild without showing it in the affiliates UI.

## Live panel feed

`GET /sse/{guildId}?token=...` is a Server-Sent Events stream. Frames look like
`{"action": "...", "data": {...}}`; the frontend reacts by re-fetching only the
affected section, so payloads stay small.

Actions: `createModeration`, `updateModeration`, `deleteModeration`,
`startShift`, `endShift`, `toggleBreak`, `voidShift`, `newPriority`,
`priorityUpdated`, `priorityDeleted`, `newStaffRequest`,
`newAssistanceRequest`, `globalMessage`, `todoRaised`, `todoResolved`.

Frames come from our own mutations and from the bot, which pushes to:

| Endpoint | Auth | Raised as |
|---|---|---|
| `POST /{guild}/SyncStartShift?ID=` | `X-Static-Token` | `startShift` |
| `POST /{guild}/SyncEndShift?ID=` | `X-Static-Token` | `endShift` |
| `GET/POST /{guild}/SyncCreatePunishment?ID=` | `X-Static-Token` | `createModeration` |
| `GET/POST /{guild}/SyncDeletePunishment?ID=` | `X-Static-Token` | `deleteModeration` |
| `POST /Internal/{guild}/SyncWebhookLogs` | `X-Static-Token` | `commandLogged` |
| `POST /Internal/UpdatePermissionsCache/{guild}/{user}/{level}` | either | drops the cached level |
| `POST /Internal/{guild}/TriggerReminder` | `Authorization` | `reminderTriggered` |
| `POST /Internal/{guild}/Notify` | either | any action by name |
| `POST /Internal/Notifications` | either | creates a panel notification |

## Background work

Two loops start from the app lifespan.

`services/scheduler.py` answers To Do items whose deadline has passed, using
the item's default action. That has to happen with no browser open, so it
cannot live in the frontend. Each item is claimed with a conditional update, so
several workers are safe.

`services/scanner.py` polls the live ER:LC server, one task per guild that has
a live feature switched on, every 15 seconds while staff are connected and 30
when they are not. It exists separately from the bot's five minute
`iterate_prc_logs` because a two minute decision timer is meaningless if it can
take five minutes to notice. It detects rejoins after a kick, RDM bursts and
long range kills, and it warms the same snapshot cache the panel's own reads
use. A guild is only scanned when `ERLC.kick_timer.panel_managed`,
`ERLC.rdm_panel_managed` or `ERLC.calibration` is on, a server key exists, or
staff currently have the panel open, which is what the live map is drawn from.
`GetERLCPositions` also starts a guild's scan on demand so the map is not blank
while discovery catches up.

Both of those settings gate the equivalent handler in the bot off, so one event
raises one incident. The incident is mirrored into Discord through the bot's
`/send_panel_alert`, and its buttons answer it back through
`POST /Internal/{guild}/ResolveTodo/{id}`, which is the same claim and command
path the panel uses.

## Public routes

Most routes need a session. These deliberately do not, because the frontend
reaches them from public pages:

- `/Users/GetUserInfo/{id}`, `/Users/Affiliates`, `/Discord/BotProfile`
- `/Status/GetShards`, `/Status/GetUptimeSummary`, `/Status/{guild}/GetShard`
- `/Roblox/User/Username/{name}`, `/Roblox/User/{id}`
- `/Overview/PublicGuilds`, `/{guild}/GetServerOverview`, `/{guild}/GetGuildInformation`
- `/{guild}/GetGroupedERLCData` — **only** when that guild has enabled its
  public server page; staff sessions always get it.

## Endpoint map

| Area | Routes |
|---|---|
| Auth | `/Auth/Discord`, `/Auth/Discord/Callback`, `/Auth/Logout` |
| User | `/Users/Session`, `/Guilds`, `/ForceGuilds`, `/PinGuild/{id}`, `/GetUserInfo/{id}`, `/Preferences`, `/Stats`, `/Roblox`, `/RefreshProfile`, `/Affiliates` |
| Notifications | `/Users/Notifications`, `/{id}/Read`, `/ReadAll`, `/{id}`, `/All` |
| Whitelabel | `/Users/Whitelabel`, `/Assign`, `/Unassign`, `/{guild}/panel/whitelabel` |
| Discord | `/Discord/BotProfile`, `/Discord/UserAvatarsWithUsername`, `/{guild}/GetServerRoles`, `/GetServerChannels` |
| Status | `/Status/GetShards`, `/GetUptimeSummary`, `/{guild}/GetShard` |
| Roblox | `/Roblox/User/{id}`, `/User/Username/{name}`, `/UserComprehensive/{id}`, `/UserSearch`, `/Thumbnails` |
| Permissions | `/{guild}/permissions/me`, `/permissions/catalogue`, `/{guild}/permissions` (GET, PATCH) |
| Settings | `/{guild}/GetServerSettings`, `/SaveServerSettings`, documentation types, priority settings, punishment types, `/verification/message`, `/GenerateWebhookToken` |
| ER:LC | `/{guild}/GetGroupedERLCData`, `/GetERLCServerInformation`, `/SetERLCServerKey`, `/GetERLCDiscordLink`, `/GetERLCPlayers`, `/GetERLCBans`, `/GetERLC{Kill,Command,Mod,Join}Logs`, `/GetVehicleRestrictions` |

Every ER:LC read comes from one flagged `GET /v2/server` call cached in
`services/prc.py`, so a panel refresh costs a single upstream request rather
than one per section. Bans are the exception and stay on the v1 route. Rate
limit headers park a bucket on a 429 instead of retrying, and `/server/command`
is serialised per guild at one request per five seconds.
| Moderations | `/{guild}/GetModerations`, `/GetMyModerations`, `/CreateModeration`, `/UpdatePunishment`, `/DeletePunishment`, `/GetModeratorActivityInfo/{id}` |
| Shifts | `/{guild}/GetServerShifts`, `/GetActiveShifts`, `/CheckUserActiveShift`, `/{user}/GetUserShifts`, `/StartShift`, `/EndShift`, `/ToggleBreak`, `/AddTime/{id}`, `/RemoveTime/{id}`, `/ForceStartShift/{user}`, `/ForceEndShift/{id}`, `/VoidShift/{id}`, `/{user}/AdminToggleBreak`, snapshots |
| Infractions | `/{guild}/Infractions`, `/Infractions/{id}` (GET, PATCH, DELETE), `/Revoke`, `/CreateInfraction`, `/{user}/Infractions`, `/InfractionWavePremortem`, `/StartInfractionWave` |
| Presets | `/{guild}/GetServerPunishmentPresets`, `/SetServerPunishmentPreset`, `/EditServerPunishmentPreset`, `/DeleteServerPunishmentPreset` |
| Panel | `/{guild}/GetActivePriorities`, `/CreatePriority`, `/{id}/UpdatePriority`, `/{id}/AddPriorityComment`, `/GetActiveStaffRequests`, `/AckStaffRequest/{id}`, `/GetTodo`, `/ResolveTodo/{id}`, `/GlobalMessage`, `/GetPanelCommands`, `/LogPanelCommand`, 12 player commands, `/UnbanERLCPlayer/{ids}` |
| Sessions | `/{guild}/GetActiveSession`, `/CreateSessionVote`, `/StartSession`, `/EndSession`, `/GetSessionHistory`, `/SessionHistory/{id}` |
| LOA | `/{guild}/GetServerLOAs`, `/GetUserLOAs`, `/StartUserLOA`, `/{user}/ForceStartLOA`, `/{id}/AcceptLOA`, `/DenyLOA`, `/ForceEndLOA`, `/EndUserLOA`, `/EndMyLOA/{id}`, `/{id}/DeleteUserLOA` |
| Applications | `/{guild}/GetAllApplications`, `/CreateApplication`, `/{id}/GetApplication`, `/SaveApplication`, `/DeleteApplication`, `/GetAllResponses`, `/GetUserApplications`, `/SubmitResponse`, `/ApproveApplication`, `/DenyApplication`, `/AddComment`, `/DeleteResponse`, `/UnstageAllResponses` |
| Analytics | `/{guild}/GetAnalytics`, `/GetGuildAuditLogs` |
| Mass actions | `/{guild}/GetHistoricLogs`, `/GetPremortem`, `/RollbackCommands`, `/GetRollbackProgress` |
| Files | `/FileProxy/Upload`, `/FileProxy/{name}` |
| To Do | `/{guild}/GetTodo`, `/{guild}/ResolveTodo/{id}`, `/Internal/{guild}/ResolveTodo/{id}` |
| Calibration | `/{guild}/GetCalibration` |
| Map | `/{guild}/GetERLCPositions` |
| Realtime | `/sse/{guild}` |
| Webhooks | `/webhook/prc/{token}` |

Interactive docs are at `/docs` while the service is running.

## Collections

Bot-owned collections are used as-is: `settings`, `shift_management`,
`punishments`, `infractions`, `leave_of_absences`, `server_keys`, `oauth2`,
`sessions`, `analytics`, `punishment_types`, `saved_logs`, `recovery`.
Whitelabel instances live in `ERMProcessing.Instances`.

Panel-owned collections are created in the `UserIdentity` database and are all
prefixed `panel_`: `panel_sessions`, `panel_oauth_states`, `panel_preferences`,
`panel_notifications`, `panel_pinned_guilds`, `panel_audit_logs`,
`panel_permissions`, `panel_documentation`, `panel_priorities`,
`panel_staff_requests`, `panel_commands`, `panel_applications`,
`panel_application_responses`, `panel_affiliates`, `panel_punishment_presets`,
`panel_shift_snapshots`, `panel_session_history`, `panel_webhook_tokens`,
`panel_rollbacks`, `panel_uploads`, `panel_todo`, `panel_calibration`.

## Degradation

Every dependency is optional at boot, because a half-configured deployment
should still serve pages rather than 500:

- **No `MONGO_URL`** — data routes return empty collections.
- **Database unreachable** — `503` with a readable `message`, never a `401`
  (the frontend revokes the user's session on `401`).
- **No `DISCORD_BOT_TOKEN`** — role, channel and member lookups return empty.
- **No `BOT_API_TOKEN`** — actions needing the gateway fail with a clear message
  instead of hanging.
- **No ER:LC key for a guild** — `400` with a "no server key" message, which the
  frontend renders as "this server has not connected an ER:LC server yet".

## Tests

```bash
pip install pytest pytest-asyncio mongomock-motor
pytest
```

The suite drives the real ASGI app against an in-memory MongoDB with the
Discord, Roblox, PRC and bot-IPC clients stubbed, covering the login flow,
permission resolution, the shift lifecycle and its stream events, moderation
and infraction CRUD, LOA review, application submission and auto-grading, the
audit log, and the public/private split on live server data.
