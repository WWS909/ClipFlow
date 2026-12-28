# ClipFlow

[Русский](README.md)

Prepare original videos for YouTube and TikTok, schedule uploads and review results. Run from a Telegram mini app; every channel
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
- **Updates from GitHub** include an SQLite snapshot and code rollback. Back up PostgreSQL separately. yt-dlp updates weekly.

## Import a batch of videos

<p>
<img src="docs/screenshots/import.png" width="215" alt="Review links and select videos">
<img src="docs/screenshots/source.png" width="215" alt="Parts, destinations and downloads">
</p>

The screenshots show demo data.

1. Open **Channels → Import videos**. Choose a channel with a destination and paste up to 30 links to your own YouTube, Shorts or TikTok videos, one per line.
2. Select **Check links**. Review the destinations, approval mode, schedule and duplicates. Uncheck videos to exclude them. The preview checks the URL format and channel records locally. The worker checks actual availability during download.
3. Select **Add to queue**. Open **In progress** to see processing stages, errors and the next attempt. You can skip a source before downloading starts.
4. Search the queue and calendar using the source link, title or caption. The post card offers **Download MP4**, **Cover** and **Copy caption**. Each part has its own files. Reopen the card to refresh expired links. History remains after the files expire.

You can also send the bot up to 30 links in one message. Choosing a channel queues the batch immediately using that channel's settings. The bot reports added links, repeats and invalid links. Use the arrows to page through channels. A ⚠ marks channels without destinations.

Shorts, watch and youtu.be links with the same YouTube ID count as one source. TikTok short links only expose a share code before download. The preview can match identical codes. Processing also checks for identical files.

### Upload videos from your device

<p>
<img src="docs/screenshots/phone.png" width="215" alt="Choose files and edit titles">
<img src="docs/screenshots/archive.png" width="215" alt="Review archive contents and watch individual parts">
</p>

1. Open **Channels → From device**. Choose a channel and review accounts, approval mode and duration limit. Add a destination in channel settings if none is listed.
2. Select **Choose videos**. Pick up to 10 files, each up to 1024 MB. Edit titles or remove files before starting. **Upload** shows the number ready to transfer.
3. Keep the app open. It uploads one file at a time. **Pause after file** lets the current transfer finish. Select **Continue** to send the remaining videos. Review any changed channel settings before continuing.
4. If the connection drops, select **Continue** in the same window. The app checks whether the server accepted the file. It recovers a completed upload without resending it. A partial file starts over. If you closed the window, check **Queue → Sources** before selecting files again.

Open an accepted item directly from the list. A broken or overlong file gets its own error while the other videos continue. TikTok Direct Post still requires individual confirmation in the Mini App.

### Find a video you already added

Open **Queue → Sources**. Filter by channel or processing state, or search by title or link. Selecting **Already in channel** during import opens the existing video and preserves your other selections.

- **Skipped a video by mistake?** Select **Skipped**, open the video and choose **Return to queue**. Review the destinations before confirming. The current channel settings apply, including automatic scheduling. If an upload is missing, the video is too long or there are no destinations, the card explains how to proceed.
- **Need a specific part?** The source card shows ten parts per page in order. Select an account to open its post. You can also download the MP4 and cover for a part with no posts while the files are still on the server.

### Download all parts and captions

Open a source and select **Watch** for a single part or **All parts in one ZIP**. Check the number of videos, covers and captions, then select **Download ZIP**. The archive spans all pages of this source. The app flags missing parts before download.

- Each available part has its own folder with `video.mp4` and, if available, `cover.jpg`. Per-account folders contain `caption.txt` and, for YouTube, `title.txt`. All text is UTF-8. The `manifest.json` file lists parts, accounts and filenames. The raw input is excluded.
- The link lasts one hour. Refresh the contents if files, captions or access change. Finish downloading before extracting the ZIP. The server streams the archive without making an extra copy of the media on disk. Interrupted ZIP transfers restart from the beginning. Individual MP4s are available for unreliable connections.
- The source shows what keeps files on the server or when cleanup may first remove them. Any pending post or outstanding review protects all parts. A failed render or upload renews the retention period. Source history remains after cleanup.

## Create a clip

<img src="docs/screenshots/editor.png" width="230" alt="Select the start, end and cover frame">

1. Open a finished video in the queue or select a part in **Queue → Sources**. Choose **Create a clip**. This requires editor access or higher.
2. Scrub the video. Use the buttons beside Play to step one frame at a time. Tap **Set here** under the start, end or cover field. You can also enter seconds. Select 1 to 180 seconds and a frame within that range. For videos shorter than one second, select the whole video.
3. Choose **Keep**, **Crop 9:16** with adjustable frame position, or **Blur 9:16** for a blurred background. Optionally mute the video, then select **Export MP4**.

