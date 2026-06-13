# Paimon 👹

**Python Monitor** — lightweight macOS system monitor served over HTTP. Shows CPU, RAM, GPU, CPU/GPU temperature, and battery stats alongside a live log tail — all in a single-page dashboard accessible from any machine on the network.

Named after that damned demon, because MacMon, PyMon were already taken. 😞

## Dependencies

```bash
pip install psutil
```

For CPU & GPU temperature:

```bash
brew install macmon
```

If `macmon` is not installed, the temperature cards will show a prompt to install it instead of values.

## Usage

```bash
# defaults: tails /var/log/system.log on port 8765
python paimon.py

# custom tail file
python paimon.py /path/to/file.log

# custom tail file + port
python paimon.py /path/to/file.log 9000
```

Open `http://<mac-ip>:8765` from any browser on the same network.

## Dashboard controls

All configurable live from the web UI without restarting the script:

| Control | Description | Default |
|---|---|---|
| Refresh | Stats polling interval (seconds) | 2s |
| Tail file | Path to the log file to tail | `/var/log/system.log` |
| Lines | Number of log lines to display | 10 |

## Design

Single Python file. Uses `psutil` for system metrics, `ioreg` / `system_profiler` for GPU stats, `macmon pipe` for CPU/GPU temperatures, Python's built-in `http.server` with `ThreadingMixIn` for concurrent connections, and Server-Sent Events (SSE) for real-time push to the browser. No external JS/CSS/HTML files.
