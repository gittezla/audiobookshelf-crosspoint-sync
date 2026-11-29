# How it works

## The containers

| Container | Job | Network |
| --- | --- | --- |
| `audiobookshelf` | audiobooks and listening position | LAN, internal |
| `crosspoint-sync` | reading position of the e-readers | LAN, internal |
| `transcriber` | Whisper, writes down which word is spoken at which second | internal only, no internet |
| `sync` | finds the place, sets positions, MCP server and command line | LAN, internal |
| `fixperms` | sets file owners once at every start | none |

`sync` never touches audio. It asks the transcriber either for a finished stretch (`/transcript`) or for an excerpt that is transcribed right now (`/sample`).

## Text positions

An EPUB is a list of XHTML files (the spine). `epub.py` turns it into one long text, with runs of white space counted as one character, and remembers for every paragraph where it begins and how to address it. A place in the book is then simply a character offset, and can be converted to what the reader understands: the number of the spine entry plus an xpath with a character offset in a text node, for example

```
/body/DocFragment[21]/body/section[1]/div[1]/p[14]/text()[1].56
```

The firmware counts raw characters and numbers text nodes by the child elements before them, so line breaks, `<em>` and entities all matter. That is what most of the code and tests in this area are about.

## Finding spoken words in the book

Speech recognition returns words with times, and a good part of them is wrong, missing or made up. So `align.py` does not compare sentences. It works like a vote:

1. Take the recognised words of 110 seconds and form all runs of three consecutive words.
2. Walk through the text of the book. Wherever one of these runs occurs, it votes for "word number in the book minus word number in the excerpt".
3. At the true place almost all votes agree on nearly the same difference. Anywhere else there are only a few scattered votes, because common phrases occur everywhere.
4. The place counts only if at least 8 votes and 20 % of the words support it, and if the second best place has at most 60 % as many votes. Otherwise the answer is "not found".

Even with 35 % wrong words practically every place is found. With 60 % wrong words most are not found, but none is wrong, which is the property that matters.

For the direction to the reader, the matched word closest to your listening position gives the character offset. For the direction to the audiobook it is the other way round: a rough estimate decides where to look first, then the search moves in steps until the word on your page is inside the excerpt, and the time of exactly that word is used.

## Why it refuses

Nothing is written if

- the words are not found with certainty (wrong edition, credits, front matter),
- you have not moved since the last sync in this direction, because the rewind would add up,
- the reader has never reported the book, because then its id is unknown,
- the place is in the last seconds of the audiobook, because it would be marked as finished.

## Files

| Path | Content | Can it be recreated? |
| --- | --- | --- |
| `data/sync/sync.db` | pairings, known places, manual transcription list, audit log | pairings have to be confirmed again |
| `data/transcripts/<id>.jsonl` | one line per 90 seconds with `[word, start, end]` | yes, by transcribing again |
| `data/audiobookshelf` | Audiobookshelf | back it up |
| `data/crosspoint` | CrossPoint Sync | back it up |

A transcript is appended line by line. After a crash or a restart a broken last line is cut off and the work continues there. If the audio files, the model or the language change, it starts over and keeps the old file as `.old`.

The file name of a transcript is the id of the item in Audiobookshelf. If you delete and re-create the library, the ids change and everything is transcribed again.
