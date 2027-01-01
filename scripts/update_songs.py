#!/usr/bin/env python3
"""マスターデータから songs.json（主形式）を生成する。

使い方:
    python scripts/update_songs.py            # songs.json を生成
    python scripts/update_songs.py --dry-run  # 差分表示のみ（書き換えない）
    python scripts/update_songs.py --format csv
        # 従来形式の songs.csv を生成（互換用）
    python scripts/update_songs.py --input-dir DIR
        # ローカルに置いた musics.json 等から生成（オフライン検証用）

取得元は Sekai-World の sekai-master-db-diff。
詳細は docs/songs-update.md を参照。
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database.song_update import (  # noqa: E402
    build_catalog,
    catalog_to_rows,
    diff_catalogs,
    diff_rows,
    fetch_master_data,
    format_diff,
    load_master_data_from_dir,
    read_csv_rows,
    read_songs_json,
    update_songs_csv,
    update_songs_json,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description="マスターデータから曲データを生成")
    parser.add_argument(
        "--dry-run", action="store_true", help="差分表示のみで書き換えない"
    )
    parser.add_argument(
        "--format",
        choices=("json", "csv"),
        default="json",
        help="出力形式（既定: json）",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="出力先（既定: songs.json / songs.csv）",
    )
    parser.add_argument(
        "--input-dir",
        default=None,
        help="マスターデータJSONのあるディレクトリ（指定時はダウンロードしない）",
    )
    args = parser.parse_args(argv)
    output = args.output or ("songs.json" if args.format == "json" else "songs.csv")

    data = (
        load_master_data_from_dir(args.input_dir)
        if args.input_dir
        else fetch_master_data()
    )

    if args.dry_run:
        catalog, warnings = build_catalog(
            data.get("musics"),
            data.get("musicDifficulties"),
            data.get("limitedTimeMusics"),
        )
        if args.format == "json":
            old = read_songs_json(output)
            diff = (
                diff_catalogs(old, catalog)
                if old is not None
                else diff_rows(read_csv_rows("songs.csv"), catalog_to_rows(catalog))
            )
        else:
            diff = diff_rows(read_csv_rows(output), catalog_to_rows(catalog))
        print(f"生成 {len(catalog['songs'])}曲（ドライラン、書き換えなし）")
        print(format_diff(diff))
    elif args.format == "json":
        count, diff, warnings = update_songs_json(
            output, data=data, fallback_csv_path="songs.csv"
        )
        print(f"{output} を {count}曲で更新しました")
        print(format_diff(diff))
    else:
        count, diff, warnings = update_songs_csv(output, data=data)
        print(f"{output} を {count}曲で更新しました")
        print(format_diff(diff))

    for warning in warnings:
        print(f"警告: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