Rendering continues in the background. **More → My clips** lists only your jobs in the selected profile. The finished MP4 and JPEG are available for 24 hours after rendering. Anyone with a download link can use it for up to one hour. Deleting the clip or losing profile access disables the link. Exports leave the source and publication queue unchanged.

## Destinations and approval

- Approval buttons on a post card apply to the displayed account. Save caption changes first. Reopen a post if another editor changed the text.
- **Approve all** covers all pages within the selected profile and channel. The Telegram topic button approves ordinary destinations for that clip. TikTok Direct Post always requires individual confirmation.
- When adding a destination in the Mini App, enable **Include videos from the last 3 days** to include recent renders with files still available. It starts off and resets whenever the selection changes.
- Removing a destination skips its pending approvals and scheduled uploads. Uploads in progress may finish. History and unresolved deliveries are retained.
- If no slot fits the 60-day scheduling horizon, the clip waits for approval. Check the publication windows, daily limits and existing queue.

## Plan a series of videos

<p>
<img src="docs/screenshots/series.png" width="215" alt="Select posts and set the per-account interval">
<img src="docs/screenshots/series-review.png" width="215" alt="Review the proposed schedule by day">
</p>

This example uses demo data and a limit of two posts per day. The first two posts are scheduled for 10 a.m. and 1 p.m. The third moves to the next morning.

1. Open **Queue → Approve** or **Scheduled**. Filter by channel or account if needed. Choose **Plan a series**.
2. Choose the earliest start within the next 90 days and the minimum interval in minutes between selected posts on the same account. If the device and schedule clocks differ, pick a time zone.
3. Select up to 25 posts on the current page and tap **Preview times**. Review destinations, captions and previous and proposed times before saving. TikTok API Direct Posts require a separate review in each post card.
4. Tap **Approve and schedule** or **Confirm times**, then open the calendar on the first scheduled date.

The plan accounts for channel hours, limits, spacing, existing reservations and video part order. Include earlier parts if they still need approval. All selected posts must fit within 60 days of the chosen start. If the captions, destinations, files or proposed times change, review the plan again. The entire selection is saved in one transaction.

**After a pause or restart**, overdue posts that missed their publication window move to a new available time. **Now** overrides channel windows and source delay for five minutes. Account limits, pauses and part order still apply. Check the platform before retrying interrupted uploads with unknown results.

## Publishing calendar

<p>
<img src="docs/screenshots/calendar.png" width="240" alt="Weekly calendar with example posts">
<img src="docs/screenshots/reschedule.png" width="240" alt="A rescheduling preview in two time zones">
</p>

- Open **Publishing calendar** from **On air**, **Queue** or the bot’s private `/status` reply. The link from a channel topic keeps its profile and channel selected.
- Tap a day, use the arrows to change weeks or tap the week range to pick a date. **Today** uses the ClipFlow time zone. Channel, account, title and caption filters apply to the entire week, including days with multiple pages.
- Each entry represents one clip on one account. The week total includes scheduled, in-progress and failed uploads with a scheduled time, published posts and drafts. Published posts and drafts use their actual publication or delivery date. Posts without a time stay in the queue.
- Red marks a failure or a delay of at least five minutes. **Oldest delay** jumps to the earliest delayed day matching the current filters. Tap an entry for details.
- Open a post and choose **Reschedule**. When device and schedule time zones differ, choose which clock to use. Tap **Find a time**, review both dates and confirm. ClipFlow rechecks the slot and opens the new date. Choose a time outside a skipped or repeated hour during clock changes.

## Statistics and CSV

<img src="docs/screenshots/insights.png" width="230" alt="Compare periods and inspect metrics by publication date">

Open **More → Statistics**. Choose 7, 30 or 90 calendar days including today, then select a platform. Dates use the schedule time zone. Select a metric and move the slider under the chart. Each day shows the latest cumulative figures for videos published on that date.

Percentages compare two consecutive periods of equal length. A dash indicates incomplete data or a zero baseline. Choose **CSV** for one row per published post in the selected profile and platform. Missing values stay blank. Keep the report link private. It expires after one hour or at local midnight, whichever comes first.

## Publishing safeguards

<p>
<img src="docs/screenshots/health.png" width="240" alt="Account details with example measurements">
<img src="docs/screenshots/direct.png" width="240" alt="Direct Post review with example data">
</p>

