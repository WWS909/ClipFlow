# Changes

## 0.5.0 — 2026-12-28

- Create clips up to three minutes long, step frame by frame to choose a cover, crop to 9:16, blur the background or mute audio. Personal MP4 and JPEG exports stay in More → My clips for 24 hours.
- Compare 7, 30 and 90-day periods, filter by platform and export statistics as CSV. Unknown values stay distinct from measured zeros.
- Restored `.env.example`. The installer verifies SQLite snapshots including WAL changes, code downloads and the running version after startup or rollback. Back up PostgreSQL separately.
- Select up to 10 videos from a device, edit titles and pause between files. Check upload receipts after a connection failure before resending a video.
- Watch rendered parts from the source and download all available parts, covers and per-account captions in one ZIP.
- Show file retention on each source, recheck pending work before cleanup and restart retention after failed attempts. Startup adds `items.last_attempt_at` with 0 for existing records.
- Approve or move up to 25 posts together. Preview times, captions and destinations. Recheck bookings before saving the entire selection.
- Recheck publication windows after interruptions. The Now override expires after five minutes. The new `posts.immediate_until` column defaults to 0 for existing posts.
- Isolate worker failures, recheck the destination before sending and preserve uncertain submissions for review after a restart.
- Fix missing frames at splits, subtitle boundaries, rotated and non-square-pixel footage, Matroska trims and GIF overlays.
- Import up to 30 video links in the bot or Mini App. Preview duplicates and destinations before adding selected links in the app.
- Return a skipped video to the queue, inspect its parts and download them even without posts from Queue → Sources. Open an existing video directly from import preview.
- Handle simultaneous imports of overlapping lists in opposite orders on PostgreSQL.
- Download a finished MP4 and cover, copy the caption and approve a single destination from a post card. Search the queue and calendar by source link.
- Match audio and video duration, encode simple presets in one pass and render only the first part for split previews.
- Improved Shorts discovery, missing TikTok publication dates and selection of the completed download file.
- Save clips and scheduled deliveries together. Retry within schedule limits and keep files while a delivery still needs review.
- Choose whether new accounts receive recent clips. Removing a destination cancels waiting uploads.
- Fixed midnight and daylight-saving windows and reduced database queries for channel and post lists.
- Widen Telegram ID columns automatically at startup on PostgreSQL.

## 0.4.1 — 2026-12-15

- Added a weekly calendar to On air, Queue and the bot’s private `/status` reply. Profile, channel, account and text filters apply to the entire week.
- The calendar shows failures, delays of at least five minutes, pauses and posts awaiting confirmation. Tap an entry to open its details.
- Rescheduling shows both schedule and device times. If another editor has moved the post, ClipFlow asks you to reopen it.

## 0.4.0 — 2026-12-14
- Account details now show rolling 24-hour uploads, hold reasons and reach trends. Missing data no longer counts as zero.
- Account limits include drafts and test sends. Source SHA-256 checks help prevent duplicate uploads.
- TikTok Direct Post requires individual confirmation in the Mini App. Choose the audience, interactions and disclosures. Older unconfirmed jobs return to approval when due.
- Optional TikTok URL transfer uses expiring links on a verified domain.
- Platform restrictions put the account on hold. Proxy passwords are no longer returned in account and assignment responses.

## 0.3.10 — 2026-12-05
- Open the Mini App queue filtered to the channel from its Telegram topic.
- Telegram summaries count processing, uploads and drafts separately. Private summaries respect profile access.

## 0.3.9 — 2026-12-05
- The In progress queue tab shows downloads, editing and uploads. It refreshes automatically and can be opened from the dashboard.
- Filter the queue by channel and account, search titles or captions, and page through the results.
- Post details link to the source video and its Telegram topic. Check the status of an unfinished TikTok API upload manually. Videos sent to the TikTok inbox are tracked separately from published posts.
- Protect queue state during concurrent uploads, reschedules and processing retries. Fix startup with newer FastAPI versions.

## 0.3.8 — 2026-12-01
- Save TikTok API upload IDs and check the original upload after an interruption.
- Find the next available slot and reschedule from the post card within account limits.
- Set a TikTok caption and separate YouTube title and description templates. Review the variants in Telegram before approving.

## 0.3.7 — 2026-12-01
- Run `/menu` in Telegram to open the queue, accounts and topics. Pause an individual channel from its topic.
- The Mini App explains why queued videos are waiting and links to the connected chat and channel topics.
- Test one YouTube Short by downloading, editing and sending it to the Telegram topic. After approval, send it to the TikTok inbox through the API. Checks also work while the publishing queue is paused.
- Preview a montage preset on your own video from the queue.
- Retry processing from the Errors topic. An unconfirmed upload requires checking the account before retrying.

## 0.3.6 — 2026-11-30
- The Mini App and Telegram menu now use the ClipFlow name.
- Fill a 9:16 frame from a landscape source and preview the crop in the preset editor.
- The Mini App saves the browser session after sign-in. Cancelling preserves the previous session. Only the Telegram user who opened the sign-in window can access it.
- The queue checks account pauses, daily limits and time between uploads before sending a post. Account verification requests pause the queue until it is resumed manually.
- TikTok inbox drafts have their own status. Check the platform before retrying an unconfirmed submission.
- Install links now point to ClipFlow.

## 0.3.0 — 2026-11-16
- Account safety: warm-up for new accounts (1 post a day the first week, 2 the second), a day's pause after several failures in a row or when the site asks to wait
- Reach watch: when the last posts are almost unseen (a likely shadow ban) — a message, and a pause if chosen
- Accounts on one address (the same proxy or none) never post within the same minutes; a warning about a shared address
- Every account has its own lasting browser profile: signing in and publishing from the same "device"
- A delay after the original is out
- A hint when there are more than five hashtags
- A "Lift the pause" button on accounts

## 0.2.1 — 2026-11-16
- Videos and posts can no longer hang when something breaks mid-way: a retry or an explained failure
- A signed-out or paused account no longer holds up other accounts' posts
- Sideways-stored phone videos are recognised as vertical
- YouTube Shorts are detected more reliably (a light /shorts/ address check)
- An account added to a channel later gets the channel's videos of the last 3 days
- The duplicate check no longer skips YouTube videos whose id starts with "m"
- The app's language follows Telegram by default
- The Docker image is on Debian 12, officially supported by the upload browser
- Checked live: upload → montage → approval button → browser publishing → statistics → report

## 0.2.0 — 2026-11-16
- Profiles: separate sets of accounts, channels, presets and files with a switcher; a profile can have its own Telegram group
- Team members can be limited to some profiles
- Statistics: views, likes and comments of published posts, a daily chart, top posts, by channel and account
- Banner A/B: several variants in turn, statistics show which works better
- A daily report in Telegram at a chosen hour
- The same video never goes out twice on one account, even from different channels
- A daily cap per account
- "Approve all", the queue grouped by day
- Bot: /status, /pause, /resume; send a YouTube or TikTok link to the bot
- TikTok: a fallback upload page address, pop-ups closed
- Background jobs shown in Settings

## 0.1.0 — 2026-11-16
- First version: YouTube ↔ TikTok routes in any direction, manual uploads through the bot and the app
- Montage: vertical, a banner with a frozen frame, a logo, a closing banner, a title card, parts, subtitles
- Schedule with windows, a daily cap, a gap and a random shift
- Approval with buttons in the channel's topic, an Errors topic with page screenshots
- Signing in to accounts from the mini app through a remote browser, cookie import, a proxy per account
- TikTok Content Posting API: a draft in the inbox or a direct post
- One-command install, a Cloudflare tunnel, updates from GitHub
