#!/usr/bin/env python3
"""
Data migration script: migrate characters of existing projects from scripts to project.json.

Usage:
    python scripts/migrate_to_project_json.py <project name>
    python scripts/migrate_to_project_json.py --all  # migrate all projects

数据迁移脚本：将现有项目的 characters 从剧本迁移到 project.json

使用方法：
    python scripts/migrate_to_project_json.py <项目名>
    python scripts/migrate_to_project_json.py --all  # 迁移所有项目
"""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

# Add the repo root to the Python path. / 添加仓库根目录到 Python 路径
sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.infra.data_root_layout import PROJECT_NAME_PATTERN, DataRootLayout
from lib.project.project_manager import ProjectManager


def migrate_project(pm: ProjectManager, project_name: str, dry_run: bool = False) -> bool:
    """
    Migrate a single project.

    Args:
        pm: ProjectManager instance
        project_name: project name
        dry_run: preview only, do not execute

    Returns:
        Whether it succeeded

    迁移单个项目

    Args:
        pm: ProjectManager 实例
        project_name: 项目名称
        dry_run: 是否只预览不执行

    Returns:
        是否成功
    """
    print(f"\n{'=' * 50}")
    print(f"Migrating project: {project_name}")
    print("=" * 50)

    try:
        project_dir = pm.get_project_path(project_name)
    except FileNotFoundError:
        print(f"  ❌ Project does not exist: {project_name}")
        return False

    # Check whether project.json already exists. / 检查是否已有 project.json
    project_file = project_dir / "project.json"
    if project_file.exists():
        print("  ⚠️  project.json already exists, skipping migration")
        print(f"  To migrate again, delete {project_file} first")
        return True

    # Collect characters from all scripts. / 收集所有剧本中的角色
    scripts_dir = project_dir / "scripts"
    all_characters = {}
    episodes = []
    script_files = list(scripts_dir.glob("*.json")) if scripts_dir.exists() else []

    if not script_files:
        print("  ⚠️  No script files found")

    for script_file in sorted(script_files):
        print(f"\n  📖 Processing script: {script_file.name}")

        with open(script_file, encoding="utf-8") as f:
            script = json.load(f)

        # Extract characters. / 提取角色
        characters = script.get("characters", {})
        for name, char_data in characters.items():
            if name not in all_characters:
                all_characters[name] = char_data.copy()
                print(f"      👤 Found character: {name}")
            else:
                # Merge data (prefer the version that has a sheet). / 合并数据（优先保留有资产图的版本）
                if char_data.get("character_sheet") and not all_characters[name].get("character_sheet"):
                    all_characters[name] = char_data.copy()
                    print(f"      👤 Updated character: {name} (has asset image)")

        # Extract episode info. / 提取剧集信息
        novel_info = script.get("novel", {})
        scenes_count = len(script.get("scenes", []))

        # Try to infer the episode number from the file name or content. / 尝试从文件名或内容推断集数
        episode_num = 1
        filename_lower = script_file.stem.lower()
        for i in range(1, 100):
            if f"episode_{i:02d}" in filename_lower or f"episode{i}" in filename_lower:
                episode_num = i
                break
            if f"chapter_{i:02d}" in filename_lower or f"chapter{i}" in filename_lower:
                episode_num = i
                break
            if f"_{i:02d}_" in filename_lower or f"_{i}_" in filename_lower:
                episode_num = i
                break

        # Add episode info (without statistics fields, which are computed at read time by the project summary). / 添加剧集信息（不包含统计字段，由项目摘要读时计算）
        episodes.append(
            {
                "episode": episode_num,
                "title": novel_info.get("chapter", script_file.stem),
                "script_file": f"scripts/{script_file.name}",
            }
        )
        print(f"      📺 Episode {episode_num}: {scenes_count} scenes")

    # Deduplicate and sort episodes. / 去重并排序剧集
    seen_episodes = {}
    for ep in episodes:
        if ep["episode"] not in seen_episodes:
            seen_episodes[ep["episode"]] = ep
    episodes = sorted(seen_episodes.values(), key=lambda x: x["episode"])

    # Build project.json. / 构建 project.json
    project_title = project_name
    if script_files:
        with open(script_files[0], encoding="utf-8") as f:
            first_script = json.load(f)
            project_title = first_script.get("novel", {}).get("title", project_name)

    # Build project.json (without the status field, which is computed at read time by the project summary).
    # 构建 project.json（不包含 status 字段，由项目摘要读时计算）
    project_data = {
        "title": project_title,
        "style": "",
        "episodes": episodes,
        "characters": all_characters,
        "clues": {},
        "metadata": {
            "created_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
            "migrated_from": "script_based_characters",
        },
    }

    # Count completed character sheets (for log output only). / 统计已完成的角色资产图（仅用于日志输出）
    completed_chars = 0
    for char_data in all_characters.values():
        sheet = char_data.get("character_sheet")
        if sheet:
            sheet_path = project_dir / sheet
            if sheet_path.exists():
                completed_chars += 1

    # Create the clues directory. / 创建 clues 目录
    clues_dir = project_dir / "clues"
    if not clues_dir.exists():
        if not dry_run:
            clues_dir.mkdir(parents=True, exist_ok=True)
        print("\n  📁 Created directory: clues/")

    print("\n  📊 Migration summary:")
    print(f"      - Characters: {len(all_characters)} ({completed_chars} with asset images)")
    print(f"      - Episodes: {len(episodes)}")
    print("      - Clues: 0 (to be added)")

    if dry_run:
        print("\n  🔍 Preview mode - no files will actually be written")
        print("\n  Would create project.json:")
        print(json.dumps(project_data, ensure_ascii=False, indent=2)[:500] + "...")
    else:
        # Write project.json. / 写入 project.json
        with open(project_file, "w", encoding="utf-8") as f:
            json.dump(project_data, f, ensure_ascii=False, indent=2)
        print("\n  ✅ Created project.json")

        # Optional: remove the characters field from scripts (keeping a backup of the original file).
        # Here we keep characters in the scripts for backward compatibility.
        # 可选：从剧本中移除 characters 字段（保留原文件备份）
        # 这里我们保留剧本中的 characters 以保持向后兼容
        print("  ℹ️  Keeping the characters field in scripts for backward compatibility")

    return True


