# 7-Diamond Planner

A responsive Flask planner with an offline-capable browser shell, local change queue, and shared PostgreSQL storage.

## Calendar and to-do list

The Calendar view shows a full month. Choose any date to add timed schedule events and optional images; dates with events are marked on the calendar. The separate To-do list is not tied to a calendar date, and tasks can be checked off independently. Existing weekday schedule items are moved to their next matching calendar date when the database is upgraded, and existing weekday tasks are carried into the separate to-do list.

## Render deployment

1. Upload the files in this folder to a GitHub repository.
2. Create two separate Neon PostgreSQL projects and copy both connection strings. Keep the connection strings private.
3. In Render, create a Blueprint from the GitHub repository and select `render.yaml`.
4. When prompted, set `DATABASE_URL` to the primary Neon connection string, `BACKUP_DATABASE_URL` to the second project's connection string, and choose a strong `ADMIN_PASSCODE` for the owner/bootstrap admin. Render generates the private Flask session key for you; keep that key stable because access codes are protected with it. Keep the database URLs and passcodes private.
5. In Render, open the deployed service and copy its public `onrender.com` URL. Share that URL with classmates; the planner itself is public and does not require an account or school email. The `/health` endpoint is used by Render to check that the service is running.
6. Open the URL online once on each device before installing or using it offline.

The app uses SQLite when `DATABASE_URL` is unset, which is suitable for local development. Local mode mirrors data to a second SQLite file. Render Free has an ephemeral filesystem, so both shared databases must use Neon rather than local SQLite files.

Each accepted change is written to both databases. Schedule events can include an image; images are resized in the browser before syncing and are limited to 1.5 MB. If the primary database becomes unavailable, the app reads from the backup and attempts to restore the primary.

## Offline use

After the first online visit, install the app from the browser menu (Android/Chrome or desktop Chrome/Edge); on iPhone/iPad, use Safari's Share menu and choose “Add to Home Screen”. The app shell and that browser's saved schedule can then open offline. Schedule changes made offline are kept on that device and queued until a connection returns. The queue then syncs to the shared database. Offline changes are not visible on other devices until they sync. The public leaderboard and admin tools require an internet connection.

## Profiles and presence

Each browser can save a shared username, short bio, and profile photo. Profile changes are mirrored to both databases. With online visibility enabled, an active browser refreshes its presence every 15 seconds; inactive sessions expire from the list after about 45 seconds. Presence is not backed up because it is temporary.

Settings lets each browser hide its profile from the online list. Profiles are identified per browser, so a person using multiple devices may appear as more than one profile.

## Chat

The Chat tab has a public group conversation and direct conversations with saved profiles. Messages are stored in the shared databases; the view refreshes while open and shows the latest 100 messages in the selected conversation. Chat requires an internet connection.

Direct conversations are selected by profile ID, but planner profiles are not authenticated. Anyone with the public link can impersonate a profile or access its direct conversation through the chat API. Treat these as informal messages only; do not send private or sensitive information.

The Admin button opens a panel protected by access codes. Use `ADMIN_PASSCODE` as the private owner/setup code, then add at least one named admin from the roster. The setup code can no longer start a new session after a named admin exists; the current setup session remains available until you sign out or it expires. Add classmates from the roster as members or admins. Members do not receive an access code. A new code is generated and shown once only when someone is added as an admin or promoted to admin; promoting a member replaces any previous code. Demoting an admin invalidates their code, and only admins can regenerate admin codes. Share admin codes privately. Admins can add or subtract up to 100 points for roster members and optionally record a note. The public Leaderboard tab shows active members' names and current point totals without showing point-change notes or granting point editing. The full roster and history remain admin-only. Sessions expire after eight hours.

## Availability and data retention

Render Free services can spin down after inactivity, so the first visit after a long idle period may take about a minute. Each Neon Free project has a 1 GB limit and no scheduled backups. Two projects protect against a single database failure, but they still share the same provider account. Browser-local copies can also be removed if that browser's site data is cleared. No free setup can guarantee data will never be deleted; keep independent exports if the schedule is important.

Anyone with the public service URL can view and edit the shared schedule, including its event images, use the public group chat, and view the public leaderboard. Keep admin access codes private: anyone who obtains one can manage the roster and scoreboard. The schedule, group chat, and leaderboard are intentionally public; admin APIs enforce access on the server.
