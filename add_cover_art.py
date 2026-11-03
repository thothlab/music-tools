#!/usr/bin/env python3

from __future__ import annotations

import argparse
import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:
    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError
    from mutagen.mp4 import MP4, MP4Cover
except ImportError:
    sys.exit("mutagen is required: run via the music-cover wrapper or `pip install mutagen`")


AUDIO_EXTS = {".m4a", ".flac", ".mp3"}
ITUNES_API = "https://itunes.apple.com"
# iTunes serves the largest available size (usually 1400-1500px) when asked for more.
ARTWORK_SIZE = "3000x3000bb"
# Penalized only when the local album title does not contain the word itself,
# so a release tagged "... (Live)" still matches its live edition.
EDITION_WORDS = ("remix", "anniversary", "live", "deluxe", "demo", "edition", "expanded", "mono")
# A title-track single usually has its own artwork, so it is never a stand-in for the album.
REJECT_WORDS = ("single", "ep")
DISC_SUFFIX_RE = re.compile(r"[\s._-]*[(\[]?\s*(?:cd|disc|disk)\s*\d+\s*[)\]]?\s*$", re.IGNORECASE)
YEAR_PREFIX_RE = re.compile(r"^[(\[]?((?:19|20)\d{2})[)\]]?[\s.,_-]+(.+)$")


@dataclass
class Album:
    artist: str
    title: str
    year: str | None
    tracks: list[Path] = field(default_factory=list)


@dataclass
class Match:
    collection_id: int
    name: str
    artwork_url: str


def http_get(url: str, *, attempts: int = 4) -> bytes:
    # iTunes answers 403/429 when rate-limited (~20 requests per minute).
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code not in (403, 429, 503) or attempt == attempts - 1:
                raise
        time.sleep(15 * (attempt + 1))
    raise AssertionError("unreachable")


def itunes(endpoint: str, **params: str | int) -> list[dict]:
    query = urllib.parse.urlencode(params)
    return json.loads(http_get(f"{ITUNES_API}/{endpoint}?{query}"))["results"]


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = value.replace("&", " and ")
    value = re.sub(r"[^\w\s]", " ", value)
    return " ".join(value.split())


def base_title(value: str) -> str:
    """Title without trailing qualifiers: "Meddle (2016 Remaster)" -> "Meddle"."""
    prev = None
    while prev != value:
        prev = value
        value = re.sub(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])\s*$", "", value)
        value = re.sub(r"\s+-\s+(?:single|ep)\s*$", "", value, flags=re.IGNORECASE)
    return normalize(value)


def score_candidate(album: Album, result: dict) -> int | None:
    name = result.get("collectionName", "")
    if normalize(name) == normalize(album.title):
        score = 100
    elif base_title(name) == base_title(album.title):
        score = 50
    else:
        return None
    local_words = set(normalize(album.title).split())
    name_words = set(normalize(name).split())
    if any(w in name_words and w not in local_words for w in REJECT_WORDS):
        return None
    score -= 40 * len([w for w in EDITION_WORDS if w in name_words and w not in local_words])
    if album.year and result.get("releaseDate", "").startswith(album.year):
        score += 5
    return score


