# roku-simple-remote

Big-button, elderly-friendly Phone-as-Remote PWA + zero-dependency Python LAN proxy for Roku TVs via the External Control Protocol (ECP on port `8060`).

Built for a 2026 Roku 43" Select Series 4K TV (`43R4E5`, Roku OS), giving fixed custom channel numbers (e.g. **52 → PBS**) on a phone home screen with no app-store install required.

## Why a local proxy?

Browsers block an HTTPS web page from sending plain HTTP requests to a TV on port `8060` (mixed content + CORS). Running `server.py` on any always-on machine on the same Wi-Fi (Raspberry Pi, Mac, Linux box, or laptop) serves the mobile web app and proxies ECP calls cleanly over the LAN.

## 1. Enable ECP on the Roku TV

On the TV:
1. **Settings → System → Advanced system settings → Control by mobile apps → Network access → Enabled** (defaults to *Limited* on modern Roku OS).
2. Optional (for waking the TV with **Power**): **Settings → System → Power → Fast TV Start → Enabled**.

## 2. Try it in Demo Mode (no TV needed)

Requires only Python 3 (standard library, no `pip install`):

```bash
python3 server.py --demo --port 8080
```

Open `http://localhost:8080` (or `http://<your-computer-ip>:8080` from a phone on the same Wi-Fi).

## 3. Connect to your Roku TV

Pass the TV's IP directly or let SSDP auto-discover it:

```bash
# Explicit IP (or set ROKU_IP=192.168.1.50)
python3 server.py --roku-ip 192.168.1.50

# Auto-discover via SSDP (ST: roku:ecp)
python3 server.py --discover
```

## 4. Customize `channels.json`

While connected to the TV, open:

```
http://<server-ip>:8080/api/discover-lineup
```

This returns your TV's actual Live TV tuner channels (`/query/tv-channels`) and installed app IDs (`/query/apps`) as JSON. Edit `channels.json` (reloaded on every request, no restart needed):

```json
{
  "channels": [
    { "number": "52", "name": "PBS", "type": "dtv", "channel": "2.1" },
    { "number": "99", "name": "PBS App", "type": "app", "appId": "23353" }
  ]
}
```

- `type: "dtv"` tunes Live TV via `POST /launch/tvinput.dtv?ch=<ch>&chan=<ch>&lcn=<ch>`.
- `type: "app"` launches a Roku app via `POST /launch/<appId>` (optional `contentId` and `mediaType`).
- Typing a number not in `channels.json` falls back to tuning that number directly on `tvinput.dtv`.

## 5. Pin to Phone Home Screen (PWA)

- **iPhone (Safari):** Open `http://<server-ip>:8080` → tap **Share** → **Add to Home Screen**.
- **Android (Chrome):** Open `http://<server-ip>:8080` → tap **⋮** → **Add to Home screen** / **Install app**.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
