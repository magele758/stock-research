# QuantLab daily sync timer

User systemd units for the incremental market sync and paper-trading report.

Schedules, both in `Asia/Shanghai`:

- Monday–Friday 16:20, after A-share cash close and the daily CN quote refresh
- Tuesday–Saturday 06:30, after the US cash close

`Persistent=true` runs a missed slot on the next boot. `RandomizedDelaySec=120` spreads the start by up to two minutes.

## Layout assumption

The unit files use `%h/stock-research` as the checkout and `%h/stock-research/.venv/bin/python` as the interpreter. `%h` is the invoking user's home directory. Nothing in these units hardcodes a username, host, or address.

Optional environment file (leading `-` means a missing file is ignored):

```text
%h/.config/opc-services/quantlab.env
```

Recognized variables:

```bash
QUANT_LAKE_DIR=/absolute/path/to/quant-lake
QUANTLAB_DAILY_WEBHOOK_URL=
FEISHU_WEBHOOK_URL=
```

`QUANTLAB_DAILY_WEBHOOK_URL` is preferred. `FEISHU_WEBHOOK_URL` is the fallback. Leave both unset to skip the notification. The pipeline still exits 0 when the webhook itself fails. Do not commit this file.

## Install

From the repository root:

```bash
mkdir -p "${HOME}/.config/systemd/user"
cp deploy/systemd/quantlab-daily-sync.service "${HOME}/.config/systemd/user/"
cp deploy/systemd/quantlab-daily-sync.timer "${HOME}/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now quantlab-daily-sync.timer
```

Enable lingering so the timer fires when that user has no graphical session:

```bash
loginctl enable-linger "${USER}"
```

## Different checkout path

Drop in an override. Clear `ExecStart` before setting the new one.

```bash
mkdir -p "${HOME}/.config/systemd/user/quantlab-daily-sync.service.d"
cat > "${HOME}/.config/systemd/user/quantlab-daily-sync.service.d/override.conf" <<'EOF'
[Service]
WorkingDirectory=%h/src/stock-research
Environment=PYTHONPATH=%h/src/stock-research/packages/quant-core/src
ExecStart=
ExecStart=%h/src/stock-research/.venv/bin/python %h/src/stock-research/scripts/run_daily_pipeline.py --mode incremental
EOF
systemctl --user daemon-reload
```

Replace `%h/src/stock-research` with the real checkout. Keep paths inside the unit generic (`%h` or an env var). Do not commit a host address, a login name, or a secret.

## Run once

```bash
systemctl --user start quantlab-daily-sync.service
systemctl --user status quantlab-daily-sync.service
```

Equivalent foreground command, from the repository root:

```bash
PYTHONPATH=packages/quant-core/src .venv/bin/python scripts/run_daily_pipeline.py --mode incremental
```

Useful flags: `--skip-sync`, `--skip-paper`, `--reset-paper`, `--mode full`, `--json`.

Reports land in `data/reports/daily/YYYY-MM-DD.md` and `.json`.

## Logs and timer

```bash
systemctl --user list-timers quantlab-daily-sync.timer
journalctl --user -u quantlab-daily-sync.service -n 200 --no-pager
journalctl --user -u quantlab-daily-sync.service -f
```

Stop the schedule without deleting the units:

```bash
systemctl --user disable --now quantlab-daily-sync.timer
```