- **Account details** show ClipFlow uploads in the last 24 hours, hold reasons, unresolved submissions and reach. Account caps count all channels, drafts and test sends, including requests to post now. Uploads outside ClipFlow are unknown. A zero cap leaves channel scheduling in place.
- **Holds** start at 15 minutes after three ordinary failures, escalating to 1, 6 and 24 hours. Explicit platform limits trigger a local hold of at least a day. Security challenges and spam refusals also require manual review. Resume only once the platform has cleared the issue.
- **Reach alerts** require measurements on all four latest eligible videos aged 1–21 days. Pausing below a configured threshold is optional. Missing data never counts as zero. First observations at 24–36 hours are compared with the median of 4–8 earlier observations. A drop of at least 70% triggers an advisory only. Views alone cannot confirm a restriction.
- **Duplicates** are checked by source ID and exact source SHA-256 per account and part. Only newly processed sources have a digest.
- **Browser proxies** should be trusted. Leave the address blank to keep it, enter a full address to replace it, or use the removal switch. Passwords stay on the server. Protect the data directory and backups.

### TikTok API

New TikTok accounts in the Mini App default to inbox drafts. Configure the app keys and redirect URI, connect TikTok, then review each draft in TikTok. Direct Post requires individual review in the Mini App, including the actual audience choices, interaction permissions and commercial disclosures. Bulk approval skips these posts. Changes to the caption or destination require confirmation again. Legacy Direct Post jobs without consent move to approval when due.

For server-hosted queue videos verify your stable HTTPS domain or `/media/clip/` prefix with TikTok, then enable **Settings → TikTok API → Pull videos from URL**. Links expire after two hours. Keep them private. Temporary tunnels are unsupported. When disabled, or for a separate channel test, ClipFlow uses file upload.

Browser automation can lead to restrictions. Use original content and clear music rights. Review [TikTok sharing requirements](https://developers.tiktok.com/docs/en/content-sharing-guidelines) and [media transfer rules](https://developers.tiktok.com/docs/en/content-posting-api-media-transfer-guide). Direct Post has intended-use and review requirements, including restrictions on private utilities and arbitrary cross-platform copying. Check [TikTok notices](https://support.tiktok.com/en/safety-hc/account-and-user-safety/why-is-my-account-not-being-recommended), [YouTube upload limits](https://support.google.com/youtube/answer/10383400) and [spam rules](https://support.google.com/youtube/answer/2801973). ClipFlow cannot guarantee reach or prevent all restrictions.

## Install

Ubuntu/Debian, as root, 2 GB RAM (4 GB with subtitles):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/WWS909/ClipFlow/main/install.sh) install --en
```

Then open the bot → Start → the **ClipFlow** button. On the server: `shortsrelay`.

Group with topics: create a group, turn on Topics, add the bot as an admin allowed to
manage topics, send `/setup` there.

Run `/menu` in the group to open the queue, accounts and topic links. In a
channel topic, this menu can pause or resume just that channel. The Mini
App's home screen also links to the connected Telegram group and topics.

### Upgrade from 0.4.1

Use the current installer from `main` for the first upgrade to 0.5.0 so the new backup checks run before replacing the code. Run the commands below as root for the standard installation in `/opt/shortsrelay`. For a custom directory, first set `export RELAY_DIR=/path/to/install`. Save local changes to tracked files before the installer replaces them with the Git version.

**Back up PostgreSQL separately before starting.** The `-config.tar.gz` archive includes only local configuration and available session files. Version 0.5.0 widens Telegram ID columns at startup. On a large database, choose a quiet period because this can temporarily block writes.

```bash
(
  set -e
  script=$(mktemp)
  trap 'rm -f "$script"' EXIT
  curl -fsSL https://raw.githubusercontent.com/WWS909/ClipFlow/main/install.sh -o "$script"
  bash "$script" update --en
  shortsrelay status --en
)
```

For SQLite, the installer saves a verified snapshot in `backups/`, including committed WAL changes. Archives exclude video files. Store them securely. If startup fails, the installer tries to restore the previous code and checks the running version. A code rollback leaves the database in its current state.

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

Run the PostgreSQL tests as a regular Linux user. The runner uses `initdb` and `pg_ctl` from PATH or the binaries bundled with `pgserver`. It starts a disposable cluster on 127.0.0.1, isolates database fixtures in separate schemas and removes the cluster on exit. It ignores the production database URL.

```bash
python -m pip install pgserver==0.1.4
python tools/test_postgres.py
```

To check scheduling only, append `tests/test_series.py tests/test_delivery_consistency.py`. Media tests need FFmpeg and FFprobe. Mobile tests use Chromium or Google Chrome on PATH.

## Credits

The upload steps for TikTok Studio and YouTube Studio follow
[dreammis/social-auto-upload](https://github.com/dreammis/social-auto-upload) (MIT),
rewritten for this project.

## License

MIT — see [LICENSE](LICENSE).
