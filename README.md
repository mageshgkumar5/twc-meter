#Metering your power consumption on your Tesla Wall Connector#

Track how much energy **each vehicle** draws from a Tesla Gen 3 (or Universal)
Wall Connector, split by time-of-use period, with an estimated cost per session.
The program will help meter the energy consumed by your Tesla wall Charger and apply your power rate plan to calculate the consumption per session.  One Python file and one HTML file, Python standard library only, running on an
always-on Mac at home. No Docker, no database server, no cloud service.

## The idea

A household with more than one EV shares one Wall Connector. The utility bill
shows total kWh and the Tesla app shows lifetime energy, but neither answers:

- How much did *each car* use this month, and what did it cost?
- Did a car charge at peak price when it should have waited for off-peak?

Questions this project had to answer along the way:

1. **Can the charger be read locally?** Yes. Gen 3 and Universal Wall Connectors
   on Wi-Fi expose an unauthenticated, read-only HTTP API on the home network
   (`/api/1/vitals`, `/api/1/lifetime`, `/api/1/version`, `/api/1/wifi_status`).
   It reports whether a car is plugged in, whether power is flowing, the current,
   voltage and the energy delivered this session.
2. **Can the charger tell which car is plugged in?** No. So the logger asks the
   official **Tesla Fleet API** at plug-in time which Tesla on your account is on
   a charger. If none is, the session belongs to another EV and gets a
   configurable label (default `EV`).
3. **How do you price a session correctly?** Energy is counted in small slices
   as it flows, and each slice is priced at the rate in effect at that moment.
   A charge that starts at 8:30 pm and runs past midnight is split between
   peak, partial-peak and off-peak automatically.

## How it works

```
Wall Connector ──Wi-Fi /api/1/vitals──► twc_meter.py run ──► SQLite (twc_meter.db)
                                              │                     │
                        Tesla Fleet API ◄─────┘ (at plug-in)        ▼
                        (which car?)                      twc_meter.py serve
                                                          dashboard on :4080
```

- **Logger** (`twc_meter.py run`): polls the charger every 30 seconds. A
  plug-in opens a session; each poll adds the energy delta, split by
  time-of-use period and priced; unplugging closes the session. If the logger
  restarts mid-session it resumes from the charger's own session counter, so no
  energy is lost.
- **Car identification** (optional), in this order:
  1. **Your own Teslas, through the Fleet API.** Once a car has charged steadily
     for two minutes, the logger asks the API which of your cars is charging at
     the same current as the Wall Connector. It asks again every 10 minutes
     until it gets an answer, because a sleeping car doesn't respond.
  2. **Any other car, by its steady charging current.** When the charger offers
     more than a car's onboard charger takes, each car settles at its own
     current, and the cars differ by a few tenths of an amp. For example, three
     cars on one 40 A Wall Connector over 20 sessions:

     | Car | Steady current |
     |---|---|
     | Model Y | 39.5–39.6 A |
     | Chevy Bolt (NACS adapter) | 40.0 A |
     | Another Tesla | 40.6 A, tapering for 75–125 min at the end |

     List the cars in `settings.json` under `cars`.
  3. Anything left gets `other_ev_label`. Sessions under 50 Wh are marked
     `(no charge)`.

  If one car is unplugged and another plugged in between two polls, the
  charger's session timer resets while the plug never reads as empty. The logger
  watches for that and starts a new session.

  The charger also reports `evse_state`, plug proximity voltage and pilot
  voltages. These are logged but not used to identify cars: one Model Y
  session used the same `evse_state` as the Bolt, and proximity voltage changed
  partway through another.
- **Dashboard** (`twc_meter.py serve`): a single page with summary cards,
  per-vehicle totals, a time-of-use donut, a monthly trend chart and a full
  session table. It can filter by month and vehicle, or show all time.
- **Storage**: SQLite plus a `sessions.csv` export for spreadsheets.

## Requirements

- Tesla **Gen 3 or Universal** Wall Connector on your home Wi-Fi (Gen 1/2 have no
  API; use a CT-clamp energy monitor instead)
- An always-on Mac on the same network (Linux works too, without the launchd
  installer)
- Python 3.9 or newer (macOS Command Line Tools include it)
- For car names: a Tesla account and a free Tesla developer application

## Setup

### 1. Find the Wall Connector and reserve its IP

1. If it isn't on Wi-Fi yet: Tesla app → **Add Product** → scan the QR code in the
   Quickstart Guide. It needs 2.4 GHz WPA2 Wi-Fi with no captive portal.
2. In your router's device list, find `TeslaWallConnector_XXXXXX` and create a
   **DHCP reservation** so its IP never changes.
3. Check it answers (use your IP):

   ```bash
   curl http://192.168.1.50/api/1/vitals
   ```

   You should get JSON with `vehicle_connected`, `session_energy_wh` and `grid_v`.

### 2. Get the code and configure it

```bash
git clone https://github.com/<you>/twc-meter.git ~/twc-meter
cd ~/twc-meter
cp settings.example.json settings.json
```

Edit `settings.json`:

