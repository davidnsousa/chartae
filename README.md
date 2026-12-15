# chartae

A PDF library in your browser. chartae reads the highlights and comments
already embedded in a PDF's own annotations and shows them as a list, looks up
each PDF's bibliographic metadata via OpenAlex and Crossref, and keeps
everything you have opened in one library with folders, tags, notes and a
citation graph.

![chartae citation graph](docs/graph.png)

The first time chartae sees a PDF it copies it into the data folder you chose,
keyed by a SHA-256 hash of its content, and works from that copy. Your original
file is never modified, and moving or renaming it breaks nothing.

## Install

Requires Arch Linux, or another system with Python 3.11+ (the installer uses
pacman for system packages).

```bash
git clone https://github.com/davidnsousa/chartae
cd chartae
./install.sh
```

The script installs chartae to /opt/chartae with its own Python environment
(it uses sudo), adds an app-menu entry and sets up start on demand.

## Use

Open http://127.0.0.1:8242 or use the app-menu entry. On first start chartae
asks for a data folder (default ~/chartae).

You do not have to start chartae yourself. systemd listens on that address from
login on, which costs no memory, and starts chartae on the first visit. It stops
about 10 seconds after you close the last tab. Without systemd, start it from
the app menu or with the commands below.

| Command | What it does |
|---|---|
| `chartae --open` | open it in your browser, starting it first if needed |
| `chartae --port N` | run in this terminal on another port (Ctrl-C to stop) |
| `chartae --port N /path/to/file.pdf` | the same, with that PDF already open |
| `chartae --start` | start in the background without opening a browser |
| `chartae --uninstall`, `-R` | remove chartae; your library is not touched |

## Update

chartae tells you when there is a newer version on GitHub, checking at most once
an hour. To update, run `git pull` and then `./install.sh` again.

## Features

**Library**
- Folders, tags and search
- Metadata from OpenAlex and Crossref, which you can correct

**Reading**
- PDF view with highlights, comments and reading notes
- Split view: the PDF and your reading notes side by side
- Two open tabs side by side, such as two articles, or an article and your own document
- An index of the PDF's sections or of your notes' headings
- A list of all annotations across the library
- Export a PDF with its annotations, or a clean copy without them

**Citation graph**
- Links between the articles in your library, grouped by folder or other fields

**Ask Claude** (optional)
- Ask about an article, your library, your annotations or the graph
- Needs the Claude Code command-line tool, signed in with your own account. The
  content you ask about is sent to Claude.

## Network use

chartae runs locally. It contacts OpenAlex and Crossref for metadata, cdnjs for
pdf.js, and GitHub for the update check.

## Where data lives

- `<your folder>/`: the library, with copies of your PDFs and chartae's data
  about them
- `~/.config/chartae/config.json`: which folder you chose
- `~/.config/chartae/settings.json`: theme, text size, zoom, open tabs
- `~/.local/state/chartae/`: update check state, and the server log when
  started without systemd
- `journalctl --user -u chartae`: the server log when systemd started it
- `/usr/local/lib/systemd/user/chartae.socket` and `chartae.service`: the start
  on demand. `systemctl --user disable --now chartae.socket` turns it off for
  your user.

## Credits and license

chartae uses [PyMuPDF](https://github.com/pymupdf/PyMuPDF) (AGPL-3.0) and
[pdf.js](https://github.com/mozilla/pdf.js) 3.11.174 (Apache-2.0). Its text
selection handling is adapted from the pdf.js viewer; see
[LICENSES/pdf.js](LICENSES/pdf.js). Written with AI assistance (Claude).

Copyright (C) 2026 David Sousa. chartae is licensed under AGPL-3.0
([LICENSE](LICENSE)).
