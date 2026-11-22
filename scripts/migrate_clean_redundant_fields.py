"""
Clean up redundant fields in existing projects.

This script migrates existing data, removing redundant fields that have been changed to read-time computation.
Make sure your data is backed up before running.

Usage:
    python scripts/migrate_clean_redundant_fields.py
    python scripts/migrate_clean_redundant_fields.py --dry-run  # preview only, no changes

清理现有项目中的冗余字段

此脚本用于迁移现有数据，移除已改为读时计算的冗余字段。
运行前请确保已备份数据。

用法:
    python scripts/migrate_clean_redundant_fields.py
    python scripts/migrate_clean_redundant_fields.py --dry-run  # 仅预览不修改
"""

import argparse
import json
import sys
from pathlib import Path

# Add the repository root to the Python path / 添加仓库根目录到 Python 路径
sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.infra.data_root_layout import DataRootLayout, list_project_dirs


def migrate_project(project_dir: Path, dry_run: bool = False) -> dict:
    """
    Clean up redundant fields of a single project.

    Args:
        project_dir: Path of the project directory
        dry_run: Whether to preview only without modifying

    Returns:
        Migration statistics

    清理单个项目的冗余字段

    Args:
        project_dir: 项目目录路径
        dry_run: 是否仅预览不修改

    Returns:
        迁移统计信息
    """
    stats = {"project_cleaned": False, "scripts_cleaned": 0, "fields_removed": []}

    # Clean up project.json / 清理 project.json
    project_file = project_dir / "project.json"
    if project_file.exists():
        with open(project_file, encoding="utf-8") as f:
            project = json.load(f)

        original = json.dumps(project)

        # Remove the status object (now computed at read time) / 移除 status 对象（改为读时计算）
        if "status" in project:
            stats["fields_removed"].append("project.json: status")
            if not dry_run:
                project.pop("status", None)

        # Remove computed fields in episodes / 移除 episodes 中的计算字段
        for ep in project.get("episodes", []):
            if "scenes_count" in ep:
                stats["fields_removed"].append(f"project.json: episodes[{ep.get('episode')}].scenes_count")
                if not dry_run:
                    ep.pop("scenes_count", None)
            if "status" in ep:
                stats["fields_removed"].append(f"project.json: episodes[{ep.get('episode')}].status")
                if not dry_run:
                    ep.pop("status", None)

        if json.dumps(project) != original:
            stats["project_cleaned"] = True
            if not dry_run:
                with open(project_file, "w", encoding="utf-8") as f:
                    json.dump(project, f, ensure_ascii=False, indent=2)

    # Clean up scripts/*.json / 清理 scripts/*.json
    scripts_dir = project_dir / "scripts"
    if scripts_dir.exists():
        for script_file in scripts_dir.glob("*.json"):
            with open(script_file, encoding="utf-8") as f:
                script = json.load(f)

            original = json.dumps(script)
            script_name = script_file.name

            # Remove redundant fields / 移除冗余字段
            if "characters_in_episode" in script:
                stats["fields_removed"].append(f"{script_name}: characters_in_episode")
                if not dry_run:
                    script.pop("characters_in_episode", None)

            if "clues_in_episode" in script:
                stats["fields_removed"].append(f"{script_name}: clues_in_episode")
                if not dry_run:
                    script.pop("clues_in_episode", None)

            if "duration_seconds" in script:
                stats["fields_removed"].append(f"{script_name}: duration_seconds")
                if not dry_run:
                    script.pop("duration_seconds", None)

            if "metadata" in script:
                if "total_scenes" in script["metadata"]:
                    stats["fields_removed"].append(f"{script_name}: metadata.total_scenes")
                    if not dry_run:
                        script["metadata"].pop("total_scenes", None)
                if "estimated_duration_seconds" in script["metadata"]:
                    stats["fields_removed"].append(f"{script_name}: metadata.estimated_duration_seconds")
                    if not dry_run:
                        script["metadata"].pop("estimated_duration_seconds", None)

            if json.dumps(script) != original:
                stats["scripts_cleaned"] += 1
                if not dry_run:
                    with open(script_file, "w", encoding="utf-8") as f:
                        json.dump(script, f, ensure_ascii=False, indent=2)

    return stats


def main():
    parser = argparse.ArgumentParser(description="Clean up redundant fields in projects")
    parser.add_argument("--dry-run", action="store_true", help="Preview only, change nothing")
    parser.add_argument(
        "--projects-root", "--data-root", dest="data_root", default=None, help="Data root (resolved from the current config by default)"
    )
    args = parser.parse_args()

    layout = DataRootLayout(Path(args.data_root)) if args.data_root else DataRootLayout.current()
    projects_dir = layout.projects_dir

    if not projects_dir.exists():
        print(f"❌ Projects directory does not exist: {projects_dir}")
        return

    if args.dry_run:
        print("🔍 Preview mode - no files will be changed\n")

    total_stats = {"projects_processed": 0, "projects_cleaned": 0, "scripts_cleaned": 0, "fields_removed": []}

    for project_dir in list_project_dirs(projects_dir):
        print(f"Processing project: {project_dir.name}")
        stats = migrate_project(project_dir, args.dry_run)

        total_stats["projects_processed"] += 1
        if stats["project_cleaned"] or stats["scripts_cleaned"] > 0:
            total_stats["projects_cleaned"] += 1
        total_stats["scripts_cleaned"] += stats["scripts_cleaned"]
        total_stats["fields_removed"].extend(stats["fields_removed"])

        if stats["fields_removed"]:
            for field in stats["fields_removed"]:
                print(f"  - Removed: {field}")
        else:
            print("  - Nothing to clean")

    print(f"\n{'Preview' if args.dry_run else 'Migration'} complete:")
    print(f"  - Projects processed: {total_stats['projects_processed']}")
    print(f"  - Projects cleaned: {total_stats['projects_cleaned']}")
    print(f"  - Scripts cleaned: {total_stats['scripts_cleaned']}")
    print(f"  - Fields removed: {len(total_stats['fields_removed'])}")

    if args.dry_run and total_stats["fields_removed"]:
        print("\nTo run the actual migration, run again without --dry-run")


if __name__ == "__main__":
    main()