| Key | Meaning |
|---|---|
| `host` | Wall Connector IP from step 1 |
| `poll_seconds` | Poll interval. Keep it at 30 or more; the charger's API can stop answering under heavy polling |
| `timezone` | Your IANA timezone, e.g. `America/Los_Angeles` |
| `other_ev_label` | Name for sessions no car is recognized in |
| `cars` | Optional list of `{"name": ..., "steady_a": ...}` cars to recognize by charging current (see below) |
| `steady_tolerance_a` | How close a session's steady current must be to a car's `steady_a` (default 0.25 A) |
| `tesla_app_domain` | Only for car identification (step 4) |

Then check the connection:

```bash
python3 twc_meter.py probe
```

### 3. Set your electricity rates

Open `twc_meter.py` and edit `TOU_PERIODS`, `SUMMER_MONTHS` and `RATES` near the
top. The defaults are an example time-of-use plan (peak 4–9 pm, partial-peak
3–4 pm and 9 pm–midnight, off-peak midnight–3 pm). Use the **all-in** $/kWh for
each period from your bill (generation plus delivery). Fixed daily charges are
left out.

### 4. (Optional) Name the cars with the Tesla Fleet API

1. At [developer.tesla.com](https://developer.tesla.com), create an application
   with scope `vehicle_device_data` and redirect URI
   `http://localhost:8585/callback`.
2. Tesla requires a domain you control. Generate an EC P-256 key pair and host
   the public key at
   `https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`
   (a free GitHub Pages site works):

   ```bash
   openssl ecparam -name prime256v1 -genkey -noout -out tesla_private.pem
   openssl ec -in tesla_private.pem -pubout -out tesla_public.pem
   ```

   Never publish `tesla_private.pem`.
3. Put that domain in `settings.json` as `tesla_app_domain`, then run:

   ```bash
   python3 twc_meter.py auth
   ```

   It registers your app, opens Tesla's own login page in your browser, and
   saves tokens to `tesla_config.json` (mode 600). Tokens refresh automatically.

Without this step, sessions are named only by charging current (below), or
labeled with `other_ev_label`.

### 4b. (Optional) Recognize cars by charging current

Let each car charge once, then run:

```bash
python3 twc_meter.py relabel
```

It lists every session with its steady current. Note each car's value and add
the cars to `settings.json`:

```json
"cars": [
  {"name": "Model Y", "steady_a": 39.55},
  {"name": "Chevy Bolt", "steady_a": 40.0}
]
```

Run `python3 twc_meter.py relabel --apply` to rename past sessions, and
`python3 twc_meter.py split --apply` to split old sessions where one car
replaced another between polls (both commands are dry runs without `--apply`).

This only works when the charger can supply more than a car takes. If a car
limits its own current, for example a Tesla set to 32 A, it stops matching.
Two cars whose values are closer together than `steady_tolerance_a` can't be
told apart.

### 5. Run it as background services (macOS)

```bash
bash install_twc_meter.sh
```

This installs two launchd daemons that start at boot and restart if they stop:
the logger and the dashboard. It asks for your Mac password once. Also turn on
**System Settings → Energy → Prevent automatic sleeping when the display is
off**, or the logger misses readings while the Mac sleeps. (The charger keeps
counting during gaps, and the logger catches up on wake.)

Open **http://localhost:4080/**, or `http://<mac-ip>:4080/` from a phone on the
same network. To listen on the Mac only, run the dashboard with
`serve --bind 127.0.0.1`.

## Commands

```bash
python3 twc_meter.py probe               # charger reachable? live readings + raw JSON
python3 twc_meter.py run                 # poll forever (what the daemon runs)
python3 twc_meter.py report              # this month, per car
python3 twc_meter.py report 2026-11      # a given month
python3 twc_meter.py serve [--port 4080] # dashboard
python3 twc_meter.py auth                # Tesla Fleet API setup
python3 twc_meter.py export              # rewrite sessions.csv
```

Example report:

```
Wall Connector energy, November 2026

Vehicle                Sessions  Wall kWh  Off-peak  Est. cost
--------------------------------------------------------------
Model Y                      21     560.3       96%    $131.20
Model 3                      19     612.8       62%    $214.10
EV                            5      61.0      100%     $13.79
--------------------------------------------------------------
Total                        45    1234.1       80%    $359.09
```

## Checking accuracy

The Wall Connector isn't a certified revenue meter. To spot-check it, download
your utility's 15-minute interval data (Green Button), pick one overnight
session, subtract your usual overnight base load, and compare. It should agree
within a few percent.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `probe` can't connect | IP changed (reserve it), Mac is on a guest network, or the charger's Wi-Fi is dozing. Try again after a moment |
| Log shows brief "Can't reach the Wall Connector" | Normal: the charger's Wi-Fi radio sleeps when idle. Sessions aren't affected |
| "No route to host" | macOS Local Network privacy blocked the process. Run it via the launchd installer, which is exempt |
| Session labeled `EV` | The car isn't on your Tesla account, the car was asleep, or the Fleet API was unreachable at plug-in |
| Fleet API HTTP 412 | Re-run `python3 twc_meter.py auth` |
| Costs look wrong | Update `RATES` / `TOU_PERIODS` for your current plan |

## Notes

- The Wall Connector API is undocumented and has no password. Keep it on your
  LAN; never port-forward it. A firmware update could change it.
- Per-car history starts the day you install this. The charger's own history
  doesn't record which car charged.
- Everything except the optional Fleet API call stays on your network.

## License

MIT
