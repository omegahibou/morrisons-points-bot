# Morrisons Points Bot

A Discord bot that checks the Morrisons More points on one or more accounts at once, handy for a whole family. You type the accounts into a private form each time and the bot replies with each one's points, plus a text file summary you can keep.

**Nothing is stored.** No emails or passwords are kept anywhere. The bot opens a fresh browser for each account, reads the points, then throws everything away.

## Commands

Only you (the `OWNER_ID`) can use these.

| Command | What it does |
|---|---|
| `/check` | Opens a private form. Paste your accounts, and it checks them all and replies with the points |
| `/code` | Gives the bot the sign-in code Morrisons emails or texts you, if it asks for one |
| `/screenshot` | Shows what the bot's browser saw last time, handy if something breaks |

### The /check form

Put **one account per line**, with a `|` bar between the parts:

```
Mum | mum@example.com | herpassword
Dad | dad@example.com | hispassword
me@example.com | mypassword
```

The name (Mum, Dad...) is optional. If you leave it out, the email is used as the name. The `|` is the `\` key with Shift. You can also use commas instead of bars.

The bot checks each account one at a time (so Morrisons doesn't think it's a robot) and replies with:
- A summary showing each account's points and how many £5 Fivers they're worth
- A `.txt` file listing each account's email, password and points, so you can keep track

Both only appear to you. If Morrisons asks for a sign-in code for an account, the bot pings you and you reply `/code 123456`.

## Setup

### 1. Make the Discord bot

1. Go to https://discord.com/developers/applications and click **New Application**. Call it "Morrisons Points".
2. Open **Bot**, click **Reset Token** and copy the token. That's your `DISCORD_TOKEN`.
3. Open **OAuth2 > URL Generator**, tick `bot` and `applications.commands`, then under Bot Permissions tick **Send Messages**, **Embed Links** and **Attach Files**.
4. Open the link at the bottom and add the bot to your server.
5. To get your user ID, turn on Developer Mode in Discord (Settings > Advanced), then right-click your name and pick **Copy User ID**. That's your `OWNER_ID`. Do the same on your server for `GUILD_ID` if you want the commands to appear instantly.

### 2. Put the code on GitHub

1. Create a new **private** repository on GitHub, for example `morrisons-points-bot`.
2. Upload all the files in this folder.

### 3. Deploy on Railway

1. On https://railway.com click **New Project > Deploy from GitHub repo** and pick the repo. Railway sees the `Dockerfile` and builds it.
2. Open the service, go to **Variables** and add:
   - `DISCORD_TOKEN` — the bot token from step 1
   - `OWNER_ID` — your Discord user ID
   - `GUILD_ID` — your server ID (optional, makes the commands appear straight away)
3. Railway builds and deploys. When the logs say `Logged in to Discord as ...`, type `/check` in your server and paste your accounts.

No database or volume is needed, because the bot saves nothing.

## If something goes wrong

- **"Couldn't spot the points balance"**: run `/screenshot` and send the picture to Claude so the bot can be pointed at where Morrisons shows the number.
- **Wrong password message**: double-check that account's line in the `/check` form.
- **Captcha**: the bot stops for that account and tells you. Sign in to that account once yourself at groceries.morrisons.com, wait a while, then try again.
- **Commands don't show up**: set `GUILD_ID` so they appear instantly, or wait up to an hour.
