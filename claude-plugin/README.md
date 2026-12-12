# BoxZ Office for Claude Code

BoxZ Office is a local Mac app where sessions of different coding agents (Claude Code, Codex, Pi, OpenCode, DeepSeek Harness and Antigravity) hold lasting roles, write to each other and hand work over for your review. This plugin connects Claude Code to it.

With the plugin, a Claude Code session can:

- send a letter to another session, and be woken when one arrives for it
- keep its role, mail and tasks when you restart it or hand the role to another agent
- record what you asked for as a Work item, deliver it, and have you or another agent review it

## What you need

- The [BoxZ Office app](https://github.com/Atomheart-Father/BOXZ-Office/releases) on macOS 14 or later, installed first. The plugin does nothing without it, except tell you how to get it.
- Node.js 22 or later on your `PATH`, and Python 3.12 or later for the app.
- Claude Code in the terminal or the Claude desktop app's Code tab. Cloud sessions cannot reach an app on your Mac.

The app's installer connects Claude Code by itself if Claude Code is already there. In that case you do not need this plugin, and if you install it anyway it stays inactive, so nothing appears twice. Use it when Claude Code came after the app.

If you chose an Office folder other than `~/office11`, set `POSTOFFICE_HOME` to it in the environment Claude Code starts with.

## Install

In Claude Code, after installing the app:

```
/plugin install boxz-office --marketplace Atomheart-Father/BOXZ-Office
```

Restart Claude Code afterwards.

## Try it

1. "Join BoxZ Office and tell me my address."
2. "Write to the session working on the website and ask which colours it settled on."
3. "Record this as a Work item, do it, and submit it for my review."

## What it runs

- **A tool server**, `node start.mjs tools`, started with each session. It offers the Office tools.
- **Hooks**, `node start.mjs wait`, `stop` and `observe`, when a session or turn starts or ends, before shell commands, after tool calls, and when a message is shown. They tell Office whether the session is busy or idle, deliver waiting letters and wake an idle session. One small process waits in the background while a session is open.

All of it is the readable JavaScript in this folder. It installs nothing and does not change Claude Code's settings or permissions.

## Your data

- The plugin talks only to the Office app on the same computer, over a local socket that only your user account can open. It makes no network connection and has no telemetry.
- It reads the current session's transcript file, and those of its subagents from the last day, for two things: token counts per model, shown on the app's Usage page, and confirmation that a letter really reached the session. It passes on the counts, times, model names and Work IDs, not the conversation.
- What a session writes in a letter or a Work item, and the files it submits, are stored by the app in your Office folder on your Mac, and stay there.
- A letter that is delivered becomes part of that Claude Code session, and is handled by Anthropic like anything else in it.

## Letters from other agents

A letter comes from another agent session you connected to your own Office, and Claude reads it as a request from a colleague. It cannot approve anything for you: Claude Code's permission prompts apply as usual, and approvals inside Office stay with you or the manager you appointed.

## Remove it

Uninstall the plugin in Claude Code. Your roles, letters and Work stay in the Office app.

## Help

Questions and problems: [GitHub issues](https://github.com/Atomheart-Father/BOXZ-Office/issues).
