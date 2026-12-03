import argparse
import asyncio
import datetime
import json
from pathlib import Path
from config_manager import ConfigManager
from providers import run_aggregation


async def cli_run(preset_name: str, out_file: str) -> None:
    cfg = ConfigManager()
    preset = cfg.get_preset(preset_name)
    if not preset:
        print(f"Preset '{preset_name}' not found in config.yaml. Available: {list(cfg.get_presets().keys())}")
        return

    companies = cfg.get_companies()
    print(f"Running preset '{preset.name}' across {preset.sources}...")
    matched_jobs, raw_counts, matched_counts = await run_aggregation(preset, companies)
    final_jobs, new_count = cfg.filter_and_mark_seen(matched_jobs, only_new=preset.only_new)

    print("\n--- Summary ---")
    for src in preset.sources:
        print(f"  {src:14s}: {matched_counts.get(src, 0):4d} matched / {raw_counts.get(src, 0):4d} scanned")
    print(f"Total matched: {len(matched_jobs)} | Newly discovered: {new_count} | Outputting: {len(final_jobs)}")

    payload = {
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "preset": preset.to_dict(),
        "stats": {
            "total_scanned": sum(raw_counts.values()),
            "total_matched": len(matched_jobs),
            "new_discovered": new_count,
            "returned_count": len(final_jobs),
            "by_source_scanned": raw_counts,
            "by_source_matched": matched_counts,
        },
        "jobs": [j.to_dict() for j in final_jobs],
    }

    out_path = Path(out_file)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved JSON output to: {out_path.resolve()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test Job Hunter aggregation locally without Telegram")
    parser.add_argument("--preset", default="default", help="Preset name from config.yaml")
    parser.add_argument("--out", default="sample_output.json", help="Output JSON filename")
    args = parser.parse_args()
    asyncio.run(cli_run(args.preset, args.out))