def main():
    parser = argparse.ArgumentParser(description="Migrate project data to project.json")
    parser.add_argument("project", nargs="?", help="Project name, or use --all to migrate all projects")
    parser.add_argument("--all", action="store_true", help="Migrate all projects")
    parser.add_argument("--dry-run", action="store_true", help="Preview mode, do not actually run")
    parser.add_argument(
        "--projects-root", "--data-root", dest="data_root", default=None, help="Data root (resolved from the current config by default)"
    )

    args = parser.parse_args()

    if not args.project and not args.all:
        parser.print_help()
        print("\n❌ Specify a project name or use --all")
        sys.exit(1)

    # Initialize ProjectManager. / 初始化 ProjectManager
    pm = ProjectManager(args.data_root or DataRootLayout.current().root)

    print("🚀 Starting migration...")
    print(f"   Projects directory: {pm.projects_dir}")

    if args.dry_run:
        print("   📋 Preview mode enabled")

    success_count = 0
    fail_count = 0

    if args.all:
        # Old projects to be migrated do not have project.json yet and are not in list_projects(); identify old projects by the project-name rule and script files.
        # 待迁移的旧项目还没有 project.json，不在 list_projects() 里；按项目名规则与剧本文件识别旧项目
        projects = (
            sorted(
                entry.name
                for entry in pm.projects_dir.iterdir()
                if entry.is_dir()
                and PROJECT_NAME_PATTERN.fullmatch(entry.name)
                and any((entry / "scripts").glob("*.json"))
            )
            if pm.projects_dir.is_dir()
            else []
        )
        print(f"   Found {len(projects)} projects")

        for project_name in projects:
            if migrate_project(pm, project_name, dry_run=args.dry_run):
                success_count += 1
            else:
                fail_count += 1
    else:
        if migrate_project(pm, args.project, dry_run=args.dry_run):
            success_count = 1
        else:
            fail_count = 1

    print("\n" + "=" * 50)
    print("Migration complete!")
    print(f"   ✅ Succeeded: {success_count}")
    print(f"   ❌ Failed: {fail_count}")
    print("=" * 50)

    sys.exit(0 if fail_count == 0 else 1)


if __name__ == "__main__":
    main()
