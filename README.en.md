# ClipFlow

[Русский](README.md)

Moves videos between YouTube and TikTok in any direction — by itself, on a
schedule, with automatic montage. Run from a Telegram mini app; every channel
gets its own topic in a group with Publish / Caption / Skip buttons.

<p>
<img src="docs/screenshots/air.png" width="200" alt="On air">
<img src="docs/screenshots/queue.png" width="200" alt="Queue">
<img src="docs/screenshots/channel.png" width="200" alt="Channel">
<img src="docs/screenshots/preset.png" width="200" alt="Montage">
</p>

## Features

- **Profiles:** several projects, each with its own accounts, channels, presets, files and,
  if wanted, its own Telegram group; switch in the app header or see all at once.
- **Statistics:** views, likes, comments per post, a daily chart, top posts; **banner A/B**;
  **a daily report**; no repeats on one account; a daily cap per account.
- **Routes in any direction:** YouTube → TikTok, TikTok → YouTube, YouTube → YouTube,
  TikTok → TikTok; one source to several accounts.
- **Sources:** a YouTube channel (Shorts only or all), a TikTok profile, a video sent
  to the bot, a file uploaded in the app.
- **No repeats**, and no archive dump: only videos published after a chosen date.
- **Schedule:** posting windows, a daily cap per account, a gap between posts, a random
  shift. Parts of one video go out in order.
- **Approval:** the finished clip comes to the channel's topic with buttons, or goes
  straight to the schedule.
- **Automatic montage:** vertical 9:16 with a blurred background, trimming, even
  loudness; **a banner mid-video** (the picture freezes, a banner fades/slides/pops in,
  the video goes on); a corner logo, a closing banner, a title card with an optional
  voice; cutting into equal parts labelled "Part 1/5"; speech subtitles (optional);
  previews on a sample video or on your own video from the queue.
- **Signing in from the phone:** the server opens the site in its browser, the app
  shows the page, taps and text go back to it. Or import cookies.
- **The official TikTok API** as an option: a draft in the TikTok inbox, or a direct
  post (private until TikTok audits the app).
- **A proxy per account**, **forum topics**, an **Errors** topic with a screenshot of
  the page where an upload broke, **team roles**.
- **No domain needed:** a temporary Cloudflare address the service follows by itself;
  or your domain, or an existing Caddy/nginx.
- **Updates from GitHub** with a button, a backup and a rollback; yt-dlp updates weekly.

## Account safety

Warm-up for new accounts, a day's pause after repeated failures or "try again later",
a reach watch for shadow bans, accounts on one address never posting at the same minutes,
a lasting browser profile per account, a natural schedule with a delay after the original.
ClipFlow uses standard Chromium. Users complete any sign-in CAPTCHA themselves.
The legacy optional montage filter is off by default.

## Please note

- **Uploading through a browser is against TikTok's and YouTube's rules.** An account
  can be limited or banned. Try a spare one first. The safe way for TikTok is the
  official API in draft mode.
- **Move your own content.** This is for your videos between your accounts.
- TikTok treats identical videos as spam — TikTok → TikTok especially.
- Sites change their pages; the Errors topic gets a screenshot showing what changed.

## Install

Ubuntu/Debian, as root, 2 GB RAM (4 GB with subtitles):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/WWS909/ClipFlow/main/install.sh) --en
```

Then open the bot → Start → the **ClipFlow** button. On the server: `shortsrelay`.

Group with topics: create a group, turn on Topics, add the bot as an admin allowed to
manage topics, send `/setup` there.

Run `/menu` in the group to open the queue, accounts and topic links. In a
channel topic, this menu can pause or resume just that channel. The Mini
App's home screen also links to the connected Telegram group and topics.

### Test a channel

Open a channel and choose **Test channel**. Paste the link to your YouTube Short
to follow the download, render and delivery to the channel's Telegram topic.
Split presets use the first part for this check. Review the video in Telegram,
then approve sending an inbox draft to a connected TikTok API account in the
Mini App. The check also works while the publishing queue is paused.

## Development

```bash
pip install -r requirements.txt pytest && python -m pytest
```

## Credits

The upload steps for TikTok Studio and YouTube Studio follow
[dreammis/social-auto-upload](https://github.com/dreammis/social-auto-upload) (MIT),
rewritten for this project.

## License

MIT — see [LICENSE](LICENSE).