class CoverFinder:
    def __init__(self, country: str) -> None:
        self.country = country
        self._catalogues: dict[str, tuple[int, list[dict]] | None] = {}

    def _artist_catalogue(self, artist: str) -> tuple[int, list[dict]] | None:
        key = normalize(artist)
        if key not in self._catalogues:
            artists = itunes("search", term=artist, entity="musicArtist", country=self.country, limit=10)
            artist_id = next((a["artistId"] for a in artists if normalize(a.get("artistName", "")) == key), None)
            if artist_id is None:
                self._catalogues[key] = None
            else:
                results = itunes("lookup", id=artist_id, entity="album", limit=200, country=self.country)
                self._catalogues[key] = (artist_id, [r for r in results if r.get("wrapperType") == "collection"])
        return self._catalogues[key]

    def find(self, album: Album) -> Match | None:
        resolved = self._artist_catalogue(album.artist)
        if resolved is None:
            return None
        artist_id, catalogue = resolved
        ranked = self._rank(album, catalogue)
        if not ranked:
            # The lookup is capped at 200 releases; a targeted search covers big catalogues.
            found = itunes("search", term=f"{album.artist} {album.title}", entity="album", country=self.country, limit=50)
            ranked = self._rank(album, [r for r in found if r.get("artistId") == artist_id])
        if not ranked:
            return None
        best = ranked[0][1]
        artwork = re.sub(r"/\d+x\d+bb\.(?:jpg|png)$", f"/{ARTWORK_SIZE}.jpg", best["artworkUrl100"])
        return Match(best["collectionId"], best["collectionName"], artwork)

    @staticmethod
    def _rank(album: Album, results: list[dict]) -> list[tuple[int, dict]]:
        scored = [(s, r) for r in results if (s := score_candidate(album, r)) is not None and s > 0]
        # The lowest collectionId is the earliest catalogue entry, normally the standard edition.
        return sorted(scored, key=lambda item: (-item[0], item[1]["collectionId"]))


def image_mime(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    raise ValueError("cover is neither JPEG nor PNG")


def has_cover(path: Path) -> bool:
    audio = mutagen.File(path)
    if isinstance(audio, MP4):
        return bool(audio.tags and audio.tags.get("covr"))
    if isinstance(audio, FLAC):
        return bool(audio.pictures)
    if audio is not None and audio.tags is not None:
        return bool(audio.tags.getall("APIC"))
    return False


def write_cover(path: Path, data: bytes) -> None:
    mime = image_mime(data)
    suffix = path.suffix.lower()
    if suffix == ".m4a":
        audio = MP4(path)
        fmt = MP4Cover.FORMAT_JPEG if mime == "image/jpeg" else MP4Cover.FORMAT_PNG
        audio["covr"] = [MP4Cover(data, imageformat=fmt)]
        audio.save()
    elif suffix == ".flac":
        audio = FLAC(path)
        picture = Picture()
        picture.type = 3
        picture.mime = mime
        picture.data = data
        audio.clear_pictures()
        audio.add_picture(picture)
        audio.save()
    elif suffix == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
        tags.save(path)
    else:
        raise ValueError(f"unsupported format: {path.suffix}")


def audio_md5(path: Path) -> str:
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a", "-f", "md5", "-"],
        text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "ffmpeg failed")
    return result.stdout.strip()


def write_cover_verified(path: Path, data: bytes) -> None:
    """Embed the cover and prove the audio stream is untouched; restore the original otherwise."""
    before = audio_md5(path)
    with tempfile.TemporaryDirectory() as tmp:
        backup = Path(tmp) / path.name
        shutil.copy2(path, backup)
        try:
            write_cover(path, data)
            if audio_md5(path) != before:
                raise RuntimeError("audio stream changed")
        except Exception:
            shutil.copy2(backup, path)
            raise


def first_tag(tags: object, *keys: str) -> str | None:
    if not tags:
        return None
    for key in keys:
        values = tags.get(key)  # type: ignore[attr-defined]
        if values and str(values[0]).strip():
            return str(values[0]).strip()
    return None


def album_from_folder(folder: Path) -> tuple[str, str | None]:
    """Fallback title/year from a folder name like "1969 - Ummagumma CD1"."""
    name = DISC_SUFFIX_RE.sub("", folder.name).strip()
    match = YEAR_PREFIX_RE.match(name)
    if match:
        return match.group(2).strip(), match.group(1)
    return name, None


