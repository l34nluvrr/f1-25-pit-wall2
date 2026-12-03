# Putting F1 25 Pit Wall on the internet (free)

You do this once. Total time about 15 minutes, no command prompt needed.

## What you are making

```
PS5 --UDP--> your PC (uploader) --HTTPS--> the website (Render) --> any browser
```
The PS5 can only send UDP, and free hosts only accept web traffic, so each driver runs the small
**uploader** on their PC. The website gives every signed-in driver the uploader already set up
with their private key.

## Steps

1. **Put the files on GitHub.** Make a free account at github.com, click New repository (name it
   `f1-25-pit-wall`, Private is fine), then "uploading an existing file" and drag in the *contents*
   of this folder (`f1engineer`, `render.yaml`, `requirements.txt`, `.python-version`, ...). Commit.
2. **Make a free account at render.com** and sign in with GitHub.
3. Click **New > Blueprint**, pick your repository, and click **Apply**. Render reads `render.yaml`,
   creates the service and invents a random `PITWALL_SECRET` for you.
4. When the deploy says **Live**, open the `https://f1-25-pit-wall-xxxx.onrender.com` address Render shows.
   You should see the sign-in page. Create your account and follow the Setup page.
5. Send that address to your friends. Each one creates their own account.

## Good to know (free tier, checked on Render's pages October 2026)

* **It sleeps after 15 minutes with no traffic** and takes about a minute to wake. The uploader keeps
  retrying, so start it, wait a minute, then start your session. While you race, the uploader's traffic
  keeps it awake.
* **750 free hours a month** for the whole Render workspace. If you run out, free services stop until next month.
* **The disk is wiped on every restart.** Accounts survive anyway (they live in the key you saved, not in a
  database), but each driver's live session and learned track maps start empty after a restart.
* **Never change or delete `PITWALL_SECRET`** (Render > your service > Environment). Changing it invalidates every key.
* Render counts outbound data. A few friends is fine; if the site becomes popular, Render's free limit or
  fair-use rules may suspend it, and a small paid plan or a cheap VPS is the next step.

## Running it on your own PC to try it first

    set PITWALL_SECRET=anything-long-at-least-16-chars
    python -m f1engineer.hosted --port 8080

Open http://localhost:8080 . (`--dev` skips the secret and uses a throwaway one.)

## Settings (Render > Environment)

| Name | What it does |
|---|---|
| `PITWALL_SECRET` | Signs every account key. Required. Keep it. |
| `PITWALL_TRUST_PROXY` | `1` on Render (so the real HTTPS address and visitor IPs are used). |
| `PITWALL_MAX_RIGS` | Most drivers streaming at once. Default 40. A free instance has 0.1 CPU, so start low (10-15). |
| `PITWALL_IDLE_MIN` | Forget a driver's session after this many idle minutes. Default 20. |
| `PITWALL_BLOCKED` | Comma-separated account ids to ban (an id is the `i` field inside a key; ask if you need to find one). |
| `PITWALL_SITE_URL` | Only if the uploader's zip shows the wrong address. |

## Honest limits of open sign-up

Anyone can create an account, and the server cannot list accounts. The protections are: sign-up and
sign-in rate limits, a cap on simultaneous drivers, size limits on uploads, and the block list.
If strangers abuse it, set `PITWALL_BLOCKED`, lower `PITWALL_MAX_RIGS`, or rotate `PITWALL_SECRET`
(which signs everyone out, including your friends).
