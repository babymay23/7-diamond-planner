# 7-Diamond Planner

A responsive Flask planner with an offline-capable browser shell, local change queue, and shared PostgreSQL storage.

## Calendar and to-do list

The Calendar view shows a full month. Choose any date to add timed schedule events and optional images; dates with events are marked on the calendar. The separate To-do list is not tied to a calendar date, and tasks can be checked off independently. Existing weekday schedule items are moved to their next matching calendar date when the database is upgraded, and existing weekday tasks are carried into the separate to-do list.

## Render deployment

1. Upload the files in this folder to a GitHub repository.
2. Create two separate Neon PostgreSQL projects and copy both connection strings. Keep the connection strings private.
3. In Render, create a Blueprint from the GitHub repository and select `render.yaml`.
4. Create an OAuth 2.0 Web application client in Google Cloud Console. Add `https://YOUR-SERVICE.onrender.com/auth/google/callback` as an authorized redirect URI. In the Google OAuth consent screen, configure the app for external Google accounts, set the application home page to `https://YOUR-SERVICE.onrender.com`, set the privacy policy URL to `https://YOUR-SERVICE.onrender.com/privacy`, and publish it or add the intended users as test users.
5. In Render, set `DATABASE_URL` to the primary Neon connection string, `BACKUP_DATABASE_URL` to the second project's connection string, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` to the OAuth client values, and choose a strong `ADMIN_PASSCODE` for the owner/bootstrap admin. Render generates the private Flask session key for you; keep that key stable. Never put the Google client secret in source code or share it publicly.
6. In Render, open the deployed service and copy its public `onrender.com` URL. Set the Google OAuth redirect URI to exactly `https://YOUR-SERVICE.onrender.com/auth/google/callback`. Share the URL with classmates. The `/health` endpoint is used by Render to check that the service is running.
7. Open the URL online and sign in with Google on each device before using the planner.

All planner use requires a verified Google sign-in. A Google account is mapped to one planner profile using Google's stable account ID, with a unique verified email constraint to prevent duplicate registrations for the same Google identity/email. This guarantees one profile per Google account, not one profile per real person who may control multiple Google accounts. Sign out from the planner using the **Sign out** button.

The app uses SQLite when `DATABASE_URL` is unset, which is suitable for local development. Local mode mirrors data to a second SQLite file. Render Free has an ephemeral filesystem, so both shared databases must use Neon rather than local SQLite files.

Each accepted change is written to both databases. Schedule events can include an image; images are resized in the browser before syncing and are limited to 1.5 MB. If the primary database becomes unavailable, the app reads from the backup and attempts to restore the primary.

## Offline use

After signing in online, install the app from the browser menu (Android/Chrome or desktop Chrome/Edge); on iPhone/iPad, use Safari's Share menu and choose “Add to Home Screen”. Google sign-in and opening/reloading the planner require an internet connection. If you lose connectivity while the planner is already open, schedule changes are queued on that device until a connection returns. The queue then syncs to the shared database. Offline changes are not visible on other devices until they sync. The leaderboard, chat, and admin tools also require an internet connection.

## Profiles and presence

Each Google account has one shared planner profile and can set a username, short bio, and profile photo. Profile changes are mirrored to both databases. With online visibility enabled, an active browser refreshes its presence every 15 seconds; inactive sessions expire from the list after about 45 seconds. Presence is not backed up because it is temporary.

Settings lets each browser hide its profile from the online list. Signing in to the same Google account on multiple devices uses the same planner profile.

## Chat

The Chat tab has a public group conversation and direct conversations with saved profiles. Messages are stored in the shared databases; the view refreshes while open and shows the latest 100 messages in the selected conversation. Chat requires an internet connection.

Direct conversations are selected by profile ID and the server binds each sender to the profile associated with their verified Google sign-in. Chat is not end-to-end encrypted; do not send highly sensitive information.

The Admin button opens a panel protected by access codes. Use `ADMIN_PASSCODE` as the private owner/setup code, then add at least one named admin from the roster. The setup code can no longer start a new session after a named admin exists; the current setup session remains available until you sign out or it expires. Add classmates from the roster as members or admins. Members do not receive an access code. A new code is generated and shown once only when someone is added as an admin or promoted to admin; promoting a member replaces any previous code. Demoting an admin invalidates their code, and only admins can regenerate admin codes. Share admin codes privately. Admins can add or subtract up to 100 points for roster members and optionally record a note. The public Leaderboard tab shows active members' names and current point totals without showing point-change notes or granting point editing. The full roster and history remain admin-only. Sessions expire after eight hours.

## Availability and data retention

Render Free services can spin down after inactivity, so the first visit after a long idle period may take about a minute. Each Neon Free project has a 1 GB limit and no scheduled backups. Two projects protect against a single database failure, but they still share the same provider account. Browser-local copies can also be removed if that browser's site data is cleared. No free setup can guarantee data will never be deleted; keep independent exports if the schedule is important.

Anyone can open the service URL, but a verified Google sign-in is required before viewing or editing the shared schedule, using chat, or viewing the leaderboard. Keep admin access codes private: anyone who obtains one can manage the roster and scoreboard after signing in. The schedule, group chat, and leaderboard are shared among signed-in users; admin APIs enforce access on the server.
