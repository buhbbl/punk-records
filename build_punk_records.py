"""Build punk-records JSON using vegapull."""

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger("punk-records")
keyword_extract_pattern = r"\[(rush(?:: ?character)?|double attack|banish|blocker|trigger|unblockable|activate: main|main|counter|when attacking|on play|on block|on your opponent\'s attack|on k\.o\.|end of your turn|end of your opponent\'s turn|your turn|opponent\'s turn|once per turn|don!! x(?:10|[1-9]))\]"


class PackFetchError(RuntimeError):
    pass


def run(cmd, out_path=None, retries=3, backoff=5):
    """Run a command and optionally write its stdout to out_path. Retries on failure with exponential backoff."""
    last_err = None
    proc = None
    for attempt in range(1, retries + 1):
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
            break
        except subprocess.CalledProcessError as e:
            last_err = e
            if attempt < retries:
                logger.warning(
                    "Command failed (attempt %d/%d): %s. Retrying in %ds...",
                    attempt,
                    retries,
                    " ".join(str(c) for c in cmd),
                    backoff,
                )
                time.sleep(backoff)
                backoff *= 2
            else:
                raise RuntimeError(
                    f"Command failed after {retries} attempts: {' '.join(str(c) for c in cmd)}\n{last_err.stderr}"
                ) from last_err
    if not proc:  # Sanity Check
        return None
    if out_path:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_text(proc.stdout, encoding="utf-8")
        return None
    return proc.stdout


def stable_dump(obj) -> str:
    """Dump JSON with consistent formatting."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def extract_effect_keywords(effect_text):
    """Extract keywords from effect text using regex."""
    if not effect_text:
        return []
    normalized_text = effect_text.replace("\u2212", "-").replace("\u2019", "'").replace("\u2018", "'")
    bracketed = re.findall(keyword_extract_pattern, normalized_text, flags=re.IGNORECASE)
    don_minus = re.findall(r"don!! -(?:10|[1-9])", normalized_text, flags=re.IGNORECASE)
    return [keyword for keyword in bracketed + don_minus if keyword.strip()]


def strip_url_query(url):
    """Clean up image urls."""
    if not url:
        return url
    return urlunsplit(urlsplit(url)._replace(query="", fragment=""))


def cleanup_vegapull_output(lang_dir):
    """Remove vegapull's temporary json/ dir and vega.meta.toml."""
    vegapull_json_dir = lang_dir / "json"
    if vegapull_json_dir.exists():
        shutil.rmtree(vegapull_json_dir)
    meta = lang_dir / "vega.meta.toml"
    if meta.exists():
        meta.unlink()


