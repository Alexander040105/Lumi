# Lumi Monitoring Automation

Legitimate, transparent synthetic traffic monitoring for the Vercel-hosted **Lumi** application to collect utilization proof and availability/latency metrics.

## Ethical Boundaries

- **Explicit allowlist only:** Targets only `lumi-frontend-xi.vercel.app` and `lumi-backend-ten.vercel.app` over HTTPS.
- **Transparent identification:** Sends a descriptive `User-Agent` and `X-Synthetic-Traffic: true` on every request so Vercel logs can filter synthetic checks cleanly.
- **No spoofing or unauthorized writes:** Read-only/idempotent endpoints run by default; AI and write endpoints are disabled unless explicitly enabled (`ENABLE_AI_ENDPOINT=true` / `ENABLE_WRITE_ENDPOINTS=true`) and capped at `<= 1/hour`.

## File Layout

```text
lumimonitoring/
├── main.py          # Core HTTP client, CLI flags, and loop runner
├── config.py        # Allowlist, .env loading, endpoint definitions
├── logger.py        # Rotating logger (5MB x 3), CSV writer, --report
├── scheduler.py     # Windows Task Scheduler XML setup + catch-up/lock logic
├── utils.py         # Headers, retry/backoff (1s/2s/4s), circuit breaker
├── .env.example     # Environment template
└── README.md        # Setup, verification, uninstall, troubleshooting
```

## Setup

1. Install Python dependencies (using your virtual environment):
   ```powershell
   pip install requests python-dotenv
   ```
2. Copy `.env.example` to `.env` inside `lumimonitoring/`:
   ```powershell
   Copy-Item lumimonitoring\.env.example lumimonitoring\.env
   ```

## Endpoints & Daily Quota Estimate

At the default 15-minute interval (`96 cycles/day`):

| Endpoint | Method | Interval | Timeout | Daily Requests |
|---|---|---|---|---|
| `/api/v1/health` | `GET` | 15 min | 20s | 96 |
| `/api/v1/energyhub/overview` | `GET` | 15 min | 20s | 96 |
| `/api/v1/ecosim/municipalities` | `GET` | 15 min | 20s | 96 |
| `lumi-frontend-xi.vercel.app/ecosim` | `GET` | 15 min | 20s | 96 |
| **Total (Always-Allowed)** | — | — | — | **384 / day (~11.5k / mo)** |
| `/api/v1/ecosim/?include_ai=true` *(opt-in)* | `POST` | >= 60 min | 60s | <= 24 / day |
| `/api/v1/simulations` *(opt-in + token)* | `POST` | >= 60 min | 20s | <= 24 / day |

- **Vercel Hobby limit:** ~1M invocations/month — 11.5k/month is ~1.1% of quota.
- **Supabase:** Read-only endpoints hit cached/lightweight queries well within free-tier egress/request limits.
- **Gemini API:** Disabled by default (`ENABLE_AI_ENDPOINT=false`). Keep `<= 1/hour` if enabled to avoid 504s and quota exhaustion.

## Verification Before Deployment

1. **Dry run** (prints planned URLs, redacted headers, and quota estimate without sending traffic):
   ```powershell
   python lumimonitoring\main.py --dry-run
   ```
2. **Single live test**:
   ```powershell
   python lumimonitoring\main.py --once
   ```
3. Inspect the Vercel **Logs** tab (filter by `X-Synthetic-Traffic: true`), confirm `lumimonitoring\monitor_log.csv` has valid rows, and verify no `504` or timeout errors occurred.
4. **View telemetry report** (success rate, p50/p95 latency, error summary):
   ```powershell
   python lumimonitoring\main.py --report
   ```

## Windows Task Scheduler Setup (Runs Even When Editors Are Closed)

Because the scheduled task launches `pythonw.exe` under Windows Task Scheduler (`InteractiveToken`, `IgnoreNew`, `StartWhenAvailable`, 15-min indefinite repetition), it continues running in the background after you close VS Code / Antigravity and automatically resumes when you log back in after a reboot or sleep.

Register and start immediately:

```powershell
python lumimonitoring\main.py --start-task
```

Or register only (starts on next logon) and check status:

```powershell
python lumimonitoring\main.py --install-task
python lumimonitoring\main.py --task-status
```

Equivalent manual command configured in the task action:

```powershell
C:\path\to\venv\Scripts\pythonw.exe C:\Users\Admin\Documents\GitHub\Lumi\lumimonitoring\main.py --loop
```

## How to Turn Off Continuous Monitoring

### Option 1: Stop and Permanently Uninstall (Recommended after your 1-week run)

Stops the active background `pythonw.exe` loop **and** deletes the `LumiMonitoring` Task Scheduler job so it does not restart on next logon:

```powershell
python lumimonitoring\main.py --uninstall-task
```

### Option 2: Pause Temporarily (Keep Task Registered)

Stops the currently running `pythonw.exe` background process without deleting the scheduled task (note: Task Scheduler's 15-minute trigger or next logon will restart it unless disabled/uninstalled):

```powershell
python lumimonitoring\main.py --stop
```

### Option 3: Manual Windows Commands / GUI

- **PowerShell:**
  ```powershell
  schtasks /End /TN LumiMonitoring
  schtasks /Delete /TN LumiMonitoring /F
  Get-Process pythonw -ErrorAction SilentlyContinue | Stop-Process
  ```
- **Task Scheduler GUI:** Press `Win + R` → run `taskschd.msc` → click **Task Scheduler Library** → right-click **LumiMonitoring** → **End** (to stop now) and **Disable** or **Delete** (to prevent future runs).
- **Verify stopped:**
  ```powershell
  python lumimonitoring\main.py --task-status
  Test-Path lumimonitoring\monitor.lock
  ```

## Troubleshooting Checklist

- **Task Scheduler "Last Run Result" codes:**
  - `0x0`: Completed normally.
  - `0x41301` (`267009`): Task is currently running — expected while `--loop` is active.
  - `0x1`: Python exited with error — check `lumimonitoring\monitor.log`.
  - `0x2` / `0x80070002`: `pythonw.exe` or `main.py` path not found.
  - `0x8007010B`: Invalid "Start in" working directory.
- **Wrong working directory:** Ensure Task Scheduler **Start in** is set to `C:\Users\Admin\Documents\GitHub\Lumi\lumimonitoring`.
- **Venv not found:** Always register using the venv's full `Scripts\pythonw.exe` path (or run `.\venv\Scripts\Activate.ps1` before `--install-task`).
- **`.env` not loading:** Confirm `.env` is inside `lumimonitoring\` (same directory as `main.py`), not named `.env.txt`.
- **SSL or proxy errors:** If `requests` fails where your browser succeeds, inspect `HTTPS_PROXY` / `HTTP_PROXY` / `REQUESTS_CA_BUNDLE` environment variables or corporate TLS certificates.