def collect_albums(root: Path, artist_override: str | None) -> tuple[list[Album], list[str]]:
    albums: dict[tuple[str, str], Album] = {}
    problems: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in AUDIO_EXTS or path.name.startswith("._"):
            continue
        try:
            audio = mutagen.File(path, easy=True)
        except mutagen.MutagenError as exc:
            problems.append(f"[READ] {path}: {exc}")
            continue
        tags = audio.tags if audio is not None else None
        folder_title, folder_year = album_from_folder(path.parent)
        artist = artist_override or first_tag(tags, "albumartist", "artist")
        title = first_tag(tags, "album") or folder_title
        date = first_tag(tags, "date") or folder_year
        if not artist:
            problems.append(f"[NO ARTIST] {path} (use --artist)")
            continue
        key = (normalize(artist), normalize(title))
        album = albums.setdefault(key, Album(artist, title, date[:4] if date else None))
        album.tracks.append(path)
    return list(albums.values()), problems


def load_cover(source: str) -> bytes:
    if re.match(r"^https?://", source):
        return http_get(source)
    return Path(source).expanduser().read_bytes()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find album covers in the iTunes catalogue and embed them into every track.",
    )
    parser.add_argument("--root", required=True, help="Folder to scan recursively for .m4a/.flac/.mp3 tracks")
    parser.add_argument("--artist", help="Artist to search for, overriding the albumartist/artist tags")
    parser.add_argument(
        "--cover",
        help="Image file or URL to embed into every track under --root instead of searching",
    )
    parser.add_argument("--country", default="us", help="iTunes storefront to search (default: us)")
    parser.add_argument("--force", action="store_true", help="Replace covers that are already embedded")
    parser.add_argument("--no-verify", action="store_true", help="Skip the decoded-audio checksum before/after writing")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")
    if not args.no_verify and not args.dry_run and shutil.which("ffmpeg") is None:
        sys.exit("ffmpeg is required for verification (or pass --no-verify)")

    albums, failures = collect_albums(root, args.artist)
    finder = CoverFinder(args.country)
    manual_cover = load_cover(args.cover) if args.cover else None
    written = skipped = 0

    for album in albums:
        pending = album.tracks if args.force else [t for t in album.tracks if not has_cover(t)]
        skipped += len(album.tracks) - len(pending)
        print(f"\nALBUM:  {album.artist} - {album.title}" + (f" ({album.year})" if album.year else ""))
        if not pending:
            print(f"        all {len(album.tracks)} track(s) already have a cover")
            continue

        if manual_cover is not None:
            data = manual_cover
            print(f"COVER:  {args.cover}")
        else:
            try:
                match = finder.find(album)
            except (OSError, http.client.HTTPException, ValueError) as exc:
                failures.append(f"[LOOKUP] {album.artist} - {album.title}: {exc}")
                continue
            if match is None:
                print("        no confident match in iTunes")
                failures.append(f"[NO MATCH] {album.artist} - {album.title}  ({album.tracks[0].parent})")
                continue
            print(f"MATCH:  {match.name} [{match.collection_id}]")
            print(f"COVER:  {match.artwork_url}")
            data = b""
            if not args.dry_run:
                try:
                    data = http_get(match.artwork_url)
                    image_mime(data)
                except (OSError, http.client.HTTPException, ValueError) as exc:
                    failures.append(f"[DOWNLOAD] {album.artist} - {album.title}: {exc}")
                    continue

        if args.dry_run:
            print(f"        would write {len(pending)} track(s)")
            continue
        for track in pending:
            try:
                if args.no_verify:
                    write_cover(track, data)
                else:
                    write_cover_verified(track, data)
            except Exception as exc:
                failures.append(f"[WRITE] {track}: {exc}")
                continue
            written += 1
            print(f"  ok    {track.relative_to(root)}")

    print(f"\nWritten: {written}, already had a cover: {skipped}")
    if failures:
        print(f"Finished with {len(failures)} failure(s):")
        for line in failures:
            print(f"  {line}")
        sys.exit(1)


if __name__ == "__main__":
    main()
