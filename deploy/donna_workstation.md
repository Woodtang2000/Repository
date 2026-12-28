# Donna's workstation: the permanent work loop (Mac mini, user alliantoperator)

A LaunchAgent runs `~/Donna/donna_worker.sh` every minute while Donna's user is logged in. The script asks the
server for the next Alliant job (a cheap request; nothing happens when the queue is empty). When there is one, it starts
Claude Code with Chrome connected, and that one session works **around the clock in one Alliant tab**: each job, its
report, then it waits for the next with `next_job.sh` (a quiet loop that checks every 30 seconds) and clicks the Alliant
title bar every 5 minutes so Alliant never goes idle. It ends at 4 AM and launchd starts the next one a minute later.
If she finds Alliant signed out she alerts Scott; if her workstation stops checking in for 20 minutes, the server
alerts him (WATCHDOG_MINUTES). Every run is
logged in `~/Donna/logs/<date>.log`. launchd never starts a second copy while one is still running, so she takes one
job at a time. "Donna pause" in Scott's private messages stops her taking jobs; a job lost for 30 minutes goes back in
the queue.

## Before installing

- Close the Claude Code window that's running the `/loop` (type `/exit`), so two loops don't take jobs.
- **Only Donna's Chrome may be connected to her Claude account.** A background run can't answer "Several Chrome
  browsers are connected: which one?". Either give Donna her own Claude account (sign in to it in Claude Code with
  `claude /login` and in the Claude extension in her Chrome), or sign the Claude extension out of the other browsers.
- Run `claude --chrome` once by hand and accept anything it asks (permissions, which browser), then `/exit`.
- **Give her a long-lived token for unattended runs** (12/27: her browser login hit its time limit at 6:08 PM on
  12/23 and every run after that failed with "Failed to authenticate: this login reached its time limit"). Run
  `claude setup-token`, sign in as Donna's Claude account, then save the token it prints without showing it:
  `read -s T && printf %s "$T" > ~/.donna_claude_token && chmod 600 ~/.donna_claude_token && unset T` (paste, Return).
  The script reads it from that file. Never put the token in Slack, email, git or the Hub. It lasts about a year;
  when the log shows "Failed to authenticate" again, run `claude setup-token` again.

Her background runs load **none of her Claude account's connectors** (Gmail, Drive, Slack…):
`ENABLE_CLAUDEAI_MCP_SERVERS=false` in the script. An Alliant job only needs Chrome; a connector would let an
unattended run read her inbox (sign-in codes) or post as her.

## Install (paste in Terminal on the Mac mini, as Donna's user)

```
mkdir -p ~/Donna/logs ~/Library/LaunchAgents
cat > ~/Donna/next_job.sh <<'EOF'
#!/bin/bash
# Wait (quietly, up to 5 minutes) for Donna's next Alliant job and print it; prints NONE if there wasn't one.
# Her all-day session runs this between jobs, so waiting costs nothing; on NONE she nudges Alliant awake and runs it again.
KEY="$(cat "$HOME/.donna_worker_token")"
for i in $(seq 1 10); do
  JOB="$(curl -s --max-time 20 -H "Authorization: Bearer $KEY" https://chat.snowwhitelinen.com/api/donna/jobs/next)"
  case "$JOB" in *'"id"'*) echo "$JOB"; exit 0 ;; esac
  sleep 30
done
echo NONE
EOF
chmod +x ~/Donna/next_job.sh
cat > ~/Donna/donna_worker.sh <<'EOF'
#!/bin/bash
# Donna's Alliant work loop: launchd runs this every minute (deploy/donna_workstation.md in the Service Desk repo).
# One Claude session at a time, around the clock, in one Alliant tab: it keeps Alliant awake between jobs and ends at
# 4 AM so the next one starts fresh (same Alliant session, new tab, no sign-in). A fresh Chrome each morning clears the
# old tabs.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
# Long-lived token from `claude setup-token` (a browser login expires and can't be renewed unattended)
[ -f "$HOME/.donna_claude_token" ] && export CLAUDE_CODE_OAUTH_TOKEN="$(cat "$HOME/.donna_claude_token")"
export BASH_DEFAULT_TIMEOUT_MS=600000 BASH_MAX_TIMEOUT_MS=600000   # her 5-minute waits for the next job
LOG="$HOME/Donna/logs/$(date +%F).log"
# 11/17: no sessions from 3:45 to 4:00. A session started then sees "4 AM", stops in seconds, and leaves a tab behind.
HM=$(date +%H%M)
if [ "$HM" -ge 0345 ] && [ "$HM" -lt 0400 ]; then exit 0; fi
# Once a day, before the 4 AM session: a fresh Chrome, so yesterday's tabs don't pile up. Nothing else is running
# (launchd never starts a second copy), and quitting this way skips Chrome's "Leave site?" box. Alliant keeps running on
# the remote desktop; the new session's tab reconnects to it, as it does every morning.
FRESH="$HOME/Donna/logs/.chrome-fresh-$(date +%F)"
if [ "$HM" -ge 0400 ] && [ "$HM" -lt 0500 ] && [ ! -e "$FRESH" ]; then
  touch "$FRESH"
  echo "=== $(date) fresh Chrome: closing yesterday's tabs" >> "$LOG"
  pkill -x "Google Chrome"; sleep 5
  open -a "Google Chrome"; sleep 20
fi
echo "=== $(date) session starts" >> "$LOG"
cd "$HOME/Donna"
ENABLE_CLAUDEAI_MCP_SERVERS=false claude -p --chrome --permission-mode auto "You are Donna at your Alliant workstation, \
working around the clock in ONE Alliant tab, the way a person keeps Alliant open all day. \
Get your rules first: curl -s -H \"Authorization: Bearer \$(cat ~/.donna_worker_token)\" \
https://chat.snowwhitelinen.com/api/donna/jobs/rules . Follow them exactly, including reading your Alliant notes and \
your notebook. Open Alliant once, in one tab, and keep it open. Then loop: run ~/Donna/next_job.sh (it waits up to 5 \
minutes and prints the next job, or NONE). A job: do it and report it with the curl command in the rules. NONE: keep \
Alliant awake as your rules say (one click on the Alliant window's title bar, nothing else; if Alliant is signed out, \
send the alert in your rules), then run it again. Never close the tab, never open a new one, never start over. Keep \
going until 4 AM Alaska time (check with: date), then stop (a fresh session starts right after). Always report every \
job you take, even if you have to stop." >> "$LOG" 2>&1
echo "=== $(date) session done (exit $?)" >> "$LOG"
EOF
chmod +x ~/Donna/donna_worker.sh
cat > ~/Library/LaunchAgents/com.donna.worker.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.donna.worker</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$HOME/Donna/donna_worker.sh</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$HOME/Donna/logs/launchd.log</string>
  <key>StandardErrorPath</key><string>$HOME/Donna/logs/launchd.log</string>
</dict></plist>
EOF
launchctl load ~/Library/LaunchAgents/com.donna.worker.plist && echo "Donna's loop is running"
```

