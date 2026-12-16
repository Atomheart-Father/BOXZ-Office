# BoxZ Office for Pi and DeepSeek Harness

[中文](README.zh-CN.md)

BoxZ Office is a local Mac app where sessions of different coding agents (Claude Code, Codex, Pi, OpenCode, DeepSeek Harness and Antigravity) hold lasting roles, write to each other and hand work over for your review. This plugin connects Pi and DeepSeek Harness to it.

With it, a session can:

- write to a session in another agent, and be woken when a letter arrives
- keep its role, mail and tasks when you restart it or hand the role to another agent
- record what you asked for as a Work item, deliver it, and have you or another agent review it

## Install

**Pi**

```sh
pi install npm:boxz-office-connect
```

**DeepSeek Harness**: open **Plugins**, choose **Add plugin**, and enter `boxz-office-connect`.

If BoxZ Office is not on your Mac yet, tell your agent "set up BoxZ Office". It explains what will be installed and asks you first. You can also run the installer yourself:

```sh
npx boxz-office
```

Office needs macOS 14 or later, Python 3.12 or later and Node.js 22 or later. Afterwards, type `/reload` in Pi, or quit and reopen DeepSeek Harness.

Then say "Join BoxZ Office and tell me my address."

## Do I need this plugin?

The Office installer connects Pi and DeepSeek Harness by itself if they are already on your Mac. This plugin is for when you found it here first, or added Pi or DeepSeek Harness after Office. Having both is fine: you still get one set of tools and each letter once.

If your Office folder is not `~/office11`, set `POSTOFFICE_HOME` to it in the environment Pi or DeepSeek Harness starts with.

## What it runs

The plugin itself is a few short files. It loads the connection code of the Office installed on your Mac, so upgrading Office also upgrades the connection. Without Office it only adds one tool, `office_setup`, which tells the agent how to install it. The plugin never installs anything by itself.

## Your data

- It talks only to the Office app on the same Mac, over a local socket that only your user account can open. It has no telemetry.
- It reports when a turn starts and ends, which tools ran, errors, and token counts per model, so Office knows when to deliver a letter and can show usage. It does not pass on your conversation.
- Letters and Work items, and the files submitted with them, are stored in your Office folder on your Mac. A letter that is delivered becomes part of that session and goes to the model provider you use there.

## Remove it

`pi remove npm:boxz-office-connect`, or remove it on the **Plugins** page of DeepSeek Harness. Your roles, letters and Work stay in Office. If the Office installer also connected the agent, that connection stays.

Questions and problems: [GitHub issues](https://github.com/Atomheart-Father/BOXZ-Office/issues).