def build_language(args, lang):
    """Build punk-records for a single language."""
    logger.info("Building punk-records for language: %s", lang)
    lang_dir = Path(args.out_dir) / lang
    data_dir = lang_dir / "data"
    cards_dir = lang_dir / "cards"
    index_dir = lang_dir / "index"

    lang_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    index_dir.mkdir(parents=True, exist_ok=True)

    # 1) Packs
    logger.debug("Fetching packs (%s)...", lang)
    time.sleep(2)  # warm-up delay
    run([args.vegapull, "pull", "--language", lang, "--output", lang_dir, "packs"])
    packs_json_path = lang_dir / "json" / "packs.json"
    packs = json.loads(packs_json_path.read_text(encoding="utf-8"))
    logger.info("Found %d packs.", len(packs))

    existing_path = lang_dir / "packs.json"
    existing_count = 0
    if existing_path.exists():
        try:
            existing_count = len(json.loads(existing_path.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            pass

    if not packs or len(packs) < existing_count * 0.9:
        cleanup_vegapull_output(lang_dir)
        raise PackFetchError(
            f"vegapull returned {len(packs)} packs, existing packs.json has {existing_count}; refusing to overwrite {lang} data."
        )

    # Move packs JSON to root dir — re-serialize for stable key ordering
    if (lang_dir / "packs.json").exists():
        logger.debug("%s already exists, overwriting.", lang_dir / "packs.json")
        os.remove(lang_dir / "packs.json")
    (lang_dir / "packs.json").write_text(stable_dump(packs), encoding="utf-8")

    # 2) Cards per pack
    cards_by_id = {}
    by_name = {}

    for i, (_, pack) in enumerate(sorted(packs.items(), key=lambda x: x[0]), 1):
        pack_id = pack["id"]
        logger.debug("[%d/%d] Fetching cards for %s...", i, len(packs), pack_id)

        if os.path.exists(data_dir / f"{pack_id}.json") and not args.overwrite:
            logger.debug("Skipping %s, already exists.", pack_id)
            pack_json_path = data_dir / f"{pack_id}.json"
            cards = json.loads(pack_json_path.read_text(encoding="utf-8"))
        else:
            run([args.vegapull, "pull", "--language", lang, "--output", lang_dir, "cards", pack_id])
            out_file = lang_dir / "json" / f"cards_{pack_id}.json"
            cards = json.loads(out_file.read_text(encoding="utf-8"))

            for card in cards:
                for key in ("img_url", "img_full_url"):
                    card[key] = strip_url_query(card.get(key))

            # Optional split
            if args.split_per_card:
                (cards_dir / pack_id).mkdir(parents=True, exist_ok=True)
                for card in cards:
                    single_path = cards_dir / pack_id / f"{card['id']}.json"
                    single_path.write_text(stable_dump(card), encoding="utf-8")

            # Re-serialize to data dir with stable key ordering
            (data_dir / f"{pack_id}.json").write_text(stable_dump(cards), encoding="utf-8")

        # Build indices
        for card in cards:
            cards_by_id[card["id"]] = {
                "name": card.get("name"),
                "card_id": card.get("id"),
                "pack_id": card.get("pack_id"),
                "colors": card.get("colors"),
                "cost": card.get("cost"),
                "category": card.get("category"),
                "power": card.get("power"),
                "counter": card.get("counter"),
                "types": card.get("types"),
                "attributes": card.get("attributes"),
                "rarity": card.get("rarity"),
                "img_url": card.get("img_full_url"),
                "keywords": extract_effect_keywords(card.get("effect", "")),
            }
            key = (card.get("name") or "").strip().lower()
            if key:
                by_name.setdefault(key, []).append(card["id"])

    # 3) Indices and manifest
    (index_dir / "cards_by_id.json").write_text(stable_dump(cards_by_id), encoding="utf-8")
    # Sort card ID arrays so index is stable across runs with varying pack order
    by_name = {k: sorted(set(v)) for k, v in by_name.items()}
    (index_dir / "by_name.json").write_text(stable_dump(by_name), encoding="utf-8")
    (lang_dir / "manifest.json").write_text(
        stable_dump(
            {
                "language": lang,
                "generated_at": int(time.time()),
                "split_per_card": args.split_per_card,
                "source": "vegapull",
                "version": "2.0",
            }
        ),
        encoding="utf-8",
    )

    cleanup_vegapull_output(lang_dir=lang_dir)


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Build punk-records JSON using vegapull.")
    parser.add_argument("--vegapull", default="vega", help="Path to vegapull binary (or name in PATH)")
    parser.add_argument("--language", default="all", help="Locale (english, english-asia, japanese, etc.)")
    parser.add_argument("--out-dir", default="punk-records", help="Output root directory")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing language directory")
    parser.add_argument("--split-per-card", action="store_true", help="Also write one JSON file per card")
    parser.add_argument("--verbose", action="store_true", help="Enable debug-level logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Check vegapull is callable
    try:
        subprocess.run([args.vegapull, "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    except (FileNotFoundError, OSError) as e:
        sys.exit(
            f"vegapull not found/executable ({args.vegapull}). Install with `cargo install vegapull` or pass --vegapull path. Error: {e}"
        )

    if args.language.lower() == "all":
        languages = ["chinese-hongkong", "chinese-taiwan", "english", "french", "english-asia", "japanese", "thai"]
    else:
        languages = [args.language]

    failed_langs = []
    for lang in languages:
        try:
            build_language(args, lang)
        except (PackFetchError, RuntimeError) as e:
            cleanup_vegapull_output(Path(args.out_dir) / lang)
            logger.error("Skipping %s: %s", lang, e)
            failed_langs.append(lang)

    if failed_langs:
        logger.error("Following languages were skipped due to an error in extracting the data: %s", ", ".join(failed_langs))


if __name__ == "__main__":
    start_time = time.time()
    main()
    end_time = time.time()
    elapsed = datetime.fromtimestamp(end_time - start_time, tz=timezone.utc).strftime("%H:%M:%S.%f")[:-3]
    logger.info("Built punk-records in %s", elapsed)