## Check on her

```
tail -40 ~/Donna/logs/$(date +%F).log      # today's jobs and what she did
launchctl list | grep com.donna.worker     # running? (a line with com.donna.worker)
```

Stop: `launchctl unload ~/Library/LaunchAgents/com.donna.worker.plist`. Start again: the same with `load`.

## After a restart (or if she's stopped working)

1. **Log in as Donna** (user alliantoperator): at the Mac, or with LogMeIn (Chrome Remote Desktop only connects once
   someone is logged in). With auto-login on, the Mac does this itself.
2. **Chrome:** it opens at login (Login Items). Click the Claude icon and check it shows **Donna's** account.
3. **Alliant:** open the Windows App link, click Connect, sign in if asked ("Stay signed in? Yes"), and leave Alliant
   on Customer Center.
4. **Her loop and her Claude login**, in Terminal:
   ```
   launchctl list | grep donna; claude -p "reply with just: ok"
   ```
   A line ending in `com.donna.worker`, then `ok`. No line: `launchctl load ~/Library/LaunchAgents/com.donna.worker.plist`.
   Not logged in: `claude`, choose the subscription login, sign in as donna@snowwhitelinen.com, `/exit`.
5. **Not paused:** in Scott's private messages with @Donna, "Donna resume" (harmless if she wasn't paused).
6. **After a macOS update:** System Settings → General → Software Update → Automatic updates: "Install macOS updates"
   still off; Energy: prevent sleeping, start up after a power failure.
7. **Test:** ask Donna for a small Homer Golf Course change, say yes, and watch `tail -f ~/Donna/logs/$(date +%F).log`.

## Keep Alliant awake

Alliant (and the remote desktop around it) signs her out after a quiet stretch. Donna keeps it awake herself: while
she waits for jobs she checks every 5 minutes, and each time she clicks once on the Alliant program window's title
bar through her browser tool (nothing else: never a key, never inside the screen's fields or buttons). A Mac-side mouse nudge (osascript, CGEventPost) was tried 2026-11-02 and macOS
blocked it even with Terminal allowed under Accessibility, so it isn't used: `launchctl unload
~/Library/LaunchAgents/com.donna.keepawake.plist` removes it if it was installed.

## No screen saver, no sleep (Donna's user, no admin needed)

While the screen saver or a sleeping display is on, Chrome can stop drawing the remote desktop. Done 2026-11-02:

```
defaults -currentHost write com.apple.screensaver idleTime 0
cat > ~/Library/LaunchAgents/com.donna.awake.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.donna.awake</string>
  <key>ProgramArguments</key><array><string>/usr/bin/caffeinate</string><string>-dims</string></array>
  <key>KeepAlive</key><true/>
  <key>RunAtLoad</key><true/>
</dict></plist>
EOF
launchctl load ~/Library/LaunchAgents/com.donna.awake.plist
```
