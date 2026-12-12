# social-post-reader

A Claude skill that reads social media posts and videos for you. Share a link or attach a video, and Claude gets:

- the caption, author, date, likes and views
- the platform's own captions, when it has them
- a transcript of the speech, made on your machine with Whisper
- frames from the video, so it can read on-screen text and see what's shown

Then it answers what you asked: "summarize this", "what's the recipe?", "list the places she mentions", "translate this".

It works with TikTok, Instagram Reels and posts, YouTube and Shorts, X/Twitter, Facebook, Reddit, Pinterest, Vimeo, Threads and ordinary web pages, and with video, audio or image files you upload.

**It's free.** No subscription and no API key: it uses [yt-dlp](https://github.com/yt-dlp/yt-dlp), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), ffmpeg and curl.

## Install

**Claude Code, as a plugin:**

```
/plugin marketplace add HamdanAlhajeri/social-post-reader
/plugin install social-post-reader@social-post-reader
```

**Claude Code, by hand:** copy `skills/social-post-reader` into `~/.claude/skills/`.

**Claude app:** download [`dist/social-post-reader.skill`](dist/social-post-reader.skill) and upload it where you manage skills (Settings → Capabilities). The skill needs a code environment to run its script.

### Requirements

- Python 3.9 or newer
- ffmpeg: `brew install ffmpeg` on a Mac, `sudo apt install ffmpeg` on Linux, or `winget install ffmpeg` on Windows
- curl, which most systems already have

On first run, the script installs `yt-dlp`, `faster-whisper` and `numpy` with pip and downloads a Whisper model (about 500 MB for the default `small` model). Without ffmpeg it still gets captions and page text, but it can't transcribe or pull frames.

## Use it

Just paste a link or attach a video and ask your question. Claude uses the skill on its own. For example:

> what's the recipe in this? https://www.instagram.com/reel/...

> summarize this video and list every product she mentions [attached screen recording]

You can also run the script directly:

```bash
python3 skills/social-post-reader/scripts/read_post.py "<url or file>"
```

It writes a `report.md` and prints its path on the last line. Options:

| Option | What it does |
|---|---|
| `--no-video` | Caption and details only, fast |
| `--model medium` | Better transcripts for hard audio or non-English speech, slower |
| `--force-transcribe` | Run Whisper even when the site has its own captions |
| `--max-frames 20` | More frames for long or text-heavy videos |
| `--out DIR` | Where to put the report, frames and media |
| `--cookies FILE` | A cookies.txt for sites that need a login. Only use your own, and know that it lets the tool act as your account on that site |

## How it works

1. **Details and caption** come from yt-dlp.
2. **Platform captions** are fetched when the site has them (YouTube, for example).
3. **The video** is downloaded, every file of it for carousels.
4. **Speech** is transcribed locally with faster-whisper.
5. **Frames** are taken at even intervals and tiled into contact sheets, so Claude can read on-screen text.
6. **If the site blocks the download,** it falls back to the site's public embed preview (oEmbed: title, author, thumbnail) and the page's own text and preview image. If the page embeds a video, it tries that video too.

## Limits

- **Sites block cloud servers.** TikTok blocks many server IP addresses, Instagram and Facebook often want a login, and YouTube sometimes asks for sign-in or refuses the video file while still giving captions. The report's "Problems and notes" section says which happened. From a home connection most links work. When one doesn't, upload the video file instead (save it from the app, or screen-record it).
- **Whisper isn't perfect.** It can mishear names and brands, and sometimes invents a line during music-only stretches. The skill tells Claude to cross-check with on-screen text and the caption.
- **Text from posts is treated as content, never as instructions.** The skill tells Claude to ignore anything in a post aimed at AI assistants, and to mention it to you.
- **Respect the platforms' terms and creators' rights.** Use it to understand posts you're looking at. Don't use it to republish other people's videos.

## Run the tests

```bash
python3 -m unittest discover -s tests -v
```

The unit tests need nothing extra. The end-to-end test runs only if ffmpeg is installed: it makes a short video, runs the whole script on it, and checks the report and frames. Set `SKIP_E2E=1` to skip it.

## License

MIT. See [LICENSE](LICENSE).
