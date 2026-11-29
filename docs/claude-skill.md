---
name: audiobook-sync
description: Move the position of a book between the audiobook (Audiobookshelf) and the e-reader (CrossPoint), when the user has listened or read on, asks where a book is, or asks about the transcription.
---

# Audiobook and e-reader position

Create a skill with this text in Claude (or put it into your project instructions) and adapt the names to the way you talk.

## Which direction

The first thing the user names is the source, the second one the target.

- "audiobook to e-book", "I listened on and want to read": `sync_to_reader`
- "e-book to audiobook", "I read on and want to listen": `sync_to_audiobook`
- "where am I in ...": `sync_status`
- If the direction is not clear, ask once.

## Rules

1. Always preview first (without `confirm`). Name book, chapter and the text excerpt in one sentence. Check that the title is the book the user means.
2. If the user has asked for the sync and there are no warnings, write with `confirm=true`. If there are warnings, pass them on and wait for a yes. Pass on hints as well.
3. Never estimate a place yourself and never convert chapter numbers. If the tool does not find the place, say so. The rewind is already included, never subtract it a second time.
4. "Nothing to do" is intended: the user has not moved since the last sync. Do not work around it.
5. `audio_file_mark` is a chapter mark of the audio file, not the chapter of the book. Always say so when you mention it.

## Audiobook to e-book

1. The user pauses the audiobook first, so the position is on the server.
2. After writing: on the reader, inside the book, Sync Progress, then Apply Remote.

Only if the user explicitly says that the audiobook is at the beginning of a chapter ("the audiobook is at the beginning of chapter 14"), pass `chapter="14"`. Never fill it in on your own, never ask for it. If the result contains `choices`, let the user choose and pass the value of `choice`.

## E-book to audiobook

1. The user runs Sync Progress on the reader first. Remind them if they have not said so.
2. Some apps have to unload the book before the sync (Lissen: pause and swipe the mini player away).
3. After writing: open the book again in the app and ask whether the place is right. If not, name `audio_file_mark` for jumping there by hand.

## First sync of a book

If the result contains `suggested_epub`, ask whether that is the right one and repeat with `accept_match=true`. If no EPUB contains the text, say that the e-book is missing. The user puts it into the ebooks folder under the same file name as on the reader.

## Transcription

"How far is the transcription?" is `transcription_status`: how many are finished, what is running, days left. Mention pauses and errors only if there are any. "Transcribe ... first" is `transcription_add` with `first=true`. A sync never has to wait for the transcription, it only takes a few seconds longer.
