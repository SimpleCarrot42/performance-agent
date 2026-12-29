# General context

This file is the agent's persistent memory. The prompt composer includes it in
every run, and each run appends a short record below (the newest 10 are kept).

## Machine notes
- The agent runs as an unprivileged user. Changing system service state or
  `/proc/sys` values needs root; systemd user units work with `systemctl --user`.
- Scheduled jobs on this host are systemd timer units (there is no classic
  crontab), so `cronjob` manages `<name>.timer` units.
