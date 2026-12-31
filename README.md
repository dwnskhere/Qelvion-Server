# Qelvion

A private music server for your own files stored in Telegram, with a web panel, a BitChord
addon and a Subsonic/OpenSubsonic API.

## Deploy
1. Create a **new** bot, at least two empty MongoDB databases and a private channel with the bot as admin.
2. Set the values in `sample_config.env` as environment variables (or copy it to `config.env`).
3. Heroku: use the container stack (`heroku.yml`) on an always-on dyno. Elsewhere: `docker compose up -d`.
4. Sign in, set the base URL, add your channel, then use **Connect**.
5. For history scans, sign the Userbot in under Settings. It must be a member of the channel.

`UPSTREAM_REPO` must be this project's repository. A private repository needs a read-only token in the URL.
An update replaces `app/`, so commit your changes to the repository rather than editing the server.

## Back up
Download the backup under Tools. It holds settings, playlists, stars and tag edits.
Keep `SECRET_KEY` separately: saved secrets cannot be read without it.

## Origin and licence
Parts are adapted from [TGStremio](https://github.com/weebzone/Telegram-Stremio) (themes, interface
style, streaming approach). Released under GPL version 3; see `LICENSE`.
